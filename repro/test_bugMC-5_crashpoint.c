// crashpoint <control-file> <program> [args...]
//
// Runs an unmodified TigerBeetle replica and delivers SIGKILL at the moment the replica is about to
// submit one chosen write of its write-ahead log to io_uring. Only the time of the crash is
// controlled: the replica's code, messages, writes and data file are not changed. The control file
// says which write (WAL zone, op, view); while it is not armed the replica just runs.
#define _GNU_SOURCE
#include <fcntl.h>
#include <linux/filter.h>
#include <linux/io_uring.h>
#include <linux/seccomp.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/ptrace.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <sys/user.h>
#include <sys/wait.h>
#include <unistd.h>

// Data file layout (src/vsr.zig, Zone) for the default 1024 slots of 1 MiB.
#define WAL_HEADERS 98304ULL
#define WAL_PREPARES 360448ULL
#define SLOTS 1024ULL
#define MESSAGE_SIZE_MAX 1048576ULL

struct control { uint32_t armed, zone; uint64_t op; uint32_t view, fired; };
static struct { int fd; uint32_t *head, *tail, *mask, *array; struct io_uring_sqe *sqes; } ring = {.fd = -1};

static void die(const char *what) { perror(what); exit(99); }

static int peek(pid_t pid, uint64_t address, void *out, size_t size) {
    struct iovec local = {out, size}, remote = {(void *)address, size};
    return process_vm_readv(pid, &local, 1, &remote, 1, 0) == (ssize_t)size;
}

// Map the replica's submission queue (read-only).
static void open_ring(pid_t pid, int fd, uint64_t params_address) {
    struct io_uring_params p;
    if (!peek(pid, params_address, &p, sizeof p)) die("read io_uring_params");
    int pidfd = syscall(SYS_pidfd_open, pid, 0);
    int own = syscall(SYS_pidfd_getfd, pidfd, fd, 0);
    if (pidfd < 0 || own < 0) die("pidfd_getfd");
    close(pidfd);
    char *sq = mmap(0, p.sq_off.array + p.sq_entries * 4, PROT_READ, MAP_SHARED, own, IORING_OFF_SQ_RING);
    ring.sqes = mmap(0, p.sq_entries * sizeof(struct io_uring_sqe), PROT_READ, MAP_SHARED, own, IORING_OFF_SQES);
    if (sq == MAP_FAILED || ring.sqes == MAP_FAILED) die("mmap ring");
    ring.fd = fd;
    ring.head = (uint32_t *)(sq + p.sq_off.head);
    ring.tail = (uint32_t *)(sq + p.sq_off.tail);
    ring.mask = (uint32_t *)(sq + p.sq_off.ring_mask);
    ring.array = (uint32_t *)(sq + p.sq_off.array);
}

// Is this the chosen write? Compares the file offset, and the op and view inside the buffer.
static int matches(pid_t pid, const struct io_uring_sqe *sqe, const struct control *c) {
    uint64_t slot = c->op % SLOTS, header = sqe->addr;
    unsigned char h[256];
    if (sqe->opcode != IORING_OP_WRITE) return 0;
    if (c->zone == 0) {                              // Redundant headers: 16 headers per sector.
        if (sqe->off != WAL_HEADERS + slot / 16 * 4096) return 0;
        header += slot % 16 * 256;
    } else if (sqe->off != WAL_PREPARES + slot * MESSAGE_SIZE_MAX) return 0;
    return peek(pid, header, h, sizeof h) && *(uint64_t *)(h + 224) == c->op &&
           *(uint32_t *)(h + 104) == c->view && h[252] != 0;
}

int main(int argc, char **argv) {
    if (argc < 3) return 99;
    int control_fd = open(argv[1], O_RDWR);
    volatile struct control *c = mmap(0, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, control_fd, 0);
    if (control_fd < 0 || c == MAP_FAILED) die("control file");
    pid_t pid = fork();
    if (pid == 0) {
        struct sock_filter filter[] = {              // Stop only at the two io_uring calls.
            BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, nr)),
            BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_io_uring_enter, 1, 0),
            BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_io_uring_setup, 0, 1),
            BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_TRACE),
            BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
        };
        struct sock_fprog program = {sizeof filter / sizeof *filter, filter};
        ptrace(PTRACE_TRACEME, 0, 0, 0);
        raise(SIGSTOP);
        if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) || prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &program))
            die("seccomp");
        execv(argv[2], argv + 2);
        die("exec");
    }
    int status;
    waitpid(pid, &status, 0);
    ptrace(PTRACE_SETOPTIONS, pid, 0, PTRACE_O_TRACESECCOMP | PTRACE_O_EXITKILL | PTRACE_O_TRACESYSGOOD);
    ptrace(PTRACE_CONT, pid, 0, 0);
    while (waitpid(pid, &status, 0) == pid) {
        if (WIFEXITED(status)) return WEXITSTATUS(status);
        if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
        if (status >> 8 != (SIGTRAP | (PTRACE_EVENT_SECCOMP << 8))) {
            int s = WSTOPSIG(status);
            ptrace(PTRACE_CONT, pid, 0, s == SIGTRAP || s == SIGSTOP ? 0 : s);
            continue;
        }
        struct user_regs_struct regs;
        ptrace(PTRACE_GETREGS, pid, 0, &regs);
        if (regs.orig_rax == SYS_io_uring_setup) {
            uint64_t params = regs.rsi;
            do { ptrace(PTRACE_SYSCALL, pid, 0, 0); waitpid(pid, &status, 0);
            } while (WIFSTOPPED(status) && WSTOPSIG(status) != (SIGTRAP | 0x80));
            ptrace(PTRACE_GETREGS, pid, 0, &regs);
            if ((long)regs.rax >= 0) open_ring(pid, (int)regs.rax, params);
        } else if (c->armed && !c->fired && (int)regs.rdi == ring.fd) {
            struct control want = {c->armed, c->zone, c->op, c->view, 0};
            uint32_t tail = __atomic_load_n(ring.tail, __ATOMIC_ACQUIRE);
            for (uint32_t i = __atomic_load_n(ring.head, __ATOMIC_ACQUIRE); i != tail; i++) {
                const struct io_uring_sqe *sqe = &ring.sqes[ring.array[i & *ring.mask]];
                if (!matches(pid, sqe, &want)) continue;
                kill(pid, SIGKILL);                  // The write is still in user space: never submitted.
                waitpid(pid, &status, 0);
                c->fired = 1;
                fprintf(stderr, "crashpoint: kill -9 before the %s write of op=%lu view=%u (offset=%lu len=%u)\n",
                        want.zone ? "prepare" : "redundant header", (unsigned long)want.op, want.view,
                        (unsigned long)sqe->off, sqe->len);
                return 137;
            }
        }
        ptrace(PTRACE_CONT, pid, 0, 0);
    }
    return 98;
}
