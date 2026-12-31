# CR-D-33: investigation record (evidence only)

Source under test: `aea893f0298328321d57015d84717082358c2d2d` (`0.18.2-2-gaea893f02`). Apart from
`src/lsm/manifest_level.zig` it is identical to tag 0.18.2, so the native libraries in the published
0.18.2 packages contain the same client code. Paths below are relative to the repository root.

Lookup of earlier findings (`specular findings ... lookup --query tb_client_deinit --query signal.zig`): `[]`.

## 1. Code audit

`Signal` wakes the client's IO thread. It has two atomics: `event_state` (`running`, `waiting`, `notified`,
`shutdown`) and `listening`.

- `src/clients/c/tb_client/signal.zig:54-59`, `stop()`: swaps `listening` to false and calls `notify()`.
- `:88-108`, `notify()`: moves `waiting` or `running` to `notified`. Triggers the event only from `waiting`.
  Returns without doing anything if the state is already `notified` (`:100`, "Already notified").
- `:130-153`, `on_event()`, on the IO thread: loads `listening` (`:132`), then moves `notified` to `running` or
  `shutdown` with a compare-and-swap, using the value loaded before (`:133-138`). If the value was true, it calls
  the callback and `wait()`.
- `:110-128`, `wait()`: sets `waiting` and listens for the next event. If the previous state was `running` it does
  nothing more (`:121`), and it doesn't look at `listening`.

`shutdown` is only ever set by the compare-and-swap in `on_event()`, so the IO thread needs one more event after
`listening` was cleared.

Interleaving that loses the request to stop:

| Step | IO thread, `on_event()` | Closing thread, `stop()` | `event_state` | `listening` |
|---|---|---|---|---|
| 0 | woken up by an earlier `notify()` | | notified | true |
| 1 | `:132` loads `listening` = true | | notified | true |
| 2 | | `:55` clears `listening` | notified | false |
| 3 | | `:100` state is `notified`, returns | notified | false |
| 4 | `:133` compare-and-swap to `running` | | running | false |
| 5 | callback returns early, `wait()` | | waiting | false |
| 6 | waits for an event that nobody triggers | joins the IO thread | waiting | false |

It is an ordinary interleaving of two threads. It does not depend on weak memory ordering, so x86 runs are meaningful.

### Call chain and reachability

`tb_client_deinit` (`src/clients/c/tb_client_exports.zig:130-137`) → `ClientInterface.deinit`
(`src/clients/c/tb_client/context.zig:136-151`) → `vtable_deinit_fn` (`:941-948`): `signal.stop()` (`:945`), then
`thread.join()` (`:946`), then `deinit()` (`:947`).

`tb_client_submit` → `vtable_submit_fn` (`context.zig:917-934`) → `signal.notify()` (`:933`). Every submit therefore wakes the
IO thread and opens the window once. The loop of the IO thread ends only on `shutdown_completed` (`:457`).

Preconditions for the caller: none. The header allows closing with outstanding batches: "Closes the client, causing any
previously submitted batches to be completed with `TB_BATCH_CLIENT_CLOSED` before freeing any allocated client resources
from init." (`src/clients/c/tb_client.h:360-361`).

Callers in the repository:

- Java `Client.close()`: `src/clients/java/src/main/java/com/tigerbeetle/Client.java:341` → `NativeClient.java:30` → `src/clients/java/src/client.zig:85`
- Python `close()`: `src/clients/python/src/tigerbeetle/client.py:258` (sync), `:322` (async, runs on the event loop thread)
- Node `destroy()`: `src/clients/node/src/index.ts:142-145` → `src/clients/node/node.zig:232` (runs on the JavaScript main thread)
- Go `Close()`: `src/clients/go/tb_client.go:118`
- .NET: `src/clients/dotnet/TigerBeetle/NativeClient.cs:113`
- Rust: `src/clients/rust/src/lib.rs:972` (helper thread, the future returned by `close()` waits for it)
- Ruby: `src/clients/ruby/src/ext/tigerbeetle/tigerbeetle.c:156`, `:214`
- C sample: `src/clients/c/samples/main.c:252`

### Natural trigger

An application submits a request and closes the client before the IO thread has picked the request up, or one thread
closes the client while others submit. Picking up a submit takes the IO thread about 10 to 20 microseconds on the test
machine, and the window is between two consecutive atomic operations at the end of that time.

### Safeguards looked for

- A later `notify()`: not possible. `ClientInterface.deinit` clears `context` first (`context.zig:145`), so later submits and
  closes return `Closed`. The only other call to `notify()` outside `signal.zig` is `context.zig:745`, behind the check at
  `:693-711` that returns early once the client is stopping.
- The 10 ms tick of the IO thread: it keeps running but only checks `status()`, which stays `shutdown_requested`.
- Replies from the server, eviction, reconnects: handled by the IO thread, none of them calls `notify()`.
- A timeout on `thread.join()`: there is none.

## 2. Developer evidence

- `8fa614b98` (2025-01-29, batiati, pull request #2689, first released in 0.16.26), "[tb_client] Fix incorrect assertion and
  clarify the API": "Fix the assertion too tight, as `signal.wait()` may be called if shutdown is requested during the
  callback." Before it, the loop of the IO thread was `while (!self.signal.stop_requested())`, which reads `listening`
  directly, so a lost notification could only delay the shutdown by one tick. It became
  `while (self.signal.status() != .shutdown)`, which needs the notification. The same commit removed
  `assert(!self.stop_requested())` from `wait()`, an assertion that this interleaving would have violated.
- Comment on `stop()` (`signal.zig:51-53`): "The caller must continue processing `IO.run()` until `state() == .stopped`. Safe to call from
  multiple threads." So the developers expect the shutdown to complete after `stop()`, from any thread.
- `src/clients/c/tb_client/signal_fuzz.zig:74-88`: the user threads keep calling `notify()` after `stop()` until the shutdown has completed. That
  repeats a lost notification, so this fuzzer can't detect the problem.
- `test "signal"` (`signal.zig:156-232`): calls `stop()` on the IO thread itself, where the race is impossible, and another thread
  keeps calling `notify()` until the shutdown has completed.
- No TODO, FIXME, comment, changelog entry or document describes a lost stop or a hanging close as known or accepted.

## 3. Prior reports

Searched on 2026-12-24:

- Issues and pull requests in `tigerbeetle/tigerbeetle`, all states, with these queries: tb_client deinit hang; client close
  hang; client close deadlock; deinit blocks forever; Signal notify stop race; signal.zig; lost notification signal;
  tb_client shutdown hang; client.Close() hangs; client destroy hangs; client dispose hang; tb_client_deinit; client hang;
  deadlock client; close blocks; stuck close; client shutdown; lost wakeup; signal client; eventfd.
- All of GitHub: "tb_client_deinit", and "tigerbeetle client close hang" in title or body. The unofficial Rust client: "hang", "drop".
- `git log` of `signal.zig`, `signal_fuzz.zig`, `context.zig`, and commit messages about hangs, deadlocks, races and lost
  notifications in the clients. `CHANGELOG.md`. Comments in `src/clients/c`.
- Upstream `main` on that day: the same commit as the source under test, `signal.zig` identical. No fix exists there.
- Two web searches. The Specular case-studies repository has no TigerBeetle entry.

Nothing reports this defect or a part of it. Related reports that were read, and why they are different:

- https://github.com/antstorm/tigerbeetle-ruby/issues/6 and https://github.com/antstorm/tigerbeetle-ruby/pull/3: `tb_client_deinit` hangs at
  process exit. Cause: the Ruby binding holds the interpreter lock during the call, while a callback on the IO thread needs
  it. That can't happen in a C program, and there the IO thread is blocked in the callback instead of waiting for events.
- https://github.com/tigerbeetle/tigerbeetle/pull/2689: introduced the current code. The discussion covers a stop during the callback, and
  a different way in which `cancel_all` could leave the signal stuck. It doesn't cover a stop just before the callback.
- https://github.com/tigerbeetle/tigerbeetle/pull/3509 (closed without merging): one commit always calls the callback in `on_event`, to
  save a tick of latency. It keeps the load of `listening` before the compare-and-swap.
- #3521 (draft, closed): doesn't touch `signal.zig`.
- #3373, #3485, #3754: races between eviction and shutdown, and a leaked IO thread.
- #2884 and tigerbeetle-rust/tigerbeetle-unofficial#59: hang in submit caused by the lock, fixed.
- #2636: Node panic on destroy. #3178, #1716: requests retry forever without a cluster. #232: older design.

Limits: private channels (Slack) and deleted content were not searched. The search relies on GitHub's index.

Novelty: NEW.

Fetched reports are in `prior-report/`.

## 4. Reproduction record

See `logs/measured-batches.txt` for every measured batch, and the other files in `logs/`.
