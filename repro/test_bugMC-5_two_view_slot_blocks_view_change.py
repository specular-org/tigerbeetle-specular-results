#!/usr/bin/env python3
"""
TigerBeetle: a crash between the two WAL writes of an op (prepare, then redundant header) can leave
a replica that ignores every view-change vote. If the primary is lost too, the replicas that are
left are a view-change quorum, are connected, and have undamaged disks, but never elect a primary.

The test runs the UNMODIFIED release binary and uses only
  * `tigerbeetle format | start | repl | recover | inspect`,
  * `kill -9`,
  * network partitions: the replicas talk through TCP forwarders that can be cut. The forwarders
    pass the bytes through unchanged and read the message headers only for logging and timing.

Scenario (names for 3 replicas; view 1, primary R1):
  1. R1 is partitioned from R2 and R0. A client on its side sends a request. R1 stores it as op N of
     view 1. It is on one disk only, so it is neither committed nor acknowledged.
  2. R2 and R0 start view 2 (primary R2). They never saw op N, so the log of view 2 ends at N-1.
  3. The partition heals. R1 joins view 2, drops op N and stores view 2 in its superblock.
  4. The client's request, still unanswered, reaches R2, which prepares it again: op N of view 2.
     R1 overwrites the prepare in slot N, and crashes before it overwrites the redundant header.
  5. R2 crashes too and does not come back. R1 is started again. R0 and R1 are 2 of 3 replicas, which
     is the view-change quorum.
With 6 replicas {R0,R1} | {R2,R3,R4,R5} play the parts of R1 | {R2,R0}.

  random  (Level 0) step 4/5 is `kill -9` of all replicas at once, at a random time after op N of
          view 2 reached R1. Trials where the kill misses the window are the control group.
  exact   (Level 1) test_bugMC-5_crashpoint.c delivers the `kill -9` to R1 when it is about to submit
          the header write. R2 is killed after the client got its reply. R0 is never touched.
          `--case after-header` is the control: the same run, but R1 is killed after it acknowledged
          op N, so both writes are on disk.

  torn    (Level 2, state injection) the crash hits the prepare write itself: after the crash of the
          `exact` scenario the last sectors of the new prepare get their old content back, which is
          what a power loss in the middle of that write leaves. This needs a request that differs
          from the old one, so it comes from another client. The log has wrapped once, so that the
          protection against torn prepares (`torn_prepares()` in src/vsr/journal.zig) applies. The
          control tears the next op in the same way; its slot has an entry of the last log cycle.

Usage:
  test_bugMC-5_...py random [--replicas 3|6] [--trials 12] [--jobs 4] [--max-ms 40] [--observe 60]
  test_bugMC-5_...py exact  [--replicas 3|6] [--case window|after-header|both] [--trials 2]
  test_bugMC-5_...py torn   [--replicas 3|6] [--case torn|torn-control|both] [--trials 2]
Environment: TIGERBEETLE=<binary> (default /mnt/run/tigerbeetle/tigerbeetle), MC5_WORK=<directory for the
data files>. `random` needs a real disk there: the window is the time that one prepare write takes.
`exact` and `torn` also run on tmpfs (then with `--development`, because tmpfs has no O_DIRECT).
Needs Linux x86-64, Python 3.8 and, for `exact` and `torn`, gcc.
"""
import argparse
import json
import os
import random
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

TB = os.environ.get("TIGERBEETLE", "/mnt/run/tigerbeetle/tigerbeetle")
HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.abspath(os.environ.get("MC5_WORK", os.path.join(HERE, "..", "confirmation", "MC-5", "work")))

# Data file layout (src/vsr.zig `Zone`, cluster config printed by `tigerbeetle version --verbose`).
WAL_HEADERS = 98304
WAL_PREPARES = 360448
SLOT_COUNT = 1024
MESSAGE_SIZE_MAX = 1 << 20

COMMANDS = {1: "ping", 2: "pong", 3: "ping_client", 4: "pong_client", 5: "request", 6: "prepare",
            7: "prepare_ok", 8: "reply", 9: "commit", 10: "exit_view", 11: "join_view",
            13: "get_view", 14: "get_headers", 15: "get_prepare", 17: "headers", 18: "eviction",
            24: "view"}
CLIENT, CLIENT_B, CLIENT_C = 99, 98, 97
SECTOR = 4096
CONTROLS = ("after-header", "torn-control")


class Message:
    """The fields of a message header that the test reads (src/vsr/message_header.zig)."""
    __slots__ = ("command", "view", "replica", "op", "size")

    def __init__(self, h):
        self.size, self.view = struct.unpack_from("<I", h, 96)[0], struct.unpack_from("<I", h, 104)[0]
        self.command, self.replica = COMMANDS.get(h[114], str(h[114])), h[115]
        self.op = struct.unpack_from("<Q", h, 224)[0]        # Valid for `prepare` only.


class Parser:
    """Splits a byte stream into messages."""

    def __init__(self):
        self.header, self.skip, self.current = bytearray(), 0, None

    def feed(self, data):
        done, i, n = [], 0, len(data)
        while i < n:
            if self.skip:
                k = min(self.skip, n - i)
                self.skip -= k
                i += k
            else:
                k = min(256 - len(self.header), n - i)
                self.header += data[i:i + k]
                i += k
                if len(self.header) < 256:
                    continue
                self.current = Message(self.header)
                self.header = bytearray()
                self.skip = max(0, self.current.size - 256)
            if self.skip == 0 and self.current is not None:
                done.append(self.current)
                self.current = None
        return done


class Net:
    """One TCP forwarder per (connecting node, listening node). Links can be cut and healed."""

    def __init__(self, ip):
        self.ip, self.lock = ip, threading.Lock()
        self.cut_pairs, self.conns = set(), {}
        self.seen = {}                        # (from, to, command) -> (count, view of the last one)
        self.before, self.after = [], []      # Hooks, called before/after a message is passed on.

    def replica(self, i):
        """The address that replica i listens on."""
        return self.ip, 20000 + i

    def address(self, src, dst):
        """The address that node `src` uses to reach replica `dst`."""
        return self.ip, 21000 + 100 * src + dst

    def link(self, src, dst):
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(self.address(src, dst))
        s.listen(16)
        threading.Thread(target=self._accept, args=(s, src, dst), daemon=True).start()

    def _accept(self, listener, src, dst):
        while True:
            a, _ = listener.accept()
            b = socket.socket()
            try:
                if frozenset((src, dst)) in self.cut_pairs:
                    raise OSError("partitioned")
                b.connect(self.replica(dst))
            except OSError:
                a.close()
                b.close()
                continue
            for s in (a, b):
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self.lock:
                self.conns.setdefault(frozenset((src, dst)), []).append((a, b))
            for x, y, frm, to in ((a, b, src, dst), (b, a, dst, src)):
                threading.Thread(target=self._pump, args=(x, y, frm, to), daemon=True).start()

    def _pump(self, x, y, frm, to):
        parser = Parser()
        try:
            while True:
                data = x.recv(1 << 18)
                if not data:
                    break
                messages = parser.feed(data)
                for m in messages:
                    for hook in self.before:
                        hook(frm, to, m)
                y.sendall(data)
                now = time.monotonic()
                for m in messages:
                    key = (frm, to, m.command)
                    self.seen[key] = (self.seen.get(key, (0, 0))[0] + 1, m.view)
                    for hook in self.after:
                        hook(frm, to, m, now)
        except OSError:
            pass
        for s in (x, y):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def cut(self, side_a, side_b):
        with self.lock:
            for a in side_a:
                for b in side_b:
                    pair = frozenset((a, b))
                    self.cut_pairs.add(pair)
                    for conn in self.conns.pop(pair, []):
                        for s in conn:
                            try:
                                s.shutdown(socket.SHUT_RDWR)
                            except OSError:
                                pass

    def heal(self, side_a, side_b):
        with self.lock:
            for a in side_a:
                for b in side_b:
                    self.cut_pairs.discard(frozenset((a, b)))

    def heartbeat(self):
        """(view, replica) of the newest primary heartbeat (`commit` message) seen so far."""
        return max([(s[1], f) for (f, t, c), s in list(self.seen.items()) if c == "commit"], default=(0, None))


def direct_io():
    """Does the work directory support O_DIRECT?"""
    path = os.path.join(WORK, "o_direct.%d" % os.getpid())
    try:
        os.close(os.open(path, os.O_CREAT | os.O_RDWR | os.O_DIRECT, 0o600))
        return True
    except OSError:
        return False
    finally:
        if os.path.exists(path):
            os.unlink(path)


def run_all(commands):
    jobs = [subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL) for cmd in commands]
    assert all(j.wait(timeout=120) == 0 for j in jobs), "failed: %s" % commands[0]


def inspect(*args):
    out = subprocess.run([TB, "inspect", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                         timeout=30)
    return out.stdout + out.stderr


def durable_view(path):
    """(view, log_view) that all superblock copies on disk agree on."""
    text = inspect("superblock", path)
    found = [re.findall(r"^\|\|\|\| vsr_state\.%s=(\d+)" % f, text, re.M) for f in ("view", "log_view")]
    return tuple(int(x[0]) if x else None for x in found)


def read_slot(path, op):
    """[(op, view, operation) of the redundant header, the same of the prepare] in the slot of `op`."""
    slot, out = op % SLOT_COUNT, []
    with open(path, "rb") as f:
        for offset in (WAL_HEADERS + slot * 256, WAL_PREPARES + slot * MESSAGE_SIZE_MAX):
            f.seek(offset)
            h = f.read(256)
            out.append((struct.unpack_from("<Q", h, 224)[0], struct.unpack_from("<I", h, 104)[0], h[252]))
    return out


def stored(path, op, view=None):
    """Both WAL writes of `op` (of `view`) are on disk."""
    return all(o == op and x != 0 and view in (None, v) for o, v, x in read_slot(path, op))


def describe(state):
    return "  ".join("%s=%s" % (name, "(op %d, view %d)" % (o, v) if x else "(empty)")
                     for name, (o, v, x) in zip(("header", "prepare"), state))


def two_views(state, op):
    (ho, hv, hx), (po, pv, px) = state
    return ho == po == op and hv < pv and hx != 0 and px != 0


def names(replicas):
    return ",".join("R%d" % i for i in replicas)


class Cluster:
    def __init__(self, n, directory, crashpoint=None):
        self.n, self.dir, self.crashpoint = n, directory, crashpoint
        shutil.rmtree(directory, ignore_errors=True)
        os.makedirs(directory)
        # Every trial has a loopback address of its own (from its process id), so that clusters that
        # run at the same time can't reach each other. They all have cluster id 0.
        pid = os.getpid()
        self.net = Net("127.%d.%d.%d" % (128 + (pid >> 16) % 64, pid >> 8 & 255, pid & 255))
        for i in range(n):
            for j in range(i + 1, n):     # A replica connects to every replica with a higher index.
                self.net.link(i, j)
            for node in (CLIENT, CLIENT_B, CLIENT_C):
                self.net.link(node, i)
        self.template = "template_%d" % n
        self.slot = None                  # The slot whose recovery decision is logged.
        self.procs, self.starts, self.clients = [None] * n, [0] * n, []
        self.options = [] if direct_io() else ["--development"]

    def path(self, i):
        return os.path.join(self.dir, "0_%d.tigerbeetle" % i)

    def format(self):
        """`tigerbeetle format`, once per replica index; later runs copy the formatted file."""
        template = os.path.join(WORK, self.template)
        files = [os.path.basename(self.path(i)) for i in range(self.n)]
        if not all(os.path.exists(os.path.join(template, x)) for x in files):
            os.makedirs(template, exist_ok=True)
            run_all([[TB, "format", *self.options, "--cluster=0", "--replica=%d" % i,
                      "--replica-count=%d" % self.n, os.path.join(self.dir, x)] for i, x in enumerate(files)])
            run_all([["cp", "--sparse=always", os.path.join(self.dir, x), template] for x in files])
        run_all([["cp", "--sparse=always", os.path.join(template, x), self.dir] for x in files])

    def start(self, i, debug=False):
        addresses = ["%s:%d" % (self.net.replica(j) if j <= i else self.net.address(i, j))
                     for j in range(self.n)]
        cmd = [TB, "start", *self.options, "--addresses=" + ",".join(addresses), "--cache-grid=128MiB"]
        cmd += (["--experimental", "--log-debug"] if debug else []) + [self.path(i)]
        if self.crashpoint:
            with open(self.path(i) + ".crash", "wb") as f:
                f.write(bytes(4096))
            cmd = [self.crashpoint, self.path(i) + ".crash"] + cmd
        self.starts[i] += 1
        with open(self.log_path(i), "wb") as out:
            self.procs[i] = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=out)
            self.procs[i].traced = bool(self.crashpoint)

    def arm(self, i, op, view):
        """Kill replica i when it is about to write the redundant header of this op."""
        with open(self.path(i) + ".crash", "r+b") as f:
            f.write(struct.pack("<IIQII", 1, 0, op, view, 0))

    def alive(self, i):
        return self.procs[i] is not None and self.procs[i].poll() is None

    def kill(self, replicas):
        """kill -9, without waiting."""
        for i in replicas:
            if self.alive(i):
                pid = self.procs[i].pid
                if self.procs[i].traced:     # The replica is the child of the crash-point helper.
                    with open("/proc/%d/task/%d/children" % (pid, pid)) as f:
                        pid = int(f.read().split()[0])
                os.kill(pid, signal.SIGKILL)

    def reap(self, replicas):
        for i in replicas:
            if self.procs[i] is not None:
                self.procs[i].wait(timeout=60)

    def client_addresses(self, node=CLIENT):
        return "--addresses=" + ",".join("%s:%d" % self.net.address(node, i) for i in range(self.n))

    def client(self, first_id, count, node=CLIENT):
        statement = "create_accounts " + ", ".join(
            "id=%d code=10 ledger=700" % (first_id + k) for k in range(count)) + ";"
        out = open(os.path.join(self.dir, "client_%d.log" % len(self.clients)), "w+b")
        p = subprocess.Popen([TB, "repl", "--cluster=0", self.client_addresses(node), "--command=" + statement],
                             stdin=subprocess.DEVNULL, stdout=out, stderr=out)
        self.clients.append((p, out))
        return p

    def created(self, k):
        """How many accounts the reply to client k reports as created."""
        with open(os.path.join(self.dir, "client_%d.log" % (k % len(self.clients))), "rb") as f:
            return f.read().count(b"CreateAccountStatus.created")

    def recover(self, i, timeout):
        """The documented procedure for a lost machine: `tigerbeetle recover` into a new data file."""
        path = os.path.join(self.dir, "recovered.tigerbeetle")
        p = subprocess.Popen([TB, "recover", *self.options, "--cluster=0", "--replica=%d" % i,
                              "--replica-count=%d" % self.n, self.client_addresses(), path],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        took = finished(p, timeout)
        if p.poll() is None:
            p.kill()
            p.wait()
        if os.path.exists(path):
            os.unlink(path)
        return took

    def log_path(self, i):
        return os.path.join(self.dir, "replica_%d.start%d.log" % (i, self.starts[i]))

    def grep(self, i, pattern):
        """Matching lines of the log of replica i since its last start."""
        with open(self.log_path(i), "rb") as f:
            return [x for x in f.read().decode("utf8", "replace").splitlines() if re.search(pattern, x)]

    def status(self, i):
        """The last status that replica i logged since its last start."""
        if not self.alive(i):
            return "down"
        lines = self.grep(i, r"transition_to_(normal|view_change|recovering_head)")
        return re.search(r"transition_to_(normal|view_change|recovering_head)", lines[-1]).group(1) if lines \
            else "starting"

    def stop(self, keep):
        for p, out in self.clients:
            if p.poll() is None:
                p.kill()
            p.wait()
            out.close()
        self.kill(range(self.n))
        self.reap(range(self.n))
        if not keep:
            for i in range(self.n):
                if os.path.exists(self.path(i)):
                    os.unlink(self.path(i))


def wait_for(what, predicate, timeout, step=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    raise TimeoutError("timed out waiting for: " + what)


def finished(p, timeout):
    """Seconds until the client's request completes, or None."""
    begin = time.monotonic()
    try:
        return time.monotonic() - begin if p.wait(timeout=timeout) == 0 else None
    except subprocess.TimeoutExpired:
        return None


def prepare_two_versions(c, log, debug, other_client=None):
    """Steps 1-3. Returns (op N, new view, new primary, the replicas that had op N of the old view)."""
    c.format()
    for i in range(c.n):
        c.start(i, debug)
    head = [0]

    def track(frm, to, m):
        if m.command == "prepare":
            head[0] = max(head[0], m.op)
    c.net.before.append(track)
    assert finished(c.client(1, 2), 400) is not None, "the healthy cluster did not serve a request"
    assert c.created(0) == 2 and head[0] > 0, "the reply did not come from this cluster"
    wait_for("op stored by all replicas",
             lambda: all(stored(c.path(i), head[0]) for i in range(c.n)) and c.net.heartbeat()[0], 400)
    assert all(c.alive(i) for i in range(c.n)), "a replica exited"
    log("%d replicas are up and serve requests" % c.n)
    if other_client:
        other_client()

    # Step 1. The partition starts when the client has its session, before it sends its request.
    split = {}

    def partition(frm, to, m):
        if to == CLIENT and m.command == "reply" and not split:
            view, p = c.net.heartbeat()
            old = [p] if c.n == 3 else sorted([p, (p - 1) % c.n])
            new = [i for i in range(c.n) if i not in old]
            c.net.cut(old + [CLIENT], new)
            split.update(view=view, p=p, old=old, new=new, op=head[0] + 1)
    c.net.before.append(partition)
    client = c.client(100, 100)
    wait_for("partition", lambda: "op" in split, 60)
    c.net.before.remove(partition)
    view, p, old, new, op = (split[k] for k in ("view", "p", "old", "new", "op"))
    log("partition {%s,client} | {%s}; R%d is the primary of view %d" % (names(old), names(new), p, view))
    wait_for("op N of the old view", lambda: all(stored(c.path(i), op, view) for i in old), 60)
    log("the client's request is op N=%d of view %d, stored by %s only: not committed, not acknowledged"
        % (op, view, names(old)))

    # Step 2.
    wait_for("a new primary", lambda: c.net.heartbeat()[0] > view and c.net.heartbeat()[1] in new, 90)
    assert not any(x and o >= op for i in new for o, _, x in read_slot(c.path(i), op)), "op N reached the other side"
    log("%s started view %d (primary R%d) without op N" % (names(new), *c.net.heartbeat()))

    # Step 3. The client stays away until the old side has settled in the new view.
    c.net.cut([CLIENT], range(c.n))
    c.net.heal(old, new)
    wait_for("the new view is durable on the old side", lambda: all(
        durable_view(c.path(i)) == (c.net.heartbeat()[0],) * 2 for i in old), 60, 0.1)
    view, q = c.net.heartbeat()
    assert q in new
    log("partition healed; %s joined view %d (superblock: view=%d log_view=%d)" % (names(old), view, view, view))
    if other_client:
        client.kill()                     # Its request is never sent again.
    return op, view, q, old


def show_slots(c, log, op, replicas):
    states = {i: read_slot(c.path(i), op) for i in replicas}
    for i in replicas:
        log("  R%d WAL slot %d: %s  superblock (view, log_view)=%s%s" % (
            i, op % SLOT_COUNT, describe(states[i]), durable_view(c.path(i)),
            "   <-- header of the old view, prepare of the new view" if two_views(states[i], op) else ""))
    return [i for i in replicas if two_views(states[i], op)]


def scenario_random(trial, n, seed, max_ms, observe, keep):
    """Level 0: kill -9 of all replicas, a random time after op N of the new view reached the replica."""
    log = make_log("random/%d#%d" % (n, trial))
    c = Cluster(n, os.path.join(WORK, "random_%d_%d" % (n, trial)))
    result = {"trial": trial}
    try:
        op, view, q, old = prepare_two_versions(c, log, False)
        delay, box, fired = random.Random(seed).uniform(0, max_ms) / 1e3, {}, threading.Event()

        def crash(begin):
            time.sleep(max(0, begin + delay - time.monotonic()))
            c.kill(range(n))
            box["ms"] = (time.monotonic() - begin) * 1e3

        def hook(frm, to, m, now):
            if to == old[0] and m.command == "prepare" and (m.op, m.view) == (op, view) and not fired.is_set():
                fired.set()
                threading.Thread(target=crash, args=(now,), daemon=True).start()
        c.net.after.append(hook)
        c.net.heal([CLIENT], range(n))
        wait_for("crash", lambda: "ms" in box, 60)
        c.reap(range(n))
        for p, _ in c.clients:
            p.kill()
        result["kill_ms"] = round(box["ms"], 1)
        log("kill -9 of all replicas %.1f ms after op N of view %d reached R%d" % (box["ms"], view, old[0]))
        result["hit"] = names(show_slots(c, log, op, range(n)))
        rest = [i for i in range(n) if i not in old and i != q]
        up = old + (rest if n == 3 else rest[1:])
        for i in up:
            c.start(i, debug=True)
        judge(c, log, result, sorted(up), observe, q, [[i] for i in range(n) if i not in up and i != q] + [[q]])
    except Exception as e:                                                     # noqa: BLE001
        result["error"] = "%s: %s" % (type(e).__name__, e)
        log("ERROR " + result["error"])
    finally:
        c.stop(keep)
    return result


def scenario_exact(trial, n, case, observe, keep):
    """Level 1: the crash is placed exactly between the two WAL writes (or after both: control)."""
    log = make_log("%s/%d#%d" % (case, n, trial))
    helper = os.path.join(WORK, "crashpoint.%d" % os.getpid())
    subprocess.run(["gcc", "-O2", "-o", helper, os.path.join(HERE, "test_bugMC-5_crashpoint.c")], check=True)
    c = Cluster(n, os.path.join(WORK, "%s_%d_%d" % (case, n, trial)), helper)
    result = {"trial": trial, "case": case}
    try:
        op, view, q, old = prepare_two_versions(c, log, True)
        if case == "window":
            for i in old:
                c.arm(i, op, view)
        else:
            def hook(frm, to, m, now):
                if frm in old and to == q and m.command == "prepare_ok" and stored(c.path(frm), op, view):
                    c.kill([frm])
            c.net.after.append(hook)
        request = c.clients[-1][0]
        c.net.heal([CLIENT], range(n))
        wait_for("crash of %s" % names(old), lambda: not any(c.alive(i) for i in old), 60)
        c.reap(old)
        for i in old:
            for line in c.grep(i, "^crashpoint"):
                log("R%d: %s" % (i, line))
        took = finished(request, 60)
        assert took is not None and c.created(1) == 100, "no valid reply to the client's request"
        rest = [i for i in range(n) if i not in old and i != q]
        wait_for("op N on the remaining backups", lambda: all(stored(c.path(i), op, view) for i in rest), 30)
        log("%s crashed; op N of view %d is committed by the others and the client has its reply" % (names(old), view))
        lose_primary_and_judge(c, log, result, op, q, old, rest, observe)
    except Exception as e:                                                     # noqa: BLE001
        result["error"] = "%s: %s" % (type(e).__name__, e)
        log("ERROR " + result["error"])
    finally:
        c.stop(keep)
        os.unlink(helper)
    return result


def lose_primary_and_judge(c, log, result, op, q, old, rest, observe):
    c.kill([q])
    c.reap([q])
    log("the primary R%d crashed and stays down; %s never crashed" % (q, names(rest)))
    result["hit"] = names(show_slots(c, log, op, sorted(old + rest)))
    with open(os.path.join(c.dir, "inspect_wal.txt"), "w") as f:
        for i in old + rest:
            f.write("R%d\n%s\n" % (i, inspect("wal", "--slot=%d" % (op % SLOT_COUNT), c.path(i))))
    c.crashpoint, c.slot = None, op % SLOT_COUNT       # Started again without the helper.
    for i in old:
        c.start(i, debug=True)
    judge(c, log, result, sorted(old + rest), observe, q, [[q]], recover=True)


def wrapped_template(n):
    """Data files of a cluster whose log has wrapped once, made with `tigerbeetle benchmark`."""
    template = os.path.join(WORK, "template_%d_wrapped" % n)
    if os.path.exists(os.path.join(template, "complete")):
        return
    c, head = Cluster(n, os.path.join(WORK, "wrapped_%d" % n)), [0]
    c.net.before.append(lambda frm, to, m: head.append(max(head.pop(), m.op)) if m.command == "prepare" else None)
    try:
        c.format()
        for i in range(n):
            c.start(i)
        with open(os.path.join(c.dir, "benchmark.log"), "wb") as out:
            p = subprocess.Popen([TB, "benchmark", c.client_addresses(), "--account-count=10",
                                  "--transfer-count=10600", "--transfer-batch-count=10", "--query-count=0"],
                                 stdin=subprocess.DEVNULL, stdout=out, stderr=out)
            assert finished(p, 300) is not None, "could not fill the log"
        wait_for("the last op on all replicas", lambda: all(stored(c.path(i), head[0]) for i in range(n)), 60)
        assert SLOT_COUNT + 20 < head[0] < 1500, "head op %d" % head[0]
    finally:
        c.stop(keep=True)
    os.makedirs(template, exist_ok=True)
    run_all([["cp", "--sparse=always", c.path(i), template] for i in range(n)])
    shutil.rmtree(c.dir)
    with open(os.path.join(template, "complete"), "w") as f:
        f.write("head op %d\n" % head[0])


def scenario_torn(trial, n, case, observe, keep):
    """Level 2: a torn prepare over an entry of the old view (or, control, of the last log cycle)."""
    log = make_log("%s/%d#%d" % (case, n, trial))
    helper = os.path.join(WORK, "crashpoint.%d" % os.getpid())
    subprocess.run(["gcc", "-O2", "-o", helper, os.path.join(HERE, "test_bugMC-5_crashpoint.c")], check=True)
    c = Cluster(n, os.path.join(WORK, "%s_%d_%d" % (case, n, trial)), helper)
    c.template = "template_%d_wrapped" % n
    result = {"trial": trial, "case": case}
    control = case == "torn-control"
    others, sessions = (CLIENT_B, CLIENT_C) if control else (CLIENT_B,), set()

    def gate(frm, to, m):
        """The other clients lose their network as soon as they have a session and send a request."""
        if to in others and m.command == "reply":
            sessions.add(to)
        elif frm in sessions and m.command == "request":
            c.net.cut([frm], range(n))
            raise OSError("partitioned")

    def other_clients():
        c.net.before.append(gate)
        for node in others:
            c.client(1000 * (100 - node), 100, node)
            wait_for("session of the client", lambda: frozenset((node, 0)) in c.net.cut_pairs, 60)
        log("%d more client(s) have a session and lose the network before they send a request" % len(others))

    try:
        op_n, view, q, old = prepare_two_versions(c, log, True, other_clients)
        c.net.before.remove(gate)
        op = op_n
        if control:                       # Op N of the new view is written completely; tear the next op.
            op = op_n + 1
            c.net.heal([CLIENT_C], range(n))
            wait_for("op N of the new view", lambda: all(stored(c.path(i), op_n, view) for i in range(n)), 60)
            log("op N=%d of view %d is stored by all replicas" % (op_n, view))
        offset, old_bytes = WAL_PREPARES + op % SLOT_COUNT * MESSAGE_SIZE_MAX, {}
        for i in old:
            with open(c.path(i), "rb") as f:
                f.seek(offset)
                old_bytes[i] = f.read(8 * SECTOR)
            log("  R%d WAL slot %d before the write: %s" % (i, op % SLOT_COUNT, describe(read_slot(c.path(i), op))))
            c.arm(i, op, view)
        c.net.heal([CLIENT, CLIENT_B], range(n))
        wait_for("crash of %s" % names(old), lambda: not any(c.alive(i) for i in old), 60)
        c.reap(old)
        for i in old:
            for line in c.grep(i, "^crashpoint"):
                log("R%d: %s" % (i, line))
        for i in old:
            with open(c.path(i), "r+b") as f:
                f.seek(offset)
                new = f.read(8 * SECTOR)
                sectors = -(-struct.unpack_from("<I", new, 96)[0] // SECTOR)
                done = 1 + trial % (sectors - 1)
                assert all(new[k * SECTOR:][:SECTOR] != old_bytes[i][k * SECTOR:][:SECTOR] for k in range(sectors))
                f.seek(offset + done * SECTOR)
                f.write(old_bytes[i][done * SECTOR:sectors * SECTOR])
            log("R%d: INJECTED torn prepare write of op %d: %d of its %d sectors are new, the others have their old "
                "content" % (i, op, done, sectors))
        assert finished(c.clients[1][0], 60) is not None and c.created(1) == 100, "no valid reply to the client"
        rest = [i for i in range(n) if i not in old and i != q]
        wait_for("the op on the remaining backups", lambda: all(stored(c.path(i), op, view) for i in rest), 30)
        log("%s crashed; op %d of view %d is committed by the others and the client has its reply"
            % (names(old), op, view))
        lose_primary_and_judge(c, log, result, op, q, old, rest, observe)
    except Exception as e:                                                     # noqa: BLE001
        result["error"] = "%s: %s" % (type(e).__name__, e)
        log("ERROR " + result["error"])
    finally:
        c.stop(keep)
        os.unlink(helper)
    return result


def judge(c, log, result, up, observe, lost, stages, recover=False):
    """The caller's view: does a request complete while `up` (a view-change quorum) is running?"""
    wait_for("status", lambda: all(c.status(i) != "starting" for i in up), 400, 0.1)
    result["head"] = names([i for i in up if c.status(i) == "recovering_head"])
    log("running: %s; down: %s; status: %s" % (
        names(up), names([i for i in range(c.n) if i not in up]), {("R%d" % i): c.status(i) for i in up}))
    for i in up:
        if c.slot is not None:
            for line in c.grep(i, r"recover_slot: recovered slot=0*%d label=(?!@P)" % c.slot):
                log("  R%d: %s" % (i, line[line.index("recover_slot"):]))
    before = {k: v[0] for k, v in list(c.net.seen.items())}
    ignored = r"on_exit_view: ignoring \(status=[^)]*recovering_head\)"
    votes_before = sum(len(c.grep(i, ignored)) for i in up)
    client = c.client(1000, 1)
    took = finished(client, observe)
    quorum = "%d/%d" % (len(up), c.n)
    result["up"], result["served"] = quorum, took is not None
    if took is not None:
        assert c.created(-1) == 1, "no valid reply"
        log("RESULT available: %s replicas up, a new request completed after %.1f s" % (quorum, took))
        if recover:
            took = c.recover(lost, 60)
            result["recover"] = took is not None
            log("  `tigerbeetle recover` for R%d: %s" % (
                lost, "completed after %.1f s" % took if took is not None else "did not complete in 60 s"))
        return
    log("RESULT STUCK: %s replicas up and connected, no primary, a new request did not complete in %d s"
        % (quorum, observe))
    votes = {"R%d->R%d" % (f, t): v[0] - before.get((f, t, m), 0)
             for (f, t, m), v in sorted(c.net.seen.items()) if m == "exit_view" and f in up and t in up}
    result["ignored"] = sum(len(c.grep(i, ignored)) for i in up) - votes_before
    log("  view-change votes (exit_view) delivered meanwhile: %s; ignored because of status=recovering_head: %d"
        % ({k: v for k, v in votes.items() if v}, result["ignored"]))
    for i in up:
        waiting = c.grep(i, r"on_exit_view: .*waiting for quorum")
        log("  R%d status=%s%s" % (i, c.status(i), "; last vote count: " + waiting[-1].split("on_exit_view: ")[1]
                                   if waiting else ""))

    if recover:
        result["recover"] = c.recover(lost, 20) is not None
        log("  `tigerbeetle recover` for the lost R%d: %s" % (
            lost, "completed" if result["recover"] else "did not complete in 20 s"))
    stuck = [i for i in up if c.status(i) == "recovering_head"]
    c.kill(stuck)                         # A restart does not help: the same slot is read again.
    c.reap(stuck)
    for i in stuck:
        c.start(i, debug=True)
    wait_for("status", lambda: all(c.status(i) != "starting" for i in stuck), 400, 0.1)
    took = finished(client, 15)
    log("  restarted %s: status %s, the request %s" % (
        names(stuck), [c.status(i) for i in stuck],
        "completed" if took is not None else "is still pending after 15 s"))
    result["restart"] = took is not None

    for more in stages:
        if took is not None:
            break
        for i in more:
            c.start(i, debug=True)
        up = sorted(up + more)
        limit = 180 if more == stages[-1] else 60
        took = finished(client, limit)
        result["served_with_%d/%d" % (len(up), c.n)] = took is not None
        log("  started %s as well (%d/%d up): the request %s; status %s" % (
            names(more), len(up), c.n,
            "completed after %.1f s" % took if took is not None else "is STILL PENDING after %d s" % limit,
            {("R%d" % i): c.status(i) for i in up}))


def make_log(name):
    begin = time.monotonic()

    def log(text):
        print("[%s %6.1fs] %s" % (name, time.monotonic() - begin, text), flush=True)
    return log


def run_trials(trials, jobs):
    """Runs each trial (a tuple of arguments for `one`) in its own process."""
    out = subprocess.run([TB, "version", "--verbose"], stdin=subprocess.DEVNULL, capture_output=True, text=True).stdout
    print("binary: %s  %s\n" % (TB, "  ".join(
        x for x in out.splitlines() if re.search(r"^TigerBeetle|build.mode|git_commit|direct_io=", x))), flush=True)
    todo, running, results = list(trials), {}, []
    while todo or running:
        while todo and len(running) < jobs:
            args = todo.pop(0)
            out = open(os.path.join(WORK, "%s_%s_%s.out" % args[:3]), "w+")
            running[args] = (subprocess.Popen([sys.executable, os.path.abspath(__file__), "one", *map(str, args)],
                                              stdin=subprocess.DEVNULL, stdout=out, stderr=out), out)
        for args, (p, out) in list(running.items()):
            if p.poll() is not None:
                out.seek(0)
                text = out.read()
                out.close()
                print(text, flush=True)
                results.append(json.loads(text.strip().splitlines()[-1]))
                del running[args]
        time.sleep(0.2)
    return sorted(results, key=lambda r: (r.get("case", ""), r["trial"]))


def summary(results, control):
    """`control(r)`: the crash did not fall between the two writes."""
    print("%-14s %-10s %-18s %-17s %s" % ("trial", "kill at", "two views in slot", "recovering_head", "a new request"))
    for r in results:
        name = "%s#%d" % (r.get("case", "random"), r["trial"])
        if "served" not in r:             # Stopped before the crash or before the result.
            print("%-14s %s" % (name, r["error"]))
            continue
        later = ["%s up: %s" % (k[12:], "served" if v else "STUCK") for k, v in r.items() if k.startswith("served_with_")]
        print("%-14s %-10s %-18s %-17s %s up: %s%s" % (
            name, "%.1f ms" % r["kill_ms"] if "kill_ms" in r else "exact", r["hit"] or "-", r["head"] or "-",
            r["up"], "served" if r["served"] else "STUCK", "".join("; " + x for x in later + (
                ["a later step failed: " + r["error"]] if "error" in r else []))))
    ok = [r for r in results if "served" in r]
    torn = any(r.get("case", "").startswith("torn") for r in results)
    for title, group in (("torn write over an old-view entry" if torn else "crash between the two WAL writes",
                          [r for r in ok if not control(r)]),
                         ("over a last-cycle entry (control)" if torn else "crash at another time (control)",
                          [r for r in ok if control(r)])):
        print("%-34s no primary, no service: %d/%d" % (title + ":", sum(not r["served"] for r in group), len(group)))
    if len(ok) < len(results):
        print("trials without a result: %d" % (len(results) - len(ok)))


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "one":
        kind, n, trial, extra, max_ms, observe, keep = sys.argv[2:9]
        if kind == "random":
            r = scenario_random(int(trial), int(n), int(extra), float(max_ms), float(observe), keep == "True")
        else:
            scenario = scenario_torn if kind.startswith("torn") else scenario_exact
            r = scenario(int(trial), int(n), kind, float(observe), keep == "True")
        print(json.dumps(r), flush=True)
        os._exit(0)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="scenario", required=True)
    for name, trials in (("random", 12), ("exact", 2), ("torn", 2)):
        s = sub.add_parser(name)
        s.add_argument("--replicas", type=int, choices=(3, 6), default=3)
        s.add_argument("--trials", type=int, default=trials)
        s.add_argument("--first", type=int, default=0, help="number of the first trial")
        s.add_argument("--jobs", type=int, default=4, help="trials that run at the same time")
        s.add_argument("--observe", type=float, default=60, help="seconds to wait for a primary")
        s.add_argument("--keep", action="store_true", help="keep the data files")
        if name == "random":
            s.add_argument("--max-ms", type=float, default=40)
            s.add_argument("--seed", type=int, default=1000)
        else:
            s.add_argument("--case", default="both", choices=("both",) + (
                ("window", "after-header") if name == "exact" else ("torn", "torn-control")))
    s = sub.add_parser("summary", help="print the table again from the saved output of trials")
    s.add_argument("files", nargs="+")
    a = parser.parse_args()
    if a.scenario == "summary":
        results = []
        for name in a.files:
            with open(name) as f:
                results.append(json.loads(f.read().strip().splitlines()[-1]))
        return summary(sorted(results, key=lambda r: (r.get("case", ""), r["trial"])),
                       lambda r: r["case"] in CONTROLS if "case" in r else not r["hit"])
    os.makedirs(WORK, exist_ok=True)
    numbers = range(a.first, a.first + a.trials)
    if a.scenario == "random":
        results = run_trials([("random", a.replicas, k, a.seed + k, a.max_ms, a.observe, a.keep) for k in numbers], a.jobs)
        summary(results, lambda r: not r["hit"])
    else:
        if a.scenario == "torn":
            wrapped_template(a.replicas)
        cases = ("window", "after-header") if a.scenario == "exact" else ("torn", "torn-control")
        cases = cases if a.case == "both" else (a.case,)
        results = run_trials([(x, a.replicas, k, 0, 0, a.observe, a.keep) for k in numbers for x in cases], a.jobs)
        summary(results, lambda r: r["case"] in CONTROLS)


if __name__ == "__main__":
    main()
