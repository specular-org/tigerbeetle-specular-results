#!/usr/bin/env python3
"""
One client reply that no running peer can provide blocks the repair of all other client replies.

Everything here runs the real, unmodified `tigerbeetle` binary: three replica processes, and
`tigerbeetle repl` / `tigerbeetle benchmark` as the clients. The network is a set of TCP proxies that
understand the framing of the messages (to cut links, and to count messages). They never create or
change a message.

    R0  the replica that lags and state-syncs     c1  a client that has its reply and has terminated;
    R1  the primary                                   it owns reply slot 0
    R2  the replica that fails                    c2  a client whose reply gets lost in the network;
                                                      it owns reply slot 1 and waits
                                                  c3  like c1; it owns reply slot 2

Common part of all cases
    1. R0 is killed. c1, c2 and c3 each commit one request (on R1 and R2). The network of c2 fails
       before it gets its reply, so c2 keeps waiting. Other clients commit > 2 checkpoints.
    2. The case damages one 4 KiB sector on the disk of R1: a latent sector error (see DAMAGE).
    3. R2 fails, R0 restarts and state-syncs from R1.

Then
    link-*  The network of c2 comes back, except for its link to the primary R1. c2 is connected to R0,
            R0 is connected to R1, and R1 has the reply to c2 on its disk.
    loss-*  R2 is replaced with `tigerbeetle recover`. All three replicas run and are connected for a
            while. Then R1 is lost for good. The network of c2 comes back completely.

DAMAGE
    *-bug          the reply to c1 (slot 0). It is useless for c1, which got it long ago.
    *-control      nothing.
    link-higher    the reply to c3 (slot 2). The same fault, but behind c2 and not before it.

Expected: a damaged reply can only affect its own client, so c2 always gets its reply.
Observed: in the *-bug cases c2 never gets it. R0 (and the replacement of R2) ask for the reply to c1
again and again and never for the ones to c2 and c3.

At the end of link-bug the damaged sector is restored. This shows that nothing else was missing.

Usage:  python3 test_bugMC-8_reply_repair_blocked.py [--bin PATH] [--window SECONDS] [--dir DIR]
                                                     [--cases a,b] [--logs DIR] [--direct-io]
Exit status 0: the bug was reproduced and all controls passed.
"""
import argparse
import collections
import ctypes
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

TB = "/mnt/run/tigerbeetle/tigerbeetle"
CASES = ["link-bug", "link-control", "link-higher", "loss-bug", "loss-control"]

# Layout of the data file, see `tigerbeetle inspect constants`:
# superblock 96 KiB, wal_headers 256 KiB, wal_prepares 1 GiB, client_replies 64 x 1 MiB.
REPLIES = 96 * 1024 + 256 * 1024 + 1024 * 1024 * 1024
SLOT_SIZE = 1024 * 1024
SECTOR = 4096

# src/vsr.zig, `Command` and `Operation`; offsets in src/vsr/message_header.zig.
REQUEST, REPLY, GET_REPLY = 5, 8, 16
STATE_MACHINE_OPERATIONS = 128


def u32(b, at): return struct.unpack_from("<I", b, at)[0]
def u64(b, at): return struct.unpack_from("<Q", b, at)[0]
def u128(b, at): return int.from_bytes(b[at:at + 16], "little")


class Reply:
    """The header of a reply message."""
    def __init__(self, b):
        self.checksum, self.size, self.command = u128(b, 0), u32(b, 96), b[114]
        self.client, self.op = u128(b, 192), u64(b, 208)
        self.request, self.operation = u32(b, 232), b[236]


def die_with_parent():
    ctypes.CDLL("libc.so.6").prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG


class Link:
    """A network link: a TCP proxy for one destination that forwards whole messages."""
    def __init__(self, listen, target, on_message=None):
        self.target, self.on_message = target, on_message
        self.up = True
        self.sockets = set()
        self.count = collections.Counter()  # (direction, command, client, op) -> messages
        self.lock = threading.Lock()
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(listen)
        self.listener.listen(64)
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            near, _ = self.listener.accept()
            with self.lock:
                self.sockets.add(near)
            if self.up:
                try:
                    far = socket.create_connection(self.target, timeout=2)
                    far.settimeout(None)
                    far.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    near.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    self.close(near)
                    continue
                with self.lock:
                    self.sockets.add(far)
                threading.Thread(target=self.pump, args=(far, near, "<"), daemon=True).start()
            else:
                far = None  # A cut link: what arrives here gets lost.
            threading.Thread(target=self.pump, args=(near, far, ">"), daemon=True).start()

    def pump(self, source, target, direction):
        buffer = bytearray()
        try:
            while True:
                data = source.recv(1 << 18)
                if not data:
                    break
                if not self.up or target is None:
                    buffer.clear()
                    continue
                buffer += data
                while len(buffer) >= 256:
                    size = u32(buffer, 96)
                    assert 256 <= size <= SLOT_SIZE
                    if len(buffer) < size:
                        break
                    message = bytes(buffer[:size])
                    del buffer[:size]
                    if not self.up:
                        break
                    self.record(direction, message)
                    target.sendall(message)
                    if self.on_message:
                        self.on_message(self, direction, message)
        except OSError:
            pass
        finally:
            self.close(source)
            if target:
                self.close(target)

    def record(self, direction, m):
        command = m[114]
        if command == GET_REPLY:
            key = (direction, command, u128(m, 160), u64(m, 176))
        elif command == REPLY:
            key = (direction, command, u128(m, 192), u64(m, 208))
        elif command == REQUEST:
            key = (direction, command, u128(m, 160), m[196])
        else:
            return
        with self.lock:
            self.count[key] += 1

    def close(self, s):
        with self.lock:
            self.sockets.discard(s)
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        s.close()

    def cut(self):
        self.up = False

    def heal(self):
        self.up = True
        with self.lock:
            sockets = list(self.sockets)
        for s in sockets:
            self.close(s)  # The peers connect again.

    def total(self, direction, command, client, op=None):
        with self.lock:
            return sum(n for (d, c, i, o), n in self.count.items()
                       if (d, c, i) == (direction, command, client) and op in (None, o))


class Case:
    def __init__(self, name, args):
        self.name, self.args = name, args
        self.index = CASES.index(name)
        self.dir = os.path.join(args.dir, name)
        self.logs = os.path.join(args.logs, name)
        shutil.rmtree(self.logs, ignore_errors=True)
        os.makedirs(self.dir)
        os.makedirs(self.logs)
        self.processes = {}
        self.started = time.time()
        self.failures = []
        self.development = [] if args.direct_io else ["--development"]
        # An address of its own for every replica and every link, so nothing collides.
        self.real = [f"127.208.{self.index}.{10 + r}" for r in range(3)]
        self.port = args.port

    # -- output -----------------------------------------------------------------------------------
    def say(self, text):
        print(f"[{self.name:>12} {time.time() - self.started:6.1f}s] {text}", flush=True)

    def check(self, ok, text):
        self.say(("ok:   " if ok else "FAIL: ") + text)
        if not ok:
            self.failures.append(text)
        return ok

    # -- processes --------------------------------------------------------------------------------
    def path(self, r): return os.path.join(self.dir, f"0_{r}.tigerbeetle")

    def log(self, r): return os.path.join(self.logs, f"r{r}.log")

    def addresses(self, hosts): return ",".join(f"{h}:{self.port}" for h in hosts)

    def spawn(self, name, arguments, log):
        with open(log, "ab") as f:
            p = subprocess.Popen([self.args.bin] + arguments, stdin=subprocess.DEVNULL, stdout=f,
                                 stderr=f, preexec_fn=die_with_parent)
        self.processes[name] = p
        return p

    def run(self, arguments, log, timeout=120):
        p = self.spawn("run", arguments, log)
        try:
            p.wait(timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
            raise RuntimeError(f"no answer in {timeout} s: {' '.join(arguments)[:200]}")
        if p.returncode != 0:
            raise RuntimeError(f"exit status {p.returncode}: {' '.join(arguments)[:200]}")

    def replica_start(self, r, debug=True):
        hosts = list(self.real)
        if r == 0:
            hosts[1] = self.r0_r1_host  # R0 connects to R1 through the proxy.
        self.spawn(f"r{r}", ["start", *self.development, "--cache-grid=256MiB",
                             *(["--experimental", "--log-debug"] if debug else []),
                             f"--addresses={self.addresses(hosts)}", self.path(r)], self.log(r))

    def replica_kill(self, r):
        self.processes[f"r{r}"].kill()
        self.processes[f"r{r}"].wait()

    def alive(self, r): return self.processes[f"r{r}"].poll() is None

    def repl(self, command, name, hosts=None, timeout=60):
        log = os.path.join(self.logs, f"{name}.log")
        self.run(["repl", "--cluster=0", f"--addresses={self.addresses(hosts or self.real)}",
                  f"--command={command}"], log, timeout)
        return open(log).read()

    # -- disk -------------------------------------------------------------------------------------
    def disk(self, r, slot, data=None, size=SECTOR):
        """Reads or writes the start of a reply slot in the data file, past all caches."""
        at = REPLIES + slot * SLOT_SIZE
        fd = os.open(self.path(r), os.O_RDWR | os.O_DSYNC)
        try:
            if data is None:
                os.posix_fadvise(fd, at, SLOT_SIZE, os.POSIX_FADV_DONTNEED)
                return os.pread(fd, size, at)
            os.pwrite(fd, data, at)
            os.posix_fadvise(fd, at, SLOT_SIZE, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)

    def reply(self, r, slot):
        reply = Reply(self.disk(r, slot, size=256))
        return reply if reply.command == REPLY else None

    def has(self, r, slot, reply):
        found = self.reply(r, slot)
        return found is not None and found.checksum == reply.checksum

    def wait(self, condition, what, timeout=90):
        end = time.time() + timeout
        while not condition():
            if time.time() > end:
                raise RuntimeError(f"timeout: {what}")
            time.sleep(0.05)

    def in_log(self, r, pattern, start=0):
        with open(self.log(r), errors="replace") as f:
            f.seek(start)
            return re.findall(pattern, f.read())

    # -- the test ---------------------------------------------------------------------------------
    def execute(self):
        self.setup()
        self.lag_and_sync()
        if self.name.startswith("link"):
            self.link()
        else:
            self.loss()
        for r in range(3):
            if self.name.startswith("link") and r == 2 or self.name.startswith("loss") and r == 1:
                continue  # The replica that failed.
            self.check(self.alive(r), f"R{r} is still running")

    def setup(self):
        for r in range(3):
            self.run(["format", *self.development, "--cluster=0", f"--replica={r}",
                      "--replica-count=3", self.path(r)], os.path.join(self.logs, "format.log"))
        self.r0_r1_host = f"127.208.{self.index}.31"
        self.r0_r1 = Link((self.r0_r1_host, self.port), (self.real[1], self.port))
        self.c2_hosts = [f"127.208.{self.index}.{40 + r}" for r in range(3)]
        self.c2_links = [Link((h, self.port), (self.real[r], self.port), self.on_c2_message)
                         for r, h in enumerate(self.c2_hosts)]
        self.c2_id = None
        for r in range(3):
            self.replica_start(r, debug=r == 1)
        self.wait(lambda: self.in_log(1, r"view=\S* primary|transition_to_normal"), "start")

    def on_c2_message(self, link, direction, message):
        """The network of c2 fails when its request has just reached the primary R1."""
        if direction == ">" and message[114] == REQUEST:
            self.c2_id = u128(message, 160)
            if message[196] >= STATE_MACHINE_OPERATIONS and link is self.c2_links[1] and \
                    not self.c2_cut.is_set():
                for other in self.c2_links:
                    other.cut()
                self.c2_cut.set()

    def lag_and_sync(self):
        self.replica_kill(0)
        self.say("R0 is down")

        self.repl("create_accounts id=1 ledger=1 code=1, id=2 ledger=1 code=1", "c1")
        self.wait(lambda: self.reply(1, 0) and self.reply(1, 0).operation >= 128, "reply to c1")
        self.c1_reply = self.reply(1, 0)
        self.say(f"c1 got its reply (slot 0, op {self.c1_reply.op}) and has terminated")

        self.c2_cut = threading.Event()
        self.c2_log = os.path.join(self.logs, "c2.log")
        self.c2 = self.spawn("c2", ["repl", "--cluster=0", "--log-debug",
                                    f"--addresses={self.addresses(self.c2_hosts)}",
                                    "--command=create_transfers id=100 debit_account_id=1 "
                                    "credit_account_id=2 amount=7 ledger=1 code=1"], self.c2_log)
        self.wait(self.c2_cut.is_set, "request of c2")
        self.wait(lambda: all(self.reply(r, 1) and self.reply(r, 1).operation >= 128
                              for r in (1, 2)), "reply to c2")
        self.c2_reply = self.reply(1, 1)
        self.check(self.c2_reply.client == self.c2_id and self.has(2, 1, self.c2_reply),
                   f"the request of c2 is committed (slot 1, op {self.c2_reply.op}), R1 and R2 have "
                   "the reply on disk")
        self.check(self.c2.poll() is None, "c2 did not get the reply, its network has failed")

        self.repl("lookup_accounts id=1", "c3")
        self.wait(lambda: self.reply(1, 2) and self.reply(1, 2).operation >= 128, "reply to c3")
        self.c3_reply = self.reply(1, 2)
        self.say(f"c3 got its reply (slot 2, op {self.c3_reply.op}) and has terminated")

        self.load(2300, "load-1")
        self.say("other clients have committed more than two checkpoints")

        self.damaged = {"link-bug": 0, "loss-bug": 0, "link-higher": 2}.get(self.name)
        if self.damaged is not None:
            self.damaged_reply = self.reply(1, self.damaged)
            self.sector = self.disk(1, self.damaged)
            self.disk(1, self.damaged, os.urandom(SECTOR))
            self.say(f"latent sector error on R1: the reply in slot {self.damaged} "
                     f"(op {self.damaged_reply.op}) is damaged")
        self.replica_kill(2)
        self.say("R2 has failed")
        self.replica_start(0)
        self.repl("lookup_accounts id=1", "other-1")  # Needs R0, because R2 is down.
        ranges = self.in_log(0, r"sync: ops=\S+")
        self.check(bool(ranges), f"R0 has state-synced ({ranges[-1] if ranges else '-'}), "
                   "and the cluster commits with R0 and R1")

    def load(self, count, name):
        self.run(["benchmark", f"--addresses={self.addresses(self.real)}", "--clients=8",
                  "--account-count=16", "--transfer-batch-count=1", f"--transfer-count={count}",
                  "--query-count=0"], os.path.join(self.logs, f"{name}.log"), 500)

    def asked(self, log_of, client):
        """How often replica `log_of` has sent get_reply for this client, to any replica."""
        return len(self.in_log(log_of, r"sending get_reply to replica \d+: [^\n]*\.reply_client="
                               + str(client) + r"\b"))

    def failed_reads(self, r):
        """How often replica r tried to repeat the reply to c2 from its own disk and failed."""
        return len(self.in_log(r, r"read_reply: (?:corrupt reply|unexpected header) \(client="
                               + str(self.c2_id) + r"\b"))

    def c2_wait(self, timeout):
        begin = time.time()
        try:
            self.c2.wait(timeout)
        except subprocess.TimeoutExpired:
            return None
        return time.time() - begin

    def expect_c2_served(self, timeout, event="its network came back"):
        seconds = self.c2_wait(timeout)
        if self.check(seconds is not None and self.c2.returncode == 0,
                      f"c2 got its reply {seconds:.1f} s after {event}" if seconds is not None else
                      f"c2 has no reply {timeout} s after {event}"):
            result = [l for l in open(self.c2_log) if "created" in l or "status" in l]
            self.say("      its output: " + " ".join(result[-1].split() if result else ["(none)"]))

    def link(self):
        self.c2_links[0].heal()
        self.say("the network of c2 is back, except for its link to the primary R1")
        if self.name != "link-bug":
            self.expect_c2_served(self.args.window)
            self.check(self.has(0, 1, self.c2_reply), "R0 has the reply to c2 on its disk")
            self.check(self.has(0, 2, self.c3_reply) == (self.name == "link-control"),
                       "R0 " + ("has" if self.has(0, 2, self.c3_reply) else "does not have") +
                       " the reply to c3 on its disk")
            self.next_checkpoint(done=self.name == "link-control")
            return

        self.next_checkpoint(done=False)
        seconds = self.c2_wait(self.args.window)
        self.report_blocked(0)
        requests = self.c2_links[0].total(">", REQUEST, self.c2_id)
        replies = self.c2_links[0].total("<", REPLY, self.c2_id, self.c2_reply.op)
        self.check(seconds is None and requests > 1 and replies == 0, f"BUG: c2 still waits after "
                   f"{self.args.window} s: its request reached R0 {requests} times, R0 could not read "
                   f"the reply {self.failed_reads(0)} times and sent {replies} replies")
        asked_r1 = self.r0_r1.total(">", GET_REPLY, self.c1_reply.client)
        sent_r1 = self.r0_r1.total("<", REPLY, self.c2_id)
        self.check(asked_r1 > 0 and self.r0_r1.total(">", GET_REPLY, self.c2_id) == 0 == sent_r1,
                   f"BUG: on the link R0 -> R1 there were {asked_r1} get_reply for c1, "
                   f"0 for c2 (and {sent_r1} replies to c2 back)")
        self.check(self.has(1, 1, self.c2_reply) and not self.has(0, 1, self.c2_reply),
                   "R1 has the reply to c2 on its disk all the time, R0 does not have it")

        self.disk(1, 0, self.sector)
        begin = time.time()
        self.say("the damaged sector of c1 on R1 is restored; nothing else changes")
        self.wait(lambda: self.has(0, 0, self.c1_reply) and self.has(0, 1, self.c2_reply) and
                  self.has(0, 2, self.c3_reply), "repair", 30)
        self.check(True, f"R0 has the replies to c1, c2 and c3 after {time.time() - begin:.1f} s")
        self.expect_c2_served(90, "R0 got it")

    def next_checkpoint(self, done):
        """R0 takes part in everything else. Does its state sync end at the next checkpoint?"""
        start = os.path.getsize(self.log(0))
        self.load(1000, "load-2")
        self.wait(lambda: self.in_log(0, r"checkpoint_superblock done", start), "checkpoint")
        finished = bool(self.in_log(0, r"sync: done", start))
        self.check(finished == done, "R0 has written the next checkpoint; its state sync is " +
                   ("finished ('sync: done')" if finished else "NOT finished (no 'sync: done')"))

    def report_blocked(self, r):
        c1, c2, c3 = [self.asked(r, c) for c in (self.c1_reply.client, self.c2_id,
                                                 self.c3_reply.client)]
        fired = len(self.in_log(r, r"journal_repair_timeout fired"))
        self.check(c1 > 100 and c2 == 0 and c3 == 0,
                   f"BUG: R{r} has sent {c1} get_reply for the reply to c1, {c2} for the one to c2 "
                   f"and {c3} for the one to c3 (its repair timer fired {fired} times)")

    def loss(self):
        os.remove(self.path(2))
        self.run(["recover", *self.development, "--cluster=0", "--replica=2", "--replica-count=3",
                  f"--addresses={self.addresses(self.real)}", self.path(2)],
                 os.path.join(self.logs, "recover.log"), 120)
        os.rename(self.log(2), self.log(2) + ".first")
        self.replica_start(2)
        self.wait(lambda: self.in_log(2, r"sync: ops=\S+"), "sync of the new R2")
        self.repl("lookup_accounts id=1", "other-2")
        self.say("R2 is replaced (`tigerbeetle recover`) and has synced; all three replicas run")

        time.sleep(self.args.window / 2)
        bug = self.name == "loss-bug"
        if bug:
            self.report_blocked(0)
            self.report_blocked(2)
        copies = [r for r in range(3) if self.has(r, 1, self.c2_reply)]
        self.check(copies == ([1] if bug else [0, 1, 2]),
                   f"{self.args.window / 2:.0f} s later the reply to c2 is on the disks of {copies}")

        self.replica_kill(1)
        os.rename(self.path(1), self.path(1) + ".lost")
        self.say("R1 is lost with its disk")
        output = self.repl("lookup_transfers id=100", "other-3")
        self.check('"amount": "7"' in output or "amount" in output,
                   "R0 and R2 serve other clients; the transfer of c2 exists")
        for link in self.c2_links:
            link.heal()
        self.say("the network of c2 is back completely")
        if not bug:
            self.expect_c2_served(self.args.window)
            return
        seconds = self.c2_wait(self.args.window)
        sent = [self.c2_links[r].total(">", REQUEST, self.c2_id) for r in (0, 2)]
        got = [self.c2_links[r].total("<", REPLY, self.c2_id, self.c2_reply.op) for r in (0, 2)]
        self.check(seconds is None and min(sent) > 0 and got == [0, 0], f"BUG: c2 still waits after "
                   f"{self.args.window} s: its request reached R0 {sent[0]} times and R2 {sent[1]} "
                   f"times, they sent {sum(got)} replies")
        self.check(not any(self.has(r, 1, self.c2_reply) for r in (0, 2)),
                   "BUG: no replica has the reply to c2 any more: it is lost for good")

    def stop(self):
        for p in self.processes.values():
            if p.poll() is None:
                p.kill()
                p.wait()


def run_case(name, args):
    case = Case(name, args)
    try:
        case.execute()
    except Exception as error:  # Any error means that the case has no result.
        case.check(False, f"{type(error).__name__}: {error}")
    finally:
        case.stop()
        shutil.rmtree(case.dir, ignore_errors=True)
    case.say("=> " + ("as expected" if not case.failures else "UNEXPECTED: "
                      + "; ".join(case.failures)))
    return 1 if case.failures else 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", default=TB)
    parser.add_argument("--window", type=int, default=60)
    parser.add_argument("--dir")
    parser.add_argument("--logs")
    parser.add_argument("--port", type=int, default=3801)
    parser.add_argument("--cases", default=",".join(CASES))
    parser.add_argument("--direct-io", action="store_true",
                        help="run the replicas without --development; --dir must support O_DIRECT")
    parser.add_argument("--one", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.one:
        sys.exit(run_case(args.one, args))

    parent = args.dir or ("/dev/shm" if os.path.isdir("/dev/shm") else None)
    args.dir = tempfile.mkdtemp(prefix="mc8-", dir=parent)
    args.logs = args.logs or os.path.join(args.dir, "logs")
    os.makedirs(args.logs, exist_ok=True)
    version = subprocess.run([args.bin, "version"], capture_output=True, text=True).stdout.strip()
    print(f"{version}\nlogs: {args.logs}", flush=True)
    try:
        children = {}
        for name in args.cases.split(","):
            children[name] = subprocess.Popen(
                [sys.executable, "-I", os.path.abspath(__file__), "--one", name, "--bin", args.bin,
                 "--window", str(args.window), "--dir", args.dir, "--logs", args.logs,
                 "--port", str(args.port)] + (["--direct-io"] if args.direct_io else []),
                stdin=subprocess.DEVNULL)
        failed = [name for name, child in children.items() if child.wait() != 0]
    finally:
        for child in children.values():
            child.poll() is None and child.terminate()
        for name in children:
            shutil.rmtree(os.path.join(args.dir, name), ignore_errors=True)
        if not args.logs.startswith(args.dir):
            shutil.rmtree(args.dir, ignore_errors=True)
    print()
    for name in children:
        kind = "bug reproduced" if name.endswith("bug") else "control passed"
        print(f"{name:>12}: {'no result / unexpected' if name in failed else kind}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
