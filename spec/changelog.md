# Changelog: tigerbeetle

Source: commit aea893f0298328321d57015d84717082358c2d2d. Traces: `traces/*.ndjson` (81 files, 86,250 events).
"3.11 no. N" is a row of the list of differences in `instrumentation-spec.md`, section 3.11, that Phase 2.5 left to this phase.

## Round 1 - Trace Validation
All 81 traces passed on the delivered files, but `Trace.tla` bridged several points where `base.tla` did less than the code. These points are now in `base.tla`, and the bridges are gone. All 81 traces pass again.
- [fix] ResendPrepareOk: a replica also acknowledges a repeated prepare at or below its `commit_max` (`replica.zig:2510`, `8675`); a new primary that does not know the commit yet waits for this answer. Model checking leaves out acknowledgements that no primary waits for, `AcksUnawaited` (Trace: repair_ack_committed_prepare.ndjson, 3.11 no. 2)
- [fix] PrepareUpgrade: the upgrades go on at once when the trigger is committed and the next checkpoint keeps the old release (`replica.zig:4007`, `4961`, `10982`) (Trace: upgrade_near_trigger.ndjson, 3.11 no. 4)
- [fix] OnPulseTimeout: while a new view is being made durable, the timeout prepares no pulse but still raises `prepare_timestamp` to the raw clock (`replica.zig:3982-3986`) (Trace: pulse_clock_ahead.ndjson, 3.11 no. 5)
- [fix] SyncCancelDone: a state sync resets the timestamps of the state machine to 0 (`replica.zig:10547`, `state_machine.zig:1025`) (Trace: sync_slightly_lagging.ndjson, 3.11 no. 6)
- [fix] Restart: the clock of a new process is not synchronized (`clock.zig:231`); only with `TrackTime`, elsewhere the clocks are not tracked (Trace: every trace, 3.11 no. 11)
- [fix] RepairStuck: the two inputs that the state does not have, `RepairAdvances` and `ReadWaits`, are operators of their own. `Trace.cfg` replaces only them and no longer the whole predicate, so the traces now check the rest of it (Trace: every trace with a state sync, 3.11 no. 1)
- [fix] PrepareReaches: only the primary sends new prepares (`replica.zig:8610`, `3632`); `base.tla` let any replica with the header pass them on, which hid the loss of the link to the primary. Found by reading: no trace can show it, because the sender of a prepare is not recorded
- [fix] CheckpointContentDurable (HoldsAllParts): a stored reply is required only if the reply has a body (`replica.zig:1009`, `5836`), as listed below the table of 3.11

Checks after these changes: 81 of 81 traces accepted, coverage 51 of 51 actions (`harness/coverage.py`), both files in `traces/findings/` still violate `CommittedOpSurvives` at the same events, and `harness/negative.py` still rejects every change of a trace that it should (683 of 692; the other 9 are the documented exceptions).

## Round 1 - Model Checking
No violation and no change of the specification. `MC.cfg` ended with an empty queue: 11,507,762 distinct states (98,920,173 generated), depth 42, 14 min with 62 workers (`output/MC_round1.out`). This was not an exhaustive search, see the note on the view in round 2.

## Bug Hunting after Round 1
All 30 `MC_hunt_*.cfg` ran with the specification of round 1. Details, counterexamples and coverage are in `bug-report.md`.
- [bug] Restart (RecoverSlots): the mark of a faulty slot is lost at the second restart, and a committed op is truncated (Bug 1, `output/MC_hunt_wal_recovery_committed.bfs1.out`)
- [bug] OnPrepare (SetHeaderAsDirty): queueing an op destroys the header that proves a torn write, and no view starts after a power loss (Bug 2, `output/MC_hunt_wal_recovery_queued_live.bfs1.out`)
- [bug] Restart (TornSlots): a torn op below an intact one stays faulty, and no view starts (Bug 3, `output/MC_hunt_wal_recovery_below_live.bfs1.out`)
- [bug] Restart (TornSlots): a torn op in a log that has not wrapped yet stays faulty, and no view starts (Bug 4, `output/MC_hunt_wal_recovery_live.bfs1.out`)
- [bug] Restart (OpHeadCertain): after a crash between the two log writes a replica does not vote (Bug 5, `output/MC_hunt_wal_recovery_head_live.bfs1.out`)
- [bug] Recover: the new data file gets a view that is older than the last vote of the lost replica (Bug 6, `output/MC_hunt_disk_loss_committed.bfs1.out`)
- [bug] SyncTablesDone (OpPrepareOkMax): a synced replica acknowledges although replies are missing (Bug 7, `output/MC_hunt_checkpoint_sync_reply.bfs1.out`)
- [bug] RepairReply: only the first missing reply is ever requested (Bug 8, `output/MC_hunt_checkpoint_sync_live.bfs1.out`)
- [bug] OpenGrid (OpenState): a reply is marked as missing while it is being written (Bug 9, `output/MC_hunt_checkpoint_sync_reply_writes.bfs1.out`)
- [bug] OpenGrid (OpPrepareOkMax): a synced replica acknowledges before the blocks of the checkpoint are on disk (Bug 10, `output/MC_hunt_checkpoint_sync_blocks_lost.bfs1.out`)
- [bug] OnRequest (RequestDecision): a replaced primary evicts a client whose session is alive (Bug 11, `output/MC_hunt_stale_primary_eviction.bfs1.out`)
- [bug] OnRequest (RequestDecision): a replaced primary on the old release evicts a newer client (Bug 12, `output/MC_hunt_stale_primary_release.bfs1.out`)
- [bug] OnPulseTimeout (RawClock): a pulse carries an unsynchronized clock into the cluster time (Bug 13, `output/MC_hunt_time_pulse.bfs1.out`)
- [bug] OnPrepareOk: acknowledged pulses cancel the abdication of a primary without a synchronized clock (Bug 14, `output/MC_hunt_time_pulse_live.bfs1.out`)
- [bug] OnAbdicateTimeout: a primary whose disk hangs does not step down (Bug 15, `output/MC_hunt_time_pulse_disk_live.bfs1.out`)
- [bug] OnAbdicateTimeout, SendExitView: nobody reacts to a primary that receives no requests (Bug 16, `output/MC_hunt_time_pulse_requests_live.bfs1.out`)
- [bug] OnGetView: only the primary answers a replica that needs the view (Bug 17, `output/MC_hunt_time_pulse_link_live.bfs1.out`)
- [bug] PrepareUpgrade: outdated announcements of a release are counted (Bug 18, `output/MC_hunt_upgrade.find_D22.bfs1.out`)

Two violations were mistakes of the specification:
- [fix-inv] NackSound: a replica may nack an op that it acknowledged before the view that committed it, because the op can be truncated in between and brought back by a later view (`replica.zig:799-806`). The invariant now covers only acknowledgements in or after the view that committed the op (`output/MC_hunt_interactions_view.sim1.out`, 56 states). It is weaker than before, so earlier results without a violation stay valid. It still fails for Bug 1 (`output/MC_hunt_wal_recovery.rest1.bfs2.out`), at the same event of both real traces (`output/trace_invariants.out`), and in a deliberately broken model (`brief-coverage.md`, section 6.1). The simulation that failed was repeated without a violation (`output/MC_hunt_interactions_view.sim2.out`)
- [fix-spec] Recover: a lost replica could be rebuilt at once. `tigerbeetle recover` first commits one pipeline of requests, one after the other (`replica_reformat.zig:108-177`). With them, the logs of the other replicas prove that every committed op that the lost replica had acknowledged is committed, so the rebuilt replica cannot deny it any more. The new condition `RequestsCommitted` asks for these requests, at least two. `TraceRecover` checks it too, and the three real traces of the tool satisfy it. Found in a search of `Repaired.tla`: `CodeAssertionsHold` failed, but the assertion (`replica.zig:11993`) cannot fail in this way in the code (`output/MC_hunt_checkpoint_sync_blocks_live.repaired_lost_maxview5_before_recover_fix.bfs1.out`, 55 states)
- The schedules `D5_*` and the three `MC_hunt_disk_loss*.cfg` contain the two requests now: `Pipeline` = 2, `SlotCount` = 7, `MaxOp` = 5. `MC_hunt_disk_loss_committed.cfg` starts after the rebuilding (new prefix `From_Rebuilt`), because the violation is now too far from the loss of the disk for a search of 30 minutes

New files: `output/cfg/` has the variants of the hunt configurations. `Repaired.tla` extends `MC.tla` with a repair for 15 of the bugs, to test the recommendations and to look behind the known bugs. It does not belong to the specification of the code.

## Round 2 - Trace Validation
Repeated because `base.tla` and `Trace.tla` changed. No fixes needed: all 81 traces pass, both files in `traces/findings/` still violate `CommittedOpSurvives` at the same events, and the coverage is still 51 of 51 actions. All invariants were also evaluated after every event of these 83 files, with the same result as in round 1 (`output/trace_invariants.out`). If `RecoverRequests` is raised to 5, one more than the tool sends in the test configuration, two of its three traces are rejected at `Recover`: the condition is not empty.

## Round 2 - Model Checking
No violation and no change of the specification. `MC.cfg`: 18,938,479 distinct states (121,877,949 generated), depth 30, stopped after 36 minutes with 4,567,018 states left (`output/MC_round2.out`).
- This is more than the 11,507,762 states of round 1, although the model of `MC.cfg` is the same. The reason is `VIEW View`, which leaves out the counters that limit faults and timeouts. If two paths lead to the same state, TLC goes on only from the first one, even if it has used up more of these limits. With many workers this loses states, so an empty queue does not mean that every state was checked. In a small variant (one request) 16 workers ended with 85,436 and then with 131,600 states, one worker had 373,999 when its time was up (`output/MC.small.bfs*.out`)
- Three variants of `MC.cfg` were therefore searched without the view, all without a violation: one request instead of two: 530,726 distinct states, complete, depth 29 (`output/MC.small_no_view.bfs1.out`); no crash: 10,313,912 distinct states, complete, depth 40 (`output/MC.exact_no_crash.bfs1.out`); one timeout instead of two: 17,683,332 distinct states, depth 30, not finished (`output/MC.exact_one_timeout.bfs1.out`)
- The last search without a violation of every safety hunt was repeated without the view as well (`output/*no_view*.out`). These 17 searches found no violation either. `checkpoint_sync_blocks_lost` was searched completely
- Counterexamples are not affected, because each of them is a path of the model. The liveness configurations have no view

## Bug Hunting after Round 2
All searches in which a replica can be rebuilt were repeated: `disk_loss`, `disk_loss_committed` and `disk_loss_four` with their variants, and the variants of `checkpoint_sync_blocks_live` with larger bounds. Their logs in `output/` are the new ones. Bug 6 was found again with all three configurations. With the violated properties off, `disk_loss_committed` then violated `TruncateAboveCommitMax` and `MemoryConsistent`, both as consequences of Bug 6. Nothing else appeared. In the other configurations `Recover` cannot happen, because no disk is lost or the new view would be above `MaxView`, so their results stay valid.

## Result
Converged in 2 rounds. Bug hunting: 18 bugs found.
