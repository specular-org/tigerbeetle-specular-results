#!/usr/bin/env python3
"""`aof recover` cannot recover a log that has clients of two releases, and cannot be run twice.

Black-box test: real `tigerbeetle` and `aof` binaries, public command lines only. No source change,
no injected state, no fault. Every case runs on its own newly formatted cluster, in parallel.

Binaries (all built from the same source revision, only the release number differs):
    tigerbeetle-0.18.2, tigerbeetle-0.18.3   zig build install -Drelease -Dconfig-release=R ...
    tigerbeetle-0.18.3-debug                 zig build install -Dconfig-release=0.18.3 ...
    aof-0.18.2, aof-0.18.3                   zig build aof -Dconfig-release=R ...
    aof-0.18.3-fixed                         aof-0.18.3 with FIX below applied, only for a control

Source log: replicas run 0.18.3, applications are moved from 0.18.2 to 0.18.3 gradually, which
docs/operating/upgrading.md allows. The log then has three parts: old client, new client, old client.

Usage:
    test_bugCR-D-30_aof_recover_two_releases.py --bin <dir for binaries, built if missing> \
        --source <tigerbeetle checkout> --zig <zig 0.16.0> --work <new scratch dir> \
        [--direct-io] [--only a,b]
"""
import argparse, concurrent.futures, os, re, shutil, signal, socket, struct, subprocess, sys
import threading, time

OLD, NEW = "0.18.2", "0.18.3"
CLIENT_MIN = "0.16.4"
MAGIC = struct.pack("<QQ", 0xBCD8D3FEE406119ED192C4F4C4FC82 & (2**64 - 1),
                    0xBCD8D3FEE406119ED192C4F4C4FC82 >> 64)
# The suggested change, for the control: replay every entry with the release of the tool.
FIX = (".release = header.release,", ".release = self.client.release,")
OPERATIONS = {2: "register", 4: "pulse", 146: "create_accounts", 147: "create_transfers",
              140: "lookup_accounts"}
print_lock = threading.Lock()
procs = []


def release_value(text):
    major, minor, patch = (int(x) for x in text.split("."))
    return major << 16 | minor << 8 | patch


# --- processes -----------------------------------------------------------------------------------

def run(cmd, log, timeout):
    """Runs a command to completion. Returns its exit code, or None if it was still running."""
    with open(log, "ab") as f:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                             start_new_session=True)
        procs.append(p)
        try:
            return p.wait(timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
            return None


def text(path):
    with open(path, errors="replace") as f:
        return f.read()


def free_ports(n):
    socks = [socket.socket() for _ in range(n)]
    for s in socks:
        s.bind(("127.0.0.1", 0))
    ports = [s.getsockname()[1] for s in socks]
    for s in socks:
        s.close()
    return ports


class Cluster:
    def __init__(self, cfg, name, cluster_id, replicas=1):
        self.cfg, self.name, self.id, self.n = cfg, name, cluster_id, replicas
        self.dir = os.path.join(cfg.work, name)
        os.makedirs(self.dir)
        self.addresses = ",".join("127.0.0.1:%d" % p for p in free_ports(replicas))
        self.running, self.starts = [], 0
        logs = [self.path("format%d.log" % i) for i in range(replicas)]
        with concurrent.futures.ThreadPoolExecutor(replicas) as pool:
            codes = list(pool.map(lambda i: run(
                [cfg.tb(NEW), "format", "--cluster=%d" % cluster_id, "--replica=%d" % i,
                 "--replica-count=%d" % replicas] + cfg.format_flags + [self.data(i)],
                logs[i], 90), range(replicas)))
        assert codes == [0] * replicas, (name, "format failed", codes)

    def path(self, name):
        return os.path.join(self.dir, name)

    def data(self, i):
        return self.path("%d.tigerbeetle" % i)

    def start(self, *flags, binary=None):
        """Starts all replicas. Returns a list with, per replica, None if it is serving, or its
        exit code if it stopped before it was ready."""
        self.starts += 1
        self.logs = [self.path("start%d_replica%d.log" % (self.starts, i)) for i in range(self.n)]
        self.running = []
        for i in range(self.n):
            f = open(self.logs[i], "ab")
            p = subprocess.Popen(
                [binary or self.cfg.tb(NEW), "start", "--addresses=" + self.addresses,
                 "--experimental"] + self.cfg.start_flags + list(flags) + [self.data(i)],
                stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                start_new_session=True)
            f.close()
            procs.append(p)
            self.running.append(p)
        deadline = time.time() + 90
        while time.time() < deadline:
            if all(p.poll() is not None or
                   ("listening on" in text(log) and "state_machine_open_callback" in text(log))
                   for p, log in zip(self.running, self.logs)):
                break
            time.sleep(0.05)
        # One replica replays its log and panics, if it does, right after this. With more replicas it
        # takes a view change. Wait for that until a quorum is gone or a view change is overdue.
        deadline = time.time() + (1 if self.n == 1 else 30)
        while time.time() < deadline:
            if sum(p.poll() is None for p in self.running) <= self.n // 2:
                time.sleep(0.5)
                break
            time.sleep(0.1)
        for p, log in zip(self.running, self.logs):
            if "panic:" in text(log):
                p.wait(60)  # The debug build needs some seconds to print its stack trace.
        return [p.poll() for p in self.running]

    def stop(self):
        for p in self.running:
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
        for p in self.running:
            p.wait(30)
        self.running = []

    def repl(self, release, command):
        out = self.path("repl.log")
        code = run([self.cfg.tb(release), "repl", "--cluster=%d" % self.id,
                    "--addresses=" + self.addresses, "--command=" + command], out, 40)
        assert code == 0, (self.name, "client failed", code, command)

    def debits(self):
        """Sum of posted debits of account 1, read by a normal client. None: no such account."""
        out = self.path("lookup.log")
        if os.path.exists(out):
            os.remove(out)
        code = run([self.cfg.tb(NEW), "repl", "--cluster=%d" % self.id,
                    "--addresses=" + self.addresses, "--command=lookup_accounts id=1"], out, 40)
        found = re.search(r'"debits_posted": "(\d+)"', text(out))
        assert found or "No accounts were found" in text(out), (self.name, "lookup failed", code)
        return int(found.group(1)) if found else None

    def recover(self, release, aof, label, timeout=60, binary=None):
        log = self.path("recover_%s.log" % label)
        code = run([binary or self.cfg.aof(release), "recover", "--cluster=%d" % self.id,
                    "--addresses=" + self.addresses, aof], log, timeout)
        return code, log

    def serving(self):
        """Whether a normal client gets a reply."""
        try:
            self.debits()
            return True
        except AssertionError:
            return False


# --- the log --------------------------------------------------------------------------------------

def entries(path):
    """[(offset, size, release, operation, client)] of every entry of an AOF file."""
    raw, at, out = open(path, "rb").read(), 0, []
    while at < len(raw):
        assert raw[at:at + 16] == MAGIC
        h = raw[at + 16:at + 16 + 256]
        size, = struct.unpack_from("<I", h, 96)
        release, = struct.unpack_from("<I", h, 108)
        out.append((at, 16 + size, release, h[252], int.from_bytes(h[208:224], "little")))
        at += 16 + size
    return out


def next_client_entry(e, start, release):
    """Index of the next entry from a client of this release. The replica writes entries of its own
    (client 0, operation pulse) with its own release, `aof recover` skips them."""
    return next(i for i, x in enumerate(e) if i >= start and x[4] != 0 and
                x[2] == release_value(release))


def cut(src, dst, first, last):
    """Copies the entries first..last-1. The result is a valid log: entries are self-contained."""
    assert first < last
    e = entries(src)
    raw = open(src, "rb").read()
    with open(dst, "wb") as f:
        f.write(raw[e[first][0]:e[last - 1][0] + e[last - 1][1]])


def data_checksum(cfg, aof, log):
    """`aof debug` also verifies every checksum. Returns the hash of all replayable entries."""
    code = run([cfg.aof(NEW), "debug", aof], log, 60)
    assert code == 0, ("aof debug failed", aof, code)
    return re.search(r"Data checksum chain: (\d+)", text(log)).group(1)


def frames(log):
    """The panic line and the source lines of the panic, without the assert helper."""
    out = [l for l in text(log).splitlines()
           if "panic:" in l or re.search(r"/src/\S+\.zig:\d+:\d+: ", l)]
    return [re.sub(r"\S*/src/", "src/", l).strip() for l in out[:4]]


# --- cases ----------------------------------------------------------------------------------------

class Report:
    def __init__(self):
        self.rows = []

    def add(self, case, kind, ok, lines):
        with print_lock:
            self.rows.append((case, kind, ok))
            print("\n[%s] %s: %s" % ("ok" if ok else "NOT AS EXPECTED", kind, case))
            for l in lines:
                print("    " + l)
            sys.stdout.flush()


def record_short(cfg):
    """old, old, old | new, new | old: the amounts are powers of two times 10, so that the sum of
    the debits tells exactly which transfers a cluster has."""
    c = Cluster(cfg, "source_short", 7)
    aof = c.path("source.aof")
    assert c.start("--aof-file=" + aof) == [None]
    transfer = "create_transfers id=%d debit_account_id=1 credit_account_id=2 amount=%d " \
               "ledger=700 code=10"
    c.repl(OLD, "create_accounts id=1 code=10 ledger=700, id=2 code=10 ledger=700")
    c.repl(OLD, transfer % (1, 10))
    c.repl(OLD, transfer % (2, 20))
    c.repl(NEW, transfer % (3, 40))
    c.repl(NEW, transfer % (4, 80))
    c.repl(OLD, transfer % (5, 160))
    total = c.debits()
    c.stop()
    e = entries(aof)
    first_new = next_client_entry(e, 0, NEW)
    first_old_again = next_client_entry(e, first_new, OLD)
    end = next_client_entry(e, first_old_again, NEW)  # The lookup that reads the total.
    parts = {"full": aof}
    for name, a, b in (("part1_old", 0, first_new), ("part2_new", first_new, first_old_again),
                       ("part3_old", first_old_again, end), ("parts12", 0, first_old_again)):
        parts[name] = c.path(name + ".aof")
        cut(aof, parts[name], a, b)
    return parts, total


def record_long(cfg):
    """One client of the old release with 400 transfers, then one of the new release with 1500,
    one transfer per request. `tigerbeetle benchmark` is the client, it always uses cluster 0."""
    c = Cluster(cfg, "source_long", 0)
    aof = c.path("source.aof")
    assert c.start("--aof-file=" + aof) == [None]
    for release, count in ((OLD, 400), (NEW, 1500)):
        code = run([cfg.tb(release), "benchmark", "--addresses=" + c.addresses,
                    "--account-count=2", "--transfer-count=%d" % count, "--transfer-batch-count=1",
                    "--query-count=0"], c.path("benchmark_%s.log" % release), 80)
        assert code == 0, ("benchmark failed", release, code)
    c.stop()
    e = entries(aof)
    first_new = next_client_entry(e, 0, NEW)
    parts = {}
    for name, a, b in (("old_400", 0, first_new), ("new_100", first_new, first_new + 100),
                       ("new_1500", first_new, len(e))):
        parts[name] = c.path(name + ".aof")
        cut(aof, parts[name], a, b)
    return parts


def case_control(cfg, rep, short, total):
    c = Cluster(cfg, "control_one_release", 7)
    assert c.start("--aof-recovery") == [None]
    code, _ = c.recover(OLD, short["part1_old"], "1")
    c.stop()
    up = c.start()
    debits = c.debits() if up == [None] else None
    c.stop()
    rep.add("one release in the log, one run, new cluster", "control",
            code == 0 and up == [None] and debits == 30,
            ["aof recover (0.18.2) exit code %s; replica after restart: %s; debits %s, expected 30"
             % (code, "serving" if up == [None] else up, debits)])


def case_two_releases(cfg, rep, short, total, release):
    c = Cluster(cfg, "two_releases_tool_" + release, 7)
    assert c.start("--aof-recovery") == [None]
    code, log = c.recover(release, short["full"], "1")
    c.stop()
    up = c.start()
    debits = c.debits() if up == [None] else None
    c.stop()
    expected = 30 if release == OLD else None
    rep.add("two releases in the log, tool of release " + release, "defect",
            code == -signal.SIGABRT and debits == expected and any("client.zig:378" in l
                                                                   for l in frames(log)),
            ["aof recover exit code %s (SIGABRT = -6)" % code] + frames(log) +
            ["debits in the recovered cluster: %s, in the source cluster: %s" % (debits, total)])


def case_fixed_tool(cfg, rep, short, total):
    binary = cfg.aof(NEW + "-fixed")
    c = Cluster(cfg, "two_releases_fixed_tool", 7)
    assert c.start("--aof-recovery") == [None]
    code, _ = c.recover(NEW, short["full"], "1", binary=binary)
    c.stop()
    up = c.start()
    debits = c.debits() if up == [None] else None
    c.stop()
    rep.add("two releases in the log, tool with the suggested change", "control",
            code == 0 and up == [None] and debits == total,
            ["aof recover exit code %s; replica after restart: %s; debits %s, in the source "
             "cluster %s" % (code, "serving" if up == [None] else up, debits, total)])


def wait_hang(cfg, c, release, aof, label):
    """Runs the tool for cfg.hang_wait seconds. Returns its exit code (None: still running) and what
    the primary did with its requests."""
    before = text(c.logs[0]).count("\n")
    code, log = c.recover(release, aof, label, timeout=cfg.hang_wait)
    lines = text(c.logs[0]).splitlines()[before:]
    ignored = [l for l in lines if "on_request: ignoring older request" in l]
    prepared = [l for l in lines if "primary_pipeline_prepare: prepare checksum" in l]
    return code, log, ignored, prepared


def hang_lines(cfg, code, log, ignored, prepared):
    tool = [l for l in text(log).splitlines() if "buffer is smaller" not in l]
    return ["second run: %s" % ("still waiting after %d s, stopped by the test" % cfg.hang_wait
                                if code is None else "exit code %s" % code),
            "all output of the tool: %r" % tool,
            "requests the primary ignored: %d, requests it prepared: %d"
            % (len(ignored), len(prepared))] + ignored[:1] + ignored[-1:]


def case_interrupted(cfg, rep, long):
    c = Cluster(cfg, "interrupted", 0)
    assert c.start("--aof-recovery", "--log-debug") == [None]
    first, _ = c.recover(OLD, long["old_400"], "1_interrupted", timeout=2.5)
    prepared_first = text(c.logs[0]).count("primary_pipeline_prepare: prepare checksum")
    c.stop()
    restarted = c.start("--aof-recovery", "--log-debug")
    code, log, ignored, prepared = wait_hang(cfg, c, OLD, long["old_400"], "2")
    c.stop()
    rep.add("run stopped halfway, then the same run again", "defect",
            first is None and 1 < prepared_first < 401 and restarted == [None] and
            code is None and len(ignored) >= 5 and not prepared,
            ["first run: stopped after 2.5 s with %d of 402 requests prepared, then the replica was "
             "restarted: %s" % (prepared_first, "serving" if restarted == [None] else restarted)]
            + hang_lines(cfg, code, log, ignored, prepared))


def case_interleaved(cfg, rep, short):
    c = Cluster(cfg, "interleaved", 7)
    assert c.start("--aof-recovery", "--log-debug") == [None]
    code1, _ = c.recover(OLD, short["part1_old"], "1")
    code2, _ = c.recover(NEW, short["part2_new"], "2")
    code, log, ignored, prepared = wait_hang(cfg, c, OLD, short["part3_old"], "3")
    c.stop()
    rep.add("one run per part of the log: 0.18.2, 0.18.3, 0.18.2", "defect",
            code1 == 0 and code2 == 0 and code is None and len(ignored) >= 5 and not prepared,
            ["run 1 (0.18.2) exit code %s, run 2 (0.18.3) exit code %s" % (code1, code2)] +
            ["run 3 (0.18.2) is the second run with that release:"] +
            hang_lines(cfg, code, log, ignored, prepared))


def panic_after_restart(cfg, c):
    """Restarts without --aof-recovery, as the replica's own log asks for. Returns exit codes of the
    release build, of a second start, of a start with --aof-recovery, and the debug build's trace."""
    first = c.start()
    c.stop()
    again = c.start()
    c.stop()
    recovery = c.start("--aof-recovery")
    c.stop()
    c.start(binary=cfg.tb(NEW + "-debug"))
    c.stop()
    return first, again, recovery, [f for log in c.logs for f in frames(log)]


def restart_lines(first, again, recovery, trace):
    return ["restart without --aof-recovery: exit codes %s (None = serving)" % first,
            "second restart: %s, restart with --aof-recovery: %s" % (again, recovery),
            "debug build on the same data file:"] + trace


def case_whole_log_per_release(cfg, rep, short):
    c = Cluster(cfg, "per_release_whole_log", 7)
    assert c.start("--aof-recovery") == [None]
    code1, _ = c.recover(OLD, short["full"], "1")
    code2, _ = c.recover(NEW, short["full"], "2")
    c.stop()
    result = panic_after_restart(cfg, c)
    rep.add("one run per release, both on the whole log", "defect",
            result[:3] == ([-6], [-6], [-6]) and "src/vsr.zig:1463" in str(result[3]),
            ["run 1 (0.18.2) exit code %s, run 2 (0.18.3) exit code %s" % (code1, code2)]
            + restart_lines(*result))


def case_wrong_release_first(cfg, rep, short):
    c = Cluster(cfg, "wrong_release_first", 7)
    assert c.start("--aof-recovery") == [None]
    code1, _ = c.recover(NEW, short["part1_old"], "1")
    code2, _ = c.recover(OLD, short["part1_old"], "2")
    c.stop()
    result = panic_after_restart(cfg, c)
    rep.add("one release (0.18.2) in the log, tool 0.18.3 tried first, then tool 0.18.2", "defect",
            (code1, code2) == (-6, 0) and result[0] == [-6] and result[1] == [-6] and
            "src/vsr.zig:1463" in str(result[3]),
            ["run 1 (0.18.3) exit code %s, run 2 (0.18.2) exit code %s" % (code1, code2)]
            + restart_lines(*result))


def case_per_release(cfg, rep, name, cluster_id, old, new, both, replicas, expect):
    c = Cluster(cfg, name, cluster_id, replicas)
    flags = ["--aof-recovery"]
    recovered = c.path("recovered.aof")
    if replicas == 1:
        flags.append("--aof-file=" + recovered)
    assert c.start(*flags) == [None] * replicas
    code1, _ = c.recover(OLD, old, "1")
    code2, _ = c.recover(NEW, new, "2", timeout=150)
    time.sleep(2 if replicas > 1 else 0)
    alive = [p.poll() for p in c.running]
    c.stop()
    lines = ["run 1 (0.18.2) exit code %s, run 2 (0.18.3) exit code %s, replicas after the runs: %s"
             % (code1, code2, ["serving" if a is None else a for a in alive])]
    same = True
    if both:
        a = data_checksum(cfg, both, c.path("debug_source.log"))
        b = data_checksum(cfg, recovered, c.path("debug_recovered.log"))
        same = a == b
        lines.append("hash of all replayed entries: source %s, recovered %s" % (a, b))
    title = "one run per release, each on its own part (%s)" % name
    if expect is None:
        up = c.start()
        serving = c.serving()
        c.stop()
        rep.add(title, "control", (code1, code2, up, serving) == (0, 0, [None], True),
                lines + ["restart without --aof-recovery: exit codes %s, a client gets a reply: %s"
                         % (up, serving)])
        return
    result = panic_after_restart(cfg, c)
    rep.add(title, "defect",
            (code1, code2) == (0, 0) and same and
            all(codes.count(-6) > replicas // 2 for codes in result[:2]) and
            expect in str(result[3]), lines + restart_lines(*result))


# --- main -----------------------------------------------------------------------------------------

def build(cfg):
    """Builds the binaries that are missing, from a private clone of the checkout."""
    def make(release, fixed=False):
        src = os.path.join(cfg.bin, "src-" + release + ("-fixed" if fixed else ""))
        if not os.path.exists(src):
            subprocess.check_call(["git", "clone", "--quiet", "--shared", cfg.source, src])
            if fixed:
                path = os.path.join(src, "src", "aof.zig")
                code = text(path)
                assert code.count(FIX[0]) == 1
                with open(path, "w") as f:
                    f.write(code.replace(*FIX))
        flags = ["-j8", "-Dconfig-release=" + release, "-Dconfig-release-client-min=" + CLIENT_MIN]
        def zig(*args):
            subprocess.check_call(["timeout", "-k", "10s", "9m", cfg.zig, "build"] + list(args) +
                                  flags, cwd=src, stdin=subprocess.DEVNULL)
        if not fixed and not os.path.exists(cfg.tb(release)):
            zig("install", "-Drelease")
            shutil.copy(os.path.join(src, "tigerbeetle"), cfg.tb(release))
        if not fixed and release == NEW and not os.path.exists(cfg.tb(release + "-debug")):
            zig("install")
            shutil.copy(os.path.join(src, "tigerbeetle"), cfg.tb(release + "-debug"))
        aof = cfg.aof(release + ("-fixed" if fixed else ""))
        if not os.path.exists(aof):
            subprocess.check_call(["timeout", "-k", "10s", "9m", cfg.zig, "build", "aof"] + flags +
                                  ["--", "--help"], cwd=src, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL)
            found = [os.path.join(d, "aof") for d, _, files in
                     os.walk(os.path.join(src, ".zig-cache", "o")) if "aof" in files]
            assert len(found) == 1, found
            shutil.copy(found[0], aof)
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        list(pool.map(make, (OLD, NEW, NEW), (False, False, True)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source")
    ap.add_argument("--zig")
    ap.add_argument("--bin", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--direct-io", action="store_true", help="production I/O; --work on a disk")
    ap.add_argument("--hang-wait", type=int, default=60)
    ap.add_argument("--only", default="")
    cfg = ap.parse_args()
    cfg.bin, cfg.work = os.path.abspath(cfg.bin), os.path.abspath(cfg.work)
    cfg.tb = lambda r: os.path.join(cfg.bin, "tigerbeetle-" + r)
    cfg.aof = lambda r: os.path.join(cfg.bin, "aof-" + r)
    cfg.format_flags = [] if cfg.direct_io else ["--development"]
    cfg.start_flags = ["--cache-grid=256MiB"] if cfg.direct_io else ["--development"]
    os.makedirs(cfg.bin, exist_ok=True)
    if not all(os.path.exists(p) for p in (cfg.tb(OLD), cfg.tb(NEW), cfg.tb(NEW + "-debug"),
                                           cfg.aof(OLD), cfg.aof(NEW), cfg.aof(NEW + "-fixed"))):
        build(cfg)
    assert not os.path.exists(cfg.work), "--work must not exist yet: " + cfg.work
    os.makedirs(cfg.work)
    started = time.time()
    print("tigerbeetle: %s" % subprocess.check_output([cfg.tb(NEW), "version"], text=True).strip())
    only = [x for x in cfg.only.split(",") if x]
    rep = Report()
    with concurrent.futures.ThreadPoolExecutor(16) as pool:
        need_long = not only or any(x in ("interrupted", "medium", "long") for x in only)
        long_future = pool.submit(record_long, cfg) if need_long else None
        short, total = record_short(cfg)
        print("source log, short: entries with release, operation:",
              ", ".join("0.%d.%d %s" % (r >> 8 & 255, r & 255, OPERATIONS.get(op, op))
                        for _, _, r, op, _ in entries(short["full"])))
        print("debits in the source cluster: %d" % total)
        long = long_future.result() if long_future else {}
        per = case_per_release
        cases = {
            "control": lambda: case_control(cfg, rep, short, total),
            "abort_old": lambda: case_two_releases(cfg, rep, short, total, OLD),
            "abort_new": lambda: case_two_releases(cfg, rep, short, total, NEW),
            "fixed": lambda: case_fixed_tool(cfg, rep, short, total),
            "interrupted": lambda: case_interrupted(cfg, rep, long),
            "interleaved": lambda: case_interleaved(cfg, rep, short),
            "whole": lambda: case_whole_log_per_release(cfg, rep, short),
            "wrong_first": lambda: case_wrong_release_first(cfg, rep, short),
            "short": lambda: per(cfg, rep, "2 entries in the second run", 7, short["part1_old"],
                                 short["part2_new"], short["parts12"], 1, "src/vsr.zig:1463"),
            "three": lambda: per(cfg, rep, "3 replicas", 7, short["part1_old"],
                                 short["part2_new"], None, 3, "src/vsr.zig:1463"),
            "medium": lambda: per(cfg, rep, "about 100 entries in the second run", 0,
                                  long["old_400"], long["new_100"], None, 1,
                                  "src/vsr/replica.zig:5453"),
            "long": lambda: per(cfg, rep, "1500 entries in the second run", 0, long["old_400"],
                                long["new_1500"], None, 1, None),
        }
        futures = {name: pool.submit(f) for name, f in cases.items() if not only or name in only}
        failed = []
        for name, f in futures.items():
            try:
                f.result()
            except Exception as e:  # Report the case and let the others finish.
                failed.append(name)
                print("\n[ERROR] %s: %r" % (name, e))
    ok = not failed and all(r[2] for r in rep.rows)
    print("\n%d of %d defect cases as described, %d of %d controls passed, %d s"
          % (sum(r[2] for r in rep.rows if r[1] == "defect"),
             sum(r[1] == "defect" for r in rep.rows),
             sum(r[2] for r in rep.rows if r[1] == "control"),
             sum(r[1] == "control" for r in rep.rows), time.time() - started))
    print("RESULT: %s" % ("BUG REPRODUCED" if ok else "NOT REPRODUCED AS DESCRIBED"))
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        code = main()
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
    sys.exit(code)
