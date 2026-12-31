#!/usr/bin/env python3
"""
A power loss tears the newest prepare, while the WAL of a data file is filled for the first time.

The test runs the real, unmodified `tigerbeetle` binary (format, start, repl, benchmark, recover).
It never edits a data file. The only thing it adds is the power loss:

  * The replicas are traced (ptrace) for the moment of the crash. When a replica submits the write
    of the newest prepare to io_uring, the write is shortened to its first sector. The kernel makes
    this sector durable. When the replica comes back to submit the rest, it is stopped.
    ("torn": the disk had written only a part of the prepare when the power failed.)
  * or the replica is stopped before it submits the write at all.
    ("lost": the power failed before the write reached the disk.)
  * Then all replicas are killed at once with SIGKILL, and started again from their data files.

This is the crash that src/vsr/journal.zig (torn_prepares) is written for: "all prepares that were
torn while being appended to the log before a crash [...] must be truncated to ensure that the
replica doesn't start up in recovering_head". It works once the log has wrapped (see the controls).
Release 0.16.3 also passes in the first log cycle; 0.16.4, 0.18.2 and aea893f0 do not.

There are also two modes without tracing, where a plain SIGKILL under load is all that happens:
--kill9 for data files with Direct I/O, and --kill9-buffered for servers without Direct I/O.

Usage: test_bugMC-4_torn_prepare_first_log_cycle.py [--tmpfs] [--trials N] [--observe SECONDS]
                                                    [--keep] [--quiet-servers] [scenario ...]
       test_bugMC-4_torn_prepare_first_log_cycle.py --kill9 TRIALS
       test_bugMC-4_torn_prepare_first_log_cycle.py --tmpfs --kill9-buffered DATA_FILES
                                      [--replicas 1|3] [--wrapped] [--parallel N]
--tmpfs    data files in /dev/shm. It has no Direct I/O, so the servers run with --development. All
           scenarios together take a bit more than a minute (and up to 90 GiB of memory).
           Without it: data files on disk, Direct I/O, no --development.
--observe  how long a restarted cluster may take to serve a request, once all replicas listen.
--quiet-servers  no debug logs: for releases that do not have `start --experimental --log-debug`.
Environment: TIGERBEETLE (binary), WORKDIR (needs about 1 GiB of file size for each replica),
ONE_CLIENT (options of `tigerbeetle benchmark`; for 0.16.3: "--transfer-batch-size=250").
Exit status 0: every scenario ended as the table says, that is: the defect is reproduced.
"""
import argparse, ctypes, json, mmap, os, random, re, shutil, signal, socket, struct, subprocess
import sys, time

TB = os.environ.get("TIGERBEETLE", "/mnt/run/tigerbeetle/tigerbeetle")
HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.environ.get("WORKDIR", os.path.join(HERE, "..", "confirmation", "MC-4", "run"))

DEVELOPMENT = []                                  # ["--development"] with --tmpfs
DEBUG_LOG = ["--experimental", "--log-debug"]     # for the servers that are started again
ONE_CLIENT = os.environ.get("ONE_CLIENT", "--transfer-batch-count=250 --clients=1").split()

KiB, MiB, SECTOR = 1024, 1024 * 1024, 4096
SLOTS = 1024                                      # `tigerbeetle inspect constants`
WAL_HEADERS = 96 * KiB                            # superblock: 96KiB
WAL_PREPARES = WAL_HEADERS + SLOTS * 256          # wal_headers: 256KiB

ALL = [0, 1, 2]
SCENARIOS = {
    # The defect: the log has not wrapped yet.
    "two-of-three-torn": dict(
        prior=1, cut={1: "torn", 2: "torn", 0: "lost"}, restart=ALL, expect="stuck"),
    "two-of-three-torn-op-900": dict(
        prior=900, cut={1: "torn", 2: "torn", 0: "lost"}, restart=ALL, expect="stuck"),
    "one-torn-one-down": dict(
        prior=1, cut={1: "torn", 0: "lost", 2: "lost"}, restart=[1, 2], expect="stuck"),
    "two-of-three-torn-started-twice": dict(
        prior=1, cut={1: "torn", 2: "torn", 0: "lost"}, restart=ALL, again=True, expect="stuck"),
    "two-of-three-torn-recover-command": dict(    # `tigerbeetle recover` for replica 2.
        prior=1, cut={1: "torn", 2: "torn", 0: "lost"}, restart=[0, 1], recover=2, expect="stuck"),
    "two-replicas-one-torn": dict(
        prior=1, cut={1: "torn", 0: "lost"}, restart=[0, 1], expect="stuck"),
    "single-replica-torn": dict(
        prior=1, cut={0: "torn"}, restart=[0], expect="error: WALCorrupt"),
    "three-of-six-torn": dict(                    # The view change needs 4 of 6.
        prior=1, cut={1: "torn", 2: "torn", 3: "torn", 0: "lost", 4: "lost", 5: "lost"},
        restart=[0, 1, 2, 3, 4, 5], expect="stuck"),
    # An old cluster: the data file of replica 1 was lost and replaced with `tigerbeetle recover`.
    "replaced-replica-torn-one-down": dict(
        prior=1100, replace=1, cut={1: "torn", 0: "lost", 2: "lost"}, restart=[1, 2],
        expect="stuck"),
    # Controls: the same crash, but without the tear, or with it after the log has wrapped once.
    "control-not-torn-one-down": dict(
        prior=1, cut={1: "lost", 0: "lost", 2: "lost"}, restart=[1, 2], expect="serves"),
    "control-not-torn-recover-command": dict(
        prior=1, cut={1: "lost", 0: "lost", 2: "lost"}, restart=[0, 1], recover=2, expect="serves"),
    "control-two-replicas-not-torn": dict(
        prior=1, cut={1: "lost", 0: "lost"}, restart=[0, 1], expect="serves"),
    "control-replaced-replica-not-torn": dict(
        prior=1100, replace=1, cut={1: "lost", 0: "lost", 2: "lost"}, restart=[1, 2],
        expect="serves"),
    "control-two-of-six-torn": dict(
        prior=1, cut={1: "torn", 2: "torn", 0: "lost", 3: "lost", 4: "lost", 5: "lost"},
        restart=[0, 1, 2, 3, 4, 5], expect="serves"),
    "control-one-torn-all-running": dict(
        prior=1, cut={1: "torn", 0: "lost", 2: "lost"}, restart=ALL, expect="serves"),
    "control-two-torn-log-wrapped": dict(
        prior=1100, cut={1: "torn", 2: "torn", 0: "lost"}, restart=ALL, expect="serves"),
    "control-single-torn-log-wrapped": dict(
        prior=1100, cut={0: "torn"}, restart=[0], expect="serves"),
}

# ---------------------------------------------------------------------------------------------- #
# The power loss.

libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
libc.ptrace.restype = ctypes.c_long
libc.ptrace.argtypes = [ctypes.c_long, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p]
PTRACE_SYSCALL, PTRACE_SEIZE, PTRACE_INTERRUPT = 24, 0x4206, 0x4207
PTRACE_GET_SYSCALL_INFO, O_TRACESYSGOOD, O_EXITKILL = 0x420E, 1, 0x100000
WALL = 0x40000000
SYS_io_uring_setup, SYS_io_uring_enter, SYS_pidfd_open, SYS_pidfd_getfd = 425, 426, 434, 438
IORING_OP_WRITE = 23


def die_with_parent():
    libc.prctl(1, signal.SIGKILL, 0, 0, 0)        # PR_SET_PDEATHSIG


def check(result, what):
    if result < 0:
        raise OSError(ctypes.get_errno(), what)
    return result


def ptrace(request, pid, address=0, data=0):
    return check(libc.ptrace(request, pid, ctypes.c_void_p(address), ctypes.c_void_p(data)),
                 "ptrace %#x" % request)


class Ring:
    """The submission queue of a replica, mapped through a duplicate of its io_uring descriptor."""

    def __init__(self, pid, fd):
        pidfd = check(libc.syscall(SYS_pidfd_open, pid, 0), "pidfd_open")
        self.fd = check(libc.syscall(SYS_pidfd_getfd, pidfd, fd, 0), "pidfd_getfd")
        os.close(pidfd)
        page = mmap.mmap(self.fd, 4096, mmap.MAP_SHARED, mmap.PROT_READ, offset=0)
        entries = struct.unpack_from("<I", page, 264)[0]
        # Ask the kernel for the layout of a ring with the same number of entries.
        params = (ctypes.c_uint8 * 120)()
        probe = check(libc.syscall(SYS_io_uring_setup, entries, ctypes.byref(params)), "setup")
        os.close(probe)
        head, tail, mask, sq_entries, _, _, array = struct.unpack_from("<7I", bytes(params), 40)
        assert sq_entries == 264 and struct.unpack_from("<I", page, mask)[0] == entries - 1
        self.head, self.tail, self.array, self.mask = head, tail, array, entries - 1
        size = (array + entries * 4 + 4095) & ~4095
        self.ring = mmap.mmap(self.fd, size, mmap.MAP_SHARED, mmap.PROT_READ, offset=0)
        self.sqes = mmap.mmap(self.fd, (entries * 64 + 4095) & ~4095, mmap.MAP_SHARED,
                              mmap.PROT_READ | mmap.PROT_WRITE, offset=0x10000000)

    def close(self):
        self.ring.close()
        self.sqes.close()
        os.close(self.fd)

    def pending(self):
        """(offset of the entry, opcode, file offset, length) of all entries to be submitted."""
        head = struct.unpack_from("<I", self.ring, self.head)[0]
        tail = struct.unpack_from("<I", self.ring, self.tail)[0]
        for i in range(head, tail):
            index = struct.unpack_from("<I", self.ring, self.array + 4 * (i & self.mask))[0]
            opcode, _, _, _, offset, _, length = struct.unpack_from(
                "<BBHiQQI", self.sqes, index * 64)
            yield index * 64, opcode, offset, length


def power_loss(pids, cut, sectors, trigger, say):
    """Runs `trigger` (which starts the client request) while the replicas are traced, and stops
    each of them in the write of the newest prepare. Kills all of them. Returns {replica: slot}."""
    replica_of = {pid: r for r, pid in pids.items()}
    rings, written, held = {}, {}, set()
    info = (ctypes.c_uint8 * 88)()

    def holds(replica, pid, ring_fd):
        """Whether the replica stops here, before this io_uring_enter()."""
        if replica not in rings:
            rings[replica] = Ring(pid, ring_fd)
        for entry, opcode, offset, length in rings[replica].pending():
            if opcode != IORING_OP_WRITE or not (
                    WAL_PREPARES <= offset < WAL_PREPARES + SLOTS * MiB):
                continue
            slot, start = divmod(offset - WAL_PREPARES, MiB)
            if replica in written:
                if slot == written[replica] and start == sectors * SECTOR:
                    say("replica %d: %d of its sectors are durable, power off before the rest"
                        % (replica, sectors))
                    return True
            elif length > sectors * SECTOR:       # `trigger`: a "register" fits in one sector.
                assert start == 0
                written[replica] = slot
                if cut[replica] == "lost":
                    say("replica %d: writes the prepare in slot %d (%d sectors): power off before "
                        "it" % (replica, slot, length // SECTOR))
                    return True
                say("replica %d: writes the prepare in slot %d (%d sectors)"
                    % (replica, slot, length // SECTOR))
                struct.pack_into("<I", rings[replica].sqes, entry + 24, sectors * SECTOR)
        return False

    def on_alarm(*_):
        raise TimeoutError()

    for pid in pids.values():
        ptrace(PTRACE_SEIZE, pid, 0, O_TRACESYSGOOD | O_EXITKILL)
        ptrace(PTRACE_INTERRUPT, pid)
    signal.signal(signal.SIGALRM, on_alarm)
    signal.alarm(40)
    client = trigger()
    try:
        while len(held) < len(pids):
            pid, status = os.waitpid(-1, WALL)
            if pid not in replica_of:
                assert pid == client.pid, "unexpected child"
                raise AssertionError("the client was served before the power loss")
            assert os.WIFSTOPPED(status), "replica %d is gone: %#x" % (replica_of[pid], status)
            signo, deliver = os.WSTOPSIG(status), 0
            if signo == signal.SIGTRAP | 0x80:
                ptrace(PTRACE_GET_SYSCALL_INFO, pid, len(info), ctypes.addressof(info))
                if info[0] == 1 and struct.unpack_from("<Q", info, 24)[0] == SYS_io_uring_enter:
                    if holds(replica_of[pid], pid, struct.unpack_from("<Q", info, 32)[0]):
                        held.add(replica_of[pid])
                        if all(r in held for r in cut if cut[r] == "torn"):
                            signal.alarm(5)       # For the "lost" ones.
                        continue                  # Stays stopped, the call is never executed.
            elif status >> 16 == 0:
                deliver = signo
            ptrace(PTRACE_SYSCALL, pid, 0, deliver)
    except TimeoutError:
        missing = sorted(set(pids) - held)
        if any(cut[r] == "torn" for r in missing):
            raise TimeoutError("replicas %s did not write the prepare" % missing)
        say("replicas %s: have not received the prepare yet" % missing)
    signal.alarm(0)
    for pid in pids.values():
        os.kill(pid, signal.SIGKILL)
    for pid in pids.values():
        while not os.WIFSIGNALED(os.waitpid(pid, WALL)[1]):
            pass
    for ring in rings.values():
        ring.close()
    client.kill()
    client.wait()
    say("power loss: all %d replicas killed" % len(pids))
    return written


# ---------------------------------------------------------------------------------------------- #
# The cluster.

def free_ports(first, count):
    """The first of `count` ports in a row that no other program listens on."""
    for base in range(first, 32000, 400):         # Every scenario has its own ten ports of 400.
        probes = [socket.socket() for _ in range(count)]
        try:
            for i, probe in enumerate(probes):
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(("127.0.0.1", base + i))
                probe.listen()
            return base
        except OSError:
            continue
        finally:
            for probe in probes:
                probe.close()
    raise AssertionError("no free ports")


class Cluster:
    def __init__(self, name, count, port):
        port = free_ports(port, count)
        self.count, self.dir = count, os.path.join(WORK, name)
        self.addresses = ",".join("127.0.0.1:%d" % (port + r) for r in range(count))
        shutil.rmtree(self.dir, ignore_errors=True)
        os.makedirs(self.dir)
        self.processes = {}
        for r in range(count):
            subprocess.run(["cp", "--sparse=always", template(r, count), self.file(r)], check=True)
        subprocess.run(["sync"] + [self.file(r) for r in range(count)], check=True)

    def file(self, r):
        return os.path.join(self.dir, "0_%d.tigerbeetle" % r)

    def log(self, r, run):
        return os.path.join(self.dir, "replica%d.%s.log" % (r, run))

    def start(self, replicas, run, *options):
        for r in replicas:
            with open(self.log(r, run), "wb") as log:
                self.processes[r] = subprocess.Popen(
                    [TB, "start", "--addresses=" + self.addresses, "--cache-grid=256MiB",
                     *DEVELOPMENT, *options, self.file(r)],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=log, preexec_fn=die_with_parent)

    def wait_for_ports(self, replicas=range(6)):
        """The kernel releases the sockets of a killed server a moment after its death."""
        deadline = time.monotonic() + 20
        for address in [a for r, a in enumerate(self.addresses.split(",")) if r in replicas]:
            while True:
                with socket.socket() as probe:
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    try:
                        probe.bind(("127.0.0.1", int(address.split(":")[1])))
                        probe.listen()
                        break
                    except OSError:
                        assert time.monotonic() < deadline, "port in use: " + address
                        time.sleep(0.05)

    def load(self, requests, *options):
        """Commits `requests` requests, each of them a single transfer and an op of its own."""
        with open(os.path.join(self.dir, "load.log"), "ab") as out:
            return subprocess.Popen(
                [TB, "benchmark", "--addresses=" + self.addresses, "--account-count=8",
                 "--transfer-count=%d" % requests, "--transfer-batch-count=1", "--query-count=0",
                 "--clients=8"],
                stdin=subprocess.DEVNULL, stdout=out, stderr=out, preexec_fn=die_with_parent)

    def client(self, command, log):
        with open(os.path.join(self.dir, log), "wb") as out:
            return subprocess.Popen(
                [TB, "repl", "--cluster=0", "--addresses=" + self.addresses,
                 "--command=" + command],
                stdin=subprocess.DEVNULL, stdout=out, stderr=out, preexec_fn=die_with_parent)

    def recover(self, r, log):
        """The documented command that replaces a lost data file."""
        with open(os.path.join(self.dir, log), "wb") as out:
            return subprocess.Popen(
                [TB, "recover", "--cluster=0", "--addresses=" + self.addresses, "--replica=%d" % r,
                 "--replica-count=%d" % self.count, *DEVELOPMENT, self.file(r)],
                stdin=subprocess.DEVNULL, stdout=out, stderr=out, preexec_fn=die_with_parent)

    def replace(self, r):
        """Replaces the data file of a replica while the others run. Returns the newest op."""
        self.processes[r].kill()
        self.processes[r].wait()
        self.wait_for_ports([r])
        os.remove(self.file(r))
        assert self.recover(r, "recover.log").wait(60) == 0
        self.start([r], "before")
        deadline = time.monotonic() + 60
        while self.newest(r) < max(self.newest(other) for other in range(self.count)):
            assert time.monotonic() < deadline, "the replaced replica did not catch up"
            time.sleep(0.2)
        return self.newest(r)

    def newest(self, r):
        """The newest op of the redundant headers on disk."""
        with open(self.file(r), "rb") as f:
            f.seek(WAL_HEADERS)
            headers = f.read(SLOTS * 256)
        return max(struct.unpack_from("<Q", headers, i * 256 + 224)[0] for i in range(SLOTS)
                   if headers[i * 256 + 252] != 0)

    def torn(self, r):
        """Whether a prepare newer than the redundant headers has no end. The benchmark's transfers
        are not zero, and in the first log cycle the slot was never written before."""
        newest = self.newest(r)
        with open(self.file(r), "rb") as f:
            for op in range(newest + 1, newest + 9):
                (_, _, _), (operation, prepare_op, size) = self.slot(r, op % SLOTS)
                if operation != 0 and prepare_op == op:
                    f.seek(WAL_PREPARES + op % SLOTS * MiB + size - 128)
                    if f.read(128) == bytes(128):
                        return True
        return False

    def kill(self):
        for process in self.processes.values():
            process.kill()
        for process in self.processes.values():
            process.wait()

    def slot(self, r, slot):
        """(operation, op, size) of both headers of a slot on disk: redundant header, prepare."""
        with open(self.file(r), "rb") as f:
            def header(offset):
                f.seek(offset)
                h = f.read(256)
                op, size = struct.unpack_from("<Q", h, 224)[0], struct.unpack_from("<I", h, 96)[0]
                return h[252], op, size
            return header(WAL_HEADERS + slot * 256), header(WAL_PREPARES + slot * MiB)


def template(r, count):
    path = os.path.join(WORK, "templates", "r%d_%d.tigerbeetle" % (count, r))
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        subprocess.run([TB, "format", "--cluster=0", "--replica=%d" % r,
                        "--replica-count=%d" % count, *DEVELOPMENT, path],
                       check=True, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return path


def grep(path, pattern):
    with open(path, errors="replace") as f:
        return [line.rstrip() for line in f if re.search(pattern, line)]


def error_lines(path):
    """The error that ended the server."""
    return [m.group(0) for line in grep(path, r"error: [A-Z][A-Za-z]+$")
            for m in [re.search(r"error: [A-Z][A-Za-z]+$", line)]]


def run(name, trial, port, observe, keep):
    s = SCENARIOS[name]
    start = time.monotonic()
    out = []

    def say(text):
        out.append("  %6.2fs  %s" % (time.monotonic() - start, text))

    cluster = Cluster("%s.%d" % (name, trial), len(s["cut"]), port)
    try:
        # 1. A new cluster that works, with `prior` committed requests.
        cluster.start(s["cut"], "before")
        first = cluster.client("create_accounts id=1 code=1 ledger=1;", "client.first.log")
        assert first.wait(90) == 0
        for r, process in cluster.processes.items():
            assert process.poll() is None, "replica %d did not start: %s" % (
                r, error_lines(cluster.log(r, "before")))
        if s["prior"] > 1:
            assert cluster.load(s["prior"]).wait(600) == 0
        say("the cluster works: it has served %d requests" % s["prior"])
        if "replace" in s:
            say("replica %d: data file replaced with `tigerbeetle recover`, started, has caught up "
                "to op %d" % (s["replace"], cluster.replace(s["replace"])))

        # 2. The power fails while the next request, 100 accounts in one prepare, is written.
        accounts = ", ".join("id=%d code=1 ledger=1" % i for i in range(1000, 1100))
        slots = power_loss({r: p.pid for r, p in cluster.processes.items()}, s["cut"], 1,
                           lambda: cluster.client("create_accounts %s;" % accounts,
                                                  "client.torn.log"), say)
        for process in cluster.processes.values():
            process.returncode = -signal.SIGKILL
        for r, slot in sorted(slots.items()):
            if s["cut"][r] == "torn":
                redundant, prepare = cluster.slot(r, slot)
                assert prepare[1] % SLOTS == slot and prepare[1] >= s["prior"]
                assert (redundant[0] != 0) == name.endswith("log-wrapped"), "op %d" % prepare[1]
                say("replica %d on disk: slot %d redundant header %s, prepare header op=%d size=%d "
                    "(only the first %d bytes are written)" % (
                        r, slot, "reserved" if redundant[0] == 0 else "op=%d" % redundant[1],
                        prepare[1], prepare[2], SECTOR))

        # 3. The power is back. Does the cluster serve a request?
        cluster.wait_for_ports()
        cluster.start(s["restart"], "after", *DEBUG_LOG)
        say("started again: replicas %s" % s["restart"])

        def alive():
            return [r for r in s["restart"] if cluster.processes[r].poll() is None]

        def errors():
            return [line for r in s["restart"] for line in error_lines(cluster.log(r, "after"))]

        while alive() == s["restart"] and not all(
                grep(cluster.log(r, "after"), "listening on") for r in s["restart"]):
            time.sleep(0.05)
        if s.get("again"):
            cluster.kill()
            cluster.wait_for_ports()
            cluster.start(s["restart"], "after", *DEBUG_LOG)
            while alive() == s["restart"] and not all(
                    grep(cluster.log(r, "after"), "listening on") for r in s["restart"]):
                time.sleep(0.05)
            say("killed and started once more")
        opened = time.monotonic()
        if "recover" in s:                        # Its "request" is to join as a new replica.
            say("running `tigerbeetle recover --replica=%d` for a new data file" % s["recover"])
            os.remove(cluster.file(s["recover"]))
            client = cluster.recover(s["recover"], "client.after.log")
        else:
            client = cluster.client("lookup_accounts id=1;", "client.after.log")
        if alive() == s["restart"]:
            say("all of them have opened their data file and listen")
            while time.monotonic() - opened < observe and client.poll() is None:
                time.sleep(0.05)
        waited = time.monotonic() - opened
        if alive() != s["restart"]:
            outcome = errors()[0] if errors() else "a replica died"
            say("the server exits with status %s: %s" % (
                [cluster.processes[r].returncode for r in s["restart"]], outcome))
            for attempt in range(2):              # It does not help to start it again.
                cluster.kill()
                cluster.wait_for_ports()
                cluster.start(s["restart"], "after%d" % attempt)
                status = cluster.processes[s["restart"][0]].wait(40)
                say("started again: status %d, %s" % (
                    status, error_lines(cluster.log(s["restart"][0], "after%d" % attempt))))
        elif client.poll() == 0 and ("recover" in s or grep(
                os.path.join(cluster.dir, "client.after.log"), '"id": "1"')):
            outcome = "serves"
            say("%s %.1f s later" % ("the command is done and the replica is recovered"
                                     if "recover" in s else "a request is served", waited))
        else:
            outcome = "stuck"
            say("%s in %.0f s, although replicas %s are running" % (
                "the command does NOT finish" if "recover" in s else "NO request is served",
                waited, alive()))
        client.kill()
        client.wait()

        # 4. What the replicas say.
        for r in s["restart"]:
            log = cluster.log(r, "after")
            for line in grep(log, r"recover_slot: recovered .*(@B|@C|Torn)|torn prepare in slot|"
                                  r"op_head_certain: faulty|_recovering_head_|"
                                  r"error: [A-Z][A-Za-z]+$"):
                out.append("           r%d | %s" % (r, line.split("Z ", 1)[-1][:168]))
            if outcome == "stuck":
                for what, pattern in (
                        ("view-change messages it ignored",
                         r"on_(exit|join)_view: ignoring \((status=)?.*recovering_head"),
                        ("view-change votes it sent", r"sending exit_view to replica"),
                        ("exit_view timeouts that fired", r"exit_view_message_timeout fired"),
                        ("ping timeouts that fired", r"ping_timeout fired"),
                        ("status transitions after opening",
                         r"transition_to_(normal|view_change)_.*(normal|view_change|head)")):
                    lines = grep(log, pattern)
                    if lines:
                        out.append("           r%d | %4d %s, the last one at %s (log ends %s)" % (
                            r, len(lines), what, lines[-1][11:23], grep(log, r"^\d")[-1][11:23]))
        ok = outcome == s["expect"]
        out.insert(0, "%s %s: expected %r, observed %r" % (
            "[as expected]" if ok else "[NOT AS EXPECTED]", name, s["expect"], outcome))
        return ok, "\n".join(out)
    finally:
        cluster.kill()
        if not keep:
            for r in s["cut"]:
                if os.path.exists(cluster.file(r)):
                    os.remove(cluster.file(r))


def kill9(trial, port):
    """Level 0: no tracing, only SIGKILL for all replicas while 1 MiB prepares are written."""
    prng = random.Random(trial)
    cluster = Cluster("kill9-%d" % trial, 3, port)
    try:
        cluster.start(ALL, "before")
        with open(os.path.join(cluster.dir, "load.log"), "wb") as log:
            load = subprocess.Popen(
                [TB, "benchmark", "--addresses=" + cluster.addresses, "--account-count=8000",
                 "--transfer-count=4000000", "--clients=4"],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, preexec_fn=die_with_parent)
        deadline = time.monotonic() + 30          # Wait until a prepare of 1 MiB is on disk.
        while time.monotonic() < deadline and max(
                cluster.slot(1, slot)[1][2] for slot in range(2, 12)) < 512 * KiB:
            time.sleep(0.05)
        time.sleep(prng.uniform(0.1, 2.0))
        cluster.kill()
        load.kill()
        load.wait()
        cluster.wait_for_ports()
        restarted = time.monotonic()
        cluster.start(ALL, "after", *DEBUG_LOG)
        client = cluster.client("lookup_accounts id=1;", "client.after.log")
        try:
            client.wait(60)
            assert [p.poll() for p in cluster.processes.values()] == [None] * 3, "a replica died"
            served = "served after %.1f s" % (time.monotonic() - restarted)
        except subprocess.TimeoutExpired:
            served = "STUCK"
            client.kill()
            client.wait()
        torn = sum(len(grep(cluster.log(r, "after"), r"recover_slot: recovered .*(@B|@C|Torn)"))
                   for r in ALL)
        stuck = served == "STUCK"
        return not stuck, "trial %2d: torn prepares %d, cluster %s" % (trial, torn, served)
    finally:
        cluster.kill()
        for r in ALL:
            os.remove(cluster.file(r))


def kill9_buffered(trial, port, count, wrapped, observe):
    """No tracing: normal load, SIGKILL for all replicas, start again, and so on, during one log
    cycle. For --tmpfs: without Direct I/O the kernel copies a write page by page, and it stops when
    the process is killed. One client: there is never more than one op that is being written.
    Returns (number of kills, whether the last one made the cluster unavailable), text."""
    prng = random.Random(trial)
    cluster = Cluster("kill9-buffered-%d%s-%d" % (count, "-wrapped" * wrapped, trial), count, port)
    replicas = list(range(count))
    kills, cut, op = 0, 0, 1100 if wrapped else 0
    try:
        cluster.start(replicas, "after")
        assert cluster.client("create_accounts id=1 code=1 ledger=1;", "first.log").wait(90) == 0
        while True:
            op += prng.randint(10, 60)
            if op > (1950 if wrapped else 950):
                return (kills, False), (
                    "data file %3d: %2d kills, %d torn prepares truncated, the last op is %d, "
                    "still available" % (trial, kills, cut, cluster.newest(0)))
            with open(os.path.join(cluster.dir, "load.log"), "wb") as log:
                load = subprocess.Popen(
                    [TB, "benchmark", "--addresses=" + cluster.addresses, "--account-count=200",
                     "--transfer-count=4000000", *ONE_CLIENT, "--id-order=random",
                     "--seed=%d" % prng.randint(1, 1 << 30)],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=log, preexec_fn=die_with_parent)
            deadline = time.monotonic() + 60
            while cluster.newest(0) < op:
                assert time.monotonic() < deadline and load.poll() is None, "no load"
                time.sleep(0.0002)
            time.sleep(prng.uniform(0, 0.005))    # Any moment of the next few requests.
            cluster.kill()
            load.kill()
            load.wait()
            kills += 1
            ops = [cluster.newest(r) for r in replicas]
            op = max(ops)
            assert (op >= SLOTS - 1) == wrapped, "ops %s" % ops

            # Three replicas: if a prepare is torn, one of the others does not come back.
            torn = [r for r in replicas if cluster.torn(r)] if count > 1 else []
            restart = [torn[0], (torn[0] + 1) % count] if torn else replicas
            cluster.wait_for_ports()
            cluster.start(restart, "after", *DEBUG_LOG)
            client = cluster.client("lookup_accounts id=1;", "client.after.log")
            started = time.monotonic()
            while client.poll() is None and time.monotonic() < started + observe and all(
                    cluster.processes[r].poll() is None for r in restart):
                time.sleep(0.02)
            served = client.poll() == 0 and grep(
                os.path.join(cluster.dir, "client.after.log"), '"id": "1"')
            exited = [r for r in restart if cluster.processes[r].poll() is not None]
            client.kill()
            client.wait()
            cut += sum(len(grep(cluster.log(r, "after"), "recovered .*Torn")) for r in restart)
            if not served:
                text = "data file %3d: kill %d at op %s, started again: replicas %s, %s" % (
                    trial, kills, "/".join(map(str, ops)), restart,
                    "the server EXITS: %s" % error_lines(cluster.log(exited[0], "after")) if exited
                    else "NO request is served in %.0f s" % observe)
                for r in restart:
                    for line in grep(cluster.log(r, "after"),
                                     r"recovered .*(@B|@C)|to_recovering_head_from_recovering"):
                        text += "\n           r%d | %s" % (r, line.split("Z ", 1)[-1][:168])
                return (kills, True), text
    finally:
        cluster.kill()
        for r in replicas:
            os.remove(cluster.file(r))


def fork_all(jobs, quiet=False):
    """Every job runs in a process of its own: ptrace and waitpid are per process."""
    children, results = [], []
    for job in jobs:
        read, write = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(read)
            try:
                ok, text = job()
            except BaseException as e:            # noqa: the parent reports it.
                ok, text = False, "ERROR %s: %r" % (job.__name__, e)
            with os.fdopen(write, "w") as f:
                f.write(json.dumps([ok, text]))
            os._exit(0)
        os.close(write)
        children.append((pid, read))
    for pid, read in children:
        with os.fdopen(read) as f:
            ok, text = json.load(f)
        os.waitpid(pid, 0)
        results.append(ok)
        if not quiet:
            print(text, flush=True)
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--observe", type=float, default=45)
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--tmpfs", action="store_true")
    parser.add_argument("--kill9", type=int, default=0)
    parser.add_argument("--kill9-buffered", type=int, default=0)
    parser.add_argument("--replicas", type=int, default=1, choices=[1, 3])
    parser.add_argument("--wrapped", action="store_true")
    parser.add_argument("--parallel", type=int, default=12)
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--port", type=int, default=22000, help="below the ephemeral ports")
    parser.add_argument("--quiet-servers", action="store_true")
    parser.add_argument("scenario", nargs="*", default=[])
    args = parser.parse_args()
    global WORK, DEVELOPMENT, DEBUG_LOG
    if args.tmpfs:
        WORK, DEVELOPMENT = "/dev/shm/bugMC-4", ["--development"]
    if args.quiet_servers:
        DEBUG_LOG = []
    version = subprocess.run([TB, "version"], capture_output=True, text=True).stdout.strip()
    WORK = os.path.join(WORK, version.split()[-1])
    print("%s\nbinary: %s\ndata files: %s (%s)" % (
        version, TB, os.path.realpath(WORK),
        "tmpfs, --development" if args.tmpfs else "Direct I/O"), flush=True)
    begin = time.monotonic()
    fork_all([lambda c=c, r=r: (template(r, c), (True, ""))[1]
              for c in sorted({len(s["cut"]) for s in SCENARIOS.values()}) for r in range(c)],
             quiet=True)
    if args.kill9:
        results = []
        for batch in range(0, args.kill9, 4):
            results += fork_all([
                lambda t=t: kill9(t, args.port + 500 + 10 * t)
                for t in range(batch, min(batch + 4, args.kill9))])
        print("level 0, SIGKILL only: the cluster got stuck in %d of %d trials (%.0f s)" % (
            results.count(False), len(results), time.monotonic() - begin))
        return 0
    if args.kill9_buffered:
        results = []
        for batch in range(0, args.kill9_buffered, args.parallel):
            results += fork_all([
                lambda t=t: kill9_buffered(t, args.port + 200 + 10 * (t - batch), args.replicas,
                                           args.wrapped, args.observe)
                for t in range(batch, min(batch + args.parallel, args.kill9_buffered))])
        done = [result for result in results if result]     # The others: errors of this script.
        print("SIGKILL under load, no Direct I/O, %d replica(s), %s: not available after %d of %d "
              "kills (%d of %d data files, %d errors, %.0f s)" % (
                  args.replicas, "the log has wrapped" if args.wrapped else "first log cycle",
                  sum(stuck for _, stuck in done), sum(kills for kills, _ in done),
                  sum(stuck for _, stuck in done), len(done), len(results) - len(done),
                  time.monotonic() - begin))
        return 0
    names = args.scenario or list(SCENARIOS)
    results = []
    for trial in range(args.trials):
        results += zip(names, fork_all([
            lambda i=i, name=name: run(name, trial, args.port + 10 * i, args.observe, args.keep)
            for i, name in enumerate(names)]))
    affected = [ok for name, ok in results if not name.startswith("control")]
    controls = [ok for name, ok in results if name.startswith("control")]
    print("the cluster is not available after the power loss: %d of %d trials\n"
          "controls as expected: %d of %d trials (%.0f s)" % (
              affected.count(True), len(affected), controls.count(True), len(controls),
              time.monotonic() - begin))
    return 0 if all(affected + controls) else 1


if __name__ == "__main__":
    sys.exit(main())
