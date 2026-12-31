# Instrumentation of TigerBeetle for trace validation

This harness patches the real source of TigerBeetle (commit `aea893f0298328321d57015d84717082358c2d2d`), so that the cluster tests of the project write one NDJSON trace per scenario. `Trace.tla` checks every line of it against `base.tla`. The format of a trace and the reason for every trigger point are in `../spec/instrumentation-spec.md`. This file explains how to work with the harness.

If a trace is rejected, start with section 6. If you want to change the spec, read section 9 first.

## 1. Commands

All commands run from `.specular-output/`.

| Purpose | Command | Time (64 cores) |
|---|---|---|
| Everything: patch, build, run all scenarios, collect the traces | `bash harness/run.sh` | 1.5 min: build 50 s, scenarios 45 s. The first build takes longer. |
| Only some scenarios | `bash harness/run.sh '^sync_'` (regular expression for the name of the trace) | |
| Validate all traces, count the covered actions | `python3 harness/coverage.py` | 3 min |
| Validate one trace | `python3 harness/coverage.py --only '^NAME$'`. If it is rejected, the output of TLC is in `harness/work/rejected/NAME.txt`. | up to 3 min |
| Does the trace spec notice wrong values? | `python3 harness/negative.py` (`--only 'OnView'`, `--list`) | 20 min |
| List of all trace points with line numbers | `python3 harness/points.py` | |
| Patch the source tree to edit it, and back | `bash harness/apply.sh`, `bash harness/clean.sh` | |
| Take edits in the source tree over into the harness | `bash harness/save.sh` | |

The tools `run_trace_validation` and `run_trace_validation_parallel` work as well (`work_dir` = `spec/`, `trace_files` = `../traces/NAME.ndjson`). Give them a timeout of 900 seconds: `sync_checkpoint_newer_view` has 6153 events and needs almost 3 minutes with one worker while other traces run. Do not use them for `traces/findings/`: they return the whole counterexample (10 MB for `wal_lost_write`, far more for `recover_old_vote`), and TLC leaves files named `Trace_TTrace_*` in `spec/`.

Settings from the environment: `TIGERBEETLE_SOURCE` (default `/mnt/run/tigerbeetle`), `JOBS`, `LIMIT` (seconds per scenario), `TLA_LIB` (directory of `tla2tools.jar`, default `$SPECULAR_ROOT/lib`).

Rules of the scripts:

- `run.sh` leaves the source tree as it found it: it removes the patch at the end if it was not applied before.
- `apply.sh` and `clean.sh` stop if the tree has changes that are not in the harness. They never overwrite them (`clean.sh --force` does).
- `run.sh` moves a trace to `traces/` only if the scenario ended with the expected status and the trace has its last line. If something fails, look into `harness/work/logs/NAME.log`.
- `run.sh` does not delete the trace of a scenario that you have removed from `scenarios.tsv`. Delete it yourself, otherwise `coverage.py` counts it.

## 2. Files

| File | Contents |
|---|---|
| `src/tla_trace.zig` | the tracer: opens and writes events, takes the snapshots, reads the simulated disk |
| `src/tla_scenarios.zig` | 31 directed scenarios (`test "TLA: ..."`) |
| `src/tla_runner.zig` | test runner that executes the one test whose name it is given |
| `patches/instrumentation.patch`, `patches/BASE` | changes of 11 tracked files, and the commit they were made for |
| `patches/trace-spec.patch` | what Phase 2.5 has changed in `Trace.tla`, `Trace.cfg` and `instrumentation-spec.md` of Phase 2 |
| `scenarios.tsv` | the scenarios: name of the trace, releases, expected exit status, text that the log must contain, name of the test |
| `Cover.tla`, `coverage.py`, `coverage.tsv` | counting of the covered actions; the table is the result of the last run |
| `negative.py`, `points.py` | see section 1 |
| `trace-coverage.md` | the audit: actions, unobservable fields, bug-relevant paths |
| `work/` | binary, logs and temporary files; can be deleted |

Patched files: `build.zig`, `src/unit_tests.zig`, `src/testing/{cluster,storage}.zig` and `src/vsr/{client,client_replies,clock,journal,replica,replica_test,superblock}.zig`. Every hook is behind `if (tla.enabled)`, which is false outside of test builds, and does nothing unless `TLA_TRACE` is set. No hook changes the state of a replica, a client or the storage.

These changes are not hooks:

- `build.zig` has the step `test:tla:build`, and `unit_tests.zig` imports the scenarios.
- `journal.header_ok` and some declarations of `replica_test.zig` (`Cluster`, `releases`, `ProcessSelector`, `TestContext` with `tick`, `TestReplicas`, `TestClients`) are `pub` now.
- `repair_header` has a parameter `tla_caller`, because the event depends on the caller.
- In the simulated disk, `corrupt_sector` was split off, so that the tracer sees the same damage as a read. `tla_read` reads without an effect on the disk. `write_lost` is a new fault, which only a scenario can switch on (section 7).

## 3. How an event is made

`tla.begin(self, "Name", .{ ... })` stands directly before the first line that belongs to the action. It does two things: it writes the event that is still open, together with a snapshot that is taken now, and it opens the new one with its arguments. So the snapshot of an event is the state when the next event of any replica begins, and nothing has to be placed at the end of a handler.

- `begin_at(address, ...)` is for files that do not know the type of the replica (`clock.zig`, `superblock.zig`, `client_replies.zig`): the tracer finds the replica that contains the address.
- `begin_client`, `begin_client_ping_evict`, `begin_crash`, `begin_recover` and `begin_damage` are for clients, and for data files without a process.
- `flush()` writes the open event without opening a new one. It is called wherever memory is freed or the disk changes outside of a handler.
- `amend("Name", .{ ... })` adds arguments that the code computes after the trigger point.
- `sent(...)` records a message where it is handed to the network (`tla_sent` in `replica.zig`).
- `enter`, `raise` and `exit` keep the depth counter for `partial` (section 5).
- `hold` and `release_held` are used in one place, `ClientReplies.write_reply()`: an event that begins inside of it is opened after it.

Everything runs in one thread, so the tracer has no lock, and the order of the lines is the order of the events. `ts` is the time of the machine, while TigerBeetle itself runs on simulated clocks.

A trace is deterministic: the tests use fixed seeds, so the same source gives the same events. Only `ts` differs.

## 4. Trace points

Line numbers after `apply.sh`, printed by `python3 harness/points.py`. The third column is the line of the original source that the point stands in front of.

| Event | Patched tree | Original | Function |
|---|---|---|---|
| `Advertise` | `vsr/replica.zig:3764` | 3592 | `on_ping_timeout` |
| `BlocksWritten` | `vsr/replica.zig:3747` | 3577 | `grid_repair_block_callback` |
| `ClientOnEviction` | `vsr/client.zig:496` | 481 | `on_eviction` |
| `ClientOnReply` | `vsr/client.zig:608` | 579 | `on_reply` |
| `ClientPing` | `vsr/client.zig:516` | 492 | `on_pong_client` |
| `ClientPing` | `vsr/replica.zig:6286` | 6079 | `ignore_ping_client` |
| `ClientPing` | `vsr/replica.zig:6323` | 6111 | `ignore_ping_client` |
| `ClientSend` | `vsr/client.zig:313` | 312 | `register` |
| `ClientSend` | `vsr/client.zig:399` | 397 | `raw_request` |
| `ClockLost` | `vsr/clock.zig:393` | 392 | `tick` |
| `ClockSynced` | `vsr/clock.zig:501` | 499 | `synchronize` |
| `CommitCheckpointData` | `vsr/replica.zig:5378` | 5172 | `commit_checkpoint_superblock` |
| `CommitCheckpointDurable` | `vsr/replica.zig:5204` | 4999 | `commit_checkpoint_durable` |
| `CommitCompact` | `vsr/replica.zig:5190` | 4986 | `commit_compact_callback` |
| `CommitExecute` | `vsr/replica.zig:5123` | 4921 | `commit_execute` |
| `CommitIdle` | `vsr/replica.zig:4744` | 4552 | `commit_dispatch` |
| `CommitStart` | `vsr/replica.zig:4826` | 4630 | `commit_start_pipeline` |
| `CommitStart` | `vsr/replica.zig:4867` | 4670 | `commit_start_journal` |
| `CommitStart` | `vsr/replica.zig:4930` | 4731 | `commit_start_journal_callback` |
| `CorruptPrepare` | `vsr/replica_test.zig:2699` | 2696 | `corrupt` |
| `CorruptReply` | `vsr/replica_test.zig:2710` | 2704 | `corrupt` |
| `Crash` | `testing/cluster.zig:689` | 671 | `replica_crash` |
| `JumpView` | `vsr/replica.zig:11640` | 11229 | `jump_view` |
| `OnAbdicateTimeout` | `vsr/replica.zig:3880` | 3705 | `on_primary_abdicate_timeout` |
| `OnCommit` | `vsr/replica.zig:2555` | 2451 | `on_commit` |
| `OnExitViewQuorum` | `vsr/replica.zig:2710` | 2590 | `on_exit_view` |
| `OnGetView` | `vsr/replica.zig:3188` | 3035 | `on_get_view` |
| `OnHeaders` | `vsr/replica.zig:8291` | 7989 | `repair_header` |
| `OnJoinViewQuorum` | `vsr/replica.zig:2794` | 2670 | `on_join_view` |
| `OnJournalRepairTimeout` | `vsr/replica.zig:3486` | 3321 | `on_headers` |
| `OnJournalRepairTimeout` | `vsr/replica.zig:3980` | 3800 | `on_journal_repair_timeout` |
| `OnJournalRepairTimeout` | `vsr/replica.zig:4751` | 4558 | `commit_dispatch` |
| `OnJournalRepairTimeout` | `vsr/replica.zig:8586` | 8274 | `repair_pipeline_read_callback` |
| `OnPing` | `vsr/replica.zig:1939` | 1873 | `on_ping` |
| `OnPrepare` | `vsr/replica.zig:2190` | 2104 | `on_prepare` |
| `OnPrepareOk` | `vsr/replica.zig:2388` | 2293 | `on_prepare_ok` |
| `OnPulseTimeout` | `vsr/replica.zig:7643` | 7384 | `primary_pipeline_prepare` |
| `OnRepair` | `vsr/replica.zig:2637` | 2521 | `on_repair` |
| `OnRepair` | `vsr/replica.zig:8295` | 7989 | `repair_header` |
| `OnRequest` | `vsr/replica.zig:2051` | 1978 | `on_request` |
| `OnRequest` | `vsr/replica.zig:6570` | 6353 | `ignore_request_message` |
| `OnRequest` | `vsr/replica.zig:6802` | 6584 | `ignore_request_message_duplicate` |
| `OnRequest` | `vsr/replica.zig:6898` | 6679 | `ignore_request_message_duplicate` |
| `OnRequest` | `vsr/replica.zig:6938` | 6701 | `on_request_repeat_reply` |
| `OnRequest` | `vsr/replica.zig:7008` | 6761 | `on_request_repeat_reply_callback` |
| `OnRequest` | `vsr/replica.zig:7645` | 7384 | `primary_pipeline_prepare` |
| `OnView` | `vsr/replica.zig:2944` | 2811 | `on_view` |
| `OpenGrid` | `vsr/replica.zig:1088` | 1035 | `state_machine_open_callback` |
| `PipelineRead` | `vsr/replica.zig:8577` | 8266 | `repair_pipeline_read_callback` |
| `PrepareUpgrade` | `vsr/replica.zig:7644` | 7384 | `primary_pipeline_prepare` |
| `PrimaryStartView` | `vsr/replica.zig:10314` | 9915 | `primary_start_view_as_the_new_primary` |
| `PulseDropped` | `vsr/replica.zig:4167` | 3982 | `on_pulse_timeout` |
| `ReadPrepareFails` | `vsr/journal.zig:924` | 922 | `read_prepare_with_op_and_checksum_callback` |
| `ReadReplyFails` | `vsr/replica.zig:3436` | 3281 | `on_get_reply_read_callback` |
| `ReadReplyFails` | `vsr/replica.zig:6988` | 6745 | `on_request_repeat_reply_callback` |
| `Recover` | `testing/cluster.zig:623` | 611 | `tick_reformat` |
| `RecoverFix` | `vsr/journal.zig:1677` | 1659 | `recover_fix_callback` |
| `RepairFromPipeline` | `vsr/replica.zig:8751` | 8436 | `repair_prepare` |
| `RepairReply` | `vsr/replica.zig:2489` | 2389 | `on_reply` |
| `RepairTable` | `vsr/replica.zig:11317` | 10908 | `sync_reclaim_tables` |
| `ReplyWriteDone` | `vsr/client_replies.zig:440` | 437 | `write_reply_callback` |
| `ResendJoinView` | `vsr/replica.zig:3946` | 3770 | `on_join_view_message_timeout` |
| `ResendPrepareOk` | `vsr/replica.zig:2627` | 2513 | `on_repair` |
| `Restart` | `vsr/journal.zig:1251` | 1242 | `recover_slots` |
| `SendCommit` | `vsr/replica.zig:11858` | 11446 | `send_commit` |
| `SendExitView` | `vsr/replica.zig:9145` | 8828 | `send_exit_view` |
| `SuperblockDone` | `vsr/superblock.zig:1314` | 1312 | `read_header_callback` |
| `SuperblockDone` | `vsr/superblock.zig:1315` | 1312 | `read_header_callback` |
| `SyncCancelDone` | `vsr/replica.zig:10898` | 10495 | `sync_cancel_grid_callback` |
| `SyncTablesDone` | `vsr/replica.zig:11281` | 10874 | `sync_enqueue_tables` |
| `WriteHeaderDone` | `vsr/journal.zig:1941` | 1913 | `write_prepare_on_write_header` |
| `WritePrepareDone` | `vsr/journal.zig:1883` | 1859 | `write_prepare_header` |
| (add arguments to the open event) | `vsr/replica.zig:7756` | 7469 | `primary_pipeline_prepare` |
| (add arguments to the open event) | `vsr/replica.zig:7757` | 7469 | `primary_pipeline_prepare` |
| (add arguments to the open event) | `vsr/replica.zig:7758` | 7469 | `primary_pipeline_prepare` |
| (end of the file) | `testing/cluster.zig:480` | 470 | `deinit` |
| (hold events back) | `vsr/client_replies.zig:362` | 361 | `write_reply` |
| (message sent) | `vsr/replica.zig:9455` | 9137 | `send_message_to_client_base` |
| (message sent) | `vsr/replica.zig:9821` | 9425 | `send_message_to_replica_base` |
| (message sent) | `vsr/replica.zig:9831` | 9433 | `send_message_to_replica_base` |
| (new file) | `testing/cluster.zig:447` | 445 | `init` |
| (open the events held back) | `vsr/client_replies.zig:363` | 361 | `write_reply` |
| (partial: one level deeper) | `vsr/replica.zig:2197` | 2104 | `on_prepare` |
| (partial: one level deeper) | `vsr/replica.zig:2638` | 2521 | `on_repair` |
| (partial: one level deeper) | `vsr/replica.zig:2797` | 2670 | `on_join_view` |
| (partial: one level deeper) | `vsr/replica.zig:2957` | 2811 | `on_view` |
| (partial: one level deeper) | `vsr/replica.zig:3065` | 2914 | `on_view_set_journal` |
| (partial: one level deeper) | `vsr/replica.zig:3981` | 3800 | `on_journal_repair_timeout` |
| (partial: one level deeper) | `vsr/replica.zig:7899` | 7605 | `repair` |
| (partial: one level deeper) | `vsr/replica.zig:8292` | 7989 | `repair_header` |
| (partial: one level deeper) | `vsr/replica.zig:8296` | 7989 | `repair_header` |
| (partial: one level deeper) | `vsr/replica.zig:10899` | 10495 | `sync_cancel_grid_callback` |
| (partial: remember the depth) | `vsr/replica.zig:2104` | 2022 | `on_prepare` |
| (partial: remember the depth) | `vsr/replica.zig:2569` | 2459 | `on_repair` |
| (partial: remember the depth) | `vsr/replica.zig:2731` | 2610 | `on_join_view` |
| (partial: remember the depth) | `vsr/replica.zig:2891` | 2761 | `on_view` |
| (partial: remember the depth) | `vsr/replica.zig:3063` | 2914 | `on_view_set_journal` |
| (partial: remember the depth) | `vsr/replica.zig:3470` | 3311 | `on_headers` |
| (partial: remember the depth) | `vsr/replica.zig:3977` | 3800 | `on_journal_repair_timeout` |
| (partial: remember the depth) | `vsr/replica.zig:7897` | 7605 | `repair` |
| (partial: remember the depth) | `vsr/replica.zig:10895` | 10495 | `sync_cancel_grid_callback` |
| (the write is lost) | `testing/storage.zig:667` | 625 | `write_sectors_finish` |
| (write the open event now) | `testing/cluster.zig:545` | 534 | `tick` |
| (write the open event now) | `testing/cluster.zig:682` | 668 | `replica_crash` |
| (write the open event now) | `testing/storage.zig:663` | 625 | `write_sectors_finish` |
| (write the open event now) | `vsr/replica.zig:4171` | 3982 | `on_pulse_timeout` |
| (write the open event now) | `vsr/replica_test.zig:2684` | 2683 | `corrupt` |

## 5. What a snapshot contains, and where it is not complete

The normal level is **full**: every variable of `base.tla` that has a counterpart in the code, for the replica of the event (`write` in `snapshot_replica`). `instrumentation-spec.md`, section 1.4, has the table of the fields. The exceptions:

| Snapshot | Contents | Why |
|---|---|---|
| `Crash`, `Recover`, damage to a stopped replica (`status` = `down`) | superblock and disk, read from the data file | There is no process. |
| The replica stops for an upgrade (`status` = `down`) | the same | `replica_upgrades` is set, the storage has been reset, and the old process only waits to be closed. |
| While the log is being recovered: `Restart`, `RecoverFix` with `status` = `recovering` | journal, views, superblock, disk | `Replica.open` has not computed the rest yet. |
| `partial` = true | full, but `Trace.tla` allows two differences | see below |
| Events of a client | view, session, request number, status | A client has no more state in the model. |
| `disk.tables_missing` | left out while a state sync runs, while the state machine is closed, and if `status` is `down` | The manifest names the tables, and it is not in the memory then. |
| `sync_tables_missing` | the same; also left out if `sync_tables` is empty | Without a range there is nothing to count. |

**`partial`** means that the snapshot was taken while the handler of the event was still running, because another event began inside of it. The model has done two things then that `repair()` does at the end of the handler:

- It has removed dirty slots (`NotRemovedYet` in `Trace.tla`, for example `sync_blocks_pending`, events 1306 and 1307).
- A new primary has made its log durable: `view_headers` and the superblock write (`ViewUpdateMatches`, for example `view_change_missing_headers`, event 583).

Only these values may differ, and only as long as they are the same as in the last snapshot of the replica. The next event of the same handler compares them. `points.py` lists the functions that raise `partial`. Do not add others: the flag weakens the comparison.

**Idle events.** Six timer events (`events_idle` in `tla_trace.zig`) are written once and then not again until something changes. The log of a scenario says how many were left out.

**Facts from the environment.** Three pieces of information cannot come from a replica:

- `WritePrepareDone.lost`: the simulated disk acknowledges the write and drops its data (`Storage.write_lost`).
- `CorruptPrepare`, `CorruptReply`: the test damages a sector (`TestReplicas.corrupt`).
- `Crash`: `storage.reset()` decides which of the writes in flight are torn or lost, and the snapshot is taken after that.

## 6. How to change it

Edit cycle:

```bash
bash harness/apply.sh                 # patch the source tree
# edit the files in /mnt/run/tigerbeetle
bash harness/save.sh                  # take the edits over into harness/src and harness/patches
bash harness/run.sh '^NAME$'          # build and record
python3 harness/coverage.py --only '^NAME$'
bash harness/clean.sh                 # leave the source tree clean
```

`run.sh` accepts a patched tree and leaves it patched.

**A trace is rejected.** `coverage.py` prints the number of the event, and the output of TLC is in `harness/work/rejected/`. Event n is line n + 1 of the trace, because the first line is the config. In the last state of TLC, `l` is the number of the next event:

- "Temporal property TraceMatched was violated": no action explains event `l`. Compare its `state` and `sent` with the state before it in the output of TLC. Look first at the code between this trigger point and the next one.
- "Invariant ... is violated": the step of event `l - 1` has done it.

**Add a field to the snapshot of a replica.** In `tla_trace.zig`, add `out.field("name", self.some_field)` to the function of its group: `write_journal`, `write_journal_writes`, `write_commit`, `write_pipeline`, `write_clients`, `write_sync`, `write_upgrade` or `write_disk`. Encode it as in `instrumentation-spec.md` 1.3 (`prepare(header)`, `time(ns)`, `release(...)`, `client(id)`). TLC has 32-bit integers, so do not write checksums, ids or raw timestamps. Then compare the field in `StateMatches` in `Trace.tla`, for the statuses in which it exists. If nothing compares it, remove it.

**Add an argument to an event.** Add it to the tuple of the `tla.begin` call, and use `ev.msg.NAME` in the wrapper `TraceNAME` in `Trace.tla`. If the code computes the value only after the trigger point, use `tla.amend`.

**Add an event.** Put `if (tla.enabled) tla.begin(self, "Name", .{ ... });` directly before the first line that changes the state for this action, after the checks that ignore a message. Then add a wrapper to `Trace.tla`, and add it to `TraceReplicaStep`:

```tla
TraceName(r) == IsNodeEvent("Name", r) /\ Name(r, ...) /\ Done(r)
```

`Done` compares the snapshot and the messages. If the action is new in `base.tla`, add its name to `ACTIONS` or `EXCLUDED` in `coverage.py`. The script warns if the two lists differ from `Next`.

**Move a trace point.** Move the `tla.begin` call. What stands between the old and the new place then belongs to the other event. If a trace is rejected because a change shows one event too early or too late, the trace point is wrong, not the model.

**Record another type of message.** Add a case to `tla_sent` in `replica.zig`, and the command to `SentMatches` and `IsSent` in `Trace.tla`.

**Add a scenario.** Write a `test "TLA: ..."` in `tla_scenarios.zig`, or take a test `Cluster: ...` that exists, and add a line to `scenarios.tsv`. Control only the environment (crashes, disk, network, clocks, clients), never the state of a replica, and let the test itself check that it has reached the situation. `instrumentation-spec.md` 3.8 lists what the model does not have. Two properties of the test framework matter:

- Its `JournalChecker` compares clean slots with the disk at random moments (1 of 100 ticks). After `write_lost`, the replica has to crash right after the acknowledgement, otherwise the test panics.
- A write that is in flight at a crash never reaches the simulated disk completely. It is torn or lost.

## 7. Scenarios

`scenarios.tsv` has 78 scenarios. 47 are tests of TigerBeetle itself (`replica_test.zig`), unchanged, and 31 are the directed ones in `src/tla_scenarios.zig`. Three tests create two clusters one after the other, so there are 81 traces, and 2 more in `findings/`.

What the directed scenarios inject, always through the simulated environment:

| Fault | How | Traces |
|---|---|---|
| Crash at a chosen moment, slow disk | `delay()` holds writes back, then `stop()` | `wal_*` without `wal_old_view`, `view_change_outdated_*`, `view_change_not_durable`, `sync_blocks_pending`, `sync_reply_write` |
| Torn write | `storage.options.crash_fault_probability` during the crash | `wal_torn_*` |
| Acknowledged write whose data is lost | `Storage.write_lost` | `wal_lost_write`, `wal_older_op`, `wal_past_checkpoint` |
| Latent sector error | `TestReplicas.corrupt` | `reply_unreadable`, `sync_lowest_reply`, `get_view_link_lost` |
| Data file lost, `tigerbeetle recover` | `TestReplicas.open_reformat()` | `recover_old_vote` |
| Hanging disk | `hang()` | `primary_disk_hangs` |
| Lost messages by type, direction and link | `drop`, `drop_all`, `pass` | 19 of the 31 |
| Clocks | a request before the first agreement of the clocks; an OS clock that is 40 s ahead; pongs that do not arrive | `abdicate_idle`; `pulse_clock_ahead`; `pulse_keeps_primary` |
| Second release | `TestReplicas.open_upgrade()`, a client with the new release | `upgrade_stale_vote`, `evict_new_release` |

`trace-coverage.md`, "Bug-Relevant Paths", says which trace belongs to which row of the ledger.

Special cases:

- **Findings.** `recover_old_vote` and `wal_lost_write` run into a violation of `CommittedOpSurvives`. The trace in `traces/` ends right before the votes arrive that decide, and it is accepted. The one in `traces/findings/` goes on to the end of the test. TLC has to report exactly this violation, and `coverage.py` checks that it does.
- **Expected panic.** `sync_reply_write` finishes its trace and then lets the next message arrive. TigerBeetle stops with a failed assertion in `read_reply_sync` (`client_replies.zig:176`), exit status 134. This is the finding of row D-9. If the assertion does not fail, the scenario counts as failed.
- **Measured facts.** Lines `fact: ...` in `harness/work/logs/NAME.log` have numbers that no event shows, for example how many ticks a replica was stuck. They are not part of the trace.

14 tests `Cluster: ...` are not used, because the model does not have their situation:

| Reason | Tests |
|---|---|
| One replica only (`base.tla` has an ASSUME against it) | smoke; WAL prepare corruption (R=1); WAL header corruption (R=1); WAL torn prepare, standby (R=1 S=1); upgrade: R=1; client: empty register body |
| Damaged sector of the header ring | recovering head: idle cluster |
| Damaged blocks of the checkpoint | grid corruption (disjoint); background scrubber, fully corrupt grid |
| A damaged sector becomes readable again without a write | view_change: JV header doesn't match current header in journal |
| The test assigns `commit_stage` | lagging replica repairs WAL using View from potential primary; broken hash chain within the same view; backups prepare past prepare_max |
| Eviction for a reason that is not modelled | eviction: client_release_too_low |

## 8. Checks

Results for the delivered state. Repeat them after a change of the trace spec or of the tracer. Phase 3 has repeated the last three on the corrected specification, with the same results.

| Check | Result |
|---|---|
| `bash harness/run.sh` | 78 scenarios recorded, 0 failed, 1 min 40 s. The source tree is clean afterwards. |
| The same scenarios recorded again | The same traces, except for `ts`. |
| `python3 harness/coverage.py` | 81 traces accepted, 51 of 51 actions covered. The 2 findings violate `CommittedOpSurvives` at the events of section 9. 3 min. |
| `run_trace_validation_parallel` | 81 passed, 0 failed. |
| `python3 harness/negative.py` | 481 fields and events, 692 kinds of changes, 1258 runs: 683 changes are rejected, 9 never, each for a known reason. 19 min. |

`negative.py` changes one value of a real trace at a time, or leaves one event out, and TLC has to reject the trace exactly there. It covers every field and every type of event that occurs in the traces. The changes that nothing can reject are listed with the reason in `EXPECTED` in the script. If you add a field or an event, run it with `--only`. A line "NEVER REJECTED" without "as expected" means that the trace spec does not compare the value, or that it matters only in a rare situation: two of the 683 changes were rejected only at the 59th and the 60th place. To tell these cases apart, repeat with `--tries 300`.

## 9. Notes for Phase 3

**Where the code and `base.tla` differ.** Validating the first traces showed 11 points. Phase 3 has moved six of them into `base.tla`; `Trace.tla` bridges the other five exactly, and no comparison was loosened. `instrumentation-spec.md`, section 3.11, has both lists with the line of the code and the operator, and `../spec/changelog.md` the changes. `patches/trace-spec.patch` shows what Phase 2.5 has changed in the files of Phase 2.

**Invariants on real executions.** `Trace.cfg` checks 11 invariants. The other ones of `base.tla` were evaluated once on every trace. Some of them are violated by the real code, which confirms rows of the ledger, so do not add them to `Trace.cfg`: a violation would stop TLC in the middle of a trace that the model explains.

| Invariant | On the traces | Row |
|---|---|---|
| The 11 in `Trace.cfg` | Hold in all 81 traces. `CommittedOpSurvives` is violated in `findings/wal_lost_write` (event 307) and `findings/recover_old_vote` (event 2736), both times by `OnJoinViewQuorum`. | D-1, D-5 |
| `FaultySlotSticky`, `NackSound` | Violated in `wal_lost_write` at 270 (`Restart`) and 300 (`OnExitViewQuorum`). | D-1 |
| `CheckpointContentDurable` | Violated in `sync_reply_lost` at 1986 (replies) and in `sync_blocks_pending` from 1294 to 1386 (blocks). In both cases a replica treats checkpoint 39 as durable, although only one replica has all its parts. | D-7, D-10 |
| `EvictionSound` | Violated in `evict_live_session` at 549 and `evict_new_release` at 770, both `ClientOnEviction`. | D-13, D-14 |
| `ReplyViewCovers` | Violated in `evict_live_session` at 538 (`ClientOnReply`), and in both findings after the committed op is gone. | D-13 |
| `OneJoinViewPerView`, `DurableCheckpointObtainable`, `LatestReplyObtainable`, `AtMostOnce`, `UpgradeQuorumCurrent` | Hold everywhere. | |
| `PulseTimestampBounded`, `ReplyWriteConsistent` | Cannot be checked on a trace: the clock is an input of the trace, and the failed read of D-9 comes after its end (panic). | D-15, D-9 |

`CheckpointContentDurable` also reports one thing that is no finding: the injected sector error in `sync_lowest_reply` (1861). It no longer requires a stored reply if the reply has no body. Such a reply is never stored, and the delivered version reported `sync_blocks_pending` from 732 and `recovery_reformat-2` from 1501 on because of it. To evaluate the invariant on a trace, `HasBody` has to be replaced by an operator that looks up the reply in the whole trace: `TraceHasBody` knows only the snapshot of the current event.

**Limits.**

- Replicas, clients, journal, superblock, grid, state sync, upgrades and `recover` are the real code. The network, the disk and the clock of the operating system are those of the project's test framework.
- A trace shows that a stall is reached and lasts for the time of the test, not that it lasts forever.
- Not every branch of `base.tla` occurs in a trace. These do not: a vote with headers that the replica only has in its old `view_headers` (`FromView` in `JoinViewHeaders`); a syncing replica that skips the view in which it would be the primary (`TransitionToViewChange`); votes of all replicas that still leave an op unknown (`complete_invalid`); a write in flight that survives a crash; a lost header write (`LoseHeaderWrite`) or a damaged header sector. Messages that the code ignores have no event either.
