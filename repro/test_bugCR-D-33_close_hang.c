// tb_client_deinit() never returns when it runs while the client's IO thread is picking up a
// submitted batch.
//
// Uses only the public C API declared in tb_client.h. No TigerBeetle server is needed: the client
// may be closed at any time, connected or not.
//
//   close_hang stress <processes> <seconds> <hold seconds> [<submitters> [<address>]]
//       Every process repeats: open a client, submit a batch, close the client.
//       With <submitters> > 0, that many other threads are submitting when the client is closed.
//       With <address> of a running cluster, one request is completed first, so that the client is
//       connected and registered when it is closed.
//       A close that is still running after CLOSE_LIMIT_MS is counted as hung. All hung closes are
//       then watched for another <hold seconds>, to tell "slow" from "never".
//
//   close_hang once <wait seconds>
//       One client, one batch, one close. For a debugger that chooses how the threads interleave.
//
// Exit status: 0 = every close returned, 1 = at least one close never returned, 2 = usage/setup.

#define _GNU_SOURCE
#include <dirent.h>
#include <malloc.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#include "tb_client.h"

// Upper bound of the random time between the last submit and the close, when one thread does both.
#ifndef CLOSE_DELAY_NS_MAX
#define CLOSE_DELAY_NS_MAX 40000
#endif

enum { CLOSE_LIMIT_MS = 5000, SUBMITTERS_MAX = 16, BATCHES_PER_SUBMITTER = 512 };

static const char *address = "127.0.0.1:1"; // Nothing listens here.
static int address_live = 0;

static uint64_t now_ns(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000000u + (uint64_t)t.tv_nsec;
}

static void busy_wait_ns(uint64_t ns) {
    const uint64_t end = now_ns() + ns;
    while (now_ns() < end) {}
}

typedef struct {
    tb_batch_t batch;
    tb_uint128_t id;
    atomic_int completed; // 0 = pending, otherwise 1 + TB_BATCH_STATUS.
} request_t;

static void on_completion(
    uintptr_t context, tb_batch_t *batch, uint64_t timestamp, const uint8_t *data, uint32_t size
) {
    (void)context; (void)timestamp; (void)data; (void)size;
    request_t *request = batch->user_data;
    atomic_store(&request->completed, 1 + batch->status);
}

static TB_CLIENT_STATUS request_submit(tb_client_t *client, request_t *request) {
    memset(request, 0, sizeof(*request));
    request->id = 1;
    request->batch.user_data = request;
    request->batch.operation = TB_OPERATION_LOOKUP_ACCOUNTS;
    request->batch.data = &request->id;
    request->batch.data_size = sizeof(request->id);
    return tb_client_submit(client, &request->batch);
}

static int client_open(tb_client_t *client) {
    static const uint8_t cluster_id[16] = {0};
    return tb_client_init(
        client, cluster_id, address, (uint32_t)strlen(address), 0, on_completion) == TB_INIT_SUCCESS;
}

typedef struct {
    tb_client_t client;
    request_t requests[SUBMITTERS_MAX][BATCHES_PER_SUBMITTER];
    atomic_int accepted; // Batches accepted by tb_client_submit() for the current client.
} connection_t;

// Shared between a worker process and the parent process that observes it.
typedef struct {
    pid_t pid;
    atomic_uint_fast64_t closing_since_ns; // 0 = not inside tb_client_deinit().
    atomic_uint_fast64_t submit_to_close_ns;
    atomic_uint_fast64_t closes_returned;
    atomic_uint_fast64_t closes_slowest_ns;
    atomic_uint_fast64_t opens_failed;
    atomic_uint_fast64_t requests_ok; // Replies received from a running cluster.
    connection_t connection;
} worker_t;

static atomic_bool *stopping; // Shared.

typedef struct {
    connection_t *connection;
    int index;
} submitter_t;

static void *submitter_main(void *argument) {
    const submitter_t *submitter = argument;
    connection_t *connection = submitter->connection;
    for (int i = 0; i < BATCHES_PER_SUBMITTER; i++) {
        request_t *request = &connection->requests[submitter->index][i];
        // TB_CLIENT_CLOSED is the documented result once another thread has closed the client.
        if (request_submit(&connection->client, request) != TB_CLIENT_SUCCESS) break;
        atomic_fetch_add(&connection->accepted, 1);
    }
    return NULL;
}

static void worker_main(worker_t *worker, unsigned seed, int submitters_count) {
    connection_t *connection = &worker->connection;

    // Every client allocates tens of MiB of message buffers. Keep freed memory in this process, so
    // that opening the next client doesn't spend most of its time in page faults.
    mallopt(M_MMAP_THRESHOLD, 1 << 30);
    mallopt(M_TRIM_THRESHOLD, 1 << 30);

    while (!atomic_load(stopping)) {
        if (!client_open(&connection->client)) {
            atomic_fetch_add(&worker->opens_failed, 1);
            usleep(1000);
            continue;
        }
        // Forget the previous client's batches.
        memset(connection->requests, 0, sizeof(connection->requests[0]) * (submitters_count ? submitters_count : 1));
        atomic_store(&connection->accepted, 0);

        if (address_live) {
            request_t request;
            if (request_submit(&connection->client, &request) != TB_CLIENT_SUCCESS) abort();
            while (!atomic_load(&request.completed)) usleep(100);
            if (atomic_load(&request.completed) == 1 + TB_BATCH_OK) atomic_fetch_add(&worker->requests_ok, 1);
        }
        busy_wait_ns(rand_r(&seed) % 200000);

        submitter_t submitters[SUBMITTERS_MAX];
        pthread_t threads[SUBMITTERS_MAX];
        const uint64_t submitted = now_ns();
        if (submitters_count == 0) {
            if (request_submit(&connection->client, &connection->requests[0][0]) != TB_CLIENT_SUCCESS) abort();
            atomic_fetch_add(&connection->accepted, 1);
        }
        for (int i = 0; i < submitters_count; i++) {
            submitters[i] = (submitter_t){ connection, i };
            if (pthread_create(&threads[i], NULL, submitter_main, &submitters[i])) abort();
        }
        busy_wait_ns(rand_r(&seed) % (submitters_count ? 200000 : CLOSE_DELAY_NS_MAX));

        const uint64_t start = now_ns();
        atomic_store(&worker->submit_to_close_ns, start - submitted);
        atomic_store(&worker->closing_since_ns, start);
        if (tb_client_deinit(&connection->client) != TB_CLIENT_SUCCESS) abort();
        const uint64_t elapsed = now_ns() - start;
        atomic_store(&worker->closing_since_ns, 0);
        atomic_fetch_add(&worker->closes_returned, 1);
        if (elapsed > atomic_load(&worker->closes_slowest_ns)) atomic_store(&worker->closes_slowest_ns, elapsed);

        for (int i = 0; i < submitters_count; i++) pthread_join(threads[i], NULL);
    }
}

// A hung worker process has exactly two threads left that matter: the main thread, which is inside
// tb_client_deinit(), and the client's IO thread. The context switches of the latter show that it
// keeps running.
static uint64_t io_thread_switches(pid_t pid) {
    uint64_t switches = 0;
    char path[320], line[256];
    snprintf(path, sizeof(path), "/proc/%d/task", pid);
    DIR *dir = opendir(path);
    for (struct dirent *entry; dir && (entry = readdir(dir));) {
        const pid_t tid = atoi(entry->d_name);
        if (tid <= 0 || tid == pid) continue;
        snprintf(path, sizeof(path), "/proc/%d/task/%d/status", pid, tid);
        FILE *file = fopen(path, "r");
        uint64_t value = 0;
        while (file && fgets(line, sizeof(line), file)) sscanf(line, "voluntary_ctxt_switches: %lu", &value);
        if (file) fclose(file);
        switches += value;
    }
    if (dir) closedir(dir);
    return switches;
}

static int hung_count(worker_t *workers, int count) {
    int hung = 0;
    for (int i = 0; i < count; i++) {
        const uint64_t since = atomic_load(&workers[i].closing_since_ns);
        hung += since && now_ns() - since > CLOSE_LIMIT_MS * 1000000ull;
    }
    return hung;
}

static int stress(int processes, int seconds, int hold_seconds, int submitters) {
    const int shared = MAP_SHARED | MAP_ANONYMOUS;
    worker_t *workers = mmap(NULL, processes * sizeof(*workers), PROT_READ | PROT_WRITE, shared, -1, 0);
    stopping = mmap(NULL, sizeof(*stopping), PROT_READ | PROT_WRITE, shared, -1, 0);
    if (workers == MAP_FAILED || stopping == MAP_FAILED) return 2;

    const uint64_t start = now_ns();
    for (int i = 0; i < processes; i++) {
        const pid_t pid = fork();
        if (pid < 0) return 2;
        if (pid == 0) {
            prctl(PR_SET_PTRACER, PR_SET_PTRACER_ANY); // Lets a debugger attach to a hung process.
            worker_main(&workers[i], (unsigned)(i + 1), submitters);
            _exit(0);
        }
        workers[i].pid = pid;
    }

    while (now_ns() - start < (uint64_t)seconds * 1000000000u && hung_count(workers, processes) < processes) usleep(20000);
    atomic_store(stopping, true);

    // Let every close that can still return do so.
    int exited = 0, crashed = 0;
    for (int waited_ms = 0; waited_ms < CLOSE_LIMIT_MS + 1000 && exited < processes; waited_ms += 20) {
        for (int status; waitpid(-1, &status, WNOHANG) > 0; exited++) crashed += !WIFEXITED(status) || WEXITSTATUS(status);
        usleep(20000);
    }

    uint64_t returned = 0, slowest_ns = 0, opens_failed = 0, requests_ok = 0;
    for (int i = 0; i < processes; i++) {
        returned += atomic_load(&workers[i].closes_returned);
        opens_failed += atomic_load(&workers[i].opens_failed);
        requests_ok += atomic_load(&workers[i].requests_ok);
        const uint64_t slowest = atomic_load(&workers[i].closes_slowest_ns);
        if (slowest > slowest_ns) slowest_ns = slowest;
    }
    const int hung = hung_count(workers, processes);
    printf("closes: %lu returned (slowest %.1f ms), %d hung, %lu total\n",
        returned, slowest_ns / 1e6, hung, returned + hung);
    if (address_live) printf("clients that got a reply from the cluster before the close: %lu\n", requests_ok);
    if (opens_failed || crashed) printf("opens failed: %lu, processes crashed: %d\n", opens_failed, crashed);

    if (hung) {
        uint64_t *switches = calloc(processes, sizeof(*switches));
        for (int i = 0; i < processes; i++) {
            if (!atomic_load(&workers[i].closing_since_ns)) continue;
            switches[i] = io_thread_switches(workers[i].pid);
            printf("hung process: %d\n", workers[i].pid);
        }
        fflush(stdout);
        sleep(hold_seconds);
        const int hung_after = hung_count(workers, processes);
        printf("after %d more seconds: %d of these %d closes returned, %d still hung\n",
            hold_seconds, hung - hung_after, hung, hung_after);

        for (int i = 0, shown = 0; i < processes && shown < 12; i++) {
            const uint64_t since = atomic_load(&workers[i].closing_since_ns);
            if (!since) continue;
            int completed = 0;
            for (int s = 0; s < SUBMITTERS_MAX; s++) {
                for (int b = 0; b < BATCHES_PER_SUBMITTER; b++) {
                    completed += atomic_load(&workers[i].connection.requests[s][b].completed) != 0;
                }
            }
            printf("  process %d: closed %.1f us after submitting began; inside tb_client_deinit() for %.0f s; "
                   "batches submitted %d, completed %d; IO thread woke up %lu times in the last %d s\n",
                workers[i].pid, atomic_load(&workers[i].submit_to_close_ns) / 1e3, (now_ns() - since) / 1e9,
                atomic_load(&workers[i].connection.accepted), completed,
                io_thread_switches(workers[i].pid) - switches[i], hold_seconds);
            shown++;
        }
        for (int i = 0; i < processes; i++) {
            if (atomic_load(&workers[i].closing_since_ns)) kill(workers[i].pid, SIGKILL);
        }
    }
    while (waitpid(-1, NULL, 0) > 0) {}
    printf("RESULT: %s\n", hung ? "HANG" : "OK");
    return hung ? 1 : 0;
}

typedef struct {
    tb_client_t client;
    request_t request;
    atomic_uint_fast64_t closed_after_ns;
} once_t;

static void *once_main(void *argument) {
    once_t *once = argument;
    if (!client_open(&once->client)) abort();
    if (request_submit(&once->client, &once->request) != TB_CLIENT_SUCCESS) abort();
    const uint64_t start = now_ns();
    if (tb_client_deinit(&once->client) != TB_CLIENT_SUCCESS) abort();
    atomic_store(&once->closed_after_ns, now_ns() - start);
    return NULL;
}

static int once_run(int wait_seconds) {
    once_t *once = calloc(1, sizeof(*once));
    pthread_t thread;
    if (pthread_create(&thread, NULL, once_main, once)) return 2;
    // The debugger stops the whole process, so only count time during which this thread runs.
    for (int waited_ms = 0; waited_ms < wait_seconds * 1000 && !atomic_load(&once->closed_after_ns); waited_ms += 10) usleep(10000);

    const int hung = !atomic_load(&once->closed_after_ns);
    const int completed = atomic_load(&once->request.completed);
    printf("tb_client_deinit(): %s; batch: %s\n",
        hung ? "NEVER RETURNED" : "returned",
        completed == 0 ? "callback never called" :
        completed == 1 + TB_BATCH_CLIENT_CLOSED ? "completed with TB_BATCH_CLIENT_CLOSED" : "completed with another status");
    fflush(stdout);
    _exit(hung ? 1 : 0);
}

// The library logs a warning per client about the size of its socket buffers. Drop it.
static void on_log(TB_LOG_LEVEL level, const uint8_t *message, uint32_t size) {
    (void)level; (void)message; (void)size;
}

int main(int argc, char **argv) {
    if (tb_client_register_log_callback(on_log, false) != TB_REGISTER_LOG_CALLBACK_SUCCESS) return 2;
    if (argc >= 5 && !strcmp(argv[1], "stress")) {
        const int submitters = argc > 5 ? atoi(argv[5]) : 0;
        if (argc > 6) { address = argv[6]; address_live = 1; }
        if (submitters < 0 || submitters > SUBMITTERS_MAX) return 2;
        return stress(atoi(argv[2]), atoi(argv[3]), atoi(argv[4]), submitters);
    }
    if (argc == 3 && !strcmp(argv[1], "once")) return once_run(atoi(argv[2]));
    fprintf(stderr, "usage: close_hang stress <processes> <seconds> <hold seconds> [<submitters> [<address>]]\n"
                    "       close_hang once <wait seconds>\n");
    return 2;
}
