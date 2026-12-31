# MC-10: investigation (Phase 1, evidence only, no verdict)

Source tree: `aea893f02` (2026-12-18), the head of upstream `main` when this was written. It differs from the
tag `0.18.2` in one file. All line numbers are for `aea893f02`.

Labels used below: **[read]** = seen in the source, **[trace]** = seen in the counterexample,
**[derived]** = follows from code that was read but has not been executed, **[open]** = for Phase 2.

## 1. Code audit

### 1.1 What the code does

A state-syncing replica installs the superblock of a newer checkpoint C and then opens its state machine from the
checkpoint's *own* blocks: free set (acquired, released), client sessions, manifest log. It does not have them, so
the reads go to `read_global_queue` and are answered by peers.

| Step | Where | Fact |
|---|---|---|
| Received block resolves the waiting read | `src/vsr/replica.zig:3499` | `grid.fulfill_block(...)` runs first. **[read]** |
| Then the write to the own disk is started or queued | `src/vsr/replica.zig:3518`, `:3538` | `blocks_missing.repair_block(...)`, `grid.repair_block(grid_repair_block_callback, ...)`. **[read]** |
| The write's completion informs nobody about the checkpoint | `src/vsr/replica.zig:3572-3589` | Only `sync_reclaim_tables()` and `resume_receive()`. **[read]** |
| All own blocks *read* → state machine opens | `src/vsr/replica.zig:1019-1035` | `state_machine_opened = true`; the block writes may still be pending. **[read]** |
| Tables done → withheld acks are sent | `src/vsr/replica.zig:10893-10899` | `sync_tables = null`, `send_prepare_oks_after_syncing_tables()`. Runs right after the open if no table lies in the sync range. **[read]** |
| The gate | `src/vsr/replica.zig:10800-10805` | `sync_grid_done()` = `state_machine_opened and sync_tables == null and grid_repair_tables.executing() == 0`. Pending writes of non-table blocks are not looked at. **[read]** |
| Use of the gate | `src/vsr/replica.zig:7172-7191`, `:8705` | If the gate is open, ops beyond `trigger(C) + pipeline` are acknowledged ("No state sync, the grid and checkpoint can be trusted"). **[read]** |

The information that the gate lacks exists: since 2026-07 `on_block` makes sure that every non-table block goes
through `GridBlocksMissing` (comment at `src/vsr/replica.zig:3510-3517`), and a block stays there until its *write
completes* (`src/vsr/grid_blocks_missing.zig:22-26`, counters `enqueued_blocks_repair`,
`enqueued_blocks_repair_scrub`).

The sibling function for client replies does check the disk: `sync_client_replies_done()` calls
`client_replies.reply_durable()` (`src/vsr/replica.zig:10780-10798`).

### 1.2 Who relies on the acknowledgement

`Checkpoint.durable(C, commit)` = `commit > trigger(C) + pipeline` (`src/vsr.zig`). An op beyond that point can only
commit with acknowledgements that vouch for C, so every replica concludes from `commit_max` alone that a replication
quorum has C.

* `on_join_view` (`src/vsr/replica.zig:2689`): a would-be primary whose next checkpoint is durable forfeits
  **unconditionally**; if the checkpoint is not durable, only a heuristic makes it forfeit for the first
  `replica_count` views, after which it steps up. It does not take over the `commit_max` of the quorum when it
  forfeits. **[read]**
* A replica in status `view_change` does not execute its log unless it is the primary of that view
  (`commit_start_journal_callback`, `src/vsr/replica.zig:4687 ff.`), so the lagging replica cannot reach C on its own. **[read]**
* `repair()` returns early while `!state_machine_opened`, so a primary-to-be without the blocks of its checkpoint never
  starts its view. **[read]**

### 1.3 Reachability

Entry points are the ordinary message handlers `on_view` (state sync), `on_block`, `on_prepare`. No special
configuration. The replica that syncs must be at least two checkpoints behind the target, and the target must not be
durable yet (`on_view_set_checkpoint`, `src/vsr/replica.zig:2851 ff.`).

Durability of the write itself: grid writes on Linux use `O_DIRECT` and `dsync` (`src/stdx/io/linux.zig`,
`dsync_all = true`), so a *completed* write is durable. A queued or in-flight write is lost on power loss or an OS
crash. The test storage behaves the same way: `Storage.reset()` drops all pending writes (`src/testing/storage.zig:283`).

Constants: production (`src/config.zig:130-164`) 1024 slots, compaction 32, pipeline 8 → checkpoints 959/1919, trigger 1951,
last op that does not vouch for the checkpoint 1959. Unit tests (`src/config.zig:245-263`) 32/4/4 → checkpoints
19/39/59, triggers 23/43/63, last non-vouching op 27/47.

### 1.4 Trigger scenario (three replicas) [derived]

1. S (will sync) is down for more than a checkpoint. P (primary) and L commit up to the trigger of C.
2. P reaches C. L has acknowledged the trigger op but goes offline before it learns that it is committed, so L stays at the
   previous checkpoint with everything needed to reach C in its log.
3. S comes back and syncs to C from P. One write of a block of C itself is slow.
4. S opens, has no tables left to sync, acknowledges ops beyond `trigger + pipeline`. P commits them.
5. S loses power. The slow write is gone.
6. P's disk fails for good. L and S are back: two of three replicas, which should be enough.
7. L is primary: `commit_max` says that C is durable → forfeits, every time. S is primary: cannot open C → never starts the view.

### 1.5 Mapping to the counterexample [trace]

`MC_hunt_checkpoint_sync_blocks_lost.bfs1.out` (39 states, `Invariant DurableCheckpointObtainable is violated`; pipeline 1,
trigger of checkpoint 3 = 4; R0 = S, R1 = P, R2 = L).

| States | Event |
|---|---|
| 2-19 | R1, R2 commit ops 1-5; R1 at checkpoint 3; R2 stays at checkpoint 1, `commit_min` 2, has ops up to 5 |
| 20-24 | R0 syncs to checkpoint 3, opens while its block writes are pending |
| 25-29 | tables written, `sync_tables` cleared |
| 30-32 | R0 acknowledges op 6 (first op beyond trigger + pipeline), R1 commits it |
| 33-35 | R0 crashes, writes lost; restarts, not opened; learns `commit_max` 6 |
| 36 | R1's disk is lost |
| 37-39 | view change among R0 and R2 |

`MC_hunt_checkpoint_sync_blocks_live.bfs1.out` (`Temporal property ViewChangeCompletes was violated`) continues the same
prefix: state 43, R2 is primary of view 2 and jumps to view 3 (forfeit); state 45, R0 is primary of view 3 with a join-view quorum,
`opened = FALSE`; then stuttering.

### 1.6 Safeguards found on the way (to be tested, not assumed)

* **S repairs the block from P after its restart** if P is still alive. Only masks the problem while P lives.
* **L executes its log and reaches C itself.** Happens if L knows that the trigger op is committed *and* is in status
  `normal`, or is the primary of its view. `commit_max` after a restart is at least `op - pipeline`
  (`src/vsr/replica.zig:860`), so L must not have an op ≥ trigger + pipeline. While the trigger is uncommitted the primary cannot
  prepare such an op, so this holds by itself if L went offline before the commit.
* **Pings do not carry a commit number** (`src/vsr/message_header.zig:365-401`), so L cannot learn it that way.
* **`tigerbeetle recover` for P**: "requires the cluster to be healthy and capable of view-changing"
  (`docs/operating/recovering.md`).

## 2. Developer knowledge

### 2.1 The contract

`docs/internals/sync.md`:
* the state to sync includes "the grid (manifest, free set, and client sessions blocks)" (line 14);
* "_Durable checkpoint_: A checkpoint whose state is present on at least replication quorum different replicas." (line 46);
* "Sending a `prepare_ok` signals that the replica has a recent checkpoint fully synced. As a consequence, observing a
  `commit_max` sufficiently ahead of a checkpoint signifies the durability of the checkpoint." (lines 150-153);
* "syncing replicas don't contribute to their checkpoint's replication quorum."

`docs/operating/cluster.md`: "A cluster will correctly remain unavailable if too many machine failures have occurred to preserve
data." `docs/concepts/safety.md`: "TigerBeetle also tolerates Gray Failure -- if a disk on a replica becomes very slow, the cluster
falls back on other replicas for durability." A slow write is thus inside the documented fault model.

### 2.2 History

* PR [#2221](https://github.com/tigerbeetle/tigerbeetle/pull/2221) (merged 2024-08, first release 0.16.0) introduced the withholding: replicas that have "not finished syncing the
  tables" "may be falsely and prematurely contributing to the durability of that checkpoint". Its discussion covers trailer
  and manifest blocks that were never *received* (hence the `state_machine_opened` check), not blocks that were
  received and not yet written.
* PR [#3023](https://github.com/tigerbeetle/tigerbeetle/pull/3023) (`d4d444099`, 2025-06-12, 0.16.45) split off `sync_grid_done`: "The reason why syncing replicas withhold prepare_ok
  is to avoid _falsely_ indicating that they have grid blocks from a durable checkpoint."
* The gate ignores pending block writes in all versions checked: 0.16.0, 0.16.45, 0.17.0, 0.18.2, `main`.
* PR [#1496](https://github.com/tigerbeetle/tigerbeetle/pull/1496) fixed the same mistake for client **replies**: "Before `sync_content_done` could return true while some repaired replies
  are still in flight. This is a durability issue: if replica completes the sync, but then crashes _before_ the reply is fully
  written, it won't attempt to fix it subsequently."
* PR [#1179](https://github.com/tigerbeetle/tigerbeetle/pull/1179) review: "At this point, we just finished opening the state machine, but there might be writes to repair the
  manifest log blocks still in progress." The pending writes were known; no consequence was discussed.
* `3c36b7868` (2023-08-31) made "resolve the pending read" and "write the block" two separate actions.
* PRs #3850/#3860 (2026-07) fixed blocks that were *never* written because `GridBlocksMissing` was full. Different path; no mention of
  the time of the acknowledgement.
* `8db37dce6` removed an assertion on `grid_repair_writes.executing()` in dead code. No working guard was ever removed.

### 2.3 Tests and simulator

* `src/vsr/replica_test.zig:953` ("lagging replica advances checkpoint during view change") uses the same topology and expects the
  lagging replica to step up when the newer checkpoint is not durable. It keeps the syncing replica from repairing its grid, "otherwise it
  could help a0 commit past op_prepare_max for checkpoint_2".
* The VOPR excuses a stuck cluster when all core replicas lack the same block: `core_missing_blocks` → "no liveness, {} blocks
  are not available in core" → `cluster_recoverable` returns false and the run is not a failure (`src/vopr.zig:874-895`,
  `:1186-1285`). The stated reason is storage faults (`src/vopr.zig:1015-1016`). The excuse does not check that a fault was injected, so it would also
  swallow this deadlock. **[derived]** It does not say that the behaviour is intended.

### 2.4 Prior reports

Searched: `specular findings lookup` (no records), the case-studies repository (no TigerBeetle entries), GitHub issues and PRs in all states
(16 queries with separate words, plus earlier phrase queries), open PRs (19), open issues (81), issues closed since 2026-07 (23), security advisories
(none published). Raw results: `notes/tracker/`.

* No report of an acknowledgement that is sent before the checkpoint's own blocks are written, nor of the resulting stuck view change.
* Closest: #2221 (same wrong outcome, other path: tables missing), #1496 (same mistake, client replies).
* #3692 (replica wedged after view-change cascade) describes one silent replica with no traffic at all; answered as a network
  problem. Different symptom.
* Limits: keyword search on one tracker; TigerBeetle's Slack is not public and was not searched.

Novelty candidates: `PARTIALLY KNOWN` (cite #2221). Known: a syncing replica can vouch for a checkpoint it does not have, while its *tables* are missing.
New: it still does so while the checkpoint's own blocks are unwritten, and what follows from it.

## 3. For Phase 2 [open]

1. Does the acknowledgement really go out while a block write is pending, and with which latencies?
2. Is the block really missing after the crash, and does the view change really never finish? Do restarts help?
3. Does it recover if (a) the write completes in time, (b) the gate waits for the writes, (c) P comes back?
4. How often does it happen with the default simulated latencies, without holding a write?

# Phase 2: reproduction

Tree: `confirmation/MC-10/worktree` at `aea893f02`, unmodified. Test: `repro/test_bugMC-10_sync_vouches_before_written.sh` and
`.zig` (checksums in `logs/repro_sha256.txt`). Names as in the test: a0 = primary, b1 = lagging replica, b2 = syncing replica.
Times are simulated.

## Levels

| Level | What was tried | Result on the affected code |
|---|---|---|
| 0 | Default latencies, b2 loses power 10 ms to 20 s after its start | 0 outages in 400 runs (`logs/batch_affected_natural_*.log`), 0 in 1200 runs of an earlier version (`logs/batch/`). The block was always on disk in time |
| 1 | The write of the client sessions block hangs; power loss once b2 has vouched | 80 outages in 80 runs (`logs/batch_affected_targeted_*.log`) |
| 1 | A random write of b2 hangs, power loss at an independent random time | 17 outages in 300 runs (`logs/batch_affected_any_*.log`) |
| 2, 3 | Not needed | |

Random writes, by the block that hung (affected code):

| Hung write | Runs | Block lost and checkpoint vouched for | Outages |
|---|---|---|---|
| free set | 25 | 13 | 8 |
| client sessions | 14 | 10 | 7 |
| manifest | 6 | 2 | 2 |
| anything else | 255 | 0 | 0 |

In 8 of the 25 cases in the third column the cluster recovered: b2 had already finished its next checkpoint (59), which does not use the lost
free set or client sessions block. In all 17 outages b2 was still at checkpoint 39 (`logs/explore/recovered.log`). So the
window closes when b2 finishes its next checkpoint, in production 960 ops later.

## Controls (`logs/repro_affected.log`)

| Test | Affected | With `candidate_fix.patch` (`logs/repro_fixed.log`) |
|---|---|---|
| Hung write, power loss, a0 lost | no reply in 600 s | first reply after 25.8 s |
| The same, 9 restarts, `tigerbeetle recover` for a0 | no reply in 900 s | first reply after 25.8 s |
| b1's log proves that op 43 is committed, replay takes longer than 6 s | no reply in 600 s | first reply after 37.6 s |
| Same schedule, fast replay | first reply after 8.5 s | first reply after 10.6 s |
| Hung write completes before the power loss | first reply after 9.9 s | first reply after 10.5 s |
| a0 comes back with its disk after 60 s | first reply 2.0 s later | recovers without a0 |

With the fix: 0 outages in 80 (targeted) and 300 (random) runs with the same seeds. The block was lost as often as before, but in none of the
runs with a lost block had b2 vouched for the checkpoint (`logs/batch_fixed_*.log`).

## Answers to the open questions of Phase 1

1. Yes. b2 acknowledges op 48 while the write is pending. With default latencies the write (10 to 240 ms) is always faster than the
   catch-up. The write had to hang for 2.5 to 15.7 s until b2's log proved the commit (120 runs, `logs/d7_*.log`, `logs/d8_*.log`).
2. Yes, the block is on neither disk, and no view change finishes. Restarts do not help.
3. All three recover: (a) write in time, (b) fixed gate, (c) a0 returns.
4. Never in 1600 runs.

New: b1 does not have to be ignorant of the commit. If its log proves it, b1 replays the log after the restart, but the view change that
starts after about 6 s (`commit_fault`, 3 x 2 s, `src/vsr/replica.zig:1377`) interrupts the replay, and afterwards b1 gives way in every view.
If b1 had already written the block before it went offline, b2 fetches it from b1 and the cluster recovers (`logs/explore/`).

All committed ops are still in the log of b1 or b2 (10 outages checked, `logs/explore/committed_ops.log`).

## Match with the counterexample

Same order of events (table in 1.5) and same violated property: after the loss of a0 no replica can provide the checkpoint that counts as durable. The
continuation in the second trace is also the same: b1 forfeits (`2V: on_join_view: lagging primary; forfeiting (view=2..3 checkpoint=19..39)`), b2
becomes primary with its state machine closed (`0V: on_join_view: view=3 quorum received`), repeated every three views
(`logs/repro_affected_with_replica_logs.log`).

## Regression checks of the candidate fix

* All 259 unit tests pass on both trees (`logs/regress_unit_*.log`).
* VOPR seeds 1 to 108 pass on both builds (`logs/vopr/`, `logs/vopr_long/`). 13 runs (7 seeds) hit my 100 s limit at first. These seeds were
  repeated on both builds with a longer limit and passed.
  The fix changed the course of 6 of these seeds.

## Invalid run

One set of three concurrent runs used a common Zig cache. All three then ran the same binary (the one with the fix), so the "affected" run
passed. The cache stores absolute paths and accepted the files of the other, still existing clone. The logs were
replaced. The script now uses a private cache and checks where its binary comes from. All other binaries were checked: each was built from the
tree that it is attributed to.

## Verdict

`REPRODUCED`, level 1.
