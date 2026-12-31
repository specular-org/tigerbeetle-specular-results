# MC-5 investigation (Phase 1)

Target commit: `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18), which is also the tip of
upstream `main` when checked on 2026-12-24. Paths are relative to the source tree.

## Claim

A replica that crashes between the two WAL writes of a re-prepared op reopens in
`status=recovering_head` and ignores every view-change vote. If the primary is also gone, a
view-change quorum is running and connected but cannot elect a primary.

## Code facts

| Step | Code |
|---|---|
| Primary sends a prepare to the backups before its own WAL write completes | `src/vsr/replica.zig:8585` `replicate`, `:4237` `append` |
| WAL write order: prepare, then the sector with its redundant header | `src/vsr/journal.zig:1789` `write_prepare`, `:1856` `write_prepare_header`, `:1910` `write_prepare_on_write_header` |
| A view change drops truncated ops in memory only; both rings keep them on disk | `src/vsr/journal.zig:1724` `remove_entry` (comment `:1716` "TODO Explore scenarios where the data on disk may resurface after a crash") |
| So a re-prepared op overwrites a slot that still holds (header view a, prepare view a), and a crash after the first write leaves (header view a, prepare view b) | the two rows above |
| Recovery compares the two copies only with each other. Same op, different view: `@O` → `vsr` | `src/vsr/journal.zig:1258`, `:2341` |
| New prepare torn, old header valid: `@C` → `vsr` | `src/vsr/journal.zig:2329` |
| `vsr` replaces the header with a reserved one and marks the slot faulty | `src/vsr/journal.zig:1538` |
| Faulty slot right of the head → head not certain | `src/vsr/replica.zig:7044` `op_head_certain` |
| `log_view == view` and head not certain → `recovering_head` | `src/vsr/replica.zig:895` |
| `recovering_head` drops `exit_view` and `join_view` | `src/vsr/replica.zig:6834`, `:6907` |
| Starting a view change needs `quorum_view_change` exit_view votes (2/3, 4/6) | `src/vsr/replica.zig:2560` |
| The only exit from `recovering_head` is `on_view` | `src/vsr/replica.zig:2998`, `:10069` |
| `view` is sent only by the primary of a started view | `src/vsr/replica.zig:3022` `on_get_view`: `assert(self.primary())` |
| `recovering_head` asks for a `view` only in reaction to other messages, and only the primary index of that view | `src/vsr/replica.zig:11125` `jump_view`, `:11200` TODO |

Nothing in that chain retries with other information or gives up after some time, so the state is
stable until a primary exists, and a primary needs the vote that is being dropped.

## Guards looked for

1. **`log_view < view` on disk.** If the crash comes before the new `log_view` is durable,
   `open()` takes the head from the superblock's `view_headers` and goes to `view_change`
   (`src/vsr/replica.zig:897-902`); the replica can vote. Observed in the first trial (superblock
   view=2 log_view=1, two views in the slot, cluster served requests after 14 s). The stall needs
   the superblock write of the new view to be complete, which is the normal state a moment after
   a replica joins a view.
2. **`torn_prepares()`** (`src/vsr/journal.zig:1359`, added by PR #2345 "to ensure that the replica
   doesn't start up in recovering_head"). It covers a torn prepare whose redundant header "is at
   least a log cycle behind". Here the old header has the *same* op, so `op_max` (`:1369`) already
   includes op N, slot N is outside the searched range, and the case stays `vsr` (observed, see the
   torn runs in Phase 2).
3. **"Discard headers which we are certain do not belong in the current log_view"**
   (`src/vsr/journal.zig:1300-1331`). `view_for_op(N, log_view)` returns `{log_view, log_view}` for
   an op above the view's first head (`src/vsr.zig:1507`), so this rule knows that the old header is
   stale and that the new prepare is the right one. It runs after the case decisions, on the
   already reserved header, so it does not help.
4. **State sync / repair**: needs `view` or `normal`/`view_change` status first
   (`ignore_repair_message`, `src/vsr/replica.zig:6160`: a `recovering_head` replica does not
   install headers).
5. **`tigerbeetle recover`** for the lost machine: waits for the cluster to commit
   `pipeline_prepare_queue_max` requests (`src/tigerbeetle/main.zig:649`,
   `src/vsr/replica_reformat.zig`); `docs/operating/recovering.md` says it "requires the cluster to
   be healthy and capable of view-changing".

No guard covers the durable-`log_view` case.

## Developer intent

- `docs/operating/cluster.md`: "4/6 replicas are required to elect a new primary if the old primary
  fails"; the cluster remains available "provided that at least 4/6 machines have not failed (if the
  primary also failed and a new primary needs to be elected)".
- `docs/concepts/safety.md`: Protocol Aware Recovery keeps the cluster available "unless the data
  gets corrupted on every single replica".
- `docs/operating/monitoring.md`: `recovering_head` = "The replica's persistent state is corrupted".
- `src/vsr/journal.zig:2294-2296` describes this crash and calls it "the most likely" cause of `@O`.
- Upstream commit 190f8bfc3 (2025-02-07) on the row that is now `@O`: "Even though we don't know the
  exact header, we do know the op, so we can avoid `status=recovering_head`. (TODO)".
- `src/vopr.zig:1657-1660`: "Even with faults disabled, a replica may wind up in
  status=recovering_head" and `assert(fault or header_prepare_view_mismatch)`.
- `src/vopr.zig:959-985` `core_missing_quorum`: the simulator does not report a liveness failure if
  too many core replicas are in `recovering_head` "(due to corruption)". It does not check that
  corruption is the reason, so it also hides this case.
- PR #2216, maintainer comment 2287131392: "I worry that with our fault disabling logic we already
  might be masking a real liveness issue, as vopr seems to eager with repairing replicas if there's a
  chance of one more recovering head".
- PR #933, review comment 1245440623: "for `.recovering_head` after a crash this is a fair game — the
  replica isn't considered fully started until it recovered its head". This is the argument for
  calling it a limitation. The user documentation makes no such exception.

## Prior reports

| Item | State | Relation |
|---|---|---|
| Issue #1376 "Allow recovering head replicas to contribute to DVC" | open since 2023-12-20 | same consequence, described for storage faults |
| dotnwat/torx#30 (2026-09-29) | open, other project | same consequence with one bad sector on each of two disks; its control without corruption keeps working |
| PR #2103 "vopr: fix false positive" | merged 2024-07-12 | same on-disk state, treated as a simulator false positive |
| PR #1821, #2711 | merged | same table row, but for ops below the checkpoint |
| PR #2345 | merged 2024-09-27 | torn prepare with a header from an older log cycle |
| PR #3901 "torn prepares v2" | open 2026-07-26 | still skips slots with a valid prepare and slots whose header op is above the checkpoint |
| Issues #1758, #1704, #673, #1510, #1624, PR #1452 | closed | quorum loss through `recovering_head` after storage faults or state sync |

Not found: a report that a crash alone, with undamaged disks, leaves a running view-change quorum
without a primary. Searched with `gh` in issues and PRs for `recovering_head`, `op_head_certain`,
`header_prepare_view_mismatch`, "view change stuck", "crash between prepare and header", "power
loss", "cannot elect primary" and similar (`notes/upstream/`). `specular findings lookup`: no record.

Novelty: PARTIALLY KNOWN.

## Mapping to the counterexample

| Counterexample (3 replicas, view 1, primary R1) | Run (3 replicas, view 1, primary R1) |
|---|---|
| R1 prepares op 1 in view 1; only R0 stores it (states 2-5) | R1 is partitioned with a client and prepares op 5 in view 1; only R1 stores it |
| R2 becomes primary of view 2 and truncates op 1 (6-11) | R0 and R2 start view 2 without op 5 |
| R0 joins view 2, superblock view = log_view = 2 (12-13) | R1 joins view 2, superblock view = log_view = 2 |
| R2 prepares op 1 in view 2; R0 receives it (14-17) | R2 prepares the client's request again as op 5 in view 2 |
| R0 crashes with prepare view 2 / header view 1 (18) and reopens in `recovering_head` (19) | R1 crashes with prepare view 2 / header view 1 and reopens in `recovering_head` |
| R2 crashes (20) | R2 is killed and stays down |
| R1 sends `exit_view` forever, R0 drops it (21-26) | R0 sends `exit_view` every 500 ms, R1 drops it |

The only difference is which replica held the first version: the old primary instead of a backup.
Both run the same `append` → `write_prepare` code. In the 6-replica runs R0, a backup in both views,
is affected as well.

# Phase 2: reproduction

Test: `repro/test_bugMC-5_two_view_slot_blocks_view_change.py` (helper
`repro/test_bugMC-5_crashpoint.c`). Binary: unmodified ReleaseSafe build of the target commit,
`/mnt/run/tigerbeetle/tigerbeetle` (`git_commit=aea893f0…`, `direct_io=true`).

| Level | Batch | No primary and no service | Log |
|---|---|---|---|
| 0 | 3 replicas, `kill -9` of all replicas 0-40 ms after op N of the new view reached the replica | 7/8 | `logs/L0_random_3.txt` |
| 0 | 3 replicas, 0-1000 ms | 4/8 | `logs/L0_random_3_wide.txt` |
| 0 | 6 replicas, 0-40 ms, 4 of 6 up, then 5 of 6 up | 4/4 | `logs/L0_random_6.txt` |
| 1 | 3 replicas, `kill -9` when the header write is about to be submitted | 5/5 | `logs/L1_exact_3.txt` |
| 1 | 6 replicas, same, 5 of 6 up | 3/3 | `logs/L1_exact_6.txt` |
| 1 | 3 replicas, same, observed for 300 s | 1/1 | `logs/L1_exact_3_long.txt` |
| 1 | 3 replicas, same, binary built here from the unmodified tree | 3/3 | `logs/base_exact_3.txt` |
| 1 | 6 replicas, same, binary built here from the unmodified tree | 2/2 | `logs/base_exact_6.txt` |
| 2 | 3 replicas, torn prepare write over the old-view entry (tear injected) | 5/5 | `logs/L2_torn_3.txt` |
| 2 | 6 replicas, same, 5 of 6 up | 2/2 | `logs/L2_torn_6.txt` |

Controls: in Level 0 all 15 trials with a two-view slot were stuck and all 5 without one served
requests (6.9-17.2 s after the restart). In Level 1 a kill after the header write was harmless in
8/8 runs (3 replicas 5/5, 6 replicas 3/3). In Level 2 the same tear over an entry of the last log
cycle was harmless in 7/7 runs (3 replicas 5/5, 6 replicas 2/2): recovery truncated it
(`label=@TruncateTorn decision=cut_torn`) and the replica could vote.

Level 0 ran on an ext4 hard disk that other jobs kept busy, so the window was long. Levels 1 and 2
ran on tmpfs with `--development`, because the kill does not depend on disk timing there.

Liveness checks (`logs/replica_excerpts.txt`, 300 s run):
- The condition for progress is true and stays true: 2 of 3 replicas run and are connected; both have
  op N of view 2 with a valid checksum.
- The assumed timers and handlers run: R0's `exit_view_message_timeout` fires every 0.5 s, 649 votes
  reached R1 in 300 s, R1 handled each of them (`on_exit_view: ignoring`), and R1 asked R2 for a
  `view` message again and again.
- No progress in 300 s. The longest relevant timeout is 10 s (`primary_abdicate_timeout`, maximum
  backoff), the view-change timeouts are 5 s.

Not a way out:
- Restarting the stuck replica: 35/35 (the test of the 36th stuck run, `random_3_5`, ended with a
  timeout after its 60 s result).
- Adding a fifth replica of six: 4/4 still stuck after 40 s.
- `tigerbeetle recover` for the lost replica: not complete after 20 s in 21/21 runs of Levels 1 and 2.
  The same command completed in 1.1-3.7 s in the 15 controls.

Service returned in 35/35 runs where the lost primary was started again, after 1.9-71.8 s.

Discarded first series: `work/superseded_shared_ports/README.md`. One extra run to keep the data
files (5 s observation) was stuck as well.

## The torn variant (case `@C`)

`kill -9` cannot tear a write that the kernel already has, so this needs a power loss. The test
(`torn`) puts the crash between the two writes as in Level 1 and then gives the last sectors of the
new prepare their old bytes back. That is the state a power loss leaves in the middle of this
4-sector write, which the replica was executing a moment before: a disk is only atomic per sector,
`journal.zig:1345-1347` describes torn prepares as a result of a crash, and the project's own
simulator injects them (`src/testing/storage.zig:17`, `:81-83`, `:290-294`).

- The request in the new view has to differ from the old one. Otherwise both prepares have the same
  body and a tear after the first sector changes nothing. So another client sends it.
- The log has to have wrapped (op > 1024, made with `tigerbeetle benchmark`). In the first log cycle
  the redundant header of the slot is reserved and `torn_prepares()` gives up in any case
  (condition 2 in its loop), so there would be no control.
- Result: header (op 1069, view 2) valid, prepare (op 1069, view 3) torn -> `label=@C decision=vsr`
  -> `recovering_head` -> no primary. Control: header (op 47, view 1), prepare (op 1071, view 3)
  torn -> `label=@TruncateTorn decision=cut_torn` -> `normal` -> served.

## Runs that are not in the table

- The first series, because trials shared ports: `work/superseded_shared_ports/README.md`.
- Three single runs made while writing the test, all stuck: `work/keep.out` (5 s observation),
  `work/torn_smoke.txt` (15 s) and `work/smoke_exact.txt` (20 s). The last one checks the test after
  it was extended with `torn`. The counted Level 0 and Level 1 batches ran before that change, which
  moved some code of `exact` but did not change its steps.
- A last run of the finished test from its final location: one `window` and one `torn` trial, both stuck, and
  their two controls, both served (`work/final_check.txt`, 10 s observation).
- The very first trial, `six_900`: not stuck, because of guard 1.

# Test of the suggested fix

`suggested_fix.patch` (`src/vsr/journal.zig` only). Both parts use the view range that
`view_for_op()` already gives for the durable `log_view`:

1. `recover_slots()`: same op, different views, the prepare belongs to `log_view` and the header is
   older -> `fix` (keep the prepare, rewrite the header) instead of `vsr`.
2. `torn_prepares()`: headers that are older than `log_view` allows do not count for `op_max`, and a
   torn prepare over such a header is truncated like one over a header of the last log cycle.

| Run on the patched build | No primary and no service | Log |
|---|---|---|
| 3 replicas, crash between the writes / control | 0/5, 0/5 | `logs/fix_exact_3.txt` |
| 6 replicas, crash between the writes / control | 0/3, 0/3 | `logs/fix_exact_6.txt` |
| 3 replicas, torn prepare / control | 0/5, 0/5 | `logs/fix_torn_3.txt` |
| 6 replicas, torn prepare / control | 0/2, 0/2 | `logs/fix_torn_6.txt` |

Unit tests: 259/259 (`logs/fix_unit_tests.txt`). Simulator: 24/24 seeds pass
(`logs/fix_simulator_seeds.txt`). The seeds are only a regression check. I looked for case `@O` in
the full logs of these 24 seeds (3 of them only for the first 170 s) and of 200 more seeds (12 s
each): none reaches it (`logs/fix_simulator_labels.txt`).

It does not bring back the problem that made upstream drop `fix` for this row (190f8bfc3, a lost
prepare write). There the header is the newer copy and the prepare is outside the range of
`log_view`, so the decision stays `vsr`.

Not covered:
- A crash before the superblock write of the new view is durable (`journal.zig:1311-1312` says that
  prepares of the new view can already be on disk then). `log_view` is still the old view, the header
  is the copy that belongs to it, and the slot stays faulty. By reading the code; not run.
- `recovering_head` after real storage faults. Both need the general change, issue #1376.
