#!/usr/bin/env python3
"""
A TigerBeetle cluster starts its upgrade although one replica is stopped and no longer has the new release.

The primary may only upgrade when all replicas have the new release (quorums().upgrade == replica_count,
src/vsr.zig:1257-1261). It counts what every replica advertised in its last ping (src/vsr/replica.zig:4031-4041).
That record never expires (src/vsr/replica.zig:1867-1891), so it also counts a replica that stopped after the ping and
that has the old binary again.

The test drives real `tigerbeetle` processes (two release binaries, TCP on localhost) with the steps of an operator:
`mv` of the new binary into place (docs/operating/upgrading.md), stop (SIGTERM), start, and requests of the REPL.
Nothing in TigerBeetle is modified, no internal state is touched.

  X = the backup that is rolled back, P = the primary, Y = the other replicas

  bug        X gets the new binary and advertises it; X stops; X gets the old binary back; P and Y get the new binary.
             Then X starts again.
  fresh      control: the same steps, but X starts again *before* P and Y get the new binary.
  never      control: X stops without ever having had the new binary; P and Y get the new binary.
  keep       X stops but keeps the new binary; P and Y get the new binary. Then X starts again.
  two        the steps of `bug` in a cluster of two replicas.
  two-fresh  the steps of `fresh` in a cluster of two replicas.
  running    the steps of `bug`, but X already runs again (with the old binary) when P decides. X starts shortly before
             the upgrade timeout of P, so that its first ping (after 1 s) comes too late. Only the time at which the
             operator starts X is controlled. Uses --experimental --log-debug to see the timers.

Usage:
  test_bugMC-18_upgrade_counts_stopped_replica.py --old BINARY --new BINARY [--logs DIR] [--jobs N] [--gap SECONDS]
                                                  [--away SECONDS] [--client-timeout SECONDS] [--replica-count N]
                                                  SCENARIO[:TRIALS]...

BINARY is a multiversion binary, for example of https://github.com/tigerbeetle/tigerbeetle/releases (0.18.1 and 0.18.2).
A cluster of three needs about 11 GiB of memory (data files are in /dev/shm) and one minute.

Exit status: 1 if a cluster upgraded without X, 0 if none did, 2 if a run was not conclusive.
"""

import argparse
import calendar
import concurrent.futures
import ctypes
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback

PING_INTERVAL = 1.0  # ping_timeout, src/vsr/replica.zig:1357
UPGRADE_INTERVAL = 5.0  # upgrade_timeout, src/vsr/replica.zig:1437
CONTROL_WAIT = 4 * UPGRADE_INTERVAL + 1  # how long a control watches for an upgrade that must not start
CLIENT_TIMEOUT = 12.0  # --client-timeout; a view change after a stopped primary takes about 5 s

TIMESTAMP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.(\d{3})Z ")
INTERESTING = re.compile(
    r"on_upgrade_timeout: upgrading|release_transition:|release_execute: release|executing (current|internal) release"
    r"|info\(main\): release=|superblock release=|panic: |binary change detected"
    r"|releases_bundled new:|transition_to_normal_from_\w+: .*(primary|backup)$"
)
print_lock = threading.Lock()


class Inconclusive(Exception):
    pass


def release_of(binary):
    out = subprocess.run([binary, "version"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    return re.search(r"TigerBeetle version (\S+?)(\+|\s|$)", out.stdout + out.stderr).group(1)


def die_with_parent():
    ctypes.CDLL(None).prctl(1, signal.SIGKILL)


class Cluster:
    def __init__(self, directory, old, new, count, debug=False):
        self.directory, self.count, self.debug = directory, count, debug
        self.binaries = {"old": old, "new": new}
        self.release = {"old": release_of(old), "new": release_of(new)}
        self.processes = [None] * count
        self.events = []  # (time, who, text): what the test did
        self.zero = time.time()
        sockets = [socket.socket() for _ in range(count)]
        for s in sockets:
            s.bind(("127.0.0.1", 0))
        self.addresses = ",".join(f"127.0.0.1:{s.getsockname()[1]}" for s in sockets)
        for s in sockets:
            s.close()
        for i in range(count):
            os.makedirs(self.path(i))
            shutil.copy2(old, self.path(i, "tigerbeetle"))
            open(self.path(i, "log"), "w").close()

        def format_replica(i):
            subprocess.run(
                [self.path(i, "tigerbeetle"), "format", "--cluster=0", f"--replica={i}", f"--replica-count={count}",
                 self.path(i, "data")], stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=60)
        with concurrent.futures.ThreadPoolExecutor(count) as pool:
            list(pool.map(format_replica, range(count)))

    def path(self, i, name=""):
        return os.path.join(self.directory, f"r{i}", name)

    def note(self, text):
        self.events.append((time.time(), "--", text))

    # Steps of an operator.

    def start(self, i):
        self.note(f"start R{i}")
        options = ["--experimental", "--log-debug"] if self.debug else []
        with open(self.path(i, "log"), "a") as log:
            self.processes[i] = subprocess.Popen(
                [self.path(i, "tigerbeetle"), "start", f"--addresses={self.addresses}", "--cache-grid=256MiB", *options,
                 self.path(i, "data")],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, preexec_fn=die_with_parent)

    def stop(self, i):
        self.note(f"stop R{i} (SIGTERM)")
        self.processes[i].terminate()
        self.processes[i].wait(10)

    def install(self, i, which):
        """The documented procedure: put the binary on the same file system, then mv."""
        self.note(f"mv the {which} binary ({self.release[which]}) into place on R{i}")
        shutil.copy2(self.binaries[which], self.path(i, "tigerbeetle-next"))
        os.utime(self.path(i, "tigerbeetle-next"))
        os.rename(self.path(i, "tigerbeetle-next"), self.path(i, "tigerbeetle"))

    def client(self, command, expect, timeout=None):
        """One request of a client of the old release. Returns the seconds until the reply, or None."""
        timeout = timeout or CLIENT_TIMEOUT
        begin = time.time()
        try:
            out = subprocess.run(
                [self.binaries["old"], "repl", "--cluster=0", f"--addresses={self.addresses}", f"--command={command}"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, preexec_fn=die_with_parent)
            if expect not in out.stdout:
                raise Inconclusive(f"client: unexpected reply: {out.stdout[-300:]} {out.stderr[-300:]}")
            seconds = time.time() - begin
        except subprocess.TimeoutExpired:
            seconds = None
        self.note(f"client: {command.split(' ')[0]}: " +
                  (f"reply after {seconds:.1f} s" if seconds is not None else f"NO REPLY within {timeout:.0f} s"))
        return seconds

    # What the logs show.

    def size(self, i):
        return os.path.getsize(self.path(i, "log"))

    def lines(self, i, position=0):
        with open(self.path(i, "log"), "rb") as log:
            log.seek(position)
            moment = None
            for line in log.read().decode(errors="replace").splitlines():
                match = TIMESTAMP.match(line)
                if match:
                    moment = calendar.timegm(time.strptime(match[1], "%Y-%m-%d %H:%M:%S")) + int(match[2]) / 1000
                yield moment, line

    def find(self, i, pattern, position=0):
        return [(moment, line) for moment, line in self.lines(i, position) if re.search(pattern, line)]

    def wait(self, i, pattern, timeout, position=0, required=True):
        deadline = time.time() + timeout
        while True:
            found = self.find(i, pattern, position)
            if found:
                return found[0]
            if time.time() > deadline:
                if required:
                    raise Inconclusive(f"R{i}: no {pattern!r} within {timeout} s")
                return None
            time.sleep(0.05)

    def wait_exit(self, i, timeout):
        """The exit status, or None if the replica still runs."""
        try:
            status = self.processes[i].wait(timeout)
            self.note(f"R{i} exited by itself: status {status}")
            return status
        except subprocess.TimeoutExpired:
            return None

    def up(self):
        for i in range(self.count):
            self.start(i)
        self.wait_normal()
        self.client("create_accounts id=1 code=10 ledger=700, id=2 code=10 ledger=700;", "created", 30) or fail_start()
        primaries = [(self.find(i, r"transition_to_normal_from_view_change_status: .* primary$") or [(0, "")])[-1][0]
                     for i in range(self.count)]
        primary = primaries.index(max(primaries))
        backups = [i for i in range(self.count) if i != primary]
        return backups[0], primary, backups[1:]

    def wait_normal(self):
        for i in range(self.count):
            self.wait(i, r"transition_to_normal_from_view_change_status", 40)

    def upgraded(self, i, position=0):
        return self.find(i, rf"info\(main\): release={re.escape(self.release['new'])}$", position)

    def advertises(self, i, position):
        """i has read the new binary, and at least two of its pings have been sent since."""
        self.wait(i, rf"releases_bundled new: .*\b{re.escape(self.release['new'])}\b", 10, position)
        time.sleep(2.5 * PING_INTERVAL)

    def decision(self, replicas, positions, timeout):
        """The log line of the primary that starts the upgrade."""
        deadline = time.time() + timeout
        while True:
            for i in replicas:
                found = self.find(i, r"on_upgrade_timeout: upgrading from release=", positions[i])
                if found:
                    return i, found[0]
            if time.time() > deadline:
                return None
            time.sleep(0.05)

    def timeline(self):
        entries = [(moment, who, text) for moment, who, text in self.events]
        for i in range(self.count):
            entries += [(moment or self.zero, f"R{i}", line) for moment, line in self.lines(i)
                        if INTERESTING.search(line)]
        entries.sort(key=lambda entry: entry[0])
        return [f"  {moment - self.zero:7.3f}  {who}  {text}" for moment, who, text in entries]

    def close(self):
        for process in self.processes:
            if process and process.poll() is None:
                process.kill()
        for process in self.processes:
            if process:
                process.wait()


def fail_start():
    raise Inconclusive("the cluster did not start")


def install_and_wait(c, replicas):
    positions = [c.size(i) for i in range(c.count)]
    for i in replicas:
        c.install(i, "new")
    for i in replicas:
        c.wait(i, rf"releases_bundled new: .*\b{re.escape(c.release['new'])}\b", 10, positions[i])
    return positions


def failed_starts(c, x, times, timeout=45):
    """Starts X with the binary it has. Returns how often it ended because of the missing release."""
    count = 0
    for _ in range(times):
        position = c.size(x)
        c.start(x)
        status = c.wait_exit(x, timeout)
        missing = c.find(x, rf"release {re.escape(c.release['new'])} is not available", position)
        if status is None:
            break
        if status == 0 or not missing:
            raise Inconclusive(f"R{x} ended for another reason (status {status})")
        count += 1
    return count


def one_more_failure(c, y):
    """Stops one more replica. A cluster of three with three usable replicas survives that."""
    c.stop(y)
    return c.client("lookup_accounts id=1;", '"id": "1"')


def scenario_bug(c, result, gap, _):
    x, p, others = c.up()
    position = c.size(x)
    c.install(x, "new")
    c.advertises(x, position)
    c.stop(x)
    stopped = time.time()
    c.install(x, "old")
    time.sleep(gap)
    positions = install_and_wait(c, [p, *others])

    found = c.decision([p, *others], positions, CONTROL_WAIT)
    result["upgrade started without X"] = bool(found)
    if not found:
        # The expected behavior: X is awaited, and can come back as it is.
        c.start(x)
        time.sleep(3)
        result["X starts with its binary"] = c.processes[x].poll() is None
        result["reply with one more replica down"] = one_more_failure(c, others[0]) is not None
        return
    result["silence of X at the decision"] = f"{found[1][0] - stopped:.1f} s"
    for i in (p, *others):
        c.wait(i, rf"info\(main\): release={re.escape(c.release['new'])}$", 40, positions[i])
    c.client("lookup_accounts id=1;", '"id": "1"', 30)

    result["failed starts of X"] = f"{failed_starts(c, x, 3)}/3"
    result["X starts with its binary"] = c.processes[x].poll() is None
    if c.count == 3:
        result["reply with one more replica down"] = one_more_failure(c, others[0]) is not None

    # The only way out: the new binary on X as well.
    position = c.size(x)
    c.install(x, "new")
    c.start(x)
    c.wait(x, rf"info\(main\): release={re.escape(c.release['new'])}$", 40, position)
    result["reply after the new binary is on X"] = c.client("lookup_accounts id=1;", '"id": "1"', 40) is not None


def scenario_fresh(c, result, *_):
    x, p, others = c.up()
    position = c.size(x)
    c.install(x, "new")
    c.advertises(x, position)
    c.stop(x)
    c.install(x, "old")
    position = c.size(x)
    c.start(x)
    c.wait(x, r"transition_to_normal_from_", 40, position)
    time.sleep(2.5 * PING_INTERVAL)
    positions = install_and_wait(c, [p, *others])

    found = c.decision(range(c.count), positions, CONTROL_WAIT)
    result["upgrade started without X"] = bool(found)
    result["X starts with its binary"] = c.processes[x].poll() is None
    if others:
        result["reply with one more replica down"] = one_more_failure(c, others[0]) is not None
        c.start(others[0])
    else:
        result["reply"] = c.client("lookup_accounts id=1;", '"id": "1"') is not None
    if found:
        return

    # The timers work: the upgrade starts as soon as X has the new release.
    positions = [c.size(i) for i in range(c.count)]
    c.install(x, "new")
    result["upgrade starts once X has the release"] = bool(c.decision(range(c.count), positions, 30))
    for i in range(c.count):
        c.wait(i, rf"info\(main\): release={re.escape(c.release['new'])}$", 40, positions[i])


def scenario_never(c, result, *_):
    x, p, others = c.up()
    c.stop(x)
    positions = install_and_wait(c, [p, *others])
    result["upgrade started without X"] = bool(c.decision([p, *others], positions, CONTROL_WAIT))
    position = c.size(x)
    c.start(x)
    c.wait(x, r"transition_to_normal_from_", 40, position)
    time.sleep(1)
    result["X starts with its binary"] = c.processes[x].poll() is None
    result["reply with one more replica down"] = one_more_failure(c, others[0]) is not None


def scenario_keep(c, result, *_):
    x, p, others = c.up()
    position = c.size(x)
    c.install(x, "new")
    c.advertises(x, position)
    c.stop(x)
    positions = install_and_wait(c, [p, *others])
    found = c.decision([p, *others], positions, CONTROL_WAIT)
    result["upgrade started without X"] = bool(found)
    if found:
        for i in (p, *others):
            c.wait(i, rf"info\(main\): release={re.escape(c.release['new'])}$", 40, positions[i])
    position = c.size(x)
    c.start(x)
    if found:
        recovered = c.wait(x, r"release_transition: .*reason=(commit_dispatch|sync)", 40, position, required=False)
        result["X catches up by itself"] = bool(recovered)
    else:
        result["upgrade starts once X is back"] = bool(c.decision([p, *others], positions, 30))
        for i in (p, *others):
            c.wait(i, rf"info\(main\): release={re.escape(c.release['new'])}$", 40, positions[i])
    time.sleep(4)
    result["X starts with its binary"] = c.processes[x].poll() is None
    result["reply with one more replica down"] = one_more_failure(c, others[0]) is not None


def scenario_two(c, result, gap, away):
    x, p, _ = c.up()
    position = c.size(x)
    c.install(x, "new")
    c.advertises(x, position)
    c.stop(x)
    stopped = time.time()
    c.install(x, "old")
    time.sleep(gap)
    positions = install_and_wait(c, [p])
    found = c.decision([p], positions, CONTROL_WAIT)
    result["upgrade started without X"] = bool(found)
    time.sleep(away)
    if not found:
        c.start(x)
        result["reply"] = c.client("lookup_accounts id=1;", '"id": "1"', 30) is not None
        return
    result["silence of X at the decision"] = f"{found[1][0] - stopped:.1f} s"

    # X comes back while the first upgrade operation waits for it.
    result["failed starts of X"] = f"{failed_starts(c, x, 3)}/3"
    result["X starts with its binary"] = c.processes[x].poll() is None
    result["reply"] = c.client("lookup_accounts id=1;", '"id": "1"') is not None

    if result["X starts with its binary"]:
        return
    # The operator cannot undo it either: the data file of P is on the new release now.
    c.stop(p)
    c.install(p, "old")
    result["P can go back to the old binary"] = failed_starts(c, p, 1, 20) == 0

    c.install(p, "new")
    c.install(x, "new")
    position = c.size(x)
    c.start(p)
    c.start(x)
    c.wait(x, rf"info\(main\): release={re.escape(c.release['new'])}$", 40, position)
    result["reply after the new binary is on X"] = c.client("lookup_accounts id=1;", '"id": "1"', 40) is not None


def scenario_running(c, result, *_):
    x, p, others = c.up()

    # How long X needs from its start until it takes part again.
    c.stop(x)
    position = c.size(x)
    begin = time.time()
    c.start(x)
    startup = c.wait(x, r"transition_to_normal_from_", 40, position)[0] - begin

    position = c.size(x)
    c.install(x, "new")
    c.advertises(x, position)

    # The phase of the upgrade timeout of P.
    while len(c.find(p, r"upgrade_timeout fired")) < 2:
        time.sleep(0.1)
    fired = [moment for moment, _ in c.find(p, r"upgrade_timeout fired")]
    period = (fired[-1] - fired[0]) / (len(fired) - 1)
    begin = fired[-1] + period
    while begin < time.time() + 0.3:
        begin += period
    time.sleep(max(0, begin + 0.2 - time.time()))
    positions = [c.size(i) for i in range(c.count)]
    c.stop(x)
    c.install(x, "old")
    for i in (*others, p):
        c.install(i, "new")
    time.sleep(max(0, begin + period - startup - 0.5 - time.time()))
    c.start(x)
    found = c.decision([p, *others], positions, 2 * PING_INTERVAL + startup)
    normal = c.wait(x, r"transition_to_normal_from_\w+: ", 10, positions[x])[0]
    ping = c.wait(x, r"ping_timeout fired", 10, positions[x])[0]
    result["old binary runs on X since"] = f"{normal - c.zero:.3f}"
    result["P starts the upgrade at"] = f"{found[1][0] - c.zero:.3f}" if found else "-"
    result["first ping of X at"] = f"{ping - c.zero:.3f}"
    in_time = found and normal < found[1][0] < ping
    result["upgrade started without X"] = bool(in_time)
    if not in_time:
        raise Inconclusive(f"X was not in the window (missed the timeout of P): {result}")
    status = c.wait_exit(x, 60)
    result["X ended with 'release not available'"] = status is not None and bool(
        c.find(x, r"panic: release not available", positions[x]))
    result["failed starts of X"] = f"{failed_starts(c, x, 2)}/2"


SCENARIOS = {
    "bug": (scenario_bug, 3), "fresh": (scenario_fresh, 3), "never": (scenario_never, 3), "keep": (scenario_keep, 3),
    "two": (scenario_two, 2), "two-fresh": (scenario_fresh, 2), "running": (scenario_running, 3),
}


def run(args, name, trial):
    function, count = SCENARIOS[name]
    count = args.replica_count if args.replica_count and name in ("bug", "never", "fresh") else count
    directory = tempfile.mkdtemp(prefix=f"mc18-{name}-", dir=args.work)
    result, problem, cluster = {}, None, None
    try:
        cluster = Cluster(directory, args.old, args.new, count, debug=name == "running")
        function(cluster, result, args.gap, args.away)
    except Inconclusive as error:
        problem = str(error)
    except Exception:
        problem = traceback.format_exc()
    finally:
        lines = []
        if cluster:
            cluster.close()
            lines = cluster.timeline()
            if args.logs:
                target = os.path.join(args.logs, f"{name}-{trial}")
                shutil.rmtree(target, ignore_errors=True)
                os.makedirs(target)
                for i in range(cluster.count):
                    shutil.copy2(cluster.path(i, "log"), os.path.join(target, f"R{i}.log"))
                with open(os.path.join(target, "timeline.txt"), "w") as out:
                    out.write("\n".join(lines) + "\n")
        shutil.rmtree(directory, ignore_errors=True)
    with print_lock:
        print(f"[{name} #{trial}] {problem and 'INCONCLUSIVE: ' + problem or ''}")
        if trial == 1 or problem:
            print("\n".join(lines))
        for key, value in result.items():
            print(f"    {key}: {value}")
        print(flush=True)
    return name, result, problem


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--old", required=True)
    parser.add_argument("--new", required=True)
    parser.add_argument("--work", default="/dev/shm" if os.path.isdir("/dev/shm") else None)
    parser.add_argument("--logs")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--gap", type=float, default=1.0,
                        help="bug, two: seconds between the stop of X and the new binary on the others (default 1)")
    parser.add_argument("--away", type=float, default=1.0,
                        help="two: seconds between the decision of P and the next start of X (default 1)")
    parser.add_argument("--replica-count", type=int)
    parser.add_argument("--client-timeout", type=float, default=CLIENT_TIMEOUT,
                        help="seconds after which a request counts as not answered (default 12)")
    parser.add_argument("scenarios", nargs="*", default=["bug:1", "fresh:1", "never:1"])
    args = parser.parse_args()
    globals()["CLIENT_TIMEOUT"] = args.client_timeout
    args.old, args.new = os.path.abspath(args.old), os.path.abspath(args.new)

    print(f"old: {release_of(args.old)}  {args.old}\nnew: {release_of(args.new)}  {args.new}\n", flush=True)
    work = []
    for scenario in args.scenarios:
        name, _, trials = scenario.partition(":")
        work += [(name, trial + 1) for trial in range(int(trials or 1))]
    with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
        results = list(pool.map(lambda item: run(args, *item), work))

    print("summary")
    upgraded = problems = 0
    for name in dict.fromkeys(name for name, _ in work):
        of_name = [(result, problem) for n, result, problem in results if n == name]
        ok = [result for result, problem in of_name if not problem]
        started = sum(bool(result.get("upgrade started without X")) for result in ok)
        text = f"  {name:10} upgrade started without X: {started}/{len(ok)}"
        for key in ("X starts with its binary", "reply with one more replica down", "reply"):
            values = [result[key] for result in ok if key in result]
            if values:
                text += f"   {key}: {sum(values)}/{len(values)}"
        if len(ok) != len(of_name):
            text += f"   inconclusive: {len(of_name) - len(ok)}"
        print(text)
        upgraded += started
        problems += len(of_name) - len(ok)
    return 1 if upgraded else 2 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
