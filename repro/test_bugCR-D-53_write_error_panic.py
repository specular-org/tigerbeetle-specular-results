#!/usr/bin/env python3
"""One temporary write error stops a TigerBeetle replica (src/storage.zig:432, :449, :461).

An unmodified `tigerbeetle` binary runs in production mode on `faultfs`, a small pass-through FUSE
filesystem that fails exactly one write (EIO, ETIMEDOUT or "0 bytes written") and is healthy before
and after it. The client is TigerBeetle's own `repl`. Needs Linux, gcc and fusermount3; no root.

Usage: test_bugCR-D-53_write_error_panic.py [--binary PATH] [--workdir DIR] [--only REGEX]
Exit status: 0 if every trial behaved as described in the report, 1 otherwise.
"""
import argparse, errno, mmap, os, re, resource, shutil, signal, socket, struct, subprocess, sys, tempfile, time
from concurrent.futures import ThreadPoolExecutor

FAULTFS_C = r'''
// faultfs: a minimal pass-through FUSE filesystem that fails a chosen number of reads or writes of
// a TigerBeetle data file with a chosen result, and is otherwise healthy. Runs without privileges.
// Usage: faultfs <mountpoint> <backing dir> <control file>
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/fuse.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/uio.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define MAX_WRITE (1u << 20)
#define MAX_NODES 4096

// Shared with the test driver through a mapped file.
struct control {
    uint32_t armed;  // how many matching operations still have to fail
    uint32_t op;     // 0 = write, 1 = read
    int32_t result;  // negative errno, or 0 for "0 bytes written"
    uint32_t fired;  // how many faults were delivered
    uint64_t lo, hi; // eligible byte range of the data file
};

static struct control *ctl;
static int fuse_fd, dir_fd;
static char *names[MAX_NODES];
static unsigned names_count;
static uint64_t faulted_offset = UINT64_MAX;
static char data[MAX_WRITE];

static void logline(const char *format, ...) {
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    printf("%ld.%03ld ", (long)ts.tv_sec, ts.tv_nsec / 1000000);
    va_list args;
    va_start(args, format);
    vprintf(format, args);
    va_end(args);
    putchar('\n');
}

static void reply(uint64_t unique, int error, const void *body, size_t size) {
    struct fuse_out_header header = {.len = sizeof header + (error ? 0 : size), .error = error, .unique = unique};
    struct iovec iov[2] = {{&header, sizeof header}, {(void *)body, size}};
    if (writev(fuse_fd, iov, error || !size ? 1 : 2) < 0 && errno != ENOENT) logline("reply failed: %s", strerror(errno));
}

static uint64_t node_of(const char *name) {
    for (unsigned i = 0; i < names_count; i++) if (!strcmp(names[i], name)) return i + 2;
    if (names_count == MAX_NODES) exit(3);
    names[names_count] = strdup(name);
    return names_count++ + 2;
}

static int stat_node(uint64_t node, struct fuse_attr *a) {
    struct stat s;
    int rc = node == 1 ? fstat(dir_fd, &s) : fstatat(dir_fd, names[node - 2], &s, AT_SYMLINK_NOFOLLOW);
    if (rc) return -errno;
    *a = (struct fuse_attr){.ino = s.st_ino, .size = s.st_size, .blocks = s.st_blocks, .atime = s.st_atim.tv_sec,
        .mtime = s.st_mtim.tv_sec, .ctime = s.st_ctim.tv_sec, .atimensec = s.st_atim.tv_nsec, .mtimensec = s.st_mtim.tv_nsec,
        .ctimensec = s.st_ctim.tv_nsec, .mode = s.st_mode, .nlink = s.st_nlink, .uid = s.st_uid, .gid = s.st_gid, .blksize = 4096};
    return 0;
}

static void reply_entry(uint64_t unique, const char *name, const struct fuse_open_out *open_out) {
    struct { struct fuse_entry_out entry; struct fuse_open_out open; } out = {0};
    out.entry.nodeid = node_of(name);
    int rc = stat_node(out.entry.nodeid, &out.entry.attr);
    if (open_out) out.open = *open_out;
    reply(unique, rc, &out, open_out ? sizeof out : sizeof out.entry);
}

static int fault_due(uint64_t node, uint32_t op, uint64_t offset, uint64_t size) {
    if (!__atomic_load_n(&ctl->armed, __ATOMIC_ACQUIRE) || ctl->op != op) return 0;
    if (!strstr(names[node - 2], ".tigerbeetle") || offset >= ctl->hi || offset + size <= ctl->lo) return 0;
    ctl->armed--;
    ctl->fired++;
    faulted_offset = offset;
    logline("FAULT %s offset=%lu size=%lu -> %s", op ? "read" : "write", offset, size,
        ctl->result ? strerrorname_np(-ctl->result) : "0 bytes");
    return 1;
}

// Direct I/O and sync flags are dropped for the backing file: only process crashes are tested.
static int open_backing(const char *name, int flags, mode_t mode) {
    return openat(dir_fd, name, (flags & (O_ACCMODE | O_CREAT | O_EXCL | O_TRUNC)) | O_CLOEXEC, mode);
}

static void handle(const struct fuse_in_header *in, const void *arg) {
    const char *name = arg;
    switch (in->opcode) {
    case FUSE_INIT: {
        const struct fuse_init_in *init = arg;
        struct fuse_init_out out = {.major = 7, .minor = FUSE_KERNEL_MINOR_VERSION, .max_readahead = init->max_readahead,
            .flags = init->flags & (FUSE_ASYNC_READ | FUSE_BIG_WRITES | FUSE_MAX_PAGES), .max_background = 64,
            .congestion_threshold = 48, .max_write = MAX_WRITE, .time_gran = 1, .max_pages = MAX_WRITE / 4096};
        reply(in->unique, 0, &out, sizeof out);
        logline("mounted protocol=%u.%u", init->major, init->minor);
        return;
    }
    case FUSE_FORGET: case FUSE_BATCH_FORGET: case FUSE_INTERRUPT: return;
    case FUSE_DESTROY: reply(in->unique, 0, NULL, 0); return;
    case FUSE_LOOKUP: reply_entry(in->unique, name, NULL); return;
    case FUSE_GETATTR: {
        struct fuse_attr_out out = {0};
        int rc = stat_node(in->nodeid, &out.attr);
        reply(in->unique, rc, &out, sizeof out);
        return;
    }
    case FUSE_SETATTR: {
        const struct fuse_setattr_in *set = arg;
        struct fuse_attr_out out = {0};
        if (set->valid & FATTR_SIZE) {
            int fd = open_backing(names[in->nodeid - 2], O_RDWR, 0);
            if (fd < 0 || ftruncate(fd, set->size)) { reply(in->unique, -errno, NULL, 0); return; }
            close(fd);
        }
        if (set->valid & FATTR_MODE && fchmodat(dir_fd, names[in->nodeid - 2], set->mode & 07777, 0)) { reply(in->unique, -errno, NULL, 0); return; }
        int rc = stat_node(in->nodeid, &out.attr);
        reply(in->unique, rc, &out, sizeof out);
        return;
    }
    case FUSE_OPENDIR: { struct fuse_open_out out = {0}; reply(in->unique, 0, &out, sizeof out); return; }
    case FUSE_READDIR: reply(in->unique, 0, NULL, 0); return;
    case FUSE_OPEN: {
        // FOPEN_DIRECT_IO: hand the result of each read and write to the application unchanged.
        int fd = open_backing(names[in->nodeid - 2], ((const struct fuse_open_in *)arg)->flags, 0);
        struct fuse_open_out out = {.fh = fd, .open_flags = FOPEN_DIRECT_IO};
        reply(in->unique, fd < 0 ? -errno : 0, &out, sizeof out);
        return;
    }
    case FUSE_CREATE: {
        const struct fuse_create_in *create = arg;
        name = (const char *)(create + 1);
        int fd = open_backing(name, create->flags | O_CREAT, create->mode & 07777);
        if (fd < 0) { reply(in->unique, -errno, NULL, 0); return; }
        struct fuse_open_out out = {.fh = fd, .open_flags = FOPEN_DIRECT_IO};
        reply_entry(in->unique, name, &out);
        return;
    }
    case FUSE_READ: {
        const struct fuse_read_in *r = arg;
        if (fault_due(in->nodeid, 1, r->offset, r->size)) { reply(in->unique, ctl->result, NULL, 0); return; }
        ssize_t n = pread(r->fh, data, r->size, r->offset);
        reply(in->unique, n < 0 ? -errno : 0, data, n < 0 ? 0 : n);
        return;
    }
    case FUSE_WRITE: {
        const struct fuse_write_in *w = arg;
        struct fuse_write_out out = {0};
        if (fault_due(in->nodeid, 0, w->offset, w->size)) { reply(in->unique, ctl->result, &out, sizeof out); return; }
        ssize_t n = pwrite(w->fh, w + 1, w->size, w->offset);
        if (n > 0) out.size = n;
        if (w->offset == faulted_offset) logline("later write at the same offset=%lu size=%u -> %zd bytes", w->offset, w->size, n);
        reply(in->unique, n < 0 ? -errno : 0, &out, sizeof out);
        return;
    }
    case FUSE_FALLOCATE: {
        const struct fuse_fallocate_in *f = arg;
        reply(in->unique, fallocate(f->fh, f->mode, f->offset, f->length) ? -errno : 0, NULL, 0);
        return;
    }
    case FUSE_STATFS: {
        struct statvfs s;
        struct fuse_statfs_out out = {0};
        if (fstatvfs(dir_fd, &s)) { reply(in->unique, -errno, NULL, 0); return; }
        out.st = (struct fuse_kstatfs){.blocks = s.f_blocks, .bfree = s.f_bfree, .bavail = s.f_bavail, .files = s.f_files,
            .ffree = s.f_ffree, .bsize = s.f_bsize, .namelen = s.f_namemax, .frsize = s.f_frsize};
        reply(in->unique, 0, &out, sizeof out);
        return;
    }
    case FUSE_UNLINK: reply(in->unique, unlinkat(dir_fd, name, 0) ? -errno : 0, NULL, 0); return;
    case FUSE_RELEASE: close(((const struct fuse_release_in *)arg)->fh); reply(in->unique, 0, NULL, 0); return;
    case FUSE_FLUSH: case FUSE_FSYNC: case FUSE_FSYNCDIR: case FUSE_RELEASEDIR: case FUSE_ACCESS:
        reply(in->unique, 0, NULL, 0); return;
    default: reply(in->unique, -ENOSYS, NULL, 0); return;
    }
}

static int mount_fuse(const char *mountpoint) {
    int sockets[2];
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, sockets)) return -1;
    pid_t pid = fork();
    if (!pid) {
        char number[16];
        snprintf(number, sizeof number, "%d", sockets[0]);
        close(sockets[1]);
        setenv("_FUSE_COMMFD", number, 1);
        execlp("fusermount3", "fusermount3", "-o", "fsname=faultfs,subtype=faultfs,default_permissions", "--", mountpoint, NULL);
        _exit(127);
    }
    close(sockets[0]);
    char byte, buffer[CMSG_SPACE(sizeof(int))];
    struct iovec iov = {&byte, 1};
    struct msghdr message = {.msg_iov = &iov, .msg_iovlen = 1, .msg_control = buffer, .msg_controllen = sizeof buffer};
    ssize_t n = recvmsg(sockets[1], &message, 0);
    waitpid(pid, NULL, 0);
    struct cmsghdr *c = n > 0 ? CMSG_FIRSTHDR(&message) : NULL;
    int fd = -1;
    if (c) memcpy(&fd, CMSG_DATA(c), sizeof fd);
    return fd;
}

int main(int argc, char **argv) {
    if (argc != 4) return 2;
    setvbuf(stdout, NULL, _IOLBF, 0);
    dir_fd = open(argv[2], O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    int control_fd = open(argv[3], O_RDWR | O_CLOEXEC);
    ctl = mmap(NULL, sizeof *ctl, PROT_READ | PROT_WRITE, MAP_SHARED, control_fd, 0);
    if (dir_fd < 0 || control_fd < 0 || ctl == MAP_FAILED) { perror("setup"); return 1; }
    fuse_fd = mount_fuse(argv[1]);
    if (fuse_fd < 0) { fprintf(stderr, "mount failed\n"); return 1; }
    size_t size = MAX_WRITE + 65536;
    char *buffer = aligned_alloc(4096, size);
    for (;;) {
        ssize_t n = read(fuse_fd, buffer, size);
        if (n < 0 && (errno == EINTR || errno == EAGAIN || errno == ENOENT)) continue;
        if (n <= 0) break; // unmounted
        handle((struct fuse_in_header *)buffer, buffer + sizeof(struct fuse_in_header));
    }
    logline("unmounted");
    return 0;
}
'''

KiB, MiB, GiB = 1 << 10, 1 << 20, 1 << 30
# Data file layout as printed by `tigerbeetle inspect constants`.
ZONES = {
    "superblock": (0, 96 * KiB),
    "wal_headers": (96 * KiB, 352 * KiB),
    "wal_prepares": (352 * KiB, 352 * KiB + GiB),
    "client_replies": (352 * KiB + GiB, 352 * KiB + GiB + 64 * MiB),
    "grid": (512 * KiB + GiB + 64 * MiB, 1 << 62),
}
RESULTS = {"EIO": -errno.EIO, "ETIMEDOUT": -errno.ETIMEDOUT, "0 bytes": 0}
PANICS = {
    "EIO": "panic: latent sector error: no spare sectors to reallocate",
    "ETIMEDOUT": "panic: impossible write",
    "0 bytes": "panic: write operation returned 0 bytes written",
}
OUTAGE_SECONDS = 10.0  # how long a stopped replica and its blocked client are observed


def wait_until(condition, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return bool(condition())


def free_ports(count):
    sockets = [socket.socket() for _ in range(count)]
    for s in sockets:
        s.bind(("127.0.0.1", 0))
    ports = [s.getsockname()[1] for s in sockets]
    for s in sockets:
        s.close()
    return ports


class Replica:
    """A replica whose data file lives on its own faultfs mount."""

    def __init__(self, env, directory, index, addresses):
        self.env, self.directory, self.index = env, directory, index
        self.addresses, self.process, self.starts = addresses, None, 0
        self.mount = os.path.join(directory, f"mount{index}")
        self.backing = os.path.join(directory, f"backing{index}")
        os.makedirs(self.mount)
        os.makedirs(self.backing)
        control = os.path.join(directory, f"control{index}")
        with open(control, "wb") as f:
            f.write(bytes(4096))
        self.control_file = open(control, "r+b")
        self.control = mmap.mmap(self.control_file.fileno(), 4096)
        self.fs_log = os.path.join(directory, f"faultfs{index}.log")
        self.log = os.path.join(directory, f"replica{index}.log")
        self.fs = subprocess.Popen([env.faultfs, self.mount, self.backing, control], stdin=subprocess.DEVNULL,
                                   stdout=open(self.fs_log, "w"), stderr=subprocess.STDOUT)
        if not wait_until(lambda: os.path.ismount(self.mount), 10):
            raise RuntimeError("faultfs did not mount: " + open(self.fs_log).read())
        self.data_file = os.path.join(self.mount, f"0_{index}.tigerbeetle")

    def format(self, replica_count):
        subprocess.run([self.env.binary, "format", "--cluster=0", f"--replica={self.index}",
                        f"--replica-count={replica_count}", self.data_file], check=True, timeout=60,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def start(self):
        self.starts += 1
        self.process = subprocess.Popen(
            [self.env.binary, "start", f"--addresses={self.addresses}", "--cache-grid=256MiB", self.data_file],
            stdin=subprocess.DEVNULL, stdout=open(self.log, "a"), stderr=subprocess.STDOUT)
        ready = lambda: self.process.poll() is not None or open(self.log).read().count("listening on") >= self.starts
        if not wait_until(ready, 60) or self.process.poll() is not None:
            raise RuntimeError(f"replica {self.index} did not start: " + open(self.log).read()[-800:])

    def arm(self, op, zone, result):
        self.control[4:16] = struct.pack("<IiI", {"write": 0, "read": 1}[op], RESULTS[result], 0)
        self.control[16:32] = struct.pack("<QQ", *ZONES[zone])
        self.control[0:4] = struct.pack("<I", 1)  # exactly one operation fails

    def faults(self):
        return struct.unpack("<I", self.control[12:16])[0]

    def alive(self):
        return self.process is not None and self.process.poll() is None

    def close(self):
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        for _ in range(50):
            if subprocess.run(["fusermount3", "-u", self.mount], stderr=subprocess.DEVNULL).returncode == 0:
                break
            time.sleep(0.1)
        else:
            subprocess.run(["fusermount3", "-u", "-z", self.mount])
        self.fs.wait(timeout=10)
        shutil.rmtree(self.backing)  # the data file; logs are kept


class Client:
    """TigerBeetle's own clients: `repl` sends one request with 5 transfers of amount 1, `benchmark`
    sends `requests` requests with one transfer each. Both retry until the cluster answers."""

    def __init__(self, env, directory, addresses, first_id=1, requests=None):
        if requests:
            arguments = ["benchmark", f"--addresses={addresses}", "--account-count=100", f"--transfer-count={requests}",
                         "--transfer-batch-count=1", "--query-count=0", "--clients=4"]
        else:
            arguments = ["repl", "--cluster=0", f"--addresses={addresses}", "--command=create_transfers " + ", ".join(
                f"id={first_id + i} debit_account_id=1 credit_account_id=2 amount=1 ledger=1 code=1" for i in range(5))]
        self.log = os.path.join(directory, f"client-{first_id}.log")
        self.started, self.seconds = time.monotonic(), None
        self.process = subprocess.Popen([env.binary, *arguments], stdin=subprocess.DEVNULL, stdout=open(self.log, "w"),
                                        stderr=subprocess.STDOUT)

    def done(self):
        if self.seconds is None and self.process.poll() is not None:
            self.seconds = time.monotonic() - self.started
        return self.seconds is not None and self.process.returncode == 0


def repl(env, addresses, statement):
    return subprocess.run([env.binary, "repl", "--cluster=0", f"--addresses={addresses}", f"--command={statement}"],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          timeout=30).stdout


def create_accounts(env, addresses):
    out = repl(env, addresses, "create_accounts id=1 ledger=1 code=1, id=2 ledger=1 code=1")
    assert out.count("CreateAccountStatus.created") == 2, out


def debits_posted(env, addresses):
    return int(re.search(r'"debits_posted": "(\d+)"', repl(env, addresses, "lookup_accounts id=1")).group(1))


def panic_lines(log):
    keep = re.compile(r"unexpected errno|impossible write|panic:|storage\.zig:\d+:\d+")
    return [line.strip()[:200] for line in open(log, errors="replace") if keep.search(line)]


def single(env, directory, zone, result, requests=None):
    """One replica, one failed write. Is the client served without outside help?"""
    addresses = f"127.0.0.1:{free_ports(1)[0]}"
    replica = Replica(env, directory, 0, addresses)
    client = None
    try:
        replica.format(1)
        replica.start()
        if not requests:
            create_accounts(env, addresses)
        if result:
            replica.arm("write", zone, result)
        client = Client(env, directory, addresses, requests=requests)
        row = {}
        if result:
            wait_until(lambda: not replica.alive(), 40)
            stopped = time.monotonic()
            time.sleep(OUTAGE_SECONDS)
        else:
            wait_until(client.done, 40)
            time.sleep(1)
        row.update(exit=replica.process.poll(), served=client.done(), client=client.seconds, panic=panic_lines(replica.log))
        if result and not replica.alive():
            row["down"] = time.monotonic() - stopped
            restarted = time.monotonic()
            replica.start()  # no repair of any kind: same file, same filesystem
            row["recovered"] = wait_until(client.done, 40)
            row["recovery"] = time.monotonic() - restarted
        row["faults"] = replica.faults()
        # `benchmark` checks its own results; for `repl` the exact balance is checked.
        row["balance"], row["expected"] = (None, None) if requests else (debits_posted(env, addresses), 5)
        row["fs"] = [l.strip() for l in open(replica.fs_log) if "FAULT" in l or "later write" in l][:2]
        correct = row["balance"] == row["expected"]
        if result:
            row["ok"] = (row["faults"] == 1 and row["exit"] == -signal.SIGABRT and not row["served"] and correct and
                         any(PANICS[result] in l for l in row["panic"]) and row["recovered"])
        else:
            row["ok"] = row["exit"] is None and row["served"] and correct
        return row
    finally:
        if client:
            client.process.kill()
        replica.close()


def read_contrast(env, directory):
    """The same temporary EIO on a read: storage.zig handles it and the replica keeps running."""
    addresses = f"127.0.0.1:{free_ports(1)[0]}"
    replica = Replica(env, directory, 0, addresses)
    try:
        replica.format(1)
        replica.start()
        create_accounts(env, addresses)
        replica.process.terminate()
        replica.process.wait()
        replica.arm("read", "wal_prepares", "EIO")
        replica.start()
        client = Client(env, directory, addresses)
        served = wait_until(client.done, 30)
        lines = [l.strip()[:160] for l in open(replica.log) if "latent sector error" in l]
        row = {"faults": replica.faults(), "exit": replica.process.poll(), "served": served, "client": client.seconds,
               "panic": lines, "balance": debits_posted(env, addresses), "expected": 5}
        row["ok"] = row["faults"] == 1 and row["exit"] is None and served and row["balance"] == 5 and bool(lines)
        return row
    finally:
        replica.close()


def supervised(env, directory):
    """One replica that a supervisor restarts 100 ms after each exit (systemd's default RestartSec)."""
    addresses = f"127.0.0.1:{free_ports(1)[0]}"
    replica = Replica(env, directory, 0, addresses)
    try:
        replica.format(1)
        replica.start()
        create_accounts(env, addresses)
        replica.arm("write", "wal_prepares", "EIO")
        client = Client(env, directory, addresses)
        wait_until(lambda: not replica.alive(), 30)
        first_exit = replica.process.poll()
        time.sleep(0.1)
        replica.start()
        served = wait_until(client.done, 60)
        row = {"faults": replica.faults(), "exit": first_exit, "served": served, "client": client.seconds,
               "panic": panic_lines(replica.log), "balance": debits_posted(env, addresses), "expected": 5}
        row["ok"] = row["faults"] == 1 and first_exit == -signal.SIGABRT and served and row["balance"] == 5
        return row
    finally:
        replica.close()


class SystemdReplica(Replica):
    """Run by the user's systemd with the restart settings of docs/operating/deploying/systemd.md:
    Type=exec and no Restart=. The recipe's sandboxing options need root and are left out."""

    unit = f"tb-write-error-{os.getpid()}.service"

    def start(self):
        subprocess.run(["systemd-run", "--user", "--quiet", f"--unit={self.unit}", "--property=Type=exec",
                        "--property=LimitCORE=0", "--property=LimitMEMLOCK=infinity", f"--property=StandardOutput=append:{self.log}",
                        f"--property=StandardError=append:{self.log}", self.env.binary, "start",
                        f"--addresses={self.addresses}", "--cache-grid=256MiB", self.data_file], check=True, timeout=30)
        if not wait_until(lambda: "listening on" in open(self.log).read(), 60):
            raise RuntimeError("the unit did not start: " + open(self.log).read()[-800:])

    def state(self):
        out = subprocess.run(["systemctl", "--user", "show", self.unit, "-p", "ActiveState,Result,NRestarts,Restart"],
                             capture_output=True, text=True, timeout=30).stdout
        return dict(line.split("=", 1) for line in out.split())

    def alive(self):
        return self.state().get("ActiveState") == "active"

    def close(self):
        for verb in ("stop", "reset-failed"):
            subprocess.run(["systemctl", "--user", verb, self.unit], stderr=subprocess.DEVNULL, timeout=60)
        super().close()


def systemd_recipe(env, directory):
    """One replica under systemd, configured to restart exactly as the documented unit is."""
    addresses = f"127.0.0.1:{free_ports(1)[0]}"
    replica = SystemdReplica(env, directory, 0, addresses)
    client = None
    try:
        Replica.format(replica, 1)
        replica.start()
        create_accounts(env, addresses)
        replica.arm("write", "wal_prepares", "EIO")
        client = Client(env, directory, addresses)
        wait_until(lambda: not replica.alive(), 30)
        time.sleep(OUTAGE_SECONDS)
        state = replica.state()
        row = {"faults": replica.faults(), "state": state, "served": client.done(), "panic": panic_lines(replica.log)}
        row["ok"] = row["faults"] == 1 and state["ActiveState"] == "failed" and state["NRestarts"] == "0" and not row["served"]
        return row
    finally:
        if client:
            client.process.kill()
        replica.process = None
        replica.close()


def cluster(env, directory):
    """Three replicas: one failed write on one backup, later one failed write on the other backup."""
    addresses = ",".join(f"127.0.0.1:{p}" for p in free_ports(3))
    replicas = [Replica(env, directory, i, addresses) for i in range(3)]
    second = None
    try:
        for r in replicas:
            r.format(3)
        for r in replicas:
            r.start()
        create_accounts(env, addresses)
        baseline = Client(env, directory, addresses)
        assert wait_until(baseline.done, 30)
        row = {"baseline_client": baseline.seconds}
        replicas[1].arm("write", "wal_prepares", "EIO")
        first = Client(env, directory, addresses, first_id=6)
        row["one_down_served"] = wait_until(first.done, 30)
        row["one_down_client"] = first.seconds
        wait_until(lambda: not replicas[1].alive(), 10)
        row["exit1"] = replicas[1].process.poll()
        replicas[2].arm("write", "wal_prepares", "EIO")
        second = Client(env, directory, addresses, first_id=11)
        wait_until(lambda: not replicas[2].alive(), 30)
        time.sleep(OUTAGE_SECONDS)
        row["exit2"] = replicas[2].process.poll()
        row["primary_alive"] = replicas[0].alive()
        row["two_down_served"] = second.done()
        replicas[1].start()
        replicas[2].start()
        row["recovered"] = wait_until(second.done, 40)
        row["faults"] = [r.faults() for r in replicas]
        row["balance"], row["expected"] = debits_posted(env, addresses), 15
        row["ok"] = (row["one_down_served"] and row["exit1"] == row["exit2"] == -signal.SIGABRT and
                     row["primary_alive"] and not row["two_down_served"] and row["recovered"] and
                     row["faults"] == [0, 1, 1] and row["balance"] == 15)
        return row
    finally:
        if second:
            second.process.kill()
        for r in replicas:
            r.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", default="/mnt/run/tigerbeetle/tigerbeetle")
    parser.add_argument("--workdir")
    parser.add_argument("--only", default="")
    env = parser.parse_args()
    env.workdir = os.path.abspath(env.workdir or tempfile.mkdtemp(prefix="tb-write-error-"))
    os.makedirs(env.workdir, exist_ok=True)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    env.faultfs = os.path.join(env.workdir, "faultfs")
    with open(env.faultfs + ".c", "w") as f:
        f.write(FAULTFS_C)
    subprocess.run(["gcc", "-O2", "-Wall", "-Wextra", "-o", env.faultfs, env.faultfs + ".c"], check=True)
    version = subprocess.run([env.binary, "version"], capture_output=True, text=True).stdout.strip()
    print(f"binary: {env.binary}: {version}\nlogs:   {env.workdir}\n")

    trials = [("control", "no fault, one request", single, (None, None)),
              ("control", "no fault, 1000 requests, past a checkpoint", single, (None, None, 1000))]
    for result in RESULTS:
        trials += [("fault", f"{result} on one wal_prepares write #{n + 1}", single, ("wal_prepares", result)) for n in range(3)]
    trials += [("fault", "EIO on one wal_headers write", single, ("wal_headers", "EIO")),
               ("fault", "EIO on one client_replies write", single, ("client_replies", "EIO")),
               ("fault", "EIO on one grid write", single, ("grid", "EIO", 1000)),
               ("fault", "EIO on one superblock write", single, ("superblock", "EIO", 1000)),
               ("contrast", "EIO on one READ at startup", read_contrast, ()),
               ("mask", "EIO on one write, supervisor restarts the replica", supervised, ()),
               ("mask", "3 replicas, EIO on one write of each backup in turn", cluster, ())]
    if subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True).returncode == 0:
        trials += [("recipe", "EIO on one write, documented systemd restart settings", systemd_recipe, ())]
    trials = [t for t in trials if re.search(env.only, t[0] + ": " + t[1])]

    def run(numbered):
        number, (kind, title, function, arguments) = numbered
        directory = os.path.join(env.workdir, f"{number:02}-" + re.sub(r"[^A-Za-z0-9]+", "-", title).strip("-"))
        shutil.rmtree(directory, ignore_errors=True)
        os.makedirs(directory)
        try:
            return function(env, directory, *arguments)
        except Exception as error:
            return {"ok": False, "error": repr(error)}

    with ThreadPoolExecutor(len(trials)) as pool:
        rows = list(pool.map(run, enumerate(trials)))

    for (kind, title, function, _), row in zip(trials, rows):
        print(f"[{'as described' if row['ok'] else 'UNEXPECTED'}] {kind}: {title}")
        if "error" in row:
            print("    " + row["error"])
        elif function is systemd_recipe:
            print(f"    failed operations={row['faults']}, unit state after {OUTAGE_SECONDS:.0f}s: "
                  + " ".join(f"{k}={v}" for k, v in row["state"].items()) + f", client served={row['served']}")
            for line in row["panic"][:6]:
                print("    | " + line)
        elif function is cluster:
            print(f"    before any fault: client served in {row['baseline_client']:.2f}s")
            print(f"    after 1 fault:  backup 1 exit={row['exit1']}, client served={row['one_down_served']} in {row['one_down_client']:.2f}s")
            print(f"    after 2 faults: backup 2 exit={row['exit2']}, primary alive={row['primary_alive']}, "
                  f"client served={row['two_down_served']} after {OUTAGE_SECONDS:.0f}s, after restarts={row['recovered']}")
            print(f"    debits_posted={row['balance']} (expected {row['expected']})")
        else:
            print(f"    failed operations={row['faults']}, replica exit={row['exit']}, client served={row['served']}"
                  + (f" in {row['client']:.2f}s" if row.get("client") else "")
                  + (f" ({row['down']:.0f}s without a restart); after a restart={row['recovered']} in {row['recovery']:.2f}s" if "down" in row else "")
                  + (f"; debits_posted={row['balance']} (expected {row['expected']})" if row["expected"] else ""))
            for line in row.get("fs", []) + row["panic"][:6]:
                print("    | " + line)
    faults = [r["ok"] for t, r in zip(trials, rows) if t[0] == "fault"]
    print(f"\none failed write stopped the replica and blocked its client: {sum(faults)}/{len(faults)} trials")
    print(f"all scenarios as described: {all(r['ok'] for r in rows)}")
    return 0 if all(r["ok"] for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
