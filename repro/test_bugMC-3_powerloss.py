#!/usr/bin/env python3
"""One power loss leaves a three-replica TigerBeetle cluster unable to elect a primary.

What this script does
---------------------
1. It runs three unmodified `tigerbeetle` replicas.  Their data files are on an emulated
   disk: a small FUSE file system that this script serves (classes Volume and Disk).  The
   disk persists the sectors of a write in order and acknowledges the write only when all of
   it is persisted.  So the disk never lies about durability.
2. Official Python clients send a mix of 1 MiB batches and single transfers.
3. The power of all three replicas fails once.  The disk keeps exactly the sectors that it
   had persisted.  All replicas get SIGKILL at that moment.
4. The power comes back and stays on.  All three replicas start on their own data files.
   The clients keep waiting for their replies, and a new client sends a lookup.

When the power fails (--cut):
  random  at a random moment.  Nothing in the cluster influences the choice.
  timed   as soon as at least two disks (three of six) hold a partly written prepare below a
          completely written newer one, and no disk holds the older prepare completely.
  tail    negative control: as soon as at least two disks hold a partly written prepare,
          and no disk holds a newer prepare.

Usage
-----
  python3 -m venv venv && venv/bin/pip install tigerbeetle==0.18.2 typing_extensions
  venv/bin/python test_bugMC-3_powerloss.py --tigerbeetle ./tigerbeetle --cut random \
      --trials 12 --parallel 6 --logs ./logs

Requirements: Linux, fusermount3, and about 10 GiB free in /dev/shm.  Root is not needed.
"""

import argparse
import collections
import errno
import itertools
import json
import os
import random
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time

SECTOR = 4096

# Zones of a TigerBeetle data file (production configuration).
WAL_HEADERS = 96 << 10  # The ring of redundant headers, 256 bytes for each slot.
WAL_PREPARES = 352 << 10  # The ring of prepares, 1 MiB for each slot.
SLOT_COUNT = 1024
SLOT_SIZE = 1 << 20

# Replica count -> size of a nack quorum, which is also the size of a view change quorum.
QUORUM = {3: 2, 6: 4}


# --------------------------------------------------------------------------------------
# The emulated disk.
# --------------------------------------------------------------------------------------

LOOKUP, FORGET, GETATTR, SETATTR, UNLINK, OPEN, READ, WRITE, STATFS, RELEASE = (
    1, 2, 3, 4, 10, 14, 15, 16, 17, 18)
FSYNC, FLUSH, INIT, OPENDIR, READDIR, RELEASEDIR, CREATE, BATCH_FORGET = (
    20, 25, 26, 27, 28, 29, 35, 42)

IN_HEADER = struct.Struct("<IIQQIIII")
OUT_HEADER = struct.Struct("<IiQ")
ATTR = struct.Struct("<6Q10I")
WRITE_IN = struct.Struct("<QQIIQII")

class Write:
    """One write in flight."""

    def __init__(self, unique, name, fd, offset, data):
        self.unique, self.name, self.fd, self.offset, self.data = unique, name, fd, offset, data
        self.progress = 0.0  # Bytes, including the fixed cost.

    def remaining(self):
        return len(self.data) + Volume.WRITE_COST - self.progress

    def persisted(self):
        """The disk persists the sectors of a write in order."""
        return int(min(len(self.data), max(0, self.progress - Volume.WRITE_COST))
                   // SECTOR * SECTOR)


class Volume:
    """The disk of one replica, modelled on a cloud volume (AWS gp3 baseline: 125 MiB/s, about
    1 ms latency).  The writes in flight share the throughput equally.  When all sectors of a
    write are persisted, the acknowledgement needs LATENCY to reach the replica.
    A single 1 MiB write takes about 9 ms, and a single 4 KiB write about 1.2 ms."""

    RATE = 125 << 20  # Bytes per second.
    WRITE_COST = 16 << 10  # Fixed cost of one write, in bytes.
    LATENCY = 1e-3  # Seconds.

    def __init__(self):
        self.writes, self.updated = [], time.monotonic()
        self.unacknowledged = collections.deque()  # (time of the acknowledgement, write)

    def advance(self):
        now = time.monotonic()
        if self.writes:
            share = (now - self.updated) * self.RATE / len(self.writes)
            for write in self.writes:
                write.progress += share
        self.updated = now

    def seconds_to_next(self):
        waits = [ready - time.monotonic() for ready, _ in list(self.unacknowledged)[:1]]
        if self.writes:
            waits.append(min(w.remaining() for w in self.writes) * len(self.writes) / self.RATE)
        return max(0.0, min(waits))


class Disk:
    """The disks of all replicas, in user space (FUSE).  One instance serves all of them, so
    one power cut stops all of them at the same moment."""

    def __init__(self, backing, mount):
        self.backing, self.mount = backing, mount
        self.names, self.nodes = {}, {}  # name -> node id, node id -> (name, fd)
        self.node_next = itertools.count(2)
        self.lock = threading.Condition(threading.RLock())
        self.volumes = {}  # name -> Volume
        self.powered, self.mounted = True, True
        self.on_persisted = None  # Called with the lock held, for the controlled cuts.

        ours, theirs = socket.socketpair()
        subprocess.run(
            ["fusermount3", "-o", "nosuid,nodev,fsname=emulated-disk", "--", mount],
            env={**os.environ, "_FUSE_COMMFD": str(theirs.fileno())},
            pass_fds=[theirs.fileno()], check=True)
        _, fds, _, _ = socket.recv_fds(ours, 1, 1)
        self.fuse = fds[0]
        ours.close(), theirs.close()
        self.threads = [threading.Thread(target=self._serve, daemon=True) for _ in range(6)]
        self.threads.append(threading.Thread(target=self._persist, daemon=True))
        for thread in self.threads:
            thread.start()

    def unmount(self):
        with self.lock:
            self.mounted = False
            self.lock.notify_all()
        for _ in range(50):
            if subprocess.run(["fusermount3", "-u", self.mount],
                              stderr=subprocess.DEVNULL).returncode == 0:
                return
            time.sleep(0.1)
        subprocess.run(["fusermount3", "-u", "-z", self.mount])

    # Writes: persist in order, acknowledge when everything is persisted.

    def in_flight(self):
        """The writes that are not completely persisted."""
        return [write for volume in self.volumes.values() for write in volume.writes]

    def _persist(self):
        with self.lock:
            while self.mounted:
                self.lock.wait(min((volume.seconds_to_next() for volume in self.volumes.values()
                                    if volume.writes or volume.unacknowledged), default=None))
                persisted = []
                for volume in self.volumes.values():
                    volume.advance()
                    for write in [w for w in volume.writes if w.remaining() <= 0]:
                        assert os.pwrite(write.fd, write.data, write.offset) == len(write.data)
                        volume.writes.remove(write)
                        volume.unacknowledged.append((volume.updated + volume.LATENCY, write))
                        persisted.append(write)
                    while (volume.unacknowledged
                           and volume.unacknowledged[0][0] <= time.monotonic()):
                        write = volume.unacknowledged.popleft()[1]
                        self._reply(write.unique, struct.pack("<II", len(write.data), 0))
                if persisted and self.on_persisted:
                    self.on_persisted(persisted)

    def cut_power(self, kill, advance=True):
        """Stop the disks and the replicas at one moment.  Returns the writes in flight as
        (file name, offset, size, persisted bytes).  The disk stays off.  advance=False: the
        moment is the last time when the disk looked at its writes."""
        with self.lock:
            self.powered = False
            if advance:
                for volume in self.volumes.values():
                    volume.advance()
            report, unanswered = [], self.in_flight()
            for write in unanswered:
                size = write.persisted()
                assert os.pwrite(write.fd, write.data[:size], write.offset) == size
                report.append((write.name, write.offset, len(write.data), size))
            kill()
            for volume in self.volumes.values():
                unanswered += [write for _, write in volume.unacknowledged]
                volume.writes, volume.unacknowledged = [], collections.deque()
        for write in unanswered:
            self._reply_error(write.unique, errno.EIO)
        return report

    # The rest of the file system.

    def _reply(self, unique, body=b""):
        try:
            os.write(self.fuse, OUT_HEADER.pack(OUT_HEADER.size + len(body), 0, unique) + body)
        except OSError as error:  # The request was aborted by the kernel.
            if error.errno not in (errno.ENOENT, errno.ENODEV):
                raise

    def _reply_error(self, unique, code):
        try:
            os.write(self.fuse, OUT_HEADER.pack(OUT_HEADER.size, -code, unique))
        except OSError as error:
            if error.errno not in (errno.ENOENT, errno.ENODEV):
                raise

    def _attr(self, node):
        if node == 1:
            size, mode = 0, stat.S_IFDIR | 0o700
        else:
            size, mode = os.fstat(self.nodes[node][1]).st_size, stat.S_IFREG | 0o600
        return ATTR.pack(node, size, (size + 511) // 512, 0, 0, 0, 0, 0, 0, mode, 1,
                         os.getuid(), os.getgid(), 0, SECTOR, 0)

    def _entry(self, node):
        return struct.pack("<QQQQII", node, 0, 0, 0, 0, 0) + self._attr(node)

    def _node(self, name, flags=os.O_RDWR):
        with self.lock:
            if name not in self.names:
                fd = os.open(os.path.join(self.backing, name), flags, 0o600)
                self.names[name] = next(self.node_next)
                self.nodes[self.names[name]] = (name, fd)
            return self.names[name]

    def _serve(self):
        while True:
            try:
                request = os.read(self.fuse, SLOT_SIZE + (64 << 10))
            except OSError as error:
                if error.errno == errno.ENODEV:
                    return  # Unmounted.
                if error.errno in (errno.EINTR, errno.EAGAIN, errno.ENOENT):
                    continue
                raise
            _, opcode, unique, node, *_ = IN_HEADER.unpack_from(request)
            try:
                body = self._handle(opcode, unique, node, request)
            except OSError as error:
                self._reply_error(unique, error.errno)
            else:
                if body is not None:
                    self._reply(unique, body)

    def _handle(self, opcode, unique, node, request):
        if opcode == WRITE:
            _, offset, size, *_ = WRITE_IN.unpack_from(request, IN_HEADER.size)
            data = memoryview(request)[IN_HEADER.size + WRITE_IN.size:]
            assert len(data) == size
            with self.lock:
                if not self.powered:
                    raise OSError(errno.EIO, "no power")
                name, fd = self.nodes[node]
                volume = self.volumes.setdefault(name, Volume())
                volume.advance()
                volume.writes.append(Write(unique, name, fd, offset, data))
                self.lock.notify()
            return None  # _persist() replies.
        if opcode == READ:
            _, offset, size, *_ = WRITE_IN.unpack_from(request, IN_HEADER.size)
            if not self.powered:
                raise OSError(errno.EIO, "no power")
            return os.pread(self.nodes[node][1], size, offset)
        if opcode == INIT:
            _, minor, readahead, flags = struct.unpack_from("<IIII", request, IN_HEADER.size)
            # ASYNC_READ, BIG_WRITES, ASYNC_DIO, MAX_PAGES: writes of 1 MiB, in parallel.
            flags &= 1 << 0 | 1 << 5 | 1 << 15 | 1 << 22
            return struct.pack("<IIIIHHIIHH8I", 7, min(minor, 34), readahead, flags,
                               512, 384, SLOT_SIZE, 1, 256, 0, *[0] * 8)
        if opcode in (FORGET, BATCH_FORGET):
            return None
        if opcode == LOOKUP:
            return self._entry(self._node(request[IN_HEADER.size:].rstrip(b"\0").decode()))
        if opcode == GETATTR:
            return struct.pack("<QII", 0, 0, 0) + self._attr(node)
        if opcode == SETATTR:
            valid, _, _, size = struct.unpack_from("<IIQQ", request, IN_HEADER.size)
            if valid & 1 << 3:
                os.ftruncate(self.nodes[node][1], size)
            return struct.pack("<QII", 0, 0, 0) + self._attr(node)
        if opcode == CREATE:
            name = request[IN_HEADER.size + 16:].rstrip(b"\0").decode()
            node = self._node(name, os.O_RDWR | os.O_CREAT)
            return self._entry(node) + struct.pack("<QII", 0, 0, 0)
        if opcode == UNLINK:
            name = request[IN_HEADER.size:].rstrip(b"\0").decode()
            os.unlink(os.path.join(self.backing, name))
            with self.lock:
                self.names.pop(name, None)
            return b""
        if opcode in (OPEN, OPENDIR):
            return struct.pack("<QII", 0, 0, 0)
        if opcode == STATFS:
            return struct.pack("<5QIIII6I", 1 << 30, 1 << 29, 1 << 29, 1 << 20, 1 << 20,
                               SECTOR, 255, SECTOR, 0, *[0] * 6)
        if opcode in (RELEASE, RELEASEDIR, FLUSH, FSYNC, READDIR):
            return b""
        raise OSError(errno.ENOSYS, "not implemented")


# --------------------------------------------------------------------------------------
# Clients (separate processes, official Python client).
# --------------------------------------------------------------------------------------

BATCH_MAX = 8189  # Transfers in a full batch: 1 MiB with the header.


def role_client(addresses, kind, seconds):
    """Send requests in a closed loop.  Print one JSON line for each request and reply."""
    import tigerbeetle as tb

    def say(**event):
        print(json.dumps({"time": time.monotonic(), "kind": kind, **event}), flush=True)

    def transfers(count):
        return [tb.Transfer(id=tb.id(), debit_account_id=1, credit_account_id=2, amount=1,
                            ledger=1, code=1) for _ in range(count)]

    client = tb.ClientSync(cluster_id=0, replica_addresses=addresses)
    deadline = time.monotonic() + seconds
    if kind == "setup":
        results = client.create_accounts([tb.Account(id=i, ledger=1, code=1) for i in (1, 2)])
        say(accounts=[result.status.name for result in results])
    if kind == "lookup":
        say(event="request")
        accounts = client.lookup_accounts([1, 2])
        say(event="reply", debits_posted=accounts[0].debits_posted)
        return
    count = {"setup": 1, "single": 1, "new": BATCH_MAX, "retry": BATCH_MAX}[kind]
    for number in itertools.count():
        if time.monotonic() > deadline:
            break
        if kind == "setup" and number == seconds:
            break
        if kind != "retry" or number == 0:
            batch = transfers(count)  # "retry" sends the same transfers again and again.
        say(event="request", number=number)
        client.create_transfers(batch)
        say(event="reply", number=number)


def client_start(addresses, kind, log, seconds=3600):
    return subprocess.Popen(
        [sys.executable, "-I", os.path.abspath(__file__), "--role", "client", "--addresses",
         addresses, "--kind", kind, "--seconds", str(seconds)],
        stdin=subprocess.DEVNULL, stdout=open(log, "w"), stderr=subprocess.STDOUT)


def client_events(log):
    events = []
    with open(log) as lines:
        for line in lines:
            if line.startswith("{") and line.endswith("}\n"):
                events.append(json.loads(line))
    return events


# --------------------------------------------------------------------------------------
# Replicas.
# --------------------------------------------------------------------------------------

def addresses_new(count):
    """Addresses for one cluster.  Each process of this script uses its own loopback IP
    address, so parallel clusters (all have cluster ID 0) cannot connect to each other."""
    pid = os.getpid()
    ip = "127.%d.%d.%d" % (64 + (pid >> 16) % 64, pid >> 8 & 255, pid & 255)
    return ",".join("%s:%d" % (ip, 3001 + i) for i in range(count))


def replica_start(binary, addresses, path, log, debug=False):
    command = [binary, "start", "--addresses=" + addresses, "--cache-grid=256MiB"]
    if debug:
        command += ["--experimental", "--log-debug"]
    return subprocess.Popen(command + [path], stdin=subprocess.DEVNULL,
                            stdout=open(log, "a"), stderr=subprocess.STDOUT)


def kill_all(processes):
    for process in processes:
        try:
            process.send_signal(signal.SIGKILL)
        except ProcessLookupError:
            pass


def wait_all(processes, seconds=30):
    for process in processes:
        process.wait(timeout=seconds)


def baseline(binary, directory, replica_count, ops=1100):
    """Create data files whose WAL has wrapped once, with real requests on a real cluster."""
    if os.path.exists(os.path.join(directory, "done")):
        return
    shutil.rmtree(directory, ignore_errors=True)
    os.makedirs(directory)
    paths = [os.path.join(directory, "0_%d.tigerbeetle" % i) for i in range(replica_count)]
    formats = [subprocess.Popen([binary, "format", "--cluster=0", "--replica=%d" % i,
                                 "--replica-count=%d" % replica_count, path],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=open(os.path.join(directory, "format-%d.log" % i), "w"))
               for i, path in enumerate(paths)]
    for process in formats:
        assert process.wait(timeout=60) == 0, "format failed"
    addresses = addresses_new(replica_count)
    replicas = [replica_start(binary, addresses, path, path + ".log") for path in paths]
    try:
        log = os.path.join(directory, "setup.log")
        assert client_start(addresses, "setup", log, ops).wait(timeout=90) == 0, open(log).read()
        time.sleep(1.5)  # The backups learn the last commit from a heartbeat.
        assert all(replica.poll() is None for replica in replicas)
    finally:
        kill_all(replicas)
        wait_all(replicas)
    open(os.path.join(directory, "done"), "w").close()


# --------------------------------------------------------------------------------------
# What the power loss left on the disks, and what follows from it.
# --------------------------------------------------------------------------------------

INSPECT_WAL = re.compile(r"^([|X_])([|X_])_*(\d+): .*?\bop=(\d+) .*?size=(\d+)(.*)$")
INSPECT_CHECKPOINT = re.compile(
    r"^([|X_]{4}) vsr_state\.checkpoint\.header=Prepare\{.*?\.op=(\d+),", re.MULTILINE)


def wal_read(binary, path):
    """Read both WAL rings with `tigerbeetle inspect wal`, which verifies all checksums.
    Returns two maps: slot -> (valid, op or "reserved", size), for headers and prepares.
    Also returns the newest op that the replica may prepare before its next checkpoint."""
    def inspect(topic):
        return subprocess.run([binary, "inspect", topic, path], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=60).stdout.decode()

    checkpoint = max((copies.count("|"), int(op)) for copies, op in
                     INSPECT_CHECKPOINT.findall(inspect("superblock")))[1]
    headers, prepares = {}, {}
    for line in inspect("wal").splitlines():
        mark_header, mark_prepare, slot, op, size, rest = INSPECT_WAL.match(line).groups()
        slot, op = int(slot), "reserved" if "operation=reserved" in rest else int(op)
        if mark_header != "_":
            headers[slot] = (mark_header == "|", op, int(size))
        if mark_prepare != "_":
            prepares[slot] = (mark_prepare == "|", op, int(size))
    assert len(headers) == len(prepares) == SLOT_COUNT, path
    return headers, prepares, checkpoint + 1008  # vsr.Checkpoint.prepare_max_for_checkpoint


def votes(wals):
    """What can each replica say about each op, from the oldest damaged op upwards?
      intact    It has the prepare and can serve it.
      nack      It can prove that it never acknowledged the op.
      provable  The prepare is damaged and lies below the newest intact op of this replica.
                The slot still has the valid header of the previous prepare.  The header is
                written after the prepare and before the acknowledgement, so this header
                proves that the op was never acknowledged.  But the replica does not nack it.
      blank     As above, but the header of the slot is reserved or invalid: no proof.
      absent    The replica is not sure about its newest op, so it does not vote.
      (intact)  It does not vote, but it has the prepare and can serve it."""
    columns, damaged_all = [], []
    for headers, prepares, op_prepare_max in wals:
        op_max = max(op for ring in (headers, prepares) for valid, op, _ in ring.values()
                     if valid and op != "reserved")
        column, certain = {}, True
        for slot, (valid, op, _) in prepares.items():
            if valid:
                column[op] = "intact"
                continue
            damaged_all.append(op)  # The first sector is on the disk, so `op` is readable.
            header_valid, header_op, _ = headers[slot]
            header_old = header_valid and header_op != "reserved" and header_op < op
            if op < op_max:
                column[op] = "provable" if header_old else "blank"
            elif op <= op_prepare_max:
                certain = certain and header_old
        columns.append((op_max, column, certain))
    if not damaged_all:
        return {}
    op_last = max(damaged_all + [op_max for op_max, _, _ in columns])
    return {op: [column.get(op, "nack") if certain else
                 "(intact)" if column.get(op) == "intact" else "absent"
                 for _, column, certain in columns]
            for op in range(min(damaged_all), op_last + 1)}


def predict(table, quorum, proof_is_nack=False):
    """The rule of the view change: from the oldest op upwards, the new primary truncates the
    log at an op with a nack quorum, keeps an op with an intact copy, and cannot start the
    view if neither applies.
    proof_is_nack: what if the replicas did nack the "provable" ops?"""
    for op, row in sorted(table.items()):
        if len(row) - row.count("absent") - row.count("(intact)") < quorum:
            return "stuck", op
        if row.count("nack") + proof_is_nack * row.count("provable") >= quorum:
            return "recovers", None
        if "intact" not in row and "(intact)" not in row:
            return "stuck", op
    return "recovers", None


# --------------------------------------------------------------------------------------
# One trial.
# --------------------------------------------------------------------------------------

class Cluster:
    def __init__(self, directory, replica_count, disk):
        self.directory, self.disk = directory, disk
        self.names = ["0_%d.tigerbeetle" % i for i in range(replica_count)]
        self.addresses = addresses_new(replica_count)
        self.replicas = []

    def start(self, binary, label, debug):
        self.replicas = [
            replica_start(binary, self.addresses, os.path.join(self.disk.mount, name),
                          os.path.join(self.directory, "%s-replica-%d.log" % (label, i)), debug)
            for i, name in enumerate(self.names)]

    def kill(self):
        kill_all(self.replicas)


class Layout:
    """Which prepares are on which disks right now?  Used by the controlled cuts."""

    def __init__(self, disk, names):
        self.disk, self.names = disk, names
        self.done = {name: set() for name in names}  # Completely persisted ops.

    @staticmethod
    def prepare_op(write):
        if WAL_PREPARES <= write.offset < WAL_PREPARES + SLOT_COUNT * SLOT_SIZE:
            return struct.unpack_from("<Q", write.data, 224)[0]
        return None

    @staticmethod
    def header_old(write, op):
        """Does the disk still have the header of the previous prepare in this slot?"""
        header = os.pread(write.fd, 256, WAL_HEADERS + op % SLOT_COUNT * 256)
        return struct.unpack_from("<Q", header, 224)[0] < op and header[252] != 0

    def matches(self, kind):
        """timed: is there an op that is complete on no disk, and that so many disks have
                  partly written, below a complete newer op, with the old header in place,
                  that the other replicas are fewer than a nack quorum?
           tail:  as above, but no disk has a newer op, and all old headers are in place."""
        partly = collections.defaultdict(dict)
        for write in self.disk.in_flight():
            op = self.prepare_op(write)
            if op and SECTOR <= write.persisted() < len(write.data):
                partly[op][write.name] = self.header_old(write, op)
        for op, disks in partly.items():
            if any(op in ops for ops in self.done.values()):
                continue
            newer = {name for name in self.names if max(self.done[name], default=0) > op}
            blocked = sum(old and name in newer for name, old in disks.items())
            if kind == "timed" and len(self.names) - blocked < QUORUM[len(self.names)]:
                return True
            if kind == "tail" and len(disks) >= 2 and not newer and all(
                    old for others in partly.values() for old in others.values()):
                return True
        return False

    def track(self, writes):
        for write in writes:
            if self.prepare_op(write):
                self.done[write.name].add(self.prepare_op(write))


def analyse(wals, options, result):
    table, quorum = votes(wals), QUORUM[options.replicas]
    result["predicted"], result["undecidable_op"] = predict(table, quorum)
    result["predicted_if_proof_is_nack"] = predict(table, quorum, proof_is_nack=True)[0]
    result["votes"] = {op: " ".join(row) for op, row in table.items()}
    result["damaged"] = [
        {"replica": i, "slot": slot, "op": op, "size": size,
         "header_op": headers[slot][1] if headers[slot][0] else "invalid"}
        for i, (headers, prepares, _) in enumerate(wals)
        for slot, (valid, op, size) in sorted(prepares.items()) if not valid]


def copy_images(source, target, names):
    os.makedirs(target)
    copies = [subprocess.Popen(["cp", "--sparse=always", os.path.join(source, name), target])
              for name in names]
    assert all(copy.wait(timeout=60) == 0 for copy in copies)


def observe(cluster, logs, clients, seconds, result, label):
    """Wait until the cluster serves requests again, or until the time is over."""
    start = time.monotonic()
    lookup = client_start(cluster.addresses, "lookup", os.path.join(logs, label + "-lookup.log"))

    def replies():
        logs_all = [os.path.join(logs, name) for name in clients] + [
            os.path.join(logs, label + "-lookup.log")]
        return [sum(1 for event in client_events(log)
                    if event.get("event") == "reply" and event["time"] > start)
                for log in logs_all]

    while time.monotonic() - start < seconds:
        time.sleep(0.5)
        counts = replies()
        if all(counts) or any(replica.poll() is not None for replica in cluster.replicas):
            break
    lookup.kill(), lookup.wait()
    counts = replies()
    result[label] = {
        "seconds": round(time.monotonic() - start, 1),
        "clients_with_a_reply": sum(1 for count in counts if count),
        "clients": len(counts),
        "replicas_running": sum(1 for r in cluster.replicas if r.poll() is None),
    }
    result[label]["outcome"] = (
        "recovers" if all(counts) else "stuck" if not any(counts) else "partly recovers")
    deadlocks = []
    for i in range(len(cluster.names)):
        with open(os.path.join(cluster.directory, "%s-replica-%d.log" % (label, i))) as log:
            deadlocks += [int(view) for view in re.findall(
                r"on_join_view: view=(\d+) quorum received, deadlocked", log.read())]
    result[label]["deadlocked_views"] = sorted(set(deadlocks))
    return result[label]["outcome"]


def trial(options):
    """One power loss.  Prints the result as one JSON line."""
    rng = random.Random(options.seed)
    names = ["0_%d.tigerbeetle" % i for i in range(options.replicas)]
    logs, work = options.logs, options.directory
    backing, mount = os.path.join(work, "disk"), os.path.join(work, "mount")
    os.makedirs(logs), os.makedirs(mount)
    copy_images(options.baseline, backing, names)
    disk = Disk(backing, mount)
    cluster = Cluster(logs, options.replicas, disk)
    clients, processes = [], []
    result = {"trial": options.seed, "cut": options.cut}
    try:
        cluster.start(options.tigerbeetle, "before", debug=False)
        for kind, count in ((options.load, options.batch_clients),
                            ("single", options.single_clients)):
            for i in range(count):
                clients.append("client-%s-%d.log" % (kind, i))
                processes.append(client_start(cluster.addresses, kind,
                                              os.path.join(logs, clients[-1])))
        deadline = time.monotonic() + 60
        while not all(any(event.get("event") == "reply" for event in
                          client_events(os.path.join(logs, name))) for name in clients):
            assert time.monotonic() < deadline, "the cluster did not start"
            time.sleep(0.05)

        # The power loss.
        cut_done, in_flight = threading.Event(), []

        def cut(advance):
            in_flight.extend(disk.cut_power(cluster.kill, advance))
            cut_done.set()

        delay = rng.uniform(1, 4)
        time.sleep(delay)
        if options.cut == "random":
            cut(advance=True)
        else:
            layout = Layout(disk, names)

            def on_persisted(writes):
                layout.track(writes)
                if layout.matches(options.cut):
                    disk.on_persisted = None
                    cut(advance=False)

            with disk.lock:
                disk.on_persisted = on_persisted
            if not cut_done.wait(30):
                result["error"] = "the wanted layout did not occur in 30 s"
                return result
        wait_all(cluster.replicas)
        result["load_seconds"] = round(delay, 3)
        result["wal_prepares_in_flight"] = [
            {"replica": names.index(name), "slot": (offset - WAL_PREPARES) // SLOT_SIZE,
             "size": size, "persisted": persisted}
            for name, offset, size, persisted in sorted(in_flight)
            if WAL_PREPARES <= offset < WAL_PREPARES + SLOT_COUNT * SLOT_SIZE]
        copy_images(backing, os.path.join(work, "after-cut"), names)

        # The power is back.  Everything runs from now on.  A new disk instance serves the same
        # bytes, so no request from before the power loss can reach them.
        disk.unmount()
        disk = cluster.disk = Disk(backing, mount)
        inspect, wals = [], [None] * len(names)
        for i, name in enumerate(names):
            path = os.path.join(work, "after-cut", name)
            inspect.append(threading.Thread(target=lambda i=i, path=path: wals.__setitem__(
                i, wal_read(options.tigerbeetle, path))))
            inspect[-1].start()
        cluster.start(options.tigerbeetle_after or options.tigerbeetle, "after", debug=True)
        outcome = observe(cluster, logs, clients, options.observe, result, "after")
        for thread in inspect:
            thread.join()
        analyse(wals, options, result)

        # A second restart, without any new fault.
        if outcome == "stuck" and options.restart_again:
            cluster.kill(), wait_all(cluster.replicas)
            cluster.start(options.tigerbeetle_after or options.tigerbeetle, "again", debug=True)
            observe(cluster, logs, clients, options.restart_again, result, "again")
        return result
    finally:
        cluster.kill(), kill_all(processes)
        wait_all(cluster.replicas + processes)
        disk.unmount()
        shutil.rmtree(backing)
        expected = result.get("after", {}).get("outcome") == "recovers" == result.get("predicted")
        if expected or not options.keep_images:
            shutil.rmtree(os.path.join(work, "after-cut"), ignore_errors=True)
        if expected:
            for name in os.listdir(logs):  # Several MiB each.
                if name.startswith("after-replica-"):
                    os.unlink(os.path.join(logs, name))


def replay(options):
    """Start a cluster on data files that a trial kept (--keep-images), with new clients."""
    names = ["0_%d.tigerbeetle" % i for i in range(options.replicas)]
    root = os.path.join(os.path.abspath(options.scratch), "replay-%d" % os.getpid())
    logs = os.path.abspath(options.logs)
    shutil.rmtree(logs, ignore_errors=True)
    os.makedirs(logs), os.makedirs(os.path.join(root, "mount"))
    copy_images(options.replay, os.path.join(root, "disk"), names)
    disk = Disk(os.path.join(root, "disk"), os.path.join(root, "mount"))
    cluster, clients, processes = Cluster(logs, options.replicas, disk), [], []
    result = {"images": options.replay, "binary": options.tigerbeetle}
    try:
        if options.start_first_with:
            cluster.start(options.start_first_with, "first", debug=True)
            time.sleep(15)
            cluster.kill(), wait_all(cluster.replicas)
        wals = [None] * len(names)
        threads = [threading.Thread(target=lambda i=i, name=name: wals.__setitem__(
            i, wal_read(options.inspect_with or options.tigerbeetle,
                        os.path.join(root, "disk", name)))) for i, name in enumerate(names)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        analyse(wals, options, result)
        cluster.start(options.tigerbeetle, "after", debug=True)
        for i in range(options.single_clients):
            clients.append("client-single-%d.log" % i)
            processes.append(client_start(cluster.addresses, "single",
                                          os.path.join(logs, clients[-1])))
        observe(cluster, logs, clients, options.observe, result, "after")
        with open(os.path.join(logs, "result.json"), "w") as file:
            json.dump(result, file, indent=1)
        report({"trial": "replay", **result})
    finally:
        cluster.kill(), kill_all(processes)
        wait_all(cluster.replicas + processes)
        disk.unmount()
        shutil.rmtree(root)


# --------------------------------------------------------------------------------------
# A batch of trials.
# --------------------------------------------------------------------------------------

def batch(options):
    binary = os.path.abspath(options.tigerbeetle)
    version = subprocess.run([binary, "version"], capture_output=True).stdout.decode().strip()
    print("%s; %d replicas; cut: %s; clients: %d with 1 MiB batches (%s), %d with single "
          "transfers" % (version, options.replicas, options.cut, options.batch_clients,
                         options.load, options.single_clients), flush=True)
    root = os.path.abspath(options.scratch)
    base = os.path.join(root, "baseline-%d" % options.replicas)
    baseline(binary, base, options.replicas)
    label = time.strftime("%H%M%S") + "-" + options.cut
    waiting = [options.seed + i for i in range(options.trials)]
    running, results = {}, []
    while waiting or running:
        while waiting and len(running) < options.parallel:
            seed = waiting.pop(0)
            work = os.path.join(root, "%s-%d" % (label, seed))
            logs = os.path.join(os.path.abspath(options.logs), "trial-%d" % seed)
            shutil.rmtree(logs, ignore_errors=True)
            command = [sys.executable, "-I", os.path.abspath(__file__), "--role", "trial",
                       "--tigerbeetle", binary, "--baseline", base, "--directory", work,
                       "--logs", logs, "--seed", str(seed), "--cut", options.cut,
                       "--replicas", str(options.replicas), "--observe", str(options.observe),
                       "--restart-again", str(options.restart_again), "--load", options.load,
                       "--batch-clients", str(options.batch_clients),
                       "--single-clients", str(options.single_clients)]
            if options.tigerbeetle_after:
                command += ["--tigerbeetle-after", os.path.abspath(options.tigerbeetle_after)]
            if options.keep_images:
                command += ["--keep-images"]
            running[seed] = (work, logs, subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, start_new_session=True))
        for seed, (work, logs, process) in list(running.items()):
            if process.poll() is None:
                continue
            output = process.stdout.read().decode()
            del running[seed]
            try:
                result = json.loads(output.splitlines()[-1])
            except (ValueError, IndexError):
                result = {"trial": seed, "error": output[-2000:]}
            if os.path.isdir(logs):
                with open(os.path.join(logs, "result.json"), "w") as file:
                    json.dump(result, file, indent=1)
            if not os.path.isdir(os.path.join(work, "after-cut")):
                shutil.rmtree(work, ignore_errors=True)
            results.append(result)
            report(result)
        time.sleep(0.2)
    finished = [r for r in results if "after" in r]
    stuck = [r for r in finished if r["after"]["outcome"] == "stuck"]
    proof = [r for r in stuck if r["predicted"] == "stuck"
             and r["predicted_if_proof_is_nack"] == "recovers"]
    print("SUMMARY cut=%s: %d of %d clusters are stuck.  In %d of them, enough replicas have the "
          "proof on the disk that the op was never acknowledged, but do not nack it.\n"
          "The observed outcome equals the outcome predicted from the disks in %d of %d trials.  "
          "Trials without a result: %d." % (
              options.cut, len(stuck), len(finished), len(proof),
              sum(r["predicted"] == r["after"]["outcome"] for r in finished), len(finished),
              len(results) - len(finished)), flush=True)


def report(result):
    if "after" not in result:
        return print("trial %s: no result: %s" % (result["trial"], result.get("error")),
                     flush=True)
    print("trial %s:" % result["trial"], end="")
    for op, row in result["votes"].items():
        print(" op %s [%s]" % (op, row), end="")
    if not result["votes"]:
        print(" no damaged prepare", end="")
    print("\n    predicted from the disks: %s" % result["predicted"], end="")
    if result["predicted"] == "stuck":
        print(" at op %s; if the replicas nacked the provable ops: %s" % (
            result["undecidable_op"], result["predicted_if_proof_is_nack"]), end="")
        for entry in result["damaged"]:
            if entry["op"] == result["undecidable_op"]:
                print("\n    replica %d slot %d: prepare %d is damaged; header in the slot: %s" % (
                    entry["replica"], entry["slot"], entry["op"], entry["header_op"]), end="")
    for label, name in (("after", "observed"), ("again", "after a second restart")):
        if label in result:
            run, views = result[label], result[label]["deadlocked_views"]
            print("\n    %s: %s (%s of %s clients got a reply within %.1f s; %d replicas running"
                  % (name, run["outcome"], run["clients_with_a_reply"], run["clients"],
                     run["seconds"], run["replicas_running"]), end="")
            if views:
                print('; "deadlocked" in %d views, %d to %d' % (
                    len(views), views[0], views[-1]), end="")
            print(")", end="")
    print(flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--tigerbeetle", help="binary under test")
    parser.add_argument("--tigerbeetle-after", help="binary to use after the power loss")
    parser.add_argument("--cut", choices=["random", "timed", "tail"], default="random")
    parser.add_argument("--trials", type=int, default=12)
    parser.add_argument("--parallel", type=int, default=6)
    parser.add_argument("--replicas", type=int, choices=[3, 6], default=3)
    parser.add_argument("--load", choices=["retry", "new"], default="retry",
                        help="batches repeat existing transfers (cheap for the CPU, so the "
                             "disk is the bottleneck) or create new ones")
    parser.add_argument("--batch-clients", type=int, default=5)
    parser.add_argument("--single-clients", type=int, default=12)
    parser.add_argument("--observe", type=int, default=65, help="seconds after the power loss")
    parser.add_argument("--restart-again", type=int, default=0,
                        help="restart a stuck cluster once more and observe it this long")
    parser.add_argument("--keep-images", action="store_true",
                        help="keep the data files of stuck trials as they were after the cut")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--logs", default="./logs")
    parser.add_argument("--scratch", default="/dev/shm/tigerbeetle-powerloss")
    parser.add_argument("--replay", metavar="DIRECTORY",
                        help="start --tigerbeetle on kept data files instead of a new trial")
    parser.add_argument("--start-first-with", metavar="BINARY",
                        help="with --replay: start this binary for 15 s first")
    parser.add_argument("--inspect-with", metavar="BINARY",
                        help="with --replay: binary for `inspect`, default --tigerbeetle")
    # Internal.
    parser.add_argument("--role", choices=["client", "trial"])
    parser.add_argument("--addresses")
    parser.add_argument("--kind")
    parser.add_argument("--seconds", type=int, default=3600)
    parser.add_argument("--baseline")
    parser.add_argument("--directory")
    options = parser.parse_args()
    if options.role == "client":
        return role_client(options.addresses, options.kind, options.seconds)
    if options.role == "trial":
        return print(json.dumps(trial(options)), flush=True)
    if options.replay:
        return replay(options)
    return batch(options)


if __name__ == "__main__":
    main()
