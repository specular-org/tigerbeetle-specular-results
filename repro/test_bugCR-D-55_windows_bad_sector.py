#!/usr/bin/env python3
"""Windows: one unreadable data-file sector stops a replica instead of being repaired.

Runs the real tigerbeetle.exe (unmodified source, commit aea893f02983) under Wine. The data files sit
on a small FUSE filesystem that fails reads of ONE chosen 4 KiB sector, as a drive with a latent
sector error does. Overwriting the sector heals it, as a drive does when it remaps a sector.
Controls: the same Windows cluster without the bad sector, and the Linux binary on byte-identical data
files with the same bad sector.

Topology: 3 replicas, replica 1 stopped, replica 0 healthy, replica 2 has the bad sector. The cluster
can commit only while replica 2 runs.

Usage:  test_bugCR-D-55_windows_bad_sector.py [--work DIR] [--only NAME[,NAME...]]
Needs:  Linux x86_64, gcc, fusermount3, git, curl, dpkg-deb, a TigerBeetle checkout with Zig 0.16.0.
        No root. Everything is built or downloaded (SHA-256 pinned) into --work and reused.
Exit:   0 if the bug reproduced and every control behaved, 1 otherwise.
"""
import argparse, concurrent.futures as cf, json, os, re, shutil, signal, socket, subprocess, sys, threading, time
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent
COMMIT = "aea893f0298328321d57015d84717082358c2d2d"
WINE = "https://dl.winehq.org/wine-builds/ubuntu/pool/main/w/wine/"
WINE_DEBS = {
    "wine-devel-amd64_12.0~rc3~jammy-1_amd64.deb": "6eea263850ddc8af672917119ae50d62da7268f25de148bb4fd013ee38b5b581",
    "wine-devel_12.0~rc3~jammy-1_amd64.deb": "ff263f5ab91ce0dae00f1ca410b2172b9e5a2c8d0ce793b724596e78e225a43d",
}
# Data-file layout printed by `tigerbeetle inspect constants`.
SECTOR, MiB = 4096, 1 << 20
WAL_HEADERS, WAL_PREPARES, GRID, BLOCK = 96 * 1024, (96 + 256) * 1024, 1141374976, 512 * 1024
EIO, ENODATA = 5, 61
NO_REPLY_S = 20  # client limit; with replica 1 down, the first reply after a restart takes up to ~8 s (view change)

FIX_OLD = """            .HANDLE_EOF => return 0,
            else => |err| return os.windows.unexpectedError(err),
"""
FIX_NEW = """            .HANDLE_EOF => return 0,
            // The device could not transfer some sectors (an internal CRC or hardware failure).
            // Linux and Darwin report this as EIO; Storage repairs it like a checksum failure.
            .CRC, .SECTOR_NOT_FOUND, .IO_DEVICE => error.InputOutput,
            else => |err| return os.windows.unexpectedError(err),
"""

BADSECTOR_FS_C = r'''// badsector_fs: unprivileged FUSE passthrough of one flat directory with injectable latent sector
// errors. It speaks the raw /dev/fuse protocol (linux/fuse.h), so it needs no libfuse headers.
//
//   badsector_fs <backing_dir> <mountpoint> <bad_sector_list> <event_log>
//
// <bad_sector_list> holds lines "<file name> <byte offset> <byte length> <errno>" and is re-read when
// it changes. BADSECTOR_TRACE=1 also logs successful reads. Semantics follow a real drive (and the kernel's dm-dust target):
//   READ  overlapping a bad range  -> fails with that errno (EIO = 5).
//   WRITE covering a bad range     -> succeeds and clears it (the drive remaps to a spare sector).
#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/fuse.h>
#include <pthread.h>
#include <stdarg.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/uio.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define MAX_IO (1u << 20)
#define BUF_SIZE (MAX_IO + 65536)
#define MAX_NODES 4096
#define MAX_BAD 1024

static int dev_fd, back_fd, trace;
static const char *bad_path, *log_path;
static pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;
static char *nodes[MAX_NODES];
static struct bad { char name[256]; uint64_t off, len; int err; } bads[MAX_BAD];
static int nbad;
static struct timespec bad_mtime;

static void event(const char *fmt, ...) {
    char line[512]; struct timespec ts; clock_gettime(CLOCK_REALTIME, &ts);
    struct tm tm; gmtime_r(&ts.tv_sec, &tm);
    int n = strftime(line, sizeof line, "%H:%M:%S", &tm);
    n += snprintf(line + n, sizeof line - n, ".%03ldZ ", ts.tv_nsec / 1000000);
    va_list ap; va_start(ap, fmt); n += vsnprintf(line + n, sizeof line - n, fmt, ap); va_end(ap);
    int fd = open(log_path, O_WRONLY | O_CREAT | O_APPEND, 0644);
    if (fd >= 0) { if (write(fd, line, n) < 0) {} close(fd); }
}
static void bad_load(void) { // mu held
    struct stat st;
    if (stat(bad_path, &st) != 0) { nbad = 0; bad_mtime = (struct timespec){0}; return; }
    if (st.st_mtim.tv_sec == bad_mtime.tv_sec && st.st_mtim.tv_nsec == bad_mtime.tv_nsec) return;
    bad_mtime = st.st_mtim; nbad = 0;
    FILE *f = fopen(bad_path, "r"); if (!f) return;
    while (nbad < MAX_BAD && fscanf(f, "%255s %lu %lu %d", bads[nbad].name, &bads[nbad].off, &bads[nbad].len, &bads[nbad].err) == 4) nbad++;
    fclose(f);
}
static void bad_store(void) { // mu held
    char tmp[4096]; snprintf(tmp, sizeof tmp, "%s.tmp", bad_path);
    FILE *f = fopen(tmp, "w"); if (!f) return;
    for (int i = 0; i < nbad; i++) fprintf(f, "%s %lu %lu %d\n", bads[i].name, bads[i].off, bads[i].len, bads[i].err);
    fclose(f); rename(tmp, bad_path);
    struct stat st; if (stat(bad_path, &st) == 0) bad_mtime = st.st_mtim;
}
static uint64_t node_of(const char *name) { // mu held
    for (int i = 0; i < MAX_NODES; i++) if (nodes[i] && !strcmp(nodes[i], name)) return i + 2;
    for (int i = 0; i < MAX_NODES; i++) if (!nodes[i]) { nodes[i] = strdup(name); return i + 2; }
    return 0;
}
static const char *name_of(uint64_t id) {
    return id >= 2 && id < MAX_NODES + 2 && nodes[id - 2] ? nodes[id - 2] : NULL;
}
static void fill(struct fuse_attr *a, const struct stat *s, uint64_t id) {
    memset(a, 0, sizeof *a);
    a->ino = id; a->size = s->st_size; a->blocks = s->st_blocks; a->mode = s->st_mode;
    a->atime = s->st_atim.tv_sec; a->mtime = s->st_mtim.tv_sec; a->ctime = s->st_ctim.tv_sec;
    a->nlink = s->st_nlink; a->uid = s->st_uid; a->gid = s->st_gid; a->blksize = 4096;
}
static void reply(uint64_t uniq, int err, const void *d, size_t n) {
    struct fuse_out_header h = { .len = sizeof h + (err ? 0 : n), .error = -err, .unique = uniq };
    struct iovec v[2] = { { &h, sizeof h }, { (void *)d, n } };
    if (writev(dev_fd, v, err || !n ? 1 : 2) < 0 && errno != ENOENT) event("reply failed: %s\n", strerror(errno));
}
static int entry(const char *name, struct fuse_entry_out *e) {
    struct stat s; memset(e, 0, sizeof *e);
    if (fstatat(back_fd, name, &s, AT_SYMLINK_NOFOLLOW)) return errno;
    pthread_mutex_lock(&mu); e->nodeid = node_of(name); pthread_mutex_unlock(&mu);
    if (!e->nodeid) return ENFILE;
    fill(&e->attr, &s, e->nodeid); return 0;
}
static int attr_of(uint64_t id, struct fuse_attr_out *o) {
    struct stat s; memset(o, 0, sizeof *o);
    if (id == FUSE_ROOT_ID) { if (fstat(back_fd, &s)) return errno; }
    else { const char *n = name_of(id); if (!n) return ESTALE; if (fstatat(back_fd, n, &s, AT_SYMLINK_NOFOLLOW)) return errno; }
    fill(&o->attr, &s, id); return 0;
}
static void do_readdir(uint64_t uniq, const struct fuse_read_in *r) {
    char out[65536]; size_t n = 0; uint64_t i = 0;
    int fd = openat(back_fd, ".", O_RDONLY | O_DIRECTORY); DIR *d = fd >= 0 ? fdopendir(fd) : NULL;
    if (!d) { reply(uniq, EIO, NULL, 0); return; }
    size_t max = r->size < sizeof out ? r->size : sizeof out;
    for (struct dirent *e; (e = readdir(d));) {
        if (i++ < r->offset) continue;
        size_t nl = strlen(e->d_name), sz = FUSE_DIRENT_ALIGN(FUSE_NAME_OFFSET + nl);
        if (n + sz > max) break;
        struct fuse_dirent *f = (void *)(out + n); memset(f, 0, sz);
        f->ino = e->d_ino; f->off = i; f->namelen = nl; f->type = e->d_type; memcpy(f->name, e->d_name, nl); n += sz;
    }
    closedir(d); reply(uniq, 0, out, n);
}
static void handle(char *b, char *data) {
    struct fuse_in_header *h = (void *)b; void *in = b + sizeof *h; uint64_t u = h->unique;
    switch (h->opcode) {
    case FUSE_INIT: {
        struct fuse_init_in *i = in; struct fuse_init_out o = {0};
        o.major = 7; o.minor = i->minor < FUSE_KERNEL_MINOR_VERSION ? i->minor : FUSE_KERNEL_MINOR_VERSION;
        o.flags = i->flags & (FUSE_ASYNC_READ | FUSE_BIG_WRITES | FUSE_ASYNC_DIO | FUSE_MAX_PAGES);
        o.max_background = 128; o.congestion_threshold = 96; o.max_write = MAX_IO; o.time_gran = 1; o.max_pages = MAX_IO / 4096;
        reply(u, 0, &o, sizeof o); break; }
    case FUSE_LOOKUP: { struct fuse_entry_out e; int r = entry(in, &e); reply(u, r, &e, sizeof e); break; }
    case FUSE_GETATTR: { struct fuse_attr_out o; int r = attr_of(h->nodeid, &o); reply(u, r, &o, sizeof o); break; }
    case FUSE_SETATTR: {
        struct fuse_setattr_in *s = in; struct fuse_attr_out o; const char *n = name_of(h->nodeid); int r = 0;
        if (n && (s->valid & FATTR_SIZE)) { int fd = openat(back_fd, n, O_WRONLY); if (fd < 0 || ftruncate(fd, s->size)) r = errno; if (fd >= 0) close(fd); }
        if (n && !r && (s->valid & FATTR_MODE)) { if (fchmodat(back_fd, n, s->mode & 07777, 0)) r = errno; }
        if (!r) r = attr_of(h->nodeid, &o);
        reply(u, r, &o, sizeof o); break; }
    case FUSE_OPEN: {
        struct fuse_open_in *o = in; const char *n = name_of(h->nodeid); struct fuse_open_out r = {0};
        int fd = n ? openat(back_fd, n, (o->flags & O_ACCMODE) | O_CLOEXEC) : -1;
        r.fh = fd; r.open_flags = FOPEN_DIRECT_IO; reply(u, fd < 0 ? errno : 0, &r, sizeof r); break; }
    case FUSE_CREATE: {
        struct fuse_create_in *c = in; char *n = (char *)in + sizeof *c;
        struct { struct fuse_entry_out e; struct fuse_open_out o; } r; memset(&r, 0, sizeof r);
        int fd = openat(back_fd, n, (c->flags & (O_ACCMODE | O_EXCL | O_TRUNC)) | O_CREAT | O_CLOEXEC, c->mode & 07777);
        int err = fd < 0 ? errno : entry(n, &r.e);
        r.o.fh = fd; r.o.open_flags = FOPEN_DIRECT_IO; reply(u, err, &r, sizeof r); break; }
    case FUSE_READ: {
        struct fuse_read_in *r = in; const char *n = name_of(h->nodeid); int hit = 0; uint64_t at = 0;
        pthread_mutex_lock(&mu); bad_load();
        for (int i = 0; n && i < nbad && !hit; i++)
            if (!strcmp(bads[i].name, n) && r->offset < bads[i].off + bads[i].len && bads[i].off < r->offset + r->size) { hit = bads[i].err; at = bads[i].off; }
        pthread_mutex_unlock(&mu);
        if (hit) { event("FAIL  read  file=%s offset=%lu size=%u errno=%d (bad sector at %lu)\n", n, (unsigned long)r->offset, r->size, hit, (unsigned long)at); reply(u, hit, NULL, 0); break; }
        if (trace && n) event("READ  read  file=%s offset=%lu size=%u\n", n, (unsigned long)r->offset, r->size);
        ssize_t got = pread(r->fh, data, r->size < MAX_IO ? r->size : MAX_IO, r->offset);
        reply(u, got < 0 ? errno : 0, data, got < 0 ? 0 : got); break; }
    case FUSE_WRITE: {
        struct fuse_write_in *w = in; const char *n = name_of(h->nodeid); struct fuse_write_out o = {0};
        ssize_t put = pwrite(w->fh, (char *)in + sizeof *w, w->size, w->offset);
        if (put < 0) { reply(u, errno, NULL, 0); break; }
        pthread_mutex_lock(&mu); bad_load(); int changed = 0;
        for (int i = 0; n && i < nbad; i++)
            if (!strcmp(bads[i].name, n) && w->offset <= bads[i].off && bads[i].off + bads[i].len <= w->offset + put) {
                event("HEAL  write file=%s offset=%lu size=%zd (bad sector at %lu remapped)\n", n, (unsigned long)w->offset, put, (unsigned long)bads[i].off);
                bads[i--] = bads[--nbad]; changed = 1; }
        if (changed) bad_store();
        pthread_mutex_unlock(&mu);
        o.size = put; reply(u, 0, &o, sizeof o); break; }
    case FUSE_FALLOCATE: {
        struct fuse_fallocate_in *f = in; int r = fallocate(f->fh, f->mode, f->offset, f->length) ? errno : 0; reply(u, r, NULL, 0); break; }
    case FUSE_UNLINK: reply(u, unlinkat(back_fd, in, 0) ? errno : 0, NULL, 0); break;
    case FUSE_RELEASE: close(((struct fuse_release_in *)in)->fh); reply(u, 0, NULL, 0); break;
    case FUSE_OPENDIR: { struct fuse_open_out o = {0}; reply(u, 0, &o, sizeof o); break; }
    case FUSE_READDIR: do_readdir(u, in); break;
    case FUSE_STATFS: {
        struct statvfs s; struct fuse_statfs_out o = {0}; int r = fstatvfs(back_fd, &s) ? errno : 0;
        o.st.blocks = s.f_blocks; o.st.bfree = s.f_bfree; o.st.bavail = s.f_bavail; o.st.files = s.f_files; o.st.ffree = s.f_ffree;
        o.st.bsize = s.f_bsize; o.st.namelen = 255; o.st.frsize = s.f_frsize; reply(u, r, &o, sizeof o); break; }
    case FUSE_FSYNC: case FUSE_FSYNCDIR: case FUSE_FLUSH: case FUSE_RELEASEDIR: reply(u, 0, NULL, 0); break;
    case FUSE_FORGET: case FUSE_BATCH_FORGET: case FUSE_INTERRUPT: break;
    case FUSE_DESTROY: reply(u, 0, NULL, 0); exit(0);
    default: reply(u, ENOSYS, NULL, 0);
    }
}
static void *worker(void *arg) {
    (void)arg; char *b, *d;
    if (posix_memalign((void **)&b, 4096, BUF_SIZE) || posix_memalign((void **)&d, 4096, MAX_IO)) abort();
    for (;;) {
        ssize_t n = read(dev_fd, b, BUF_SIZE);
        if (n < 0) { if (errno == EINTR || errno == ENOENT || errno == EAGAIN) continue; exit(0); } // ENODEV: unmounted
        if (n < BUF_SIZE) b[n] = 0;
        handle(b, d);
    }
}
static int mount_fuse(const char *mnt) {
    int sv[2]; if (socketpair(AF_UNIX, SOCK_STREAM, 0, sv)) return -1;
    pid_t pid = fork();
    if (!pid) {
        char e[16]; snprintf(e, sizeof e, "%d", sv[0]); setenv("_FUSE_COMMFD", e, 1); close(sv[1]);
        execlp("fusermount3", "fusermount3", "-o", "rw,nosuid,nodev,default_permissions,fsname=badsector,subtype=badsector", "--", mnt, NULL); _exit(127);
    }
    close(sv[0]); int st;
    char c, ctl[CMSG_SPACE(sizeof(int))]; struct iovec v = { &c, 1 };
    struct msghdr m = { .msg_iov = &v, .msg_iovlen = 1, .msg_control = ctl, .msg_controllen = sizeof ctl };
    ssize_t r = recvmsg(sv[1], &m, 0); waitpid(pid, &st, 0);
    struct cmsghdr *cm = r > 0 ? CMSG_FIRSTHDR(&m) : NULL;
    return cm ? *(int *)CMSG_DATA(cm) : -1;
}
int main(int argc, char **argv) {
    if (argc != 5) { fprintf(stderr, "usage: %s backing_dir mountpoint bad_sector_list event_log\n", argv[0]); return 2; }
    bad_path = argv[3]; log_path = argv[4]; trace = getenv("BADSECTOR_TRACE") != NULL;
    if ((back_fd = open(argv[1], O_RDONLY | O_DIRECTORY)) < 0) { perror(argv[1]); return 1; }
    if ((dev_fd = mount_fuse(argv[2])) < 0) { fprintf(stderr, "fusermount3 failed\n"); return 1; }
    printf("mounted\n"); fflush(stdout);
    pthread_t t[16]; for (int i = 0; i < 16; i++) pthread_create(&t[i], NULL, worker, NULL);
    for (int i = 0; i < 16; i++) pthread_join(t[i], NULL);
}
'''

CNGSHIM_C = r'''// cngshim: Wine kernel driver that provides \Device\CNG with IOCTL_KSEC_GEN_RANDOM (0x390008).
// Real Windows always has this device; Wine 12.0-rc3 ships an empty cng.sys stub. TigerBeetle opens
// the device in IO.init only to obtain random bytes. This driver has no part in any file I/O.
#include <ddk/wdm.h>
#define IOCTL_KSEC_GEN_RANDOM 0x390008

static NTSTATUS finish(IRP *irp, NTSTATUS status, ULONG_PTR n) {
    irp->IoStatus.Status = status; irp->IoStatus.Information = n;
    IoCompleteRequest(irp, IO_NO_INCREMENT);
    return status;
}
static NTSTATUS NTAPI on_open_close(DEVICE_OBJECT *dev, IRP *irp) { (void)dev; return finish(irp, STATUS_SUCCESS, 0); }
static NTSTATUS NTAPI on_ioctl(DEVICE_OBJECT *dev, IRP *irp) {
    (void)dev;
    IO_STACK_LOCATION *s = IoGetCurrentIrpStackLocation(irp);
    ULONG n = s->Parameters.DeviceIoControl.OutputBufferLength;
    unsigned char *out = irp->AssociatedIrp.SystemBuffer;
    if (s->Parameters.DeviceIoControl.IoControlCode != IOCTL_KSEC_GEN_RANDOM || !out)
        return finish(irp, STATUS_INVALID_DEVICE_REQUEST, 0);
    for (ULONG i = 0; i < n; i++) {
        unsigned int r; unsigned char ok;
        do __asm__ volatile("rdrand %0; setc %1" : "=r"(r), "=qm"(ok)::"cc"); while (!ok);
        out[i] = (unsigned char)r;
    }
    return finish(irp, STATUS_SUCCESS, n);
}
NTSTATUS NTAPI DriverEntry(DRIVER_OBJECT *drv, UNICODE_STRING *path) {
    (void)path;
    static WCHAR name[] = L"\\Device\\CNG";
    UNICODE_STRING us = { sizeof name - sizeof(WCHAR), sizeof name, name };
    DEVICE_OBJECT *dev;
    NTSTATUS st = IoCreateDevice(drv, 0, &us, FILE_DEVICE_KSEC, 0, FALSE, &dev);
    if (st) return st;
    drv->MajorFunction[IRP_MJ_CREATE] = drv->MajorFunction[IRP_MJ_CLOSE] = drv->MajorFunction[IRP_MJ_CLEANUP] = on_open_close;
    drv->MajorFunction[IRP_MJ_DEVICE_CONTROL] = on_ioctl;
    dev->Flags &= ~DO_DEVICE_INITIALIZING;
    return STATUS_SUCCESS;
}
'''

t0 = time.time()
def say(*a): print(f"[{time.time() - t0:6.1f}s]", *a, flush=True)
def sh(cmd, **kw): return subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL, **kw)

# ---------------------------------------------------------------- one-time setup, cached in --work
def bootstrap(a):
    w = a.work; w.mkdir(parents=True, exist_ok=True)
    tools = w / "tools"; tools.mkdir(exist_ok=True)
    zigdir = a.zig.parent
    env = dict(os.environ, ZIG_GLOBAL_CACHE_DIR=str(w / "cache/global"), ZIG_LOCAL_CACHE_DIR=str(w / "cache/cc"))
    for name, text in (("badsector_fs.c", BADSECTOR_FS_C), ("cngshim.c", CNGSHIM_C)):
        if not (tools / name).exists() or (tools / name).read_text() != text:
            (tools / name).write_text(text)
            for old in (tools / "badsector_fs", tools / "cngshim.sys"): old.unlink(missing_ok=True)
    if not (tools / "badsector_fs").exists():
        sh(["gcc", "-O2", "-pthread", "-o", str(tools / "badsector_fs"), str(tools / "badsector_fs.c")])
    if not (tools / "cngshim.sys").exists():
        inc = zigdir / "lib/libc/include/any-windows-any"
        sh([str(a.zig), "cc", "-target", "x86_64-windows-gnu", "-O2", "-shared", "-nostdlib", "-isystem", str(inc), "-isystem", str(inc / "ddk"),
            "-w", "-Wl,--subsystem,native", "-Wl,--entry,DriverEntry", "-o", str(tools / "cngshim.sys"), str(tools / "cngshim.c"), "-lntoskrnl"], env=env)

    def build(name):
        exe = w / "bin" / name / "bin" / ("tigerbeetle" if name.startswith("lin") else "tigerbeetle.exe")
        if exe.exists(): return
        src = w / ("clone-fixed" if name == "win-fixed" else "clone")
        say("building", name)
        # minimum release: main.zig then skips the self-upgrade code, which does not work under Wine
        sh(["timeout", "-k", "10s", "9m", str(a.zig), "build", "-j12", "--zig-lib-dir", str(zigdir / "lib"), "--cache-dir", str(w / "cache" / name),
            "--prefix", str(w / "bin" / name), "-Dconfig-release=0.0.1", "-Dconfig-release-client-min=0.0.1",
            *(["-Dtarget=x86_64-windows"] if name.startswith("win") else []), *(["-Drelease"] if name.endswith("-rel") else [])],
           cwd=src, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for c in ("clone", "clone-fixed"):
        if not (w / c).exists():
            sh(["git", "clone", "--quiet", "--shared", "--no-checkout", str(a.repo), str(w / c)])
            sh(["git", "checkout", "--quiet", "--detach", COMMIT], cwd=w / c)
            if c == "clone-fixed":
                f = w / c / "src/stdx/io/windows.zig"; s = f.read_text(); assert s.count(FIX_OLD) == 1
                f.write_text(s.replace(FIX_OLD, FIX_NEW))

    def wine():
        if not (w / "wine/opt/wine-devel/bin/wine").exists():
            for deb, digest in WINE_DEBS.items():
                d = w / "dl" / digest[:12]; d.mkdir(parents=True, exist_ok=True); f = d / "p.deb"
                say("downloading", deb)
                sh(["curl", "-sSfL", "--max-time", "300", "-o", str(f), WINE + deb])
                got = subprocess.run(["sha256sum", str(f)], check=True, capture_output=True, text=True).stdout.split()[0]
                if got != digest: raise SystemExit(f"checksum mismatch for {deb}")
                sh(["dpkg-deb", "-x", str(f), str(w / "wine")])
        # Second copy of Wine whose EIO mapping matches Windows: STATUS_DEVICE_DATA_ERROR -> ERROR_CRC (23).
        stock, crc = w / "wine/opt/wine-devel", w / "wine-crc"
        so = "lib/wine/x86_64-unix/ntdll.so"
        if not (crc / so).exists():
            shutil.rmtree(crc, ignore_errors=True); sh(["cp", "-al", str(stock), str(crc)]); (crc / so).unlink()
            d = bytearray((stock / so).read_bytes()); o = 0x19403
            assert d[o - 2:o + 4] == bytes.fromhex("41bca30000c0")  # mov $STATUS_DEVICE_NOT_READY,%r12d in errno_to_status
            d[o:o + 4] = bytes.fromhex("9c0000c0"); (crc / so).write_bytes(d); (crc / so).chmod(0o755)
        for v in ("stock", "crc"):
            p = w / f"prefix-{v}"
            if not (p / ".ready").exists():
                shutil.rmtree(p, ignore_errors=True); e = wine_env(a, v)
                sh(["timeout", "100", "wine", "wineboot", "-i"], env=e, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                shutil.copy(tools / "cngshim.sys", p / "drive_c/windows/system32/drivers/")
                sh(["timeout", "40", "wine", "sc", "create", "cngshim", "type=", "kernel", "start=", "auto", "binPath=", r"C:\windows\system32\drivers\cngshim.sys"], env=e, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                sh(["wineserver", "-k"], env=e); (p / ".ready").touch()
    with cf.ThreadPoolExecutor() as ex:
        for f in [ex.submit(wine)] + [ex.submit(build, n) for n in ("win", "win-rel", "win-fixed", "lin-rel")]: f.result()

def wine_env(a, variant):
    root = a.work / ("wine-crc" if variant == "crc" else "wine/opt/wine-devel")
    e = {k: v for k, v in os.environ.items() if k != "DISPLAY"}
    return dict(e, PATH=f"{root}/bin:{e['PATH']}", WINEPREFIX=str(a.work / f"prefix-{variant}"), WINEDEBUG="-all", WINEDLLOVERRIDES="mscoree,mshtml,winemenubuilder.exe=d")

# ---------------------------------------------------------------- a cluster on a bad-sector filesystem
class Cluster:
    """Replicas of one arm: own directory, FUSE mount, and ports. kind: (binary name, wine variant or None)."""
    def __init__(self, a, name, kind, trace=False, flags=()):
        self.flags = flags
        self.a, self.name, (self.exe, self.wine) = a, name, kind
        self.d = a.run / name; self.back, self.mnt = self.d / "back", self.d / "mnt"
        for p in (self.back, self.mnt): p.mkdir(parents=True)
        self.bad, self.events, self.procs, self.n = self.d / "bad.txt", self.d / "events.log", {}, {}
        self.bad.write_text(""); self.events.write_text("")
        self.fs = subprocess.Popen([str(a.work / "tools/badsector_fs"), str(self.back), str(self.mnt), str(self.bad), str(self.events)], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, text=True, env=dict(os.environ, **({"BADSECTOR_TRACE": "1"} if trace else {})))
        assert self.fs.stdout.readline().strip() == "mounted"
        s = [socket.socket() for _ in range(3)]
        for x in s: x.bind(("127.0.0.1", 0))
        self.addr = ",".join(f"127.0.0.1:{x.getsockname()[1]}" for x in s)
        for x in s: x.close()
    def cmd(self, exe, *args):
        p = self.a.work / "bin" / exe / "bin"
        return ["wine", str(p / "tigerbeetle.exe"), *args] if exe.startswith("win") else [str(p / "tigerbeetle"), *args]
    def env(self): return wine_env(self.a, self.wine) if self.wine else dict(os.environ)
    def load(self, replicas=(0, 2)):
        for r in replicas: sh(["cp", "--sparse=always", str(self.a.work / f"golden/0_{r}.tigerbeetle"), str(self.back)])
    def break_sector(self, offset, err=EIO):
        """Replica 2 loses one sector: reads fail, and the old content is gone for good."""
        with open(self.back / "0_2.tigerbeetle", "r+b") as f: f.seek(offset); f.write(b"\xee" * SECTOR)
        self.bad.write_text(f"0_2.tigerbeetle {offset} {SECTOR} {err}\n"); self.off = offset
    def repaired(self):
        """Does the lost sector hold replica 0's content again? Only a repair from replica 0 can do that."""
        def sector(r):
            with open(self.back / f"0_{r}.tigerbeetle", "rb") as f: f.seek(self.off); return f.read(SECTOR)
        return sector(2) == sector(0)
    def log(self, r): return self.d / f"replica{r}.start{self.n[r]}.log"
    def start(self, r, limit=45):
        """Start replica r. Returns 'running' once it listens or 'exited rc=N: <panic line>'."""
        self.n[r] = self.n.get(r, 0) + 1
        p = self.procs[r] = subprocess.Popen(self.cmd(self.exe, "start", f"--addresses={self.addr}", "--cache-grid=256MiB", *self.flags, f"0_{r}.tigerbeetle"), cwd=self.mnt, env=self.env(),
                                             stdin=subprocess.DEVNULL, stdout=open(self.log(r), "wb"), stderr=subprocess.STDOUT, start_new_session=True)
        end = time.time() + limit
        while time.time() < end:
            if p.poll() is not None: return self.death(r)
            if b"listening on" in self.log(r).read_bytes(): return "running"
            time.sleep(0.05)
        return "no result"
    def death(self, r):
        m = re.findall(r"panic: .*", self.log(r).read_text(errors="replace"))
        return f"exited rc={self.procs[r].returncode}: {m[0].strip() if m else 'no panic line'}"
    def wait_exit(self, r, limit):
        try: self.procs[r].wait(limit); return self.death(r)
        except subprocess.TimeoutExpired: return "running"
    def client(self, command, limit=NO_REPLY_S):
        """One client request. Returns 'ok in Ns' or 'no reply in Ns'."""
        s = time.time()
        try:
            o = subprocess.run(self.cmd("lin-rel", "repl", "--cluster=0", f"--addresses={self.addr}", f"--command={command}"), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=limit)
            self.last = o.stdout; return f"ok in {time.time() - s:.1f}s" if o.returncode == 0 else f"client rc={o.returncode}"
        except subprocess.TimeoutExpired: self.last = ""; return f"no reply in {limit}s"
    def evidence(self, r=2):
        keep = re.compile(r"GetLastError\(|impossible read|panic:|latent sector error|fault found|listening on")
        for f in sorted(self.d.glob(f"replica{r}.start*.log")):
            lines = [l.rstrip() for l in f.read_text(errors="replace").splitlines() if keep.search(l)]
            sub = [l for l in lines if "subdividing" in l]
            lines = [l for l in lines if "subdividing" not in l or l is sub[0]]
            for l in lines[:6]: yield f"{f.stem}: {l}"
        ev = [l for l in self.events.read_text().splitlines() if "READ" not in l]
        for l in ev[:1] + ([ev[-1]] if len(ev) > 1 else []): yield f"filesystem:      {l}"
        yield f"filesystem:      {sum('FAIL' in l for l in ev)} failed reads, {sum('HEAL' in l for l in ev)} rewrites of the bad sector"
    def stop(self):
        for p in self.procs.values():
            try: os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError: pass
        for p in self.procs.values(): p.wait()
        for _ in range(50):
            if subprocess.run(["fusermount3", "-u", str(self.mnt)], stdin=subprocess.DEVNULL, capture_output=True).returncode == 0: break
            time.sleep(0.1)
        self.fs.wait(5)
        for f in self.back.glob("*.tigerbeetle"): f.unlink()

TRANSFER = "create_transfers id={} debit_account_id=1 credit_account_id=2 amount=1 ledger=700 code=10;"
WARMUP = "create_accounts id=3 code=10 ledger=700;"  # touches neither account 1 nor account 2

# ---------------------------------------------------------------- starting data and the block a transfer reads
def golden(a):
    """Data files of a healthy all-Windows cluster past its first checkpoint (op 959), replicas killed after ~990 ops."""
    g = a.work / "golden"
    if not (g / "0_2.tigerbeetle").exists():
        say("creating the starting data files with a healthy 3-replica Windows cluster")
        g.mkdir(exist_ok=True); c = Cluster(a, "golden", ("win-rel", "stock"))
        try:
            for r in range(3): sh(c.cmd(c.exe, "format", "--cluster=0", f"--replica={r}", "--replica-count=3", f"0_{r}.tigerbeetle"), cwd=c.mnt, env=c.env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with cf.ThreadPoolExecutor() as ex: assert list(ex.map(c.start, range(3))) == ["running"] * 3
            for op in ("create_accounts id=1 code=10 ledger=700, id=2 code=10 ledger=700;", TRANSFER.format(1)): assert c.client(op).startswith("ok")  # early ops, so their blocks are on disk at the checkpoint
            sh(c.cmd("lin-rel", "benchmark", f"--addresses={c.addr}", "--account-count=200", "--transfer-count=9900", "--transfer-batch-count=10", "--query-count=0"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
            time.sleep(0.5)
            for p in c.procs.values(): os.killpg(p.pid, signal.SIGKILL); p.wait()
            for r in range(3): shutil.move(c.back / f"0_{r}.tigerbeetle", g)
        finally: c.stop()
    if not (g / "transfer_block").exists():
        c = Cluster(a, "calibrate", ("lin-rel", None), trace=True)
        try:
            c.load()
            with cf.ThreadPoolExecutor() as ex: assert list(ex.map(c.start, (0, 2))) == ["running"] * 2
            assert c.client(WARMUP).startswith("ok"); time.sleep(1.5)  # the backup commits shortly after the primary
            before = len(c.reads()); assert c.client(TRANSFER.format(899_999)).startswith("ok"); time.sleep(1.5)
            new = [x for x in c.reads()[before:] if x[1] >= GRID]
            both = [o for f, o in new if f == "0_2.tigerbeetle" and ("0_0.tigerbeetle", o) in new]
            assert both, f"the transfer read no block from disk on both replicas: {new}"
            (g / "transfer_block").write_text(str(both[-1]))
        finally: c.stop()
    return int((g / "transfer_block").read_text())
Cluster.reads = lambda self: [(m[1], int(m[2])) for m in re.finditer(r"READ  read  file=(\S+) offset=(\d+)", self.events.read_text())]

# ---------------------------------------------------------------- scenarios
def scenario_restart(a, name, kind, err=EIO):
    """A replica restarts with one unreadable sector in the WAL slot of op 980, which it must replay."""
    c = Cluster(a, name, kind)
    try:
        c.load()
        if err: c.break_sector(WAL_PREPARES + 980 * MiB, err)
        with cf.ThreadPoolExecutor() as ex:
            f0 = ex.submit(c.start, 0); starts = [c.start(2)]; assert f0.result() == "running"
            cl = ex.submit(c.client, TRANSFER.format(900_001))
            while starts[-1] != "running" and len(starts) < 3: starts.append(c.start(2))
            client = cl.result()
        time.sleep(0.3)
        return dict(name=name, starts=starts, client=client, repaired=c.repaired() if err else None, evidence=list(c.evidence()))
    finally: c.stop()

def scenario_serving(a, name, kind, block):
    """A sector of a table block goes bad while the replica serves requests; the next transfer reads that block."""
    c = Cluster(a, name, kind)
    try:
        c.load()
        with cf.ThreadPoolExecutor() as ex:
            f0 = ex.submit(c.start, 0); first = c.start(2); assert f0.result() == "running"
            before = c.client(WARMUP)
            time.sleep(1); c.break_sector(block)  # the scrubber's next read is now ~10 s away, so the transfer gets there first
            request = ex.submit(c.client, TRANSFER.format(900_002))
            while not request.done() and c.procs[2].poll() is None: time.sleep(0.05)
            later = c.wait_exit(2, 4)  # a backup commits shortly after the primary
            transfer = request.result(); starts = [f"{first}, then: {later}"]
            client = c.client(TRANSFER.format(900_003)) if transfer.startswith("ok") else transfer
            while later != "running" and len(starts) < 3:
                s = c.start(2); later = c.wait_exit(2, 10) if s == "running" else s
                starts.append(f"running, then: {later}" if s == "running" else s)
        time.sleep(0.3)
        return dict(name=name, starts=starts, before=before, transfer=transfer, client=client, repaired=c.repaired(), evidence=list(c.evidence()))
    finally: c.stop()

def scenario_scrubber(a, name, kind):
    """No client at all: a sector goes bad in a block that only the replica's own background scrubber reads."""
    c = Cluster(a, name, kind, flags=("--experimental", "--log-debug"))  # the debug log names the blocks the scrubber reads
    log = lambda pattern: re.search(pattern, c.log(2).read_text(errors="replace"))
    try:
        c.load()
        with cf.ThreadPoolExecutor() as ex: assert list(ex.map(c.start, (0, 2))) == ["running"] * 2
        # The scrubber picks a random table, reads its index block at once and its first value block up to 10 s later.
        end = time.time() + 5
        while not (m := log(r"grid_scrubber\): 2: read_next: address=(\d+) .*type=index")) and time.time() < end: time.sleep(0.05)
        o = subprocess.run([str(a.work / "bin/lin-rel/bin/tigerbeetle"), "inspect", "grid", f"--block={m[1]}", str(a.work / "golden/0_2.tigerbeetle")], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
        value = int(re.search(r"value_blocks\[_*0\]: address=(\d+)", o.stdout + o.stderr)[1])
        assert not log(rf"read_next: address={value} "); c.break_sector(GRID + (value - 1) * BLOCK)
        end = time.time() + 26  # a repair starts at the scrubber's next turn, 10 s after the failed read
        while c.procs[2].poll() is None and not c.repaired() and time.time() < end: time.sleep(0.1)
        scrub = log(rf".*grid_scrubber\): 2: read_next: address={value} .*")
        return dict(name=name, starts=[f"running, no client requests, then: {c.wait_exit(2, 0.5)}"], repaired=c.repaired(),
                    evidence=[f"replica2.start1: {scrub[0] if scrub else 'the scrubber did not read block ' + str(value)}", *c.evidence()])
    finally: c.stop()

def scenario_zone(a, name, kind, offset):
    """Startup only: one unreadable sector in another zone of the data file."""
    c = Cluster(a, name, kind)
    try:
        c.load((2,)); c.break_sector(offset)
        return dict(name=name, starts=[c.start(2)], evidence=list(c.evidence()))
    finally: c.stop()

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--work", type=Path, default=OUT / "confirmation/CR-D-55/work")
    p.add_argument("--repo", type=Path, default=Path("/mnt/run/tigerbeetle/.git"))
    p.add_argument("--zig", type=Path, default=Path("/mnt/run/tigerbeetle/zig/zig"))
    p.add_argument("--only", default="")
    a = p.parse_args(); a.work = a.work.resolve(); a.run = a.work / f"run-{os.getpid()}"
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("terminated"))  # run the cleanup in `finally`
    bootstrap(a); a.run.mkdir(); say("tools and binaries ready")
    keep = []
    for v in ("stock", "crc"):  # one idle process per prefix keeps the Wine services up
        e = wine_env(a, v)
        keep.append((e, subprocess.Popen(["wine", "cmd"], env=e, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)))
        def sc(verb):  # output goes to a file: Wine's background services would hold a pipe open forever
            f = a.run / f"sc-{v}-{verb}.txt"
            with open(f, "wb") as o: subprocess.run(["timeout", "20", "wine", "sc", verb, "cngshim"], env=e, stdin=subprocess.DEVNULL, stdout=o, stderr=o)
            return f.read_text(errors="replace")
        sc("start")  # the entropy device
        if "RUNNING" not in sc("query"): raise SystemExit(f"cngshim driver did not start in the {v} prefix")
    try:
        block = golden(a); say(f"setup ready; the transfer reads the grid block at offset {block}")
        W23, W21, DBG, FIX, LIN = ("win-rel", "crc"), ("win-rel", "stock"), ("win", "crc"), ("win-fixed", "crc"), ("lin-rel", None)
        arms = [  # (name, expectation, function, args)
            ("restart/windows",            "bug",     scenario_restart, (W23,)),
            ("restart/windows-debug",      "bug",     scenario_restart, (DBG,)),
            ("restart/windows-stock-wine", "bug",     scenario_restart, (W21,)),
            ("serving/windows",            "bug",     scenario_serving, (W23, block)),
            ("scrubber/windows",           "bug",     scenario_scrubber, (W23,)),
            ("superblock/windows",         "bug",     scenario_zone,    (W23, 0)),
            ("wal_headers/windows",        "bug",     scenario_zone,    (W23, WAL_HEADERS + 61 * SECTOR)),
            ("restart/windows-no-fault",   "control", scenario_restart, (W23, 0)),
            ("restart/linux",              "control", scenario_restart, (LIN,)),
            ("serving/linux",              "control", scenario_serving, (LIN, block)),
            ("scrubber/linux",             "control", scenario_scrubber, (LIN,)),
            ("superblock/linux",           "control", scenario_zone,    (LIN, 0)),
            ("wal_headers/linux",          "control", scenario_zone,    (LIN, WAL_HEADERS + 61 * SECTOR)),
            ("restart/windows-fixed",      "fix",     scenario_restart, (FIX,)),
            ("serving/windows-fixed",      "fix",     scenario_serving, (FIX, block)),
            ("scrubber/windows-fixed",     "fix",     scenario_scrubber, (FIX,)),
            ("restart/linux-ENODATA",      "note",    scenario_restart, (LIN, ENODATA)),
        ]
        only = set(filter(None, a.only.split(","))); arms = [x for x in arms if not only or x[0] in only]
        with cf.ThreadPoolExecutor(len(arms)) as ex:
            fs = [(n, k, ex.submit(f, a, n.replace("/", "-"), *args)) for n, k, f, args in arms]
            res = [(n, k, f.result()) for n, k, f in fs]
    finally:
        for e, q in keep:
            q.stdin.close(); subprocess.run(["wineserver", "-k"], env=e, stdin=subprocess.DEVNULL)
    ok = True; say("results")
    for n, k, r in res:
        died = sum("impossible read" in s for s in r["starts"]); survived = r["starts"][-1].endswith("running")
        served = r.get("client", "ok").startswith("ok"); warm = r.get("before", "ok").startswith("ok")
        good = warm and (died == len(r["starts"]) and not (("client" in r) and served)) if k in ("bug", "note") else (died == 0 and survived and served and r.get("repaired") is not False)
        ok &= good or k == "note"
        print(f"\n=== {n}  [{k}]  {'as expected' if good else 'NOT AS EXPECTED'}")
        for i, s in enumerate(r["starts"], 1): print(f"  replica 2, start {i}: {s}")
        if "before" in r: print(f"  client request before: {r['before']};  transfer that reads the bad sector: {r['transfer']}")
        if "client" in r: print(f"  client write (needs replicas 0 and 2): {r['client']}")
        if r.get("repaired") is not None: print(f"  lost sector restored from replica 0: {'yes' if r['repaired'] else 'no'}")
        for l in r["evidence"]: print("    |", l[:230])
    trials = {k2: sum(len(r["starts"]) for _, k, r in res if k == k2) for k2 in ("bug", "control", "fix")}
    dead = {k2: sum("impossible read" in s for _, k, r in res if k == k2 for s in r["starts"]) for k2 in trials}
    print(f"\nWindows replica starts that hit the bad sector and died: {dead['bug']}/{trials['bug']};  controls: {dead['control']}/{trials['control']};  with the fix: {dead['fix']}/{trials['fix']}")
    print("RESULT:", "BUG REPRODUCED, all controls passed" if ok and not only else ("arms as expected" if ok else "NOT REPRODUCED AS DESCRIBED")); say("done")
    sys.exit(0 if ok else 1)

if __name__ == "__main__": main()
