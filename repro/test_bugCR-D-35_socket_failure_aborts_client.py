#!/usr/bin/env python3
"""A TigerBeetle client aborts its host process when it cannot create a socket.

The host is a small C service (source below) that uses only the public API in tb_client.h.
It serves its own clients on a TCP port and sends one lookup_accounts at a time to TigerBeetle.
Nothing is injected: the service runs with an ordinary `ulimit -n`, and its own inbound
connections use up the file descriptors.

Scenarios (each trial has its own server(s), service and ports, and trials run in parallel):
  reconnect      The service is at its fd limit, and the only replica restarts.        -> the bug
  one-down       3 replicas, one stopped. The service reaches its fd limit.             -> the bug
  init           tb_client_init() when 3 fds are free: enough for all but the socket.   -> the bug
  ctl-restart    The replica restarts, without fd pressure.                             (control)
  ctl-load       The service is at its fd limit, and the replica keeps running.         (control)
  ctl-init       tb_client_init() when 2 fds are free: the documented error.            (control)

Usage:
  test_bugCR-D-35_socket_failure_aborts_client.py --tree DIR [--trials N] [--only NAME,...]
      [--expect abort|survive] [--logs DIR] [--server FILE]

DIR is a TigerBeetle checkout built with `zig build install clients:c -Drelease`.
--expect says what the bug scenarios should do. The default, abort, passes on the affected code.
Use `--expect survive` on a fixed tree. The exit status is 0 if every trial matched. An abort counts
only if the log shows the failed socket() and the panic. Survival counts only if socket() failed too.
"""

import argparse
import concurrent.futures
import os
import random
import re
import resource
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

FD_LIMIT = 1024  # The usual default soft limit for a Linux service.
INBOUND = FD_LIMIT + 100  # Connections that the service's own clients open: a little over the limit.

SERVICE_C = r"""
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <poll.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>
#include "tb_client.h"

static double now(void) {
    struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec + t.tv_nsec / 1e9;
}
static double started;
static void say(const char *format, ...) {
    char line[256]; va_list args; va_start(args, format);
    int n = snprintf(line, sizeof line, "service: %6.3fs ", now() - started);
    n += vsnprintf(line + n, sizeof line - n - 1, format, args); va_end(args);
    line[n++] = '\n';
    if (write(2, line, n) < 0) {}
}

// The service's own listener. A connection stays open until its peer closes it (keep-alive).
#define CONNECTIONS_MAX 4096
static void *serve(void *arg) {
    static struct pollfd fds[CONNECTIONS_MAX]; int count = 1, full = 0;
    fds[0] = (struct pollfd){ .fd = (int)(intptr_t)arg, .events = POLLIN };
    for (;;) {
        poll(fds, count, 1);
        for (int i = 1; i < count;) {
            char buffer[64];
            if (fds[i].revents && read(fds[i].fd, buffer, sizeof buffer) <= 0) {
                close(fds[i].fd); fds[i] = fds[--count];
            } else i++;
        }
        while (count < CONNECTIONS_MAX) {
            int fd = accept(fds[0].fd, NULL, NULL);
            if (fd >= 0) { fds[count++] = (struct pollfd){ .fd = fd, .events = POLLIN }; continue; }
            if (errno == EMFILE) {
                if (!full) say("fd limit reached with %d inbound connections", count - 1);
                full = 1; usleep(1000); // Retry as soon as a descriptor is free.
            } else if (full && count < CONNECTIONS_MAX / 8) {
                say("inbound load is gone, descriptors are free again"); full = 0;
            }
            break;
        }
    }
    return NULL;
}

static _Atomic int done; static _Atomic int batch_status;
static void on_completion(uintptr_t ctx, tb_batch_t *b, uint64_t t, const uint8_t *d, uint32_t n) {
    (void)ctx; (void)t; (void)d; (void)n;
    batch_status = b->status; atomic_store(&done, 1);
}
// One request. Returns when it completes. Clients retry until they get a reply.
static void request(tb_client_t *client, long number) {
    static tb_uint128_t id = 1; static tb_batch_t batch; int waited = 0;
    memset(&batch, 0, sizeof batch);
    batch.operation = TB_OPERATION_LOOKUP_ACCOUNTS; batch.data = &id; batch.data_size = sizeof id;
    atomic_store(&done, 0);
    if (tb_client_submit(client, &batch) != TB_CLIENT_SUCCESS) { say("submit failed"); exit(3); }
    for (int ms = 0; !atomic_load(&done); ms++) {
        if (ms == 300) { say("request %ld: waiting for TigerBeetle", number); waited = 1; }
        usleep(1000);
    }
    if (batch_status) { say("request %ld: status %d", number, batch_status); exit(4); }
    if (number == 1 || waited || number % 100 == 0) say("request %ld: ok", number);
}

int main(int argc, char **argv) {
    static tb_client_t client; uint8_t cluster_id[16] = {0};
    const char *addresses = argv[1]; started = now();
    if (argc > 3) { // init: leave argv[3] descriptors free, then create the client.
        int free_fds = atoi(argv[3]), last = -1, fd;
        while ((fd = open("/dev/null", O_RDONLY)) >= 0) last = fd;
        for (int i = 0; i < free_fds; i++) close(last - i);
        int status = tb_client_init(&client, cluster_id, addresses, strlen(addresses), 0, on_completion);
        say("%d descriptors free: tb_client_init returned %d (%s)", free_fds, status,
            status == TB_INIT_SUCCESS ? "TB_INIT_SUCCESS" :
            status == TB_INIT_SYSTEM_RESOURCES ? "TB_INIT_SYSTEM_RESOURCES" : "?");
        if (status != TB_INIT_SUCCESS) return 10 + status;
        usleep(500 * 1000);
        for (int i = free_fds; i < 100; i++) close(last - i);
        say("descriptors are free again");
        request(&client, 1);
        return 0;
    }
    struct sockaddr_in address = { .sin_family = AF_INET, .sin_port = htons(atoi(argv[2])),
        .sin_addr.s_addr = htonl(INADDR_LOOPBACK) };
    int listener = socket(AF_INET, SOCK_STREAM | SOCK_NONBLOCK, 0), one = 1;
    setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    if (bind(listener, (struct sockaddr *)&address, sizeof address) || listen(listener, 1024)) return 2;
    int status = tb_client_init(&client, cluster_id, addresses, strlen(addresses), 0, on_completion);
    if (status) { say("tb_client_init returned %d", status); return 2; }
    pthread_t thread; pthread_create(&thread, NULL, serve, (void *)(intptr_t)listener);
    for (long number = 1;; number++) { request(&client, number); usleep(2000); }
}
"""


PORTS_LOCK, PORTS_USED = threading.Lock(), set()


def free_ports(count):
    """Listen ports below the ephemeral range, which the many outgoing connections use."""
    ports = []
    with PORTS_LOCK:
        while len(ports) < count:
            port = random.randrange(15000, 32000)
            with socket.socket() as s:
                if port in PORTS_USED or s.connect_ex(("127.0.0.1", port)) == 0:
                    continue
            PORTS_USED.add(port)
            ports.append(port)
    return ports


def template(tools, replicas, replica):
    return f"{tools['scratch']}/template-{replica}-of-{replicas}.tigerbeetle"


def format_template(tools, replicas, replica):
    """Formats one data file. Trials use sparse copies, because formatting writes 1 GiB."""
    subprocess.run([tools["server"], "format", "--cluster=0", f"--replica={replica}",
                    f"--replica-count={replicas}", "--development", template(tools, replicas, replica)],
                   check=True, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)


class Trial:
    def __init__(self, tools, scenario, number, logs):
        self.tools, self.scenario, self.name = tools, scenario, f"{scenario}-{number}"
        self.dir = tempfile.mkdtemp(prefix=f"tb-{self.name}-", dir=tools["scratch"])
        self.log_path = os.path.join(logs, f"{self.name}.log")
        self.log = open(self.log_path, "wb", buffering=0)
        self.servers, self.service, self.inbound = {}, None, []

    def note(self, text):
        self.log.write(f"harness: {text}\n".encode())

    def text(self):
        with open(self.log_path, errors="replace") as f:
            return f.read()

    def wait_for(self, pattern, seconds, after=0):
        """Waits for a log line. Stops early if the service dies."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            found = re.compile(pattern).search(self.text(), after)
            if found:
                return found
            if self.service is not None and self.service.poll() is not None:
                return re.compile(pattern).search(self.text(), after)
            time.sleep(0.02)
        return None

    def start_server(self, replica):
        self.servers[replica] = subprocess.Popen(
            [self.tools["server"], "start", "--development", f"--addresses={self.addresses}",
             f"{self.dir}/{replica}.tigerbeetle"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=open(f"{self.dir}/server-{replica}.log", "ab"))

    def stop_server(self, replica):
        self.servers[replica].send_signal(signal.SIGTERM)
        self.servers[replica].wait(20)

    def start_cluster(self, replicas):
        self.ports = free_ports(replicas + 1)
        self.addresses = ",".join(f"127.0.0.1:{p}" for p in self.ports[:replicas])
        for r in range(replicas):
            subprocess.run(["cp", "--sparse=always", template(self.tools, replicas, r),
                            f"{self.dir}/{r}.tigerbeetle"], check=True, timeout=60)
            self.start_server(r)

    def start_service(self, *extra):
        def limits():  # The same as `ulimit -n 1024; ulimit -c 0` before starting the service.
            resource.setrlimit(resource.RLIMIT_NOFILE, (FD_LIMIT, FD_LIMIT))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        self.service = subprocess.Popen(
            [self.tools["service"], self.addresses, str(self.ports[-1]), *extra],
            stdin=subprocess.DEVNULL, stdout=self.log, stderr=self.log, preexec_fn=limits)

    def open_load(self):
        self.note(f"{INBOUND} clients connect to the service (its limit: {FD_LIMIT} descriptors)")
        for _ in range(INBOUND):
            s = socket.socket()
            s.settimeout(5)
            try:
                s.connect(("127.0.0.1", self.ports[-1]))
            except ConnectionError:
                time.sleep(0.2)
                if self.service.poll() is None:
                    raise  # The service is alive, so this is a problem of the harness.
                self.note("the service is gone: connection refused")
                return
            self.inbound.append(s)

    def close_load(self):
        for s in self.inbound:
            s.close()
        self.inbound = []

    def served_after_load(self):
        """The client keeps working at the fd limit, as long as it does not need a new socket."""
        mark = len(self.text())
        return self.wait_for(r"request \d+00: ok", 10, mark) is not None

    def run(self):
        if self.scenario in ("init", "ctl-init"):
            self.start_cluster(1)
            self.start_service("3" if self.scenario == "init" else "2")
            try:
                self.service.wait(20)
            except subprocess.TimeoutExpired:
                pass
            return self.outcome(recovered="request 1: ok" in self.text())

        self.start_cluster(3 if self.scenario == "one-down" else 1)
        self.start_service()
        if not self.wait_for(r"request 1: ok", 30):
            return "SETUP FAILED: no first reply", self.text()[-2000:]

        if self.scenario == "one-down":
            # The other two replicas are a quorum, so the cluster stays available.
            self.stop_server(2)
            self.note("replica 2 of 3 stopped")
            mark = len(self.text())
            if not self.wait_for(r"request \d+00: ok", 20, mark):
                return "SETUP FAILED: cluster not available", self.text()[-2000:]

        if self.scenario != "ctl-restart":
            self.open_load()
            if not self.wait_for(r"fd limit reached", 10):
                return "SETUP FAILED: fd limit not reached", self.text()[-2000:]
            if self.scenario != "one-down" and not self.served_after_load():
                return "SETUP FAILED: not served at the fd limit", self.text()[-2000:]

        if self.scenario in ("reconnect", "ctl-restart"):
            self.stop_server(0)
            self.note("the replica stopped")
            time.sleep(0.5)
            self.start_server(0)
            self.note("the replica was started again")
        try:  # Observe the service at its limit.
            self.service.wait(6)
        except subprocess.TimeoutExpired:
            pass
        mark = len(self.text())
        self.note("the inbound load ends")
        self.close_load()
        recovered = self.service.poll() is None and (
            self.wait_for(r"request \d+: ok", 15, mark) is not None)
        return self.outcome(recovered)

    def outcome(self, recovered):
        code, text = self.service.poll(), self.text()
        # The library logs a line in several writes, so a line of the service can split it.
        library = re.sub(r"(service|harness): .*\n", "", text)
        socket_errors = len(re.findall(r"init_tcp error=\w+", library))
        if code is not None and code < 0:
            cause = re.search(r"init_tcp error=(\w+)(?s:.*)panic: reached unreachable code", library)
            result = f"ABORTED ({signal.Signals(-code).name}) " + (
                f"after socket() failed: {cause.group(1)}" if cause else "for another reason")
        elif code is not None and code >= 10:
            result = f"tb_client_init returned the error {code - 10}"
        elif recovered:
            result = f"survived {socket_errors} failed socket() calls, requests complete"
        else:
            result = f"NO PROGRESS (exit status {code}, {socket_errors} failed socket() calls)"
        return result, text

    def close(self):
        self.close_load()
        for process in [self.service, *self.servers.values()]:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait()
        self.log.close()
        shutil.rmtree(self.dir, ignore_errors=True)


def run_trial(tools, scenario, number, logs):
    trial = Trial(tools, scenario, number, logs)
    try:
        result, text = trial.run()
    except Exception as error:  # Report it as a failed trial, not as a result.
        result, text = f"SETUP FAILED: {type(error).__name__}: {error}", trial.text()
    finally:
        trial.close()
    return scenario, number, result, text


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--tree", required=True, help="TigerBeetle checkout with the built client")
    parser.add_argument("--trials", type=int, default=5)
    parser.add_argument("--only", default="reconnect,one-down,init,ctl-restart,ctl-load,ctl-init")
    parser.add_argument("--expect", choices=["abort", "survive"], default="abort")
    parser.add_argument("--logs", help="keep the full log of every trial in this directory")
    parser.add_argument("--server", help="tigerbeetle binary, if it is not in the tree")
    parser.add_argument("--parallel", type=int, default=12)
    options = parser.parse_args()

    tree = os.path.abspath(options.tree)
    library = f"{tree}/src/clients/c/lib/x86_64-linux-gnu.2.27"
    # Data files go to tmpfs, if there is one: the server's storage does not matter for this test.
    scratch = tempfile.mkdtemp(prefix="crd35-", dir="/dev/shm" if os.path.isdir("/dev/shm") else None)
    logs = options.logs or f"{scratch}/logs"
    os.makedirs(logs, exist_ok=True)
    with open(f"{scratch}/service.c", "w") as f:
        f.write(SERVICE_C)
    subprocess.run(["gcc", "-O1", "-Wall", "-pthread", f"-I{tree}/src/clients/c", f"{scratch}/service.c",
                    f"-L{library}", "-ltb_client", f"-Wl,-rpath,{library}", "-o", f"{scratch}/service"],
                   check=True, stdin=subprocess.DEVNULL, timeout=60)
    server = options.server or f"{tree}/zig-out/bin/tigerbeetle"
    tools = {"service": f"{scratch}/service", "server": server, "scratch": scratch}

    if options.expect == "abort":
        wanted_bug = r"ABORTED \(SIGABRT\) after socket\(\) failed: ProcessFdQuotaExceeded"
    else:
        wanted_bug = r"survived [1-9][0-9]* failed socket\(\) calls, requests complete"
    wanted_for = {
        "reconnect": wanted_bug, "one-down": wanted_bug, "init": wanted_bug,
        "ctl-restart": r"survived 0 failed socket\(\) calls, requests complete",
        "ctl-load": r"survived 0 failed socket\(\) calls, requests complete",
        "ctl-init": r"tb_client_init returned the error 5",  # TB_INIT_SYSTEM_RESOURCES
    }
    failures, shown = 0, set()
    try:
        with concurrent.futures.ThreadPoolExecutor(options.parallel) as pool:
            list(pool.map(lambda job: format_template(tools, *job), [(1, 0), (3, 0), (3, 1), (3, 2)]))
            jobs = [pool.submit(run_trial, tools, scenario, number, logs)
                    for scenario in options.only.split(",") for number in range(1, options.trials + 1)]
            results = [job.result() for job in jobs]
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    counts = {}
    for scenario, number, result, text in results:
        ok = re.fullmatch(wanted_for[scenario], result) is not None
        failures += not ok
        total = counts.setdefault(scenario, [0, 0])
        total[0] += ok
        total[1] += 1
        print(f"{'as expected' if ok else 'UNEXPECTED '}  {scenario:<11} trial {number}: {result}")
        if scenario not in shown or not ok:
            shown.add(scenario)
            lines = [l for l in text.splitlines() if "buffer is smaller" not in l]
            if len(lines) > 24:
                lines = lines[:12] + [f"... {len(lines) - 24} lines ..."] + lines[-12:]
            print("\n".join(f"    | {l}" for l in lines))
    print()
    for scenario, (matched, total) in counts.items():
        print(f"{scenario:<11} {matched}/{total} trials as expected: {wanted_for[scenario]}".replace("\\", ""))
    print("PASS" if not failures else f"FAIL: {failures} trial(s) differ from the expectation")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
