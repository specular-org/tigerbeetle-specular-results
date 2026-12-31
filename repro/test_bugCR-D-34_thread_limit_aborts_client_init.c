// An application that is at its thread limit calls tb_client_init().
//
// Uses only pthreads and the public tb_client.h API. It never sets a limit itself: run it under
// whatever limit the operator imposes (ulimit -u, or the pids cgroup limit containers use).
//
//   1. Start worker threads until the OS refuses one, as a growing thread pool would. The refusal
//      (EAGAIN) is an ordinary error, and the application carries on.
//   2. Call tb_client_init(). Its IO thread cannot start either.
//        Expected: TB_INIT_SYSTEM_RESOURCES (5).
//   3. Stop the workers, so threads are available again, and retry.
//        Expected: TB_INIT_SUCCESS (0).
//
// Build:  cc -I<tigerbeetle>/src/clients/c <this file> <libtb_client.a> -o app -lpthread -ldl -lm
// Run:    bash -c 'ulimit -u 1; exec ./app'                        (not as root: root is exempt)
//         systemd-run --user --scope -q -p TasksMax=8 ./app
//         ./app                                                    (control: no limit)
// Exit:   0 if every step behaves as expected, 1 if a status is wrong, 2 if setup failed.
//         134 (SIGABRT) means tb_client_init() aborted the application.

#include <errno.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "tb_client.h"

#define WORKERS_MAX 64

static pthread_mutex_t mutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t cond = PTHREAD_COND_INITIALIZER;
static int stopping = 0;

static void *worker(void *arg) {
    (void)arg;
    pthread_mutex_lock(&mutex);
    while (!stopping) pthread_cond_wait(&cond, &mutex);
    pthread_mutex_unlock(&mutex);
    return NULL;
}

static void on_completion(uintptr_t context, tb_batch_t *batch, uint64_t timestamp,
                          const uint8_t *result, uint32_t result_size) {
    (void)context; (void)batch; (void)timestamp; (void)result; (void)result_size;
}

static TB_INIT_STATUS init(tb_client_t *client) {
    const uint8_t cluster_id[16] = {0};
    const char *address = "127.0.0.1:3000"; // Nothing needs to listen: init does not connect.
    return tb_client_init(client, cluster_id, address, (uint32_t)strlen(address), 0,
                          on_completion);
}

int main(void) {
    setvbuf(stdout, NULL, _IONBF, 0); // Keep the output if the process is aborted.

    pthread_t workers[WORKERS_MAX];
    int workers_count = 0, refused = 0;
    while (workers_count < WORKERS_MAX) {
        int error = pthread_create(&workers[workers_count], NULL, worker, NULL);
        if (error == 0) { workers_count++; continue; }
        if (error != EAGAIN) { printf("setup: pthread_create: %s\n", strerror(error)); return 2; }
        refused = 1;
        break;
    }
    if (refused) {
        printf("app: %d workers running, the next one was refused (EAGAIN); carrying on\n",
               workers_count);
    } else {
        printf("app: %d workers running, no thread limit reached\n", workers_count);
    }

    const TB_INIT_STATUS expected = refused ? TB_INIT_SYSTEM_RESOURCES : TB_INIT_SUCCESS;
    tb_client_t client;
    printf("app: calling tb_client_init, expecting status %d\n", expected);
    TB_INIT_STATUS status = init(&client);
    printf("app: tb_client_init returned %d\n", status);
    if (status != expected) return 1;

    pthread_mutex_lock(&mutex);
    stopping = 1;
    pthread_cond_broadcast(&cond);
    pthread_mutex_unlock(&mutex);
    for (int i = 0; i < workers_count; i++) pthread_join(workers[i], NULL);

    // With `ulimit -u` the other processes of this user can still hold the limit, so a retry is
    // only meaningful if the application itself had been using the threads.
    if (refused && workers_count > 0) {
        status = init(&client);
        printf("app: workers stopped, retry returned %d\n", status);
        if (status != TB_INIT_SUCCESS) return 1;
    }
    if (status == TB_INIT_SUCCESS && tb_client_deinit(&client) != TB_CLIENT_SUCCESS) return 1;

    printf("app: still running, exiting normally\n");
    return 0;
}
