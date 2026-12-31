Real coverage: 51/51 (100.0%)

## Actions

The traces come from the real code of TigerBeetle for replicas, clients, journal, superblock, grid, state sync, upgrades and `recover`. A whole cluster runs in one thread of the project's own test framework, which drives it through its loops and timers: no test calls a handler or changes the state of a replica. The tests control only the environment: messages, disks, clocks, crashes, and what the clients send.

Every event is emitted by the code that the action models, and every compared field is read at that moment from the replica, from its data file or from the message. What lies outside of this code is a part of the test framework (`src/testing/`) and covers nothing itself: the network with its message bus, the disk, the clock of the operating system, and the state machine that executes the requests (the real one runs in `pulse_clock_ahead` and `pulse_keeps_primary`). The fields in `disk` are read from the simulated disk, which holds the bytes that the code has written.

A trace counts for an action if TLC accepts it from the first event to the last, and the event has changed a variable of `base.tla`. `python3 harness/coverage.py` counts this again and writes all names to `harness/coverage.tsv`. The denominator is `Next` of `base.tla` without the excluded actions; the script warns if the two lists are not complete. Phase 2 had excluded `ClockSynced`, `ClockLost` and `RepairTable` too, but the code has a counterpart for them (`../spec/instrumentation-spec.md`, 2.11), so they count now. There are no event-only actions.

Phase 3 has corrected `base.tla` and `Trace.tla` (`../spec/changelog.md`) and counted again on the corrected specification: the same 81 traces are accepted, with the same result.

| Action | Status | Driven and observed by | Reason if not covered |
|---|---|---|---|
| `OnRequest` | covered | Requests of the clients of the cluster. Outcomes: `prepare` (79 traces: `network_client_primary`, `network_client_primary_drop_requests`, `recovery_corrupt_root`, ...); `no_clock` (69 traces: `network_client_primary`, `network_client_primary_drop_requests`, `network_client_primary_drop_replies`, ...); `evict` (5 traces: `eviction_release_too_high`, `eviction_no_session_request`, `eviction_session_too_low`, ...); `repeat` (69 traces: `recovery_corrupt_root`, `network_primary_all_send_only`, `view_change_higher_view_partitioned`, ...). 81 traces: `eviction_release_too_high`, `network_client_primary`, `network_client_primary_drop_requests`, ... | |
| `OnPulseTimeout` | covered | Pulse timer of a cluster with the accounting state machine; pending transfers expire. Two outcomes: a pulse is prepared, or, while the view is not durable yet, the code only raises its timestamp and drops the pulse (event `PulseDropped`). 2 traces, both with both outcomes: `pulse_clock_ahead`, `pulse_keeps_primary` | |
| `PrepareUpgrade` | covered | Upgrade timer and commit loop, after a second release was installed. 5 traces: `evict_new_release`, `upgrade_stale_vote`, `upgrade_near_trigger`, ... | |
| `OnPrepare` | covered | Prepares over the simulated network. 80 traces: `network_client_primary`, `network_client_primary_drop_requests`, `recovery_corrupt_root`, ... | |
| `OnPrepareOk` | covered | Acknowledgements over the network, and of the primary to itself through its loopback queue. 80 traces: `network_client_primary`, `network_client_primary_drop_requests`, `recovery_corrupt_root`, ... | |
| `ResendPrepareOk` | covered | A prepare arrives again that the replica has already. 7 traces: `recovery_corrupt_root`, `repair_ack_committed_prepare`, `view_change_duel`, ... | |
| `OnCommit` | covered | Heartbeats over the network. 75 traces: `pulse_clock_ahead`, `abdicate_idle`, `view_change_higher_view_partitioned`, ... | |
| `SendCommit` | covered | Timers of the primary; at once after a checkpoint. 81 traces: `eviction_release_too_high`, `network_client_primary`, `network_client_primary_drop_requests`, ... | |
| `OnAbdicateTimeout` | covered | Timer of a primary whose prepares find no quorum, or that has dropped a request because its clock was not synchronized. 19 traces: `abdicate_idle`, `network_isolate_primary_send_only`, `network_isolate_primary`, ... | |
| `ClockSynced` | covered | `clock.zig` finds an agreement from the pongs. 81 traces: `eviction_release_too_high`, `network_client_primary`, `network_client_primary_drop_requests`, ... | |
| `ClockLost` | covered | `clock.zig`: no pongs (cut links, stopped replicas) until the agreement expired. 19 traces: `view_change_higher_view_partitioned`, `repair_ack_committed_prepare`, `view_change_duel`, ... | |
| `WritePrepareDone` | covered | Completion of the write in the simulated disk. 80 traces: `network_client_primary`, `network_client_primary_drop_requests`, `recovery_corrupt_root`, ... | |
| `WriteHeaderDone` | covered | Completion of the write in the simulated disk. 80 traces: `network_client_primary`, `network_client_primary_drop_requests`, `recovery_corrupt_root`, ... | |
| `ReadPrepareFails` | covered | Real read of a sector that `TestReplicas.corrupt` has damaged on the simulated disk. 1 trace: `sync_slightly_lagging` | |
| `RepairFromPipeline` | covered | The primary writes a prepare again that it still has in its pipeline. 26 traces: `network_flexible_quorum`, `view_change_outdated_prepare`, `view_change_outdated_header`, ... | |
| `RecoverFix` | covered | Completion of a header write during recovery, after a crash between the two writes of a slot or with a torn write. 6 traces: `wal_header_fixed`, `wal_lost_write`, `wal_torn_newest`, ... | |
| `SuperblockDone` | covered | Completion of the superblock write, for a view and for a checkpoint. 81 traces: `eviction_release_too_high`, `network_client_primary`, `network_client_primary_drop_requests`, ... | |
| `CommitStart` | covered | Commit loop: pipeline, cache and journal. 80 traces: `network_client_primary`, `network_client_primary_drop_requests`, `recovery_corrupt_root`, ... | |
| `CommitExecute` | covered | Commit loop. 80 traces: `network_client_primary`, `network_client_primary_drop_requests`, `recovery_corrupt_root`, ... | |
| `CommitCheckpointDurable` | covered | Commit loop. 80 traces: `network_client_primary`, `network_client_primary_drop_requests`, `recovery_corrupt_root`, ... | |
| `CommitCompact` | covered | Callback of the compaction. 80 traces: `network_client_primary`, `network_client_primary_drop_requests`, `recovery_corrupt_root`, ... | |
| `CommitCheckpointData` | covered | Commit loop, after the last write of the checkpoint data. 35 traces: `evict_new_release`, `repair_primary_checkpoint_backup_crash`, `repair_two_replicas_backup_lags`, ... | |
| `CommitIdle` | covered | Commit loop. 80 traces: `network_client_primary`, `network_client_primary_drop_requests`, `recovery_corrupt_root`, ... | |
| `OnHeaders` | covered | Answers of other replicas to requests for headers. 24 traces: `recovery_reformat`, `view_change_missing_headers`, `repair_primary_checkpoint_backup_crash`, ... | |
| `OnRepair` | covered | Prepares that other replicas send on request. 66 traces: `recovery_corrupt_root`, `network_client_primary_drop_replies`, `network_isolate_backup`, ... | |
| `OnJournalRepairTimeout` | covered | Repair timer, and the calls of `repair()` that no other event explains. 10 traces: `repair_new_primary_lagging_forfeit`, `sync_slightly_lagging`, `upgrade_near_trigger`, ... | |
| `SendExitView` | covered | Timer of a backup that hears no primary (links cut or primary crashed). 59 traces: `recovery_corrupt_root`, `abdicate_idle`, `view_change_higher_view_partitioned`, ... | |
| `OnExitViewQuorum` | covered | Votes over the network. 41 traces: `recovery_corrupt_root`, `abdicate_idle`, `view_change_higher_view_partitioned`, ... | |
| `JumpView` | covered | Message with a newer view. 77 traces: `eviction_release_too_high`, `network_client_primary`, `network_client_primary_drop_requests`, ... | |
| `ResendJoinView` | covered | Timer in a view change that lacks votes. 1 trace: `recovery_reformat-2` | |
| `OnJoinViewQuorum` | covered | Votes over the network; both the decision to give way and the one to go on. 81 traces: `eviction_release_too_high`, `network_client_primary`, `network_client_primary_drop_requests`, ... | |
| `PrimaryStartView` | covered | New primary with a complete log. 81 traces: `eviction_release_too_high`, `network_client_primary`, `network_client_primary_drop_requests`, ... | |
| `OnGetView` | covered | Requests of backups. 31 traces: `view_change_faulty_header_stall`, `view_change_outdated_prepare`, `view_change_outdated_header`, ... | |
| `OnView` | covered | View messages in the states normal, view_change and recovering_head, with and without the start of a state sync. 81 traces: `eviction_release_too_high`, `network_client_primary`, `network_client_primary_drop_requests`, ... | |
| `SyncCancelDone` | covered | Callback after grid reads and the running commit have been given up. 18 traces: `repair_new_primary_lagging_forfeit`, `sync_slightly_lagging`, `view_change_dirty_log`, ... | |
| `OpenGrid` | covered | Callback of the state machine, after a restart and after a state sync. 81 traces: `eviction_release_too_high`, `network_client_primary`, `network_client_primary_drop_requests`, ... | |
| `BlocksWritten` | covered | Completion of the last write of the blocks of a synced checkpoint. 17 traces: `repair_new_primary_lagging_forfeit`, `sync_slightly_lagging`, `view_change_dirty_log`, ... | |
| `RepairTable` | covered | All blocks of a table have arrived from other replicas and have been written. 16 traces: `repair_new_primary_lagging_forfeit`, `sync_slightly_lagging`, `view_change_dirty_log`, ... | |
| `SyncTablesDone` | covered | Last table of a sync range. 17 traces: `repair_new_primary_lagging_forfeit`, `sync_slightly_lagging`, `view_change_dirty_log`, ... | |
| `RepairReply` | covered | Reply that another replica sends on request. 10 traces: `reply_unreadable`, `view_change_dirty_log`, `sync_partition_lag`, ... | |
| `ReadReplyFails` | covered | Real read of a sector of the client replies that `TestReplicas.corrupt` has damaged. 2 traces: `reply_unreadable`, `sync_lowest_reply` | |
| `ReplyWriteDone` | covered | Completion of the write in the simulated disk. 79 traces: `network_client_primary`, `network_client_primary_drop_requests`, `recovery_corrupt_root`, ... | |
| `Advertise` | covered | Ping timer, second release installed. 6 traces: `eviction_release_too_high`, `evict_new_release`, `upgrade_stale_vote`, ... | |
| `OnPing` | covered | Pings over the network. 6 traces: `eviction_release_too_high`, `evict_new_release`, `upgrade_stale_vote`, ... | |
| `Crash` | covered | The test framework closes the replica in the middle of its work and discards its memory; the simulated disk keeps, tears or drops the writes in flight. 42 traces: `recovery_corrupt_root`, `network_flexible_quorum`, `recovery_reformat_too_many_faults`, ... | |
| `Restart` | covered | The data file is opened again; both rings are compared as they were read. 81 traces: `eviction_release_too_high`, `network_client_primary`, `network_client_primary_drop_requests`, ... | |
| `Recover` | covered | The code of `tigerbeetle recover` (`replica_reformat.zig`) writes a new data file for a lost one. 3 traces: `recovery_reformat`, `recovery_reformat-2`, `recover_old_vote` | |
| `ClientSend` | covered | `client.zig`, the real client. 81 traces: `eviction_release_too_high`, `network_client_primary`, `network_client_primary_drop_requests`, ... | |
| `ClientOnReply` | covered | Replies over the network. 79 traces: `network_client_primary`, `network_client_primary_drop_requests`, `recovery_corrupt_root`, ... | |
| `ClientOnEviction` | covered | Evictions over the network. 8 traces: `eviction_release_too_high`, `eviction_no_session_request`, `eviction_no_session_ping`, ... | |
| `ClientPing` | covered | `pong` over the network; `evict` (4 traces: `eviction_no_session_ping`, `evict_prepared_request`, `evict_new_release`, ...). 77 traces: `network_client_primary`, `network_client_primary_drop_requests`, `recovery_corrupt_root`, ... | |
| `PrepareAnonymous` | excluded | | Exists only in the model: an op without a client, to keep the state space small. |
| `CutLink` | excluded | | Behavior of the network. The scenarios cut links; the traces show it by the messages that do not arrive. |
| `LoseWrite` | excluded | | Fault of the disk. Injected in `wal_lost_write`, `wal_older_op` and `wal_past_checkpoint`, where `WritePrepareDone` has `lost` = true. |
| `LoseHeaderWrite` | excluded | | Fault of the disk, the same for the ring of the headers. Not injected. |
| `DiskHangs` | excluded | | Fault of the disk. Injected in `primary_disk_hangs`: no completion arrives any more. |
| `PowerLoss` | excluded | | Fault of the environment. In a trace it is one `Crash` per replica (`wal_torn_newest`, `wal_torn_below_intact`, `wal_torn_recognized`). |
| `PowerBack` | excluded | | Environment: the replicas may start again. In a trace it is one `Restart` per replica. |
| `CorruptPrepare` | excluded | | Fault of the disk. An event of the test that injects it, so that the snapshot of the disk can be compared. |
| `CorruptReply` | excluded | | Fault of the disk, like `CorruptPrepare`. |
| `LoseDisk` | excluded | | Environment: the data file is gone. Silent step before `Recover`. |
| `Tick` | excluded | | Passing of time. |
| `ClockJump` | excluded | | Behavior of the clock of the operating system. |
| `TransfersExpire` | excluded | | Passing of time: the timeout of a pending transfer has come. The pulse that follows is `OnPulseTimeout`. |
| `InstallBinary` | excluded | | Environment: an operator installs a release. Silent step before the event that shows it. |
| `ClientUpgrade` | excluded | | Environment: a client is started with a newer release. Silent step before its next event. |
| `PulseStart` | excluded | | Exists only in the model: endless pulses for the liveness checks, a second abstraction of the code of `OnPulseTimeout`. Never enabled together with it (`TrackTime`). |
| `PulseOk` | excluded | | The same for `OnPrepareOk`. |
| `PulseCommit` | excluded | | The same for `CommitExecute`. |

## Unobservable Fields

Everything else that a covered action writes is compared after the step (`StateMatches`, `ValidateClient`, `MessagesMatch` in `Trace.tla`). `INSTRUMENTATION.md`, section 5, names the snapshots that do not have all fields, such as those of a stopped replica.

| Field | Why it has no code counterpart |
|---|---|
| `hist` | History for the invariants: executed, committed and acknowledged ops, evicted sessions, failed assertions. |
| `env.lost`, `env.inc`, `env.cut`, `env.hang`, `env.power`, `env.time`, `env.skew`, `env.pulses` | The environment: lost data files, number of `recover` runs, cut links, hanging disks, power, real time. No replica knows it. (The other two are compared: `env.synced` = `clock_synchronized`, `env.bin` = `release` of `Advertise`.) |
| `cli[c].got`, `cli[c].misled` | History for `ReplyViewCovers` and `EvictionSound`: the last reply of the client, and whether an eviction was justified. |
| `inc` in a `join_view` message | History: the number of `recover` runs of the sender. |
| `sess` in a `view` message | A shortcut for the client sessions of the checkpoint. The real message has only the address and the checksum of their block. Sender and receiver compare the contents (`disk.checkpoint_sessions`). |
| `rep[r].pulse` | Belongs to the second abstraction of pulses (`PulseStart`, `PulseOk`, `PulseCommit`), which is switched off here (`TrackTime`). It never changes. |
| `disk[r].prevOk` | Whether the blocks of the previous checkpoint are still on the disk. The superblock keeps only the id of this checkpoint and not the addresses of its blocks. The model copies the value from `blocksOk`, which is compared. |

Not in this list, because they are compared in another form: `rep[r].fix` (through `dirty`, `faulty` and the sector in `RecoverFix`), `rep[r].blocksWr` (`disk.checkpoint_blocks`), the contents of a header sector in `rep[r].hq` (`disk.headers` after the write), the random nonce of a `view` message (`nonce_matches` at the receiver), the view of the prepare in a `reply` message (the replica overwrites it with its durable `log_view`, 9042; `client_sessions` has the original one), the client, request number and release of a prepare in `cat` (they come from the request, which the event names), and `disk[r].tmiss`, which counts ops where the code counts tables (both sides must agree whether something is missing in a range).

## Bug-Relevant Paths

Event n of a trace is line n + 1 of the file. A trace of a stall shows the path into it and that nothing happens for the time of the test, not that it lasts for ever: this is a question for the model checker. The files `traces/findings/*.ndjson` go on after the end of the trace of the same name and violate an invariant of `Trace.cfg`. `fact` means a line in the log of the scenario (`harness/work/logs/`) with a number that no event shows.

| Scenario or ledger row | Trace that reaches the trigger path | Reason if none |
|---|---|---|
| Scenario 1 | `wal_lost_write`, `wal_torn_newest`, `wal_torn_below_intact`, `wal_two_views`. Crashes and faults of the same kind that the recovery handles correctly: `wal_header_fixed`, `wal_torn_recognized`, `wal_torn_at_limit`, `wal_older_op`, `wal_past_checkpoint`, `wal_old_view` | |
| Scenario 2 | `recover_old_vote`; `recover` without an old vote: `recovery_reformat`, `recovery_reformat-2` | |
| Scenario 3 | `sync_reply_lost`, `sync_lowest_reply`, `sync_reply_write`, `sync_blocks_pending`; also `reply_unreadable` and `sync_table_missing` (a compaction waits for a table that nobody sends, so the replica gives up the commit and syncs once more, event 2350) | |
| Scenario 4 | `evict_live_session`, `evict_new_release`. Evictions that are justified: `evict_prepared_request`, `eviction_no_session_request`, `eviction_no_session_ping`, `eviction_session_too_low`, `eviction_release_too_high` | |
| Scenario 5 | `pulse_clock_ahead`, `pulse_keeps_primary`, `abdicate_idle`, `primary_disk_hangs`, `network_primary_all_send_only`, `get_view_link_lost`, `stale_prepare_heartbeat` | |
| Scenario 6 | `upgrade_stale_vote` | |
| D-1 | `wal_lost_write`. The disk of R2 acknowledges the write of op 7 and loses it (event 246). Slot 7 is faulty after the first restart (267), the header fix of op 8 writes the sector (268), and slot 7 is clean after the second restart (270). The trace ends before the votes arrive. `findings/wal_lost_write`: event 307 (`OnJoinViewQuorum`) truncates the committed op 7 and violates `CommittedOpSurvives`. The lost write is the one fault that the patch had to add to the simulated disk (`Storage.write_lost`). | |
| D-2 | `wal_torn_newest`. Power loss (1536-1538) while op 42 is written; it is torn on two disks. Both replicas open in `recovering_head` (1539, 1540), and no view starts in the 30 s of the test. | |
| D-3 | `wal_torn_below_intact`. Power loss (1531-1533), op 41 is torn on two disks and op 42 is on all three. Slot 9 (op 41) stays faulty on R0 and R1, and all three replicas change the view in vain until the end. | |
| D-4 | `wal_two_views`. R1 crashes between the two writes of op 5, which it has prepared in two views (297), the primary fails, and R1 opens in `recovering_head` (299) and does not vote. | |
| D-5 | `recover_old_vote`, N = 5. R2 votes for view 6 (1093) and loses its data file (1096); `recover` puts it into view 5 (1914). The trace ends before the last vote arrives. `findings/recover_old_vote`: event 2736 (`OnJoinViewQuorum`) starts view 6 with the votes of R1, R4 and the old one of R2. None of them has the committed op 31, which violates `CommittedOpSurvives`. | |
| D-7 | `sync_reply_lost`. From event 1986 (`CommitExecute`) on R1 treats checkpoint 39 as durable. R0, whose acknowledgements made it so, lacks the replies for five clients, and R2 is still at checkpoint 19. Then R1 fails (3553). At the end the client `c1` still waits for its reply, and both surviving replicas have its slot in `replies_faulty`. | |
| D-8 | `sync_lowest_reply`. R0 lacks the replies for `c1` and `c7`. The only other running replica, R2, cannot read the one for `c1` (latent sector error). It has the one for `c7`, but R0 never gets it: there is no `RepairReply` until the end. | |
| D-9 | `sync_reply_write`. From event 1464 to the end the slot of `c1` is faulty while the write of the same reply is still in flight. Then the test delivers the repeated request, and the replica stops with the failed assertion in `read_reply_sync` (`client_replies.zig:176`). `run.sh` expects this exit status (134). | |
| D-10 | `sync_blocks_pending`. The primary counts the acknowledgements of R0 for the ops 44 to 52 (1144-1358), although the blocks of its checkpoint 39 are on its disk only after event 1387. From event 1294 (`CommitExecute`) on R1 treats checkpoint 39 as durable, so until 1387 only R1 has all its blocks. | |
| D-13 | `evict_live_session`, N = 5. The stale primary R2 evicts `c5` with `no_session` (548), and the client accepts it (549), while the session is alive in view 3. | |
| D-14 | `evict_new_release`. The stale primary R2 on the old release evicts the upgraded client with `client_release_too_high` (761), and the client accepts it (770). The other two replicas run its release. | |
| D-15 | `pulse_clock_ahead`. The primary stamps a pulse with a clock that is 40 s ahead and not synchronized (33). After the clock has been corrected, the next requests are still stamped 37 s ahead (132, `fact`). | |
| D-16 | `pulse_keeps_primary`. Without a synchronized clock the primary drops every client request (`OnRequest` with `no_clock`, 424-693), but 7 pulses commit in 60 s (`fact`). There is no `OnAbdicateTimeout`, and the view stays the same. | |
| D-17 | `abdicate_idle`. A request is dropped (30), the clock synchronizes (42), and the healthy and idle primary abdicates (47). | |
| D-18 | `primary_disk_hangs`. All requests wait. For 30 s nothing commits, while the primary keeps its role and does not abdicate. | |
| D-19 | `network_primary_all_send_only`. The primary does not get the requests of `c1`, which waits until the end, and there is no `OnAbdicateTimeout`. | |
| D-20 | `get_view_link_lost`. R0 opens in `recovering_head` (202) without a link to the primary R1 and stays there, although it is connected to R2, which has everything it needs. The primary fails (256), and no view starts until R1 runs again (259) and the link is back. | |
| D-21 | `stale_prepare_heartbeat`, N = 5. The prepare of the stale primary counts 8 times as a heartbeat, and the backups leave the view only after 969 ticks (`fact`; one tick is 10 ms). | |
| D-22 | `upgrade_stale_vote`. R0 stops (324). Its vote still counts, and the primary prepares the upgrade with the votes of R0 and R2 (387). | |
