# CR-D-37 investigation: `Timeout.reset()` keeps the backed-off interval

Evidence record for Phase 1, followed by the measurements of Phase 2. No verdict here.

- Source under test: commit `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18). This is also the
  tip of upstream `main`, checked 2026-12-24, and `Timeout.reset()` there is identical.
- Novelty: PARTIALLY KNOWN (section 5), so the code-review x known drop does not apply.

## 1. Code

`src/vsr.zig`, `pub const Timeout`:

| Function | Lines | `attempts` | `ticks` | `after_dynamic` (interval in use) |
|---|---|---|---|---|
| `start()` | 845-852 | 0 | 0 | `= self.after` (line 847) |
| `stop()` | 854-860 | 0 | 0 | `= null` (line 856) |
| `backoff()` | 747-755 | +1 | 0 | new long interval (via 797-824, written at 822) |
| `reset_with_jitter()` | 780-792 | +1 | 0 | new interval around `after` (line 788) |
| `reset()` | 772-778 | 0 | 0 | **left as it is** |

`fired()` (759-770) compares `ticks` with `after_dynamic`, so after `backoff()` + `reset()` the timer
runs for the whole backed-off interval again although `attempts` is 0.

Size of the interval: `rtt * 2 + 1 + U(0, min(999, 2^attempts))` ticks of 10 ms
(`set_after_for_rtt_and_attempts`, 797-824; `exponential_backoff_with_jitter`, 868-899;
`src/config.zig:120-125`: tick 10 ms, rtt_multiple 2, backoff_min 10 ms, backoff_max 10 s). With a
1-tick RTT that is about 10 s at most. Expected elapsed outage at attempt 8 / 9 / 10: about 1.7 / 3.0 /
5.6 s. The interval left in the timer is on average about as long as the outage was so far.

Only two timers ever back off: the primary's `prepare_timeout` (`src/vsr/replica.zig:3688`) and the
client's `request_timeout` (`src/vsr/client.zig:667`). The client never calls `request_timeout.reset()`.
So `prepare_timeout` is the only timer that both backs off and is reset.

## 2. Call chain and call sites

Client request -> `on_request` -> `primary_pipeline_prepare` (`replica.zig:7479-7490`): starts the timer
only if no earlier prepare is pending ("Do not restart the prepare timeout as it is already ticking for
another prepare.").

- `replica.zig:2332`, `on_prepare_ok`: the oldest pending prepare got its replication quorum and a newer
  one is still pending -> `prepare_timeout.reset()`. **This is the affected path.** If nothing is pending
  it calls `stop()` instead (2335), which does clear the interval.
- `replica.zig:3647`, `on_prepare_timeout`, single-replica cluster: returns before `backoff()` is ever
  reached, so the interval is always the configured one. **No effect.**
- `replica.zig:3671`, `on_prepare_timeout`, only the primary's own write is missing. The assert at 3666
  limits it to `quorum_replication == replica_count`, i.e. 2-replica clusters. The timer only retries a
  local write there. By reading only: a delayed retry matters only if that write had not been started.
  **Not exercised.**

Reached during normal operation: yes, whenever a message between replicas is lost while more than one
request is in flight. No special configuration.

## 3. How a prepare gets lost

`src/message_bus.zig` (about 903-951, 1132) drops messages when there is no connection to the peer, when
the 4-entry send queue is full, and when a connection is terminated with messages queued. The protocol
relies on `prepare_timeout` for this (`replica.zig:4621`: "Eventually handled by on_prepare_timeout().").
A silently dead connection is noticed after 17 s (`src/constants.zig:481`, TCP user timeout).

## 4. Trigger scenario and safeguards

1. Several requests are in flight (pipeline of 8, `src/config.zig:155`).
2. The primary cannot reach enough backups for a replication quorum for some seconds. The prepares are
   lost. The timer backs off, correctly: `attempts` reaches 9-12.
3. The network recovers. The timer fires, the oldest prepare is resent and gets its quorum.
4. `on_prepare_ok` calls `reset()`. The next prepare was lost as well. It should be resent after 250 ms,
   but the timer now runs for the old backed-off interval, up to about 10 s.
5. All clients wait, since later prepares cannot commit before the missing one.

Needs at least two pending prepares, both lost. How often the long interval is used depends on the round
trip the timer assumes, because the next firing calls `backoff()` with attempts = 1, i.e. 2 x RTT + 20-30 ms:

- Learned RTT, short network: 30-50 ms. The long interval is used once.
- RTT not learned: 300 ms is assumed (`src/config.zig:121`), so the first retry already sets 610-630 ms, and
  `reset()` keeps that for every further lost prepare. `on_pong` (`replica.zig:1908-1911`) only learns the RTT
  if `round_trip_time_median_ns()` has samples from a quorum of peers (`src/vsr/clock.zig:372`). A 2-replica
  cluster has one peer, so it never does (`rtt=30` in all its logs).

Safeguards that can shorten or prevent the wait:

- **Backup repair** (`replica.zig` about 7604-7760). A backup that notices a gap requests the missing
  prepare. It skips the newest 8 ops (7692-7695), except on every 50th run of the 75-150 ms repair timer
  (7685), i.e. every 3.75-7.5 s. It needs a newer prepare to reveal the gap, so it cannot help when no
  new request arrives. By reading only: it does not cover a lost `prepare_ok`.
- **View change.** If a view-change quorum of backups misses the heartbeats they replace the primary, and
  the new one starts with a fresh timer. Not possible when a view-change quorum is not available.
- **Other backups.** If enough other backups have the prepare, nothing waits.

Consequence: the harm is latency. No wrong or lost data, and the stall ends by itself.

## 5. Developer evidence and prior reports

- PR #2582 (merged 2024-12-19, commit 7fc9d8d2e), "VSR: Timeout backoff is too aggressive": "For timeouts
  which use backoff, the backoff never gets "reset". The first time a timeout ever backs off, that timeout
  interval is forever increased [...]". "When we stop the timeout, restore its duration to the original
  value." Review: "I assumed that this is exactly how our timeouts actually worked!". It introduced
  `after_dynamic`, handled in `start()` and `stop()`. `reset()` was not touched.
- PR #2813 (merged 2025-03-12, commit c35b5e6ef), "vsr: fix reset of prepare_timeout": "we logically move
  onto the next prepare from the pipeline, and want to reset the preapre_tmeout." The call had never been
  reached before ("tautologically false"); this change made it live. Review thread: "if the timeout for the
  _first_ prepare in the wait queue fired a couple of times, and we haven't yet got our ok for that
  message, it means that our retransmissions so far were not effective, and we'd better retry _later_.
  Basically, so far the timeout _intends_ to track specifically the event of advancing through first
  prepare in order."
  So backing off while nothing gets through is intended, and starting over on progress is intended too.
- PR #3643 (merged 2026-04-16, commit 2b9172ab9), "vsr: make repair less eager": the backup now waits for
  a recent missing prepare "to arrive via normal replication, instead of eagerly repairing it", and repairs
  unconditionally "every [3.75s, 7.5s]". This makes the primary's timer matter more.
- PR #2557: lowered the timeout from 500 to 250 ms because of slow progress ("So the cluster isn't
  deadlocked, just slow.").
- `src/vsr.zig:776` "TODO Use self.prng to adjust for rtt and attempts." (2021, commit 12600ef35) does not
  describe this failure. It predates `after_dynamic`.
- `docs/concepts/safety.md:55-57`: "If a replica's disk becomes slow or the network interface starts
  dropping packets, TigerBeetle automatically adjusts replication topology to ensure that the slow replica
  doesn't affect user-visible latencies". `docs/operating/cluster.md:20-22`: available with 3/6 replicas.
- Tests: no test exercises `Timeout.reset()`, `backoff()` or `after_dynamic`; none asserts this behaviour.

Search done: 12 keyword searches of issues and PRs; comment search for `after_dynamic` (0 hits); all 3,930
PR review comments since 2024-12-16 (9 keyword hits, none about this); 82 open issues and 19 open PRs;
git log and blame of the sites. Read and excluded as different problems: #2739, #2942, #2976, #3035, #3692,
#2587, #2635, #2761, #2821, #2957, #3093, #3187, #3263, #3599, #3704, #3851. Raw output: `search/`.
The Specular case-studies repository has no TigerBeetle entry; `specular findings lookup` returned `[]`.

Classification: PARTIALLY KNOWN. Known: a backed-off interval outliving the backoff, fixed for `stop()` /
`start()` in #2582, and the missing `reset()` call on a busy pipeline, fixed in #2813. Not reported
anywhere: `reset()` itself keeps the interval, so the call #2813 enabled does not shorten the wait.

## 6. Measurements

### Binaries

| Label | Source | sha256 |
|---|---|---|
| `head`, `head2`, `final-head` | aea893f, unmodified | 76cd14134f580702dad142dbb4326723efcb8ab65a8a819f37fc0ac5f60930f4 |
| `fix-base`, `final-fix-base` | aea893f + `fix/fix-base.patch` | 59e4399d8c8335841ad9a4a4c333666019f79d1e79eff65218757dc30c1d1bab |
| `fix-min`, `final-fix-min` | aea893f + `fix/fix-min.patch` | 5bb72f999cf869db9c144eaadd72500cb7a7e8d70b2423877162aa23c206b305 |

All built with `zig build -Drelease` (0.16.0); `version --verbose` is the same for all three. The unmodified
binary was already present; rebuilding aea893f here gave the same sha256.

### Method

Black box: `format`, `start`, `benchmark`, and an external network fault (TCP proxy, or a detached virtual
switch port for `silent`). A trial counts as triggered when the last backoff was above 250 ms, the next
prepare took more than 500 ms, and no client got a reply for more than 500 ms, all measured from the reset.

### Unmodified code

| Scenario | Cluster and outage | Per run | Total | Longest stall |
|---|---|---|---|---|
| steady | 3 replicas, 1 down; link down 6 s | 4/6, 6/6, 4/6 | 14/18 | 5157 ms |
| busy | same, clients never pause | 5/6, 5/6, 6/6 | 16/18 | 5650 ms |
| quiet | same, no new requests afterwards; 15 s | 6/6, 5/6 (*), 5/6 | 16/18 | 8843 ms |
| silent | as steady, packets vanish, no proxy; 20 s | 4/6, 3/6 | 7/12 | 4779 ms |
| sites2 | 2 replicas, none down; link down 6 s | 5/6 | 5/6 | 4572 ms |
| sites3 | 3 replicas, none down; all links down 6 s | 2/6, 0/6 | 2/12 | 1613 ms |
| sites6 | 6 replicas in 3 sites, none down; inter-site links down 6 s | 1/4, 2/6 | 3/10 | 1911 ms |
| draft | steady, with a first draft of the script | 1/3 | 1/3 | 4262 ms |

(*) One trial did not start: port clash between test scripts run side by side (`AddressInUse`). It counts as
not triggered. Fixed by giving each process its own loopback address.

- In all 26 trials where the timer ended the wait and the interval used was recorded, it equals the last
  backed-off interval (`after=X..` in the next backoff line). Example: `logs/decisive-quiet.txt`.
- Baseline in every trial: when the outage begins, the first lost prepare is resent after 240-308 ms
  (240-255 ms unless the machine was heavily loaded).
- The time from the link coming back to the first quorum (up to 9 s) is reconnecting plus the intended
  backoff. It is not counted as part of the stall.
- A view change stops the timer. That happened in 1 steady, 7 sites3 and 7 sites6 trials.

### Fixed code (negative controls)

| Build | Trials | Triggered | Longest stall | Median time to clear the backlog, quiet |
|---|---|---|---|---|
| fix-base: `after_dynamic = after` | 42 (steady 12, quiet 12, busy 6, silent 6, sites3 6) | 0 | 314 ms | 1.77 s |
| fix-min: `after_dynamic = @min(after_dynamic, after)` | 60 (steady 12, quiet 12, busy 12 (*), silent 6, sites2/3/6 6 each) | 0 | 496 ms | 0.50 s |

- The timer always used 250 ms after a reset. (*) One busy trial did not start (same port clash).
- The 496 ms: in that trial (`final-fix-min-silent-5`) the prepares got their quorums one by one from 0 to
  474 ms, but the load generator logged all eight replies at 496 ms. Not explained, and not the timer. The
  next longest is 316 ms.
- fix-base sites3 had a view change in all 6 trials, so it says nothing about the timer there.
- The head2/final batches ran side by side with the fixed builds. Other jobs loaded the machine during the
  final busy, sites3, silent and sites6 batches (load average up to 130).

### Tests in the tree

- New unit test (`fix/*.patch`, "Timeout: reset() after backoff()"): fails on the unmodified code
  (`logs/unit-timer-test-only.txt`), passes with either fix.
- All 61 tests in `src/vsr/replica_test.zig` pass with either fix (`logs/unit-cluster-*.txt`).
- Simulator (VOPR), seeds 1-8, passes with fix-min (`logs/vopr/`).
- Not run: the rest of the unit tests, integration tests, longer simulator runs.

## 7. Corrections to earlier assumptions

- "The cluster must already be missing a replica" is wrong: see sites2, sites3, sites6.
- "The long interval is used only once" holds only if the timer has learned a short RTT (section 4).

## 8. Not exercised

- A lost `prepare_ok` instead of a lost prepare. By reading, it takes the same path in the primary.
- `replica.zig:3671` (2-replica cluster, only the primary's own write is missing).
- Clusters with a round trip above about 110 ms. By reading, 2 x RTT alone then approaches or exceeds 250 ms.
