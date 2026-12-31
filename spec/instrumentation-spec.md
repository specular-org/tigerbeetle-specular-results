# Instrumentation Spec: TigerBeetle VSR

This document maps every action of `base.tla` to a trigger point in the source code and defines the trace that `Trace.tla` reads.

- Source: TigerBeetle, commit `aea893f02983`. Paths are relative to `src/vsr/`. A line number without a file name belongs to `replica.zig`.
- Environment: the deterministic test cluster in `src/testing/cluster.zig`. All replicas, clients, disks and the network run in one process and one thread, so the events have one global order (Category A).
- Usage: `JSON=<trace file> tlc -config Trace.cfg Trace.tla`
- Line numbers are those of the unmodified source. The harness that implements this document is in `../harness/`; its `INSTRUMENTATION.md` lists every trigger point with the line after the patch.
- Phase 2.5 has built the harness and corrected this document where the code showed something else. Section 3.11 lists the points where code and model differed, and what Phase 3 has done about them. `../harness/patches/trace-spec.patch` has the changes of Phase 2.5 to the files of Phase 2, `changelog.md` those of Phase 3.

---

## Section 1: Trace Event Schema

### 1.1 Lines of a trace

One JSON object per line. The first line has the tag `config`, then every line is one event with the tag `trace`, and the last line has the tag `end`. A file without the last line is not complete: the process that recorded it was killed. `Trace.tla` ignores the last line, `harness/coverage.py` checks it.

```json
{"tag":"config","config":{"replica_count":3,"clients":["c1","c2"],"journal_slot_count":32,"headers_per_sector":16,"journal_iops_write_max":2,"lsm_compaction_ops":4,"pipeline_prepare_queue_max":4,"pipeline_cache_capacity":8,"clients_max":7,"releases":1}}
{"tag":"trace","ts":"1766443222000000000","event":{"name":"OnPrepareOk","nid":1,"msg":{"from":2,"op":5,"view":1},"state":{"status":"normal", "...":"see 1.4"},"sent":["see 1.7"]}}
{"tag":"end","events":1}
```

(The second line only shows the format, it is not a recorded event.)

| Key | Meaning |
|---|---|
| `event.name` | Name of the action in `base.tla`. Every action has exactly one event name, and both are always identical. (The only exception is `OnPulseTimeout`, whose second outcome has the name `PulseDropped`, see 2.1.) |
| `event.nid` | Index of the replica (0, 1, ...). Missing in events of a client, except `ClientPing`, which names both. |
| `event.client` | Name of the client, only in events of a client. |
| `event.msg` | The arguments of the action (Section 2). Missing if the action has none. |
| `event.state` | Snapshot of the replica (1.4) or of the client (1.5) after the step. |
| `event.sent` | The messages that were handed to the network since the previous line (1.7). Missing if there are none. |
| `ts` | Time of the machine at the trigger point, in nanoseconds. For people: the order of the events is the order of the lines, and the trace spec does not read it. |
| `events` | In the last line: the number of lines with the tag `trace`. |

One file holds one cluster. A test that creates a second cluster gets a second file (`<name>-2.ndjson`). `traces/findings/` contains executions that violate an invariant of `Trace.cfg`: the file of the same name in `traces/` ends right before the step in question and is accepted, the one in `findings/` has the whole run.

Constants in the `config` line. A missing key has the value of the test configuration (`config.zig:235` `test_min`).

| Key | Source | Default |
|---|---|---|
| `replica_count` | `cluster.options.replica_count` | 3 |
| `clients` | names of all clients that send at least one request, including the client of a reformat (3.5) | `["c1"]` |
| `journal_slot_count`, `journal_iops_write_max`, `lsm_compaction_ops`, `pipeline_prepare_queue_max`, `clients_max` | `constants.zig`, same names | 32, 2, 4, 4, 7 |
| `headers_per_sector` | `journal.zig` `headers_per_sector` | 16 |
| `pipeline_cache_capacity` | `pipeline_prepare_queue_max` + `cluster.replica_pipeline_requests_limit` (testing/cluster.zig:245). It is smaller than 8 if the test has fewer than 7 clients. | 8 |
| `releases` | 1, or 2 if a second release is installed during the trace | 1 |

### 1.2 Trigger point and snapshot

**An event is opened at its trigger point and written when the next event of any replica or client begins.** The tracer keeps one pending event for the whole process:

```
begin(name, owner, msg):   flush();  pending = { name, owner, msg, evaluated now }
flush():                   if pending: write it with a snapshot of its owner, taken now;  pending = none
```

"Before line N" in Section 2 means: `begin` stands directly before this line, so that `msg` sees the state before the step. Nothing has to be placed at the end of a handler.

The reason is that handlers are nested. A prepare that is written to the journal can commit an older one in the same call stack, and a replica's own vote or acknowledgement comes back at once through the loopback queue. An action of `base.tla` covers exactly the code from its trigger point to the next one.

What follows from this rule:

- Emit an event only if the handler gets past the checks that ignore a message. An ignored message is no step. The exceptions are listed in 2.10.
- `begin` stands before the first change that belongs to the event. A change before it would be attributed to the previous event.
- Call `flush` before memory is freed: before a replica is closed (`testing/cluster.zig:671`), before a client is closed (`testing/cluster.zig:534`), and at the end of the test.
- The snapshot contains the disk, so call `flush` also before the disk changes outside of a handler: when a write completes (`testing/storage.zig:625` `write_sectors_finish`; the change belongs to the event that the callback opens), before a crash decides about the writes in flight (`testing/cluster.zig:668`), and before a test damages a sector (`replica_test.zig:2683`).
- Arguments that the code computes after the trigger point are added to the open event. This is the case only for the field `prepare` of a new prepare (2.1).
- Some timers repeat an event although nothing has changed. The tracer leaves out an `OnJournalRepairTimeout`, `SendCommit`, `OnAbdicateTimeout`, `SendExitView`, `ResendJoinView` or `Advertise` if the same event (name, `msg`, `sent`) has left the same snapshot of this replica unchanged since the last change. The first one is always in the trace.

**`partial`.** Some handlers end with `repair()` (7604). It removes dirty slots outside of the repaired range (8317). For a new primary it also replaces `view_headers` and queues the write of the superblock (7793-7798), but it enters the commit loop before that (7751). If another event begins inside such a handler, the snapshot may lack these changes, although the model has made them. For this the tracer keeps a depth counter for every replica. The snapshot contains `"partial": true` if the counter of its replica is above 0 at the moment of the `flush`. The trace spec then allows two differences, each of them only as long as the values are the same as in the last snapshot of the replica:

- dirty slots outside of the repaired range that the model has removed already (`NotRemovedYet`);
- `view_headers` together with `superblock_writes` of a new primary (`ViewUpdateMatches`).

All other fields are compared, and the next event of the handler compares these too.

The following functions store the counter at their entry and restore it when they return (`defer`). They raise it by one at this point:

| Function | Raised |
|---|---|
| `on_prepare` (2017), `on_join_view` (2608), `on_view` (2759), `on_journal_repair_timeout` (3795), `sync_cancel_grid_callback` (10484) | directly after their `begin` |
| `on_headers` (3300), `on_repair` (2455) | directly after the `begin` that they or `repair_header` (7859) execute, see 2.4 |
| `on_view_set_journal` (2913), `repair` (7604) | at their entry, because they have no `begin` of their own |

Do not raise it anywhere else, because it weakens the validation.

### 1.3 Encodings

| Value | JSON |
|---|---|
| Prepare or prepare header | `[op, view]`. The view is the one in the header, in which the op was prepared. |
| Reserved header (`operation == .reserved`) | `[slot, -1]` |
| Header or prepare that `header_ok` (`journal.zig:2484`) refuses | `[slot, -2]` |
| Blank header in a vote (`vsr.zig:1376` `jv_blank`) | `[op, -1]` |
| `null`, "none", empty | `[]`, never `null` |
| Slot of the journal | index from 0. Arrays "per slot" have one element for each slot, in order. |
| Set (dirty slots, writes, acks, ...) | array in any order, without repetitions |
| Client | its name from `config.clients`, never the 128-bit id |
| Release | 1 = release of the formatted cluster, 2 = the newer one, 0 = none |
| Checkpoint | `[op, view]` of `checkpoint.header`; the root checkpoint is `[0, 0]` |
| Timestamp of a prepare, reading of a clock | 1000 for every whole millisecond plus the remaining nanoseconds. The simulated clocks run in whole milliseconds, and the code only adds single nanoseconds (one per event of a batch), so this keeps the order and every "+ 1". |
| Vote | `{"from", "op", "log_view", "checkpoint_op", "commit_min", "headers": [...], "nack": [...], "present": [...]}` with the header fields of the same names and two bitsets as arrays of booleans. Element i belongs to header i of the body. |
| View message | `{"from", "view", "op", "commit_max", "checkpoint", "release", "headers"}`; `checkpoint` and `release` = header and release of `view_message_checkpoint` (12119), `headers` = `view_message_headers` (12132) |

Do not write checksums or 128-bit ids: TLC integers have 32 bits.

### 1.4 State of a replica

`m` stands for `rep[r]`, `d` for `disk[r]`. The last column says when the trace spec compares the field:
"always" = in every event of a replica; "up" = the status is not `down`; "running" = the status is neither `down` nor `recovering`.

| JSON field | Implementation | TLA+ | Compared |
|---|---|---|---|
| `status` | `@tagName(status)`; `"down"` in `Crash`, in `Recover`, before the restart of an upgrade (3.4), and if a sector of a stopped replica is damaged | `m.status` | always |
| `partial` | depth counter, see 1.2 | (allows the differences described there) | - |
| `clock_synchronized` | `clock.epoch.synchronized != null` | `env.synced[r]` | running |
| `view`, `log_view` | `view`, `log_view` | `m.view`, `m.logView` | up |
| `op`, `commit_min`, `commit_max` | same names | `m.op`, `m.commitMin`, `m.commitMax` | running |
| `headers` | `journal.headers[slot]`, per slot | `m.hdr` | up |
| `headers_redundant` | `journal.headers_redundant[slot]`, per slot | `m.red` | up |
| `dirty`, `faulty` | slots with `journal.dirty.bit(slot)`, `journal.faulty.bit(slot)` | `m.dirty`, `m.faulty` | up; `partial`: see 1.2 |
| `inhabited` | per slot: 0 if not `journal.prepare_inhabited[slot]`; 1 if `journal.prepare_checksums[slot]` is the checksum of `journal.headers[slot]`; 2 otherwise | `m.inh` | up |
| `prepare_writes` | prepares of the entries of `journal.writes` with `range.ring == .prepares` | `m.pw` | running |
| `header_writes` | the same with `range.ring == .headers`, also those that wait for the sector | `m.hq` | running |
| `commit_stage` | `@tagName(commit_stage)` | `m.cs` | running |
| `commit_prepare` | header of `commit_prepare`, `[]` if null | `m.cop` | running |
| `join_view_quorum` | same name | `m.jvq` | running |
| `own_join_view` | the vote in `join_view_from_all_replicas[replica]`, or `[]` | `m.own` | running |
| `view_headers` | `{"command": "join_view" or "view", "headers": [...]}` from `view_headers.command` and `view_headers.array`, highest op first | `m.vh` | running; `partial`: see 1.2 |
| `pipeline` | prepares in `pipeline.queue.prepare_queue` or, for a cache, the non-null entries of `pipeline.cache.prepares`. The request queue is not part of the model. | `m.pipe` | running |
| `acks` | `[replica, op, view]` for every bit in `ok_from_all_replicas` of every prepare in the queue; `[]` for a cache | `m.oks` | running |
| `primary_abdicating` | same name | `m.abdicating` | running |
| `primary_abdicate_ticking` | `primary_abdicate_timeout.ticking` | `m.abdTimer` | running |
| `prepare_timestamp` | the larger one of `state_machine.prepare_timestamp` and `state_machine.commit_timestamp` | `m.pts` | running |
| `client_sessions` | for every present entry: `{"client", "session", "header", "slot", "body"}`; `header` = `[op, view]` of the reply, `slot` = index in `entries` + 1, `body` = `entry.header.size > @sizeOf(Header)` | `m.sess`; `body`: see 3.7 | running. Before `OpenGrid` there is either nothing or what `OpenGrid` will bring |
| `replies_faulty` | clients whose slot is set in `client_replies.faulty` | `m.replyFaulty` | like `client_sessions` |
| `reply_writes` | `{"client", "header", "trigger"}` for every entry of `client_replies.writes`; `trigger` = `"commit"` or `"repair"`. First the writes that are running, then those in `write_queue` in its order. (`writes` contains both, `write_queue` points into it.) | `m.replyWr` | running |
| `state_machine_opened` | same name | `m.opened` | running |
| `syncing` | `@tagName(syncing)` | `m.syncing` | running |
| `sync_view` | the message `sync_view`, or `[]` | `m.syncMsg` | running |
| `sync_checkpoint` | checkpoint of the message `sync_view`; in the stage `updating_checkpoint` the one in `syncing`; otherwise `[]` | `m.syncMsg.ckpt` | running |
| `sync_tables` | `[min, max]` of `sync_tables_op_range`, or `[]` | `m.tables` | running |
| `sync_tables_missing` | like `disk.tables_missing`, for the range in `sync_tables`. The two ranges differ after a second state sync, because the replica first completes the one of the first sync (10880-10891). Missing if there is no range, or if `disk.tables_missing` is missing. | `d.tmiss` in the range `m.tables` | if present |
| `release` | `release` | `m.rel` | running |
| `upgrade_release` | `upgrade_release`, 0 if null | `m.upgrade` | running |
| `upgrade_targets` | `{"replica", "checkpoint", "view", "release"}` for every entry that is not null; `release` = highest one in the list, or the own release if the list is empty | `m.targets` | running, only with `releases` = 2 |
| `superblock` | from `superblock.working`: `view`, `log_view`, `commit_max`, `sync_op_min`, `sync_op_max` of `vsr_state`; `headers` = `view_headers()`; `checkpoint` and `release` = `header` and `release` of `vsr_state.checkpoint`. Without a replica in the memory it is the superblock that `Quorums.working` (`superblock_quorums.zig`) chooses from the four copies on the disk. | `d.sb` | always |
| `superblock_writes` | `superblock.queue_head` and `queue_tail`, in this order: the fields of `superblock` that the write will install, and `kind` = `"view"` for the caller `.view_change`, `"ckpt"` for `.checkpoint` | `m.sbq` | running; `partial`: see 1.2 |
| `disk` | what a read of the data file would return now, see below | `d` | always |

Fields of `disk`. The tracer reads the sectors from the simulated disk, with their faults, and applies the checks that the code applies when it reads them.

| JSON field | Implementation | TLA+ | Compared |
|---|---|---|---|
| `headers` | ring of the redundant headers, per slot, through `header_ok` | `d.hdrs` | always |
| `prepares` | ring of the prepares, per slot: header, body and padding are checked like in `recover_prepare_callback` | `d.prep` | always |
| `replies` | `{"client", "slot", "header"}` for every slot of the client replies with a valid reply | `d.reply` | always |
| `checkpoint_blocks` | whether all blocks are there that the checkpoint of the superblock consists of: free set, client sessions, manifest. Every block is checked like in `read_block_validate` (`grid.zig:1420`). | `d.blocksOk` | always; `true` needs `d.blocksOk` only if the state machine is open and no sync is running |
| `checkpoint_sessions` | the client sessions in these blocks, with the same fields as `client_sessions` except `body`; `[]` if `checkpoint_blocks` is false | `d.sb.sess` | if `checkpoint_blocks` |
| `tables_missing` | number of tables in the range `sync_op_min`..`sync_op_max` of the superblock (by `snapshot_min`, as in 10826) that are not complete on the disk. Only present if the manifest is in the memory: `state_machine_opened` and `syncing` = `idle`. | `d.tmiss` in this range | if present: both are 0 / empty, or both are not |

### 1.5 State of a client (`client.zig`)

| JSON field | Implementation | TLA+ |
|---|---|---|
| `view` | `view` | `cli[c].view` |
| `session` | `session` | `cli[c].ses` |
| `request` | `request_number` - 1, but not below 0 | `cli[c].req` |
| `status` | `"evicted"` if `evicted`, else `"waiting"` if `request_inflight != null`, else `"idle"` | `cli[c].st` |

### 1.6 Message fields

| JSON field | Implementation | TLA+ |
|---|---|---|
| `from` | `header.replica` of the message | `from` |
| `op`, `view` | of the prepare that the event is about. In `OnCommit`, `OnView`, `SendExitView`, `JumpView`, `OnPing` and the client events `view` is the view in the header of the message. | `h` or `view` |
| `parent_view` | view of the prepare whose checksum is `header.parent`, see 3.6 | `cat[h].pv` |
| `commit` | `header.commit` | `cat[h].commit`, `commit` |
| `timestamp` | `header.timestamp` of a prepare | `cat[h].ts` |
| `client`, `request`, `session`, `release` | fields of the request header (`release` of `OnView`: see below) | `client`, `req`, `ses`, `rel` |
| `operation` | `"register"` for `.register`, `"request"` for all others, also `.noop` | `kind` |
| `commit_max`, `checkpoint`, `release`, `headers` | of a view message, see 1.3 | `cmax`, `ckpt`, `rel`, `hs` |
| `reason` | of an eviction: `"evict_no_session"` = `.no_session`, `"evict_session"` = `.session_too_low`, `"evict_release"` = `.client_release_too_high` | `reason` |

### 1.7 Messages that are sent (`sent`)

Recorded in `send_message_to_replica_base` (9197, before 9433) and `send_message_to_client_base` (9059, before 9137), where the message goes to the message bus, so after `view_durable_updating` has let it pass. The same message to several replicas is recorded once. Two messages of a replica to itself are recorded where they are put into the loopback queue (before 9425): the `prepare_ok` of a primary, and an exit_view for a view that is not durable yet. The latter goes to nobody else (9379), but it counts for the replica itself. The own join_view is not recorded, because `base.tla` keeps it in the state of the replica.

| `command` | Other fields |
|---|---|
| `prepare` | `op`, `view` |
| `prepare_ok` | `from`, `view`, `prepare` = `[op, view]` of the acknowledged prepare |
| `commit` | `from`, `view`, `commit` |
| `exit_view` | `from`, `view` |
| `own_exit_view` | `from`, `view`: the vote for a view that is not durable, see above |
| `join_view` | `view`, `vote` (1.3) |
| `view` | `message` (1.3) |
| `ping` | `from`, `view`, `checkpoint_op`, `release`. Only with `releases` = 2, because a ping carries nothing else for the model. |
| `reply` | `client`, `request`, `op`, `view` |
| `eviction` | `client`, `view`, `reason` |

The trace spec compares in both directions: every recorded message is in `msgs` after the step, and the step adds no message to `msgs` that was not recorded. `AddedByModel` in `Trace.tla` has the three exceptions, which are abstractions of `base.tla`: requests (compared by `ClientSend`), and in `CommitExecute` the next heartbeat and the reply of a backup.

Not recorded: requests of repairs and their answers (`get_headers`, `headers`, `get_prepare`, `get_reply`, `get_blocks`, `block`, `get_view`) and pongs. `base.tla` has no messages for them (see 2.4).

---

## Section 2: Action-to-Code Mapping

The name of the event is the name of the action. If the column `msg` is empty, the event has only a snapshot.

### 2.1 Requests, prepares and acknowledgements

| Action | Code and trigger point | `msg` |
|---|---|---|
| `OnRequest(r, q)` | Four outcomes, see below | `client`, `request`, `session`, `view`, `operation`, `release`, `outcome`, and by outcome `prepare` or `reason` |
| `OnPulseTimeout(r)` | `primary_pipeline_prepare`, before 7384, if the operation is `.pulse`. Reached from `on_pulse_timeout` (3963) and `send_request_pulse_to_self` (4937). `on_pulse_timeout` raises `prepare_timestamp` before, so call `flush` there (before 3982). | `prepare` |
| `OnPulseTimeout(r)`, event `PulseDropped` | `on_pulse_timeout` (3963), before 3982, if `view_durable_updating()`: the code raises `prepare_timestamp` but drops the pulse (3983) | `clock` |
| `PrepareUpgrade(r)` | the same place, if the operation is `.upgrade`. Reached from `on_upgrade_timeout` (3993) and `send_request_upgrade_to_self` (4964). | `prepare` |
| `OnPrepare(r, h)` | `on_prepare` (2017), inside `if (self.backup())`, before 2104 | `op`, `view`, `parent_view`, `commit`, `timestamp` |
| `OnPrepareOk(r, x)` | `on_prepare_ok` (2244), inside `if (!prepare.ok_from_all_replicas.is_set(...))`, before 2293 | `from`; `op`, `view` of the prepare |
| `ResendPrepareOk(r, h)` | `on_repair` (2455), before 2513: the prepare is there already | `op`, `view` |
| `OnCommit(r, x)` | `on_commit` (2396), before 2451, only if `header.commit > commit_max` | `from`, `view`, `commit` |
| `SendCommit(r)` | `send_commit` (11418), before 11446. Three callers: 1611, 3722, 5056. | `commit` = `commit_max` |
| `OnAbdicateTimeout(r)` | `on_primary_abdicate_timeout` (3702), before 3705 | |
| `ClockSynced(r)` | `clock.zig:445` `synchronize`, before 499, if there was no agreement before | |
| `ClockLost(r)` | `clock.zig:382` `tick`, before 392: the agreement has expired | |

`prepare` is `{"op", "view", "parent_view", "commit", "timestamp", "clock", "batch"}` of the new prepare, read from its header after the checksum has been set (7468). `clock` is the reading of the clock that the timestamp comes from (`request.realtime`; for a pulse the raised `prepare_timestamp`; 0 for an upgrade, 1969), and `batch` the number of events that the state machine has added to the timestamp (7415). The trace spec takes `clock` and `batch` as inputs and compares `timestamp`.

Outcomes of `OnRequest`:

| `outcome` | Trigger point |
|---|---|
| `prepare` | `primary_pipeline_prepare`, before 7384, for every operation except `.pulse` and `.upgrade`. Two callers: 1996, and 4930 for a request that waited in the queue. A request that only enters the queue (1994) is no event. |
| `no_clock` | `on_request` (1940), before 1978 |
| `evict` | before the call of `send_eviction_message_to_client` in 6353 (release too high), 6584 (session too low), 6679 (no session). The other calls (6338, 6367, 6384, 6403, 6428, 6603) are not modelled; a test must not provoke them. |
| `repeat` | before 6705 (reply without a body) and in the callback before 6761. `msg` has only `client`, `request` and `outcome`: the callback knows nothing but the header of the reply. |

Notes:
- A primary also calls `on_prepare` for its own prepare (from `primary_pipeline_prepare`). This belongs to the event that is already open.
- In `OnPrepareOk` the view of the message is the current view. The event needs the view of the prepare, `prepare.message.header.view`, which is older for ops that a new primary has taken over.
- A second acknowledgement of the same replica changes nothing and is no event.

### 2.2 Write-ahead log

| Action | Code and trigger point | `msg` |
|---|---|---|
| `WritePrepareDone(r, h)` | `journal.zig:1856` `write_prepare_header`, at the entry | `op`, `view`, `lost` = the storage has acknowledged this write and dropped its data. Only the storage knows this (`testing/storage.zig` `write_lost`). |
| `WriteHeaderDone(r, k)` | `journal.zig:1910` `write_prepare_on_write_header`, at the entry | `op`, `view` |
| `ReadPrepareFails(r, s)` | `journal.zig:922`, inside `if (slot_with_op_and_checksum(...))`, before `faulty.set`, only if the slot is not faulty yet | `op`, `view` |
| `RepairFromPipeline(r, h)` | `repair_prepare` (8371), before 8436, only if `journal.writing(header) == .none` (otherwise `write_prepare` ignores the prepare, 11270) | `op`, `view` |
| `RecoverFix(r)` | `journal.zig:1657` `recover_fix_callback`, at the entry | `sector` |
| `CorruptPrepare(r, s)` | `replica_test.zig:2674` `TestReplicas.corrupt`, before 2696, where the sector is marked as faulty. The replica may be running or stopped. | `slot` |

Both write callbacks are events in every case, also when the entry has changed during the write (`journal.zig:1862-1896`, `1914-1948`).

`CorruptPrepare` and `CorruptReply` are faults that a test injects. They are events because the snapshot of the disk shows the damage at once, while the code notices it when it reads. The base actions also demand that another replica has an intact copy; this is an assumption for model checking, so the trace spec uses only the parts `DamagePrepare` and `DamageReply`.

### 2.3 Superblock and commit

| Action | Code and trigger point | `msg` |
|---|---|---|
| `SuperblockDone(r)` | `superblock.zig:1312`, before `working.* = `, for the callers `.view_change` and `.checkpoint` | `kind`: `"view"` or `"ckpt"` |
| `CommitStart(r)` | before `commit_prepare` is set: 4630 (primary), 4670 (cache), 4731 (after reading), here only if `syncing` is `idle` | `op`, `view` |
| `CommitExecute(r)` | `commit_execute` (4920), at the entry | `op`, `view` |
| `CommitCheckpointDurable(r)` | `commit_checkpoint_durable` (4994), before 5000, after the two `return .ready` | |
| `CommitCompact(r)` | `commit_compact_callback` (4984), at the entry | |
| `CommitCheckpointData(r)` | `commit_checkpoint_superblock` (5164), before 5172, after the `return .ready`: the data of the checkpoint is complete and its superblock is written next | |
| `CommitIdle(r)` | `commit_dispatch` (4401), before 4552: nothing left to commit | |

Notes:
- `superblock.zig:1476` `release` removes the finished write from the queue, starts the next one and runs the callback. All of this belongs to `SuperblockDone`.
- The stages of the code and the values of `m.cs` are not one to one, because `commit_dispatch` sets a stage before it calls the function of that stage. `StageMatches` in `Trace.tla` contains the exact relation. Log the stage as it is.
- With AOF, solo replicas or standbys other paths exist. They are not modelled.

### 2.4 Repair

| Action | Code and trigger point | `msg` |
|---|---|---|
| `OnHeaders(r, p, h)` | In `repair_header` (7859), before 7989, if the caller is `on_headers` (3317) and the journal does not have the header yet (`!self.journal.has_header(header)`). One event for each such header of a message. | `op`, `view` |
| `OnRepair(r, p, h)` | `on_repair` (2455), before 2521, where the prepare is put into the cache. If this branch is not taken: in `repair_header`, before 7989, if the caller is `on_repair` (2524). One event for each message. | `op`, `view` |
| `OnJournalRepairTimeout(r)` | before a call of `repair()` that no other event explains: 3800 (timer), 4557 (nothing left to commit in a view change), 8274 (the pipeline is complete), and 3321 if the message has opened no `OnHeaders` | |

`p` is not logged. `base.tla` joins the request, the answer and its arrival in one step; in a trace the sender may have stopped since then, so `Trace.cfg` replaces the conditions on the sender.

`repair_header` changes nothing before line 7989, so `begin` stands before the first change there. It needs to know its caller, for example through a parameter. Two cases are no events:

- `repair_header` also returns `true` for a header that is there already and lacks only its prepare. In `on_headers` nothing changes then. This happens often, because the same headers are requested more than once.
- The call in 9853 belongs to `OnJoinViewQuorum`.

### 2.5 View change

| Action | Code and trigger point | `msg` |
|---|---|---|
| `SendExitView(r)` | `send_exit_view` (8822), before 8828. If the view is not durable yet, the vote goes only to the replica itself (`own_exit_view`, 1.7). | `view` |
| `OnExitViewQuorum(r)` | `on_exit_view` (2549), before 2590. Votes below the quorum are no events. | |
| `JumpView(r, view)` | `jump_view` (11125), before 11229. A jump to `.normal` only sends a get_view (11206) and is no event. | `view` of the message |
| `ResendJoinView(r)` | `on_join_view_message_timeout` (3759), before 3770 | |
| `OnJoinViewQuorum(r, V)` | `on_join_view` (2608), before 2670: both the decision to give way (2725) and the one to go on (2728) | `votes` |
| `PipelineRead` (only in the trace spec) | `repair_pipeline_read_callback` (8180), before 8266: the candidate has read one prepare above `commit_max` from its disk and puts it into the cache. The first half of `PrimaryStartView`. | `op`, `view` |
| `PrimaryStartView(r)` | `primary_start_view_as_the_new_primary` (9902), before 9915 | |
| `OnGetView(p, r)` | `on_get_view` (3022), before 3035; `nid` is the primary | `from` |
| `OnView(r, v)` | `on_view` (2759), after the test for an old message (2800-2809), before 2811 | `from`, `view`, `op`, `commit_max`, `checkpoint`, `release`, `headers`, `nonce_matches`, `repair_advanced`, `grid_waits`, see below |

`votes` has one element for every message in `join_view_from_all_replicas` (1.3).

Three inputs of `OnView` that decide what the replica does with the message:

| Field | Code | Use in the trace spec |
|---|---|---|
| `nonce_matches` | `header.nonce == random_nonce` | in `recovering_head`: the message answers a get_view of this process, or it needs one of the other two reasons of 2764 |
| `repair_advanced` | `sync_wal_repair_progress.advanced or sync_wal_repair_progress.commit_min < commit_min` (8531-8532) | the log repair makes progress, so `repair_stuck` says no |
| `grid_waits` | `!grid.read_global_queue.empty()` (8543) | a read waits for a block of another replica, so `repair_stuck` says yes. It also must not be set if the model misses no block. |

A vote is no event as long as `JVQuorum.quorum_headers` does not return `.complete_valid`.

### 2.6 State sync, grid and replies

| Action | Code and trigger point | `msg` |
|---|---|---|
| `SyncCancelDone(r)` | `sync_cancel_grid_callback` (10484), before 10495 | |
| `OpenGrid(r)` | `state_machine_open_callback` (1019), before 1035 | |
| `BlocksWritten(r)` | `grid_repair_block_callback` (3572), before 3577, for every block of the free set, the client sessions or the manifest (the type in the header of the block). It is the base action if `disk.checkpoint_blocks` is true after it, and changes nothing otherwise. | |
| `RepairTable(r, p, op)` | `sync_reclaim_tables` (10904), before 10908, for every table whose blocks have all been written (`table_blocks_written == table_blocks_total`) | |
| `SyncTablesDone(r)` | `sync_enqueue_tables` (10808), inside `if (self.grid_repair_tables.executing() == 0)`, before 10874 | |
| `RepairReply(r, p)` | `on_reply` (2342), before 2389 | `client` |
| `ReadReplyFails(r, c)` | `on_get_reply_read_callback` (3264), before 3281, and `on_request_repeat_reply_callback` (6733), before 6745, each only if the slot is not faulty yet | `client` |
| `ReplyWriteDone(r, c)` | `client_replies.zig:431` `write_reply_callback`, before 437 | `client` |
| `CorruptReply(r, c)` | `replica_test.zig:2674` `TestReplicas.corrupt`, before 2704, see 2.2 | `slot`, counted from 1 as in `client_sessions` |

`base.tla` counts the ops whose tables are missing, the code the tables. `RepairTable` therefore does not name an op: the trace spec takes the lowest one, and the last table of a range must be the last op of this range (`MissingNow`, `TablesMatch`).

### 2.7 Upgrades (only with `releases` = 2)

| Action | Code and trigger point | `msg` |
|---|---|---|
| `Advertise(r)` | `on_ping_timeout` (3591), at the entry | `release` = highest one in `multiversion.releases_bundled()` |
| `OnPing(r, x)` | `on_ping` (1845), before 1873, only if the entry changes | `from`, `view`, `checkpoint_op`, `release` = highest one in the list of the message |

`PrepareUpgrade` is in 2.1. The restart in a new release is described in 3.4.

### 2.8 Crash and restart

| Action | Code and trigger point | `msg` |
|---|---|---|
| `Crash(r)` | `testing/cluster.zig:665` `replica_crash`: `flush` before 668, and the event before 671, when `storage.reset()` has decided about the writes in flight. No event if `cluster.replica_upgrades[r]` is set (3.4). The snapshot contains `status` = `"down"`, `superblock` and `disk`, all read from the data file. | |
| `Restart(r)` | `journal.zig:1240` `recover_slots`, at the entry | `headers` = `headers_redundant`, `prepares` = `headers`, both per slot and through `header_ok`: at this point the two arrays hold the two rings as they were read |
| `Recover(r, p)` | `testing/cluster.zig:603` `tick_reformat`, before 611, when `reformat.format()` has returned. The snapshot has the same fields as in `Crash` (3.5). | |

The first event of every replica is `Restart`, because the cluster formats and opens all data files when it is created. The tracer has to exist before `Cluster.init`.

### 2.9 Clients (`client.zig`)

| Action | Code and trigger point | `msg` |
|---|---|---|
| `ClientSend(c)` | before 312 (`register`) and before 397 (`raw_request`) | `request` (0 for a register), `session`, `view`, `operation`, `release` of the client |
| `ClientOnReply(c, x)` | `on_reply` (532), before 579 | `op`, `view`, `request` of the reply header |
| `ClientOnEviction(c, x)` | `on_eviction` (431), before 481 | `view`, `reason` |
| `ClientPing(c, r)` | Two outcomes. `"pong"`: `on_pong_client` (487), before 497; `nid` = `pong.header.replica`, snapshot of the client. `"evict"`: `ignore_ping_client` (`replica.zig` 6057), before 6079 and before 6111; snapshot of the replica. | `outcome`, `release` of the client, and `view` (pong) or `reason` (evict) |

The view of a reply can be higher than that of its prepare, because the replica raises it to its durable `log_view` (9042). Log it as received.

### 2.10 Events that may change nothing

These trigger points are also reached when nothing changes. The event is allowed then, and the trace spec checks that the base action would not have had an effect either.

`ResendPrepareOk`, `SendCommit`, `OnAbdicateTimeout`, `CommitIdle`, `OnJournalRepairTimeout`, `SendExitView`, `ResendJoinView`, `OnGetView`, `Advertise`, `OnPing`, `OnRequest` with the outcome `no_clock`, `ClientPing` with the outcome `evict` for a client that has been evicted already.

Two more change nothing in `base.tla` because its units are larger: `BlocksWritten` if a block of the checkpoint is still missing, and `RepairTable` if there are more tables than ops. The snapshot of the disk decides which case it is.

Trace coverage does not count an event that has changed nothing.

### 2.11 Actions without a code counterpart

They describe the environment or belong only to the model. Trace coverage does not count them.

| Action | What it is | In a trace |
|---|---|---|
| `PrepareAnonymous` | an op without a client, keeps the state space small | does not occur |
| `CutLink`, `LoseHeaderWrite`, `PowerLoss`, `PowerBack` | faults of network, disk and power | do not occur. A message that is lost is never received, and a power loss is one `Crash` per replica. |
| `LoseWrite` | a disk acknowledges a write and loses its data | `WritePrepareDone` with `lost` = true |
| `DiskHangs` | a disk accepts writes and completes none | no event: the completions are missing |
| `CorruptPrepare`, `CorruptReply` | a sector becomes unreadable | events of the test that injects the damage (2.2, 2.6) |
| `LoseDisk` | the data file is gone | silent step before `Recover` |
| `Tick`, `ClockJump`, `TransfersExpire` | time, wall clocks, timeouts of transfers | do not occur; the readings of the clock are in `prepare.clock` |
| `InstallBinary`, `ClientUpgrade` | an operator installs a release | silent step before the event that shows the new release |
| `PulseStart`, `PulseOk`, `PulseCommit` | endless pulses for the liveness checks: a second abstraction of the code that `OnPulseTimeout`, `OnPrepareOk` and `CommitExecute` describe. Enabled only if `TrackTime` is FALSE, so never together with these. | do not occur |

Three actions were in this list until Phase 2.5 and have a code counterpart after all:

| Action | Counterpart |
|---|---|
| `ClockSynced`, `ClockLost` | `clock.zig` finds an agreement of the clocks and gives it up; both are state of the replica (`clock.epoch.synchronized`) |
| `RepairTable` | `sync_reclaim_tables`: all blocks of a table have been written. The units differ, but the step is one of the code. |

### 2.12 Variables and fields that exist only in the model

- `hist`: history for the invariants (executed, committed and acknowledged ops, sent votes, evictions).
- `env`: links, incarnations, lost files, time and other parts of the environment. Two parts are compared: `env.synced` (`clock_synchronized`) and `env.bin` (`release` of `Advertise`).
- `cli[c].got`, `cli[c].misled`; `inc` in a vote.
- `sess` in a view message: the client sessions of its checkpoint. The real message has only the address and the checksum of the block that contains them. The sender and the receiver compare the contents (`checkpoint_sessions`).
- `rep[r].pulse`: only used if `TrackTime` is FALSE.
- `disk[r].prevOk`: whether the blocks of the previous checkpoint are still there. The superblock keeps only the id of the previous checkpoint, not the addresses of its blocks.

Compared indirectly:

- `rep[r].fix` (sectors that recovery still has to write): `dirty`, `faulty` and the sector in `RecoverFix`.
- `rep[r].blocksWr`: `disk.checkpoint_blocks`.
- `rep[r].hq[k][i].sec` (contents of the sector that a header write puts on the disk): `disk.headers` after the write.
- The nonce of a view message is a random number: `nonce_matches` at the receiver.
- `cat` (what the header of a prepare contains besides op and view): parent, commit number and timestamp in the events `OnRequest`, `OnPulseTimeout`, `PrepareUpgrade` and `OnPrepare`.

---

## Section 3: Special Considerations

### 3.1 Tracer

A global tracer (one pending event, one output file, a depth counter for each replica) in the new file `src/vsr/tla_trace.zig`. It is compiled into test builds only and idle unless `TLA_TRACE` is set. The existing `event_callback` (613) is not enough: it has no trigger points inside of the handlers. No lock is needed, because the whole cluster runs in one thread.

The tracer needs access to the replica (`journal`, `superblock` and `client_replies` are fields of it, so `@fieldParentPtr` works from their files too), and to `cluster.replica_upgrades` (3.4).

### 3.2 Journal writes during recovery

While `journal.status` is not `.recovered`, the entries of `journal.writes` belong to `recover_fix` and have no message (`journal.zig:1644`: `.message = undefined`). Write `prepare_writes` and `header_writes` as `[]` then.

### 3.3 A repair that answers a waiting read

`client_replies.write_reply` first hands the reply to reads that still wait for it (`client_replies.zig:361-374`), and only then clears `faulty` and starts the write. If such a read belongs to a repeated request, an `OnRequest` with the outcome `repeat` begins inside of `RepairReply`, before the reply is stored. The model has the opposite order. Hold back events that begin between the lines 361 and 374 and open them when `write_reply` returns. The case is rare: it needs a read and a repair of the same reply at the same time.

### 3.4 Crash, restart and upgrade

- **Writes in flight.** The `Crash` event shows what became of them: its snapshot is taken after `storage.reset()` has kept, torn or dropped them (`OutcomeOf` in `Trace.tla`). `Restart` compares both rings once more, as `recover_slots` has read them.
- **`recovering`.** `Replica.open` runs to its end inside of one call (764), so `Restart` and `RecoverFix` are the only events with the status `recovering`. In this status only the journal fields, the views and the superblock are compared.
- **Upgrade.** `base.tla` stops the replica in the step `SuperblockDone` that installs a checkpoint of a new release. In the test cluster the callback of this superblock write calls `replica_release_execute_soon` (`testing/cluster.zig:770`), which resets the storage and sets `cluster.replica_upgrades[r]`. Directly after this step of the storage `Cluster.tick` closes the replica and opens it in the new release (`replica_release_execute`, 801, through `replica_crash`). The entry in `replica_upgrades` is cleared only at the end. From this follow two rules:
  - `status` = `"down"` if `cluster.replica_upgrades[r]` is set and is not equal to `replica.release`. This is the old process. During `open` the two are equal, and `status` comes from the replica again.
  - A `replica_crash` while `cluster.replica_upgrades[r]` is set is no `Crash`.

  If `open` finds a superblock of another release (754), it returns before the journal is read. That attempt has no event.
- Only two releases are modelled. `replica_test.zig` defines three; use two of them.

### 3.5 Reformat (`tigerbeetle recover`)

- The client of the reformat is an ordinary client that sends one register and `.noop` requests. It must be listed in `config.clients`, and its events are the same as those of any other client. Its replies to `.noop` have no body (3.7).
- `Recover` has no replica in memory. The superblock of the new file has the constant values of a formatted one, except for the view and the release: `log_view`, `commit_max`, `sync_op_min`, `sync_op_max` = 0, `checkpoint` = `[0,0]`, `headers` = `[[0,0]]`, `view` = the `safe_view` given to `format` (`replica_reformat.zig:173`), `release` = `options.release`.
- The trace spec checks that `view` - 2 was the durable `log_view` of another replica before. It also checks that the requests of the client are committed (`RequestsCommitted`): `pipeline_prepare_queue_max` ops that the old replica has not acknowledged, above every committed op that it has, each prepared after the one before was committed.

### 3.6 Checksums

`header.parent` and `journal.prepare_checksums` are checksums. For `parent_view` the tracer keeps a map from the checksum of a prepare to its `[op, view]`. The entry is made in `primary_pipeline_prepare` after the checksum has been set (7468), and once for the root prepare (`Header.Prepare.root`). This map only decodes a value of the message. It must not be used to fill a field of the snapshot.

### 3.7 Replies without a body

A reply that consists of its header only is not written to `client_replies` and never faulty (1009, 5836, 6700). The model needs to know which replies these are, hence the field `body` in `client_sessions`. If the field is missing, the trace spec assumes a body. The `echo` operation of the replica tests returns its input (123 bytes), `register` always has a result.

### 3.8 Differences between the code and the model that a test has to respect

A trace with one of these situations is rejected although the code is right:

| Situation | Reason |
|---|---|
| A test changes the state of a replica from outside, such as the tests in `replica_test.zig` that assign `commit_stage` | no event explains the change |
| Faults in the header ring, the superblock or the grid (`faulty_wal_headers`, `faulty_superblock`, `faulty_grid` of the `storage_fault_atlas`) | not modelled. Faults in prepares and client replies are. In the grid, the blocks of the checkpoint and the tables of a state sync matter (1.4). |
| One replica only, standbys, reconfiguration, AOF recovery | not modelled |
| A damaged sector that becomes readable again without a write (`storage.faulty = false` in a test) | the model repairs a slot only by writing it |
| A replica that cannot open its data file | there is no event for a start that fails |
| More sessions than `clients_max` while requests wait in the queue of the primary, or while replies are written | the model checks a request again when it leaves the queue, and it keeps the writes of a reply per client and not per slot |
| Evictions for other reasons than the three in 1.6 | not modelled |
| A table of a later sync range that is completed by a waiting read, not by the repair of tables | the trace spec takes ops off the list of missing ones only in `RepairTable`, `CommitCompact` and `OpenGrid`. Has not occurred. |

Two more points are looser in the model than in the code and need no attention: a heartbeat that withdraws the own exit_view vote (2433) is not followed, so `base.tla` allows more view changes; and the sender of a repair message is not checked (2.4).

### 3.9 Pulses

The state machine of the replica tests (`testing/state_machine.zig:160`) never needs a pulse. The scenarios `pulse_clock_ahead` and `pulse_keeps_primary` therefore run a cluster with the accounting state machine (`src/state_machine.zig`): transfers with a timeout that expire make `pulse_needed` true.

### 3.10 What the trace spec does with the trace

- Every event has at most one successor state. If the validation fails, `l` in the last state is the number of the first event that no action explains. If an invariant is violated, it was the step of event `l` - 1.
- A silent step is possible only directly before the event that needs it, or directly after `OpenGrid`, and only where the trace determines it:

| Silent step | When | Why there is no event |
|---|---|---|
| `LoseDisk` | before `Recover` | environment |
| `InstallBinary`, `ClientUpgrade` | before the event that shows the new release | environment |
| `RepairTable` | before `RepairTable` or `CommitCompact`, for the ops that are left in a range when its last table is complete | the code counts tables, not ops; a compaction replaces tables (3.11) |
| `BlocksWritten`, `RepairTable` | after `OpenGrid`, if the disk has all blocks or all tables already | nothing is left to be written |

- `Trace.cfg` switches on all asynchronous parts of `base.tla` and replaces the operators in which `base.tla` joins a request with its answer. The reasons stand in `Trace.tla` above the replacements.
- 11 invariants are checked in every state of the trace. A violation of `CommittedOpSurvives` or `NoDivergentCommit` in an accepted prefix is a finding about the code, not a mistake of the trace.

### 3.11 Where the code and `base.tla` differ

Phase 2.5 found 11 points while it validated the first traces, and bridged them in `Trace.tla`. Phase 3 has moved six of them into `base.tla` (`changelog.md`, round 1), and `Trace.tla` uses the actions of `base.tla` directly there:

| Nr. | Code | Now in `base.tla` |
|---|---|---|
| 1 | `repair_stuck` (8520) says no while the log repair advances (8531-8532), and counts missing blocks only while a read waits for one (8543) | `RepairStuck` asks the two operators `RepairAdvances` and `ReadWaits`. `Trace.cfg` replaces them by `repair_advanced` and `grid_waits`; the rest of the predicate is checked by the traces. In model checking the log repair never "advances": this only makes a state sync possible earlier, because the timer behind it can fire twice at any time |
| 2 | `send_prepare_ok` (8675) has no lower limit: a prepare at or below `commit_max` is acknowledged too, which a new primary may need | `ResendPrepareOk` has no limit any more. Model checking leaves out acknowledgements that no primary waits for (`AcksUnawaited`) |
| 4 | When the trigger of a checkpoint is committed, the primary goes on at once with upgrades for the checkpoint after it (4961-4965, 4006-4014, 10978) | `PrepareUpgrade` |
| 5 | `on_pulse_timeout` raises `prepare_timestamp` also if it drops the pulse, because the view is not durable yet (3981-3985) | `OnPulseTimeout`; the event `PulseDropped` is the same action |
| 6 | A state sync resets the state machine, with `prepare_timestamp` = `commit_timestamp` = 0 (10547) | `SyncCancelDone` |
| 11 | The clock of a new process is not synchronized (`clock.zig:231`) | `Restart`, if clocks are modelled (`TrackTime`) |

These points remain. `Trace.tla` bridges each of them exactly, with the operator in the last column; no comparison was loosened.

| Nr. | Code | `base.tla` | Bridge | Why it stays |
|---|---|---|---|---|
| 3 | The candidate reads the prepares above `commit_max` one after the other into its cache (8180, 8198-8219, 8250-8262) | one step, `PrimaryStartView` | event `PipelineRead` | granularity: a read that fails is a step of its own (`ReadPrepareFails`), and nobody sees the cache of a candidate |
| 7 | A state sync brings tables. One table can hold several ops, a compaction creates tables too, and it can replace the last missing one | `tmiss` is a set of ops | `TablesMatch`, `SilentRepairTable` | the properties ask only whether something is missing |
| 8 | The reply of an evicted session is overwritten by the next client that gets its slot, and the evicted client gets another slot if it registers again | one reply per client, no slots on the disk, so the old reply stays until the client gets a new one | `RepliesMatch` | no configuration for model checking has more clients than slots |
| 9 | The next heartbeat with the new `commit_max` is sent by a timer (`SendCommit`); one backup, chosen by the op, sends the reply too (5390) | `Execute` adds the heartbeat to `msgs`, and every backup replies | `AddedByModel` | the timer can fire at once, and any backup can be the chosen one for some op. The model allows more here: a counterexample must not need the replies of two backups to the same op |
| 10 | A new primary acknowledges its pipeline to itself one prepare at a time (`send_prepare_oks_after_view_change`, 8775) | all acknowledgements in `PrimaryStartView` | `SentNext` | the same handler |

`CheckpointContentDurable` (`HoldsAllParts`) wants a stored reply only for the sessions of the checkpoint whose reply has a body, because the others are never written to the disk (3.7). It is still not in `Trace.cfg`: `HasBody` is known there only for the sessions of the replica in the event.

One difference cannot show in a trace, because an event does not name the sender of a prepare: until Phase 3, `PrepareReaches` let every replica with the header pass a new prepare on. In the code only the primary sends it (8610, 3632).
