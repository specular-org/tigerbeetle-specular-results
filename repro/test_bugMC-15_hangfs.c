// hangfs: a one-directory passthrough FUSE file system whose data I/O can stop completing.
//
// It stands in for a storage device that stops answering: the process above it keeps running and its
// network works, but reads and writes of the data file neither complete nor return an error. It needs
// no root (it mounts through fusermount3) and it changes nothing in the program under test.
//
// usage: hangfs <backing-directory> <mount-point>
//
// Commands on stdin, one per line, each answered by one line on stdout:
//   hang         from now on hold every READ, WRITE and FSYNC, without an answer
//   delay <ms>   answer every READ, WRITE and FSYNC <ms> later (a slow disk)
//   error        answer every READ, WRITE and FSYNC with EIO (a disk that fails politely)
//   release      answer everything that is held, and serve new I/O at once again
//   stats        only print the counters
//
// Everything else (open, stat, unlink, ...) is always served at once.

#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/fuse.h>
#include <poll.h>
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

#define IO_MAX (1u << 20)
#define REQUEST_MAX (IO_MAX + 65536)
#define NODES_MAX 512

enum mode { NORMAL, HANG, DELAY, ERROR };

struct held {
    struct held *next;
    uint64_t ready_ns; // UINT64_MAX: not until "release".
    size_t size;
    char request[];
};

static int fuse_fd = -1, backing_fd = -1;
static char *nodes[NODES_MAX]; // Node id = index + 2; node id 1 is the root directory.
static enum mode mode = NORMAL;
static uint64_t delay_ns = 0;
static struct held *held_head = NULL, **held_tail = &held_head;
static uint64_t served = 0, failed = 0, holding = 0;
static char io_buffer[IO_MAX];

static uint64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}

static void die(const char *what) {
    fprintf(stderr, "hangfs: %s: %s\n", what, strerror(errno));
    exit(1);
}

static void reply(uint64_t unique, int error, const void *data, size_t size) {
    struct fuse_out_header header = {
        .len = (uint32_t)(sizeof header + (error ? 0 : size)), .error = -error, .unique = unique};
    struct iovec iov[2] = {{&header, sizeof header}, {(void *)data, size}};
    // ENOENT: the request was interrupted, and nobody waits for the answer.
    if (writev(fuse_fd, iov, error || !size ? 1 : 2) < 0 && errno != ENOENT) die("reply");
}

static uint64_t node_for(const char *name) {
    int vacant = -1;
    for (int i = 0; i < NODES_MAX; i++) {
        if (nodes[i] && strcmp(nodes[i], name) == 0) return (uint64_t)i + 2;
        if (!nodes[i] && vacant < 0) vacant = i;
    }
    if (vacant < 0) { errno = ENFILE; die("too many files"); }
    nodes[vacant] = strdup(name);
    return (uint64_t)vacant + 2;
}

static int node_stat(uint64_t node, struct stat *st) {
    if (node == 1) return fstat(backing_fd, st);
    return fstatat(backing_fd, nodes[node - 2], st, AT_SYMLINK_NOFOLLOW);
}

static void attr_from(uint64_t node, const struct stat *st, struct fuse_attr *attr) {
    *attr = (struct fuse_attr){.ino = node, .size = (uint64_t)st->st_size,
        .blocks = (uint64_t)st->st_blocks, .atime = (uint64_t)st->st_atim.tv_sec,
        .mtime = (uint64_t)st->st_mtim.tv_sec, .ctime = (uint64_t)st->st_ctim.tv_sec,
        .mode = st->st_mode, .nlink = (uint32_t)st->st_nlink, .uid = st->st_uid,
        .gid = st->st_gid, .blksize = 4096};
}

static int entry_for(const char *name, struct fuse_entry_out *entry) {
    struct stat st;
    if (fstatat(backing_fd, name, &st, AT_SYMLINK_NOFOLLOW) < 0) return errno;
    *entry = (struct fuse_entry_out){.nodeid = node_for(name)};
    attr_from(entry->nodeid, &st, &entry->attr);
    return 0;
}

static void serve_io(const char *request, int error) {
    const struct fuse_in_header *in = (const void *)request;
    const void *body = in + 1;
    if (error) {
        failed++;
        reply(in->unique, error, NULL, 0);
        return;
    }
    served++;
    if (in->opcode == FUSE_READ) {
        const struct fuse_read_in *read_in = body;
        ssize_t n = pread((int)read_in->fh, io_buffer, read_in->size, (off_t)read_in->offset);
        reply(in->unique, n < 0 ? errno : 0, io_buffer, n < 0 ? 0 : (size_t)n);
    } else if (in->opcode == FUSE_WRITE) {
        const struct fuse_write_in *write_in = body;
        ssize_t n = pwrite((int)write_in->fh, write_in + 1, write_in->size, (off_t)write_in->offset);
        struct fuse_write_out out = {.size = n < 0 ? 0 : (uint32_t)n};
        reply(in->unique, n < 0 ? errno : 0, &out, sizeof out);
    } else {
        reply(in->unique, 0, NULL, 0); // FSYNC: this file system does not model power loss.
    }
}

static void handle(const char *request, size_t size) {
    const struct fuse_in_header *in = (const void *)request;
    const void *body = in + 1;
    const char *name = body;
    struct stat st;
    int error = 0;

    switch (in->opcode) {
    case FUSE_READ:
    case FUSE_WRITE:
    case FUSE_FSYNC:
        if (mode == HANG || mode == DELAY) {
            struct held *held = malloc(sizeof *held + size);
            held->next = NULL;
            held->ready_ns = mode == HANG ? UINT64_MAX : now_ns() + delay_ns;
            held->size = size;
            memcpy(held->request, request, size);
            *held_tail = held;
            held_tail = &held->next;
            holding++;
        } else {
            serve_io(request, mode == ERROR ? EIO : 0);
        }
        return;
    case FUSE_INIT: {
        const struct fuse_init_in *init = body;
        struct fuse_init_out out = {.major = FUSE_KERNEL_VERSION,
            .minor = init->minor < FUSE_KERNEL_MINOR_VERSION ? init->minor
                                                              : FUSE_KERNEL_MINOR_VERSION,
            .max_readahead = init->max_readahead,
            .flags = init->flags & (FUSE_ASYNC_READ | FUSE_BIG_WRITES | FUSE_ASYNC_DIO |
                                    FUSE_MAX_PAGES | FUSE_PARALLEL_DIROPS),
            .max_background = 1024, .congestion_threshold = 768, .max_write = IO_MAX,
            .time_gran = 1, .max_pages = IO_MAX / 4096};
        reply(in->unique, 0, &out, sizeof out);
        return;
    }
    case FUSE_LOOKUP: {
        struct fuse_entry_out entry;
        error = entry_for(name, &entry);
        reply(in->unique, error, &entry, sizeof entry);
        return;
    }
    case FUSE_SETATTR: {
        const struct fuse_setattr_in *setattr = body;
        if ((setattr->valid & FATTR_SIZE) && in->nodeid != 1) {
            int fd = openat(backing_fd, nodes[in->nodeid - 2], O_WRONLY);
            if (fd < 0 || ftruncate(fd, (off_t)setattr->size) < 0) error = errno;
            if (fd >= 0) close(fd);
            if (error) { reply(in->unique, error, NULL, 0); return; }
        }
    } // fallthrough
    case FUSE_GETATTR: {
        struct fuse_attr_out out = {0};
        if (node_stat(in->nodeid, &st) < 0) error = errno;
        else attr_from(in->nodeid, &st, &out.attr);
        reply(in->unique, error, &out, sizeof out);
        return;
    }
    case FUSE_OPEN: {
        const struct fuse_open_in *open_in = body;
        struct fuse_open_out out = {0};
        int fd = openat(backing_fd, nodes[in->nodeid - 2], (int)(open_in->flags & O_ACCMODE));
        out.fh = (uint64_t)fd;
        reply(in->unique, fd < 0 ? errno : 0, &out, sizeof out);
        return;
    }
    case FUSE_CREATE: {
        const struct fuse_create_in *create_in = body;
        struct { struct fuse_entry_out entry; struct fuse_open_out open; } out = {0};
        name = (const char *)(create_in + 1);
        int fd = openat(backing_fd, name,
            (int)(create_in->flags & (O_ACCMODE | O_EXCL | O_TRUNC)) | O_CREAT, create_in->mode);
        error = fd < 0 ? errno : entry_for(name, &out.entry);
        out.open.fh = (uint64_t)fd;
        reply(in->unique, error, &out, sizeof out);
        return;
    }
    case FUSE_UNLINK:
        if (unlinkat(backing_fd, name, 0) < 0) error = errno;
        for (int i = 0; !error && i < NODES_MAX; i++) {
            if (nodes[i] && strcmp(nodes[i], name) == 0) { free(nodes[i]); nodes[i] = NULL; }
        }
        reply(in->unique, error, NULL, 0);
        return;
    case FUSE_RELEASE:
        close((int)((const struct fuse_release_in *)body)->fh);
        reply(in->unique, 0, NULL, 0);
        return;
    case FUSE_STATFS: {
        struct statvfs vfs;
        struct fuse_statfs_out out = {0};
        if (fstatvfs(backing_fd, &vfs) < 0) error = errno;
        else out.st = (struct fuse_kstatfs){.blocks = vfs.f_blocks, .bfree = vfs.f_bfree,
            .bavail = vfs.f_bavail, .files = vfs.f_files, .ffree = vfs.f_ffree,
            .bsize = (uint32_t)vfs.f_bsize, .namelen = 255, .frsize = (uint32_t)vfs.f_frsize};
        reply(in->unique, error, &out, sizeof out);
        return;
    }
    case FUSE_FALLOCATE: {
        const struct fuse_fallocate_in *fa = body;
        if (fallocate((int)fa->fh, (int)fa->mode, (off_t)fa->offset, (off_t)fa->length) < 0)
            error = errno;
        reply(in->unique, error, NULL, 0);
        return;
    }
    case FUSE_OPENDIR: {
        struct fuse_open_out out = {0};
        reply(in->unique, 0, &out, sizeof out);
        return;
    }
    case FUSE_FLUSH: case FUSE_ACCESS: case FUSE_READDIR: case FUSE_RELEASEDIR: case FUSE_FSYNCDIR:
        reply(in->unique, 0, NULL, 0);
        return;
    case FUSE_FORGET: case FUSE_BATCH_FORGET: case FUSE_INTERRUPT: case FUSE_DESTROY:
        return; // No answer is expected. A stuck device does not react to an interrupt either.
    default:
        reply(in->unique, ENOSYS, NULL, 0);
        return;
    }
}

static void serve_held(int everything) {
    while (held_head && (everything || held_head->ready_ns <= now_ns())) {
        struct held *held = held_head;
        held_head = held->next;
        if (!held_head) held_tail = &held_head;
        holding--;
        serve_io(held->request, mode == ERROR ? EIO : 0);
        free(held);
    }
}

static void command(const char *line) {
    unsigned ms = 0;
    if (strcmp(line, "hang") == 0) mode = HANG;
    else if (sscanf(line, "delay %u", &ms) == 1) { mode = DELAY; delay_ns = ms * 1000000ull; }
    else if (strcmp(line, "error") == 0) { mode = ERROR; serve_held(1); }
    else if (strcmp(line, "release") == 0) { mode = NORMAL; serve_held(1); }
    printf("%s: served=%lu failed=%lu holding=%lu\n", line, served, failed, holding);
    fflush(stdout);
}

static int fuse_mount(const char *mount_point) {
    int pair[2], status;
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, pair) < 0) die("socketpair");
    pid_t pid = fork();
    if (pid == 0) {
        char fd[16];
        close(pair[1]);
        snprintf(fd, sizeof fd, "%d", pair[0]);
        setenv("_FUSE_COMMFD", fd, 1);
        execlp("fusermount3", "fusermount3", "-o", "rw,nosuid,nodev,fsname=hangfs,subtype=hangfs",
            "--", mount_point, NULL);
        _exit(127);
    }
    close(pair[0]);
    char byte, control[CMSG_SPACE(sizeof(int))];
    struct iovec iov = {&byte, 1};
    struct msghdr msg = {.msg_iov = &iov, .msg_iovlen = 1, .msg_control = control,
        .msg_controllen = sizeof control};
    ssize_t n = recvmsg(pair[1], &msg, 0);
    waitpid(pid, &status, 0);
    struct cmsghdr *cmsg = n > 0 ? CMSG_FIRSTHDR(&msg) : NULL;
    if (!cmsg) { errno = EIO; die("fusermount3 did not mount"); }
    int fd;
    memcpy(&fd, CMSG_DATA(cmsg), sizeof fd);
    return fd;
}

int main(int argc, char **argv) {
    if (argc != 3) { fprintf(stderr, "usage: hangfs <backing-dir> <mount-point>\n"); return 2; }
    backing_fd = open(argv[1], O_RDONLY | O_DIRECTORY);
    if (backing_fd < 0) die(argv[1]);
    fuse_fd = fuse_mount(argv[2]);
    printf("mounted\n");
    fflush(stdout);

    static char request[REQUEST_MAX];
    char line[128];
    size_t line_size = 0;
    for (;;) {
        int timeout = -1;
        if (held_head && held_head->ready_ns != UINT64_MAX) {
            uint64_t now = now_ns();
            timeout = held_head->ready_ns <= now
                ? 0 : (int)((held_head->ready_ns - now) / 1000000) + 1;
        }
        struct pollfd fds[2] = {{fuse_fd, POLLIN, 0}, {STDIN_FILENO, POLLIN, 0}};
        if (poll(fds, 2, timeout) < 0 && errno != EINTR) die("poll");
        serve_held(0);
        if (fds[0].revents) {
            ssize_t size = read(fuse_fd, request, sizeof request);
            if (size < 0 && errno == ENODEV) return 0; // Unmounted.
            if (size < 0 && errno != EINTR && errno != EAGAIN && errno != ENOENT) die("read");
            if (size > 0) handle(request, (size_t)size);
        }
        if (fds[1].revents) {
            char c;
            if (read(STDIN_FILENO, &c, 1) <= 0) return 0; // The test is gone; so is the mount.
            if (c != '\n' && line_size < sizeof line - 1) { line[line_size++] = c; continue; }
            line[line_size] = 0;
            line_size = 0;
            command(line);
        }
    }
}
