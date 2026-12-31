// Runs one unmodified program with its own wall clock, the way a host with a wrong clock would.
//
//   wallclock <offset-file> <program> [args...]
//
// <offset-file> holds one little-endian int64: nanoseconds to add to CLOCK_REALTIME. It is mapped
// shared, so the clock can be stepped (`date -s`, an NTP step) while the program is running.
//
// Only the result of clock_gettime(CLOCK_REALTIME) changes, and only for this program. Its code,
// memory, monotonic clocks, network and disk are left alone. To see the calls, the vDSO entry is
// hidden from the program at exec, so that it falls back to the ordinary system call.
#define _GNU_SOURCE
#include <elf.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/filter.h>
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
#include <sys/user.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static void die(const char *what) {
    perror(what);
    exit(125);
}

static void hide_vdso(pid_t pid) {
    struct user_regs_struct regs;
    if (ptrace(PTRACE_GETREGS, pid, 0, &regs)) die("getregs");
    unsigned long at = regs.rsp;
    long argc = ptrace(PTRACE_PEEKDATA, pid, at, 0);
    at += 8 * (argc + 2);                                        // argc, argv[], NULL
    while (ptrace(PTRACE_PEEKDATA, pid, at, 0) != 0) at += 8;    // envp[]
    at += 8;                                                     // NULL
    for (;; at += 16) {
        long type = ptrace(PTRACE_PEEKDATA, pid, at, 0);
        if (type == AT_NULL) return;
        if (type == AT_SYSINFO_EHDR && ptrace(PTRACE_POKEDATA, pid, at, AT_IGNORE)) die("poke");
    }
}

static void shift_result(pid_t pid, int64_t offset_ns) {
    struct user_regs_struct regs;
    if (ptrace(PTRACE_GETREGS, pid, 0, &regs)) return;
    if (regs.orig_rax != __NR_clock_gettime || regs.rax != 0) return;
    int64_t ns = ptrace(PTRACE_PEEKDATA, pid, regs.rsi, 0) * 1000000000LL +
                 ptrace(PTRACE_PEEKDATA, pid, regs.rsi + 8, 0) + offset_ns;
    ptrace(PTRACE_POKEDATA, pid, regs.rsi, ns / 1000000000LL);
    ptrace(PTRACE_POKEDATA, pid, regs.rsi + 8, ns % 1000000000LL);
}

int main(int argc, char **argv) {
    if (argc < 3) return fprintf(stderr, "usage: wallclock <offset-file> <program> [args]\n"), 125;
    int fd = open(argv[1], O_RDONLY);
    if (fd < 0) die(argv[1]);
    volatile int64_t *offset = mmap(0, 8, PROT_READ, MAP_SHARED, fd, 0);
    if (offset == MAP_FAILED) die("mmap");

    pid_t child = fork();
    if (child < 0) die("fork");
    if (child == 0) {
        struct sock_filter filter[] = {
            BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, nr)),
            BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_clock_gettime, 0, 3),
            BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, args[0])),
            BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, CLOCK_REALTIME, 0, 1),
            BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_TRACE),
            BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
        };
        struct sock_fprog program = {sizeof(filter) / sizeof(filter[0]), filter};
        if (ptrace(PTRACE_TRACEME, 0, 0, 0)) die("traceme");
        raise(SIGSTOP);
        if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)) die("no_new_privs");
        if (prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &program)) die("seccomp");
        execv(argv[2], argv + 2);
        die(argv[2]);
    }

    int status;
    if (waitpid(child, &status, 0) != child || !WIFSTOPPED(status)) die("wait");
    if (ptrace(PTRACE_SETOPTIONS, child, 0,
               PTRACE_O_EXITKILL | PTRACE_O_TRACEEXEC | PTRACE_O_TRACESECCOMP |
                   PTRACE_O_TRACECLONE | PTRACE_O_TRACEFORK | PTRACE_O_TRACEVFORK |
                   PTRACE_O_TRACESYSGOOD))
        die("setoptions");
    ptrace(PTRACE_CONT, child, 0, 0);

    for (;;) {
        pid_t pid = waitpid(-1, &status, __WALL);
        if (pid < 0) {
            if (errno == EINTR) continue;
            die("wait");
        }
        if (WIFEXITED(status) || WIFSIGNALED(status)) {
            if (pid != child) continue;
            return WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
        }
        int signal = WSTOPSIG(status), event = status >> 16, deliver = 0;
        enum __ptrace_request resume = PTRACE_CONT;
        if (event == PTRACE_EVENT_SECCOMP) {
            resume = PTRACE_SYSCALL;    // Let the call run and stop again when it returns.
        } else if (event == PTRACE_EVENT_EXEC) {
            hide_vdso(pid);
        } else if (signal == (SIGTRAP | 0x80)) {
            shift_result(pid, *offset);
        } else if (event == 0 && signal != SIGSTOP && signal != SIGTRAP) {
            deliver = signal;
        }
        ptrace(resume, pid, 0, deliver);
    }
}
