# Bug Report — TigerBeetle

## Summary

- Scenarios tested: 6, and the interactions between them
- Bugs found: 18
- Configs run: all 30 `MC_hunt_*.cfg`, 19 for safety and 11 for liveness (see Coverage)

Source: commit `aea893f0298328321d57015d84717082358c2d2d`. The specification accepts all 81 traces of the instrumented code (86,250 events). The searches of `MC.cfg`, the general check of the protocol, found no violation.

**What matters most**

- Bugs 1 and 6 lose an op that was committed and may already have been answered.
- Bugs 2, 3 and 4 stop a cluster for good after one power loss, although every acknowledged op is still there. Bug 5 stops it until a missing replica returns.
- Bug 10 leaves a checkpoint that no replica can provide and stops the cluster. Bug 7 loses the reply to a client. Bug 9 ends a replica with a panic.
- In Bugs 14 to 17 the cluster serves no client although enough replicas are healthy.

For 17 of the 18 bugs there is a trace of the real code, recorded in the project's own simulated cluster, that shows the defect or at least its first step. Each bug says what its trace shows. For Bug 4 there is no trace; phase 1 reproduced it in the same cluster.

| Bug | Ledger | What goes wrong | Property that fails | States |
|---|---|---|---|---|
| 1 | D-1 | A committed op is truncated | `CommittedOpSurvives` | 20 |
| 2 | D-2 | After a power loss no view starts any more | `ViewChangeCompletesWithAll` | 106 |
| 3 | D-3 | The same, with a different damage to the log | `ViewChangeCompletesWithAll` | 104 |
| 4 | – | The same, in a cluster whose log has not wrapped yet | `ViewChangeCompletes` | 11 |
| 5 | D-4 | Two healthy replicas of three cannot start a view | `ViewChangeCompletes` | 26 |
| 6 | D-5 | A committed op is truncated after `tigerbeetle recover` | `CommittedOpSurvives` | 67 |
| 7 | D-7 | The reply to a waiting client is lost for good | `LatestReplyObtainable` | 44 |
| 8 | D-8 | A replica never repairs replies that its peers have | `RepliesEventuallyRepaired` | 44 |
| 9 | D-9 | A replica panics after a state sync | `ReplyWriteConsistent` | 70 |
| 10 | D-10 | No replica can provide a durable checkpoint, and no view starts | `DurableCheckpointObtainable` | 39 |
| 11 | D-13 | A client is told that its live session is gone | `EvictionSound` | 41 |
| 12 | D-14 | An upgraded client is rejected as too new | `EvictionSound` | 37 |
| 13 | D-15 | One wrong clock moves the time of the cluster | `PulseTimestampBounded` | 3 |
| 14 | D-16 | A primary without a synchronized clock serves no client and stays | `PrimaryServesOrSteps` | 9 |
| 15 | D-18 | A primary whose disk hangs serves no client and stays | `PrimaryServesOrSteps` | 12 |
| 16 | D-19 | A primary that receives no requests stays | `PrimaryServesOrSteps` | 5 |
| 17 | D-20 | Two healthy replicas of three cannot start a view | `PrimaryServesOrSteps` | 22 |
| 18 | D-22 | The cluster upgrades without one of its replicas | `UpgradeQuorumCurrent` | 12 |

**Reading this report**

- Bug n is finding `MC-n` in `findings.json`. The rows MC-1 to MC-14 in section 6.1 of the modeling brief are numbered differently; the text calls them "brief MC-n". "Ledger D-n" is a row of the defect ledger in section 6.2.
- Counterexamples are TLC logs in `spec/output/`, named `<config>.<variant>.<bfs or sim><number>.out`. Names without a directory are also there. The config of a variant is in `spec/output/cfg/`.
- State numbers are those of the log. Event n of a trace is line n + 1 of its file, because the first line holds the configuration.
- R0, R1, ... are replicas, and the primary of view v is R(v mod N). If N is not given, it is 3.
- *Nack*: "I have never acknowledged this op." With enough nacks a new primary truncates the op. *Faulty*: a log slot that may have held a lost op and must not be nacked. `recovering_head`: the status of a restarted replica that does not know its newest op; it does not vote. *Durable checkpoint*: a replication quorum is said to have all of it, so the log before it may be discarded.

---

## Bug 1: After two restarts a replica forgets that it lost a prepare, and a committed op is truncated

- **Scenario**: 1, WAL recovery and the right to nack (ledger D-1, brief MC-1)
- **Invariant violated**: `FaultySlotSticky`, `NackSound`, `CommittedOpSurvives`; `TruncateAboveCommitMax` in a variant
- **Config**: `MC_hunt_wal_recovery.cfg`, `MC_hunt_wal_recovery_committed.cfg`
- **Counterexample**: 20 states to the lost op, `spec/output/MC_hunt_wal_recovery_committed.bfs1.out`. Shorter ones for the earlier steps: 10 states to the forgotten mark (`MC_hunt_wal_recovery.bfs1.out`), 14 states to the false nack (`MC_hunt_wal_recovery.rest1.bfs2.out`). Variant: 21 states (`MC_hunt_wal_recovery_committed.rest1.bfs1.out`)
- **Faults needed**: one prepare write that completes without effect, two restarts of that replica, a late or missing primary
- **Seen in real executions**: `traces/wal_lost_write.ndjson` violates `FaultySlotSticky` at event 270 and `NackSound` at event 300. The same run continued in `traces/findings/wal_lost_write.ndjson` loses the committed op at event 307

### Trace Summary

Three replicas, primary R1 in view 1. All slots share one header sector.

1. States 2-9: R1 prepares ops 1 and 2. R2 receives both. The prepare write of op 1 at R2 completes without effect. R2 writes the header of op 1 and acknowledges op 1.
2. State 10: R1 commits op 1 with its own acknowledgement and that of R2. Op 1 is now committed.
3. States 11-12: R1 crashes and restarts. It still has op 1 and votes for view 2 with it, but this vote does not reach R2 in time.
4. States 13-14: R2 crashes and restarts. The slot of op 1 has a header without a prepare, so R2 marks it faulty. This is correct.
5. State 16: R2 repairs the header of op 2. This write covers the whole sector and stores a valid *empty* header for slot 1.
6. States 17-18: R2 crashes and restarts again. Slot 1 now looks as if it had never been used. The slot is clean.
7. State 19: R2 votes for view 2 and nacks op 1, which it has acknowledged.
8. State 20: R2 is the primary of view 2. With the vote of R0, which never received op 1, it has two nacks and truncates the committed op 1.

In the variant (21 states) R2 hears of the commit before it votes. It then truncates below its own `commit_max`. The code stops here with an assertion (`src/vsr/replica.zig:9696`), so the loss is not silent.

### Root Cause

Recovery marks a slot as faulty if it finds a header without its prepare, and it must keep this mark across restarts. For this purpose the on-disk header has to stay invalid until the prepare is repaired. The comment at `src/vsr/journal.zig:1176-1197` explains this rule and describes exactly this failure.

`recover_slot` follows the rule and sets the checksum of the redundant header to 0 (`src/vsr/journal.zig:1572-1575`). Directly after the loop, `recover_slots` copies `headers` over all of `headers_redundant` (`src/vsr/journal.zig:1292-1297`), and an assertion demands that both are equal (`src/vsr/journal.zig:1690`). The invalid checksum is lost. The branch of `header_sector` that writes an invalid header (`src/vsr/journal.zig:2154-2159`) can therefore never run, and the next write of this sector stores a valid reserved header. After the next restart the decision table finds two reserved headers (case @L, `src/vsr/journal.zig:2338`) and takes the slot as empty.

### Affected Code

- `src/vsr/journal.zig:1292`: the copy that overwrites the invalidated headers
- `src/vsr/journal.zig:1574`: the invalidation without effect
- `src/vsr/journal.zig:1690`: the assertion that forbids an invalid header
- `src/vsr/journal.zig:2154`: the branch that never runs
- `src/vsr/replica.zig:8878`: the vote that nacks the clean slot

### Recommendation

Copy `headers` to `headers_redundant` only for slots that are not faulty, and limit the assertion at line 1690 to these slots. In the model this removes all violations of the two safety configs, with all three invariants on (3,283,563 and 2,345,717 distinct states, not finished, but deeper than the counterexamples).

---

## Bug 2: Queueing an op destroys the proof that its write was torn, and no view starts after a power loss

- **Scenario**: 1, WAL recovery and the right to nack (ledger D-2, brief MC-2)
- **Invariant violated**: `ViewChangeCompletesWithAll` (liveness)
- **Config**: `MC_hunt_wal_recovery_queued_live.cfg`
- **Counterexample**: 106 states, `spec/output/MC_hunt_wal_recovery_queued_live.bfs1.out`. The last state is stuck: no action that the property relies on can change it any more
- **Faults needed**: one power loss that tears the same prepare on a replication quorum (two of three replicas)
- **Seen in real executions**: `traces/wal_torn_newest.ndjson`. After the power loss two replicas open in `recovering_head`, and no view starts in the 30 s of the test

### Trace Summary

Three replicas, primary R1 in view 1. The log has 7 slots in one header sector and has wrapped once.

1. States 2-85: ops 1 to 6 are committed on all replicas, and checkpoint 5 is durable.
2. States 86-91: ops 7 and 8 are prepared. All replicas have both in memory and none on disk. Queueing op 8 replaces the redundant header of its slot in memory: the header of the old op 1 becomes a reserved one.
3. States 92-94: the prepare of op 7 reaches the disk of every replica. The write of its header starts. It covers the whole sector, including the reserved header for the slot of op 8.
4. States 95-98: the power fails. At R1 and R2 the header sector is on disk and the prepare of op 8 is torn. R0 loses both writes.
5. States 99-101: the power is back. R1 and R2 find a reserved header next to a damaged prepare. The slot stays faulty, the newest op is uncertain, and both open in `recovering_head`.
6. States 102-103: R0 repairs the header of op 7 and opens normally. Its newest op is 7.
7. States 104-106: R0 hears nothing from the primary and asks for a view change. R1 and R2 do not answer in `recovering_head`.

All three replicas are running and connected, no write that was acknowledged is lost, and the cluster never works again.

### Root Cause

A prepare is written first and its header second. A damaged prepare next to a valid header of an older op therefore proves that the write was never finished, that is, never acknowledged. `torn_prepares` uses this proof to empty the slot (`src/vsr/journal.zig:1359-1483`).

`set_header_as_dirty` destroys the proof. When an op is queued, it replaces the redundant header in memory with a reserved one (`src/vsr/journal.zig:1779-1780`). Header sectors are written from memory. As soon as a neighbour in the same sector writes its header, the reserved header for the queued op reaches the disk as well. After a power loss recovery finds a reserved header next to a damaged prepare. That pattern can also be left over from an older damage (comment at `src/vsr/journal.zig:1449-1454`), so it gives up (`src/vsr/journal.zig:1455`) and the slot stays faulty.

With the op torn on two of three replicas and intact nowhere, nobody can serve it and too few replicas can nack it. The code reports "quorum received, deadlocked" (`src/vsr/replica.zig:2653-2660`) and tries the next view, with the same result. The op was never acknowledged, so deleting it would be safe.

### Affected Code

- `src/vsr/journal.zig:1779`: resets the redundant header when an op is queued
- `src/vsr/journal.zig:1455`: gives up when it finds a reserved header
- `src/vsr/replica.zig:11997`: the result `complete_invalid`

### Recommendation

Keep the old redundant header in memory until the new prepare is on disk. `set_header_as_dirty` has to replace only a header that is invalid, which is the case for a slot that was faulty. In the model this change alone is enough: from the power loss of the counterexample on, a view always starts, with views up to 2 (5,524 distinct states, search finished). The same search with views up to 3 found no violation in 408,309 distinct states, but did not finish.

---

## Bug 3: A torn op below an intact one can neither be served nor nacked, and no view starts

- **Scenario**: 1, WAL recovery and the right to nack (ledger D-3, brief MC-2)
- **Invariant violated**: `ViewChangeCompletesWithAll` (liveness)
- **Config**: `MC_hunt_wal_recovery_below_live.cfg`
- **Counterexample**: 104 states, `spec/output/MC_hunt_wal_recovery_below_live.bfs1.out`. The last state is stuck
- **Faults needed**: one power loss with two prepares in flight that tears the older one on a replication quorum
- **Seen in real executions**: `traces/wal_torn_below_intact.ndjson`. All three replicas change the view in vain until the end
- **Known**: PR #3901 (open, not merged) fixes this layout, but not Bugs 2 and 4

### Trace Summary

The same cluster as in Bug 2.

1. States 2-91: ops 1 to 6 are committed, ops 7 and 8 are in flight on all replicas.
2. States 92-95: the power fails before any header is written. At R1 and R2 the prepare of op 7 is torn and that of op 8 is intact. R0 loses both.
3. States 96-101: the replicas restart. At R1 and R2 op 8 is found and its header is repaired. The slot of op 7 stays faulty, although its header still names the old op 0 from before the checkpoint.
4. States 101-103: all three vote for view 2. R1 and R2 send op 8 as present and op 7 as neither present nor nacked. The vote of R0 ends at op 6, which counts as the only nack for op 7.
5. State 104: the primary of view 2 has all votes. Nobody can provide op 7, and one nack is not enough to truncate it (two are needed). The view never starts.

### Root Cause

`torn_prepares` searches only the slots after the newest intact op (`src/vsr/journal.zig:1391-1403`). Slots outside of this range are skipped (`src/vsr/journal.zig:1433-1435`). Several prepares are written at the same time, and a power loss may keep the newer one and tear the older one. The torn slot then lies below the range and stays faulty, although its old header proves that the op was never acknowledged. The rest is as in Bug 2.

### Affected Code

- `src/vsr/journal.zig:1391`: the range starts after the newest intact op
- `src/vsr/journal.zig:1433`: all other damaged slots are skipped
- `src/vsr/replica.zig:11997`: the result `complete_invalid`

### Recommendation

Decide for each slot by its own evidence. A damaged prepare next to a valid header from before the checkpoint was never acknowledged, wherever the slot is. With the repairs of Bugs 1 to 4 together, a view always starts after the power loss of the counterexample (1,137 distinct states, search finished).

---

## Bug 4: While the log is filled for the first time, one torn op blocks every view change

- **Scenario**: 1, WAL recovery and the right to nack (brief MC-2; layout E in the analysis of D-2 and D-3)
- **Invariant violated**: `ViewChangeCompletes` (liveness)
- **Config**: `MC_hunt_wal_recovery_live.cfg`
- **Counterexample**: 11 states, `spec/output/MC_hunt_wal_recovery_live.bfs1.out`. With all three replicas running: 14 states, `MC_hunt_wal_recovery_live.all.bfs1.out`. The last state of both is stuck
- **Faults needed**: one torn write of the newest op at one replica, while another replica is down. If the op is torn on two of three replicas, the cluster is stuck even with all three running. No other write has to be in flight
- **Seen in real executions**: no trace. Phase 1 reproduced it in the simulated cluster of the code base (layout E in `analysis-report.md`)

### Trace Summary

Three replicas, primary R1, a new and empty log.

1. State 2: R1 prepares op 1, the first op of the cluster.
2. States 3-6: the power fails, and the prepare is torn at R1. No other replica has received it.
3. States 7-9: R2 restarts. Its log is clean. It hears nothing from the primary and asks for a view change.
4. State 10: R1 restarts, finds a reserved header next to a damaged prepare and opens in `recovering_head`.
5. State 11: R1 waits for a `view` message and does not vote. R0 has not come back yet. Two of three replicas are running and connected, and no view can start.

This state ends when R0 returns, because R0 and R2 can then start a view. If the same op is torn on two replicas, the cluster stays stuck with all three replicas running (14 states).

### Root Cause

A formatted log contains reserved headers in every slot. Until the log has wrapped once (the first 1,024 ops in production), a torn prepare always lies next to a reserved header. `torn_prepares` does not accept this as a proof (`src/vsr/journal.zig:1455`), because Bugs 1 and 2 also leave reserved headers behind (comment at `src/vsr/journal.zig:1449-1454`). So the normal recovery of a torn write does not work at all in a young cluster. The rest is as in Bug 2.

This is a cause of its own: neither the fix for Bug 2 nor PR #3901 removes it.

### Affected Code

- `src/vsr/journal.zig:1455`: a reserved header is never accepted as a proof
- `src/vsr/journal.zig:2328`: case @B marks the slot as faulty

### Recommendation

Fix Bugs 1 and 2 first. After that a valid reserved header on disk always means that the slot holds no acknowledged op, and `torn_prepares` can accept it like an old header. With the repairs of Bugs 1 to 4 the config has no violation any more (110,328 distinct states, search finished).

---

## Bug 5: A crash between the two log writes leaves a replica without a vote, and a healthy quorum cannot elect a primary

- **Scenario**: 1, WAL recovery and the right to nack (ledger D-4, brief MC-3)
- **Invariant violated**: `ViewChangeCompletes` (liveness)
- **Config**: `MC_hunt_wal_recovery_head_live.cfg`
- **Counterexample**: 26 states, `spec/output/MC_hunt_wal_recovery_head_live.bfs1.out`. The last state is stuck. It stays so with more views (`MC_hunt_wal_recovery_head_live.maxview7.bfs1.out`)
- **Faults needed**: one crash of a backup and the loss of the primary. No storage fault
- **Seen in real executions**: `traces/wal_two_views.ndjson`. R1 opens in `recovering_head` (event 299) and does not vote
- **Known**: #1376 (open) covers replicas in `recovering_head` that do not vote. #1787 reported this deadlock and is closed, but its fix (PR #1821) was removed by PR #2711

### Trace Summary

Three replicas, primary R1 in view 1.

1. States 2-5: R1 prepares op 1. R0 stores it and acknowledges it. R1 has not written its own copy yet, and R2 does not receive the op.
2. States 6-11: R2 and R1 start view 2 without op 1. Both nack it, which is correct, because it was never committed.
3. States 12-13: R0 and R1 install view 2 and drop op 1.
4. States 14-16: R2, the new primary, prepares a different op 1 and stores it.
5. States 17-18: R0 receives the new op 1 and writes its prepare. R0 crashes before the header is written. Its slot now has the header of view 1 and the prepare of view 2.
6. State 19: R0 restarts. The slot counts as faulty, and R0 opens in `recovering_head`.
7. State 20: R2, the only primary that could help R0, crashes.
8. States 21-26: R1 also gets the new op 1, acknowledges it and asks for a view change. R0 does not vote.

R0 and R1 are running and connected, and both have the newest op intact on disk. No view can start until R2 comes back.

### Root Cause

After a view change the same op number can be prepared again. If a replica crashes after the new prepare is written and before its header is, the slot contains a header from the old view and a prepare from the new one. Case @O marks such a slot as faulty (`src/vsr/journal.zig:2341`), because the table cannot tell which copy is newer. If this is the newest op, `op_head_certain` fails (`src/vsr/replica.zig:7044-7098`) and the replica opens in `recovering_head`. In this status it ignores `exit_view` and `join_view` (`src/vsr/replica.zig:6834`, `src/vsr/replica.zig:6907`). It waits for a `view` message, which only a primary sends. With the primary gone, two of three replicas are running and connected and still cannot start a view.

There are two variants:

- The crash tears the *new* prepare. The slot then has the header of the old view and a damaged prepare. Case @C marks it as faulty (`src/vsr/journal.zig:2329`), and `torn_prepares` does not clear it: it searches only the slots after the newest op that it finds (`src/vsr/journal.zig:1391-1403`), and here this is the op of the old header. The effect is the same (24 states, `MC_hunt_wal_recovery_head_live.torn_new_view.bfs1.out`).
- The crash of the primary tears its own write of this op while the log is filled for the first time (Bug 4). Then both replicas open in `recovering_head`, and the cluster is stuck for good although all three replicas are running. The model reaches this after 26 states (`MC_hunt_wal_recovery_head_live.all.bfs1.out`).

### Affected Code

- `src/vsr/journal.zig:2341`: case @O, the same op in two views
- `src/vsr/journal.zig:2329`: case @C, a header of the old view next to a damaged prepare
- `src/vsr/journal.zig:1313`: headers that do not fit the log view are dropped only after the decision
- `src/vsr/replica.zig:7085`: the head counts as uncertain
- `src/vsr/replica.zig:6834` and `src/vsr/replica.zig:6907`: votes are ignored in `recovering_head`

### Recommendation

The superblock tells which copy is newer. `view_for_op` gives the views that an op can have in the durable log view, and recovery already drops headers that do not fit (`src/vsr/journal.zig:1313-1332`), but only after it has decided about the slots. Use the same test for the redundant header *before* the decision. If the header does not fit, its op was replaced or truncated, and it says nothing about the slot any more:

- An intact prepare that fits is the newer op. Repair the header from it.
- A damaged prepare is either the old op or a new one whose header was never written, so it was never acknowledged. Treat the slot as empty. Like `torn_prepares`, this relies on the header write of an acknowledged op not getting lost.

Two remarks. The existing loop has to stay where it is, because it also drops prepares (comment at `src/vsr/journal.zig:1304-1309`); the new test looks at the redundant header only. And PR #2711 removed an earlier fix because it could keep the wrong version. This test cannot, because it compares with the stored view and not with the checkpoint. With this test and the repairs of Bugs 1 to 4, the model finds no stuck state after the crash of the counterexample (254,269 distinct states, search finished) or after that of the first variant (381,892 distinct states, search finished). The general problem, that a replica with an uncertain head cannot vote, remains (#1376).

---

## Bug 6: `tigerbeetle recover` can give a rebuilt replica a view in which the lost one has already voted

- **Scenario**: 2, rejoining after disk loss (ledger D-5, brief MC-4)
- **Invariant violated**: `OneJoinViewPerView`, then `CommittedOpSurvives`
- **Config**: `MC_hunt_disk_loss.cfg`, `MC_hunt_disk_loss_committed.cfg` (N = 5), `MC_hunt_disk_loss_four.cfg` (N = 4)
- **Counterexample**: 67 states to the lost op, `spec/output/MC_hunt_disk_loss_committed.bfs1.out`. Second vote in one view: 52 states with N = 5 (`MC_hunt_disk_loss.bfs1.out`), 41 states with N = 4 (`MC_hunt_disk_loss_four.bfs1.out`)
- **Faults needed**: one lost disk, one replica that is cut off for a while. Never more than two of five replicas are unavailable
- **Seen in real executions**: `traces/recover_old_vote.ndjson`. Continued in `traces/findings/recover_old_vote.ndjson` it loses the committed op at event 2736

### Trace Summary

Five replicas, primary R1 in view 1.

1. States 2-9: ops 1 and 2 are committed. R1 stores a checkpoint, R2 does not have it yet.
2. States 10-15: R2, R3 and R4 ask for a view change. R2, R3 and R1 vote for view 2, whose primary is R2.
3. State 16: R2 lags behind the checkpoint of R1 and gives up view 2. It jumps to view 6, the next view with a primary that has the checkpoint, and votes there.
4. State 17: R1, the primary of view 6, also enters view 6. It has R2's vote and its own and needs one more. It is then cut off.
5. State 18: the disk of R2 is lost.
6. States 19-36: R3, R4 and R0 start view 3 and commit op 2 there.
7. States 37-49: they commit ops 3 and 4, the requests that `recover` sends before it writes the new data file. (The real tool sends 8. In the model one pipeline is 2.)
8. States 50-51: `recover` creates the data file for R2. Its client has seen view 3, so R2 starts in view 5. Its old vote was for view 6.
9. States 52-61: R0 starts view 5 with R2 and R3. R2 fetches ops 1 and 2 again and executes them.
10. States 62-65: R0 prepares op 5, R2 and R3 acknowledge it, and R0 commits it.
11. States 66-67: R4 hears of view 6 and votes for it. R1 now has three votes for view 6: its own, the one of R4 and the old one of R2. None of them knows op 5. R1 starts view 6 without the committed op 5.

With N = 4 the rebuilt replica also votes twice in one view (view 5), but the search found no loss of a committed op. One of the two replicas that acknowledged an op always takes part in the view change.

### Root Cause

`recover` chooses the view `client.view + 2` (`src/vsr/replica_reformat.zig:173`). The comment at `src/vsr/replica_reformat.zig:14-21` justifies this with the rule that a replica never sends two different votes for one view, and assumes that the lost replica has voted for `client.view + 1` at most. Two other rules break the assumption:

- A primary that lags behind a checkpoint gives up its view and jumps up to N - 1 views ahead (`src/vsr/replica.zig:2701-2725`).
- A replica that is syncing its state skips one more view if it would be the primary (`src/vsr/replica.zig:10238-10247`).

The receiver keeps old votes in memory while it waits (`src/vsr/replica.zig:4072-4096`), so the old vote and the new acknowledgements of the same replica are both counted.

### Affected Code

- `src/vsr/replica_reformat.zig:173`: the view of the new data file
- `src/vsr/replica_reformat.zig:14`: the reasoning behind it
- `src/vsr/replica.zig:2701`: the jump of a lagging primary
- `src/vsr/replica.zig:10238`: the additional skipped view

### Recommendation

Use `client.view + replica_count`. The last vote of the lost replica was for a view of at most `client.view + replica_count - 1`: it can only give up a view with the votes of a quorum, one of these voters took part in a later commit for the client, and the jump covers at most N - 1 views, plus one for a syncing replica. With this offset the model finds no second vote in one view and no lost op (1,286,523, 1,332,794 and 1,740,171 distinct states, not finished). The searches get as far as new acknowledgements of the rebuilt replica. The extra view of a syncing replica is not part of these runs.

---

## Bug 7: A synced replica vouches for a checkpoint although client replies are missing, and a reply can be lost for good

- **Scenario**: 3, checkpoint durability and state-sync acknowledgements (ledger D-7, brief MC-5)
- **Invariant violated**: `CheckpointContentDurable`, then `LatestReplyObtainable`
- **Config**: `MC_hunt_checkpoint_sync.cfg`, `MC_hunt_checkpoint_sync_reply.cfg`
- **Counterexample**: 44 states to the lost reply, `spec/output/MC_hunt_checkpoint_sync_reply.bfs1.out`. 41 states to the checkpoint that is not durable (`MC_hunt_checkpoint_sync.bfs1.out`)
- **Faults needed**: one replica that lags by a checkpoint, then the permanent loss of one other replica
- **Seen in real executions**: `traces/sync_reply_lost.ndjson` violates `CheckpointContentDurable` at event 1986

### Trace Summary

Three replicas, primary R1, two clients. Client c1 waits for the reply to its request, which is op 3.

1. States 2-29: R1 commits up to op 5 with the acknowledgements of R2 and stores the replies. R2 has executed only up to op 2. R0 lags behind.
2. States 30-32: R0 receives the current `view` message with checkpoint 3 and installs it.
3. State 34: R0 opens the checkpoint. It has neither the reply of op 3 nor that of op 4 and marks both as missing.
4. States 35-37: R0 fetches the missing tables. The replies are still missing.
5. States 38-39: R1 prepares op 6, and R0 acknowledges it. This acknowledgement also says that R0 has all of checkpoint 3.
6. State 40: R1 commits op 6. From now on checkpoint 3 counts as durable, although only R1 has all of its parts.
7. State 41: the disk of R1 is lost. It had the only copy of the reply to op 3.
8. States 42-44: R2 still has op 3 in its log and has not executed it. It hears of the commit, syncs to checkpoint 3 and thereby skips op 3.

No replica has the reply to op 3 any more, and none can compute it again. c1 repeats its request forever.

### Root Cause

`op_prepare_ok_max` decides how far a synced replica may acknowledge. It asks `sync_grid_done` (`src/vsr/replica.zig:7174`), which looks at the tables only (`src/vsr/replica.zig:10800-10805`). The function that also looks at the replies, `sync_content_done` (`src/vsr/replica.zig:10776`), is not used here. The documentation counts client replies as part of the state (`docs/internals/sync.md:16`), requires the whole state for a durable checkpoint (`docs/internals/sync.md:46-47`) and says that a `prepare_ok` promises a fully synced checkpoint (`docs/internals/sync.md:151`).

The weaker test was introduced on purpose in d4d444099 (PR #3023). The stronger one could block a replica for ever if one reply could not be obtained.

### Affected Code

- `src/vsr/replica.zig:7174`: the test that ignores the replies
- `src/vsr/replica.zig:10800`: `sync_grid_done`
- `src/vsr/replica.zig:2851`: a replica installs a newer checkpoint instead of executing its log

### Recommendation

Going back to the old test alone would bring back the deadlock of PR #3023. Fix Bug 8 first, so that one missing reply does not hold up the others. Then let a synced replica acknowledge beyond its checkpoint only if every reply has been repaired or a replication quorum has answered that it does not have it. This needs a negative answer to `get_reply`, which does not exist today. The model confirms only the simple half: if a synced replica waits for all replies, no reply is lost any more (1,173,866 distinct states, not finished).

---

## Bug 8: One reply that cannot be obtained blocks the repair of all others

- **Scenario**: 3, checkpoint durability and state-sync acknowledgements (ledger D-8, brief MC-6)
- **Invariant violated**: `RepliesEventuallyRepaired` (liveness)
- **Config**: `MC_hunt_checkpoint_sync_live.cfg`
- **Counterexample**: 44 states, then back to state 43, `spec/output/MC_hunt_checkpoint_sync_live.bfs1.out`
- **Faults needed**: one damaged reply on another replica
- **Seen in real executions**: `traces/sync_lowest_reply.ndjson`. R0 never gets the reply for client `c7`, although R2 has it

### Trace Summary

Three replicas, primary R1, two clients. The reply of client c1 is stored in slot 1, that of client c2 in slot 2.

1. States 2-27: R1 and R2 commit ops 1 to 4 and store checkpoint 3 and the replies. R0 has seen nothing of this.
2. States 28-31: R0 installs checkpoint 3 from a `view` message.
3. State 32: R2 stops.
4. State 34: the stored reply of c1 is damaged on the disk of R1.
5. State 35: R0 opens the checkpoint and marks both replies as missing.
6. States 36-41: R0 repairs its log and the tables.
7. State 42: R1 reads the reply of c1, for example because R0 asks for it, and finds the damage. From now on R1 cannot provide this reply.
8. States 43-44, repeated for ever: R0 only handles `view` messages. It never gets the reply of c2, although R1 has an intact copy, because it asks only for the reply of c1.

### Root Cause

The repair timeout asks for one missing reply each time, and always for the one in the lowest slot (`self.client_replies.faulty.first_set()`, `src/vsr/replica.zig:7767`). There is no other background request for replies. If no peer can send this reply, the replies in all higher slots are never requested, although healthy peers have them. The repair of grid blocks avoids this: its queue is rotated "to avoid starvation" (`src/vsr/replica.zig:11346`).

This also keeps the window of Bug 7 open for an unlimited time.

### Affected Code

- `src/vsr/replica.zig:7767`: always the first missing reply

### Recommendation

Remember the slot of the last request and go on with the next missing one, or choose one at random. In the model it is enough that any missing reply can be the next one: then every reply that a peer has is repaired (54,283 distinct states, search finished).

---

## Bug 9: State sync marks a reply as missing while the same reply is being written, and the replica panics

- **Scenario**: 3, checkpoint durability and state-sync acknowledgements (ledger D-9, brief MC-7)
- **Invariant violated**: `ReplyWriteConsistent`
- **Config**: `MC_hunt_checkpoint_sync_reply_writes.cfg`
- **Counterexample**: 70 states, `spec/output/MC_hunt_checkpoint_sync_reply_writes.bfs1.out`
- **Faults needed**: none. A slow write of a reply and a replica that lags by a checkpoint are enough
- **Seen in real executions**: `traces/sync_reply_write.ndjson` ends with the panic at `src/vsr/client_replies.zig:176`

### Trace Summary

Three replicas, primary R1, two clients.

1. States 2-66: the clients send requests, R1 and R0 commit up to op 6 and store checkpoint 3. R2 executes op 3 for client c1 and starts to write the reply. This write stays in flight.
2. State 68: R2 receives the current `view` message with checkpoint 3 and stops committing.
3. State 69: R2 installs checkpoint 3. The session table of the checkpoint names the reply of op 3 as the latest one of c1.
4. State 70: R2 opens the checkpoint and marks the replies of both clients as missing. The reply of op 3 is now marked as missing and at the same time in flight.

A repeated request of c1, or a `get_reply` of another replica, now makes R2 read the reply. It finds the write in flight, and the assertion fails.

### Root Cause

`client_sessions_open_callback` marks every reply inside the synced range as missing (`src/vsr/replica.zig:998-1012`). It does not look at writes that are still in flight; the line above it even states that there may be some (`src/vsr/replica.zig:999`). When state sync starts, only the marks are cleared, the writes go on (`src/vsr/replica.zig:10557-10560`). `read_reply_sync` expects that a write in flight either belongs to an older reply, then the slot must be marked, or is the wanted reply, then the slot must not be marked (`src/vsr/client_replies.zig:166-177`). The second assertion fails here. Issues #1486 and #1511 fixed only the case of an older reply.

### Affected Code

- `src/vsr/client_replies.zig:176`: the assertion that fails
- `src/vsr/replica.zig:1010`: sets the mark without looking at writes
- `src/vsr/replica.zig:10557`: clears the marks but leaves the writes
- `src/vsr/replica.zig:6710` and `src/vsr/replica.zig:3241`: the two callers that lead to the panic

### Recommendation

Do not mark a slot whose write in flight has the checksum of the session entry. The reply will be on disk when this write ends. In the model this removes the violation (819,798 distinct states, not finished).

---

## Bug 10: A synced replica vouches for a checkpoint before its blocks are on disk

- **Scenario**: 3, checkpoint durability and state-sync acknowledgements (ledger D-10, brief MC-8)
- **Invariant violated**: `CheckpointContentDurable`, `DurableCheckpointObtainable`, `ViewChangeCompletes` (liveness)
- **Config**: `MC_hunt_checkpoint_sync_blocks.cfg`, `MC_hunt_checkpoint_sync_blocks_lost.cfg`, `MC_hunt_checkpoint_sync_blocks_live.cfg`
- **Counterexample**: 39 states to the checkpoint that nobody can provide, `spec/output/MC_hunt_checkpoint_sync_blocks_lost.bfs1.out`. 32 states to the early acknowledgement (`MC_hunt_checkpoint_sync_blocks.bfs1.out`). 46 states to a view change that never ends (`MC_hunt_checkpoint_sync_blocks_live.bfs1.out`)
- **Faults needed**: one crash of the synced replica at the wrong moment and the permanent loss of one other replica. Never two replicas down at the same time
- **Seen in real executions**: `traces/sync_blocks_pending.ndjson` violates `CheckpointContentDurable` at event 1294

### Trace Summary

Three replicas, primary R1.

1. States 2-19: R1 commits up to op 5 and stores checkpoint 3. R2 executes the log only up to op 2 and has checkpoint 1. R0 lags behind.
2. States 21-23: R0 installs checkpoint 3 from a `view` message. Only its superblock is on disk.
3. State 24: R0 receives the blocks of the checkpoint (free set, sessions, manifest) from R1 and opens the checkpoint with them. The local writes of these blocks are still in flight.
4. States 25-29: R0 fetches the missing tables and finishes the sync.
5. States 30-32: R1 prepares op 6, R0 acknowledges it, and R1 commits it. Checkpoint 3 counts as durable.
6. States 33-35: R0 crashes and the writes in flight are lost. After the restart R0 cannot open its checkpoint and hears that op 6 is committed.
7. State 36: R1 is lost for good. It was the only replica with the blocks.
8. States 37-39: R0 and R2 start a view change. R2 could have executed the log up to checkpoint 3 as long as it was in status normal. It must give way to R0, whose checkpoint is newer, and R0 cannot open it. In views of R2 the primary gives way at once, and in views of R0 the primary has the votes and cannot open its checkpoint. No view ever starts.

### Root Cause

`on_block` first hands the received block to the waiting reads (`fulfill_block`, `src/vsr/replica.zig:3499`) and then starts the local write (`repair_block`, `src/vsr/replica.zig:3538`). The state machine opens, and the sync goes on, while the write is in flight. `sync_grid_done` looks only at the tables (`src/vsr/replica.zig:10800-10805`), so the withheld acknowledgements are sent (`src/vsr/replica.zig:10899`) although the blocks of the checkpoint itself may not be on disk. The window is widest when no table is missing, for example after a phase without writes.

Executing the log again makes up for the missing blocks only as long as a replica with this log stays in status normal.

### Affected Code

- `src/vsr/replica.zig:3499`: the reads continue before the local write
- `src/vsr/replica.zig:10804`: `sync_grid_done` does not look at the blocks of the checkpoint
- `src/vsr/replica.zig:10899`: sends the withheld acknowledgements
- `src/vsr/replica.zig:2689`: a replica behind a durable checkpoint must give way

### Recommendation

Let `sync_grid_done` also wait until no block of the installed checkpoint is missing or being written. In the model no checkpoint counts as durable too early any more (1,130,489 distinct states, not finished). Whether a view then always starts after the crash and the loss of the counterexample is not settled: the search found no violation in 402,067 distinct states, but did not finish.

---

## Bug 11: A replaced primary evicts a client whose session is alive

- **Scenario**: 4, stale primary answering clients (ledger D-13, brief MC-9)
- **Invariant violated**: `ReplyViewCovers`, then `EvictionSound`
- **Config**: `MC_hunt_stale_primary.cfg`, `MC_hunt_stale_primary_eviction.cfg`
- **Counterexample**: 41 states to the eviction, `spec/output/MC_hunt_stale_primary_eviction.bfs1.out`. 38 states to the reply with an old view (`MC_hunt_stale_primary.bfs1.out`)
- **Faults needed**: four or more replicas, and a primary that is cut off from the other replicas but not from the clients
- **Seen in real executions**: `traces/evict_live_session.ndjson` violates `ReplyViewCovers` at event 538 and `EvictionSound` at event 549

### Trace Summary

Four replicas, primary R1 in view 1, one client.

1. States 2-3: the client registers. R1 prepares this as op 1. No other replica receives it.
2. States 4-15: R0, R2 and R3 start view 2 with primary R2. None of them knows op 1. R2 is then cut off from the replicas, but not from the client.
3. States 16-30: R3, R0 and R1 start view 3. R1 brings op 1 along, so it stays in the log.
4. State 34: R1 installs view 3. The write of its superblock is still in flight, so its durable log view is 1.
5. States 35-36: R3 commits op 1 with the acknowledgement of R0. R1 hears of it.
6. State 37: R1 executes op 1 and replies to the client. The reply carries view 1, the view in which op 1 was prepared.
7. State 38: the client accepts the reply. Its session is open, and it knows view 1.
8. States 39-40: the client sends its next request, which also reaches R2. R2 still takes itself for the primary of view 2, does not know the session and answers with the eviction `no_session` and view 2.
9. State 41: the client accepts the eviction, because view 2 is newer than view 1.

The application is told that its session is gone, although it exists on all other replicas.

### Root Cause

Two checks are too weak:

- The request path evicts a client as soon as the session is unknown (`src/vsr/replica.zig:6663-6681`). The comment there admits that a primary that is cut off may not know a session, and relies on clients to send their view number. The ping path has the missing condition `commit_min >= session` since 2b2753992 (`src/vsr/replica.zig:6072-6073`).
- The client's view is too old for this protection. `send_reply_message_to_client` is meant to tell the client the newer view (`src/vsr/replica.zig:9013-9026`), but it uses the durable log view. A backup commits before its new log view is durable (`src/vsr/replica.zig:2994-2996`) and sends the old view.

The client accepts every eviction whose view is not older than its own (`src/vsr/client.zig:444`).

### Affected Code

- `src/vsr/replica.zig:6679`: the eviction without a check of the commit number
- `src/vsr/replica.zig:9021`: the reply keeps the old view
- `src/vsr/client.zig:444`: the client's own check

### Recommendation

Add the condition of the ping path to the request path: evict only if `commit_min >= message.header.session`, otherwise ignore the request. In the model this removes the wrong eviction (1,433,302 distinct states, not finished). The reply still carries the old view, so `ReplyViewCovers` still fails, but the model shows no damage from this any more.

---

## Bug 12: During an upgrade a primary on the old release evicts clients that the cluster accepts

- **Scenario**: 4, stale primary answering clients (ledger D-14, brief MC-10)
- **Invariant violated**: `EvictionSound`
- **Config**: `MC_hunt_stale_primary_release.cfg`
- **Counterexample**: 37 states, `spec/output/MC_hunt_stale_primary_release.bfs1.out`
- **Faults needed**: a primary that is cut off from the other replicas during an upgrade, but not from the clients
- **Seen in real executions**: `traces/evict_new_release.ndjson` violates `EvictionSound` at event 770

### Trace Summary

Three replicas. R1 is the primary of view 1 on the old release.

1. States 2-35: the upgrade is prepared and committed. R1 is cut off before it learns of this. R2 and R0 finish the upgrade, restart with the new release and start view 3 with primary R0.
2. State 36: a client that has already been upgraded sends its `register` request. It is new and knows no view, so the request carries view 0. It reaches R1.
3. State 37: R1 still takes itself for the primary and answers with the eviction `client_release_too_high`. The client accepts it.

The operator is told that the client is too new for the cluster, although the cluster already runs its release.

### Root Cause

Both paths evict a client with a newer release if the replica is in status normal and the primary (`src/vsr/replica.zig:6345-6358` for requests, `src/vsr/replica.zig:6102-6117` for pings). Neither checks whether the replica may have been replaced. A new client has view 0 and therefore accepts evictions of every view (`src/vsr/client.zig:444`).

### Affected Code

- `src/vsr/replica.zig:6353`: the eviction in the request path
- `src/vsr/replica.zig:6111`: the eviction in the ping path

### Recommendation

An eviction because of a newer release is final for the client, so the primary has to be sure that it is still the primary. It could evict only if a replication quorum has recently answered its pings with its own view and release, and ignore the message otherwise. The model checked a simpler change, a primary that never sends this eviction: no violation (1,990,540 distinct states, not finished). With it the client would only see that nobody answers, and the operator would not learn the reason.

---

## Bug 13: Pulses carry the unsynchronized clock of the primary into the cluster time

- **Scenario**: 5, time, pulses and a primary that does not step down (ledger D-15, brief MC-11)
- **Invariant violated**: `PulseTimestampBounded`
- **Config**: `MC_hunt_time_pulse.cfg`
- **Counterexample**: 3 states, `spec/output/MC_hunt_time_pulse.bfs1.out`
- **Faults needed**: a wrong operating system clock on the primary
- **Seen in real executions**: `traces/pulse_clock_ahead.ndjson`. A pulse is stamped by a clock that is 40 s ahead (event 33). After the clock has been corrected, requests are still stamped 37 s ahead

### Trace Summary

1. State 2: the clock of primary R1 jumps ahead by 3 units. The clocks of the other replicas are right, and the tolerance of the cluster clock is 1 unit.
2. State 3: a pulse is due. R1 prepares it with timestamp 4, while the real time is 0.

Every replica adopts this timestamp when it executes the pulse. The cluster time never goes back, so all later operations are stamped at least as late.

### Root Cause

`on_pulse_timeout` reads `self.clock.realtime()` (`src/vsr/replica.zig:3975`) and raises `prepare_timestamp` to it (`src/vsr/replica.zig:3982`). This is the raw clock, about which `src/vsr/clock.zig:335-336` says that it "should never be used by the state machine". Client requests use `realtime_synchronized()` and are dropped if the clocks of a quorum do not agree. This check is skipped for pulses, because they come from the replica itself (`src/vsr/replica.zig:1974`).

If the clock is ahead, pending transfers expire too early, and the wrong time stays after the clock has been corrected. This contradicts `docs/concepts/safety.md:41-44` and `docs/coding/time.md:33-37`.

### Affected Code

- `src/vsr/replica.zig:3975`: the raw clock
- `src/vsr/replica.zig:3982`: the timestamp of the state machine is raised to it. This also happens if no pulse is sent because a new view is being stored (`src/vsr/replica.zig:3983-3986`)
- `src/vsr/replica.zig:1974`: no check of the clock for client 0

### Recommendation

Use `realtime_synchronized()` in `on_pulse_timeout` and skip the pulse if it returns `null`. This also removes Bug 14. In the model the bound then holds (2,710,123 distinct states, not finished).

---

## Bug 14: Pulses keep a primary in office that cannot accept any client request

- **Scenario**: 5, time, pulses and a primary that does not step down (ledger D-16, brief MC-12)
- **Invariant violated**: `PrimaryServesOrSteps` (liveness)
- **Config**: `MC_hunt_time_pulse_live.cfg`
- **Counterexample**: 9 states, then back to state 5, `spec/output/MC_hunt_time_pulse_live.bfs1.out`
- **Faults needed**: a primary whose clock is not synchronized, while pending transfers keep expiring
- **Seen in real executions**: `traces/pulse_keeps_primary.ndjson`. For 60 s the primary drops every client request, commits 7 pulses and does not step down

### Trace Summary

Three replicas, primary R1. Pending transfers expire all the time, so there is always a next pulse.

1. States 2-3: transfers start to expire, and a client sends a request.
2. State 4: R1 prepares a pulse. The abdication timer runs, because the pulse waits for its quorum.
3. State 5: the clock of R1 loses its synchronization with the cluster. R1 now drops every client request.
4. States 6-7: R2 acknowledges the pulse, and the timer of R1 fires. R1 would now stop its heartbeats.
5. State 8: the next acknowledgement of the pulse arrives. It cancels the abdication and stops the timer.
6. State 9: the pulse is committed. The next one starts and leads back to state 5.

R1 stays the primary for ever, and the client never gets an answer.

### Root Cause

A primary without a synchronized clock drops all client requests and starts the abdication timer (`src/vsr/replica.zig:1978-1981`). When the timer fires, the primary stops its heartbeats and another replica takes over. Every new acknowledgement of a prepare cancels this (`src/vsr/replica.zig:2292-2297`), and the timer stops when no prepare is waiting for its quorum (`src/vsr/replica.zig:2334-2336`). The code takes every commit as a sign that clients are being served. Pulses are internal operations, skip the check of the clock (`src/vsr/replica.zig:1974`) and are committed all the time while transfers expire. So the timer never fires.

### Affected Code

- `src/vsr/replica.zig:2293` and `src/vsr/replica.zig:2336`: acknowledgements of pulses cancel the abdication
- `src/vsr/replica.zig:1980`: the only place where dropped requests start the timer

### Recommendation

Do not send pulses without a synchronized clock (see Bug 13), or let only prepares of clients cancel an abdication that dropped requests have started. The model checked the first change. The search found no violation in 753,079 distinct states, but did not finish, so this is not conclusive.

---

## Bug 15: A primary whose disk hangs keeps its role and serves nobody

- **Scenario**: 5, time, pulses and a primary that does not step down (ledger D-18, brief MC-12)
- **Invariant violated**: `PrimaryServesOrSteps` (liveness)
- **Config**: `MC_hunt_time_pulse_disk_live.cfg`
- **Counterexample**: 12 states, `spec/output/MC_hunt_time_pulse_disk_live.bfs1.out`. The last state is stuck
- **Faults needed**: a disk of the primary that does not answer any more, while the process keeps running
- **Seen in real executions**: `traces/primary_disk_hangs.ndjson`. For 30 s nothing commits, and the primary keeps its role

### Trace Summary

Three replicas, primary R1, one client.

1. State 2: the disk of R1 stops answering. The process keeps running.
2. States 3-5: the client sends a request. R1 prepares it as op 1 and starts the abdication timer. R2 acknowledges op 1.
3. States 6-8: R1 sends a heartbeat. Its timer fires, and R0, which has not heard from R1 for a while, asks for a view change.
4. State 9: R1 handles the acknowledgement of R2, which cancels the abdication.
5. States 10-11: the acknowledgement of R0 completes the quorum. No prepare waits any more, and the timer stops.
6. State 12: R1 cannot execute op 1, because this needs its disk. It goes on sending heartbeats, so R0 and R2 stay with it.

Two healthy replicas have op 1 on disk, and the client never gets an answer.

### Root Cause

The primary commits an op after a quorum has acknowledged it, and it must then execute the op with its own disk. While one commit is in progress, no other starts (`src/vsr/replica.zig:4324-4331`). If the disk hangs, the commit never ends. The abdication timer covers replication only: it stops as soon as no prepare waits for its quorum (`src/vsr/replica.zig:2334-2336`). Heartbeats go on, the pipeline fills up and further requests are dropped (`src/vsr/replica.zig:6807-6810`). Nothing in the code limits the time of a disk operation. `docs/concepts/safety.md:88-89` promises that the cluster falls back on other replicas if a disk becomes very slow.

### Affected Code

- `src/vsr/replica.zig:4324`: a commit in progress blocks all others
- `src/vsr/replica.zig:2336`: the timer stops although nothing has been executed

### Recommendation

Let the abdication timer run until the op has been executed, not only until it has its quorum. The model checked a simpler rule, that a primary steps down when its disk does not answer: then clients are always served again (86,794 distinct states, search finished).

---

## Bug 16: A primary that receives no requests keeps its role

- **Scenario**: 5, time, pulses and a primary that does not step down (ledger D-19, brief MC-12)
- **Invariant violated**: `PrimaryServesOrSteps` (liveness)
- **Config**: `MC_hunt_time_pulse_requests_live.cfg`
- **Counterexample**: 5 states, `spec/output/MC_hunt_time_pulse_requests_live.bfs1.out`. The last state is stuck
- **Faults needed**: client requests to the primary are lost, its own messages arrive
- **Seen in real executions**: `traces/network_primary_all_send_only.ndjson`. Client `c1` waits until the end, and the primary keeps its role
- **Known**: a TODO in the source describes this gap (`src/vsr/replica.zig:2392-2395`), and the test at `src/vsr/replica_test.zig:479-495` asserts that the cluster is unavailable

### Trace Summary

Three replicas, primary R1, one client.

1. State 2: from now on requests to R1 are lost. All other messages arrive.
2. State 3: the client sends its request.
3. State 4: R1 sends its heartbeat as usual.
4. State 5: nothing more happens. R1 does not know of the request, and R0 and R2 are content with the heartbeats.

### Root Cause

Only the primary itself can notice that it does not serve, through its abdication timer. The timer starts when a request arrives or a prepare waits for its quorum. If no request arrives at all, nothing starts it. The backups receive the clients' requests as well, because clients also send them to a random replica (`src/vsr/client.zig:743-753`). They drop or forward them and do not take an unanswered request as a sign of a broken primary. They judge the primary only by its heartbeats and prepares (`src/vsr/replica.zig:2431`, `src/vsr/replica.zig:2046`), and the heartbeats still arrive.

### Affected Code

- `src/vsr/replica.zig:2392`: the TODO
- `src/vsr/replica.zig:2431`: a heartbeat is enough to satisfy the failure detector

### Recommendation

Let a backup remember a client request that it has received or forwarded. If the request is still not committed after some time, the backup votes for a view change although heartbeats arrive. Not checked in the model, because this is a new mechanism.

---

## Bug 17: A replica that is cut off only from the primary cannot catch up, and the next failure stops the cluster

- **Scenario**: 5, time, pulses and a primary that does not step down (ledger D-20, brief MC-12)
- **Invariant violated**: `PrimaryServesOrSteps` (liveness)
- **Config**: `MC_hunt_time_pulse_link_live.cfg`
- **Counterexample**: 22 states, `spec/output/MC_hunt_time_pulse_link_live.bfs1.out`. The last state is stuck
- **Faults needed**: a replica that has restarted with an uncertain head, a broken link between it and the primary, then the loss of the primary
- **Seen in real executions**: `traces/get_view_link_lost.ndjson`. After the primary R1 has failed (event 256), no view starts until it is back
- **Known**: a TODO in the simulator describes this gap (`src/vopr.zig:933-959`)

### Trace Summary

Three replicas, primary R1, one client.

1. States 2-13: op 1 is committed and stored on all replicas.
2. States 14-16: the prepare of op 1 is damaged on the disk of R0. R0 restarts and opens in `recovering_head`, because its newest op is uncertain.
3. States 17-18: the link between R0 and R1 breaks in both directions. R0 still reaches R2, and R2 has everything that R0 needs.
4. State 19: R1 crashes.
5. States 20-21: the client sends a request, and R2 asks for a view change.
6. State 22: R0 does not vote in `recovering_head`, and there is no primary left that could answer its `get_view`.

R0 and R2 are running and connected, and no view can start until R1 comes back.

### Root Cause

A replica in `recovering_head` needs a `view` message before it can vote. It asks only the primary of the view (`src/vsr/replica.zig:11206-11215`), and every other replica would ignore the request (`src/vsr/replica.zig:6240-6249`). The backups have the same information but are not asked. If the primary fails before the link is repaired, the replica cannot leave `recovering_head`, and the remaining voters are too few.

### Affected Code

- `src/vsr/replica.zig:11207`: `get_view` goes only to the primary
- `src/vsr/replica.zig:6243`: every other replica ignores it
- `src/vsr/replica.zig:3033`: only a primary answers

### Recommendation

Let a replica that gets no answer ask the other replicas too, and let a backup in status normal pass on the last `view` message that it has installed. Not checked in the model, because a backup may know less than the primary and the receiver then has to repair the rest.

---

## Bug 18: The cluster upgrades although a counted replica no longer has the new release

- **Scenario**: 6, upgrade decision with stale votes (ledger D-22, brief MC-14)
- **Invariant violated**: `UpgradeQuorumCurrent`
- **Config**: `MC_hunt_upgrade.cfg`
- **Counterexample**: 12 states, `spec/output/MC_hunt_upgrade.find_D22.bfs1.out` (the same constants, with a fixed schedule). The free search finds a shorter one with 10 states, `MC_hunt_upgrade.bfs1.out`, see the end of the trace summary
- **Faults needed**: one replica returns to its old binary, for example because an operator rolls it back
- **Seen in real executions**: `traces/upgrade_stale_vote.ndjson`. R0 announces the new release (event 307), R1 receives this (310), R0 crashes (324) and does not return, and R1 prepares the upgrade (387)

### Trace Summary

Three replicas, primary R1.

1. States 2-4: R0 gets the new binary and announces the new release in a ping. R1 stores this.
2. States 5-7: R0 stops, gets the old binary back and restarts. The new release is not in its list any more.
3. States 8-10: R2 gets the new binary and announces it. R1 stores this as well.
4. State 11: R1 itself gets the new binary.
5. State 12: R1 counts three replicas with the new release and prepares the upgrade.

This is the path in `MC_hunt_upgrade.find_D22.bfs1.out` (12 states). In the shortest counterexample (10 states) R0 is rolled back while its ping is still in the network. No protocol can rule out such a short delay. The defect is that an entry counts without any limit in time.

### Root Cause

The primary stores the last ping of each replica with the releases that this replica offers (`src/vsr/replica.zig:1869-1871`). An entry is replaced by the next ping but never expires. `on_upgrade_timeout` counts all entries (`src/vsr/replica.zig:4031-4041`), also those of replicas that have stopped or have changed their binary since. The upgrade needs all replicas (`src/vsr.zig:1257-1261`), so that no replica is left behind. This is what happens here: the replica with the old binary cannot start any more after the upgrade.

### Affected Code

- `src/vsr/replica.zig:1869`: entries are replaced but never expire
- `src/vsr/replica.zig:4032`: old entries are counted

### Recommendation

Store the time of each ping and count only entries that are not older than a few ping intervals. Delete all entries when a new view starts.

---

## Not Reproduced

| Scenario | Config | States Explored | Result |
|------------|--------|-----------------|--------|
| 5: the abdication timer fires on a healthy primary (D-17, brief MC-13) | `MC_hunt_time_pulse_timer_live.cfg` | 195,150 distinct, search complete | No violation. The primary may step down once without need, but clients are served afterwards |
| 5: a stale primary delays the failover (D-21, brief MC-13) | none | none | Not testable: the model has no durations. By reading the code, the delay ends with probability 1 but has no fixed bound (`brief-coverage.md`, section 5.2) |
| 2: loss of a committed op with four replicas (brief MC-4) | `MC_hunt_disk_loss_four.cfg`, `OneJoinViewPerView` off | 1,605,031 distinct (BFS), 1,304,388 (BFS without the view), 3,562,013 (simulation); no search finished | No violation. The rebuilt replica votes twice in one view, see Bug 6 |
| Interaction: a crash between installing a view and storing it | `MC_hunt_interactions_view.cfg` | 3,161,945 distinct (BFS), 5,256,431 (BFS without the view), 4,757,676 (simulation); no search finished | No violation after the correction of `NackSound`, see the last section |
| Interaction: state sync during a commit | `MC_hunt_interactions_sync.cfg` | 2,081,373 distinct (BFS), 3,641,467 (BFS without the view), 5,542,490 (simulation); no search finished | No violation |
| Interaction: checkpoint during a view change | `MC_hunt_interactions_checkpoint.cfg` | 2,629,824 distinct (BFS), 4,377,227 (BFS without the view), 4,967,781 (simulation); no search finished | No violation |
| Interaction: repair during normal operation | `MC_hunt_interactions_log.cfg` | 3,768,814 distinct (BFS), 6,399,572 (BFS without the view), 8,279,799 (simulation); no search finished | No violation |

Ledger rows without a Scenario (D-6, D-11, D-12 and D-23 to D-60) come from code review and are not modelled.

## Coverage

Every run had a limit of 30 minutes (only `time_pulse_live.repaired` had 45). A search that reached it is a bounded check, not a proof. Config names are given without `MC_hunt_`.

### Safety

Each config first ran as delivered. After a violation the violated property was switched off and the search repeated, until no further property failed. The simulation then ran with the same properties off, with traces of up to 150 states. The last column is the last of these searches once more, without the view of the config; the reason is under Limits.

| Config | BFS as delivered | BFS with the violated properties off | Simulation | Last BFS without the view |
|---|---|---|---|---|
| `wal_recovery` | `FaultySlotSticky` fails, 10 states (87,079 distinct) | `NackSound` fails, 14 states (2,092,196 distinct)<br>then: no violation in 3,755,908 distinct, depth 15, 1,948,948 left in the queue | no violation in 8,109,684 states, 59,775 traces | no violation in 4,888,918 distinct, depth 15 |
| `wal_recovery_committed` | `CommittedOpSurvives` fails, 20 states (171,685 distinct) | `TruncateAboveCommitMax` fails, 21 states (360,903 distinct)<br>then: no violation in 2,806,393 distinct, depth 24, 1,363,015 left in the queue | no violation in 6,561,875 states, 44,461 traces | no violation in 3,739,316 distinct, depth 24 |
| `disk_loss` | `OneJoinViewPerView` fails, 52 states (157 distinct) | no violation in 1,318,219 distinct, depth 61, 870,088 left in the queue | no violation in 2,942,021 states, 17,750 traces | no violation in 1,202,984 distinct, depth 61 |
| `disk_loss_committed` | `CommittedOpSurvives` fails, 67 states (17,025 distinct) | `TruncateAboveCommitMax` fails, 69 states (78,137 distinct)<br>then: `MemoryConsistent` fails, 69 states (191,910 distinct)<br>then: no violation in 1,183,901 distinct, depth 72, 746,542 left in the queue | no violation in 2,799,727 states, 16,115 traces | no violation in 946,250 distinct, depth 72 |
| `disk_loss_four` | `OneJoinViewPerView` fails, 41 states (157 distinct) | no violation in 1,605,031 distinct, depth 53, 773,590 left in the queue | no violation in 3,562,013 states, 22,249 traces | no violation in 1,304,388 distinct, depth 53 |
| `checkpoint_sync` | `CheckpointContentDurable` fails, 41 states (37,645 distinct) | `LatestReplyObtainable` fails, 44 states (638,029 distinct)<br>then: the next one is the same search as `checkpoint_sync_reply.rest1` | no violation in 8,222,462 states, 38,730 traces | see `checkpoint_sync_reply` |
| `checkpoint_sync_reply` | `LatestReplyObtainable` fails, 44 states (629,083 distinct) | no violation in 1,409,282 distinct, depth 46, 666,046 left in the queue | no violation in 8,914,191 states, 41,991 traces | no violation in 1,720,181 distinct, depth 47 |
| `checkpoint_sync_reply_writes` | `ReplyWriteConsistent` fails, 70 states (1,685 distinct) | no violation in 1,037,973 distinct, depth 82, 299,048 left in the queue | no violation in 8,309,966 states, 40,140 traces | no violation in 1,254,546 distinct, depth 83 |
| `checkpoint_sync_blocks` | `CheckpointContentDurable` fails, 32 states (47,697 distinct) | no violation in 1,293,004 distinct, depth 38, 500,784 left in the queue | no violation in 5,724,412 states, 24,210 traces | no violation in 1,631,827 distinct, depth 38 |
| `checkpoint_sync_blocks_lost` | `DurableCheckpointObtainable` fails, 39 states (161 distinct) | no violation, search complete: 859,555 distinct, depth 66 | not needed | no violation, search complete: 859,555 distinct, depth 67 |
| `stale_primary` | `ReplyViewCovers` fails, 38 states (1,790 distinct) | `EvictionSound` fails, 41 states (21,930 distinct)<br>then: the next one is the same search as `stale_primary_eviction.rest1` | no violation in 4,374,468 states, 28,151 traces | see `stale_primary_eviction` |
| `stale_primary_eviction` | `EvictionSound` fails, 41 states (17,305 distinct) | no violation in 1,713,372 distinct, depth 47, 923,661 left in the queue | no violation in 4,143,810 states, 26,675 traces | no violation in 2,062,593 distinct, depth 47 |
| `stale_primary_release` | `EvictionSound` fails, 37 states (41,123 distinct) | no violation in 2,524,686 distinct, depth 41, 1,477,886 left in the queue | no violation in 4,585,737 states, 28,074 traces | no violation in 3,216,266 distinct, depth 41 |
| `time_pulse` | `PulseTimestampBounded` fails, 3 states (153 distinct) | no violation in 3,821,000 distinct, depth 16, 2,039,864 left in the queue | no violation in 8,010,274 states, 130,134 traces | no violation in 4,558,270 distinct, depth 16 |
| `upgrade` | `UpgradeQuorumCurrent` fails, 10 states (16,372 distinct) | no violation in 4,298,619 distinct, depth 16, 2,291,806 left in the queue | no violation in 10,639,266 states, 79,917 traces | no violation in 5,421,929 distinct, depth 16 |
| `interactions_view` | no violation in 3,161,945 distinct, depth 30, 1,864,845 left in the queue | – | no violation in 4,757,676 states, 30,681 traces | no violation in 5,256,431 distinct, depth 31 |
| `interactions_sync` | no violation in 2,081,373 distinct, depth 72, 1,187,826 left in the queue | – | no violation in 5,542,490 states, 31,660 traces | no violation in 3,641,467 distinct, depth 72 |
| `interactions_checkpoint` | no violation in 2,629,824 distinct, depth 33, 1,277,902 left in the queue | – | no violation in 4,967,781 states, 39,836 traces | no violation in 4,377,227 distinct, depth 34 |
| `interactions_log` | no violation in 3,768,814 distinct, depth 18, 1,664,498 left in the queue | – | no violation in 8,279,799 states, 59,965 traces | no violation in 6,399,572 distinct, depth 20 |

`TruncateAboveCommitMax` in `wal_recovery_committed` is a variant of Bug 1, and in `disk_loss_committed` one of Bug 6: the old primary truncates the op that it has committed itself. `MemoryConsistent` fails there because the model goes on after an assertion that stops the code (`src/vsr/replica.zig:11993`). Two more variants show that replicas execute different ops at the same op number, which is the final consequence of Bugs 1 and 6: `MC_hunt_wal_recovery_committed.diverge.bfs1.out` (31 states) and `MC_hunt_disk_loss_committed.diverge.bfs1.out` (76 states) violate `NoDivergentCommit`.

`disk_loss_committed` starts after the replica has been rebuilt. The same search from before the rebuilding (`disk_loss_committed.from_disk_lost`) did not get deep enough: 7,589,607 distinct states, not finished, depth 66.

### Liveness

Liveness configs run in BFS mode only. `MaxView` is the last view of the model. A failure could come from this bound alone, so every failing config was repeated with a larger one whose last primary is able to vote. Where the full search did not finish, a search from the stuck state gives the answer.

| Config | As delivered | BFS finished | Larger bounds |
|---|---|---|---|
| `wal_recovery_live` | `ViewChangeCompletes` fails, 11 states (502 distinct) | stopped at the violation | MaxView 3: fails, 11 states<br>all replicas running: fails, 14 states |
| `wal_recovery_below_live` | `ViewChangeCompletesWithAll` fails, 104 states (17,304 distinct) | stopped at the violation | MaxView 3: unfinished, no violation in 253,054 distinct<br>MaxView 3, from the power loss on: fails, 113 states |
| `wal_recovery_queued_live` | `ViewChangeCompletesWithAll` fails, 106 states (13,598 distinct) | stopped at the violation | MaxView 6, from the power loss on: fails, 109 states |
| `wal_recovery_head_live` | `ViewChangeCompletes` fails, 26 states (71,313 distinct) | stopped at the violation | MaxView 7: fails, 26 states<br>all replicas running: fails, 26 states<br>the same with MaxView 7: fails, 26 states |
| `checkpoint_sync_live` | `RepliesEventuallyRepaired` fails, 44 states (40,783 distinct) | yes | MaxView 2: fails, 44 states |
| `checkpoint_sync_blocks_live` | `ViewChangeCompletes` fails, 46 states (10,559 distinct) | stopped at the violation | MaxView 5: fails, 54 states<br>MaxView 5, from the stuck state: fails, 57 states<br>MaxView 6, from the stuck state: fails, 55 states |
| `time_pulse_live` | `PrimaryServesOrSteps` fails, 9 states (583 distinct) | stopped at the violation | MaxView 3: fails, 10 states |
| `time_pulse_disk_live` | `PrimaryServesOrSteps` fails, 12 states (13,892 distinct) | stopped at the violation | MaxView 3: fails, 12 states |
| `time_pulse_requests_live` | `PrimaryServesOrSteps` fails, 5 states (295 distinct) | stopped at the violation | MaxView 3: fails, 5 states |
| `time_pulse_link_live` | `PrimaryServesOrSteps` fails, 22 states (328 distinct) | stopped at the violation | MaxView 5: fails, 22 states |
| `time_pulse_timer_live` | no violation, search complete: 195,150 distinct, depth 31 | yes | – |

The premise of the one property that holds can be reached: `NeverWaiting` fails in `MC_hunt_time_pulse_timer_live.premise.bfs1.out`.

## Repaired model

`spec/Repaired.tla` contains a repair for each bug except 16, 17 and 18. The hunt configs ran again with these repairs, to see whether the cause named above is the only one and whether another bug was hidden behind it. The repairs are the smallest change of the model and not a proposal for the code; the recommendations above may differ. Config names are given without `MC_hunt_`, and the files are in `spec/output/cfg/`.

| Bugs repaired | Changed operators | Config | Result |
|---|---|---|---|
| 1 | `RecoverSlots` | `wal_recovery.repaired` | no violation in 3,283,563 distinct, depth 15, 1,734,948 left in the queue |
|  |  | `wal_recovery_committed.repaired` | no violation in 2,345,717 distinct, depth 23, 1,145,738 left in the queue |
| 2 | `SetHeaderAsDirty` | `wal_recovery_queued_live.repaired_layout_alone_maxview2` | no violation, search complete: 5,524 distinct, depth 123 |
|  |  | `wal_recovery_queued_live.repaired_layout_alone` | no violation in 408,309 distinct, depth 122, 142,987 left in the queue |
| 1 to 4 | `RecoverSlots`, `SetHeaderAsDirty`, `TornSlots` | `wal_recovery_live.repaired` | no violation, search complete: 110,328 distinct, depth 35 |
|  |  | `wal_recovery_below_live.repaired_layout` | no violation, search complete: 1,137 distinct, depth 113 |
|  |  | `wal_recovery_queued_live.repaired_layout_maxview2` | no violation, search complete: 5,524 distinct, depth 123 |
|  |  | `wal_recovery_queued_live.repaired_layout` | no violation in 376,085 distinct, depth 122, 132,267 left in the queue |
|  |  | `wal_recovery_queued_live.repaired` | no violation in 219,575 distinct, depth 114, 98,173 left in the queue |
|  |  | `wal_recovery_below_live.repaired` | no violation in 211,233 distinct, depth 111, 69,840 left in the queue |
| 1 to 5 | the same, `RecoverSlots` with the test of the old view | `wal_recovery_head_live.repaired_two_views_maxview3` | no violation, search complete: 254,269 distinct, depth 48 |
|  |  | `wal_recovery_head_live.repaired_torn_new_view_maxview3` | no violation, search complete: 381,892 distinct, depth 48 |
|  |  | `wal_recovery_head_live.repaired_two_views` | no violation in 549,985 distinct, depth 36, 217,578 left in the queue |
|  |  | `wal_recovery_head_live.repaired_torn_new_view` | no violation in 584,160 distinct, depth 33, 246,457 left in the queue |
|  |  | `wal_recovery_head_live.repaired` | no violation in 406,125 distinct, depth 29, 196,732 left in the queue |
|  |  | `wal_recovery.all_wal_repairs` | no violation in 6,856,757 states, 54,147 traces (simulation) |
|  |  | `wal_recovery_head.all_wal_repairs` | no violation in 6,478,895 states, 52,644 traces (simulation) |
|  |  | `wal_recovery_below.all_wal_repairs` | no violation in 3,751,443 states, 16,675 traces (simulation) |
| 6 | `RecoverViewOffset` | `disk_loss.repaired` | no violation in 1,286,523 distinct, depth 61, 767,382 left in the queue |
|  |  | `disk_loss_committed.repaired` | no violation in 1,332,794 distinct, depth 71, 902,516 left in the queue |
|  |  | `disk_loss_four.repaired` | no violation in 1,740,171 distinct, depth 51, 973,059 left in the queue |
| 7, 9, 10 | `OpPrepareOkMax`, `OpenState` | `checkpoint_sync_reply.repaired` | no violation in 1,173,866 distinct, depth 46, 549,553 left in the queue |
|  |  | `checkpoint_sync_reply_writes.repaired` | no violation in 819,798 distinct, depth 84, 123,549 left in the queue |
|  |  | `checkpoint_sync_blocks.repaired` | no violation in 1,130,489 distinct, depth 37, 449,042 left in the queue |
| 7, 10 | `OpPrepareOkMax` | `checkpoint_sync_blocks_live.repaired_lost_maxview5` | no violation in 402,067 distinct, depth 52, 117,622 left in the queue |
|  |  | `checkpoint_sync_blocks_live.repaired_lost` | no violation in 393,202 distinct, depth 52, 114,799 left in the queue |
|  |  | `checkpoint_sync_blocks_lost.repaired_rebuilt` | no violation in 3,533,305 distinct, depth 78, 2,357,634 left in the queue |
| 8 | `RepairReply` | `checkpoint_sync_live.repaired` | no violation, search complete: 54,283 distinct, depth 49 |
| 11, 12 | `RequestDecision` | `stale_primary_eviction.repaired` | no violation in 1,433,302 distinct, depth 47, 766,645 left in the queue |
|  |  | `stale_primary_release.repaired` | no violation in 1,990,540 distinct, depth 40, 1,164,916 left in the queue |
| 13 | `RawClock` | `time_pulse.repaired` | no violation in 2,710,123 distinct, depth 18, 1,327,873 left in the queue |
| 14 | `PulseStart` | `time_pulse_live.repaired` | no violation in 753,079 distinct, depth 25, 227,997 left in the queue |
| 15 | `OnAbdicateTimeout` | `time_pulse_disk_live.repaired` | no violation, search complete: 86,794 distinct, depth 29 |

None of these runs found a violation. How much that says:

- **Only a finished search is conclusive for a liveness property.** This concerns the configs with `_live` in the name. The unfinished ones among them show only that no violation was found so far.
- **The searches get far enough.** For each kind of run, a second one checked a single invariant that denies the situation of the defect, or the premise of the liveness property (`*_premise.cfg`, 28 runs). It has to fail, and it does in every one of them.
- **The same start fails without the repair**: `wal_recovery_queued_live.layout` (109 states), `wal_recovery_below_live.layout` (106 states), `wal_recovery_head_live.two_views` (26 states) and `wal_recovery_head_live.torn_new_view` (24 states).
- **Three runs say nothing about the repairs.** `checkpoint_sync_blocks_live.repaired_maxview3` (30 states) and `checkpoint_sync_blocks_live.repaired_lost_maxview2` (44 states) fail only because the model ends too early. A new primary that lags behind a checkpoint gives way once to a replica that has it, even if the checkpoint is not durable (`src/vsr/replica.zig:2689-2691`). The next view that it can lead is view 5, and with this bound no violation was found (see the table). `checkpoint_sync_blocks_live.repaired`, which starts before the state sync, found no violation, but its control without the repair (`checkpoint_sync_blocks_live.behind`) found none in the same time either.
- **One repair was wrong at first.** The repair of Bug 5 covered only an intact new prepare. `wal_recovery_head_live.half_repaired` (26 states) still failed and showed the first variant described there.

## Changes to the specification during the hunt

- `NackSound` was wrong and has been corrected (`[fix-inv]` in `changelog.md`). `MC_hunt_interactions_view` violated it in a correct execution (56 states, `MC_hunt_interactions_view.sim1.out`). A replica may nack an op that it acknowledged in an earlier view if the op was truncated there and brought back later. The code allows this on purpose (comment at `src/vsr/replica.zig:799-806`). The corrected invariant still fails for Bug 1, on the real traces and in a deliberately broken model. The simulation was repeated with it.
- `Recover` allowed too much and has been corrected (`[fix-spec]` in `changelog.md`). A lost replica could be rebuilt at once. The real `tigerbeetle recover` first commits one pipeline of requests, one after the other (`src/vsr/replica_reformat.zig:108-177`). They protect the committed ops that the lost replica had acknowledged: without them the rebuilt replica could deny such an op, and an assertion of the code failed in the model that cannot fail in the real system (55 states, `MC_hunt_checkpoint_sync_blocks_live.repaired_lost_maxview5_before_recover_fix.bfs1.out`). The three real traces of the tool satisfy the new condition. Every search in which a replica can be rebuilt was repeated. Bug 6 does not depend on the mistake.

After both corrections all 81 traces were validated again and accepted, and `MC.cfg` was searched again without a violation: 18,938,479 distinct states, depth 30, not finished after 36 minutes (`MC_round2.out`). Three smaller variants ran without the view (see Limits), also without a violation: one request instead of two (530,726 distinct, search complete), no crash (10,313,912 distinct, search complete) and one timeout instead of two (17,683,332 distinct, depth 30, not finished).

## Limits

- **The view of the safety configs.** It leaves out the counters that limit faults and timeouts (`VIEW View` in `MC.tla`). If two paths lead to the same state, TLC goes on only from the first one, even if it has used up more of these limits. States that need the rest are then missed, so a search that ends is not exhaustive, and its size changes from run to run. In a small variant of `MC.cfg` two searches with 16 workers ended after 85,436 and 131,600 states, but one with a single worker had found 373,999 when its time was up (`MC.small.bfs*.out`). In other configs nothing is lost: `checkpoint_sync_blocks_lost` has the same 859,555 states with and without the view. Counterexamples are not affected, because each of them is a path of the model. The liveness configs have no view.
- Most configs start after a fixed schedule, because the interesting states lie up to 100 steps deep. The header of each config says what is fixed. Other ways into the same states were not explored.
- The constants are small: three to five replicas, at most 8 ops (9 in one repaired variant), 7 log slots and two clients.
- In the model every backup may reply to an op. In the code one backup does so, chosen by a generator that is seeded with the op number (`src/vsr/replica.zig:5382-5396`), so each backup is chosen for some ops. No counterexample depends on another point where the model allows more than the code.
