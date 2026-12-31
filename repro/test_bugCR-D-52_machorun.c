// machorun: runs the UNMODIFIED x86_64 macOS TigerBeetle executable on x86_64 Linux.
//
// Used by test_bugCR-D-52_fullfsync_fallback.sh. This host has no macOS, so:
//   REAL      - every instruction of TigerBeetle: the Mach-O file `zig build -Dtarget=x86_64-macos`
//               produces from the pinned commit is mapped at its own address and started at LC_MAIN.
//   EMULATED  - the functions it imports from libSystem (this file), and the drive under the data
//               file. Neither Apple's kernel nor a real failing drive is involved.
//
// The drive is a medium (the data file itself) behind a volatile write cache (memory of this
// process), with the semantics that Apple documents in fsync(2) and fcntl(2):
//   pwrite        the data is in the cache of the drive, and reads return it
//   fsync         "will flush all data from the host to the drive", "the drive itself may not
//                 physically write the data to the platters for quite some time": no cache flush
//   F_FULLFSYNC   "Does the same thing as fsync(2) then asks the drive to flush all buffered data to
//                 the permanent storage device"
//   power cut     kill -9 of this process: the cache is gone, the medium stays
//
// DRIVE_CTL names a file that is read at every flush: "full=<errno> fsync=<errno> drop=<0|1> after=<n>"
// (Darwin errno values). full: the result of the cache flush command. If it fails, nothing reaches
// the medium; with drop=1 the drive has also given up on the cached sectors. after: the first <n>
// flush commands of this process succeed.
// DRIVE_LOG names a file that gets one line for every write, flush and network send.
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/futex.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/eventfd.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/random.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static int trace;
static int log_fd = -1;
static char exe_path[PATH_MAX];

static void die(const char *fmt, ...) {
  va_list ap;
  va_start(ap, fmt);
  fprintf(stderr, "machorun: ");
  vfprintf(stderr, fmt, ap);
  fprintf(stderr, "\n");
  va_end(ap);
  _exit(125);
}

static void logline(const char *fmt, ...) {
  if (log_fd < 0) return;
  char b[512];
  va_list ap;
  va_start(ap, fmt);
  int n = vsnprintf(b, sizeof b - 1, fmt, ap);
  va_end(ap);
  if (n > (int)sizeof b - 2) n = sizeof b - 2;
  b[n++] = '\n';
  if (write(log_fd, b, n) < 0) die("cannot write the log");
}
#define T(...) do { if (trace) { fprintf(stderr, "[sys] " __VA_ARGS__); fputc('\n', stderr); } } while (0)

// ---------------------------------------------------------------- errno: Linux -> Darwin
static __thread int derrno;
static int *d_error(void) { return &derrno; }
static int l2d(int e) {
  switch (e) {
    case EDEADLK: return 11; case EAGAIN: return 35; case EINPROGRESS: return 36;
    case EALREADY: return 37; case ENOTSOCK: return 38; case EDESTADDRREQ: return 39;
    case EMSGSIZE: return 40; case EPROTOTYPE: return 41; case ENOPROTOOPT: return 42;
    case EPROTONOSUPPORT: return 43; case ESOCKTNOSUPPORT: return 44; case EOPNOTSUPP: return 45;
    case EPFNOSUPPORT: return 46; case EAFNOSUPPORT: return 47; case EADDRINUSE: return 48;
    case EADDRNOTAVAIL: return 49; case ENETDOWN: return 50; case ENETUNREACH: return 51;
    case ENETRESET: return 52; case ECONNABORTED: return 53; case ECONNRESET: return 54;
    case ENOBUFS: return 55; case EISCONN: return 56; case ENOTCONN: return 57;
    case ESHUTDOWN: return 58; case ETOOMANYREFS: return 59; case ETIMEDOUT: return 60;
    case ECONNREFUSED: return 61; case ELOOP: return 62; case ENAMETOOLONG: return 63;
    case EHOSTDOWN: return 64; case EHOSTUNREACH: return 65; case ENOTEMPTY: return 66;
    case EDQUOT: return 69; case ENOLCK: return 77; case ENOSYS: return 78;
    case EOVERFLOW: return 84; case ECANCELED: return 89;
    default: return e; // 1..34 are the same on both, apart from EDEADLK
  }
}
static long ret(long r) {
  if (r == -1) derrno = l2d(errno);
  return r;
}
static long fail(int darwin_errno) {
  derrno = darwin_errno;
  return -1;
}

// ---------------------------------------------------------------- the drive
#define SECTOR 4096
struct sector { uint64_t key; uint8_t *data; }; // key: sector index + 1; 0 is an empty slot
static struct {
  pthread_mutex_t mu;
  struct sector *tab;
  size_t cap, n;
  int fd;            // the data file
  uint64_t size;     // the size of the file that the host sees
  unsigned flushes, flushes_failed;
} drive = {.mu = PTHREAD_MUTEX_INITIALIZER, .fd = -1};

static struct sector *drive_slot(uint64_t key) {
  size_t i = (key * 0x9E3779B97F4A7C15ull) & (drive.cap - 1);
  while (drive.tab[i].key && drive.tab[i].key != key) i = (i + 1) & (drive.cap - 1);
  return &drive.tab[i];
}
static void drive_clear(void) {
  for (size_t i = 0; i < drive.cap; i++) if (drive.tab[i].key) free(drive.tab[i].data);
  memset(drive.tab, 0, drive.cap * sizeof *drive.tab);
  drive.n = 0;
}
static void drive_grow(void) {
  struct sector *old = drive.tab;
  size_t cap = drive.cap;
  drive.cap = cap ? cap * 2 : 1 << 12;
  drive.tab = calloc(drive.cap, sizeof *drive.tab);
  if (!drive.tab) die("out of memory");
  for (size_t i = 0; i < cap; i++) if (old[i].key) *drive_slot(old[i].key) = old[i];
  free(old);
}
static long drive_write(const uint8_t *buf, size_t len, uint64_t off) {
  if (len % SECTOR || off % SECTOR) die("unaligned write: off=%lu len=%zu", off, len);
  pthread_mutex_lock(&drive.mu);
  for (size_t i = 0; i < len; i += SECTOR) {
    if (drive.n * 2 >= drive.cap) drive_grow();
    struct sector *s = drive_slot((off + i) / SECTOR + 1);
    if (!s->key) {
      s->key = (off + i) / SECTOR + 1;
      if (!(s->data = malloc(SECTOR))) die("out of memory");
      drive.n++;
    }
    memcpy(s->data, buf + i, SECTOR);
  }
  if (off + len > drive.size) drive.size = off + len;
  logline("pwrite       offset=%lu len=%zu -> %zu (in the drive cache: %zu sectors)", off, len, len, drive.n);
  pthread_mutex_unlock(&drive.mu);
  return len;
}
static long drive_read(uint8_t *buf, size_t len, uint64_t off) {
  pthread_mutex_lock(&drive.mu);
  if (off >= drive.size) len = 0;
  else if (len > drive.size - off) len = drive.size - off;
  size_t got = 0;
  while (got < len) {
    ssize_t r = pread(drive.fd, buf + got, len - got, off + got);
    if (r < 0) { pthread_mutex_unlock(&drive.mu); return ret(-1); }
    if (r == 0) { memset(buf + got, 0, len - got); break; }
    got += r;
  }
  if (drive.n) {
    for (uint64_t at = off; at < off + len;) {
      uint64_t in = at % SECTOR, n = SECTOR - in;
      if (n > off + len - at) n = off + len - at;
      struct sector *s = drive_slot(at / SECTOR + 1);
      if (s->key) memcpy(buf + (at - off), s->data + in, n);
      at += n;
    }
  }
  pthread_mutex_unlock(&drive.mu);
  return len;
}
static void drive_ctl(int *full, int *sync, int *drop) {
  unsigned after = 0;
  *full = *sync = *drop = 0;
  const char *path = getenv("DRIVE_CTL");
  FILE *f = path ? fopen(path, "r") : NULL;
  if (!f) return;
  if (fscanf(f, "full=%d fsync=%d drop=%d after=%u", full, sync, drop, &after) != 4) die("bad DRIVE_CTL");
  fclose(f);
  if (drive.flushes < after) *full = *sync = *drop = 0;
}
// The data file, or a directory: the one of the data file is on the same drive.
static const char *drive_file(int fd) {
  struct stat st;
  if (fd >= 0 && fd == drive.fd) return "data file";
  return !fstat(fd, &st) && S_ISDIR(st.st_mode) ? "directory" : NULL;
}
// F_FULLFSYNC: the cache flush command goes to the drive.
static long drive_fullfsync(int fd) {
  int full, sync, drop;
  drive_ctl(&full, &sync, &drop);
  pthread_mutex_lock(&drive.mu);
  const char *what = drive_file(fd);
  size_t n = drive.n;
  drive.flushes++;
  if (full) {
    drive.flushes_failed++;
    if (drop && drive.cap) drive_clear();
    logline("F_FULLFSYNC  %s -> -1 errno=%d (NOT on the medium: %zu sectors%s)", what, full, n,
            drop && n ? ", dropped by the drive" : "");
    pthread_mutex_unlock(&drive.mu);
    return fail(full);
  }
  for (size_t i = 0; i < drive.cap; i++) {
    struct sector *s = &drive.tab[i];
    if (s->key && pwrite(drive.fd, s->data, SECTOR, (s->key - 1) * SECTOR) != SECTOR) die("medium: write");
  }
  if (drive.cap) drive_clear();
  logline("F_FULLFSYNC  %s -> 0 (moved to the medium: %zu sectors)", what, n);
  pthread_mutex_unlock(&drive.mu);
  return 0;
}
static long d_fsync(int fd) {
  if (!drive_file(fd)) return ret(fsync(fd));
  int full, sync, drop;
  drive_ctl(&full, &sync, &drop);
  pthread_mutex_lock(&drive.mu);
  const char *what = drive_file(fd);
  logline(sync ? "fsync        %s -> -1 errno=%d" : "fsync        %s -> %d (no cache flush: %zu sectors are still not on the medium)",
          what, sync, drive.n);
  pthread_mutex_unlock(&drive.mu);
  return sync ? fail(sync) : 0;
}

// ---------------------------------------------------------------- files
static int oflags(int f) {
  int r = f & 3;
  static const int m[][2] = {{0x4, O_NONBLOCK}, {0x8, O_APPEND}, {0x100, O_NOFOLLOW}, {0x200, O_CREAT},
    {0x400, O_TRUNC}, {0x800, O_EXCL}, {0x20000, O_NOCTTY}, {0x100000, O_DIRECTORY}, {0x1000000, O_CLOEXEC}};
  for (size_t i = 0; i < sizeof m / sizeof *m; i++) if (f & m[i][0]) r |= m[i][1];
  return r;
}
static int at_fd(int fd) { return fd == -2 ? AT_FDCWD : fd; }
static int d_open(const char *path, int flags, int mode) {
  int fd = open(path, oflags(flags), mode & 0xffff);
  T("open(%s, %#x) = %d", path, flags, fd);
  return ret(fd);
}
static int d_openat(int dir, const char *path, int flags, int mode) {
  int fd = openat(at_fd(dir), path, oflags(flags), mode & 0xffff);
  T("openat(%d, %s, %#x) = %d", dir, path, flags, fd);
  size_t n = strlen(path);
  if (fd >= 0 && n > 12 && !strcmp(path + n - 12, ".tigerbeetle")) {
    struct stat st;
    if (fstat(fd, &st)) die("fstat");
    drive.fd = fd;
    drive.size = st.st_size;
  }
  return ret(fd);
}
static int d_close(int fd) {
  T("close(%d)", fd);
  if (fd == drive.fd) drive.fd = -1;
  return ret(close(fd));
}
static long d_pwrite(int fd, const void *b, size_t n, uint64_t off) {
  return fd == drive.fd ? drive_write(b, n, off) : ret(pwrite(fd, b, n, off));
}
static long d_pread(int fd, void *b, size_t n, uint64_t off) {
  return fd == drive.fd ? drive_read(b, n, off) : ret(pread(fd, b, n, off));
}
static long d_preadv(int fd, const struct iovec *v, int c, uint64_t off) {
  if (fd != drive.fd) return ret(preadv(fd, v, c, off));
  long sum = 0;
  for (int i = 0; i < c; i++) {
    long r = drive_read(v[i].iov_base, v[i].iov_len, off + sum);
    if (r < 0) return r;
    sum += r;
    if ((size_t)r < v[i].iov_len) break;
  }
  return sum;
}
static long d_pwritev(int fd, const struct iovec *v, int c, uint64_t off) {
  if (fd == drive.fd) die("pwritev to the data file");
  return ret(pwritev(fd, v, c, off));
}
static long d_read(int fd, void *b, size_t n) { return ret(read(fd, b, n)); }
static long d_write(int fd, const void *b, size_t n) { return ret(write(fd, b, n)); }
static long d_readv(int fd, const struct iovec *v, int c) { return ret(readv(fd, v, c)); }
static long d_writev(int fd, const struct iovec *v, int c) { return ret(writev(fd, v, c)); }
static long d_lseek(int fd, long off, int w) { return ret(lseek(fd, off, w)); }
static int d_ftruncate(int fd, uint64_t n) {
  int r = ftruncate(fd, n);
  if (!r && fd == drive.fd) drive.size = n;
  return ret(r);
}
static int d_flock(int fd, int op) { return ret(flock(fd, op)); }
static int d_ioctl(void) { return fail(25); }
static int d_isatty(int fd) { return isatty(fd) ? 1 : (fail(25), 0); }

struct dstat {
  int32_t dev; uint16_t mode, nlink; uint64_t ino; uint32_t uid, gid; int32_t rdev, pad;
  struct timespec atime, mtime, ctime, btime;
  int64_t size, blocks; int32_t blksize; uint32_t flags, gen; int32_t lspare; int64_t qspare[2];
};
_Static_assert(sizeof(struct dstat) == 144, "struct stat of macOS");
static int put_stat(int r, const struct stat *s, struct dstat *d, int fd) {
  if (r) return ret(r);
  memset(d, 0, sizeof *d);
  d->dev = s->st_dev; d->mode = s->st_mode; d->nlink = s->st_nlink; d->ino = s->st_ino;
  d->uid = s->st_uid; d->gid = s->st_gid; d->rdev = s->st_rdev; d->atime = s->st_atim;
  d->mtime = d->btime = s->st_mtim; d->ctime = s->st_ctim; d->blocks = s->st_blocks; d->blksize = s->st_blksize;
  d->size = fd >= 0 && fd == drive.fd ? (int64_t)drive.size : s->st_size;
  return 0;
}
static int d_fstat(int fd, struct dstat *d) { struct stat s; return put_stat(fstat(fd, &s), &s, d, fd); }
static int d_fstatat(int dir, const char *p, struct dstat *d, int fl) {
  struct stat s;
  return put_stat(fstatat(at_fd(dir), p, &s, fl & 0x20 ? AT_SYMLINK_NOFOLLOW : 0), &s, d, -1);
}
static int d_fcntl(int fd, int cmd, long arg) {
  switch (cmd) {
    case 0: return ret(fcntl(fd, F_DUPFD, arg));
    case 1: return ret(fcntl(fd, F_GETFD));
    case 2: return ret(fcntl(fd, F_SETFD, arg));
    case 3: { int f = fcntl(fd, F_GETFL); return f < 0 ? ret(f) : (f & 3) | (f & O_NONBLOCK ? 4 : 0) | (f & O_APPEND ? 8 : 0); }
    case 4: return ret(fcntl(fd, F_SETFL, oflags(arg)));
    case 42: return 0; // F_PREALLOCATE
    case 48: return 0; // F_NOCACHE
    case 51:           // F_FULLFSYNC
      if (drive_file(fd)) return drive_fullfsync(fd);
      return ret(fsync(fd));
    case 67: return ret(fcntl(fd, F_DUPFD_CLOEXEC, arg));
    case 73: return 0; // F_SETNOSIGPIPE
    default: die("fcntl(%d, %d) is not emulated", fd, cmd); return -1;
  }
}
static int d_faccessat(int d, const char *p, int m) { return ret(faccessat(at_fd(d), p, m, 0)); }
static int d_unlinkat(int d, const char *p, int f) { return ret(unlinkat(at_fd(d), p, f & 0x80 ? AT_REMOVEDIR : 0)); }
static int d_mkdirat(int d, const char *p, int m) { return ret(mkdirat(at_fd(d), p, m & 0xffff)); }
static char *d_realpath(const char *p, char *o) { char *r = realpath(p, o); if (!r) derrno = l2d(errno); return r; }
static char *d_getcwd(char *b, size_t n) { char *r = getcwd(b, n); if (!r) derrno = l2d(errno); return r; }

// ---------------------------------------------------------------- memory, time, misc
static void *d_mmap(void *a, size_t n, int prot, int fl, int fd, long off) {
  int f = (fl & 0x13) | (fl & 0x1000 ? MAP_ANONYMOUS : 0) | (fl & 0x40 ? MAP_NORESERVE : 0);
  void *r = mmap(a, n, prot, f, fl & 0x1000 ? -1 : fd, off);
  if (r == MAP_FAILED) derrno = l2d(errno);
  return r;
}
static int d_munmap(void *a, size_t n) { return ret(munmap(a, n)); }
static void d_bzero(void *p, size_t n) { memset(p, 0, n); }
static clockid_t clk(int c) {
  switch (c) {
    case 0: return CLOCK_REALTIME; case 4: case 5: return CLOCK_MONOTONIC_RAW; case 6: return CLOCK_BOOTTIME;
    case 8: case 9: return CLOCK_MONOTONIC; case 12: return CLOCK_PROCESS_CPUTIME_ID; case 16: return CLOCK_THREAD_CPUTIME_ID;
  }
  die("clock %d", c);
  return 0;
}
static int d_clock_gettime(int c, struct timespec *t) { return ret(clock_gettime(clk(c), t)); }
static int d_clock_getres(int c, struct timespec *t) { return ret(clock_getres(clk(c), t)); }
static uint64_t d_continuous(void) { struct timespec t; clock_gettime(CLOCK_BOOTTIME, &t); return t.tv_sec * 1000000000ull + t.tv_nsec; }
static int d_timebase(uint32_t *i) { i[0] = i[1] = 1; return 0; }
static int d_nanosleep(const struct timespec *a, struct timespec *b) { return ret(nanosleep(a, b)); }
static void d_random(void *b, size_t n) {
  for (uint8_t *p = b; n;) { ssize_t r = getrandom(p, n, 0); if (r > 0) { p += r; n -= r; } }
}
static int d_exepath(char *b, uint32_t *n) {
  size_t need = strlen(exe_path) + 1;
  if (*n < need) { *n = need; return -1; }
  memcpy(b, exe_path, need);
  return 0;
}
static int d_sysctl(const char *name, void *old, size_t *len, void *new, size_t newlen) {
  (void)new; (void)newlen;
  if ((!strcmp(name, "hw.logicalcpu") || !strcmp(name, "hw.ncpu")) && old && *len >= 4) { *(int *)old = 4; *len = 4; return 0; }
  T("sysctlbyname(%s): ENOENT", name);
  return fail(2);
}
static int d_yes(void) { return 1; }
struct dsigaction { void *handler; uint32_t mask; int flags; };
static int dsig(int s) {
  switch (s) { case 7: return -1; case 10: return SIGBUS; case 12: return SIGSYS; case 16: return SIGURG; case 17: return SIGSTOP;
    case 18: return SIGTSTP; case 19: return SIGCONT; case 20: return SIGCHLD; case 23: return SIGIO; case 30: return SIGUSR1; case 31: return SIGUSR2; }
  return s;
}
static int d_sigaction(int s, const struct dsigaction *a, struct dsigaction *o) {
  if (o) memset(o, 0, sizeof *o);
  int l = dsig(s);
  // The handlers for crashes print a Darwin context: keep the default action, a core signal.
  if (!a || l < 0 || l == SIGSEGV || l == SIGBUS || l == SIGILL || l == SIGFPE) return 0;
  struct sigaction n = {.sa_handler = a->handler};
  if (a->flags & 2) n.sa_flags |= SA_RESTART;
  return ret(sigaction(l, &n, NULL));
}
static int d_sigemptyset(uint32_t *s) { *s = 0; return 0; }
static int d_zero(void) { return 0; }
static int d_kill(int p, int s) { return ret(kill(p, dsig(s))); }
static int d_pthread_kill(pthread_t t, int s) { return l2d(pthread_kill(t, dsig(s))); }
static int d_threadid(pthread_t t, uint64_t *id) { (void)t; *id = syscall(SYS_gettid); return 0; }
static int d_guard(pthread_attr_t *a, size_t n) { return pthread_attr_setguardsize(a, n); }
static int d_stacksize(pthread_attr_t *a, size_t n) { return pthread_attr_setstacksize(a, n < 1 << 20 ? 1 << 20 : n); }
static int d_ulock_wait2(uint32_t op, uint32_t *addr, uint64_t val, uint64_t ns, uint64_t v2) {
  (void)v2; (void)op;
  struct timespec t = {ns / 1000000000ull, ns % 1000000000ull};
  if (syscall(SYS_futex, addr, FUTEX_WAIT_PRIVATE, (uint32_t)val, ns ? &t : NULL, NULL, 0) == 0 || errno == EAGAIN) return 0;
  return -l2d(errno);
}
static int d_ulock_wake(uint32_t op, uint32_t *addr, uint64_t v) {
  (void)v;
  long n = syscall(SYS_futex, addr, FUTEX_WAKE_PRIVATE, op & 0x100 ? INT_MAX : 1, NULL, NULL, 0);
  return n > 0 ? 0 : -2;
}
static void d_exit(int c) { T("exit(%d)", c); exit(c); }
static void d_abort(void) { abort(); }

// ---------------------------------------------------------------- sockets
static socklen_t to_linux(const uint8_t *d, socklen_t n, struct sockaddr_storage *l) {
  memset(l, 0, sizeof *l);
  memcpy(l, d, n);
  l->ss_family = d[1] == 30 ? AF_INET6 : d[1];
  return n;
}
static void to_darwin(const struct sockaddr_storage *l, socklen_t have, uint8_t *d, socklen_t *n) {
  if (!d || !n) return;
  uint8_t t[sizeof *l];
  memcpy(t, l, sizeof t);
  t[0] = have;
  t[1] = l->ss_family == AF_INET6 ? 30 : l->ss_family;
  memcpy(d, t, *n < have ? *n : have);
  *n = have;
}
static int dfam(int f) { return f == 30 ? AF_INET6 : f; }
static int d_socket(int f, int t, int p) { int r = socket(dfam(f), t, p); T("socket(%d,%d,%d) = %d", f, t, p, r); return ret(r); }
static int d_bind(int s, const uint8_t *a, socklen_t n) { struct sockaddr_storage l; n = to_linux(a, n, &l); return ret(bind(s, (void *)&l, n)); }
static int d_connect(int s, const uint8_t *a, socklen_t n) { struct sockaddr_storage l; n = to_linux(a, n, &l); return ret(connect(s, (void *)&l, n)); }
static int d_listen(int s, int b) { return ret(listen(s, b)); }
static int d_accept(int s, uint8_t *a, socklen_t *n) {
  struct sockaddr_storage l; socklen_t ln = sizeof l;
  int r = accept(s, (void *)&l, &ln);
  if (r >= 0) to_darwin(&l, ln, a, n);
  return ret(r);
}
static int d_getsockname(int s, uint8_t *a, socklen_t *n) {
  struct sockaddr_storage l; socklen_t ln = sizeof l;
  int r = getsockname(s, (void *)&l, &ln);
  if (!r) to_darwin(&l, ln, a, n);
  return ret(r);
}
static int sockopt(int level, int name, int *ll, int *ln) {
  if (level == 0xffff) {
    *ll = SOL_SOCKET;
    switch (name) {
      case 0x4: *ln = SO_REUSEADDR; return 1; case 0x8: *ln = SO_KEEPALIVE; return 1; case 0x1001: *ln = SO_SNDBUF; return 1;
      case 0x1002: *ln = SO_RCVBUF; return 1; case 0x1007: *ln = SO_ERROR; return 1; case 0x200: *ln = SO_REUSEPORT; return 1;
      case 0x1022: return 0; // SO_NOSIGPIPE: MSG_NOSIGNAL below
    }
  } else if (level == IPPROTO_TCP) {
    *ll = IPPROTO_TCP;
    switch (name) { case 1: *ln = TCP_NODELAY; return 1; case 0x10: *ln = TCP_KEEPIDLE; return 1;
      case 0x101: *ln = TCP_KEEPINTVL; return 1; case 0x102: *ln = TCP_KEEPCNT; return 1; }
  } else if (level == IPPROTO_IPV6 && name == 27) { *ll = IPPROTO_IPV6; *ln = IPV6_V6ONLY; return 1; }
  T("setsockopt(%#x, %#x): ignored", level, name);
  return 0;
}
static int d_setsockopt(int s, int level, int name, const void *v, socklen_t n) {
  int ll, ln;
  return sockopt(level, name, &ll, &ln) ? ret(setsockopt(s, ll, ln, v, n)) : 0;
}
static int d_getsockopt(int s, int level, int name, int *v, socklen_t *n) {
  int ll, ln;
  if (!sockopt(level, name, &ll, &ln)) die("getsockopt(%#x, %#x)", level, name);
  int r = getsockopt(s, ll, ln, v, n);
  if (!r && ln == SO_ERROR) *v = l2d(*v);
  return ret(r);
}
static long d_sendto(int s, const void *b, size_t n, int f, const uint8_t *a, socklen_t an) {
  struct sockaddr_storage l;
  if (a) an = to_linux(a, an, &l);
  long r = sendto(s, b, n, (f & 3) | MSG_NOSIGNAL, a ? (void *)&l : NULL, a ? an : 0);
  if (r > 0) logline("send         socket=%d -> %ld bytes", s, r);
  return ret(r);
}
static long d_recvfrom(int s, void *b, size_t n, int f, uint8_t *a, socklen_t *an) {
  struct sockaddr_storage l; socklen_t ln = sizeof l;
  long r = recvfrom(s, b, n, f & 3, (void *)&l, &ln);
  if (r >= 0) to_darwin(&l, ln, a, an);
  return ret(r);
}
static int d_shutdown(int s, int h) { return ret(shutdown(s, h)); }
static int d_poll(struct pollfd *p, unsigned n, int t) { return ret(poll(p, n, t)); }
static int d_pipe(int *p) { return ret(pipe(p)); }

// ---------------------------------------------------------------- kqueue
struct dkevent { uintptr_t ident; int16_t filter; uint16_t flags; uint32_t fflags; intptr_t data; void *udata; };
enum { F_READ = -1, F_WRITE = -2, F_USER = -10, E_ADD = 1, E_DELETE = 2, E_ONESHOT = 0x10, E_CLEAR = 0x20 };
struct reg { struct dkevent e; int fired; };
static struct kq { int fd; pthread_mutex_t mu; struct reg r[4096]; int n; } kqs[8];
static int nkq;
static int d_kqueue(void) {
  if (nkq == 8) die("too many kqueues");
  struct kq *k = &kqs[nkq++];
  pthread_mutex_init(&k->mu, NULL);
  return ret(k->fd = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC));
}
static int d_kevent(int fd, const struct dkevent *ch, int nch, struct dkevent *ev, int nev, const struct timespec *ts) {
  struct kq *k = NULL;
  for (int i = 0; i < nkq; i++) if (kqs[i].fd == fd) k = &kqs[i];
  if (!k) die("kevent: %d is not a kqueue", fd);
  pthread_mutex_lock(&k->mu);
  for (int i = 0; i < nch; i++) {
    struct dkevent c = ch[i];
    if (c.filter != F_READ && c.filter != F_WRITE && c.filter != F_USER) die("kevent filter %d", c.filter);
    int j = 0;
    while (j < k->n && !(k->r[j].e.ident == c.ident && k->r[j].e.filter == c.filter)) j++;
    if (c.flags & E_DELETE) { if (j < k->n) k->r[j] = k->r[--k->n]; continue; }
    if (c.flags & E_ADD) {
      if (j == k->n) { if (k->n == 4096) die("too many events"); k->n++; k->r[j].fired = 0; }
      k->r[j].e = c;
    }
    if (c.filter == F_USER && (c.fflags & 0x01000000)) {
      if (j >= k->n) die("trigger of an unknown event");
      k->r[j].fired = 1;
      k->r[j].e.udata = c.udata;
      if (write(k->fd, &(uint64_t){1}, 8) < 0 && errno != EAGAIN) die("eventfd");
    }
  }
  if (nev == 0) { pthread_mutex_unlock(&k->mu); return 0; }
  static __thread struct pollfd p[4097];
  static __thread struct dkevent who[4097];
  int n = 1;
  p[0] = (struct pollfd){k->fd, POLLIN, 0};
  for (int i = 0; i < k->n; i++) if (k->r[i].e.filter != F_USER) {
    p[n] = (struct pollfd){(int)k->r[i].e.ident, k->r[i].e.filter == F_READ ? POLLIN : POLLOUT, 0};
    who[n++] = k->r[i].e;
  }
  pthread_mutex_unlock(&k->mu);
  int r = ppoll(p, n, ts, NULL);
  if (r < 0) return ret(r);
  pthread_mutex_lock(&k->mu);
  int out = 0;
  if (p[0].revents) { uint64_t v; if (read(k->fd, &v, 8) < 0 && errno != EAGAIN) die("eventfd"); }
  for (int i = 0; i < k->n && out < nev; i++) if (k->r[i].e.filter == F_USER && k->r[i].fired) {
    k->r[i].fired = 0;
    ev[out++] = k->r[i].e;
  }
  for (int i = 1; i < n && out < nev; i++) if (p[i].revents) {
    int j = 0;
    while (j < k->n && !(k->r[j].e.ident == who[i].ident && k->r[j].e.filter == who[i].filter)) j++;
    if (j == k->n) continue;
    if (p[i].revents & POLLNVAL) { k->r[j] = k->r[--k->n]; continue; } // closing the socket removes it
    struct dkevent e = k->r[j].e;
    if (e.flags & E_ONESHOT) k->r[j] = k->r[--k->n];
    e.data = 1;
    ev[out++] = e;
  }
  pthread_mutex_unlock(&k->mu);
  return out;
}

// ---------------------------------------------------------------- thread-local variables
static uint8_t *tls_template; static size_t tls_init, tls_size;
static __thread uint8_t *tls_block;
__attribute__((used)) static void *tls_get(uint64_t *d) {
  if (!tls_block) {
    if (posix_memalign((void **)&tls_block, 64, tls_size)) die("out of memory");
    memset(tls_block, 0, tls_size);
    memcpy(tls_block, tls_template, tls_init);
  }
  return tls_block + d[2];
}
// The accessor keeps every register but rax, as the ABI for thread-local variables asks.
void tls_thunk(void);
__asm__(".text\ntls_thunk:\n push %rbp\n mov %rsp,%rbp\n push %rdi\n push %rsi\n push %rdx\n push %rcx\n push %r8\n push %r9\n push %r10\n push %r11\n"
        " sub $528,%rsp\n and $-32,%rsp\n"
        " vmovdqu %ymm0,0(%rsp)\n vmovdqu %ymm1,32(%rsp)\n vmovdqu %ymm2,64(%rsp)\n vmovdqu %ymm3,96(%rsp)\n vmovdqu %ymm4,128(%rsp)\n vmovdqu %ymm5,160(%rsp)\n"
        " vmovdqu %ymm6,192(%rsp)\n vmovdqu %ymm7,224(%rsp)\n vmovdqu %ymm8,256(%rsp)\n vmovdqu %ymm9,288(%rsp)\n vmovdqu %ymm10,320(%rsp)\n vmovdqu %ymm11,352(%rsp)\n"
        " vmovdqu %ymm12,384(%rsp)\n vmovdqu %ymm13,416(%rsp)\n vmovdqu %ymm14,448(%rsp)\n vmovdqu %ymm15,480(%rsp)\n"
        " call tls_get\n"
        " vmovdqu 0(%rsp),%ymm0\n vmovdqu 32(%rsp),%ymm1\n vmovdqu 64(%rsp),%ymm2\n vmovdqu 96(%rsp),%ymm3\n vmovdqu 128(%rsp),%ymm4\n vmovdqu 160(%rsp),%ymm5\n"
        " vmovdqu 192(%rsp),%ymm6\n vmovdqu 224(%rsp),%ymm7\n vmovdqu 256(%rsp),%ymm8\n vmovdqu 288(%rsp),%ymm9\n vmovdqu 320(%rsp),%ymm10\n vmovdqu 352(%rsp),%ymm11\n"
        " vmovdqu 384(%rsp),%ymm12\n vmovdqu 416(%rsp),%ymm13\n vmovdqu 448(%rsp),%ymm14\n vmovdqu 480(%rsp),%ymm15\n"
        " lea -64(%rbp),%rsp\n pop %r11\n pop %r10\n pop %r9\n pop %r8\n pop %rcx\n pop %rdx\n pop %rsi\n pop %rdi\n pop %rbp\n ret\n");

// ---------------------------------------------------------------- symbols
static const struct { const char *name; void *fn; } symbols[] = {
  {"___error", d_error}, {"_open", d_open}, {"_openat", d_openat}, {"_close$NOCANCEL", d_close}, {"_pwrite", d_pwrite},
  {"_pread", d_pread}, {"_preadv", d_preadv}, {"_pwritev", d_pwritev}, {"_read", d_read}, {"_write", d_write}, {"_readv", d_readv},
  {"_writev", d_writev}, {"_lseek", d_lseek}, {"_ftruncate", d_ftruncate}, {"_flock", d_flock}, {"_fsync", d_fsync}, {"_fcntl", d_fcntl},
  {"_fstat$INODE64", d_fstat}, {"_fstatat$INODE64", d_fstatat}, {"_faccessat", d_faccessat}, {"_unlinkat", d_unlinkat}, {"_mkdirat", d_mkdirat},
  {"_realpath$DARWIN_EXTSN", d_realpath}, {"_getcwd", d_getcwd}, {"_ioctl", d_ioctl}, {"_isatty", d_isatty}, {"_mmap", d_mmap}, {"_munmap", d_munmap},
  {"___bzero", d_bzero}, {"_malloc", malloc}, {"_free", free}, {"_clock_gettime", d_clock_gettime}, {"_clock_getres", d_clock_getres},
  {"_mach_continuous_time", d_continuous}, {"_mach_timebase_info", d_timebase}, {"_nanosleep", d_nanosleep}, {"_arc4random_buf", d_random},
  {"__NSGetExecutablePath", d_exepath}, {"_sysctlbyname", d_sysctl}, {"__availability_version_check", d_yes}, {"_sigaction", d_sigaction},
  {"_sigemptyset", d_sigemptyset}, {"_sigaltstack", d_zero}, {"_kill", d_kill}, {"_pthread_kill", d_pthread_kill}, {"_pthread_self", pthread_self},
  {"_pthread_create", pthread_create}, {"_pthread_detach", pthread_detach}, {"_pthread_attr_init", pthread_attr_init},
  {"_pthread_attr_destroy", pthread_attr_destroy}, {"_pthread_attr_setguardsize", d_guard}, {"_pthread_attr_setstacksize", d_stacksize},
  {"_pthread_threadid_np", d_threadid}, {"___ulock_wait2", d_ulock_wait2}, {"___ulock_wake", d_ulock_wake}, {"_exit", d_exit}, {"__exit", d_exit},
  {"_abort", d_abort}, {"_socket", d_socket}, {"_bind", d_bind}, {"_connect", d_connect}, {"_listen", d_listen}, {"_accept", d_accept},
  {"_getsockname", d_getsockname}, {"_setsockopt", d_setsockopt}, {"_getsockopt", d_getsockopt}, {"_sendto", d_sendto}, {"_recvfrom", d_recvfrom},
  {"_shutdown", d_shutdown}, {"_poll", d_poll}, {"_pipe", d_pipe}, {"_kqueue", d_kqueue}, {"_kevent", d_kevent}, {"__tlv_bootstrap", tls_thunk},
};

// Anything else stops the run: an import that is not emulated must never pass silently.
static void missing(const char *name) { die("%s is not emulated", name); }
static void *stub(const char *name) {
  static uint8_t *page; static size_t used;
  if (!page) page = mmap(NULL, 1 << 16, PROT_READ | PROT_WRITE | PROT_EXEC, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
  uint8_t *c = page + used;
  used += 32;
  const char *n = strdup(name);
  void *m = missing;
  memcpy(c, "\x48\xbf", 2); memcpy(c + 2, &n, 8);        // mov rdi, name
  memcpy(c + 10, "\x48\xb8", 2); memcpy(c + 12, &m, 8);  // mov rax, missing
  memcpy(c + 20, "\xff\xd0", 2);                         // call rax
  return c;
}
static void *resolve(const char *name) {
  for (size_t i = 0; i < sizeof symbols / sizeof *symbols; i++) if (!strcmp(symbols[i].name, name)) return symbols[i].fn;
  return stub(name);
}

// ---------------------------------------------------------------- Mach-O
static uint64_t seg_addr[16]; static int nseg;
static uint64_t uleb(const uint8_t **p) {
  uint64_t v = 0; int s = 0;
  do { v |= (uint64_t)(**p & 0x7f) << s; s += 7; } while (*(*p)++ & 0x80);
  return v;
}
static void bind_all(const uint8_t *p, size_t len) {
  const uint8_t *end = p + len;
  uint64_t at = 0; const char *name = ""; int64_t addend = 0;
#define BIND() do { *(uint64_t *)at = (uint64_t)resolve(name) + addend; at += 8; } while (0)
  while (p < end) {
    uint8_t op = *p & 0xf0, imm = *p & 0x0f;
    p++;
    switch (op) {
      case 0x00: case 0x10: case 0x30: case 0x50: break;           // done, dylib ordinals, type
      case 0x20: uleb(&p); break;
      case 0x40: name = (const char *)p; p += strlen(name) + 1; break;
      case 0x60: { const uint8_t *q = p; while (*q++ & 0x80); addend = (int64_t)uleb(&p); (void)q; break; }
      case 0x70: at = seg_addr[imm] + uleb(&p); break;
      case 0x80: at += uleb(&p); break;
      case 0x90: BIND(); break;
      case 0xA0: BIND(); at += uleb(&p); break;
      case 0xB0: BIND(); at += imm * 8; break;
      case 0xC0: { uint64_t c = uleb(&p), skip = uleb(&p); while (c--) { BIND(); at += skip; } break; }
      default: die("bind opcode %#x", op);
    }
  }
}
static struct { int argc; char **argv, **envp; int (*entry)(int, char **, char **, char **); } start;
static void *run(void *x) {
  (void)x;
  char *apple[] = {exe_path, NULL};
  exit(start.entry(start.argc, start.argv, start.envp, apple));
}

int main(int argc, char **argv, char **envp) {
  if (argc < 2) die("usage: machorun <x86_64 Mach-O> [arguments]");
  trace = getenv("MACHORUN_TRACE") != NULL;
  if (getenv("DRIVE_LOG") && (log_fd = open(getenv("DRIVE_LOG"), O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0600)) < 0) die("DRIVE_LOG");
  if (!realpath(argv[1], exe_path)) die("%s: %s", argv[1], strerror(errno));
  int fd = open(exe_path, O_RDONLY | O_CLOEXEC);
  struct stat st;
  if (fd < 0 || fstat(fd, &st)) die("cannot open %s", exe_path);
  const uint8_t *f = mmap(NULL, st.st_size, PROT_READ, MAP_PRIVATE, fd, 0);
  const uint32_t *h = (const uint32_t *)f;
  if (f == MAP_FAILED || h[0] != 0xfeedfacf || h[1] != 0x01000007 || h[3] != 2) die("not an x86_64 Mach-O executable");
  const uint32_t *dyld = NULL; uint64_t entry = 0, text = 0, tbss = 0;
  const uint8_t *c = f + 32;
  for (uint32_t i = 0; i < h[4]; i++) {
    uint32_t cmd = ((uint32_t *)c)[0], size = ((uint32_t *)c)[1];
    if (cmd == 0x19) {
      uint64_t va, vs, fo, fs;
      memcpy(&va, c + 24, 8); memcpy(&vs, c + 32, 8); memcpy(&fo, c + 40, 8); memcpy(&fs, c + 48, 8);
      uint32_t prot = ((uint32_t *)c)[15], ns = ((uint32_t *)c)[16];
      seg_addr[nseg++] = va;
      if (prot) {
        size_t n = (vs + 4095) & ~4095ull;
        if (mmap((void *)va, n, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED_NOREPLACE, -1, 0) != (void *)va) die("cannot map %#lx", va);
        memcpy((void *)va, f + fo, fs);
        if (!strcmp((char *)c + 8, "__TEXT")) { text = va; if (mprotect((void *)va, n, PROT_READ | PROT_EXEC)) die("mprotect"); }
      }
      for (uint32_t j = 0; j < ns; j++) {
        const uint8_t *s = c + 72 + 80 * j;
        uint64_t sa, sz; memcpy(&sa, s + 32, 8); memcpy(&sz, s + 40, 8);
        uint8_t type = s[64];
        if (type == 0x11) { tls_template = (uint8_t *)sa; tls_init = sz; tls_size = tbss = sz; }
        if (type == 0x12) { if (!tls_template) { tls_template = (uint8_t *)sa; tbss = 0; } tls_size = sa + sz - (uint64_t)tls_template; }
      }
    } else if (cmd == 0x80000022) dyld = (uint32_t *)c + 2;
    else if (cmd == 0x80000028) memcpy(&entry, c + 8, 8);
    c += size;
  }
  (void)tbss;
  if (!dyld || !entry || !text) die("unexpected layout");
  bind_all(f + dyld[2], dyld[3]);
  bind_all(f + dyld[6], dyld[7]);
  start.argc = argc - 1; start.argv = argv + 1; start.envp = envp;
  start.entry = (void *)(text + entry);
  pthread_attr_t a; pthread_t t;
  pthread_attr_init(&a);
  pthread_attr_setstacksize(&a, 64 << 20);
  if (pthread_create(&t, &a, run, NULL)) die("pthread_create");
  pthread_join(t, NULL);
  return 0;
}
