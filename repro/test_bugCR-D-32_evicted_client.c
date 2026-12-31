// An application that uses TigerBeetle only through the public C API (tb_client.h).
// Driven by test_bugCR-D-32_evicted_client.py, which also starts the real server.
//
//   app burst   ADDRESS BATCHES WATCH_SECONDS   one client; submits BATCHES requests back to back
//                                               after the driver says that 64 newer sessions exist
//   app close   ADDRESS BATCHES WATCH_SECONDS   same, but then closes the client instead of
//                                               submitting again
//   app service ADDRESS BATCHES SECONDS         one client; starts a job every 4 s, in its own
//                                               thread, that needs BATCHES requests at once
//   app crowd   ADDRESS CLIENTS                 CLIENTS short-lived clients, one request each
//   app visitors ADDRESS THREADS SECONDS        THREADS loops that open a client, make one request
//                                               and close it again
//
// No failpoints, no delays between requests, no access to library internals.
#include <errno.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include "tb_client.h"

#ifdef OLD_API // Before the packet -> batch rename. The numeric status values are the same.
#define tb_batch_t tb_packet_t
#endif
enum { OK = 0, EVICTED = 2, CLOSED = 5 };

static const char *status_name(int status) {
    switch (status) {
    case OK: return "OK";
    case EVICTED: return "CLIENT_EVICTED";
    case CLOSED: return "CLIENT_CLOSED";
    default: return "other";
    }
}

typedef struct {
    tb_batch_t batch;
    tb_uint128_t id;
    pthread_mutex_t mutex;
    pthread_cond_t cond;
    int done, status, refused;
} request_t;

static void on_completion(uintptr_t context, tb_batch_t *batch, uint64_t timestamp,
                          const uint8_t *result, uint32_t result_size) {
    (void)context, (void)timestamp, (void)result, (void)result_size;
    request_t *request = batch->user_data;
    pthread_mutex_lock(&request->mutex);
    request->status = batch->status;
    request->done = 1;
    pthread_cond_signal(&request->cond);
    pthread_mutex_unlock(&request->mutex);
}

static void submit(tb_client_t *client, request_t *request) {
    memset(request, 0, sizeof *request);
    pthread_mutex_init(&request->mutex, NULL);
    pthread_cond_init(&request->cond, NULL);
    request->id = 1;
    request->batch.operation = TB_OPERATION_LOOKUP_ACCOUNTS;
    request->batch.data = &request->id;
    request->batch.data_size = sizeof request->id;
    request->batch.user_data = request;
    request->refused = tb_client_submit(client, &request->batch);
}

// Returns whether the request completed. A negative timeout waits forever, as the bindings do.
static int wait_for(request_t *request, double seconds) {
    if (request->refused) return 1;
    struct timespec deadline;
    clock_gettime(CLOCK_REALTIME, &deadline);
    double end = deadline.tv_sec + deadline.tv_nsec / 1e9 + seconds;
    deadline.tv_sec = (time_t)end;
    deadline.tv_nsec = (long)((end - (double)(time_t)end) * 1e9);
    pthread_mutex_lock(&request->mutex);
    while (!request->done) {
        int error = seconds < 0 ? pthread_cond_wait(&request->cond, &request->mutex)
                                : pthread_cond_timedwait(&request->cond, &request->mutex, &deadline);
        if (error == ETIMEDOUT) break;
    }
    int done = request->done;
    pthread_mutex_unlock(&request->mutex);
    return done;
}

static void open_client(tb_client_t *client, const char *address) {
    static const uint8_t cluster_id[16] = {0};
    int status = tb_client_init(client, cluster_id, address, strlen(address), 0, on_completion);
    if (status) { printf("tb_client_init: %d\n", status); exit(2); }
}

static double now(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec + t.tv_nsec / 1e9;
}

static void report(const char *name, request_t *request) {
    if (request->refused) printf("%s: refused, client status %d\n", name, request->refused);
    else if (request->done) printf("%s: %s\n", name, status_name(request->status));
    else printf("%s: NO CALLBACK\n", name);
}

// Context switches of every thread but the main one: shows that the library's thread is running.
static long library_thread_switches(void) {
    char command[128], line[64];
    snprintf(command, sizeof command,
             "grep -h ^voluntary /proc/%d/task/*/status | tail -n +2 | awk '{s+=$2} END{print s}'",
             getpid());
    FILE *pipe = popen(command, "r");
    long switches = pipe && fgets(line, sizeof line, pipe) ? atol(line) : -1;
    if (pipe) pclose(pipe);
    return switches;
}

static void print_client_id(tb_client_t *client) {
    tb_init_parameters_t parameters;
    if (tb_client_init_parameters(client, &parameters)) return;
    char digits[40];
    int length = 0;
    for (tb_uint128_t id = parameters.client_id; id; id /= 10) digits[length++] = '0' + (int)(id % 10);
    printf("client_id=");
    while (length) putchar(digits[--length]);
    putchar('\n');
}

static int burst(const char *address, int batches, double watch, int then_close) {
    static tb_client_t client;
    static request_t first, requests[64], next;
    open_client(&client, address);
    submit(&client, &first);
    if (!wait_for(&first, 20) || first.status != OK) { printf("no server?\n"); return 2; }
    print_client_id(&client);
    printf("ready\n");
    if (getchar() == EOF) return 2; // The driver replies once the other clients have registered.

    double start = now();
    for (int i = 0; i < batches; i++) submit(&client, &requests[i]);
    long switches = library_thread_switches();
    int hung = 0;
    for (int i = 0; i < batches; i++) {
        double left = start + watch - now();
        hung += !wait_for(&requests[i], left > 0 ? left : 0);
    }
    for (int i = 0; i < batches; i++) {
        char name[32];
        snprintf(name, sizeof name, "request %d", i + 1);
        report(name, &requests[i]);
    }
    printf("without a callback after %.1f s: %d of %d (library thread woke up %ld times)\n",
           now() - start, hung, batches, library_thread_switches() - switches);
    if (then_close) {
        printf("closing the client\n");
        tb_client_deinit(&client);
        int closed = 0;
        for (int i = 0; i < batches; i++) closed += requests[i].done && requests[i].status == CLOSED;
        printf("completed as CLIENT_CLOSED only by tb_client_deinit: %d\n", closed);
        return 0;
    }
    printf("submitting the next request\n");
    submit(&client, &next);
    wait_for(&next, 5);
    report("next request", &next);
    tb_client_deinit(&client);
    printf("application is still alive\n");
    return 0;
}

static struct {
    tb_client_t client;
    int batches;
    _Atomic int ok, evicted, unfinished_jobs, jobs_after_eviction;
} service;

// Like a request handler: needs several lookups at once and waits for all of them.
static void *service_job(void *argument) {
    int job = (int)(intptr_t)argument;
    request_t *requests = calloc((size_t)service.batches, sizeof *requests);
    if (service.evicted) service.jobs_after_eviction++;
    for (int i = 0; i < service.batches; i++) submit(&service.client, &requests[i]);
    for (int i = 0; i < service.batches; i++) {
        wait_for(&requests[i], -1);
        if (!requests[i].refused && requests[i].status == OK) service.ok++;
        else if (service.evicted++ == 0) {
            char name[64];
            snprintf(name, sizeof name, "job %d, request %d", job, i + 1);
            report(name, &requests[i]);
        }
    }
    service.unfinished_jobs--;
    free(requests);
    return NULL;
}

static int run_service(const char *address, int batches, double seconds) {
    pthread_t thread;
    service.batches = batches;
    open_client(&service.client, address);
    double end = now() + seconds;
    for (int job = 1; now() < end && service.jobs_after_eviction < 3; job++) {
        service.unfinished_jobs++;
        pthread_create(&thread, NULL, service_job, (void *)(intptr_t)job);
        pthread_detach(thread);
        sleep(service.evicted ? 1 : 4);
        if (service.evicted) printf("after job %d: %d job(s) still waiting\n", job, service.unfinished_jobs);
    }
    printf("requests ok=%d evicted=%d\n", service.ok, service.evicted);
    if (!service.evicted) return 4;
    if (service.unfinished_jobs) return 3;
    // What an application is expected to do after CLIENT_EVICTED.
    static request_t request;
    tb_client_deinit(&service.client);
    open_client(&service.client, address);
    submit(&service.client, &request);
    wait_for(&request, 20);
    report("request on a new client", &request);
    tb_client_deinit(&service.client);
    printf("application is still alive\n");
    return 0;
}

static int crowd(const char *address, int clients) {
    enum { chunk = 16 };
    static tb_client_t client[chunk];
    static request_t request[chunk];
    for (int start = 0; start < clients; start += chunk) {
        int count = clients - start < chunk ? clients - start : chunk;
        for (int i = 0; i < count; i++) { open_client(&client[i], address); submit(&client[i], &request[i]); }
        for (int i = 0; i < count; i++) {
            if (!wait_for(&request[i], 20) || request[i].status != OK) { printf("crowd failed\n"); return 2; }
            tb_client_deinit(&client[i]); // The connection is closed; the session stays.
        }
    }
    return 0;
}

static double visitors_end;
static _Atomic int visitors_count;
static const char *visitors_address;
static void *visitors_loop(void *argument) {
    (void)argument;
    tb_client_t *client = calloc(1, sizeof *client);
    request_t request;
    while (now() < visitors_end) {
        open_client(client, visitors_address);
        submit(client, &request);
        if (wait_for(&request, 20) && request.status == OK) visitors_count++;
        tb_client_deinit(client);
    }
    return NULL;
}

int main(int argc, char **argv) {
    setvbuf(stdout, NULL, _IOLBF, 0);
    if (argc < 4) return 64;
    const char *mode = argv[1], *address = argv[2];
    int count = atoi(argv[3]);
    double seconds = argc > 4 ? atof(argv[4]) : 0;
    if (!strcmp(mode, "burst")) return burst(address, count, seconds, 0);
    if (!strcmp(mode, "close")) return burst(address, count, seconds, 1);
    if (!strcmp(mode, "service")) return run_service(address, count, seconds);
    if (!strcmp(mode, "crowd")) return crowd(address, count);
    if (!strcmp(mode, "visitors")) {
        pthread_t threads[64];
        visitors_address = address;
        visitors_end = now() + seconds;
        for (int i = 0; i < count; i++) pthread_create(&threads[i], NULL, visitors_loop, NULL);
        for (int i = 0; i < count; i++) pthread_join(threads[i], NULL);
        printf("%d clients came and went in %.0f s\n", visitors_count, seconds);
        return 0;
    }
    return 64;
}
