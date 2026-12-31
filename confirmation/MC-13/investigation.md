# MC-13 investigation record

Source: `aea893f0298328321d57015d84717082358c2d2d` (0.18.2-2), which was also the head of upstream
`main` when checked on 2026-12-24. Evidence only; the verdict is decided after Phase 2.

## Step 1. Code audit

### Cited code

| Where | What it does |
|---|---|
| `src/vsr/replica.zig:3975` | `on_pulse_timeout` reads `self.clock.realtime()`, the raw OS clock of this replica |
| `src/vsr/replica.zig:3976-3982` | takes the max with `prepare_timestamp`; if a pulse is due, raises `prepare_timestamp` to it |
| `src/vsr/replica.zig:3988` | sends itself a `pulse` request (`client = 0`) |
| `src/vsr/replica.zig:1974-1987` | `on_request`: `client == 0` uses `header.timestamp` (0); everyone else must pass `realtime_synchronized()` or the request is dropped |
| `src/vsr/replica.zig:7386-7394` | `primary_pipeline_prepare`: timestamp = max(max(prepare, commit) + 1, request time), so the raised value is what the pulse carries |
| `src/vsr/clock.zig:336-337` | doc of `realtime()`: "This should never be used by the state machine, only for measuring clock offsets." |
| `src/state_machine.zig:5060-5065` | `pulse_needed`: `timestamp_next <= expires_at_max`; `timestamp_next` starts at the minimum, so the first pulse after a start is always due |

### Call chain

`tick()` -> `pulse_timeout` (every 100 ms on an idle primary, `replica.zig:1432-1436`) ->
`on_pulse_timeout` -> `send_request_pulse_to_self` -> `on_request` -> `primary_pipeline_prepare` ->
prepare replicated to all -> `commit` on all -> `ExpirePendingTransfersWorker.execute`.
Reached in normal operation, with no unusual configuration.

### Real consumers of the wrong value

- `src/state_machine.zig:5321-5322` releases `debits_pending` / `credits_pending` of every transfer
  with `expires_at` before the wrong time.
- `src/state_machine.zig:4131` answers a later post with `pending_transfer_expired`.
- `src/vsr/replica.zig:7386-7394` derives every later timestamp from the raised value.

### Safeguards looked for

- `realtime_synchronized()` clamps the time to the interval that a quorum of clocks agrees on. It
  works (control `primary-no-expiry`), but pulses do not go through it.
- Backups do not compare the timestamp of a prepare with their own clock. The only checks are
  `timestamp != 0` (`message_header.zig:802`) and monotonicity (`replica.zig:5453`).
- Nothing takes the time back: `prepare_timestamp` and `commit_timestamp` only grow, across view
  changes (`replica.zig:9783-9791`) and restarts (`clock.zig:35-38`).
- A cluster of one uses its own clock for requests too, by design (`clock.zig:225-226`).

### Trigger scenario

The wall clock of the primary is ahead of the other replicas (operator error, NTP failure, VM resume,
wrong hardware clock at boot). This is a fault the design names: `clock.zig:40-46` lists "an operator
error which incorrectly adjusts primary's local clock to be far in the future, which, due to
monotonicity requirement, could render the cluster completely unusable" as the reason for the
cluster-wide clock.

## Step 2. What the developers know

- Blame: `replica.zig:3975` is from `f3ecc91bf` (2024-03-06, "Pulse on vsr.Timeout for idle
  clusters"). `replica.zig:1974` is from `791245978` (2024-03-14, "Review Adjustments"); until then the
  self-sent pulse also went through `realtime_synchronized()`. Neither message explains the clock
  choice.
- PR 1657 (pulse introduced). The reviewer asked whether the timestamp update in `on_pulse_timeout`
  could go away (r1523976629, r1525284773) and noted that `on_request` may drop a pulse while the clock
  is not synchronized (r1525330733). Raw against agreed time was not discussed.
- PR 3025 (r2175128669, 2025-06-30). The author of the pulse code questions another use of
  `clock.realtime()`: "The `realtime()` comment says that it should be used only for measuring clock
  offsets." The answer accepts it there because that use is a metric.
- PR 2311 made the primary abdicate when its clock is not synchronized. It covers client requests only.
- Documented promises:
  - `docs/coding/time.md:34-36`: clocks are aggregated "to prevent a replica with a bad clock from
    issuing incorrect timestamps".
  - `docs/reference/transfer.md:337`: "Pending balances will never be removed before its expiry."
  - `docs/ARCHITECTURE.md:496-499`: a quorum keeps the primary's clock "within an acceptable error
    margin".
- Tests: none covers it. The simulator gives every replica the same clock with zero offset
  (`src/testing/cluster.zig:262-264`, `src/testing/fixtures.zig:35-50`), and nothing sets another
  offset. The state machine of `replica_test.zig` never needs a pulse
  (`src/testing/state_machine.zig:160`).
- Jepsen (0.16.11) injected clock faults but left this area out: "TigerBeetle includes a timeout
  mechanism for pending transfers. We do not know how to robustly test this system".

## Step 3. Known status: NEW

No report of this defect, or of part of it, was found. Searched on 2026-12-24:

- Issues and PRs in any state, by code: `on_pulse_timeout`, `pulse_needed`, `realtime_synchronized`,
  `prepare_timestamp`, pulse + clock / realtime / timestamp.
- Issues and PRs by symptom: `pending_transfer_expired`, "pending transfer" + timeout + expired,
  expired + early, expire + clock, clock + ahead / skew / drift / synchronized, timestamp + future,
  "wall clock", "system time", "cluster time", NTP, time + jump, unsynchronized.
- All branches of the repository for changes to these reads, the changelog, and upstream `main`.
- The Jepsen report, the web, and the Specular case studies (no TigerBeetle entry).

Closest hits, all different: 2120 (pulse never fired in idle clusters), 3318 (`pulse_next_timestamp`
reset), 3658 (panic while expiring many transfers), 2311 (abdication, requests only), 2499 (RTT hides
unsynchronized clocks), 3971 (question about deadlines), 3945 (client eviction).

Limit: GitHub Discussions and chat are only covered through web search.

## Phase 2 trials

Level 0 was enough: real processes, the public client (`tigerbeetle repl`), an unmodified release
binary, no added delays, no injected state, no source change. The clock fault itself is applied from
outside to one process. Script: `repro/test_bugMC-13_pulse_clock.py`; all batches: `run_batches.sh`.

Binary: `/mnt/run/tigerbeetle/tigerbeetle`, sha256 `76cd14134f58...f60930f4`. Building the unmodified
source at `aea893f` gave a byte-identical file, so its origin is certain.

### Final script

| Batch | Bug trials | Controls affected | Log |
|---|---|---|---|
| +2 h, clock steps while running / is wrong from the start | 10/10 and 10/10 | 0/12 | `logs/main.txt` |
| +60 s, 40 s hold | 3/3 | none run | `logs/one_minute.txt` |
| production flags, O_DIRECT, ext4 / ext3 | 1/1 | 0/1 | `logs/production_bug.txt`, `logs/production_control.txt` |
| the first batch on the fixed build | 0/20 | 0/12 | `logs/fixed.txt` |

### Earlier runs of the same steps (`logs/earlier/`)

These used the script before it checked which replica was the primary (step 8 of a trial).

| Batch | Bug trials | Controls affected |
|---|---|---|
| the same batches as above | 20/20, 3/3, 1/1 | 0/13 |
| +2 h again, on an overloaded machine (`ab/baseline.txt`) | 19/20 | 0/12 |
| +2 h, fixed build (`ab/patched.txt`) | 0/20 | 0/12 |

The one miss is `ab/baseline/primary-steps-10`. Other jobs had pushed the load average above 300, and
the event loops of all three replicas stalled for 1.2 s. The cluster elected replica 2 at the moment of
the clock step (14:20:22.225), before replica 1 had sent a pulse with its wrong clock. From then on the
wrong clock belonged to a backup, which is harmless, as the control `backup-steps` shows. In three more
trials of that run the primary also changed while the clock was wrong, but one pulse had already gone
out, and all later timestamps were wrong although the new primary had the right time.

That run is why the script now reads from the write-ahead log which replica stamped the requests, and
reports SETUP LOST instead of "clean". Applied to all 170 recorded results of these runs, the check
flags that one trial and changes no other result. So no control, and no clean trial of the fixed build,
passed only because the wrong clock was on the wrong replica.

### While the script was being written

49 of 56 bug trials triggered. The other 7 did not run to the end, all because of the setup: 2 malformed
client commands, 3 client timeouts while replicas were still starting on a busy disk, 1 wrong assumption
about the first primary, 1 port shared by two clusters. None ended with the correct behaviour. Those
logs were overwritten.

### Same defect as in the counterexample

| `MC_hunt_time_pulse.bfs1.out` | Scenario `ahead-at-start` |
|---|---|
| state 2, `MCClockJump(1)`: the clock of replica 1, primary of view 1, is ahead | replica 1 starts 2 h ahead and becomes primary of view 1 |
| state 3, `MCOnPulseTimeout(1)`: op 1, a pulse of client 0, carries that time | op 1, view 1, pulse, client 0, +2 h, in the logs of all replicas |

The scenario `primary-steps` adds an open hold, which shows the harm to a client.

## Test of the fix

`fix.patch` changes one statement: `on_pulse_timeout` reads `realtime_synchronized()` and returns if the
cluster has not agreed on a time.

- Reproduction on the fixed build: 0/20 in each of two runs, controls clean. Pulses still work: the
  1 s hold was gone after 4 s in every trial.
- Unit tests: all 259 pass (`build/unit.log`).
- Simulator: seeds 1301 to 1316 pass (`build/vopr-patched/summary.txt`). It runs the real state machine,
  but it cannot see this defect, because all its replicas share one clock offset.

Not tested: what happens to expiry while the primary has no agreed time. By the code, expiry pauses until
the clocks agree again or a client request makes the primary abdicate.

The worktree is back to the unmodified source. The build trees were removed; `build/patched/bin/` keeps
the fixed server.

## Limits

- One machine, three replicas. Each replica got its own wall clock by shifting the results of
  `clock_gettime(CLOCK_REALTIME)` for its process (`repro/test_bugMC-13_wallclock.c`); no real host
  clock was changed.
- Clock errors of +60 s and +2 h. Smaller errors and clocks that are behind were not tried.
- The 1 s hold was watched for 4 s. That it stays open until true time catches up follows from the code.

## Affected releases

The raw read is as old as the pulse itself. The first tagged release that contains it is 0.15.0; upstream `main` still has it.
