#!/usr/bin/env python3
"""
After a network outage heals, the primary makes clients wait for seconds before it resends the
second lost prepare, although its prepare timeout is 250 ms.

Black-box test. It uses only an unmodified `tigerbeetle` binary (`format`, `start`, `benchmark`)
and a TCP proxy on the replica-to-replica links. Nothing is injected into a replica.

One trial:
  1. Start a 3-replica cluster and run `tigerbeetle benchmark` against it: 8 clients, each with at
     most one request in flight.
  2. Kill one backup. The cluster keeps serving: primary + one backup is a replication quorum.
  3. Take the link between the primary and the remaining backup down (connections are closed and
     new ones are refused) while clients send requests, then bring it back.
  4. The primary resends the oldest lost prepare and it reaches its quorum. From that moment the
     link is known to be good and the timer has been reset. Measure how long the next one waits.

Workloads (--workload):
  steady  every client sends its next request 20 ms after a reply
  busy    every client sends its next request immediately, so the pipeline never drains
  quiet   every client sends one request during the outage and then pauses for 15 s

Reported per trial:
  first resend    primary's log: how soon the first lost prepare is resent when the outage begins.
                  Baseline: the timer was just started, so it runs for the configured 250 ms.
  last backoff    primary's log: interval set by the last backoff before "prepare_timeout reset".
  next prepare    primary's log: time from that reset until the next lost prepare has its quorum.
                  The timer was just reset, so about 250 ms is expected.
  timer used      primary's log: interval the timer really ran for after that reset, if it fired.
  ended by        what delivered it: the primary's timer, or the backup's own periodic repair.
  client stall    benchmark's log: longest period without a reply to any client, from the reset on.
  backlog cleared benchmark's log: time until every request already waiting at the reset is answered.

Usage:
  test_bugCR-D-37_backed_off_prepare_timeout.py --binary PATH [--workload steady] [--trials 6]

Data files go to --datadir (default /dev/shm). On a slow disk a prepare can take more than 250 ms
to be acknowledged without any network fault, which would make the timer fire on its own.
"""

import argparse
import calendar
import concurrent.futures
import json
import os
import re
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time

TICK_MS = 10
PREPARE_TIMEOUT_MS = 250  # src/vsr/replica.zig: `.after = ... (250 / constants.tick_ms)`
LATE_MS = 2 * PREPARE_TIMEOUT_MS  # Clearly not the configured interval, whatever the noise.
REPLICAS = 3
CLIENTS = 8  # As many as the primary's pipeline holds (constants.pipeline_prepare_queue_max).

WORKLOADS = {
    # name: (client pause after a reply [ms], outage [s])
    "steady": (20, 6),
    "busy": (0, 6),
    "quiet": (15_000, 15),  # All clients send again about 6 s before the link comes back.
}

# Debug lines worth keeping. grep drops the rest to keep the logs small.
KEEP = (
    " prepare_timeout|on_prepare_ok: quorum|abdicating|heartbeat|transition_to|on_connect: conn|"
    "jump_to_newer_op|repair: break|repair_prepare:|panic|error|listening|"
    r"on_repair: ignoring \(duplicate\)"
)


class Link:
    """TCP proxy for one replica-to-replica link. down() closes and refuses, up() listens again."""

    def __init__(self, listen, target):
        self.listen, self.target = listen, target
        self.lock = threading.Lock()
        self.sockets = set()
        self.listener = None
        self.up()

    def up(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(self.listen)
        listener.listen(16)
        with self.lock:
            self.listener = listener
        threading.Thread(target=self._accept, args=(listener,), daemon=True).start()

    def down(self):
        with self.lock:
            listener, self.listener = self.listener, None
            sockets, self.sockets = self.sockets, set()
        for s in ([listener] if listener else []) + list(sockets):
            try:
                s.shutdown(socket.SHUT_RDWR)  # Also wakes a thread blocked in accept()/recv().
            except OSError:
                pass
            s.close()

    def _accept(self, listener):
        while True:
            try:
                a, _ = listener.accept()
            except OSError:
                return
            try:
                b = socket.create_connection(self.target, timeout=2)
            except OSError:
                a.close()
                continue
            b.settimeout(None)
            for s in (a, b):
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self.lock:
                if self.listener is not listener:
                    a.close()
                    b.close()
                    return
                self.sockets |= {a, b}
            threading.Thread(target=self._pump, args=(a, b), daemon=True).start()
            threading.Thread(target=self._pump, args=(b, a), daemon=True).start()

    @staticmethod
    def _pump(src, dst):
        try:
            while data := src.recv(1 << 18):
                dst.sendall(data)
        except OSError:
            pass
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def endpoints(index, count):
    """`count` endpoints for one trial. The address is unique to this process (Linux accepts all of
    127.0.0.0/8) and the ports are below the ephemeral range, so nothing else competes for them."""
    pid = os.getpid()
    host = f"127.{pid >> 16 & 255}.{pid >> 8 & 255}.{pid & 255}"
    return [(host, 20_000 + 32 * index + i) for i in range(count)]


def join(pairs):
    return "--addresses=" + ",".join(f"{host}:{port}" for host, port in pairs)


def parse(path):
    """Yields (unix seconds, line) for each log line, e.g. "2026-12-24 18:51:26.455Z debug..."."""
    second, base = None, 0
    with open(path, errors="replace") as f:
        for line in f:
            if line[23:25] != "Z ":
                continue
            if line[:19] != second:
                second = line[:19]
                base = calendar.timegm(time.strptime(second, "%Y-%m-%d %H:%M:%S"))
            yield base + int(line[20:23]) / 1000, line.rstrip("\n")


class Cluster:
    def __init__(self, args, logs, data, index):
        a = endpoints(index, 6)
        self.real = a[0:3]
        proxied = {(0, 1): a[3], (0, 2): a[4], (1, 2): a[5]}
        # A replica only dials replicas with a higher index, so one proxy per pair is enough.
        self.links = {pair: Link(proxy, self.real[pair[1]]) for pair, proxy in proxied.items()}
        self.log = [f"{logs}/r{i}.log" for i in range(REPLICAS)]
        self.processes = []
        for i in range(REPLICAS):
            addresses = [proxied[(i, j)] if j > i else self.real[j] for j in range(REPLICAS)]
            with open(self.log[i], "wb") as out:
                replica = subprocess.Popen(
                    [args.binary, "start", "--development", "--cache-grid=256MiB",
                     "--experimental", "--log-debug",  # --log-debug is refused without the former.
                     join(addresses), f"{data}/{i}.tigerbeetle"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                subprocess.Popen(["grep", "--line-buffered", "-aE", KEEP],
                                 stdin=replica.stderr, stdout=out, stderr=subprocess.DEVNULL)
            replica.stderr.close()
            self.processes.append(replica)

    def primary(self):
        """The replica whose prepare timeout was started last is the primary."""
        started = {i: t for i in range(REPLICAS) for t, line in parse(self.log[i])
                   if "prepare_timeout started" in line}
        return max(started, key=started.get)

    def link(self, a, b):
        return self.links[(min(a, b), max(a, b))]

    def exited(self):
        return [i for i, p in enumerate(self.processes) if p.poll() is not None]

    def stop(self):
        for p in self.processes:
            if p.poll() is None:
                p.kill()
            p.wait()
        for link in self.links.values():
            link.down()


def trial(args, index):
    logs = f"{args.workdir}/{args.label}-{args.workload}-{index}"
    shutil.rmtree(logs, ignore_errors=True)
    os.makedirs(logs)
    data = tempfile.mkdtemp(prefix="tb-prepare-timeout-", dir=args.datadir)
    try:
        return run_trial(args, logs, data, index)
    finally:
        shutil.rmtree(data, ignore_errors=True)


def run_trial(args, logs, data, index):
    pause_ms, outage = WORKLOADS[args.workload]
    formats = [
        subprocess.Popen(
            [args.binary, "format", "--cluster=0", f"--replica={i}",
             f"--replica-count={REPLICAS}", "--development", f"{data}/{i}.tigerbeetle"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for i in range(REPLICAS)
    ]
    assert all([p.wait(timeout=60) == 0 for p in formats]), "format failed"

    cluster, load = Cluster(args, logs, data, index), None
    try:
        with open(f"{logs}/load.log", "wb") as out:
            load = subprocess.Popen(
                [args.binary, "benchmark", join(cluster.real), f"--clients={CLIENTS}",
                 # --development lowers the request size limit, so set up few accounts.
                 "--account-count=100", "--account-batch-count=100",
                 "--transfer-batch-count=10", "--transfer-count=1000000000",
                 f"--transfer-batch-delay={pause_ms}ms", "--print-batch-timings"],
                stdin=subprocess.DEVNULL, stdout=out, stderr=out)
        deadline = time.time() + 60
        while not any("(benchmark): batch " in line for _, line in parse(f"{logs}/load.log")):
            assert not cluster.exited(), f"replica(s) {cluster.exited()} exited during startup"
            assert time.time() < deadline, "no client traffic after 60 s"
            time.sleep(0.25)
        time.sleep(5)  # Healthy period, long enough for the primary to learn the RTT.

        primary = cluster.primary()
        survivor, victim = [i for i in range(REPLICAS) if i != primary]
        cluster.processes[victim].send_signal(signal.SIGKILL)
        for other in (primary, survivor):
            cluster.link(victim, other).down()  # Nothing listens on a dead host.
        time.sleep(1.5)

        t_down = time.time()
        cluster.link(primary, survivor).down()
        time.sleep(outage)
        cluster.link(primary, survivor).up()
        t_up = time.time()
        time.sleep(args.observe)
        assert cluster.exited() == [victim], f"replica(s) {cluster.exited()} exited"
        assert load.poll() is None, f"the load generator exited with {load.returncode}"
    finally:
        if load is not None:
            load.kill()
            load.wait()
        cluster.stop()
    result = analyse(logs, cluster.log[primary], t_down, t_up)
    return dict(primary=primary, survivor=survivor, victim=victim, **result)


AFTER = re.compile(r"prepare_timeout after=(\d+)\.\.(\d+) \(rtt=(\d+) .*attempts=(\d+)")
BATCH = re.compile(r"\(benchmark\): batch \d+: \d+ tx in (\d+) ms")


def analyse(logs, primary_log, t_down, t_up):
    r = dict.fromkeys(("rtt_ms", "first_resend_ms", "attempts", "up_to_quorum_ms",
                       "last_backoff_ms", "timer_used_ms", "next_prepare_ms", "ended_by",
                       "client_stall_ms", "backlog_ms"))
    ms = lambda seconds: round(seconds * 1000)
    t_armed = t_quorum = t_reset = t_done = None
    interval = attempts = None  # As last logged by Timeout.backoff().
    fired = False
    excerpt = []
    for t, line in parse(primary_log):
        if m := AFTER.search(line):
            if t_reset is not None and t_done is None and r["timer_used_ms"] is None:
                r["timer_used_ms"] = int(m[1]) * TICK_MS
            interval, attempts = int(m[2]) * TICK_MS, int(m[4])
            r["rtt_ms"] = int(m[3]) * TICK_MS
        is_fired = "prepare_timeout fired" in line
        is_progress = "prepare_timeout reset" in line or "prepare_timeout stopped" in line
        if t < t_up:
            if "prepare_timeout started" in line or "prepare_timeout reset" in line:
                t_armed = t
            elif is_fired and t >= t_down and r["first_resend_ms"] is None:
                r["first_resend_ms"] = ms(t - t_armed)
            continue
        if t_done is None:
            excerpt.append(line)
        if t_quorum is None:
            if "on_prepare_ok: quorum" in line:
                t_quorum = t
        elif t_reset is None:
            if "prepare_timeout reset" in line:
                t_reset, r["last_backoff_ms"], r["attempts"] = t, interval, attempts
        elif t_done is None:
            if is_fired:
                fired = True
            elif is_progress:
                t_done = t
    with open(f"{logs}/excerpt.log", "w") as f:
        f.write("\n".join(excerpt) + "\n")
    if t_reset is None or t_done is None:
        return r
    r["up_to_quorum_ms"] = ms(t_quorum - t_up)
    r["next_prepare_ms"] = ms(t_done - t_reset)
    r["ended_by"] = "timer" if fired else "backup repair"

    replies = [(t, int(m[1]) / 1000) for t, line in parse(f"{logs}/load.log")
               if (m := BATCH.search(line))]
    # Another process logs the replies with 1 ms resolution: allow 5 ms of slack.
    times = [t_reset] + sorted(t for t, _ in replies if t >= t_reset - 0.005)
    waiting = [t for t, latency in replies if t >= t_reset - 0.005 and t - latency < t_reset]
    if len(times) > 1:
        # Only until the backlog is cleared: later pauses are the clients' own.
        cleared = max(waiting) if waiting else times[1]
        times = [t for t in times if t <= cleared]
        r["client_stall_ms"] = ms(max((b - a for a, b in zip(times, times[1:])), default=0))
        r["backlog_ms"] = ms(cleared - t_reset)
    return r


COLUMNS = (("first resend", "first_resend_ms"), ("link up->quorum", "up_to_quorum_ms"),
           ("attempts", "attempts"), ("last backoff", "last_backoff_ms"),
           ("next prepare", "next_prepare_ms"), ("ended by     ", "ended_by"),
           ("timer used", "timer_used_ms"),
           ("client stall", "client_stall_ms"), ("backlog cleared", "backlog_ms"))


def main():
    p = argparse.ArgumentParser(formatter_class=argparse.RawDescriptionHelpFormatter,
                                description=__doc__)
    p.add_argument("--binary", required=True)
    p.add_argument("--workload", choices=WORKLOADS, default="steady")
    p.add_argument("--trials", type=int, default=6)
    p.add_argument("--parallel", type=int, default=6)
    p.add_argument("--observe", type=float, default=20, help="seconds observed after the outage")
    p.add_argument("--label", default="run")
    p.add_argument("--workdir", default="/tmp/tigerbeetle-prepare-timeout", help="for logs")
    p.add_argument("--datadir", default="/dev/shm" if os.path.isdir("/dev/shm") else None)
    args = p.parse_args()
    args.binary = os.path.abspath(args.binary)
    os.makedirs(args.workdir, exist_ok=True)

    version = subprocess.run([args.binary, "version"], capture_output=True, text=True).stdout
    pause_ms, outage = WORKLOADS[args.workload]
    print(f"{version.strip()} ({args.label})\n"
          f"workload={args.workload}: {CLIENTS} clients, pause after a reply={pause_ms} ms, "
          f"link outage={outage} s; configured prepare timeout={PREPARE_TIMEOUT_MS} ms")
    print("trial  " + "  ".join(name for name, _ in COLUMNS))
    results, failed = [], 0
    with concurrent.futures.ThreadPoolExecutor(args.parallel) as pool:
        futures = [pool.submit(trial, args, i) for i in range(args.trials)]
        for i, future in enumerate(futures):
            try:
                r = future.result()
            except Exception as e:  # Reported, and never counted as a result.
                failed += 1
                print(f"{i:5}  FAILED: {e!r}")
                continue
            results.append(r)
            cells = []
            for name, key in COLUMNS:
                v = "-" if r[key] is None else f"{r[key]} ms" if key.endswith("_ms") else str(r[key])
                cells.append(v.rjust(len(name)))
            print(f"{i:5}  " + "  ".join(cells), flush=True)
    with open(f"{args.workdir}/{args.label}-{args.workload}.json", "w") as f:
        json.dump(results, f, indent=1)

    measured = [r for r in results if r["client_stall_ms"] is not None]
    if not measured:
        print("RESULT: no trial produced a measurement")
        return 2
    median = lambda key: statistics.median(r[key] for r in measured if r[key] is not None)
    late = [r for r in measured
            if r["last_backoff_ms"] > PREPARE_TIMEOUT_MS and r["next_prepare_ms"] > LATE_MS
            and r["client_stall_ms"] > LATE_MS]
    print("median: " + ", ".join(f"{name.strip()}={median(key):.0f} ms" for name, key in COLUMNS
                                 if key.endswith("_ms") and key != "timer_used_ms"))
    print(f"max:    client stall={max(r['client_stall_ms'] for r in measured)} ms")
    print(f"RESULT: in {len(late)}/{args.trials} trials the next lost prepare waited, and no client got "
          f"a reply, for more than {LATE_MS} ms after the timer was reset"
          + (f" ({failed} trials failed to run)" if failed else ""))
    return 1 if late else 0


if __name__ == "__main__":
    sys.exit(main())
