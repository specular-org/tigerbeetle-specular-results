// Client.close() of the published Java client never returns when it runs while the client's IO
// thread is picking up a submitted request.
//
// Every thread repeats: open a client, leave it idle for a millisecond, send a request without
// waiting for the reply, do something else for 0 to 40 microseconds, close the client.
// No TigerBeetle server is needed.
//
//   java -cp tigerbeetle-java-0.18.2.jar test_bugCR-D-33_JavaClient.java <threads> <seconds> <hold seconds>
//
// A close that is still running after 5 seconds is counted as hung, and is then watched for another
// <hold seconds>. Exit status: 0 = every close returned, 1 = at least one close never returned.

import com.tigerbeetle.Client;
import com.tigerbeetle.IdBatch;
import java.util.Arrays;
import java.util.List;
import java.util.SplittableRandom;
import java.util.concurrent.CompletableFuture;
import java.util.stream.IntStream;

final class JavaClientCloseHang {
    static final long CLOSE_LIMIT_NS = 5_000_000_000L;
    static volatile boolean stopping;

    static final class Worker extends Thread {
        volatile long closingSince; // 0 = not inside close().
        volatile long closesReturned;
        volatile CompletableFuture<?> request;

        @Override
        public void run() {
            try {
                loop();
            } catch (InterruptedException exception) {
                throw new IllegalStateException(exception);
            }
        }

        private void loop() throws InterruptedException {
            final var random = new SplittableRandom();
            final var ids = new IdBatch(1);
            ids.add(1);
            while (!stopping) {
                final var client = new Client(new byte[16], "127.0.0.1:1"); // Nothing listens here.
                Thread.sleep(1);
                request = client.lookupAccountsAsync(ids);

                final long end = System.nanoTime() + random.nextInt(40_000);
                while (System.nanoTime() < end) Thread.onSpinWait();

                closingSince = System.nanoTime();
                client.close();
                closingSince = 0;
                closesReturned++;
            }
        }

        boolean hung() {
            final long since = closingSince;
            return since != 0 && System.nanoTime() - since > CLOSE_LIMIT_NS;
        }
    }

    public static void main(String[] args) throws Exception {
        final List<Worker> workers =
                IntStream.range(0, Integer.parseInt(args[0])).mapToObj(i -> new Worker()).toList();
        workers.forEach(Thread::start);
        Thread.sleep(1000L * Integer.parseInt(args[1]));
        stopping = true;
        Thread.sleep(CLOSE_LIMIT_NS / 1_000_000 + 1000);

        final List<Worker> hung = workers.stream().filter(Worker::hung).toList();
        final long returned = workers.stream().mapToLong(w -> w.closesReturned).sum();
        System.out.printf("closes: %d returned, %d hung, %d total%n",
                returned, hung.size(), returned + hung.size());
        if (!hung.isEmpty()) {
            Thread.sleep(1000L * Integer.parseInt(args[2]));
            System.out.printf("after %s more seconds: %d still hung, requests completed: %d%n", args[2],
                    hung.stream().filter(Worker::hung).count(),
                    hung.stream().filter(w -> w.request.isDone()).count());
            System.out.printf("one of them has been inside Client.close() for %d s:%n",
                    (System.nanoTime() - hung.get(0).closingSince) / 1_000_000_000L);
            Arrays.stream(hung.get(0).getStackTrace()).forEach(frame -> System.out.println("    at " + frame));
        }
        System.out.println("RESULT: " + (hung.isEmpty() ? "OK" : "HANG"));
        System.out.flush();
        Runtime.getRuntime().halt(hung.isEmpty() ? 0 : 1);
    }
}
