#!/usr/bin/env python3
"""`tigerbeetle recover` with the release the cluster runs creates a replica that cannot start.

Black-box reproduction: only the `tigerbeetle` command line of two release binaries is used
(format, start, benchmark, repl, recover, inspect superblock). Nothing is patched, injected or
mocked.

Operator's story, which every scenario follows (3 replicas, production configuration):

  1. `tigerbeetle format` with release OLD; `tigerbeetle start`; a few client requests.
  2. Replace the binary of every replica with release NEW. The replicas upgrade by themselves
     (docs/operating/upgrading.md). The upgrade pads the log up to the first checkpoint (op 959).
  3. The data file of replica 2 is lost (SIGKILL + delete).
  4. `tigerbeetle recover` for replica 2 (docs/operating/recovering.md), then `tigerbeetle start`.

Scenarios. All clusters are independent and run at the same time:

  bug-cp1       recover with NEW while the cluster is at its 1st checkpoint (op 959)
  bug-cp2       recover with NEW while the cluster is at its 2nd checkpoint (op 1919)
  ctl-old-cp1   control: the same history, but recover with OLD, the release of `format`
  ctl-old-cp2
  ctl-same-cp1  control: the cluster was formatted with NEW; same op range; recover with NEW
  ctl-same-cp2
  fix-old-cp1   workaround: after recover with NEW has produced a data file that crashes, delete
  fix-old-cp2   that file and recover again with OLD

After the crashes, each bug cluster also answers two questions:

  * outage:  replica 1 stops while a supervisor keeps restarting replica 2. Does a client request
             still complete? (It does in the controls, where replica 2 works.)
  * window:  once the cluster is past its 3rd checkpoint (op 2879), does the same data file start?

Storage. Release builds need Direct I/O. On a file system without it (tmpfs), pass --development,
which hands TigerBeetle its documented flag of the same name. That flag also turns off the polling
for a new binary, so in this mode step 2 restarts each replica on the new binary instead of
waiting for it to notice. Without the flag, step 2 is the documented in-place replacement.

Usage:
  test_bugCR-D-6_recover_after_upgrade.py --old BIN --new BIN [--new-debug BIN] [--trials N]
                                          [--starts N] [--scenarios A,B] [--dir DIR]
                                          [--development] [--slow N] [--keep]

Exit status: 0 = bug reproduced and every selected control passed, 1 = otherwise, 2 = harness error.
"""
import argparse
import concurrent.futures
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

CHECKPOINTS = (959, 1919, 2879)  # Production: vsr_checkpoint_ops = 1024 - 32 - 32 = 960.
BAR = 32  # lsm_compaction_ops: a checkpoint is taken when op checkpoint+32 commits.
CLUSTER = 0  # `tigerbeetle benchmark`, the load generator, only talks to cluster 0.
REPLICAS = 3
VICTIM = 2

print_lock = threading.Lock()
port_lock = threading.Lock()
ports_used = set()


def say(name, text):
    with print_lock:
        print(f"[{time.monotonic() - T0:6.1f}s] {name:14} {text}", flush=True)


def free_ports(count):
    """Ports the OS considers free, never handed out twice by this process."""
    with port_lock:
        sockets, ports = [], []
        while len(ports) < count:
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            sockets.append(s)
            port = s.getsockname()[1]
            if port not in ports_used:
                ports_used.add(port)
                ports.append(port)
        for s in sockets:
            s.close()
        return ports


class Failure(Exception):
    pass


class Cluster:
    def __init__(self, name, root, args):
        self.name = name
        self.flags = ["--development"] if args.development else []
        self.slow = args.slow
        self.dir = os.path.join(root, name)
        os.makedirs(self.dir)
        self.addresses = ",".join(f"127.0.0.1:{p}" for p in free_ports(REPLICAS))
        self.procs = [None] * REPLICAS
        self.logs = [None] * REPLICAS
        self.start_count = [0] * REPLICAS
        self.next_id = 1

    def binary(self, replica):
        return os.path.join(self.dir, f"bin{replica}", "tigerbeetle")

    def data(self, replica):
        return os.path.join(self.dir, f"0_{replica}.tigerbeetle")

    def install(self, replica, source):
        """Atomic replacement, as in docs/operating/upgrading.md."""
        target = self.binary(replica)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(source, target + "-new")
        os.replace(target + "-new", target)

    def cli(self, argv, log, timeout):
        with open(os.path.join(self.dir, log), "ab") as out:
            return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                  timeout=timeout).returncode

    def format(self, replica):
        code = self.cli([self.binary(replica), "format", *self.flags, f"--cluster={CLUSTER}",
                         f"--replica={replica}", f"--replica-count={REPLICAS}",
                         self.data(replica)], f"format{replica}.log", 60 * self.slow)
        if code != 0:
            raise Failure(f"format {replica} exited with {code}")

    def start(self, replica, binary=None, extra=()):
        self.start_count[replica] += 1
        path = os.path.join(self.dir, f"start{replica}.{self.start_count[replica]}.log")
        with open(path, "wb") as log:
            self.procs[replica] = subprocess.Popen(
                [binary or self.binary(replica), "start", "--cache-grid=256MiB", *self.flags,
                 *extra, f"--addresses={self.addresses}", self.data(replica)],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        self.logs[replica] = path
        return path

    def kill(self, replica):
        proc = self.procs[replica]
        if proc is not None:
            if proc.poll() is None:
                proc.send_signal(signal.SIGKILL)
            proc.wait()
            self.procs[replica] = None

    def log_text(self, replica):
        with open(self.logs[replica], "rb") as f:
            return f.read().decode(errors="replace")

    def superblock(self, replica):
        out = subprocess.run([self.binary(replica), "inspect", "superblock", self.data(replica)],
                             stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        text = out.stdout.decode(errors="replace") + out.stderr.decode(errors="replace")

        def field(pattern):
            found = re.search(r"^\|{4} " + pattern, text, re.M)
            return found.group(1) if found else None

        return {
            "release_format": field(r"release_format=(\S+)"),
            "release": field(r"vsr_state\.checkpoint\.release=(\S+)"),
            "op": int(field(r"vsr_state\.checkpoint\.header=Prepare\{.*?\.op=(\d+)") or -1),
            "commit_max": int(field(r"vsr_state\.commit_max=(\d+)") or -1),
            "parent_id": field(r"vsr_state\.checkpoint\.parent_checkpoint_id=(\S+)"),
            "grandparent_id": field(r"vsr_state\.checkpoint\.grandparent_checkpoint_id=(\S+)"),
        }

    def wait(self, what, condition, timeout):
        deadline = time.monotonic() + timeout * self.slow
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.1)
        raise Failure(f"timeout: {what}")

    def request(self, binary, timeout):
        """One client request. True if the cluster replied in time."""
        self.next_id += 1
        try:
            code = subprocess.run(
                [binary, "repl", f"--cluster={CLUSTER}", f"--addresses={self.addresses}",
                 f"--command=create_accounts id={self.next_id} ledger=1 code=1"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            return False
        return code == 0

    def load(self, binary, count):
        """Commit at least `count` client requests, one op each."""
        code = self.cli([binary, "benchmark", f"--addresses={self.addresses}", "--clients=8",
                         "--account-count=2", "--account-batch-count=1",
                         f"--transfer-count={count}", "--transfer-batch-count=1",
                         "--query-count=0"], "load.log", 60 * self.slow)
        if code != 0:
            raise Failure(f"load exited with {code}")

    def healthy_running(self):
        return all(self.procs[r] is not None and self.procs[r].poll() is None for r in (0, 1))

    def destroy(self):
        for replica in range(REPLICAS):
            self.kill(replica)


def panic_of(text):
    found = re.search(r"^.*panic: (.*)$", text, re.M)
    return found.group(1).strip() if found else None


def try_start(cluster, binary=None, extra=(), alive_seconds=20):
    """Start the recovered replica. Returns (crashed, seconds, description, log path)."""
    began = time.monotonic()
    path = cluster.start(VICTIM, binary, extra)
    proc = cluster.procs[VICTIM]
    try:
        code = proc.wait(timeout=alive_seconds * cluster.slow)
    except subprocess.TimeoutExpired:
        return False, time.monotonic() - began, "running", path
    cluster.procs[VICTIM] = None
    text = cluster.log_text(VICTIM)
    status = signal.Signals(-code).name if code < 0 else f"exit code {code}"
    return True, time.monotonic() - began, f"{status}, panic: {panic_of(text)}", path


def prepare_cluster(cluster, args, format_with):
    """Steps 1 and 2. Returns once all replicas run NEW and the first checkpoint is durable."""
    for replica in range(REPLICAS):
        cluster.install(replica, format_with)
    with concurrent.futures.ThreadPoolExecutor(REPLICAS) as pool:
        list(pool.map(cluster.format, range(REPLICAS)))
    for replica in range(REPLICAS):
        cluster.start(replica)
    cluster.load(args.old, 16)

    if format_with == args.new:
        # No upgrade: client requests alone take this cluster into the same op range.
        cluster.load(args.old, CHECKPOINTS[0] + BAR)
    else:
        for replica in range(REPLICAS):
            cluster.install(replica, args.new)
            if args.development:
                cluster.kill(replica)
                cluster.start(replica)
    for replica in range(REPLICAS):
        cluster.wait(f"replica {replica} at release {args.new_release}, checkpoint 959",
                     lambda r=replica: (lambda s: s["op"] >= CHECKPOINTS[0] and
                                        s["release"] == args.new_release)(cluster.superblock(r)),
                     60)


def recover_victim(name, cluster, binary):
    """Steps 3 and 4: replica 2 loses its data file; recover it, exactly as documented."""
    cluster.kill(VICTIM)
    os.unlink(cluster.data(VICTIM))
    code = cluster.cli([binary, "recover", *cluster.flags, f"--cluster={CLUSTER}",
                        f"--addresses={cluster.addresses}", f"--replica={VICTIM}",
                        f"--replica-count={REPLICAS}", cluster.data(VICTIM)],
                       "recover.log", 60 * cluster.slow)
    if code != 0:
        raise Failure(f"recover exited with {code}")
    recovered = cluster.superblock(VICTIM)
    say(name, f"recover: exit code 0, new data file has release={recovered['release']} "
              f"checkpoint={recovered['op']}")


def scenario(name, kind, args, root):
    result = {"name": name, "kind": kind, "starts": 0, "crashes": 0, "error": None}
    cluster = Cluster(name, root, args)
    second = kind.endswith("cp2")
    try:
        prepare_cluster(cluster, args, args.new if kind.startswith("ctl-same") else args.old)
        if second:
            cluster.load(args.new, CHECKPOINTS[1] - CHECKPOINTS[0] + 40)
            cluster.wait("checkpoint 1919 on the healthy replicas", lambda: all(
                cluster.superblock(r)["op"] >= CHECKPOINTS[1] for r in (0, 1)), 30)
        healthy = cluster.superblock(0)
        say(name, f"cluster ready: release_format={healthy['release_format']} "
                  f"release={healthy['release']} checkpoint={healthy['op']}")

        recover_victim(name, cluster,
                       args.old if kind.startswith("ctl-old") else cluster.binary(VICTIM))
        if kind.startswith("bug"):
            for _ in range(args.starts):
                crashed, seconds, text, path = try_start(cluster)
                result["starts"] += 1
                result["crashes"] += crashed
                say(name, f"start #{result['starts']}: "
                          f"{'CRASHED' if crashed else 'alive'} after {seconds:.1f}s ({text})")
                cluster.kill(VICTIM)
            if args.new_debug:
                crashed, _, text, path = try_start(
                    cluster, args.new_debug, ("--experimental", "--log-debug"), alive_seconds=40)
                cluster.kill(VICTIM)
                explain(name, cluster, path, healthy["grandparent_id" if second else "parent_id"])
            if not cluster.healthy_running():
                raise Failure("a healthy replica stopped")

            result["outage"] = outage_with_supervisor(cluster, args)
            say(name, f"replica 1 stopped, supervisor restarts replica 2 "
                      f"({result['outage']['restarts']} restarts): client request "
                      f"{'completed' if result['outage']['served'] else 'NOT served'} "
                      f"in {result['outage']['seconds']:.0f}s")
            cluster.start(1)
            if not cluster.request(args.new, 60):
                raise Failure("cluster did not resume after replica 1 came back")

            position = cluster.superblock(0)["op"]
            cluster.load(args.new, CHECKPOINTS[2] - position + 40)
            cluster.wait("checkpoint 2879", lambda: cluster.superblock(0)["op"] >= CHECKPOINTS[2],
                         30)
            crashed, seconds, text, path = try_start(cluster, alive_seconds=10)
            result["window_closed"] = not crashed
            say(name, f"cluster at checkpoint {cluster.superblock(0)['op']}: same data file "
                      f"{'CRASHED (' + text + ')' if crashed else 'starts and stays up'}")
        else:
            if kind.startswith("fix-old"):
                crashed, seconds, text, path = try_start(cluster)
                if not crashed:
                    raise Failure("expected the first data file to crash")
                say(name, f"first data file: CRASHED after {seconds:.1f}s ({text}); "
                          f"delete it, recover with {args.old_release}")
                recover_victim(name, cluster, args.old)
            crashed, seconds, text, path = try_start(cluster, alive_seconds=10)
            result["starts"] += 1
            result["crashes"] += crashed
            say(name, f"start #1: {'CRASHED' if crashed else 'alive'} after {seconds:.1f}s "
                      f"({text})")
            if not crashed:
                # Replica 2 must really work: the cluster depends on it once replica 1 stops.
                cluster.kill(1)
                began = time.monotonic()
                served = cluster.request(args.new, 30 * args.slow)
                seconds = time.monotonic() - began
                result["outage"] = {"served": served, "restarts": 0, "seconds": seconds}
                say(name, f"replica 1 stopped: client request "
                          f"{'completed' if served else 'NOT served'} in {seconds:.0f}s")
    except (Failure, subprocess.TimeoutExpired) as error:
        result["error"] = str(error)
        say(name, f"HARNESS ERROR: {error}")
    finally:
        cluster.destroy()
        if not args.keep:
            for replica in range(REPLICAS):
                if os.path.exists(cluster.data(replica)):
                    os.unlink(cluster.data(replica))
                shutil.rmtree(os.path.dirname(cluster.binary(replica)), ignore_errors=True)
    return result


def explain(name, cluster, path, cluster_root_id):
    """Where the -debug build failed, and the two root checkpoint ids that disagree."""
    text = cluster.log_text(VICTIM) if path == cluster.logs[VICTIM] else open(path).read()
    frames = re.findall(r"/src/((?:vsr|tigerbeetle|lsm)/\S+?:\d+):\d+: \S+ in (\w+)", text)
    say(name, "-debug build: panic: " + str(panic_of(text)) + " at " +
        " <- ".join(f"{where} ({function})" for where, function in frames[:3]))
    own = re.search(r"open: installed working superblock: .* checkpoint_id=([0-9a-f]{32})", text)
    say(name, f"root checkpoint id: recovered file={own.group(1) if own else None} "
              f"rest of the cluster={(cluster_root_id or '').removeprefix('0x')}")


def outage_with_supervisor(cluster, args):
    """Stop replica 1. Restart replica 2 whenever it exits. Does a client request complete?"""
    cluster.kill(1)
    stop = threading.Event()
    restarts = [0]

    def supervisor():
        while not stop.is_set():
            proc = cluster.procs[VICTIM]
            if proc is None or proc.poll() is not None:
                cluster.start(VICTIM)
                restarts[0] += 1
            stop.wait(0.2)

    thread = threading.Thread(target=supervisor)
    thread.start()
    began = time.monotonic()
    served = cluster.request(args.new, args.outage_seconds)
    seconds = time.monotonic() - began
    stop.set()
    thread.join()
    cluster.kill(VICTIM)
    return {"served": served, "restarts": restarts[0], "seconds": seconds}


def release_of(binary):
    out = subprocess.run([binary, "version"], stdin=subprocess.DEVNULL, capture_output=True,
                         timeout=30).stdout.decode()
    return re.search(r"version (\d+\.\d+\.\d+)", out).group(1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--old", required=True)
    parser.add_argument("--new", required=True)
    parser.add_argument("--new-debug")
    parser.add_argument("--trials", type=int, default=2, help="clusters per bug scenario")
    parser.add_argument("--starts", type=int, default=3, help="starts per recovered data file")
    parser.add_argument("--outage-seconds", type=int, default=15)
    parser.add_argument("--scenarios", default="bug-cp1,bug-cp2,ctl-old-cp1,ctl-old-cp2,"
                                               "ctl-same-cp1,ctl-same-cp2,"
                                               "fix-old-cp1,fix-old-cp2")
    parser.add_argument("--development", action="store_true", help="for storage without Direct I/O")
    parser.add_argument("--slow", type=float, default=1, help="factor on every time limit")
    parser.add_argument("--dir", default=os.path.join(os.getcwd(), "crd6"))
    parser.add_argument("--keep", action="store_true", help="keep the data files")
    args = parser.parse_args()
    for key in ("old", "new", "new_debug"):
        if getattr(args, key):
            setattr(args, key, os.path.abspath(getattr(args, key)))
    args.old_release, args.new_release = release_of(args.old), release_of(args.new)
    if os.path.exists(args.dir):
        parser.error(f"{args.dir} exists; choose a new --dir")
    os.makedirs(args.dir)
    say("setup", f"OLD={args.old_release} NEW={args.new_release} dir={args.dir}")

    jobs = []
    for kind in args.scenarios.split(","):
        jobs += [(f"{kind}.{i}", kind) for i in range(args.trials if "bug" in kind else 1)]
    with concurrent.futures.ThreadPoolExecutor(len(jobs)) as pool:
        results = list(pool.map(lambda job: scenario(job[0], job[1], args, args.dir), jobs))

    print("\n=== SUMMARY", flush=True)
    for kind, label in (("bug-cp1", "recover with NEW, checkpoint 959            "),
                        ("bug-cp2", "recover with NEW, checkpoint 1919           "),
                        ("ctl-old-cp1", "control: recover with OLD, checkpoint 959   "),
                        ("ctl-old-cp2", "control: recover with OLD, checkpoint 1919  "),
                        ("ctl-same-cp1", "control: formatted with NEW, checkpoint 959 "),
                        ("ctl-same-cp2", "control: formatted with NEW, checkpoint 1919"),
                        ("fix-old-cp1", "workaround: recover again, checkpoint 959   "),
                        ("fix-old-cp2", "workaround: recover again, checkpoint 1919  ")):
        rows = [r for r in results if r["kind"] == kind]
        if not rows:
            continue
        line = (f"{label}: crashed {sum(r['crashes'] for r in rows)}/"
                f"{sum(r['starts'] for r in rows)} starts in {len(rows)} cluster(s)")
        outages = [r["outage"] for r in rows if "outage" in r]
        if outages:
            line += (f"; with replica 1 stopped, client served in "
                     f"{sum(o['served'] for o in outages)}/{len(outages)}")
        windows = [r["window_closed"] for r in rows if "window_closed" in r]
        if windows:
            line += f"; starts after checkpoint 2879: {sum(windows)}/{len(windows)}"
        print(line)

    if any(r["error"] for r in results):
        print("RESULT: HARNESS ERROR")
        return 2
    bug = [r for r in results if r["kind"].startswith("bug")]
    control = [r for r in results if not r["kind"].startswith("bug")]
    controls_ok = all(r["crashes"] == 0 and r.get("outage", {}).get("served") for r in control)
    crashes, starts = sum(r["crashes"] for r in bug), sum(r["starts"] for r in bug)
    reproduced = bool(bug) and all(r["crashes"] == r["starts"] > 0 for r in bug)
    verdict = "no bug scenario selected"
    if bug:
        verdict = f"{'BUG REPRODUCED' if reproduced else 'NOT REPRODUCED'} ({crashes}/{starts})"
    others = "none selected"
    if control:
        others = f"{'passed' if controls_ok else 'FAILED'} in {len(control)} cluster(s)"
    print(f"RESULT: {verdict}; controls and workaround: {others}")
    return 0 if controls_ok and (reproduced or not bug) else 1


if __name__ == "__main__":
    T0 = time.monotonic()
    sys.exit(main())
