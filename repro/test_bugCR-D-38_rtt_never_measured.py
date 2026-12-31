#!/usr/bin/env python3
"""
A primary that reaches only one other replica never measures a round-trip time. When prepares get
lost it resends them one after the other, and every resend after the first one waits for 2 * 300 ms
(the default), although a round trip takes less than a millisecond. All clients wait with it.

This is a black-box test. It runs the unmodified `tigerbeetle` binary with its own clients (repl and
benchmark). The debug log of the primary is only read to explain the numbers.

Clusters:
  2of2       affected: two replicas
  2of3-cold  affected: three replicas, replica 0 was never started
  2of3-warm  control:  three replicas, replica 0 is killed after the primary measured a round-trip
                       time. From then on it is the same as 2of3-cold: the same binary, the same
                       live replicas, the same primary.
Tests (burst is the default: it is the only one that does not depend on the speed of the machine):
  load       No fault at all. `tigerbeetle benchmark` with 16 clients and full batches, production
             settings. A replica queues at most 4 messages for another replica and drops the rest.
             The primary drops prepares (up to 8 are in its pipeline), the backup drops prepare_oks
             (it also forwards the requests of clients). The primary has to resend, unless the
             periodic repair of the backup comes first and finds the missing prepares.
  burst      The connection between the two replicas is down for 150 ms. Meanwhile eight clients
             send one transfer each. A TCP forwarder between the replicas interrupts it.
  restart    The backup is killed and started again. Meanwhile eight clients send one transfer each.
             There is no forwarder. This test also depends on the time that the backup needs to
             start: the backoff of the resends grows with it, also in the control, and it grows
             faster if the round-trip time is short. Above about 2 s it hides the difference.
  baseline   Eight clients send one transfer each and nothing is lost. Runs together with burst.

usage: test_bugCR-D-38_rtt_never_measured.py [--binary PATH] [--tests load,burst,restart]
                                             [--clusters N] [--rounds N] [--keep FILE]

Needs Linux, Python 3.8, and 1 to 3 GiB in /dev/shm (or $TMPDIR) for each replica.
Exit status 0: clients of the affected clusters waited too long in most trials, clients of the
control in none.
"""
import argparse
import ctypes
import json
import multiprocessing
import os
import pty
import random
import re
import select
import shutil
import signal
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tty
from datetime import datetime, timezone

PORT = 3001                  # of replica 0
CLIENTS = 8                  # as many as there can be prepares in the pipeline of the primary
ARMS = {
    # name: (replica count, replicas that run at first, replicas that run during the test)
    "2of2": (2, (0, 1), (0, 1)),
    "2of3-cold": (3, (1, 2), (1, 2)),
    "2of3-warm": (3, (0, 1, 2), (1, 2)),
}
CONTROL = "2of3-warm"
# A trial shows the bug if the slowest client waited longer than this, in seconds. For burst and
# restart the time counts from the moment when the primary is connected to the backup again.
SLOW = {"load": 1.5, "burst": 3.0, "restart": 3.0}


def die_with_parent():
    ctypes.CDLL(None).prctl(1, signal.SIGKILL)               # PR_SET_PDEATHSIG


def unused_host():
    """An address of the loopback network for one cluster, so that ports never collide."""
    while True:
        host = f"127.38.{random.randint(1, 254)}.{random.randint(1, 254)}"
        with socket.socket() as probe:
            try:
                probe.bind((host, PORT))
                return host
            except OSError:
                continue


class Link:
    """Forwards the connection of the lower replica to the higher one, and can interrupt it."""

    def __init__(self, address, target):
        self.address, self.target = address, target
        self.lock = threading.Lock()
        self.pairs, self.listener = [], None
        self.up()

    def up(self):
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(self.address)
        listener.listen(8)
        with self.lock:
            self.listener = listener
        threading.Thread(target=self.accept, args=(listener,), daemon=True).start()

    def down(self):
        """Resets the connections. New ones are refused until up() is called."""
        with self.lock:
            listener, self.listener = self.listener, None
            pairs, self.pairs = self.pairs, []
        listener.shutdown(socket.SHUT_RDWR)
        listener.close()
        for pair in pairs:
            for sock in pair:
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()

    def accept(self, listener):
        while True:
            try:
                near, _ = listener.accept()
            except OSError:
                return
            try:
                far = socket.create_connection(self.target)
            except OSError:
                near.close()
                continue
            for sock in (near, far):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self.lock:
                if self.listener is not listener:
                    near.close()
                    far.close()
                    return
                self.pairs.append((near, far))
            for source, sink in ((near, far), (far, near)):
                threading.Thread(target=self.pump, args=(source, sink), daemon=True).start()

    @staticmethod
    def pump(source, sink):
        try:
            while True:
                data = source.recv(1 << 20)
                if not data:
                    break
                sink.sendall(data)
        except OSError:
            pass
        for sock in (source, sink):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class Repl:
    """One interactive session of `tigerbeetle repl`. It registers with the cluster at its start."""

    CREATED = "CreateTransferStatus.created"
    READY = "\x1b[1;3H"          # the last thing that the repl prints before it reads a statement

    def __init__(self, binary, addresses, directory):
        self.master, slave = pty.openpty()
        tty.setraw(slave)
        self.process = subprocess.Popen(
            [binary, "repl", "--cluster=0", "--addresses=" + addresses], cwd=directory,
            stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
            preexec_fn=die_with_parent)
        os.close(slave)
        self.output, self.answered = "", 0
        self.sent, self.seconds = 0.0, None

    def read(self):
        self.output += os.read(self.master, 1 << 16).decode(errors="replace")
        # Before every prompt the repl asks the terminal twice for the position of the cursor: where
        # it is, and where it is after a move to the far corner, which is the size of the screen.
        while self.answered < self.output.count("\x1b[6n"):
            os.write(self.master, b"\x1b[50;250R" if self.answered % 2 else b"\x1b[1;3R")
            self.answered += 1
        if self.seconds is None and self.CREATED in self.output:
            self.seconds = time.monotonic() - self.sent

    def ready(self):
        """The reply was printed (if there was a statement), and the next statement can be typed."""
        return self.output.rfind(self.READY) > max(self.output.rfind(self.CREATED), 0) and (
            self.sent == 0.0 or self.seconds is not None)

    def type(self, statement):
        os.write(self.master, statement.encode())

    def enter(self):
        self.output, self.answered, self.seconds = "", 0, None
        self.sent = time.monotonic()
        os.write(self.master, b"\r")

    def close(self):
        self.process.kill()
        self.process.wait()
        os.close(self.master)


def wait_until_ready(sessions, timeout):
    waiting = {session.master: session for session in sessions}
    deadline = time.monotonic() + timeout
    while waiting:
        if time.monotonic() > deadline:
            raise RuntimeError(f"no reply after {timeout} s")
        for fd in select.select(list(waiting), [], [], 0.05)[0]:
            waiting[fd].read()
            if waiting[fd].ready():
                del waiting[fd]


def log_time(line):
    return datetime.strptime(line[:23], "%Y-%m-%d %H:%M:%S.%f").timestamp()


class Cluster:
    def __init__(self, binary, arm, test, directory):
        self.binary, self.arm, self.test, self.directory = binary, arm, test, directory
        self.count, self.first, self.live = ARMS[arm]
        self.low, self.high = self.live
        self.processes, self.sessions, self.ident = {}, [], 1000
        self.settings = [] if test == "load" else ["--development"]
        self.host = unused_host()
        self.link = Link((self.host, PORT + 100), (self.host, PORT + self.high)) \
            if test == "burst" else None
        jobs = [subprocess.Popen(
            [binary, "format", "--cluster=0", f"--replica={replica}",
             f"--replica-count={self.count}", *self.settings, f"{replica}.tigerbeetle"],
            cwd=directory, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for replica in self.first]
        for job in jobs:
            if job.wait(60):
                raise RuntimeError("format failed")

    def addresses(self, viewer=None):
        ports = [PORT + replica for replica in range(self.count)]
        if self.link and viewer == self.low:
            ports[self.high] = PORT + 100                    # through the link
        return ",".join(f"{self.host}:{port}" for port in ports)

    def start(self, replica):
        with open(self.log_path(replica), "ab") as log:
            self.processes[replica] = subprocess.Popen(
                [self.binary, "start", "--addresses=" + self.addresses(replica), *self.settings,
                 "--experimental", "--log-debug", f"{replica}.tigerbeetle"], cwd=self.directory,
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, preexec_fn=die_with_parent)

    def stop(self, replica):
        process = self.processes.pop(replica)
        process.kill()
        process.wait()

    def log_path(self, replica):
        return os.path.join(self.directory, f"{replica}.log")

    def log(self, replica, offset=0):
        with open(self.log_path(replica), errors="replace") as log:
            log.seek(offset)
            return log.read()

    def primary(self):
        """The running replica that became the primary in the latest view."""
        latest = (-1, None)
        for replica in self.processes:
            for view, role in re.findall(
                    r"transition_to_normal_from_\w+_status: view=(?:\d+\.\.)?(\d+) "
                    r"(primary|backup)", self.log(replica)):
                if role == "primary":
                    latest = max(latest, (int(view), replica))
        return latest[1]

    def until(self, condition, what, timeout=30):
        deadline = time.monotonic() + timeout
        while not condition():
            for replica, process in self.processes.items():
                if process.poll() is not None:
                    raise RuntimeError(f"replica {replica} exited: "
                                       + self.log(replica).splitlines()[-1])
            if time.monotonic() > deadline:
                raise RuntimeError(f"timeout while waiting for {what}")
            time.sleep(0.05)

    def run_client(self, *arguments):
        return subprocess.run(
            [self.binary, *arguments, "--addresses=" + self.addresses()], cwd=self.directory,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90,
            text=True).stdout

    def prepare(self):
        for replica in self.first:
            self.start(replica)
        self.until(lambda: self.primary() is not None, "a primary")
        if self.first != self.live:
            # Control: the primary measures a round-trip time while all replicas are up.
            self.until(lambda: "prepare_timeout rtt=" in self.log(self.low), "a measured RTT")
            time.sleep(1)
            for replica in set(self.first) - set(self.live):
                self.stop(replica)
        # The replica with the lower index connects to the other one. Let it be the primary:
        # otherwise the primary also has to wait for a ping before it knows its peer again.
        while self.primary() != self.low:
            other = self.primary()
            self.stop(other)
            time.sleep(0.2)
            self.start(other)
            self.until(lambda: self.primary() not in (None, other), "another primary")
        if self.test != "load":
            output = self.run_client("repl", "--cluster=0", "--command=create_accounts "
                                     "id=1 code=1 ledger=1, id=2 code=1 ledger=1;")
            if output.count("CreateAccountStatus.created") != 2:
                raise RuntimeError(f"create_accounts: {output}")
            self.sessions = [Repl(self.binary, self.addresses(), self.directory)
                             for _ in range(CLIENTS)]
            wait_until_ready(self.sessions, 30)
        time.sleep(3)

    def trial(self, kind):
        offset = os.path.getsize(self.log_path(self.low))
        offset_backup = os.path.getsize(self.log_path(self.high))
        result = {"arm": self.arm, "kind": kind}
        if kind == "load":
            output = self.run_client(
                "benchmark", "--clients=16", "--transfer-count=3000000",
                "--transfer-batch-count=8189", "--query-count=0")
            latency = dict(re.findall(r"^batch latency (p\d+) += (\d+) ms", output, re.MULTILINE))
            if "p100" not in latency:
                raise RuntimeError(f"benchmark: {output[-300:]}")
            result.update(benchmark=output, waited=int(latency["p100"]) / 1000,
                          latency=[int(latency[name]) / 1000 for name in ("p50", "p99", "p100")])
        else:
            for session in self.sessions:
                self.ident += 1
                session.type(f"create_transfers id={self.ident} debit_account_id=1 "
                             "credit_account_id=2 amount=1 ledger=1 code=1;")
            time.sleep(0.1)
            if kind == "burst":
                self.link.down()
                threading.Timer(0.15, self.link.up).start()
            elif kind == "restart":
                self.stop(self.high)
                self.start(self.high)
            time.sleep(0.01)
            for session in self.sessions:
                session.enter()
            wait_until_ready(self.sessions, 60)
            result["latency"] = sorted(session.seconds for session in self.sessions)
            result["waited"] = result["latency"][-1]
        time.sleep(0.05)
        log = self.log(self.low, offset)
        lines = [line for line in log.splitlines() if re.search(
            r"primary_pipeline_prepare: prepare |queue full, dropping command=.*prepare$|"
            r"on_prepare_timeout: waiting for replica %d;|prepare_timeout after=|"
            r"on_prepare_ok: quorum received|on_connect: connected to=%d$"
            % (self.high, self.high), line)]
        # load: The backup looks for prepares that are missing near the head of its log on every
        # 50th repair timeout, once in 5 s. If this is early enough it fetches them all at once.
        backup = self.log(self.high, offset_backup).splitlines()
        repairs = [line for line in backup if kind == "load" and "repair: break: view" in line]
        connected = [index for index, line in enumerate(lines) if "on_connect: connected" in line]
        if connected:                                        # burst, restart
            result["lost"] = sum("primary_pipeline_prepare" in line for line in
                                 lines[:connected[-1]])
            result["waited"] = log_time([line for line in lines if "quorum received" in line][-1]
                                        ) - log_time(lines[connected[-1]])
        else:                                                # load, baseline
            result["lost"] = sum("queue full" in line for line in lines) + sum(
                line.endswith("queue full, dropping command=prepare_ok") for line in backup)
        result.update(
            lines=lines, repairs=repairs, views=log.count("transition_to_view_change_status"),
            delays=[int(after) * 10 for after in
                    re.findall(r"prepare_timeout after=\d+\.\.(\d+) ", log)])
        return result

    def summary(self):
        log = self.log(self.low)
        return {
            "arm": self.arm, "test": self.test,
            "round_trips_us": [int(delay) / 500 for delay in re.findall(
                r"learn: replica=%d .*? one_way_delay=(\d+)" % self.high, log)],
            "measured": re.findall(r"prepare_timeout rtt=\d+\.\.\d+", log),
        }

    def close(self):
        for session in self.sessions:
            session.close()
        for replica in list(self.processes):
            self.stop(replica)


def run_cluster(binary, arm, test, rounds, directory, queue):
    die_with_parent()
    os.makedirs(directory)
    cluster = None
    try:
        cluster = Cluster(binary, arm, test, directory)
        cluster.prepare()
        for _ in range(1 if test == "load" else rounds):
            for kind in (test, "baseline") if test == "burst" else (test,):
                queue.put(("trial", cluster.trial(kind)))
                if test != "load":
                    time.sleep(1.5)
        queue.put(("summary", cluster.summary()))
    except Exception as error:                               # reported by the parent process
        queue.put(("error", f"{arm} {test}: {type(error).__name__}: {error}"))
    finally:
        if cluster:
            cluster.close()
        queue.put(("done", None))


def run_clusters(jobs, workspace):
    """Runs the clusters at the same time. Returns the trials, the summaries and the errors."""
    queue, results = multiprocessing.Queue(), {"trial": [], "summary": [], "error": [], "done": []}
    workers = [multiprocessing.Process(target=run_cluster, args=(
        binary, arm, test, rounds, os.path.join(workspace, f"{test}-{arm}-{index}"), queue))
        for binary, arm, test, rounds, index in jobs]
    try:
        for worker in workers:
            worker.start()
        while len(results["done"]) < len(workers):
            what, value = queue.get(timeout=300)
            results[what].append(value)
        for worker in workers:
            worker.join()
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.kill()
    return results["trial"], results["summary"], results["error"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", default=os.environ.get(
        "TIGERBEETLE", "/mnt/run/tigerbeetle/tigerbeetle"))
    parser.add_argument("--tests", default="burst")
    parser.add_argument("--clusters", type=int, default=2,
                        help="clusters of each kind that run at the same time, for each test")
    parser.add_argument("--rounds", type=int, default=5, help="rounds of burst and restart")
    parser.add_argument("--keep", help="write the raw results to this file")
    arguments = parser.parse_args()
    binary, tests = os.path.abspath(arguments.binary), arguments.tests.split(",")

    version = subprocess.run([binary, "version"], stdout=subprocess.PIPE, text=True,
                             stderr=subprocess.DEVNULL).stdout.strip()
    print(f"binary:  {binary}\nversion: {version}\n"
          f"started: {datetime.now(timezone.utc):%Y-%m-%d %H:%M:%SZ}", flush=True)
    workspace = tempfile.mkdtemp(
        prefix="crd38-", dir="/dev/shm" if os.path.isdir("/dev/shm") else None)
    try:
        trials, summaries, errors = run_clusters(
            [(binary, arm, test, arguments.rounds, index) for test in tests for arm in ARMS
             for index in range(arguments.clusters)], workspace)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
    if arguments.keep:
        with open(arguments.keep, "w") as results:
            json.dump({"binary": binary, "version": version, "trials": trials,
                       "summaries": summaries, "errors": errors}, results, indent=1)

    print("\nWhat the primary knows about the round trip to the other live replica")
    for arm in ARMS:
        chosen = [item for item in summaries if item["arm"] == arm]
        if chosen:
            samples = [sample for item in chosen for sample in item["round_trips_us"]]
            measured = [int(change.split(".")[-1])
                        for item in chosen for change in item["measured"]]
            print(f"  {arm:<9}  {len(chosen)} clusters, {len(samples)} samples, median "
                  f"{statistics.median(samples):.0f} us; used for prepare_timeout: "
                  + (f"rtt={min(measured)} to {max(measured)} ticks ({len(measured)} changes)"
                     if measured else "never, rtt stays at 30 ticks = 300 ms"))

    print("\nHow long the slowest client waited, in ms (burst, restart: after the reconnection)")
    print(f"  {'test':<8}  {'cluster':<9}  trials     min  median     max  too long  "
          "lost messages  delay of later resends")
    counts = {}
    for kind in ("load", "burst", "restart", "baseline"):
        for arm in ARMS:
            chosen = [trial for trial in trials if (trial["arm"], trial["kind"]) == (arm, kind)]
            if not chosen:
                continue
            waited = [trial["waited"] * 1000 for trial in chosen]
            delays = [delay for trial in chosen for delay in trial["delays"]]
            lost = sorted(trial["lost"] for trial in chosen)
            verdict = ""
            if kind in SLOW:
                counts[arm, kind] = (sum(value > SLOW[kind] * 1000 for value in waited),
                                     len(chosen))
                verdict = "{}/{}".format(*counts[arm, kind])
            print(f"  {kind:<8}  {arm:<9}  {len(chosen):>6}  {min(waited):>6.0f}  "
                  f"{statistics.median(waited):>6.0f}  {max(waited):>6.0f}  {verdict:>8}  "
                  f"{f'{lost[0]} to {lost[-1]}' if lost[0] != lost[-1] else lost[0]:>13}  "
                  + (f"median {statistics.median(delays):.0f} ms" if delays else "no resend"))
    print(f"  view changes during the trials: {sum(trial['views'] for trial in trials)}")

    for kind in tests:
        for arm in ("2of3-cold", CONTROL):
            chosen = [trial for trial in trials if (trial["arm"], trial["kind"]) == (arm, kind)]
            if not chosen:
                continue
            slowest = max(chosen, key=lambda trial: trial["waited"])
            shown = []
            for line in slowest["lines"]:
                if "pipeline_prepare" in line or (not shown and not re.search(
                        "queue full" if kind == "load" else "on_connect", line)):
                    continue
                if "quorum" not in line or (shown and "waiting for replica" in shown[-1]):
                    shown.append(line)
            print(f"\n{kind}, {arm}: from the log of the primary in the slowest trial")
            print("\n".join("  " + line for line in shown[:13]))

    print()
    for error in errors:
        print("ERROR", error)
    reproduced = not errors
    for kind in tests:
        slow, total = (sum(values) for values in zip(
            *(counts.get((arm, kind), (0, 0)) for arm in ARMS if arm != CONTROL)))
        control_slow, control_total = counts.get((CONTROL, kind), (0, 0))
        if slow <= total / 2:
            result = "NOT REPRODUCED"
        elif control_slow:
            result = "UNDECIDED, the control was slow as well"
        else:
            result = "REPRODUCED"
        reproduced = reproduced and result == "REPRODUCED"
        print(f"{kind}: clients waited longer than {SLOW[kind]} s in {slow}/{total} trials of the "
              f"affected clusters and in {control_slow}/{control_total} trials of the control: "
              f"{result}")
    return 0 if reproduced else 1


if __name__ == "__main__":
    sys.exit(main())
