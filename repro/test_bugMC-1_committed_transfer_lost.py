#!/usr/bin/env python3
"""
An acknowledged transfer disappears after ONE lost WAL write and two restarts of one replica.

The test drives an unmodified `tigerbeetle` server binary: a real three-replica cluster on
localhost, real data files, and `tigerbeetle repl` sessions as clients. Nothing in the server is
patched and no message is forged.

Roles (view 1): P = primary, B = backup that becomes the next primary, N = the other backup.

  1. N is down. P and B form the replication quorum.
  2. Eight clients each create one transfer at the same time. B acknowledges the first op(s), P
     commits them and replies `created`. B crashes while the prepares of the later ops are on its
     disk but their redundant headers are not. P crashes too.
  3. STORAGE FAULT, the only injected step: B's write of the prepare of op X (acknowledged) never
     reached the disk. The test puts back the exact bytes that the slot held before the write.
  4. FIRST RESTART of B; N is back, P stays down. B knows that slot X is faulty and does not nack
     op X, so the view change waits for P. This is the correct and safe behaviour.
  5. SECOND RESTART of B. B has forgotten the fault and now nacks op X. Together with N, which never
     received it, that is a nack quorum: op X is truncated and the cluster continues without it.
  6. P comes back. It replaces its own copy too, or it aborts because the cluster's log now
     contradicts ops that it has already committed.

Scenarios in which the transfer is expected to be lost
  lost_write          steps 1-6
  lost_write_wrapped  steps 1-6 after more than 1024 ops: slot X held an older prepare, not an empty
                      one. This is the state of every cluster that has been in use for a while.
  primary_paused      steps 1-6, but P is suspended (as if partitioned) instead of crashed, and it
                      continues in step 6 with the memory that it had in step 2.
Scenarios in which the transfer must survive
  public_api          no lost write and no control over the timing: requests, crashes, restarts
  crash_timing        steps 1-6 without step 3, i.e. the same crashes, but the disk is healthy
  one_restart         without step 5: the slot is still known to be faulty
  no_header_rewrite   B crashes only after all its header writes have finished, so the first restart
                      does not write a header sector. Same lost write, same two restarts.

Usage
  python3 test_bugMC-1_committed_transfer_lost.py                 # all scenarios, in parallel
  python3 test_bugMC-1_committed_transfer_lost.py --scenario lost_write
  Options: --binary PATH  server binary (default: $TIGERBEETLE, /mnt/run/tigerbeetle/tigerbeetle)
           --dir PATH     work directory, needs 3.2 GiB per scenario (default: under /dev/shm)
           --logs PATH    where to keep the replica logs (default: ./tb-repro-logs)
           --fixed        the server is expected to be fixed: the transfer must survive everywhere

Exit status: 0 = the transfer was lost or survived as listed above, 1 = otherwise.
"""
import argparse
import ctypes
import os
import pty
import random
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time

SECTOR = 4096
HEADER = 256
HEADERS_PER_SECTOR = SECTOR // HEADER
SLOTS = 1024                                # journal_slot_count
PREPARE_MAX = 1 << 20                       # message_size_max
WAL_HEADERS = 96 * 1024                     # zone offsets, see `tigerbeetle inspect constants`
WAL_PREPARES = WAL_HEADERS + SLOTS * HEADER
RESERVED, CREATE_TRANSFERS = 0, 147
OPERATIONS = {0: "reserved", 1: "root", 2: "register", 4: "pulse", 140: "lookup_accounts",
              146: "create_accounts", 147: "create_transfers"}
CLIENTS = 8                                 # pipeline_prepare_queue_max

SCENARIOS = {
    "lost_write": dict(expect_loss=True),
    "lost_write_wrapped": dict(expect_loss=True, wrap=True),
    "primary_paused": dict(expect_loss=True, pause_primary=True),
    "public_api": dict(expect_loss=False, lose_write=False, crash_early=False, stall=False),
    "crash_timing": dict(expect_loss=False, lose_write=False),
    "one_restart": dict(expect_loss=False, second_restart=False),
    "no_header_rewrite": dict(expect_loss=False, crash_early=False),
}

NEW_PRIMARY = r"transition_to_normal_from_view_change_status.* primary$"
AWAITING_REPAIR = r"on_join_view: view=\d+ quorum received, awaiting repair"


class Retry(Exception):
    """The crash did not land in the wanted window. Nothing was injected yet: try again."""


class Header:
    """The fields of `vsr.Header.Prepare` that the test needs."""

    def __init__(self, raw):
        self.raw = bytes(raw[:HEADER])
        self.checksum = int.from_bytes(self.raw[0:16], "little")
        self.size, _, self.view = struct.unpack_from("<III", self.raw, 96)
        self.op, self.commit, self.timestamp = struct.unpack_from("<QQQ", self.raw, 224)
        self.operation = self.raw[252]

    def __str__(self):
        name = OPERATIONS.get(self.operation, self.operation)
        return (f"op={self.op} operation={name} view={self.view} commit={self.commit} "
                f"checksum={self.checksum:032x}")


class Disk:
    """The write-ahead log inside a data file."""

    def __init__(self, path):
        self.path = path
        self.fd = os.open(path, os.O_RDONLY)

    def header_sector(self, slot):
        first = slot // HEADERS_PER_SECTOR * HEADERS_PER_SECTOR
        raw = os.pread(self.fd, SECTOR, WAL_HEADERS + first * HEADER)
        return [Header(raw[i * HEADER:]) for i in range(HEADERS_PER_SECTOR)]

    def header(self, slot):
        return self.header_sector(slot)[slot % HEADERS_PER_SECTOR]

    def head(self):
        raw = os.pread(self.fd, SLOTS * HEADER, WAL_HEADERS)
        headers = [Header(raw[i * HEADER:]) for i in range(SLOTS)]
        return max(h.op for h in headers if h.operation != RESERVED)

    def prepare(self, slot, size=SECTOR):
        return os.pread(self.fd, size, WAL_PREPARES + slot * PREPARE_MAX)

    def restore_prepare(self, slot, old):
        fd = os.open(self.path, os.O_WRONLY)
        try:
            assert os.pwrite(fd, old, WAL_PREPARES + slot * PREPARE_MAX) == len(old)
            os.fsync(fd)
        finally:
            os.close(fd)


def die_with_parent():
    ctypes.CDLL(None).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG


class Session:
    """An interactive `tigerbeetle repl`: a registered client session that waits for a request."""

    def __init__(self, cluster):
        self.tty, tty = pty.openpty()
        self.process = subprocess.Popen(
            [cluster.binary, "repl", "--cluster=0", f"--addresses={cluster.addresses}"],
            stdin=tty, stdout=tty, stderr=tty, env={"TERM": "xterm"}, preexec_fn=die_with_parent)
        os.close(tty)
        os.set_blocking(self.tty, False)
        self.output = ""
        self.requests = 0
        self.cursor_queries = 0

    def poll(self):
        try:
            data = os.read(self.tty, 65536).decode(errors="replace")
        except OSError:
            return self.output
        for _ in range(data.count("\x1b[6n")):          # Every prompt asks for the terminal size.
            os.write(self.tty, b"\x1b[50;200R" if self.cursor_queries % 2 else b"\x1b[1;1R")
            self.cursor_queries += 1
        self.output += re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", data).replace("\r", "")
        return self.output

    def ready(self):
        """The session is registered, all requests are answered and the REPL shows a new prompt."""
        self.poll()
        return self.cursor_queries >= 2 * (self.requests + 1)

    def send(self, statement):
        self.poll()
        self.output = ""
        self.requests += 1
        os.write(self.tty, statement.encode() + b"\n")

    def close(self):
        self.process.kill()
        self.process.wait()
        os.close(self.tty)


class Cluster:
    def __init__(self, binary, directory, logs):
        self.binary, self.directory, self.logs = binary, directory, logs
        self.process = {}
        self.log_offset = {}
        self.disk = {}
        sockets = [socket.socket() for _ in range(3)]
        for s in sockets:
            s.bind(("127.0.0.1", 0))
        self.addresses = ",".join(f"127.0.0.1:{s.getsockname()[1]}" for s in sockets)
        for s in sockets:
            s.close()

    def data(self, i):
        return os.path.join(self.directory, f"replica{i}.tigerbeetle")

    def log_path(self, i):
        return os.path.join(self.logs, f"replica{i}.log")

    def format(self):
        formats = [subprocess.Popen(
            [self.binary, "format", "--cluster=0", f"--replica={i}", "--replica-count=3",
             "--development", self.data(i)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            preexec_fn=die_with_parent) for i in range(3)]
        assert all([p.wait(120) == 0 for p in formats]), "format failed"
        self.disk = {i: Disk(self.data(i)) for i in range(3)}

    def start(self, i):
        assert i not in self.process
        with open(self.log_path(i), "ab") as log:
            self.log_offset[i] = log.tell()
            self.process[i] = subprocess.Popen(
                [self.binary, "start", "--experimental", "--log-debug", "--development",
                 "--cache-grid=256MiB", f"--addresses={self.addresses}", self.data(i)],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, preexec_fn=die_with_parent)

    def crash(self, i):
        process = self.process.pop(i, None)
        if process:
            process.kill()                              # SIGKILL
            process.wait()

    def pause(self, i):
        self.process[i].send_signal(signal.SIGSTOP)

    def resume(self, i):
        self.process[i].send_signal(signal.SIGCONT)

    def log(self, i):
        """What replica i has logged since its last start."""
        with open(self.log_path(i), "rb") as f:
            f.seek(self.log_offset[i])
            return f.read().decode(errors="replace")

    def wait_log(self, replicas, pattern, timeout, what):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for i in replicas:
                found = list(re.finditer(pattern, self.log(i), re.M))
                if found:
                    return i, found[-1].group(0)
                assert self.process[i].poll() is None, f"replica {i} died, see {self.log_path(i)}"
            time.sleep(0.1)
        raise TimeoutError(what)

    def query(self, statement):
        """A new client session with one request."""
        return subprocess.run(
            [self.binary, "repl", "--cluster=0", f"--addresses={self.addresses}",
             f"--command={statement}"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, preexec_fn=die_with_parent, timeout=40).stdout.decode()

    def close(self):
        for i in list(self.process):
            self.crash(i)


def wait_until(condition, timeout, what, pause=0.02):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise TimeoutError(what)
        time.sleep(pause)


class Scenario:
    wrap = False                # Fill the log until it wraps before the interesting part starts.
    lose_write = True           # Step 3.
    second_restart = True       # Step 5.
    stall = True                # Suspend B for a moment, so that the requests form one burst.
    crash_early = True          # Crash B while header writes are pending.
    pause_primary = False       # Suspend P instead of crashing it.

    def __init__(self, name, binary, directory, logs):
        self.name = name
        vars(self).update(SCENARIOS[name])
        self.down = "suspended" if self.pause_primary else "down"
        self.cluster = Cluster(binary, directory, logs)
        self.t0 = time.monotonic()

    def say(self, text):
        print(f"[{self.name} {time.monotonic() - self.t0:5.1f}s] {text}", flush=True)

    def start_all(self):
        c = self.cluster
        for i in range(3):
            c.start(i)
        self.P, _ = c.wait_log(range(3), NEW_PRIMARY, 60, "no primary")
        self.B, self.N = (self.P + 1) % 3, (self.P + 2) % 3

    def run(self):
        c = self.cluster
        c.format()
        self.formatted = [c.disk[0].header(slot).raw for slot in range(SLOTS)]
        self.start_all()
        output = c.query("create_accounts id=1 ledger=1 code=1, id=2 ledger=1 code=1")
        assert output.count("CreateAccountStatus.created") == 2, output
        self.say(f"cluster is up, accounts 1 and 2 exist; P=replica {self.P} (primary), "
                 f"B=replica {self.B}, N=replica {self.N}")
        if self.wrap:
            self.fill_log()
        for attempt in range(1, 11):
            try:
                self.load_and_crash()
                return self.restart_and_check()
            except Retry as reason:
                self.say(f"attempt {attempt}: {reason}; restarting all replicas")
                c.close()
                self.start_all()
        raise AssertionError("the crash never landed in the wanted window")

    def fill_log(self):
        """Run enough requests to overwrite the first slots of the write-ahead log."""
        c = self.cluster
        sessions = [Session(c) for _ in range(CLIENTS)]
        try:
            while c.disk[self.P].head() < SLOTS + HEADERS_PER_SECTOR:
                for session in sessions:
                    if session.ready():
                        session.send("lookup_accounts id=1")
        finally:
            for session in sessions:
                session.close()
        self.say(f"the write-ahead log has wrapped: head op {c.disk[self.P].head()}, "
                 f"{SLOTS} slots")

    # -- Steps 1, 2 and 3 --------------------------------------------------------------------------
    def load_and_crash(self):
        c, P, B, N = self.cluster, self.P, self.B, self.N
        # The burst must fit into one 4 KiB sector of 16 redundant headers. Every session registers
        # with one op, so choose the head op such that the burst starts early in the next sector.
        while (c.disk[P].head() + CLIENTS + 1) % HEADERS_PER_SECTOR > HEADERS_PER_SECTOR - CLIENTS:
            c.query("lookup_accounts id=1")
        sessions = [Session(c) for _ in range(CLIENTS)]
        try:
            wait_until(lambda: all([s.ready() for s in sessions]), 30, "sessions are not registered")
            head = c.disk[P].head()
            if (head + 1) % HEADERS_PER_SECTOR > HEADERS_PER_SECTOR - CLIENTS:
                raise Retry("the burst would not fit into one sector")
            wait_until(lambda: c.disk[B].head() == head, 20, "B is lagging")
            c.crash(N)
            burst = range(head + 1, head + 1 + CLIENTS)
            before = {op: c.disk[B].prepare(op % SLOTS) for op in burst}

            # B stalls for a moment, so that the eight requests are in the pipeline together.
            if self.stall:
                c.pause(B)
            ids = [random.getrandbits(100) | 1 << 100 for _ in sessions]
            for id_, session in zip(ids, sessions):
                session.send(f"create_transfers id={id_} debit_account_id=1 credit_account_id=2 "
                             f"amount=10 ledger=1 code=1")
            wait_until(lambda: c.disk[P].head() == burst[-1], 8, "P has not prepared the burst")
            if self.stall:
                c.resume(B)

            def acknowledged():
                return [id_ for id_, s in zip(ids, sessions)
                        if "CreateTransferStatus.created" in s.poll()]

            def headers_written():
                sector = c.disk[B].header_sector(burst[0] % SLOTS)
                return sum(h.operation == CREATE_TRANSFERS and h.op in burst for h in sector)

            if self.crash_early:
                # B submits the 2nd header write after it has sent the prepare_ok of the 1st op.
                wait_until(lambda: headers_written() >= 2, 10, "B has not written headers", 0)
            else:
                wait_until(lambda: len(acknowledged()) == CLIENTS, 10, "not all acknowledged")
                time.sleep(0.5)
            c.crash(B)
            time.sleep(0.5)
            acknowledged = acknowledged()
            if self.pause_primary:
                c.pause(P)
            else:
                c.crash(P)
            replies = {id_: s.output for id_, s in zip(ids, sessions)}
        finally:
            for session in sessions:
                session.close()

        # What has B left on its disk?
        prepares = {op: c.disk[B].prepare(op % SLOTS) for op in burst}
        prepares = {op: raw for op, raw in prepares.items() if Header(raw).op == op and
                    Header(raw).operation == CREATE_TRANSFERS}
        transfer = {op: int.from_bytes(raw[HEADER:HEADER + 16], "little")
                    for op, raw in prepares.items()}
        pending = [op for op, raw in prepares.items()
                   if c.disk[B].header(op % SLOTS).raw != Header(raw).raw]
        commit = max([Header(raw).commit for raw in prepares.values()], default=0)
        self.acknowledged = {op: id_ for op, id_ in transfer.items() if id_ in acknowledged}
        candidates = [op for op in self.acknowledged if op > commit and op not in pending]
        self.say(f"B has crashed, P is {self.down}. Clients received `created` for "
                 f"{len(acknowledged)} of {CLIENTS} transfers: ops {sorted(self.acknowledged)}. "
                 f"On B's disk: prepares {sorted(prepares)}, of which {pending} have no redundant "
                 f"header yet")
        if not candidates or len(self.acknowledged) != len(acknowledged):
            raise Retry("no transfer was both acknowledged and complete on B's disk")
        if self.crash_early != bool(pending):
            raise Retry("no header write was pending" if self.crash_early else "headers pending")
        self.X = candidates[0]
        self.id, self.slot = transfer[self.X], self.X % SLOTS
        reply = re.search(r'\{[^{}]*"status"[^{}]*\}', replies[self.id]).group(0)
        self.say(f"op X = {self.X} is transfer {self.id}; its client received "
                 f"{' '.join(reply.split())}")
        self.say(f"  P disk, prepare {self.X}: {Header(c.disk[P].prepare(self.slot))}")
        self.say(f"  B disk, prepare {self.X}: {Header(prepares[self.X])}")
        self.say(f"  B disk, header  {self.X}: {c.disk[B].header(self.slot)}")
        assert c.disk[P].prepare(self.slot)[:HEADER] == prepares[self.X][:HEADER]

        if self.lose_write:
            old = before[self.X]
            assert Header(prepares[self.X]).size <= len(old)
            c.disk[B].restore_prepare(self.slot, old)
            self.say(f"STORAGE FAULT: B's write of prepare {self.X} is lost. The slot holds what it "
                     f"held before: {Header(c.disk[B].prepare(self.slot))}")

    # -- Steps 4, 5 and 6 --------------------------------------------------------------------------
    def header_on_disk(self, replica):
        header = self.cluster.disk[replica].header(self.slot)
        if header.operation != RESERVED:
            return f"header of op {header.op} (checksum={header.checksum:032x})"
        if header.raw == self.formatted[self.slot]:
            return "VALID reserved header, identical to a freshly formatted slot"
        return f"INVALID reserved header (checksum={header.checksum:032x})"

    def recovery(self, replica):
        return re.search(rf"recover_slot: recovered (slot={self.slot:04} label=\S+ decision=\S+)",
                         self.cluster.log(replica)).group(1)

    def votes(self, primary):
        """The JoinView messages about op X, as logged by the primary of the new view."""
        log = self.cluster.log(primary)
        heads = dict(re.findall(r"on_join_view: jv: replica=(\d+) log_view=\d+ op=(\d+)", log))
        votes = dict(re.findall(rf"on_join_view: jv: header: replica=(\d+) op={self.X} "
                                rf"checksum=\S+ (.*)$", log, re.M))
        return ", ".join(f"replica {r} (head op {head}): "
                         f"{votes.get(r, 'log ends before op X = implicit nack')}"
                         for r, head in sorted(heads.items())) or "none"

    def rejoined(self):
        """Wait until P follows the new view with the same op X as the others. False: P aborted."""
        c = self.cluster

        def aborted():
            return c.process[self.P].poll() is not None

        def converged():
            return (len({c.disk[i].prepare(self.slot)[:HEADER] for i in range(3)}) == 1 and
                    re.search(r"transition_to_normal_from_view_change_status", c.log(self.P)))

        # An idle backup repairs its log every 50th journal_repair_timeout, about every 5 seconds.
        wait_until(lambda: aborted() or converged(), 60, "P does not rejoin", 0.2)
        return not aborted()

    def panic(self, replica):
        """The panic message and the last log message before it."""
        lines = self.cluster.log(replica).splitlines()
        panic = max(i for i, line in enumerate(lines) if "panic:" in line)
        return "\n".join("      " + line for line in lines[panic - 1:panic + 1])

    def lookup(self):
        output = self.cluster.query(f"lookup_transfers id={self.id}")
        if f'"id": "{self.id}"' in output:
            return "found"
        return next((line for line in output.splitlines() if "No transfers" in line), output)

    def restart_and_check(self):
        c, P, B, N = self.cluster, self.P, self.B, self.N
        c.start(B)
        c.start(N)
        for i in (B, N):
            c.wait_log((i,), "listening on", 180, "replicas do not start")
        primary, line = c.wait_log((B, N), f"{NEW_PRIMARY}|{AWAITING_REPAIR}", 60, "no view change")
        time.sleep(2)
        self.say(f"FIRST RESTART of B. N is back, P is {self.down}")
        self.say(f"  B journal recovery: {self.recovery(B)}")
        self.say(f"  B disk, header  {self.X}: {self.header_on_disk(B)}")
        self.say(f"  replica {primary}: {line}")
        self.say(f"  votes on op {self.X}: {self.votes(primary)}")

        if self.second_restart:
            c.crash(B)
            c.start(B)
            c.wait_log((B,), "listening on", 180, "B does not start")
            try:
                primary, line = c.wait_log((B, N), NEW_PRIMARY, 12, "no new primary")
            except TimeoutError:
                primary, line = B, "no new primary within 12 seconds, the cluster waits for P"
            self.say(f"SECOND RESTART of B. P is still {self.down}")
            self.say(f"  B journal recovery: {self.recovery(B)}")
            self.say(f"  replica {primary}: {line}")
            self.say(f"  votes on op {self.X}: {self.votes(primary)}")
            if re.search(NEW_PRIMARY, line):
                self.say(f"  the cluster is available; lookup_transfers id={self.id}: "
                         f"{self.lookup()}")

        # The last step: P returns. An abort is reported, and P is then restarted up to three times.
        if self.pause_primary:
            c.resume(P)
        else:
            c.start(P)
        for restart in range(4):
            if self.rejoined():
                self.say("P IS BACK, all three replicas have the same op in slot X")
                break
            self.say(f"P {'RESTARTS' if restart or not self.pause_primary else 'CONTINUES'} and "
                     f"aborts (signal {-c.process[P].returncode}):\n{self.panic(P)}")
            c.crash(P)
            if restart < 3:
                c.start(P)
        else:
            self.say("P IS OUT, replicas B and N continue without it")
        self.say(f"  lookup_transfers id={self.id}: {self.lookup()}")
        output = c.query("lookup_transfers " + ", ".join(
            f"id={id_}" for id_ in self.acknowledged.values()))
        lost = [op for op, id_ in sorted(self.acknowledged.items())
                if f'"id": "{id_}"' not in output]
        posted = re.search(r'"debits_posted": "(\d+)"', c.query("lookup_accounts id=1")).group(1)
        self.say(f"  acknowledged: ops {sorted(self.acknowledged)}, lost: ops {lost}; "
                 f"account 1 debits_posted={posted} (each transfer has amount=10)")
        for i in c.process:
            assert c.process[i].poll() is None, f"replica {i} died, see {c.log_path(i)}"
        c.close()
        for i in range(3):
            raw = c.disk[i].prepare(self.slot)
            is_transfer = int.from_bytes(raw[HEADER:HEADER + 16], "little") == self.id
            self.say(f"  replica {i} disk, prepare {self.X}: {Header(raw)}"
                     f"{' = the transfer' if is_transfer else ' = another op'}")
        return self.X in lost


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", choices=SCENARIOS)
    parser.add_argument("--binary",
                        default=os.environ.get("TIGERBEETLE", "/mnt/run/tigerbeetle/tigerbeetle"))
    parser.add_argument("--dir", default="/dev/shm" if os.path.isdir("/dev/shm") else os.getcwd())
    parser.add_argument("--logs", default="tb-repro-logs")
    parser.add_argument("--fixed", action="store_true")
    options = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))

    if options.scenario:
        logs = os.path.join(options.logs, options.scenario)
        shutil.rmtree(logs, ignore_errors=True)
        os.makedirs(logs)
        directory = tempfile.mkdtemp(prefix="tb-repro-", dir=options.dir)
        scenario = Scenario(options.scenario, options.binary, directory, logs)
        try:
            lost = scenario.run()
        finally:
            scenario.cluster.close()
            shutil.rmtree(directory)
        scenario.say(f"RESULT: the acknowledged transfer {'IS LOST' if lost else 'survived'}")
        sys.exit(0 if lost == (scenario.expect_loss and not options.fixed) else 1)

    version = subprocess.run([options.binary, "version", "--verbose"], capture_output=True,
                             text=True).stdout.splitlines()
    print("server:", options.binary, "|", "; ".join(
        line for line in version if re.search(r"^TigerBeetle|build.mode|git_commit", line)),
        flush=True)
    children = {name: subprocess.Popen(
        [sys.executable, "-I", os.path.abspath(__file__), "--scenario", name, "--binary",
         options.binary, "--dir", options.dir, "--logs", options.logs] +
        ["--fixed"] * options.fixed, preexec_fn=die_with_parent) for name in SCENARIOS}
    try:
        results = {name: child.wait() for name, child in children.items()}
    finally:
        for child in children.values():         # Let interrupted scenarios remove their data files.
            child.terminate()
        for child in children.values():
            child.wait()
    for name, result in results.items():
        lost = SCENARIOS[name]["expect_loss"] and not options.fixed
        expected = "lost" if lost else "survived"
        print(f"{name:18} expected: {expected:8}  {'confirmed' if result == 0 else 'NOT CONFIRMED'}")
    sys.exit(0 if not any(results.values()) else 1)


if __name__ == "__main__":
    main()
