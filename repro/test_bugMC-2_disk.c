// A disk that can lose power, for running the unmodified `tigerbeetle` binary on it.
//
// Every `MOUNT=BACKING` argument exposes BACKING as one regular file at MOUNT (single-file FUSE,
// raw /dev/fuse protocol, mounted through the setuid `fusermount3` helper, no root needed).
//
// Contract, the same one a drive gives for O_DIRECT|O_DSYNC writes:
//   - a write is acknowledged only after all of its sectors are persistent;
//   - commands are served concurrently and share the bandwidth of the drive, sector by sector;
//   - on power loss, sectors that were already persistent stay, the rest of each unfinished write
//     is lost, and nothing is acknowledged any more. 4 KiB sectors are never torn themselves.
// The disk never corrupts, reorders, misdirects or drops an acknowledged write.
//
// All mounts share one power switch, i.e. the replicas lose power at the same instant.
//
// stdin:  "cut" power off | "quit" exit (also on EOF)
// stdout: "ready", then "cut <ns>" once no write is touching the backing files any more
// --log:  JSON lines with the last writes to the two WAL rings and what the power cut tore. The
//         log is only kept in memory until the end, so it does not slow the disk down.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/fuse.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/uio.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define SECTOR 4096
#define MAX_WRITE (1 << 20)
#define BUFFER (MAX_WRITE + 64 * 1024)
#define WORKERS 96
#define EVENTS (1 << 15)
#define DISKS 6

// Data file layout (`tigerbeetle inspect constants`) and `Header.Prepare` field offsets.
#define HEADERS_AT (96ull << 10)
#define HEADERS_SIZE (256ull << 10)
#define PREPARES_AT (HEADERS_AT + HEADERS_SIZE)
#define PREPARES_SIZE (1ull << 30)
#define HEADER_SIZE 256
#define HEADER_VIEW 104
#define HEADER_OP 224
#define HEADER_OPERATION 252

enum { EV_BEGIN, EV_END, EV_TORN };
enum { ZONE_OTHER, ZONE_HEADERS, ZONE_PREPARES };

struct event {
    int64_t at;
    uint8_t kind, zone;
    uint32_t sectors, persisted;
    uint64_t offset, op;
    uint32_t view;
    int64_t ops[16]; // Header sector: op of each entry, -1: valid reserved, -2: invalid.
};

struct disk {
    const char *mount;
    int fuse, backing;
    off_t size;
    pthread_mutex_t lock;
    int64_t free_at; // When the medium has finished the sectors accepted so far.
    struct event *events;
    atomic_uint events_count;
    atomic_int writes, writes_max;
};

static struct disk disks[DISKS];
static int disks_count;
static atomic_bool power_off;
static atomic_int persisting;
static int64_t sector_ns, latency_ns;

static int64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec * 1000000000ll + ts.tv_nsec;
}

static void sleep_until(int64_t at) {
    if (at - now_ns() < 2000) return;
    struct timespec ts = {at / 1000000000ll, at % 1000000000ll};
    while (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &ts, NULL) == EINTR) {}
}

static void die(const char *what) {
    perror(what);
    exit(1);
}

static void record(struct disk *d, int kind, uint64_t offset, uint32_t size, uint32_t persisted,
                   const uint8_t *data) {
    const bool headers = offset >= HEADERS_AT && offset < PREPARES_AT;
    const bool prepares = offset >= PREPARES_AT && offset < PREPARES_AT + PREPARES_SIZE;
    if (!headers && !prepares && kind != EV_TORN) return;
    struct event *e = &d->events[atomic_fetch_add(&d->events_count, 1) % EVENTS];
    e->at = now_ns();
    e->kind = kind;
    e->zone = headers ? ZONE_HEADERS : prepares ? ZONE_PREPARES : ZONE_OTHER;
    e->sectors = size / SECTOR;
    e->persisted = persisted;
    e->offset = offset;
    e->op = 0;
    e->view = 0;
    if (prepares) {
        memcpy(&e->op, data + HEADER_OP, 8);
        memcpy(&e->view, data + HEADER_VIEW, 4);
    }
    if (headers) {
        for (int i = 0; i < 16; i++) {
            const uint8_t *header = data + i * HEADER_SIZE;
            static const uint8_t zero[16];
            int64_t op;
            memcpy(&op, header + HEADER_OP, 8);
            e->ops[i] = header[HEADER_OPERATION] != 0 ? op
                        : memcmp(header, zero, 16) == 0 ? -2
                                                        : -1;
        }
    }
}

static void reply(struct disk *d, uint64_t unique, int error, const void *data, size_t size) {
    struct fuse_out_header out = {.len = sizeof(out) + size, .error = error, .unique = unique};
    struct iovec iov[2] = {{&out, sizeof(out)}, {(void *)data, size}};
    if (writev(d->fuse, iov, size ? 2 : 1) < 0 && errno != ENOENT && errno != ENODEV) die("reply");
}

static void write_sectors(struct disk *d, uint64_t unique, const struct fuse_write_in *in) {
    const uint8_t *data = (const uint8_t *)(in + 1);
    uint32_t persisted = 0;
    const uint32_t sectors = (in->size + SECTOR - 1) / SECTOR;

    const int writes = atomic_fetch_add(&d->writes, 1) + 1;
    int max = atomic_load(&d->writes_max);
    while (writes > max && !atomic_compare_exchange_weak(&d->writes_max, &max, writes)) {}

    record(d, EV_BEGIN, in->offset, in->size, 0, data);
    int64_t at = now_ns() + latency_ns;
    for (; persisted < sectors; persisted++) {
        if (sector_ns) {
            pthread_mutex_lock(&d->lock);
            if (d->free_at < at) d->free_at = at;
            at = d->free_at += sector_ns;
            pthread_mutex_unlock(&d->lock);
        }
        sleep_until(at);

        atomic_fetch_add(&persisting, 1);
        if (atomic_load(&power_off)) {
            atomic_fetch_sub(&persisting, 1);
            break;
        }
        const off_t offset = persisted * (off_t)SECTOR;
        const size_t size = in->size - offset < SECTOR ? in->size - offset : SECTOR;
        if (pwrite(d->backing, data + offset, size, in->offset + offset) != (ssize_t)size) {
            die("pwrite");
        }
        atomic_fetch_sub(&persisting, 1);
    }
    atomic_fetch_sub(&d->writes, 1);

    if (persisted < sectors) {
        record(d, EV_TORN, in->offset, in->size, persisted, data);
        return; // Lost power: never acknowledged.
    }
    record(d, EV_END, in->offset, in->size, persisted, data);
    if (atomic_load(&power_off)) return;
    struct fuse_write_out out = {.size = in->size};
    reply(d, unique, 0, &out, sizeof(out));
}

static void attributes(struct disk *d, struct fuse_attr *attr) {
    struct stat st;
    if (fstat(d->backing, &st)) die("fstat");
    memset(attr, 0, sizeof(*attr));
    attr->ino = 1;
    attr->size = st.st_size;
    attr->blocks = st.st_blocks;
    attr->mode = S_IFREG | 0600;
    attr->nlink = 1;
    attr->uid = getuid();
    attr->gid = getgid();
    attr->blksize = SECTOR;
}

static void *serve(void *arg) {
    struct disk *d = arg;
    uint8_t *raw = NULL;
    if (posix_memalign((void **)&raw, SECTOR, BUFFER)) die("posix_memalign");
    uint8_t *read_buffer = NULL;
    if (posix_memalign((void **)&read_buffer, SECTOR, MAX_WRITE)) die("posix_memalign");

    for (;;) {
        const ssize_t size = read(d->fuse, raw, BUFFER);
        if (size < 0) {
            if (errno == EINTR || errno == EAGAIN || errno == ENOENT) continue;
            return NULL; // ENODEV: unmounted.
        }
        const struct fuse_in_header *in = (void *)raw;
        const void *body = in + 1;
        if (atomic_load(&power_off)) continue; // Dead disk.

        switch (in->opcode) {
        case FUSE_INIT: {
            const struct fuse_init_in *init = body;
            struct fuse_init_out out = {
                .major = FUSE_KERNEL_VERSION,
                .minor = FUSE_KERNEL_MINOR_VERSION,
                .max_readahead = 0,
                .flags = init->flags & (FUSE_ASYNC_READ | FUSE_BIG_WRITES | FUSE_ASYNC_DIO |
                                        FUSE_MAX_PAGES),
                .max_background = 512,
                .congestion_threshold = 512,
                .max_write = MAX_WRITE,
                .time_gran = 1,
                .max_pages = MAX_WRITE / SECTOR,
            };
            if (!(out.flags & FUSE_ASYNC_DIO) || !(out.flags & FUSE_MAX_PAGES)) {
                fprintf(stderr, "kernel lacks async direct I/O or 1 MiB requests\n");
                exit(1);
            }
            reply(d, in->unique, 0, &out, sizeof(out));
            break;
        }
        case FUSE_GETATTR:
        case FUSE_SETATTR: {
            struct fuse_attr_out out = {0};
            attributes(d, &out.attr);
            reply(d, in->unique, 0, &out, sizeof(out));
            break;
        }
        case FUSE_OPEN: {
            struct fuse_open_out out = {.open_flags = FOPEN_DIRECT_IO};
            reply(d, in->unique, 0, &out, sizeof(out));
            break;
        }
        case FUSE_READ: {
            const struct fuse_read_in *op = body;
            const ssize_t got = pread(d->backing, read_buffer, op->size, op->offset);
            if (got < 0) die("pread");
            reply(d, in->unique, 0, read_buffer, got);
            break;
        }
        case FUSE_WRITE:
            write_sectors(d, in->unique, body);
            break;
        case FUSE_STATFS: {
            struct fuse_statfs_out out = {.st = {.bsize = SECTOR, .frsize = SECTOR,
                                                 .blocks = 1 << 28, .bfree = 1 << 27,
                                                 .bavail = 1 << 27, .namelen = 255}};
            reply(d, in->unique, 0, &out, sizeof(out));
            break;
        }
        case FUSE_FSYNC: // Acknowledged writes are already persistent.
        case FUSE_FLUSH:
        case FUSE_RELEASE:
        case FUSE_DESTROY:
            reply(d, in->unique, 0, NULL, 0);
            break;
        case FUSE_FORGET:
        case FUSE_BATCH_FORGET:
        case FUSE_INTERRUPT:
            break;
        default:
            reply(d, in->unique, -ENOSYS, NULL, 0);
        }
    }
}

static int mount_file(const char *path) {
    int pair[2];
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, pair)) die("socketpair");
    const pid_t pid = fork();
    if (pid < 0) die("fork");
    if (pid == 0) {
        char fd[16];
        close(pair[1]);
        snprintf(fd, sizeof(fd), "%d", pair[0]);
        setenv("_FUSE_COMMFD", fd, 1);
        execlp("fusermount3", "fusermount3", "-o", "rw,nosuid,nodev,fsname=powerdisk", "--", path,
               NULL);
        die("fusermount3");
    }
    close(pair[0]);
    char byte, control[CMSG_SPACE(sizeof(int))];
    struct iovec iov = {&byte, 1};
    struct msghdr msg = {.msg_iov = &iov, .msg_iovlen = 1, .msg_control = control,
                         .msg_controllen = sizeof(control)};
    const ssize_t got = recvmsg(pair[1], &msg, 0);
    struct cmsghdr *cmsg = got > 0 ? CMSG_FIRSTHDR(&msg) : NULL;
    if (!cmsg || cmsg->cmsg_type != SCM_RIGHTS) {
        fprintf(stderr, "fusermount3 failed for %s\n", path);
        exit(1);
    }
    int fuse;
    memcpy(&fuse, CMSG_DATA(cmsg), sizeof(fuse));
    fcntl(fuse, F_SETFD, FD_CLOEXEC);
    close(pair[1]);
    waitpid(pid, NULL, 0);
    return fuse;
}

static void dump(const char *path, int64_t cut_at) {
    FILE *f = fopen(path, "w");
    if (!f) die(path);
    for (int i = 0; i < disks_count; i++) {
        struct disk *d = &disks[i];
        fprintf(f, "{\"disk\":%d,\"ev\":\"summary\",\"writes_concurrent_max\":%d,\"cut\":%s}\n", i,
                atomic_load(&d->writes_max), cut_at ? "true" : "false");
        const unsigned count = atomic_load(&d->events_count);
        for (unsigned n = count > EVENTS ? count - EVENTS : 0; n < count; n++) {
            const struct event *e = &d->events[n % EVENTS];
            fprintf(f, "{\"disk\":%d,\"us\":%.1f,\"ev\":\"%s\",", i,
                    (e->at - (cut_at ? cut_at : now_ns())) / 1e3,
                    e->kind == EV_BEGIN ? "begin" : e->kind == EV_END ? "end" : "torn");
            fprintf(f, "\"persisted\":%u,\"sectors\":%u,", e->persisted, e->sectors);
            if (e->zone == ZONE_PREPARES) {
                fprintf(f, "\"zone\":\"prepares\",\"slot\":%llu,\"op\":%llu,\"view\":%u}\n",
                        (unsigned long long)((e->offset - PREPARES_AT) >> 20),
                        (unsigned long long)e->op, e->view);
            } else if (e->zone == ZONE_HEADERS) {
                fprintf(f, "\"zone\":\"headers\",\"slot\":%llu,\"ops\":[",
                        (unsigned long long)((e->offset - HEADERS_AT) / HEADER_SIZE));
                for (int k = 0; k < 16; k++) {
                    fprintf(f, "%s%lld", k ? "," : "", (long long)e->ops[k]);
                }
                fprintf(f, "]}\n");
            } else {
                fprintf(f, "\"zone\":\"other\",\"offset\":%llu}\n", (unsigned long long)e->offset);
            }
        }
    }
    if (fclose(f)) die("fclose");
}

int main(int argc, char **argv) {
    const char *log = NULL;
    for (int i = 1; i < argc; i++) {
        char *value = strchr(argv[i], '=');
        if (!value) goto usage;
        *value++ = 0;
        if (!strcmp(argv[i], "--log")) {
            log = value;
        } else if (!strcmp(argv[i], "--bandwidth-mib")) { // 0: as fast as the backing file.
            const int64_t mib = atoll(value);
            sector_ns = mib ? 1000000000ll / (mib * (1 << 20) / SECTOR) : 0;
        } else if (!strcmp(argv[i], "--latency-us")) {
            latency_ns = atoll(value) * 1000;
        } else if (disks_count < DISKS) {
            struct disk *d = &disks[disks_count++];
            d->mount = argv[i];
            d->backing = open(value, O_RDWR | O_CLOEXEC);
            if (d->backing < 0) die(value);
            pthread_mutex_init(&d->lock, NULL);
            d->events = calloc(EVENTS, sizeof(struct event));
        } else {
            goto usage;
        }
    }
    if (!disks_count) goto usage;

    for (int i = 0; i < disks_count; i++) {
        disks[i].fuse = mount_file(disks[i].mount);
        for (int n = 0; n < WORKERS; n++) {
            pthread_t thread;
            if (pthread_create(&thread, NULL, serve, &disks[i])) die("pthread_create");
        }
    }
    puts("ready");
    fflush(stdout);

    int64_t cut_at = 0;
    char line[64];
    while (fgets(line, sizeof(line), stdin)) {
        if (!strncmp(line, "cut", 3) && !cut_at) {
            atomic_store(&power_off, true);
            cut_at = now_ns();
            while (atomic_load(&persisting)) usleep(10);
            printf("cut %lld\n", (long long)cut_at);
            fflush(stdout);
        } else if (!strncmp(line, "quit", 4)) {
            break;
        }
    }
    if (cut_at) usleep(300 * 1000); // Let the workers notice the cut and record what they lost.
    if (log) dump(log, cut_at);
    _exit(0); // Aborts the FUSE connections; the driver unmounts.

usage:
    fprintf(stderr, "usage: disk [--log=F] [--bandwidth-mib=N] [--latency-us=N] MOUNT=BACKING..\n");
    return 2;
}
