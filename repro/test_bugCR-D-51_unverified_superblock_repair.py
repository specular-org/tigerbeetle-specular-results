#!/usr/bin/env python3
"""An acknowledged transfer is lost because a superblock repair made at startup is never read back.

Black-box test of the UNMODIFIED `tigerbeetle` binary: `format`, `start`, `repl` and `inspect` only.
Nothing in TigerBeetle is patched, and no superblock is ever hand-written. The only thing under test
control is the disk below replica 0: a small FUSE passthrough over its data file (mounted without
privileges, on the file itself). It can do what TigerBeetle's own comments say disks do
(superblock.zig:689 "the last write being lost", superblock_quorums.zig:144 "a lost or misdirected
write"):

  * lost writes: for a while, writes to one contiguous 48 KiB extent (it holds superblock copies 2
    and 3) are acknowledged but not applied. Reads return the old contents.
  * one bad sector: a single 4 KiB sector is damaged while the replica is down.

Timeline (3 replicas; view 1 has primary R1, view 2 has primary R2, R0 is a backup):

  1. R1 stops. R0 and R2 change to view 2. R0 persists (view=2, log_view=1) on 4/4 copies, then goes
     down while persisting (view=2, log_view=2), which has reached only copies 0 and 1.
  2. The supervisor restarts R0. open() accepts 2/4 and rewrites copies 3 and 2. If both writes are
     lost, nothing notices, because open() never reads them back.                 <-- the defect
     R0 rejoins view 2 as a normal backup.
  3. A client creates transfer 200. R2 + R0 are the replication quorum. The client gets "created".
  4. R2's machine is lost. R0's machine restarts (its disk works again, but one sector of superblock
     copy 0 is now bad). If copies 2-3 still hold the previous superblock, it wins 2 to 1, and R0's
     durable log_view goes back from 2 to 1.
  5. R1 returns. R0 + R1 form a new view. The client asks for transfer 200.

Scenarios (each trial is an independent cluster), by escalation level:

  public-api          L0  healthy disk, R0 restarted normally in step 1, bad sector in step 4.
  crash-timing        L1  healthy disk, R0 killed between copies 1 and 2 in step 1, bad sector.
  lost-repair         L2  as crash-timing, but the writes of the startup repair are lost.
  lost-update-repair  L2  no kill: the disk also loses the writes to copies 2-3 of the update itself.
                          The update path reads back, sees 2/4 < 3/4 and panics (correct); then as above.
  one-lost-repair     control: as lost-repair, but only the write to copy 3 is lost (3/4 remain).
  no-bad-sector       control: as lost-repair, without the bad sector.
  solo                control: a single-replica cluster whose startup repair is lost.

Expected if the defect is real: the acknowledged transfer is LOST in both lost-* scenarios and SAFE in
the others. With `--binary-kind fixed` (a build that reads the repair back), R0 must refuse to start
in step 2 whenever both repairs are lost, so transfer 200 is not acknowledged until the disk works again.
The rest of the timeline is then the same, and the transfer must be SAFE everywhere.

Usage: test_bugCR-D-51_unverified_superblock_repair.py [--tb PATH] [--trials N] [--scenarios a,b]
Exit code 0: every trial of every scenario behaved as expected.
"""
import argparse
import concurrent.futures
import multiprocessing
import os
import random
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

COPY_SIZE = 24576  # superblock_copy_size: 8 KiB header + 16 KiB padding. Checked against the file.
HEADER_SIZE = 8192
COPIES = 4
LOST = (2 * COPY_SIZE, 4 * COPY_SIZE)  # The extent which loses writes: copies 2 and 3.
LOST_ONE = (3 * COPY_SIZE, 4 * COPY_SIZE)  # The extent in the one-lost-repair control: copy 3.
SECTOR = 4096

SAFE, LOST_DATA, INCONCLUSIVE = "SAFE", "ACKNOWLEDGED TRANSFER LOST", "INCONCLUSIVE"
REFUSED = "REFUSED TO START, THEN SAFE"
NOT_FOUND = "No transfers were found."
EXPECTED = {  # scenario: (escalation level, outcome on the original binary)
    "public-api": ("L0", SAFE),
    "crash-timing": ("L1", SAFE),
    "lost-repair": ("L2", LOST_DATA),
    "lost-update-repair": ("L2", LOST_DATA),
    "one-lost-repair": ("control", SAFE),
    "no-bad-sector": ("control", SAFE),
    "solo": ("control", SAFE),
}
EXPECTED_FIXED = {"lost-repair": REFUSED, "lost-update-repair": REFUSED, "no-bad-sector": REFUSED}


def superblock_fields(buf):
    """Decode the few SuperBlockHeader fields that this test reports (superblock.zig:48-162)."""
    copy, = struct.unpack_from("<H", buf, 32)
    sequence, = struct.unpack_from("<Q", buf, 40)
    log_view, view = struct.unpack_from("<II", buf, 1356)
    checksum = buf[0:16][::-1].hex()
    return dict(copy=copy, sequence=sequence, log_view=log_view, view=view, checksum=checksum)


class LossyDisk:
    """FUSE passthrough for exactly one regular file, speaking the /dev/fuse protocol directly."""

    def __init__(self, mountpoint, backing, log):
        self.mountpoint, self.log = mountpoint, log
        self.extent = LOST
        self.losing = False      # Is the extent losing writes now?
        self.lose_after = None   # (view, log_view): start losing once this is stored on 4/4 copies.
        self.crash_on = None     # (view, log_view, copy, pid): kill -9 pid once this copy is stored.
        self.lose_after_crash = False
        self.seen = set()
        self.fd = os.open(backing, os.O_RDWR)
        open(mountpoint, "a").close()
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        subprocess.run(
            ["fusermount3", "-o", "rw,nosuid,nodev,fsname=lossydisk", "--", mountpoint],
            env=dict(os.environ, _FUSE_COMMFD=str(theirs.fileno())),
            pass_fds=[theirs.fileno()], check=True, timeout=10)
        self.dev = socket.recv_fds(ours, 1, 1)[1][0]
        ours.close(), theirs.close()
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def attr(self):
        st = os.fstat(self.fd)
        return struct.pack("<6Q10I", 1, st.st_size, st.st_blocks, 0, 0, 0, 0, 0, 0,
                           0o100600, 1, os.getuid(), os.getgid(), 0, SECTOR, 0)

    def reply(self, unique, payload=b"", error=0):
        header = struct.pack("<IiQ", 16 + len(payload), -error, unique)
        try:
            os.writev(self.dev, [header, payload] if payload else [header])
        except OSError:
            pass  # The request was interrupted (the process was killed): there is nobody to answer.

    def write(self, offset, data):
        """Returns without applying the write if this extent is losing writes."""
        in_superblock = offset < COPIES * COPY_SIZE
        lose = self.losing and offset < self.extent[1] and offset + len(data) > self.extent[0]
        if in_superblock and len(data) >= HEADER_SIZE:
            sb = superblock_fields(data)
            self.log("disk R0: superblock write copy=%d sequence=%d view=%d log_view=%d %s" % (
                offset // COPY_SIZE, sb["sequence"], sb["view"], sb["log_view"],
                "-> acknowledged but LOST" if lose else "-> stored"))
            if not lose and self.lose_after == (sb["view"], sb["log_view"]):
                self.seen.add(offset // COPY_SIZE)
        if not lose:
            view, at = memoryview(data), offset
            while view:
                n = os.pwrite(self.fd, view, at)
                at, view = at + n, view[n:]
        if not self.losing and self.lose_after and len(self.seen) == COPIES:
            self.start_losing()
        if in_superblock and self.crash_on and len(data) >= HEADER_SIZE and \
                self.crash_on[:3] == (sb["view"], sb["log_view"], offset // COPY_SIZE):
            os.kill(self.crash_on[3], signal.SIGKILL)
            self.log("kill -9 R0 (crash after copy %d, before copy %d)" % (
                self.crash_on[2], self.crash_on[2] + 1))
            self.crash_on = None
            if self.lose_after_crash:
                self.start_losing()

    def start_losing(self):
        self.losing, self.lose_after = True, None
        self.log("disk R0: FAULT BEGINS: writes to bytes %d..%d are acknowledged but lost" %
                 self.extent)

    def stop_losing(self):
        if self.losing:
            self.losing = False
            self.log("disk R0: FAULT ENDS: writes are stored again")

    def serve(self):
        while True:
            try:
                req = os.read(self.dev, (1 << 20) + 8192)
            except OSError:
                return  # ENODEV: unmounted.
            size, op, unique, node = struct.unpack_from("<IIQQ", req, 0)
            body = req[40:size]
            if op == 26:  # INIT: big writes + max_pages, 1 MiB requests.
                self.reply(unique, struct.pack("<IIIIHHIIHH8I", 7, 31, 1 << 20,
                                               (1 << 5) | (1 << 22) | 1, 64, 48, 1 << 20, 1,
                                               256, 0, *([0] * 8)))
            elif op in (3, 4):  # GETATTR, SETATTR
                self.reply(unique, struct.pack("<QII", 0, 0, 0) + self.attr())
            elif op == 14:  # OPEN, with FOPEN_DIRECT_IO: never serve this file from the page cache.
                self.reply(unique, struct.pack("<QII", 1, 1, 0))
            elif op == 15:  # READ
                offset, length = struct.unpack_from("<QI", body, 8)
                self.reply(unique, os.pread(self.fd, length, offset))
            elif op == 16:  # WRITE
                offset, length = struct.unpack_from("<QI", body, 8)
                self.write(offset, body[40:40 + length])
                self.reply(unique, struct.pack("<II", length, 0))
            elif op == 17:  # STATFS
                s = os.fstatvfs(self.fd)
                self.reply(unique, struct.pack("<5Q4I6I", s.f_blocks, s.f_bfree, s.f_bavail,
                                               s.f_files, s.f_ffree, s.f_bsize, 255, s.f_frsize,
                                               0, *([0] * 6)))
            elif op in (18, 20, 25, 34):  # RELEASE, FSYNC, FLUSH, ACCESS
                self.reply(unique)
            elif op in (2, 36, 42):  # FORGET, INTERRUPT, BATCH_FORGET take no reply.
                pass
            elif op == 38:  # DESTROY
                self.reply(unique)
                return
            else:
                self.reply(unique, error=38)  # ENOSYS

    def close(self):
        subprocess.run(["fusermount3", "-u", "-z", self.mountpoint], timeout=10,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.thread.join(5)
        os.close(self.dev), os.close(self.fd)


class SetupError(Exception):
    pass


class Scenario:
    def __init__(self, tb, root, data_root, templates, name, trial, ports):
        self.tb, self.name = tb, name
        self.replicas = 1 if name == "solo" else 3
        self.logs_dir = os.path.join(root, "%s-%d" % (name, trial))
        os.makedirs(self.logs_dir, exist_ok=True)
        self.dir = tempfile.mkdtemp(prefix="%s-%d-" % (name, trial), dir=data_root)
        self.templates = templates
        self.addresses = ",".join("127.0.0.1:%d" % p for p in ports[:self.replicas])
        self.start_time = time.monotonic()
        self.lines, self.lock = [], threading.Lock()
        self.procs, self.logs, self.disk = {}, {}, None

    def log(self, text):
        with self.lock:
            self.lines.append("[%5.1fs] %s" % (time.monotonic() - self.start_time, text))

    def data(self, i):  # The real file.
        return os.path.join(self.dir, "0_%d.backing" % i)

    def path(self, i):  # What the replica opens. For replica 0 this is the FUSE mount.
        return os.path.join(self.dir, "0_0.tigerbeetle") if i == 0 else self.data(i)

    def start(self, i, why=""):
        out = os.path.join(self.logs_dir, "r%d.%d.log" % (i, len(self.logs.setdefault(i, []))))
        self.logs[i].append(out)
        with open(out, "wb") as f:
            self.procs[i] = subprocess.Popen(
                [self.tb, "start", "--development", "--cache-grid=128MiB",
                 "--addresses=" + self.addresses, self.path(i)],
                stdin=subprocess.DEVNULL, stdout=f, stderr=f)
        self.log("start R%d%s" % (i, " (%s)" % why if why else ""))

    def output(self, i):
        with open(self.logs[i][-1], errors="replace") as f:
            return f.read()

    def kill(self, i, why):
        p = self.procs.pop(i)
        if p.poll() is None:
            p.send_signal(signal.SIGKILL)
        p.wait(10)
        self.log("kill -9 R%d (%s)" % (i, why))

    def wait_log(self, i, pattern, timeout):
        """Wait until the current process of replica i logs `pattern`. False if it exits first."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            exited = self.procs[i].poll() is not None
            if re.search(pattern, self.output(i)):
                return True
            if exited:
                return False
            time.sleep(0.05)
        return False

    def repl(self, command, timeout):
        """One real client session. Returns its reply, or None if the cluster did not answer.

        The REPL reports an empty lookup as NOT_FOUND on stderr, with exit code 1 (repl.zig:941)."""
        try:
            r = subprocess.run([self.tb, "repl", "--cluster=0", "--addresses=" + self.addresses,
                                "--command=" + command], stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            self.log("client: %s\n           => NO REPLY within %ds" % (command, timeout))
            return None
        text = " ".join(r.stdout.split())
        errors = [l for l in r.stderr.splitlines()
                  if l.strip() and not re.search(r"(info|warning)\((io|message_bus)\): ", l)]
        self.log("client: %s\n           => %s" % (command, " ".join([text] + errors).strip()))
        if errors == [NOT_FOUND] and r.returncode == 1 and not text:
            return NOT_FOUND
        if r.returncode != 0 or errors or not text:
            raise RuntimeError("unexpected client result, exit code %d" % r.returncode)
        return text

    def copies(self, when):
        """Report what is really stored, by reading the backing file."""
        out = []
        with open(self.data(0), "rb") as f:
            for c in range(COPIES):
                f.seek(c * COPY_SIZE)
                out.append(superblock_fields(f.read(HEADER_SIZE)))
        self.log("R0 superblock on disk %s:\n           %s" % (when, "  ".join(
            "copy%d{seq=%d view=%d log_view=%d}" % (c, s["sequence"], s["view"], s["log_view"])
            if s["copy"] == c else "copy%d{unreadable}" % c
            for c, s in enumerate(out))))
        return out

    def inspect(self):
        """Cross-check copies() with TigerBeetle's own inspector. `||__` means: copies 0 and 1."""
        r = subprocess.run([self.tb, "inspect", "superblock", self.data(0)], text=True, timeout=20,
                           stdin=subprocess.DEVNULL, capture_output=True)
        for line in r.stdout.splitlines():
            if re.match(r"\S+ (sequence|vsr_state\.log_view|vsr_state\.view)=", line):
                self.log("tigerbeetle inspect superblock | %s" % line)

    def summary(self, i):
        keep = (r"panic", r"superblock_quorums\): quorum", r"repair: copy", r"drop header",
                r"transition_to_\S+: ")
        for line in self.output(i).splitlines():
            if any(re.search(p, line) for p in keep):
                line = re.sub(r"^\S+ \S+Z ", "", re.sub(r"(checksum|parent)=(\w{8})\w{24}", r"\1=\2", line))
                self.log("R%d log | %s" % (i, line.strip()[:170]))

    def run(self):
        try:
            return self.solo() if self.name == "solo" else self.cluster()
        except SetupError:
            raise
        except Exception as e:  # Report harness problems as inconclusive, never as a reproduction.
            self.log("HARNESS ERROR %s: %s" % (type(e).__name__, e))
            return INCONCLUSIVE
        finally:
            for i in list(self.procs):
                self.kill(i, "cleanup")
            if self.disk:
                self.disk.close()
            shutil.rmtree(self.dir)

    def setup(self):
        for i in range(self.replicas):
            subprocess.run(["cp", "--sparse=always", self.templates[(self.replicas, i)],
                            self.data(i)], check=True, timeout=60)
        self.disk = LossyDisk(self.path(0), self.data(0), self.log)
        for i in range(self.replicas):
            self.start(i)

    def cluster(self):
        self.setup()
        # The timeline names views, so insist on the usual start: view 1, all three replicas normal.
        for i in range(3):
            if not self.wait_log(i, r"normal_from_view_change_status: view=\d+\.\.1 ", 20):
                raise SetupError("R%d did not reach view 1" % i)
        if self.repl("create_accounts id=1 code=10 ledger=700, id=2 code=10 ledger=700;", 20) is None:
            raise SetupError("no reply from the healthy cluster")
        self.repl("create_transfers id=100 debit_account_id=1 credit_account_id=2 amount=5 "
                  "ledger=700 code=10;", 20)
        before = self.copies("with all replicas healthy")
        if any((c["view"], c["log_view"]) != (1, 1) for c in before):
            raise SetupError("view changed during setup")

        self.log("--- step 1: R1 (primary of view 1) stops; R0 and R2 change to view 2")
        if self.name == "lost-update-repair":
            self.disk.lose_after = (2, 1)
        elif self.name != "public-api":
            self.disk.lose_after_crash = self.name != "crash-timing"
            if self.name == "one-lost-repair":
                self.disk.extent = LOST_ONE
            self.disk.crash_on = (2, 2, 1, self.procs[0].pid)
        self.kill(1, "R1 stops")
        if self.name == "public-api":
            if not self.wait_log(0, r"normal_from_view_change_status: view=2\.\.2 backup", 25):
                return INCONCLUSIVE
            time.sleep(1)
            self.kill(0, "restart")
        else:
            self.procs[0].wait(25)
        self.summary(0)
        self.copies("when R0 went down")

        self.log("--- step 2: the supervisor restarts R0")
        self.start(0)
        rejoined = self.wait_log(0, r"normal_from_recovering_status: view=2 backup", 15)
        self.summary(0)
        self.copies("after the startup repair")
        self.inspect()

        self.log("--- step 3: a client creates transfer 200 while R1 is down")
        create = ("create_transfers id=200 debit_account_id=1 credit_account_id=2 amount=1000 "
                  "ledger=700 code=10;")
        reply = self.repl(create, 20 if rejoined else 10)
        acknowledged = reply is not None and "CreateTransferStatus.created" in reply
        if not rejoined:
            if acknowledged or self.procs[0].poll() is None:
                return INCONCLUSIVE
            self.log("R0 REFUSED TO START on the unrepaired superblock; nothing was acknowledged")
            self.disk.stop_losing()
            self.start(0, "the disk was fixed")
            if not self.wait_log(0, r"normal_from_recovering_status: view=2 backup", 15):
                return INCONCLUSIVE
            self.copies("after the startup repair on a working disk")
            # "exists": R2 may still have held the request of the client which gave up.
            reply = self.repl(create, 20)
            acknowledged = re.search(r"CreateTransferStatus\.(created|exists)\b", reply or "")
        if not acknowledged or '"id": "200"' not in (self.repl("lookup_transfers id=200;", 15) or ""):
            return INCONCLUSIVE

        self.log("--- step 4: R2's machine is lost; R0's machine restarts")
        self.kill(2, "R2's machine is lost")
        self.kill(0, "machine restart")
        self.disk.stop_losing()
        if self.name != "no-bad-sector":
            self.damage(0)
        self.start(0)
        self.start(1, "R1 returns")
        self.log("--- step 5: R0 and R1 form a new view; the client asks for transfer 200")
        answer = self.repl("lookup_transfers id=200;", 40)
        self.summary(0)
        self.copies("at the end")
        if answer is None:
            return INCONCLUSIVE
        # Cross-check the answer: an older transfer is still there, and the balance must agree.
        older = self.repl("lookup_transfers id=100;", 15)
        account = self.repl("lookup_accounts id=1;", 15)
        if '"id": "100"' not in (older or "") or not account:
            return INCONCLUSIVE
        if '"id": "200"' in answer and '"debits_posted": "1005"' in account:
            return SAFE if rejoined else REFUSED
        if answer != NOT_FOUND or '"debits_posted": "5"' not in account:
            return INCONCLUSIVE
        self.log("--- afterwards: R2 returns with its disk intact")
        self.start(2)
        if not self.wait_log(2, r"transition_to_normal_\S+: view=\S+ backup", 20):
            return INCONCLUSIVE
        self.summary(2)
        again = self.repl("lookup_transfers id=200;", 15)
        return LOST_DATA if again == NOT_FOUND else INCONCLUSIVE

    def damage(self, *copies):
        """Latent sector error: damage the first 4 KiB sector of these copies, on the real file."""
        with open(self.data(0), "r+b") as f:
            for c in copies:
                f.seek(c * COPY_SIZE)
                sector = f.read(SECTOR)
                f.seek(c * COPY_SIZE)
                f.write(bytes(b ^ 0xFF for b in sector))
        self.log("disk R0: one 4 KiB sector is now bad in superblock copy %s" %
                 ", ".join(map(str, copies)))

    def solo(self):
        self.setup()
        if self.repl("create_accounts id=1 code=10 ledger=700, id=2 code=10 ledger=700;", 20) is None:
            raise SetupError("no reply from the healthy replica")
        self.kill(0, "machine restart")
        self.damage(2, 3)
        self.disk.start_losing()
        self.start(0)
        running = self.repl("lookup_accounts id=1;", 8) is not None
        self.summary(0)
        self.copies("after the startup repair")
        return INCONCLUSIVE if running or self.procs[0].poll() is None else SAFE


def job(args):
    """One trial. Only the setup (before any fault) is retried, and every retry is reported."""
    for attempt in range(3):
        scenario = Scenario(*args)
        try:
            return scenario.run(), scenario.lines, attempt
        except SetupError as e:
            scenario.log("SETUP RETRY: %s" % e)
    return INCONCLUSIVE, scenario.lines, attempt


def free_ports(n):
    """Listening ports below the ephemeral range, so that no outgoing connection can take them."""
    ports = []
    for port in random.sample(range(12000, 30000), 4000):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
        ports.append(port)
        if len(ports) == n:
            return ports
    raise RuntimeError("no free ports")


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser()
    ap.add_argument("--tb", default="/mnt/run/tigerbeetle/tigerbeetle")
    ap.add_argument("--trials", type=int, default=3)
    ap.add_argument("--scenarios", default=",".join(EXPECTED))
    ap.add_argument("--binary-kind", choices=["original", "fixed"], default="original")
    ap.add_argument("--logs", default=os.path.join(here, "..", "confirmation", "CR-D-51", "work"))
    ap.add_argument("--data", default="/dev/shm" if os.path.isdir("/dev/shm") else None)
    ap.add_argument("--verbose", action="store_true", help="print the timeline of every trial")
    args = ap.parse_args()

    version = subprocess.run([args.tb, "version"], capture_output=True, text=True, timeout=10)
    print("binary: %s (%s, %s)" % (args.tb, version.stdout.strip(), args.binary_kind))
    os.makedirs(args.logs, exist_ok=True)
    root = tempfile.mkdtemp(prefix="run-", dir=os.path.realpath(args.logs))
    data_root = tempfile.mkdtemp(prefix="crd51-", dir=args.data)
    began = time.monotonic()
    try:
        templates = {}
        for count, i in [(1, 0), (3, 0), (3, 1), (3, 2)]:
            path = templates[(count, i)] = os.path.join(data_root, "template-%d-%d" % (count, i))
            subprocess.run([args.tb, "format", "--development", "--cluster=0", "--replica=%d" % i,
                            "--replica-count=%d" % count, path], check=True, timeout=60,
                           stdin=subprocess.DEVNULL, capture_output=True)
        with open(templates[(3, 0)], "rb") as f:  # Check this file's idea of the on-disk layout.
            zone = f.read(COPIES * COPY_SIZE)
        fields = [superblock_fields(zone[c * COPY_SIZE:]) for c in range(COPIES)]
        assert [(s["copy"], s["sequence"]) for s in fields] == [(c, 1) for c in range(4)], fields

        names = args.scenarios.split(",")
        jobs = [(name, t) for name in names for t in range(args.trials)]
        ports = free_ports(3 * len(jobs))
        with concurrent.futures.ProcessPoolExecutor(
                len(jobs), mp_context=multiprocessing.get_context("fork")) as pool:
            results = dict(zip(jobs, pool.map(job, [
                (args.tb, root, data_root, templates, name, t, ports[3 * n:3 * n + 3])
                for n, (name, t) in enumerate(jobs)])))
    finally:
        shutil.rmtree(data_root)

    good = True
    table = []
    for name in names:
        level, want = EXPECTED[name]
        if args.binary_kind == "fixed":
            want = EXPECTED_FIXED.get(name, SAFE)
        for t in range(args.trials):
            outcome, lines, retries = results[(name, t)]
            if args.verbose or t == 0 or outcome != want:
                print("\n===== scenario=%s trial=%d outcome=%s" % (name, t, outcome))
                print("\n".join(lines))
        outcomes = [results[(name, t)][0] for t in range(args.trials)]
        table.append("RESULT %-19s %-8s expected=%-27s observed: %s%s" % (
            name, level, want, ", ".join("%s %d/%d" % (o, outcomes.count(o), len(outcomes))
                                         for o in sorted(set(outcomes))),
            "  (setup retries: %d)" % sum(results[(name, t)][2] for t in range(args.trials))
            if any(results[(name, t)][2] for t in range(args.trials)) else ""))
        good &= all(o == want for o in outcomes)
    print("\n" + "\n".join(table))
    print("elapsed %.0fs, replica logs in %s" % (time.monotonic() - began, root))
    print("OVERALL: %s" % ("as expected" if good else "NOT as expected"))
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
