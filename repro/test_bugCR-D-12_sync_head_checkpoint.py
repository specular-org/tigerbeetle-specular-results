#!/usr/bin/env python3
"""A replica that state-syncs to a checkpoint whose op is also the newest op in its log cannot start again.

Only unmodified `tigerbeetle` binaries are used, through `format`, `start`, `benchmark` (as the client)
and `inspect`. Three replicas run as real processes on localhost. A TCP proxy in front of replica 2
carries all of its connections and is the only network fault injector (cut / restore). Data files are
never written by this script; it only reads them (`tigerbeetle inspect`, and the WAL header zone to find
the newest logged op).

Production constants: checkpoint op C=959, trigger 991, C is durable once commit >= 1000.

Scenario `crash`
  1. The cluster is idle with op --tail as the newest op on all three replicas.
  2. Replica 2 loses its network. The other two commit up to op 1005 and go idle.
  3. The network returns. Replica 2 state-syncs to checkpoint 959.
  4. Replica 2 is killed (SIGKILL), either at a random moment in the first second after the network
     returns (--random), or when it logs that the sync finished (--synced).
  5. Replica 2 is started again, several times, with the network up.

Scenario `upgrade` (no process is killed)
  1. As above, on the older release. The binaries on disk are then replaced by the newer release.
  2. Once replica 2 has announced the new release it loses its network. The other two upgrade at
     checkpoint 959, commit up to op 1005 and go idle.
  3. The network returns. Replica 2 state-syncs to checkpoint 959 and re-executes itself.

Exit status: 0 if every trial behaved as this script expects of the affected code (tail == 959 fails
to start again once the state is reached, any other tail recovers), 1 otherwise.
"""
import argparse, collections, concurrent.futures, os, random, re, shutil, signal, socket, struct
import subprocess, sys, tempfile, threading, time

SLOTS, HEADER, WAL_HEADERS_OFFSET = 1024, 256, 96 * 1024  # `tigerbeetle inspect constants`
OPERATION_RESERVED = 0
CHECKPOINT, HEAD = 959, 1005
NOISE = re.compile(r"(TCP (receive|send) buffer|Grid cache|tmpfs|multiversion data|error opening binary|_client_min|"
                   r"heartbeat lost|message_bus|clock\)|too slow|suspended=)")
SYNCED = re.compile(r"sync: ops=\d+\.\.\d+/")             # replica.zig sync_superblock_update_finish


def free_ports(count):
    socks = [socket.socket() for _ in range(count)]
    try:
        for s in socks:
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in socks]
    finally:
        for s in socks:
            s.close()


class Proxy:
    """Forwards TCP to `target`. While cut, existing connections are dropped and new ones refused."""

    def __init__(self, port, target):
        self.target, self.up, self.pairs, self.lock = target, True, set(), threading.Lock()
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", port))
        self.listener.listen(64)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                a, _ = self.listener.accept()
            except OSError:
                return
            b = None
            try:
                if not self.up:
                    raise OSError("cut")
                b = socket.create_connection(("127.0.0.1", self.target), timeout=2)
                b.settimeout(None)
            except OSError:
                a.close()
                continue
            for s in (a, b):
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            pair = (a, b)
            with self.lock:
                self.pairs.add(pair)
            for src, dst in ((a, b), (b, a)):
                threading.Thread(target=self._pipe, args=(src, dst, pair), daemon=True).start()
            if not self.up:
                self._drop(pair)

    def _pipe(self, src, dst, pair):
        try:
            while True:
                data = src.recv(1 << 20)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        self._drop(pair)

    def _drop(self, pair):
        with self.lock:
            self.pairs.discard(pair)
        for s in pair:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()

    def cut(self):
        self.up = False
        with self.lock:
            pairs = list(self.pairs)
        for pair in pairs:
            self._drop(pair)

    def heal(self):
        self.up = True

    def close(self):
        self.cut()
        self.listener.close()


class Replica:
    def __init__(self, index, binary, path, addresses, log_path, flags):
        self.index, self.binary, self.path = index, binary, path
        self.addresses, self.log_path, self.flags = addresses, log_path, flags
        self.proc, self.lines, self.hooks = None, [], []

    def start(self):
        cmd = [self.binary, "start", *self.flags, f"--addresses={self.addresses}", self.path]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, text=True, errors="replace",
                                     start_new_session=True)
        self.lines = []
        self.reader = threading.Thread(target=self._read, args=(self.proc, self.lines), daemon=True)
        self.reader.start()

    def _read(self, proc, lines):
        with open(self.log_path, "a") as log:
            log.write(f"--- start pid={proc.pid}\n")
            for line in proc.stderr:
                now = time.monotonic()
                for hook in list(self.hooks):
                    hook(line)
                lines.append((now, line.rstrip("\n")))
                log.write(line)
                log.flush()

    def kill(self):
        if self.proc and self.proc.poll() is None:
            os.kill(self.proc.pid, signal.SIGKILL)
        if self.proc:
            self.proc.wait()
            self.reader.join(5)

    def seen(self, pattern):
        return [l for _, l in self.lines if re.search(pattern, l)]


def newest_logged_op(path):
    """Newest op among the redundant WAL headers and the prepare headers (read-only)."""
    best = 0
    with open(path, "rb") as f:
        f.seek(WAL_HEADERS_OFFSET)
        zone = f.read(SLOTS * HEADER)
        for slot in range(SLOTS):
            f.seek(WAL_HEADERS_OFFSET + SLOTS * HEADER + slot * (1 << 20))
            for h in (zone[slot * HEADER:(slot + 1) * HEADER], f.read(HEADER)):
                op, operation = struct.unpack_from("<Q", h, 224)[0], h[252]
                if operation != OPERATION_RESERVED and op % SLOTS == slot:
                    best = max(best, op)
    return best


def wait_for(what, condition, timeout, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(interval)
    raise TimeoutError(f"timed out after {timeout}s: {what}")


class Cluster:
    def __init__(self, binary, workdir, flags, cluster_id=0):
        self.dir, self.flags, self.cluster_id, self.runs, self.load = workdir, flags, cluster_id, 0, None
        r0, r1, r2, p2 = free_ports(4)
        self.addresses = f"{r0},{r1},{p2}"
        self.proxy = Proxy(p2, r2)
        self.replicas = []
        for i in range(3):
            own = os.path.join(workdir, f"tigerbeetle-{i}")
            shutil.copy2(binary, own)
            path = os.path.join(workdir, f"{i}.tigerbeetle")
            dev = [f for f in flags if f == "--development"]
            subprocess.run([own, "format", f"--cluster={cluster_id}", f"--replica={i}",
                            "--replica-count=3", *dev, path], check=True, timeout=60,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            addresses = f"{r0},{r1},{r2}" if i == 2 else self.addresses
            self.replicas.append(Replica(i, own, path, addresses, os.path.join(workdir, f"r{i}.log"), flags))
        self.client_binary = os.path.join(workdir, "tigerbeetle-client")
        shutil.copy2(binary, self.client_binary)

    def request(self, ops, clients=1, timeout=60):
        """Add exactly `ops` ops with real clients: one `register` per client, one create_accounts and
        create_transfers for the rest. Raises if the cluster does not answer in `timeout` seconds."""
        self.runs += 1
        transfers = ops - clients - 1
        assert transfers > 0
        done = subprocess.run([self.client_binary, "benchmark", f"--addresses={self.addresses}",
                               "--account-count=2", "--account-batch-count=2",
                               f"--transfer-count={transfers}", "--transfer-batch-count=1",
                               "--query-count=0", f"--clients={clients}", f"--seed={self.runs}"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, timeout=timeout)
        if done.returncode != 0:
            raise RuntimeError(f"client failed ({done.returncode}): {done.stdout[-400:]}")

    def op(self, index):
        return newest_logged_op(self.replicas[index].path)

    def start_all(self):
        """Start the replicas. The first session on a new cluster also makes the primary add one internal
        `pulse` op; get that out of the way so that `advance_to` can count ops exactly."""
        for r in self.replicas:
            r.start()
        self.request(3)
        head = wait_for("first request logged everywhere", lambda: len({self.op(i) for i in range(3)}) == 1 and self.op(0), 20)
        assert head < 100

    def advance_to(self, op, replicas):
        """Send requests until every replica in `replicas` has logged exactly `op`."""
        logged = lambda op: wait_for(f"replicas {replicas} at op {op}",
                                     lambda: all(self.op(i) == op for i in replicas), 30)
        head = max(self.op(i) for i in replicas)
        if op - head > 200:                            # Most of the way with 8 concurrent clients.
            self.request(op - head - 50, clients=8, timeout=300)
            head = op - 50
            logged(head)
        self.request(op - head)
        logged(op)

    def settle(self, op, replicas):
        """Like `advance_to`, but after a restart: the first request may again bring a `pulse` op along."""
        self.request(op - max(self.op(i) for i in replicas))
        return wait_for(f"replicas {replicas} idle at op {op} or {op + 1}", lambda: (
            len({self.op(i) for i in replicas}) == 1 and self.op(replicas[0]) >= op and self.op(replicas[0])), 60)

    def start_load(self, ops):
        """Keep one client busy in the background; `finish_load` waits for it and returns the newest op."""
        before = self.op(0)
        self.load = threading.Thread(target=self.request, args=(ops,), kwargs=dict(timeout=120), daemon=True)
        self.load.start()
        wait_for("the client is busy", lambda: self.op(0) >= before + 5, 30)

    def finish_load(self, head):
        if self.load is None:
            return head
        self.load.join()
        self.load = None
        return wait_for("the others agree on the newest op", lambda: self.op(0) == self.op(1) and self.op(0), 30)

    def close(self):
        for r in self.replicas:
            r.kill()
        self.proxy.close()


def on_disk_state(binary, path):
    """(checkpoint op, newest logged op) as reported by `tigerbeetle inspect` on the stopped data file."""
    def run(*what):
        return subprocess.run([binary, "inspect", *what, path], stdin=subprocess.DEVNULL, timeout=60,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout
    checkpoint = int(re.search(r"checkpoint\.header=Prepare\{.*?\.op=(\d+)", run("superblock")).group(1))
    ops = [int(m.group(1)) for m in re.finditer(r" op=(\d+) .*?operation=(?!reserved)", run("wal"))]
    assert max(ops) == newest_logged_op(path)
    return checkpoint, max(ops)


def try_start(cluster, replica, head):
    """Start `replica`; return ("panic", rc) if it dies, ("recovered", None) once its log reaches `head`."""
    replica.start()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        rc = replica.proc.poll()
        if rc is not None:
            replica.reader.join(5)
            return "panic" if replica.seen(r"panic: ") else "exit", rc
        if newest_logged_op(replica.path) >= head:
            return "recovered", None
        time.sleep(0.05)
    return "stuck", None


def finish(cluster, args, result, head):
    """Start replica 2 again and record what happens, then optionally what a client sees."""
    r2 = cluster.replicas[2]
    head = cluster.finish_load(head)
    result["state"] = on_disk_state(cluster.client_binary, r2.path)
    result["starts"] = []
    for _ in range(args.restarts):
        outcome = try_start(cluster, r2, head)
        result["starts"].append(outcome)
        result["log"] = [l for _, l in r2.lines]
        if outcome[0] == "recovered":
            break
    if args.keep and result["starts"][-1][0] == "panic":
        shutil.copy2(r2.path, os.path.join(args.keep, f"{result['name']}.tigerbeetle"))
    if args.recover and result["starts"][-1][0] == "panic":
        os.rename(r2.path, r2.path + ".broken")        # The documented way to replace a lost data file.
        cmd = [r2.binary, "recover", "--cluster=0", f"--addresses={r2.addresses}", "--replica=2",
               "--replica-count=3", *[f for f in r2.flags if f == "--development"], r2.path]
        done = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, timeout=120)
        outcome = try_start(cluster, r2, head) if done.returncode == 0 else ("recover failed", done.returncode)
        result["new data file"] = outcome[0]
    if args.consequence:
        cluster.replicas[1].kill()  # A second replica fails: 2 of 3 must be enough to serve clients.
        began = time.monotonic()
        try:
            cluster.request(3, timeout=20)
            result["client"] = f"request answered after {time.monotonic() - began:.1f}s"
        except subprocess.TimeoutExpired:
            result["client"] = "NO ANSWER within 20s"


def crash_trial(args, cluster, result):
    r2, rng = cluster.replicas[2], random.Random(result["seed"])
    cluster.start_all()
    cluster.advance_to(result["tail"], [0, 1, 2])
    time.sleep(1.5)                                    # Idle: replica 2 commits everything it logged.
    cluster.proxy.cut()
    cluster.advance_to(HEAD, [0, 1])
    time.sleep(2.5)
    if result["kill"] == "never":
        cluster.proxy.heal()
        wait_for("replica 2 syncs", lambda: r2.seen(SYNCED), 20)
        synced = next(at for at, line in r2.lines if SYNCED.search(line))
        wait_for("a newer op in the log", lambda: cluster.op(2) > CHECKPOINT, 20, interval=0.002)
        result["window"] = time.monotonic() - synced
        wait_for("replica 2 catches up", lambda: cluster.op(2) == HEAD, 20)
        result.update(synced=True, state=(CHECKPOINT, HEAD), starts=[("recovered", None)])
        return
    if result["load"]:
        cluster.start_load(850)
    if result["kill"] == "synced":
        r2.hooks.append(lambda line: SYNCED.search(line) and os.kill(r2.proc.pid, signal.SIGKILL))
        cluster.proxy.heal()
        try:
            r2.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:              # It repaired its log instead of syncing.
            assert result["load"]
    else:
        result["kill_at"] = rng.uniform(0, 1.0)
        cluster.proxy.heal()
        time.sleep(result["kill_at"])
    r2.kill()
    r2.hooks.clear()
    result["synced"] = bool(r2.seen(SYNCED))
    result["first_log"] = [l for _, l in r2.lines]
    finish(cluster, args, result, HEAD)


def watch(cluster, replica, head, seconds):
    """Return the exit status of `replica` if it dies by itself, or None once it has logged op `head`."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if replica.proc.poll() is not None:
            replica.reader.join(5)
            return replica.proc.returncode
        if cluster.op(replica.index) >= head:
            return None
        time.sleep(0.05)
    raise TimeoutError(f"replica {replica.index} neither died nor reached op {head}")


def upgrade_trial(args, cluster, result):
    r2, began = cluster.replicas[2], time.monotonic()
    def step(what):
        if args.verbose:
            print(f"  [{time.monotonic() - began:6.1f}s] {result['name']}: {what}", flush=True)
    cluster.start_all()
    cluster.advance_to(result["tail"], [0, 1, 2])
    time.sleep(1.5)
    step(f"idle at op {cluster.op(2)}")
    for r in cluster.replicas:                         # Install the new release, as an operator would.
        shutil.copy2(args.upgrade_to, r.binary + ".new")
        os.rename(r.binary + ".new", r.binary)
    wait_for("replica 2 notices the new binary", lambda: r2.seen("releases_bundled new"), 20)
    time.sleep(1.2)                                    # Pings are sent every second.
    cluster.proxy.cut()
    result["tail_at_cut"] = cluster.op(2)
    step(f"replica 2 cut off at op {result['tail_at_cut']}")
    for r in cluster.replicas[:2]:
        wait_for(f"replica {r.index} runs the new release",
                 lambda: r.seen("superblock release=" + re.escape(args.release_to)), 120)
    shutil.copy2(args.upgrade_to, cluster.client_binary)
    step("the other replicas run the new release")
    time.sleep(0.5)
    head = cluster.settle(HEAD, [0, 1])
    time.sleep(2.5)
    step(f"the others are idle at op {head}")
    if result["load"]:
        cluster.start_load(300)
    pid = r2.proc.pid
    cluster.proxy.heal()
    died = watch(cluster, r2, head, 60)                # Nobody touches replica 2 from here on.
    head = cluster.finish_load(head)
    if died is None:                                   # Let it catch up completely, on the new release.
        died = watch(cluster, r2, head, 60)
    if died is None:
        wait_for("replica 2 runs the new release or died", lambda: r2.proc.poll() is not None or
                 r2.seen("superblock release=" + re.escape(args.release_to)), 60)
        time.sleep(3)
        died = r2.proc.poll()
    result["synced"] = bool(r2.seen("release_transition: .*sync_superblock_update_finish"))
    result["first"] = f"pid {pid} died by itself with {died}" if died is not None else "kept running"
    step(f"replica 2 {result['first']}, newest logged op {cluster.op(2)}")
    result["first_log"] = [l for _, l in r2.lines]
    if died is None:
        result["starts"], result["state"] = [("recovered", None)], (None, cluster.op(2))
        return
    finish(cluster, args, result, head)
    step(f"restarts: {result['starts']}")


def run_trial(args, spec):
    result = dict(spec)
    upgrade = spec["scenario"] == "upgrade"            # --development disables upgrades, so it needs O_DIRECT.
    workdir = tempfile.mkdtemp(prefix="crd12-", dir=args.upgrade_dir if upgrade else args.dir)
    cluster = None
    try:
        cluster = Cluster(spec["binary"], workdir, [] if upgrade else args.flags)
        (upgrade_trial if upgrade else crash_trial)(args, cluster, result)
    except Exception as error:                         # A trial that did not run is reported as such.
        result["error"] = f"{type(error).__name__}: {error}"
    finally:
        if cluster:
            cluster.close()
        if args.logs:
            for i in range(3):
                log = os.path.join(workdir, f"r{i}.log")
                if os.path.exists(log):
                    shutil.copy2(log, os.path.join(args.logs, f"{spec['name']}-r{i}.log"))
        shutil.rmtree(workdir, ignore_errors=True)
    return result


def reached(result):
    """Is this the state in question: the synced checkpoint is also the newest op in the log?"""
    return result.get("state") == (CHECKPOINT, CHECKPOINT)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("binary", help="tigerbeetle binary under test")
    parser.add_argument("--synced", type=int, default=3, help="trials killed when the sync finishes, tail 959")
    parser.add_argument("--random", type=int, default=0, help="trials killed at a random moment, tail 959")
    parser.add_argument("--observe", type=int, default=0, help="trials without a kill; measures the window, tail 959")
    parser.add_argument("--load", type=int, default=0, help="as --synced, but a client is busy when the network returns")
    parser.add_argument("--control", type=int, default=1, help="trials each with tail 958 and 960")
    parser.add_argument("--upgrade", type=int, default=0, help="trials of the upgrade scenario, tail 959")
    parser.add_argument("--upgrade-control", type=int, default=0, help="upgrade trials with tail 958")
    parser.add_argument("--upgrade-load", type=int, default=0, help="upgrade trials with a busy client, tail 959")
    parser.add_argument("--upgrade-from", help="older official release binary")
    parser.add_argument("--upgrade-to", help="newer official release binary")
    parser.add_argument("--release-to", default="0.18.2")
    parser.add_argument("--restarts", type=int, default=3)
    parser.add_argument("--consequence", action="store_true", help="then stop replica 1 and send a request")
    parser.add_argument("--recover", action="store_true", help="then replace the data file with `tigerbeetle recover`")
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--dir", default="/dev/shm", help="data files of the crash scenario")
    parser.add_argument("--upgrade-dir", help="data files of the upgrade scenario; needs O_DIRECT support")
    parser.add_argument("--production-flags", action="store_true", help="run without --development")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--logs", help="directory for full replica logs")
    parser.add_argument("--keep", help="directory for replica 2's data file after the failed starts")
    args = parser.parse_args()
    args.flags = [] if args.production_flags else ["--development"]
    for d in (args.logs, args.keep):
        if d:
            os.makedirs(d, exist_ok=True)

    specs = []
    def add(count, scenario, tail, kill, binary, load=False):
        for n in range(count):
            specs.append(dict(name=f"{scenario}-{tail}-{kill}{'-load' if load else ''}-{n}", scenario=scenario,
                              tail=tail, kill=kill, load=load, binary=binary, seed=args.seed * 1000 + n))
    add(args.synced, "crash", 959, "synced", args.binary)
    add(args.random, "crash", 959, "random", args.binary)
    add(args.observe, "crash", 959, "never", args.binary)
    add(args.load, "crash", 959, "synced", args.binary, load=True)
    add(args.control, "crash", 958, "synced", args.binary)
    add(args.control, "crash", 960, "synced", args.binary)
    add(args.upgrade, "upgrade", 959, "none", args.upgrade_from)
    add(args.upgrade_load, "upgrade", 959, "none", args.upgrade_from, load=True)
    add(args.upgrade_control, "upgrade", 958, "none", args.upgrade_from)

    began, results = time.monotonic(), []
    with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
        for result in pool.map(lambda spec: run_trial(args, spec), specs):
            results.append(result)

    shown, unexpected, table = set(), 0, collections.OrderedDict()
    for r in results:
        group = (r["scenario"], r["tail"], r["kill"] + ("+load" if r["load"] else ""))
        row = table.setdefault(group, dict(trials=0, reached=0, down=0, recovered=0, error=0))
        row["trials"] += 1
        if "error" in r:
            row["error"] += 1
            unexpected += 1
            print(f"{r['name']}: TRIAL ERROR {r['error']}")
            continue
        down = bool(r["starts"]) and all(o == "panic" for o, _ in r["starts"])
        recovered = r["starts"][-1][0] == "recovered"
        row["reached"] += reached(r); row["down"] += down; row["recovered"] += recovered
        unexpected += (down != reached(r)) or not (down or recovered)
        extra = "".join(f" {k}={r[k]:.3f}s" for k in ("kill_at", "window") if k in r)
        extra += "".join(f"; {k}: {r[k]}" for k in ("first", "new data file", "client") if k in r)
        print(f"{r['name']}: synced={r['synced']} checkpoint={r['state'][0]} newest_logged_op={r['state'][1]}"
              f" starts={[o + (f'({rc})' if rc is not None else '') for o, rc in r['starts']]}{extra}")
        if down and group not in shown:
            shown.add(group)
            for title, lines in (("up to the end of its first process", r["first_log"][-30:]), ("last start", r["log"])):
                print(f"  --- replica 2 stderr, {title} ---")
                for line in lines:
                    if line and not NOISE.search(line):
                        print("  |", line[:200])
    print(f"\n{'scenario':9s} {'tail':>4s} {'kill':>11s} {'trials':>6s} {'state reached':>13s} {'never starts':>12s} {'recovers':>8s} {'errors':>6s}")
    for (scenario, tail, kill), row in table.items():
        print(f"{scenario:9s} {tail:4d} {kill:>11s} {row['trials']:6d} {row['reached']:13d} {row['down']:12d} {row['recovered']:8d} {row['error']:6d}")
    print(f"elapsed {time.monotonic() - began:.0f}s; unexpected outcomes: {unexpected}")
    return 1 if unexpected else 0


if __name__ == "__main__":
    sys.exit(main())
