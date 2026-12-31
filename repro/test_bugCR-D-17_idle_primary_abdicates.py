#!/usr/bin/env python3
"""A healthy, idle TigerBeetle primary steps down although its clock is synchronized.

Black box. Real `tigerbeetle` processes on localhost and the stock command-line client. No source
change, no fault injection, no failpoint. The only things this script does are: start and stop
replicas, run clients, and read the logs that the replicas print.

Sequence of the affected runs:
  1. An established cluster is restarted (time 0).
  2. While the clock of the new primary is not synchronized yet (at least the first second after its
     election), a client sends a request and gives up after its own deadline. The primary drops the
     request.
  3. The clock of the primary synchronizes. The cluster is healthy. Nobody sends a request.
  4. 10 s after the dropped request the primary abdicates, and the cluster changes the view.
  5. A late client sends a request.

Runs (each one is a cluster of its own, they run side by side):
  public-3          3 replicas, all up. Everything follows a fixed schedule, nothing is observed to
                    time it: the client of step 2 starts at 1.3 s and gives up after 1.35 s, the late
                    client starts at 15.5 s.
  public-6-down1    as public-3 with 6 replicas, one of them down: the one whose turn as primary comes
                    next. The client of step 2 starts at 1.9 s: this cluster elects its primary later.
  timed-3           as public-3, but the client of step 2 starts when the log shows that a primary is
  timed-6-down1     elected, and the late client starts when the log shows the view change.
  health-3          as timed-3, but the late client starts as soon as the primary abdicates. The
                    primary serves it in the same view: it was able to work all the time.
Controls, with a fixed schedule:
  served-3          as public-3 and public-6-down1, but the first client starts at 5 s, when the clock
  served-6-down1    is synchronized.
  dropped-served-3  as public-3, with one more client at 5 s.

The schedule of the public runs can miss step 2 when the replicas start faster or slower than usual.
Then nothing is dropped, or a request is served afterwards, and the run counts as not reproduced.

Usage: test_bugCR-D-17_idle_primary_abdicates.py --binary path/to/tigerbeetle --logs new-directory
A replica needs about 1.1 GiB in /dev/shm (see --dir) and 1.5 GiB of memory. All runs side by side are
63 replicas. For a small machine: --only public-3-0 has 3 replicas and shows the bug.

Exit status: 0 = the bug reproduced in at least one public run and no control abdicated. 1 = otherwise.
"""
import argparse
import concurrent.futures
import datetime
import json
import os
import pathlib
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

LIFETIME = 75  # Seconds. No process outlives this, even if this script is killed.
PATTERNS = {
    "dropped": "on_request: dropping (clock not synchronized)",
    "synchronized": ": synchronized: accuracy=",
    "abdicating": "on_primary_abdicate_timeout: abdicating",
    "heartbeat_lost": "tick_normal_heartbeat_fault: heartbeat lost",
    "exit_quorum": " quorum received (replicas=",
    "view_change": ": transition_to_view_change_status: ",
    "normal": ": transition_to_normal_from_",
    "timer": ": primary_abdicate_timeout ",  # Only with --log-debug.
}
LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3})Z ")
ports_lock = threading.Lock()
ports_used = set()


def ports_allocate(count):
    ports = []
    with ports_lock:
        while len(ports) < count:
            port = random.randrange(20000, 32000)  # Below the ephemeral range.
            if port in ports_used:
                continue
            with socket.socket() as probe:
                try:
                    probe.bind(("127.0.0.1", port))
                except OSError:
                    continue
            ports_used.add(port)
            ports.append(port)
    return ports


class Event:
    def __init__(self, time_, replica, kind, text):
        self.time, self.replica, self.kind, self.text = time_, replica, kind, text


class Cluster:
    def __init__(self, options, name, count, debug=False):
        self.binary, self.name, self.count, self.debug = options.binary, name, count, debug
        self.dir = pathlib.Path(options.work) / name
        self.dir.mkdir()
        self.addresses = ",".join(str(port) for port in ports_allocate(count))
        self.processes, self.generation, self.offsets, self.events = {}, 0, {}, []
        self.time_start = 0.0

    def format(self):
        formats = [
            subprocess.Popen(
                [self.binary, "format", "--cluster=0", f"--replica={i}",
                 f"--replica-count={self.count}", "--development", f"{i}.tigerbeetle"],
                cwd=self.dir, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)
            for i in range(self.count)
        ]
        assert [process.wait(30) for process in formats] == [0] * self.count

    def start(self, replicas):
        self.generation += 1
        self.offsets, self.events, self.time_start = {}, [], time.time()
        debug = ["--experimental", "--log-debug"] if self.debug else []
        for i in replicas:
            with open(self.log(i), "wb") as log:
                self.processes[i] = subprocess.Popen(
                    ["timeout", "-k", "1", str(LIFETIME), self.binary, "start", *debug,
                     "--development", f"--addresses={self.addresses}", f"{i}.tigerbeetle"],
                    cwd=self.dir, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
            self.offsets[i] = 0

    def stop(self):
        for process in self.processes.values():
            process.terminate()  # `timeout` forwards the signal to the replica.
        for process in self.processes.values():
            process.wait(10)
        self.processes = {}

    def log(self, replica):
        return self.dir / f"start{self.generation}-replica{replica}.log"

    def poll(self):
        """Reads the new lines of all logs."""
        for i in self.offsets:
            with open(self.log(i), "rb") as log:
                log.seek(self.offsets[i])
                data = log.read()
            data = data[: data.rfind(b"\n") + 1]
            self.offsets[i] += len(data)
            for line in data.decode(errors="replace").splitlines():
                for kind, pattern in PATTERNS.items():
                    if pattern in line and (match := LINE.match(line)):
                        stamp = datetime.datetime.strptime(match[1], "%Y-%m-%d %H:%M:%S.%f")
                        stamp = stamp.replace(tzinfo=datetime.timezone.utc).timestamp()
                        self.events.append(Event(stamp, i, kind, line))
        self.events.sort(key=lambda event: event.time)
        dead = [i for i, process in self.processes.items() if process.poll() is not None]
        assert not dead, f"{self.name}: replicas {dead} are not running"

    def find(self, kind, replica=None, after=0.0):
        return [event for event in self.events if event.kind == kind and event.time >= after
                and replica in (None, event.replica)]

    def wait(self, limit, predicate):
        """Waits until the predicate returns something, at most until the time `limit`."""
        while True:
            self.poll()
            result = predicate()
            if result or time.time() >= limit:
                return result
            time.sleep(0.02)

    def primaries(self):
        """All primaries since the start: (replica, view, event)."""
        return [(event.replica, int(re.search(r"view=(?:\d+\.\.)?(\d+)", event.text)[1]), event)
                for event in self.find("normal") if event.text.endswith(" primary")]

    def ready(self):
        """A primary is elected and its clock is synchronized."""
        primaries = self.primaries()
        return primaries and self.find("synchronized", replica=primaries[-1][0])

    def client(self, account, deadline=20.0, at=0.0):
        """One client, one request. The client is killed when its deadline expires."""
        time.sleep(max(0.0, self.time_start + at - time.time()))
        begin = time.time()
        process = subprocess.Popen(
            [self.binary, "repl", "--cluster=0", f"--addresses={self.addresses}",
             f"--command=create_accounts id={account} code=10 ledger=700;"],
            cwd=self.dir, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        try:
            served = process.wait(deadline) == 0
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            served = False
        return {"served": served, "start": round(begin - self.time_start, 3),
                "seconds": round(time.time() - begin, 3)}


def run(cluster, delay):
    time.sleep(delay)  # Do not start all processes at the same moment.
    kind = cluster.name.split("-")[0]
    replicas = range(cluster.count)
    down = {3} if cluster.count == 6 else set()  # See step 1.

    # An established cluster: it has elected a primary (replica 1, view 1) and served a request.
    cluster.format()
    cluster.start(replicas)
    assert cluster.wait(time.time() + 20, cluster.ready), "no primary"
    assert cluster.client(account=1)["served"], "the cluster does not work"

    # 1. Restart. The next view is 2, so the primary is replica 2. After that it is replica 3's turn.
    cluster.stop()
    cluster.start(i for i in replicas if i not in down)

    clients = {}
    if kind in ("public", "served", "dropped"):  # Only the schedule, the logs are not used.
        if kind != "served":
            clients["first"] = cluster.client(
                account=2, deadline=1.35, at=1.3 if cluster.count == 3 else 1.9)
        if kind != "public":
            clients["served"] = cluster.client(account=3, deadline=1.35, at=5.0)
        clients["late"] = cluster.client(account=4, at=15.5 if kind == "public" else 19.5)
    else:
        assert cluster.wait(time.time() + 20, cluster.primaries), "no primary"
        clients["first"] = cluster.client(account=2, deadline=0.85)
        abdicating = cluster.wait(time.time() + 13, lambda: cluster.find("abdicating"))
        if abdicating and kind == "timed":
            cluster.wait(time.time() + 6,
                         lambda: cluster.find("view_change", after=abdicating[0].time))
        clients["late"] = cluster.client(account=4)
        if kind == "health":
            time.sleep(4)
    time.sleep(0.3)

    # Everything below only evaluates the logs.
    cluster.poll()
    primaries = cluster.primaries()
    primary, view, _ = primaries[0]
    drops = cluster.find("dropped", replica=primary)
    abdicating = cluster.find("abdicating")
    result = {
        "run": cluster.name, "clients": clients, "primary": primary, "view": view,
        "dropped": len(drops), "abdicated": bool(abdicating),
        "primary_final": primaries[-1][0], "view_final": primaries[-1][1],
    }
    if kind != "served" and not drops:
        result["note"] = "nothing was dropped"
    elif kind != "served" and clients["first"]["served"]:
        result["note"] = "the first client was served after the drop"
    if abdicating:
        zero = abdicating[0]
        synchronized = cluster.find("synchronized", replica=zero.replica)
        result["after_drop_s"] = round(zero.time - drops[0].time, 3)
        result["after_synchronized_s"] = round(zero.time - synchronized[-1].time, 3)
        changes = cluster.find("view_change", after=zero.time)
        if changes and result["view_final"] > view:
            result["without_primary_s"] = round(primaries[-1][2].time - changes[0].time, 3)
    # The primary that dropped the request stepped down after its clock was synchronized.
    result["reproduced"] = (bool(drops) and bool(abdicating) and abdicating[0].replica == primary
                            and result["after_synchronized_s"] > 0 and result["view_final"] > view)
    if cluster.debug and drops and not abdicating:
        stops = [e for e in cluster.find("timer", primary, drops[-1].time) if "stopped" in e.text]
        if stops:
            result["note"] = (f"a prepare stopped the timer "
                              f"{stops[0].time - drops[-1].time:.3f}s after the last drop")

    # The decisive lines of the logs.
    timeline, seen = [], set()
    for event in cluster.events:
        if event.kind in ("dropped", "heartbeat_lost") and (event.replica, event.kind) in seen:
            continue
        if event.kind == "timer" and event.replica != primary:
            continue
        seen.add((event.replica, event.kind))
        timeline.append(f"+{event.time - cluster.time_start:7.3f}s {event.text}")
    result["timeline"] = timeline
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", required=True)
    parser.add_argument("--logs", required=True, help="the logs of the replicas are kept here")
    parser.add_argument("--only", default="", help="only the runs whose name starts with this")
    parser.add_argument("--dir", default="/dev/shm", help="for the data files, deleted at the end")
    options = parser.parse_args()
    options.binary = os.path.abspath(options.binary)
    options.work = tempfile.mkdtemp(prefix="tb-idle-primary-", dir=options.dir)

    counts = {"public-3": 4, "public-6-down1": 3, "timed-3": 1, "timed-6-down1": 1, "health-3": 1,
              "served-3": 1, "served-6-down1": 2, "dropped-served-3": 2}
    plan = [f"{name}-{i}" for name, count in counts.items() for i in range(count)
            if name.startswith(options.only)]
    clusters, results = [], []
    try:
        with concurrent.futures.ThreadPoolExecutor(len(plan)) as pool:
            futures = {}
            for index, name in enumerate(plan):
                cluster = Cluster(options, name, count=6 if "-6-" in name else 3,
                                  debug=name in ("timed-3-0", "public-6-down1-0"))
                clusters.append(cluster)
                futures[pool.submit(run, cluster, index * 1.1)] = name
            for future in concurrent.futures.as_completed(futures):
                try:
                    results.append(future.result())
                except Exception as error:  # Counts as not reproduced.
                    results.append({"run": futures[future], "error": repr(error)})
    finally:
        for cluster in clusters:
            cluster.stop()
        logs = pathlib.Path(options.logs)
        for cluster in clusters:
            (logs / cluster.name).mkdir(parents=True, exist_ok=True)
            for log in cluster.dir.glob("*.log"):
                shutil.copy(log, logs / cluster.name / log.name)
        shutil.rmtree(options.work)

    results.sort(key=lambda result: plan.index(result["run"]))
    (logs / "results.json").write_text(json.dumps(results, indent=1))
    for name in ("public-6-down1", "timed-3"):
        for result in [r for r in results if r["run"].startswith(name) and r.get("reproduced")][:1]:
            print(f"=== {result['run']}: log lines of the replicas (time since the restart)")
            print("\n".join(result["timeline"]), end="\n\n")
    print(f"{'run':18} {'dropped':>7} {'abdicated':>9} {'after the drop':>14}"
          f" {'after clock sync':>16} {'view':>5} {'no primary':>10} {'late client':>17}  bug")
    for r in results:
        if "error" in r:
            print(f"{r['run']:18} {r['error']}")
            continue
        seconds = {key: f"{r[key]:.3f}s" if key in r else "-"
                   for key in ("after_drop_s", "after_synchronized_s", "without_primary_s")}
        late = r["clients"]["late"]
        late = f"{'served' if late['served'] else 'NOT SERVED'} in {late['seconds']:.3f}s"
        print(f"{r['run']:18} {r['dropped']:>7} {'yes' if r['abdicated'] else 'no':>9}"
              f" {seconds['after_drop_s']:>14} {seconds['after_synchronized_s']:>16}"
              f" {r['view']:>2}..{r['view_final']} {seconds['without_primary_s']:>10} {late:>17}"
              f"  {'REPRODUCED' if r['reproduced'] else 'no'}"
              f"{' (' + r['note'] + ')' if 'note' in r else ''}")

    def batch(*prefixes):
        return [r for r in results if r["run"].startswith(prefixes)]

    public, timed = batch("public"), batch("timed")
    controls = batch("served", "dropped")
    print()
    for title, runs in (("Public API", public), ("Controlled timing", timed)):
        print(f"{title}: {sum(r.get('reproduced', False) for r in runs)}/{len(runs)} reproduced")
    abdicated = sum(r.get("abdicated", True) for r in controls)
    print(f"Controls: {abdicated}/{len(controls)} abdicated")
    return 0 if any(r.get("reproduced") for r in public) and not abdicated else 1


if __name__ == "__main__":
    sys.exit(main())
