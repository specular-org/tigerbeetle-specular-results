# MC-14 investigation (evidence only)

Source: `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18), which is also the head of upstream
`main` on 2026-12-24. `src/vsr/replica.zig` is identical in both. Paths are relative to the source.

## 1. Code audit

### What the code does

| Step | Where | What |
|---|---|---|
| Client request, no synchronized clock | `src/vsr/replica.zig:1974-1986` | The request is dropped. `primary_abdicate_timeout.start()` if it is not ticking. Requests with `client == 0` (pulse, upgrade) skip the clock check. |
| Clock state | `src/vsr/clock.zig:346-359`, `:382-393` | `realtime_synchronized()` is null when the epoch is not synchronized. An epoch expires after 60 s (`clock_epoch_max`, `src/config.zig:127`). |
| Clock quorum | `src/vsr/replica.zig:1201-1214` | `quorum_replication`: 2 of 3, 3 of 6. |
| Pulse | `src/vsr/replica.zig:3963-3991` | Every 100 ms. Uses `clock.realtime()`, which needs no synchronization, and `pulse_enabled()`. |
| `pulse_enabled()` | `src/vsr/replica.zig:11459-11476` | Checks AOF recovery, a pulse in the pipeline, solo, upgrade. Not the clock, not the abdication. |
| Pulse needed | `src/state_machine.zig:5060-5065` | When the next pending transfer is due to expire. |
| Prepare starts the timer again | `src/vsr/replica.zig:7485-7490` | `primary_abdicate_timeout.start()`, when no other prepare is waiting. |
| Every new `prepare_ok` | `src/vsr/replica.zig:2292-2297` | `primary_abdicating = false`, and `primary_abdicate_timeout.reset()` before the quorum. |
| Quorum, no other prepare | `src/vsr/replica.zig:2334-2336` | `primary_abdicate_timeout.stop()`. |
| Timer fires | `src/vsr/replica.zig:1367-1371`, `:3702-3713` | After 10 s: `primary_abdicating = true`. |
| Abdicating | `src/vsr/replica.zig:11428-11436` | The primary sends no `commit` heartbeats, so that the backups change the view. |
| Backup | `src/vsr/replica.zig:2045-2047` | A new prepare counts as a heartbeat, a pulse too. |

### Call chain

Client library -> `on_request` (drop, start the timer) on the primary. In parallel, in the same
process: tick -> `on_pulse_timeout` -> `send_request_pulse_to_self` -> `on_request` (`client == 0`)
-> `primary_pipeline_prepare` -> `on_prepare` on the backups -> `on_prepare_ok` on the primary.

### Reachability

- Pulses are normal operation: any pending transfer with a timeout causes one when it expires.
- A primary without a synchronized clock that still replicates needs an environment fault. The clock
  quorum is the replication quorum, so a network partition alone is not enough: either the clocks
  that the primary can hear disagree with it, or its pongs are lost.
- No caller filters pulses when the clock is lost.

### Trigger scenario

Three replicas, primary P, backups O and S. Pending transfers with timeouts exist. S's wall clock is
wrong by more than the tolerance, and the link P-O is down (or: P's pongs are lost). P loses its
synchronized clock after 60 s, and drops all client requests. Pending transfers expire less than
about 11 s apart. P stays primary.

### Safeguards, and what they do here

| Safeguard | Result |
|---|---|
| Abdication | This is the one that is defeated. |
| Fault detector of the backups | Sees heartbeats and prepares, so it does not fire. |
| Client retry (`src/vsr/client.zig:666-682`) | Resends for ever, no error for the application. The request is dropped each time. |
| Clock resynchronization | Not while the faults last. |

### Bound

Not for ever. New pending transfers cannot be created while requests are dropped. The state ends when
the gap between two expiries is longer than the abdication timer (10 s) and the detection by the
backups (1.5 s with idle heartbeats), or when the faults are repaired.

## 2. Developer knowledge

- https://github.com/tigerbeetle/tigerbeetle/pull/2311 (merged 2024-09-13, commit 7e211a63e, release
  0.16.2): "If primary clock is out of sync (for example, all pongs are dropped), it drops all incoming
  requests, but otherwise appears fully functional to the backups (commits still go through). This way,
  a primary with broken clock can deadlock the cluster. To fix this, let the primary abdicate if it is
  unable to convert a request to prepare."
  And: "Resetting clock sync condition on the prepare_ok feels a bit odd, but I think that is fine, as
  we are still making progress." Pulses are not mentioned in the PR or its comments.
- https://github.com/tigerbeetle/tigerbeetle/pull/476 (commit a56bfbc09, 2023): "It is essential that
  the primary step down if it cannot make progress."
- `src/vsr/replica_test.zig:545-566`, test "Cluster: network: primary no clock sync": "When primary
  can't accept requests because the clock is not synchronized, it must proactively abdicate (the rest
  of the cluster doesn't know that there are dropped requests)." It loses the pongs to the primary. Its
  state machine never needs a pulse (`src/testing/state_machine.zig:160-164`), so it cannot see this.
- `docs/reference/sessions.md:64`: "the TigerBeetle client will never time out".
- No comment, document or test states that a primary without a clock should stay in office.

## 3. Prior reports

Searched on 2026-12-24 with the GitHub API, read-only: issues and pull requests in every state, about
23 queries (abdicate, abdicating, abdication, primary_abdicate_timeout, pulse, clock,
realtime_synchronized, liveness, unavailable primary, partition clock, ...), all 101 open issues and
pull requests, and the history and blame of the lines above. `specular findings lookup`: no record.

| Report | Relation |
|---|---|
| PR 2311 (merged) | The same wrong outcome without pulses. Its fix is what the pulses defeat. |
| PR 3528 (merged, test) | Another trigger: the primary receives nothing at all. |
| PR 476 (merged) | Introduced the abdication. |
| PR 3471, 1657, 1723, issue 3692 | Not this defect. |
| `src/vsr/replica.zig:2392-2395`, "Known issue" | Another trigger: a one-way partition. |

Novelty: PARTIALLY KNOWN. Known: a primary without a synchronized clock can stay in office and drop all
requests (PR 2311). New: pulses need no synchronized clock, and their prepare_oks cancel the abdication
which fixed that.
