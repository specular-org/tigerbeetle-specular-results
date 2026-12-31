# Brief Coverage: TigerBeetle

This audit shows where the specification covers the requested scope and sections 2, 5 and 6.1 of
[modeling-brief.md](../modeling-brief.md), and where it does not. The lists of configurations were read from the cfg files by a
script. All results were measured in phase 3. Some are from before the last correction of `base.tla` (`Recover`, see `changelog.md`),
but only for configurations in which this action cannot happen. The logs of the configurations and of their variants are in
`output/`, those of the small extra checks in `output/brief-coverage/`.

- Configurations are named without `MC_hunt_` and `.cfg`: `disk_loss` is `MC_hunt_disk_loss.cfg`, `MC` is `MC.cfg`.
- Many configurations start behind a **prefix**, a fixed sequence of base actions from `Schedules.tla`. The header of each cfg says
  what its prefix fixes, what stays free and what is therefore not explored.
- "fails (43 states)" is the length of the counterexample, with the initial state and the prefix. TLC searches with several threads,
  so a repeated search can return a length that differs by a state, for example from that in `bug-report.md`.
- "No violation ..., unfinished" means that TLC stopped at its time limit. A violation can still hide in the states it did not reach.
- References to the source are for commit `aea893f02983`. `vsr.zig` and `config.zig` are in `src/`, all other files in `src/vsr/`.

## 1. Summary

| Part of the brief | Covered | Remarks |
|---|---|---|
| § 2 Scenarios | 6 of 6 have hunt configurations | 19 for safety, 11 for liveness |
| § 3.1 Interactions | 5 of 5 are reachable and checked | No violation found, after one invariant was corrected (section 2.2); none of these searches finished |
| § 5 Safety invariants | 19 of 19 are defined and enabled, each in at least 17 of the 19 safety hunts | Section 4.1 lists where one is switched off |
| § 5 Liveness properties | 3 of 3 have their own `_live.cfg` files | Fairness is in section 4.2 |
| § 6.1 Findings | 14 of 14 have a configuration. TLC finds the expected violation for the 13 that expect one | MC-13 expects none and none was found. Its second half, D-21, is argued and not modelled |

## 2. Requested scope

There is no target-specific guidance, so the scope is that of the brief: baseline behavior, interactions, faults and Scenarios.

### 2.1 Baseline behavior (brief § 1.4)

| Step in the brief | Actions in `base.tla` | Rules they use |
|---|---|---|
| Prepare | `OnRequest`; `PrepareAnonymous` where a configuration has no clients | `CanPrepare`, `PrepareOp` |
| Accept | `OnPrepare` | `SetHeaderAsDirty`, `OverwriteSafe` |
| Write | `WritePrepareDone`, `WriteHeaderDone` | `HeaderSector` |
| Acknowledge | follows a finished write; repeated by `ResendPrepareOk` | `SendPrepareOk`, `OpPrepareOkMax` |
| Commit on the primary | `CommitStart`, `CommitExecute`, `CommitCompact`, `CommitIdle` | `NextCommit`, `Execute` |
| Commit on a backup | `OnCommit`, then the same commit steps | `ValidHashChain` |
| Suspect | `SendExitView` | |
| Leave | `OnExitViewQuorum`, `JumpView` | `TransitionToViewChange` |
| Persist | `SuperblockDone` | `ViewDurableUpdate`, `ViewDurableCallback` |
| Vote | follows leaving; repeated by `ResendJoinView` | `SendJoinView`, `JoinViewEntry` |
| Durability gate | in every step that sends one of the gated messages | `Gate` |
| Decide, forfeit, install | `OnJoinViewQuorum` | `QuorumHeaders`, `SetLogFromVotes` |
| Start | `PrimaryStartView` | `HeadersRepaired`, `PreparesRepaired` |
| Follow | `OnGetView`, `OnView` | `SetJournal` |
| Repair | `OnHeaders`, `OnRepair`, `RepairFromPipeline`, `OnJournalRepairTimeout`, `ReadPrepareFails` | `RepairHeaderOk`, `OpRepairMin`, `OpRepairMax` |
| Classify slots, torn prepares, filter by view | `Restart`, then `RecoverFix` per header sector | `RecoverSlots`, `RecoveryCase`, `TornSlots`, `ViewForOp` |
| Head, next status, `recovering_head` | `Restart`; only `OnView` leaves `recovering_head` | `Open`, `OpHeadCertain` |
| Checkpoint | `CommitCheckpointDurable`, `CommitCheckpointData`, `SuperblockDone` | `CheckpointSuperblock`, `CheckpointDurable` |
| Acknowledgement limit, repair range | | `OpPrepareOkMax`, `OpRepairMin` |
| State sync | `OnView`, `SyncCancelDone`, `SuperblockDone`, `OpenGrid`, `BlocksWritten`, `RepairTable`, `SyncTablesDone`, `RepairReply` | `SyncContentDone` |
| Client session | `ClientSend`, `OnRequest`, `ClientOnReply`, `ClientOnEviction`, `ClientPing` | `RequestDecision`, `SessionsAfter`, `Evictee` |
| Who replies | with the execution of the op. Every backup may reply, not only the one that the hash selects | `ReplyMessage` |
| Time | `OnRequest`, `OnPulseTimeout`, `OnAbdicateTimeout`, `SendCommit` | `SyncClock`, `RawClock` |

`MC` checks normal operation, view change, restart and sessions, without a prefix and with one crash:
no violation in 18.9 million distinct states, unfinished. Checkpoints and state sync run in the configurations of Scenario 3, in
`interactions_checkpoint` and in `interactions_sync`; time runs in those of Scenario 5.

The state behind these steps, and behind the extensions of brief § 4, is described field by field after `VARIABLES` in `base.tla`.
One suggestion was not taken over: the expiry time of a pending transfer. `PulseTimestampBounded` needs only the timestamps.

### 2.2 Interactions (brief § 3.1)

An invariant that denies the interaction must fail; this shows that the configuration reaches it.

| Interaction | Configuration | Invariant that must fail | Search for violations |
|---|---|---|---|
| Crash between installing a view and storing it | `interactions_view` | `NeverCrashBeforeStored` fails (20 states) | no violation in 3.2 million distinct states, unfinished |
| State sync against a running commit | `interactions_sync` | `NeverSyncDuringCommit` fails (63 states) | no violation in 2.1 million distinct states, unfinished |
| Checkpoint against view change | `interactions_checkpoint` | `NeverCheckpointAndView` fails (16 states) | no violation in 2.6 million distinct states, unfinished |
| Retired new primary | `interactions_checkpoint` | `NeverRetiredPrimary` fails (22 states) | the same run |
| Repair against normal operation | `interactions_log` | `NeverGapBelowHead` fails (4 states) | no violation in 3.8 million distinct states, unfinished |

The simulations of these configurations found no violation either (4,757,676, 5,542,490, 4,967,781 and 8,279,799 states).
`interactions_view` had first failed at `NackSound` in a correct execution. The invariant was wrong and has been corrected
(`changelog.md`, bug hunting after round 1).

Reply writes that go on during a state sync are the subject of `checkpoint_sync_reply_writes` (D-9).

### 2.3 Faults (brief § 3.3)

"Free" means that TLC chooses the moment of at least one such fault. "In the prefix" means that the fixed schedule contains it.

| Fault | Actions | Free in | Only in the prefix of | Not modelled |
|---|---|---|---|---|
| Crash and restart | `Crash`, `Restart`, `RecoverFix` | `MC`, `interactions_checkpoint`, `interactions_log`, `interactions_sync`, `interactions_view`, `time_pulse_link_live`, `upgrade`, `wal_recovery`, `wal_recovery_committed`, `wal_recovery_head_live` | `checkpoint_sync_blocks_live`, `checkpoint_sync_blocks_lost`, `checkpoint_sync_live`, `wal_recovery_below_live`, `wal_recovery_queued_live` | — |
| Power loss with writes in flight | `PowerLoss`, `Crash`, `PowerBack` | `wal_recovery_live` | `wal_recovery_below_live`, `wal_recovery_queued_live` | — |
| Lost or misdirected write | `LoseWrite`, `LoseHeaderWrite` | `wal_recovery` | `wal_recovery_committed` | the slot that a misdirected write hits |
| Corrupt or unreadable sector | `CorruptPrepare`, `CorruptReply` | `checkpoint_sync_live` | `time_pulse_link_live` | damage to headers, superblock or grid blocks |
| Permanent disk loss, then `recover` | `LoseDisk`, `Recover` | `checkpoint_sync`, `checkpoint_sync_reply` | `checkpoint_sync_blocks_live`, `checkpoint_sync_blocks_lost`, `disk_loss`, `disk_loss_committed`, `disk_loss_four` | more than one loss |
| Partition, one direction included | `CutLink` | `time_pulse_requests_live` | `time_pulse_link_live` | — |
| Slow or hanging disk | `DiskHangs` | `time_pulse_disk_live` | — | — |
| Wrong OS clock | `ClockJump`, `ClockLost`, `ClockSynced` | `time_pulse`, `time_pulse_live`, `time_pulse_timer_live` | — | a clock that is behind |
| Mixed releases | `InstallBinary`, `ClientUpgrade` | `upgrade` | `stale_primary_release` | more than two releases |
| Message loss, duplication, reordering | none needed: `msgs` only grows, so a message can arrive late, repeatedly or never | every configuration | — | — |
| Client retry at another replica | `OnRequest` at every replica that clients can reach | configurations with clients | — | — |

A crash decides separately for each unfinished write whether it is kept, lost or, for a prepare or a reply, torn. In
`wal_recovery_below_live` and `wal_recovery_queued_live` the moment of the power loss is fixed, but its outcome on two replicas is free.
A crash can fall between the two log writes, and into the header writes of recovery, where log writes are asynchronous: in
`interactions_log`, `interactions_view`, `wal_recovery`, `wal_recovery_below_live`, `wal_recovery_committed`, `wal_recovery_head_live`, `wal_recovery_live`, `wal_recovery_queued_live`.

### 2.4 Left out

- Everything in the brief's own list "Do Not Model" (§ 3.2), which includes standbys. A cluster with a single replica is left out too.
- The brief suggests separate small specifications for Scenarios 5 and 6. Here they are parts of `base.tla` that a constant switches
  on (`TrackTime`, `TrackAbdication`, `NewRelease`), so that they run with the real view change.

## 3. Scenarios (brief § 2)

| Scenario | Priority | Safety | Liveness |
|---|---|---|---|
| 1 WAL recovery and the right to nack | High | `wal_recovery`, `wal_recovery_committed` | `wal_recovery_live`, `wal_recovery_below_live`, `wal_recovery_queued_live`, `wal_recovery_head_live` |
| 2 Rejoining after disk loss | High | `disk_loss`, `disk_loss_committed`, `disk_loss_four` | none in the brief |
| 3 Checkpoint durability and state sync | High | `checkpoint_sync`, `checkpoint_sync_reply`, `checkpoint_sync_reply_writes`, `checkpoint_sync_blocks`, `checkpoint_sync_blocks_lost` | `checkpoint_sync_live`, `checkpoint_sync_blocks_live` |
| 4 Stale primary answering clients | Medium | `stale_primary`, `stale_primary_eviction`, `stale_primary_release` | none in the brief |
| 5 Time, pulses, abdication | Medium | `time_pulse` | `time_pulse_live`, `time_pulse_disk_live`, `time_pulse_requests_live`, `time_pulse_link_live`, `time_pulse_timer_live` |
| 6 Upgrade decision with stale votes | Low | `upgrade` | none in the brief |

A Scenario has several configurations for two reasons. Some schedules break two or three invariants one after the other, and TLC
stops at the first; the next configuration switches that one off and goes on. Others need different faults or constants.

## 4. Invariants (brief § 5)

### 4.1 Safety

All are defined in `base.tla`. `MC.tla` extends it, so the cfg files name them directly. "Enabled in" counts the 19 safety hunts.

| Invariant | Line | Enabled in | In `MC` | Expected to fail in |
|---|---|---|---|---|
| `CommittedOpSurvives` | 2503 | 19: all | yes | `wal_recovery_committed`, `disk_loss_committed` |
| `NoDivergentCommit` | 2508 | 19: all | yes | `wal_recovery_committed`, `disk_loss_committed`, after `CommittedOpSurvives` |
| `NackSound` | 2523 | 18: all but `wal_recovery_committed` | commented out | `wal_recovery`, after `FaultySlotSticky` |
| `FaultySlotSticky` | 2530 | 18: all but `wal_recovery_committed` | commented out | `wal_recovery` |
| `OneJoinViewPerView` | 2532 | 18: all but `disk_loss_committed` | commented out | `disk_loss`, `disk_loss_four` |
| `SameLogViewAgree` | 2538 | 19: all | yes | — |
| `DurableViewGate` | 2547 | 19: all | yes | — |
| `TruncateAboveCommitMax` | 2555 | 19: all | yes | `wal_recovery_committed`, `disk_loss_committed`, after `CommittedOpSurvives` |
| `ForfeitFindsPrimary` | 2557 | 19: all | yes | — |
| `WalOverwriteSafe` | 2558 | 19: all | yes | — |
| `RepairNeverMovesHead` | 2559 | 19: all | yes | — |
| `CheckpointContentDurable` | 2572 | 17: all but `checkpoint_sync_blocks_lost`, `checkpoint_sync_reply` | commented out | `checkpoint_sync`, `checkpoint_sync_blocks` |
| `LatestReplyObtainable` | 2595 | 19: all | commented out | `checkpoint_sync_reply` |
| `ReplyWriteConsistent` | 2606 | 19: all | commented out | `checkpoint_sync_reply_writes` |
| `EvictionSound` | 2611 | 19: all | commented out | `stale_primary_eviction`, `stale_primary_release` |
| `ReplyViewCovers` | 2614 | 18: all but `stale_primary_eviction` | commented out | `stale_primary` |
| `AtMostOnce` | 2621 | 19: all | yes | — |
| `PulseTimestampBounded` | 2627 | 19: all | commented out | `time_pulse` |
| `UpgradeQuorumCurrent` | 2628 | 19: all | commented out | `upgrade` |

An invariant is switched off only where it fails earlier in the same schedule than the one that the configuration is after. "After
X" in the last column means that X fails first and stops TLC; section 5.1 has runs without X. The invariants without an entry hold in
every run of the unchanged specification so far. Section 6.1 shows that each of them can fail.

`NackSound` is weaker than the text in the brief. A replica may nack an op that it acknowledged before the view that committed it,
because the op can be truncated in between and come back later (`replica.zig:799-806`). The invariant covers only acknowledgements in
or after that view.

### 4.2 Liveness

| Property | Line in `MC.tla` | Checked by |
|---|---|---|
| `ViewChangeCompletes` | 475 | `checkpoint_sync_blocks_live`, `wal_recovery_head_live`, `wal_recovery_live` |
| `ViewChangeCompletesWithAll`, weaker: a violation means that the cluster stays stuck although all replicas run | 478 | `wal_recovery_below_live`, `wal_recovery_queued_live` |
| `PrimaryServesOrSteps` | 482 | `time_pulse_disk_live`, `time_pulse_link_live`, `time_pulse_live`, `time_pulse_requests_live`, `time_pulse_timer_live` |
| `RepliesEventuallyRepaired` | 495 | `checkpoint_sync_live` |

`LiveSpec` (`MC.tla`, line 453) assumes weak fairness and nothing else:

- Every replica handles the messages that reach it, separately for requests, log, repair, votes, views and pings.
- Every IO completes unless the disk hangs, and every running timer fires. This includes the repeated `exit_view`, but only
  while no heartbeat reaches the backup.
- Pulses go on while they are due. A client handles its replies.

Nothing is assumed about faults, restarts, returning power, clocks or new requests. The code behind each assumption is cited above
`Fairness` in `MC.tla`. The premises of the properties ask for a quorum that runs and is connected, as in the brief.

### 4.3 Properties that the brief does not list

- **Structure of the state**, in every safety configuration: `MemoryConsistent`, `CodeAssertionsHold` (the assertions of the code that
  the handlers check), `PrepareIdUnique`, `DiskConsistent`, `PipelineConsistent`, `CatalogComplete`, `PrefixExecutable`.
- **On every step**, in `MC`: `DurableViewMonotonic`, `CheckpointMonotonic`, `CommitMonotonic`.
- `DurableCheckpointObtainable` answers the second question of MC-8 (section 5.2).

## 5. Findings (brief § 6.1)

### 5.1 Configurations and results

| Finding | Trigger in the model | Configuration: result |
|---|---|---|
| MC-1 (D-1) | A completed prepare write had no effect; two restarts of that replica; the primary crashes | `wal_recovery`: `FaultySlotSticky` fails (10 states)<br>`wal_recovery_committed`: `CommittedOpSurvives` fails (20 states)<br>the same with `NackSound` switched on: `NackSound` fails (18 states)<br>with `Find_D1` as prefix and one more op: `NoDivergentCommit` fails (32 states) |
| MC-2 (D-2, D-3) | Power loss with one or two prepares in flight; each write kept, lost or torn | `wal_recovery_live`: `ViewChangeCompletes` fails (11 states)<br>`wal_recovery_queued_live` (D-2): `ViewChangeCompletesWithAll` fails (106 states)<br>`wal_recovery_below_live` (D-3): `ViewChangeCompletesWithAll` fails (104 states) |
| MC-3 (D-4) | An op is prepared again in the next view; a backup crashes between its two log writes; the primary crashes | `wal_recovery_head_live`: `ViewChangeCompletes` fails (26 states) |
| MC-4 (D-5) | A replica that gave way votes for a later view and loses its disk; `recover` | `disk_loss` (N = 5): `OneJoinViewPerView` fails (52 states)<br>`disk_loss_committed` (N = 5): `CommittedOpSurvives` fails (67 states)<br>`disk_loss_four` (N = 4): `OneJoinViewPerView` fails (41 states)<br>with `Find_D5` as prefix: `NoDivergentCommit` fails (77 states), `TruncateAboveCommitMax` fails (72 states) |
| MC-5 (D-7) | A synced replica acknowledges without the replies; the other holder of the reply is lost for good | `checkpoint_sync`: `CheckpointContentDurable` fails (41 states)<br>`checkpoint_sync_reply`: `LatestReplyObtainable` fails (44 states) |
| MC-6 (D-8) | Two replies are missing; the one that is asked for first is unreadable at the only peer | `checkpoint_sync_live`: `RepliesEventuallyRepaired` fails (44 states) |
| MC-7 (D-9) | State sync while the write of a reply is in flight | `checkpoint_sync_reply_writes`: `ReplyWriteConsistent` fails (70 states) |
| MC-8 (D-10) | A synced replica uses blocks from memory before they are written | `checkpoint_sync_blocks`: `CheckpointContentDurable` fails (32 states)<br>`checkpoint_sync_blocks_lost`: `DurableCheckpointObtainable` fails (39 states)<br>`checkpoint_sync_blocks_live`: `ViewChangeCompletes` fails (46 states) |
| MC-9 (D-13) | A replaced primary is cut off from the replicas but not from the client; a backup replies before its new `log_view` is durable | `stale_primary`: `ReplyViewCovers` fails (38 states)<br>`stale_primary_eviction`: `EvictionSound` fails (41 states) |
| MC-10 (D-14) | The primary of the old release misses the upgrade; an upgraded client asks it | `stale_primary_release`: `EvictionSound` fails (37 states); the same through a ping: `EvictionSound` fails (36 states) |
| MC-11 (D-15) | The clock of the primary jumps ahead and a pulse is due | `time_pulse`: `PulseTimestampBounded` fails (3 states) |
| MC-12 (D-16) | No synchronized clock, while transfers keep expiring | `time_pulse_live`: `PrimaryServesOrSteps` fails (9 states) |
| MC-12 (D-18) | The disk of the primary hangs | `time_pulse_disk_live`: `PrimaryServesOrSteps` fails (12 states) |
| MC-12 (D-19) | Requests to the primary are lost, its own messages arrive | `time_pulse_requests_live`: `PrimaryServesOrSteps` fails (5 states) |
| MC-12 (D-20) | A replica in `recovering_head` has lost its link to the primary, which then crashes | `time_pulse_link_live`: `PrimaryServesOrSteps` fails (22 states) |
| MC-13 (D-17) | A dropped request starts the abdication timer, then the clock synchronizes | `time_pulse_timer_live`: no violation, search complete, 195,150 distinct states. None was expected |
| MC-13 (D-21) | A stale primary repeats a prepare | not modelled, see section 5.2 |
| MC-14 (D-22) | A replica announces the new release, stops and returns with the old binary | `upgrade`: `UpgradeQuorumCurrent` fails (10 states) |

### 5.2 Answers to the questions of the brief

**MC-3, how long does the cluster stand still?** The brief says until the missing replica returns. There is a worse case: if the
crash of the primary also tears its own write of the same op, both replicas open in `recovering_head`, and the cluster is stuck for
good although all three are running (`Find_D4_all`, two single crashes). This needs a log that is being filled for the first time,
where the header slot is still reserved, so that nothing proves that the write was torn (`journal.zig:1455`).

**MC-4, what does `recover` do before it writes the new file?** It commits one pipeline of requests, one after the other
(`replica_reformat.zig:108-177`). `Recover` waits for them, and the three configurations contain them: ops 3 and 4, because a
pipeline has two ops there. `disk_loss_committed` starts after the rebuilding. From the lost disk on, a search with 44 workers did
not get as far as the lost op: no violation in 7.6 million distinct states, unfinished.

**MC-4, for which N?**

- N = 5: a committed op is lost.
- N = 4: the rebuilt replica votes twice in one view, but no committed op should be lost. A view needs three of four votes, so one of
  the two replicas that committed the op votes and does not nack it. With `OneJoinViewPerView` switched off, TLC
  found no loss either: no violation in 1.6 million distinct states, unfinished, and none in 3,562,013 simulated states.
- N = 3: safe by the argument below. N = 3 and N = 6 were not run.

**MC-4, which offset is enough?** `recover` puts the new replica into the view of its client plus 2 (`replica_reformat.zig:173`).
The offset has to be at least N − 1.

- Argument: let u be the highest started view when `recover` runs. A replica gives up a view as its primary only with the votes of a
  view-change quorum. One of these voters now works in u, and no replica returns to an older view, so the view given up is older
  than u. The old replica jumped at most N − 1 views from there. Its last vote was therefore for view u + N − 2 at most.
- Runs with N = 5: with offset 3, `OneJoinViewPerView` fails (52 states); with offset 4, no violation in 694,000 distinct states, unfinished.
- A syncing replica can skip one more view (`replica.zig:10238-10247`), which makes N the safe offset. The brief reports that an
  offset of N avoided the loss. No run covers this rule, but an offset of N was checked without it (`Repaired.tla`, section 6.4).
  For N = 5: no violation in 1.3 million distinct states, unfinished. For N = 4: no violation in 1.7 million distinct states, unfinished.

**MC-8, does replaying the log always make up for the missing blocks?** No. One crash and one permanent loss are enough, with never
two replicas down at the same time. The synced replica counts as the holder of a durable checkpoint but cannot open without its
blocks, and the replica that could still replay the log must give way to it. No view starts any more.

**MC-9, with which N?** N = 4 is enough. N = 3 is not: the only backup that is connected must acknowledge the op before it can be
committed. For this its new `log_view` must be durable, and then its reply carries the new view. This is an argument, not a run.
The cause is in the request path: a client that pings instead of sending a request is not evicted (no violation in 418,000 distinct states, unfinished).

**MC-13, can a stale primary delay the failover without bound (D-21)?** `base.tla` has no durations, so this is an argument from the
code. The stale primary repeats its prepare at random intervals that grow to a maximum of about 10 s (`vsr.zig:868-899`,
`config.zig:124-125`). The failure detector of a backup waits at most three times its average interval, which is limited to 2 s, so
at most 6 s (`replica.zig:1377-1384`, `fault_detector.zig:86-100`). About four in ten of the long intervals exceed this, and one of
them is enough, because the repetitions go to all backups at the same time. The delay therefore ends with probability 1, in line with
the brief's estimate of 20 s, but it has no fixed bound.

## 6. Can the checks fail?

### 6.1 Safety invariants that hold everywhere

Each row breaks one rule in a copy of `base.tla`. "Fails alone" is the run with only this invariant, "Fails first" the run with all of
them. The last two rows bring back fixed defects that the brief (§ 7) names as regression targets.

| Broken rule | Configuration | Fails alone | Fails first |
|---|---|---|---|
| an op is committed with one acknowledgement | `MC` | `CommittedOpSurvives` (9 states) | the same |
| the same | `MC` | `NoDivergentCommit` (12 states) | `CommittedOpSurvives` (9 states) |
| recovery keeps headers that do not fit the stored view (`journal.zig:1313-1332` removed) | `interactions_view` | `SameLogViewAgree` (26 states) | the same |
| messages leave before `view` and `log_view` are durable | `interactions_view` | `DurableViewGate` (8 states) | the same |
| one nack is enough to truncate | `MC` | `TruncateAboveCommitMax` (10 states) | `CommittedOpSurvives` (9 states) |
| a primary that gives way may only jump to the next view | `disk_loss` | `ForfeitFindsPrimary` (16 states) | `PrefixExecutable` (16 states) |
| the checkpoint interval ignores the pipeline | log of 5 slots | `WalOverwriteSafe` (17 states) | `PipelineConsistent` (15 states) |
| the primary prepares three pipelines ahead | log of 5 slots | `WalOverwriteSafe` (13 states) | `PipelineConsistent` (3 states) |
| repair may replace the header of the head op (check at `replica.zig:7884` removed) | `interactions_view` | `RepairNeverMovesHead` (20 states) | the same |
| a queued request is prepared again | `MC` | `AtMostOnce` (12 states) | the same |
| installing a header clears the faulty mark of its slot, as before d8e3f429f | `wal_recovery_committed` with one crash | `NackSound` (17 states) | the same |
| the checkpoint interval leaves room for one pipeline instead of two, as before 8ae07501b | log of 5 slots, 8 ops | `WalOverwriteSafe` (37 states) | the same |

"Log of 5 slots" is a configuration made for this test: 5 slots, a pipeline of 1, 7 ops and no faults. In this one and in the last two
configurations, which are changed too, the unbroken specification showed no violation. `PrefixExecutable` fails when the fixed
schedule of a configuration cannot go on. The other regression targets of the brief (97faa1caa, 8b5363f80, 10e3f5106 with 200236fa2)
were not brought back.

### 6.2 Fixed schedules for the findings

Each `Find_` schedule in `Schedules.tla` is a complete path to a finding, executed step by step with TLC.

| Schedule | Finding | Constants of | Steps | Result |
|---|---|---|---|---|
| `Find_D1` | MC-1 | `wal_recovery_committed` | 22 | `FaultySlotSticky` after step 15, `NackSound` after step 19, `CommittedOpSurvives` after step 21 |
| `Find_D3` | MC-2, D-3 | `wal_recovery_live` | 19 | no invariant fails; the cluster is stuck (section 6.3) |
| `Find_LayoutE` | MC-2 | `wal_recovery_live` | 11 | no invariant fails; the cluster is stuck (section 6.3) |
| `Find_D2` | MC-2, D-2 | `wal_recovery_queued_live` | 104 | no invariant fails; the cluster is stuck (section 6.3) |
| `Control_D2` | control for D-2 | `wal_recovery_queued_live` | 114 | no property fails, view 2 starts |
| `Find_D4` | MC-3 | `wal_recovery_head_live` | 19 | no invariant fails; the cluster is stuck (section 6.3) |
| `Find_D4_all` | MC-3, stuck for good | `wal_recovery_head_live` | 19 | no invariant fails; the cluster is stuck (section 6.3) |
| `Find_D5_votes` | MC-4 | `disk_loss` | 51 | `OneJoinViewPerView` after step 51 |
| `Find_D5` | MC-4 | `disk_loss_committed` | 70 | `CommittedOpSurvives` after step 66 |
| `Find_D5_four` | MC-4, N = 4 | `disk_loss_four` | 40 | `OneJoinViewPerView` after step 40 |
| `Find_D7` | MC-5 | `checkpoint_sync_reply` | 44 | `CheckpointContentDurable` after step 39, `LatestReplyObtainable` after step 44 |
| `Find_D9` | MC-7 | `checkpoint_sync_reply_writes` | 70 | `ReplyWriteConsistent` after step 70 |
| `Find_D10` | MC-8 | `checkpoint_sync_blocks` | 31 | `CheckpointContentDurable` after step 31 |
| `Find_D10_lost` | MC-8, second question | `checkpoint_sync_blocks_lost` | 38 | `CheckpointContentDurable` after step 31, `DurableCheckpointObtainable` after step 38 |
| `Find_D13` | MC-9 | `stale_primary_eviction` | 40 | `ReplyViewCovers` after step 37, `EvictionSound` after step 40 |
| `Find_D14` | MC-10 | `stale_primary_release` | 36 | `EvictionSound` after step 36 |
| `Find_D15` | MC-11 | `time_pulse` | 2 | `PulseTimestampBounded` after step 2 |
| `Find_D22` | MC-14 | `upgrade` | 11 | `UpgradeQuorumCurrent` after step 11 |

MC-6, MC-12 and MC-13 have no schedule. Their liveness configurations reach the behavior by search.

### 6.3 Liveness

A liveness result can be worthless in two ways: the premise never holds, or the property fails only because the model has no view
after `MaxView`. The columns rule this out. "Larger `MaxView`" repeats the search, or starts it from the stuck state at the end of a
schedule; the property has to fail there too. A control removes the cause, and the property must then hold.

| Configuration | Result | Premise holds: this invariant fails | Larger `MaxView` | Control |
|---|---|---|---|---|
| `wal_recovery_live` | `ViewChangeCompletes` fails (11 states) | `NeverWithoutPrimary` (8) | 3: fails; 3 and 6 from the end of `Find_LayoutE`: even `ViewChangeCompletesWithAll` fails | — |
| `wal_recovery_below_live` | `ViewChangeCompletesWithAll` fails (104 states) | `NeverAllWithoutPrimary` (99) | 2, 3, 4, 5 and 6 from the end of `Find_D3`: fails | — |
| `wal_recovery_queued_live` | `ViewChangeCompletesWithAll` fails (106 states) | `NeverAllWithoutPrimary` (102) | 3 and 6 from the end of `Find_D2`: fails | only the newest op torn, `MaxView = 2`: no violation, complete; the same, `MaxView = 3`: no violation in 120,000 states, unfinished |
| `wal_recovery_head_live` | `ViewChangeCompletes` fails (26 states) | `NeverWithoutPrimary` (17) | 7: fails; 4 and 7 from the end of `Find_D4`: fails; 4 and 7 from the end of `Find_D4_all`: even `ViewChangeCompletesWithAll` fails | — |
| `checkpoint_sync_live` | `RepliesEventuallyRepaired` fails (44 states) | `NeverMissingReply` (33) | 2: fails | no reply damaged: no violation, complete |
| `checkpoint_sync_blocks_live` | `ViewChangeCompletes` fails (46 states) | `NeverWithoutPrimary` (36) | 2: fails; 2, 3, 5 and 6 from the end of `Find_D10_lost`: fails | — |
| `time_pulse_live` | `PrimaryServesOrSteps` fails (9 states) | `NeverWaiting` (2) | 3: fails | — |
| `time_pulse_disk_live` | `PrimaryServesOrSteps` fails (12 states) | `NeverWaiting` (2) | 3: fails | — |
| `time_pulse_requests_live` | `PrimaryServesOrSteps` fails (5 states) | `NeverWaiting` (2) | 3: fails | — |
| `time_pulse_link_live` | `PrimaryServesOrSteps` fails (22 states) | `NeverWaiting` (19) | 5: fails | link intact: no violation in 104,000 states, unfinished |
| `time_pulse_timer_live` | no violation, search complete, 195,150 distinct states | `NeverWaiting` (2) | 3: no violation in 73,000 states, unfinished | — |

A larger `MaxView` says something only if the primary of the last view can vote, because the premises ask for it. With `MaxView = 4`
`wal_recovery_queued_live` therefore has no violation: that primary is one of the two replicas that are stuck. The next bound that
counts is 6.

### 6.4 Repaired model

`Repaired.tla` extends `MC.tla` and contains a repair for every bug except 16, 17 and 18 of `bug-report.md`. It is not part of the
specification of the code. The hunts ran again with it to see whether a repair removes the violation and whether another cause
is hidden behind it. The results are in `bug-report.md`, section "Repaired model"; its configurations are in `output/cfg/`.

## 7. Limits

- **Unfinished searches.** 6 of the 31 configurations have no violation, and only `time_pulse_timer_live` of these was searched completely.
  The invariants that hold are tested, not proved.
- **The view.** The safety configurations leave the counters that limit faults and timeouts out of the state (`VIEW View`). If two paths
  lead to the same state, TLC goes on only from the first one, even if it has used up more of a limit. So a search can miss states
  within its depth (`changelog.md`, round 2, has the numbers). The last search of each safety hunt was therefore repeated without the
  view. The four interaction configurations: no violation in 5,256,431, 3,641,467, 4,377,227 and 6,399,572 distinct states.
- **Prefixes.** 21 of 31 configurations start behind a prefix, because the interesting states lie up to 100 steps deep. Other ways into
  the same states are not explored.
- **Small constants.** Three replicas, except in Scenarios 2 and 4; at most 8 ops, 6 views, 7 log slots and two clients.
  In Scenario 1 all slots share one header sector, so that every header write is a neighbour's write.
- **Asynchronous IO only where a Scenario needs it.** Elsewhere a log, superblock or reply write is one step. No configuration
  aims at a state sync with asynchronous log writes.
- **Repair is one step.** Request and answer are merged, so an answer that is still on its way when the sender stops is lost.
- **Replies always have a body.** The code rebuilds an empty reply from the session table; the model has none.
- **Client pings** are off in all delivered configurations. Section 5 has the two runs with a ping.
- **D-20** (`time_pulse_link_live`) lets a replica crash only when nothing else is left to do. Otherwise TLC reports a primary that
  crashes in the short time that every restarted replica needs, which is not the defect.
- **Symmetry reduction** is defined in `MC.tla` but no configuration uses it: the index of a replica decides when it is primary, and
  the prefixes with two clients name them.
