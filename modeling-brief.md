# Modeling Brief: TigerBeetle replication (Viewstamped Replication)

Source: `tigerbeetle/tigerbeetle` at commit `aea893f02983` (2026-12-18). The evidence behind every statement is in
[analysis-report.md](analysis-report.md). The ledger of § 6.2 is also available as [defect-ledger.json](defect-ledger.json).

File names without a directory are in `src/vsr/`; all other paths start at the repository root.

**What matters most**

- Two current defects can lose an op whose reply the client already has: D-1 (a damaged log slot is forgotten after a second
  restart) and D-5 (a replica rebuilt with `tigerbeetle recover` is contradicted by an old vote). Both were reproduced in the
  project's own simulated cluster.
- Three current defects can stop a cluster although enough replicas are running. D-2 and D-3 stop it for good; D-4 stops it until
  the missing replica returns. All three were reproduced.
- State sync, client eviction, time handling and upgrades each break a documented guarantee (Scenarios 3 to 6). Some of these
  are reproduced and some are found by reading only; § 6.2 says which.

---

## 1. System Overview

| | |
|---|---|
| System | TigerBeetle, a replicated database for financial transactions |
| Language, size | Zig. Replication core (`src/vsr/*.zig` and `src/vsr.zig`): 35,729 lines, of which `replica.zig` 12,489 and `journal.zig` 2,585. All Zig under `src`: 173,600 lines, tests included |
| Category | **Category A (Distributed / Message-Passing)**: replicas share no memory, exchange messages over TCP and rebuild their state from their own disks. Crash, network and storage faults; no Byzantine peers |
| Protocol | Viewstamped Replication Revisited (VRR), with the truncation rule of Protocol-Aware Recovery and flexible quorums |
| Concurrency | One single-threaded event loop per replica. One message handler, timeout handler or IO completion is one atomic step; anything that waits for the disk spans several steps |

### 1.1 Vocabulary

| In the code | In VRR | Meaning |
|---|---|---|
| `prepare`, `prepare_ok`, `commit` | Prepare, PrepareOk, Commit | `commit` is also the heartbeat |
| `exit_view` | StartViewChange | Vote to leave the current view. Also sent in status `normal`; it does not change the sender's state |
| `join_view` | DoViewChange | Vote for the new view. Carries `log_view`, the headers of the last ops, and one nack bit and one present bit per header |
| `view` | StartView | Starts the view. Carries the primary's checkpoint and headers, and is also how state sync starts |
| `get_view`, `get_headers`, `get_prepare`, `get_reply`, `get_blocks` | GetState | Repair requests |
| nack | none | "I have never acknowledged this op." Enough nacks allow the new primary to truncate it |
| dirty, faulty | none | Per log slot. Dirty: the prepare is not on disk. Faulty: the slot may have held a prepare that was damaged or lost, so it must not be nacked |
| `log_view` | v' | Last view whose log the replica has installed |
| `commit_max`, `commit_min` | none | Highest op known to be committed; highest op executed locally |

Statuses: `normal`, `view_change`, `recovering` (during start) and `recovering_head` (the replica cannot tell what its last op was).

### 1.2 Quorums and constants

Quorums (`src/vsr.zig:1212-1273`):

| Replicas | 1 | 2 | 3 | 4 | 5 | 6 |
|---|---|---|---|---|---|---|
| Replication | 1 | 2 | 2 | 2 | 3 | 3 |
| View change | 1 | 2 | 2 | 3 | 3 | 4 |
| Nack | 1 | 1 | 2 | 3 | 3 | 4 |

An upgrade needs all replicas (`src/vsr.zig:1261`).

Checkpoint rules for a checkpoint at op C (`src/vsr.zig:1652-1720`, `src/constants.zig:40-74`):

| Name | Value | Meaning |
|---|---|---|
| next checkpoint | C + interval (from 0: interval − 1) | interval = slots − compaction − compaction · ⌈2 · pipeline / compaction⌉ |
| trigger | C + compaction | Committing this op writes checkpoint C |
| prepare max | trigger + 2 · pipeline | Highest op that a primary may prepare while C is the next checkpoint |
| durable | commit > trigger + pipeline | From then on every replica treats C as safely replicated |

| | Slots | Compaction | Pipeline | Interval |
|---|---|---|---|---|
| Production | 1024 | 32 | 8 | 960 |
| Test configuration | 32 | 4 | 4 | 20 |
| Suggested for the model | 8 | 2 | 2 | 2 |

### 1.3 What survives a crash

- **Superblock** (four copies, read by quorum): `view`, `log_view`, `view_headers` (the headers for the next `join_view`),
  `commit_max`, the checkpoint and the range of ops still being synced. One asynchronous write replaces all of it
  (`replica.zig:9508-9572`). Memory is ahead of the disk until the callback runs (`replica.zig:9593`).
- **Write-ahead log**: a ring of slots. Each slot has a prepare and, in a separate area, a copy of its header (the *redundant
  header*). Sixteen redundant headers share one 4 KiB sector and are always written together (`journal.zig:2122-2167`).
- **Grid**: the checkpoint's own blocks (free set, client sessions, manifest) and the table blocks of the storage engine.
- **Client replies**: one slot per client session, holding the latest reply (`client_replies.zig:1-20`).

### 1.4 Baseline behavior

These are the steps that a base model needs. None of them is suspected in itself; the Scenarios are deviations from them.

**Normal operation**

| Step | Rule | Code |
|---|---|---|
| Prepare | A normal primary whose view is durable, with all its known commits executed and fewer than one pipeline of open ops, assigns the next op, the parent checksum, the checkpoint id and a timestamp, and sends the prepare to every replica directly | `replica.zig:1940`, `replica.zig:7337-7343`, `replica.zig:8585` |
| Accept | A normal backup of the same view sets its head to the new op, marks the slot dirty and starts the disk write. A prepare from an older view, or at or below the head, is treated as repair | `replica.zig:2017-2242` |
| Write | First the prepare, then the whole sector of redundant headers, taken from `headers_redundant` in memory. Only then is the slot clean | `journal.zig:1789`, `journal.zig:1856`, `journal.zig:1910` |
| Acknowledge | Only in status `normal`, not while the superblock is being synced, only for a clean slot, only up to the acknowledgement limit, and always to the primary of the *current* view | `replica.zig:8675-8769`, `replica.zig:7172` |
| Commit on the primary | In op order, once a replication quorum has acknowledged; the primary counts itself through its own message | `replica.zig:2244`, `replica.zig:4605` |
| Commit on a backup | `commit_max` advances from `commit` and `prepare` messages of the same view. An op is executed only if the hash chain up to the head is unbroken, or it has the same view as the head. A backup may execute an op whose own disk write is not finished | `replica.zig:2396`, `replica.zig:4633-4684` |

**View change**

| Step | Rule | Code |
|---|---|---|
| Suspect | A backup that misses heartbeats sends `exit_view` for its current view and stays normal | `replica.zig:3739`, `replica.zig:8822` |
| Leave | A view-change quorum of `exit_view` moves the replica to `view_change` in view + 1. A message from a newer view also moves it there | `replica.zig:2549`, `replica.zig:10227`, `replica.zig:11125` |
| Persist | The new view and the headers for `join_view` are written to the superblock | `replica.zig:10325-10410`, `replica.zig:9508` |
| Vote | `join_view` lists the headers from the head down to an op at or below `commit_max`. A header is nacked if (1) the slot is empty and not faulty, (2) it is the same header, still dirty and not faulty, or (3) the slot holds a different header. It is present if the replica can serve the prepare | `replica.zig:8843-8960` |
| Durability gate | A replica drops its own message if the message's view is above its durable view. `join_view`, `view` and `prepare_ok` also need a durable `log_view`, and a `join_view` must equal the stored headers | `replica.zig:9379-9414` |
| Decide | The votes with the highest `log_view` are canonical. From the highest known commit upward: with a nack quorum the op and all later ones are truncated; without a copy the primary waits, or gives up for good once every replica has voted | `replica.zig:11876-12018` |
| Forfeit | A new primary that lags behind a durable checkpoint does not start the view. It also gives way if another voter has a newer checkpoint that is not yet durable, as long as view − log_view < N. It jumps to the next view whose primary has the newest checkpoint, up to N−1 views ahead | `replica.zig:2682-2725` |
| Install | The new primary installs the chosen headers and sets `log_view = view` *before* it has repaired the log. If this attempt fails, its next `join_view` carries the new headers | `replica.zig:2726-2747`, `replica.zig:9765` |
| Start | After repairing its log and committing up to `commit_max`, the primary becomes normal. It sends `view` once the superblock write is done | `replica.zig:9902`, `replica.zig:9575`, `replica.zig:9593` |
| Follow | A backup that receives `view` replaces its log suffix, becomes normal, starts the superblock write and acknowledges what it has on disk | `replica.zig:2759`, `replica.zig:2913-3018` |

**Crash recovery**

| Step | Rule | Code |
|---|---|---|
| Classify slots | The prepare and the redundant header of each slot are compared (16 cases). Outcomes with several replicas: *equal* (clean), *fix* (keep the prepare and rewrite the header; also when the header is `reserved` or older), *faulty* (unusable prepare, or a header that is newer or from another view), *cut* (beyond the prepare max), *empty* (both reserved) | `journal.zig:2303-2344`, `journal.zig:1485` |
| Torn prepares | Only slots after the newest intact op: a valid old header with a damaged prepare proves that the prepare was never acknowledged, so the slot is emptied | `journal.zig:1359-1483` |
| Filter by view | Headers whose view does not fit the stored `view_headers` are dropped | `journal.zig:1299-1332` |
| Head | If the replica was normal, the head is the highest op in the log; otherwise it comes from `view_headers`. If a faulty slot could have held a higher op, the status becomes `recovering_head` | `replica.zig:760-905`, `replica.zig:7044-7098` |
| Next status | Former primary: `view_change` in view + 1. Former backup: `normal`. Unfinished view change: `view_change` in the same view. A single replica raises its own view and continues | `replica.zig:868-903` |
| `recovering_head` | Ignores `exit_view` and `join_view`. Leaves only on a `view` message from a newer view, with a high enough op, or answering its own `get_view` | `replica.zig:6834`, `replica.zig:6907`, `replica.zig:2763-2778` |

**Checkpoint, state sync, sessions, time**

| Step | Rule | Code |
|---|---|---|
| Checkpoint | Executing the trigger op writes the grid blocks, flushes, waits for pending replies and then writes the superblock | `replica.zig:4401-4530`, `replica.zig:5016`, `replica.zig:5164` |
| Acknowledgement limit | Next trigger + pipeline if the table sync is done or the replica's checkpoint is durable; otherwise current trigger + pipeline | `replica.zig:7172-7192` |
| Repair range | From the checkpoint + 1 if it is durable, otherwise one interval earlier | `replica.zig:7250-7292` |
| State sync | Starts from a `view` message if the replica is two checkpoints behind, or one behind and stuck. It cancels the running commit and all grid IO, writes view, headers and checkpoint in one superblock write, then fetches the checkpoint blocks, the tables and the replies in the background | `replica.zig:2851`, `replica.zig:10415-10650`, `replica.zig:10776-10910` |
| Client session | `register` creates a session numbered by its op. Beyond `clients_max` the session with the oldest commit is evicted. A repeated request gets the stored reply | `replica.zig:5746`, `replica.zig:6296-6812` |
| Who replies | The primary and one backup chosen from the prepare. The reply carries the prepare's view, or the replica's durable `log_view` if that is higher | `replica.zig:5382-5396`, `replica.zig:9006-9045` |
| Time | Client requests are stamped with a clock agreed between a quorum of replicas. If there is no agreement they are dropped and the abdication timer starts | `replica.zig:1974-1986`, `clock.zig:346` |

### 1.5 Differences from VRR that matter for the model

1. No recovery protocol: view, `log_view` and the vote's headers are on disk, and a replica that cannot trust its log waits in
   `recovering_head`.
2. `join_view` carries at most pipeline + 1 headers instead of the log, and the new primary repairs the prepares afterwards.
3. Truncation needs a quorum of nacks. A faulty slot can be neither nacked nor served.
4. The new primary sets `log_view` before its log is complete.
5. `exit_view` is a vote that a normal replica can send without leaving its view.
6. A lagging new primary skips views on its own.
7. Prepares go directly from the primary to all replicas. `docs/internals/vsr.md` still describes a chain.
8. The log is a ring: slots are reused once a checkpoint counts as durable.
9. A lost disk is replaced with `tigerbeetle recover`, which picks a new view from what a client can see.

---

## 2. Scenarios

### Scenario 1: WAL recovery and the right to nack

**Mechanism**: After a crash a replica decides from two on-disk copies per log slot whether it may declare an op as never
acknowledged; several orders of writes, crashes and restarts destroy or misread that evidence, so it nacks an op it did
acknowledge, or can never nack one that nobody acknowledged.

**Evidence**:
- Historical:
  - 933740d8a (2022): faulty slots were written to disk as valid empty ones, so an acknowledged op could be nacked. D-1 is the
    same failure again.
  - 160d9a58f, d8e3f429f, f86411565 (2023, #661): the faulty mark was lost when headers were installed.
  - cc4927e47 (2024): one misdirected header write made a slot clean, so an acknowledged op could be nacked.
  - 190f8bfc3 (2025): one op in two views was recovered to the wrong version. The change also removed the earlier fix for #1787.
  - 97faa1caa, 58ead15e4, a5c046974, 8c9f3466e (2022-2023): nacks or copies counted wrongly.
  - 18e178ace, 6564cb360, 8e2779ba5 (2023): a replica trusted a head op that was not its real one.
- Code analysis:
  - D-1: `journal.zig:1574` invalidates the redundant header of a faulty slot, and `journal.zig:1292-1297` overwrites it again. The
    next write to that sector stores a valid empty header, and the restart after that finds a clean slot.
  - D-2: `journal.zig:1779` resets the in-memory redundant header when an op is queued. A neighbour's sector write puts it on disk,
    which removes the proof that the op was torn.
  - D-3: `journal.zig:1391-1403` looks for torn prepares only after the newest intact op.
  - D-4: one op in two views makes the slot faulty (`journal.zig:2341`), the replica opens in `recovering_head` and does not vote
    (`replica.zig:6834`, `replica.zig:6907`).

**Shortest known schedules**
- D-1, N=3: A and B acknowledge ops 5 to 7, C is cut off, and op 7 is committed with a reply. B crashes and its prepare write for op 7
  turns out to be lost. Restart: slot 7 is faulty; recovery rewrites the header of op 8 in the same sector. B crashes and
  restarts again: slot 7 is empty and clean. A crashes. B and C both nack op 7, and it is truncated.
- D-3, N=3: ops N and N+1 are being written on all replicas. Power loss tears N everywhere while N+1 is intact. After the restart
  nobody can serve or nack N.
- D-4, N=3: op 5 is prepared in view 1 and again in view 2. B crashes after writing the new prepare and before the header. The
  primary of view 2 is lost. B restarts in `recovering_head`, and the third replica cannot form a quorum alone.

**Affected code paths**: `recover_slots` (`journal.zig:1240`), `torn_prepares` (`journal.zig:1359`), `recover_slot`
(`journal.zig:1485`), `recover_fix` (`journal.zig:1609`), `set_header_as_dirty` (`journal.zig:1749`), `write_prepare_header`
(`journal.zig:1856`), `header_sector` (`journal.zig:2122`), `open` (`replica.zig:650`), `op_head_certain` (`replica.zig:7044`),
`send_join_view` (`replica.zig:8843`), `quorum_headers` (`replica.zig:11876`), `on_view` (`replica.zig:2759`).

**Suggested modeling approach**:
- Variables: per replica and slot `diskPrepare` and `diskHeader` (a header, `Reserved` or `Corrupt`); in memory `headers`,
  `headersRedundant`, `dirty`, `faulty`; `walWrites` with the stage of each write in flight. History: `acked[r]` (op and
  checksum), `committed`, `replied`.
- Actions: `QueuePrepare`, `PrepareOnDisk`, `HeaderSectorOnDisk` (writes every slot of the sector from `headersRedundant`),
  `Crash` (each write in flight is kept, dropped or torn), `LoseWrite` (a completed prepare write had no effect, budget 1),
  `Restart` (cases, torn rule, invalidation, overwriting copy and view filter in the order of the code), `FixHeaderSector`.
- Granularity: split the append into three steps. The in-memory part of `Restart` can be one step, but the header writes it starts
  must be separate steps, because the second crash of D-1 comes after them.
- First configuration: N=3, 2 slots per sector, 4 to 6 slots, no checkpoint, 2 views, 3 ops, at least 2 prepares in flight. A model
  that tears only the newest op shows the one layout that works.

**Priority**: High
**Rationale**: One reproduced loss of an acknowledged op and three reproduced stalls, two of them permanent. This area has the longest bug
history of the code base, D-1 and D-2 are regressions of one refactoring (ed329c5c2), and the simulator avoids or excuses all four.

### Scenario 2: Rejoining after disk loss

**Mechanism**: `tigerbeetle recover` gives a replica without memory a view that is meant to be higher than any view it voted in, but
the estimate assumes that views advance one at a time.

**Evidence**:
- Historical: 90f0c8a51 (2025) added `recover` with the rule "client view + 2" after #2767. The view jump is older: 95820d53c (2023)
  for a lagging primary and d16bf6e91 (2023) for a syncing replica. f7fb40563 (2025) fixed another case where a rebuilt replica
  met its own earlier messages.
- Code analysis:
  - D-5: `replica_reformat.zig:173` against `replica.zig:2701-2725` (jump of up to N−1 views) and `replica.zig:10238-10247` (one more
    for a syncing replica).
  - A would-be primary keeps received votes in memory while it waits (`replica.zig:4072-4096`), so an old vote can complete a
    quorum much later.
  - The nacks of the rebuilt replica are safe: `recover` first commits one pipeline of requests, which raises the commit floor
    (`replica_reformat.zig:10-12`).

**Shortest known schedule** (N=5; R lags one checkpoint): R would be primary of view x, forfeits, jumps to x+4 and votes; its vote
reaches W, the primary of x+4, which is then cut off. R's disk is lost. A, B and S start view x+1. `recover` places the new R in
view x+3. S, the primary of x+3, commits op Z with R and A and replies. W reconnects and first receives B's vote. W now has three
votes, its own, the old one of R and B's, and none of them contains Z.

**Affected code paths**: `ReplicaReformat` (`replica_reformat.zig:108-177`), the forfeit branch of `on_join_view`
(`replica.zig:2684-2725`), `transition_to_view_change_status` (`replica.zig:10227`), `primary_receive_join_view`
(`replica.zig:4072`), `quorum_headers` (`replica.zig:11876`).

**Suggested modeling approach**:
- Variables: `checkpoint[r]` (two values are enough), `incarnation[r]` as history, received votes per would-be primary, and all
  `join_view` messages kept in the network.
- Actions: `Forfeit` with a jump to any later view allowed by the code, `LoseDisk`, `Recover` (enabled when the cluster can commit;
  reads the highest started view u and sets view u+2, `log_view` 0 and an empty log).
- Granularity: `Recover` can be one step. The 8 no-op requests can be replaced by the guard "everything the old incarnation may
  have acknowledged is committed or truncated".
- First configuration: N=5, no WAL detail (atomic durable append), 2 checkpoints, up to 5 views, 1 disk loss, 1 crash.

**Priority**: High
**Rationale**: Reproduced silent loss of an acknowledged op with at most two of five replicas unavailable at any time. The rule is
an informal argument about view numbers, which a model can check exhaustively. The simulator has not found it since 2025.

### Scenario 3: Checkpoint durability and state-sync acknowledgements

**Mechanism**: One acknowledgement also promises "I hold the checkpoint", but the condition for sending it covers only part of what a
checkpoint consists of.

**Evidence**:
- Historical: d4d444099 (2025, PR #3023) relaxed the condition to fix a liveness bug; 8b5363f80 (2024, #1494) had called an incomplete
  condition a durability issue. 4b64528e3 (#1486), 4db067f8d (#1511) and c0ee15983 fixed races between reply writes and sync or
  checkpoint. 772c76a88 (2026) fixed skipped checkpoint blocks, and 306620e69 (2026) fixed a flush with writes in flight.
  0c9907e32 (2022), bb0053dd0 (2022) and 8ae07501b (2023) fixed log slots that were overwritten too early.
- Code analysis:
  - D-7: `replica.zig:7174` tests `sync_grid_done` (tables only, `replica.zig:10800-10805`) instead of `sync_content_done`
    (`replica.zig:10776`), while `docs/internals/sync.md:16` counts client replies as part of the state.
  - D-8: `replica.zig:7767` always asks for the lowest missing reply.
  - D-9: a reply write survives state sync (`replica.zig:10557-10560`) and collides with the faulty mark set for the same reply
    (`replica.zig:1010`, `client_replies.zig:176`).
  - D-10: read callbacks run before the local write (`replica.zig:3499`, `replica.zig:3538`), so the acknowledgement at
    `replica.zig:10899` can leave before the checkpoint's own blocks are stored.

**Affected code paths**: `op_prepare_ok_max` (`replica.zig:7172`), `on_view_set_checkpoint` (`replica.zig:2851`), `sync_dispatch`
(`replica.zig:10453`), `sync_superblock_update_start` (`replica.zig:10533`), `sync_enqueue_tables` (`replica.zig:10808`),
`client_sessions_open_callback` (`replica.zig:968`), `read_reply_sync` (`client_replies.zig:141`), `on_block` (`replica.zig:3454`), the
reply part of `repair` (`replica.zig:7767`), `op_repair_min` (`replica.zig:7250`).

**Suggested modeling approach**:
- Variables: per replica `checkpoint`, `parts` (which of superblock, checkpoint blocks, tables and replies are on disk), sync stage,
  `syncRange`; per client session the op of its latest reply; per replica and session a reply slot (clean, faulty, plus a write in
  flight); `lost[r]` for a permanently failed replica.
- Actions: `StartSync` (from `view`, cancels the commit), `InstallCheckpoint` (superblock write done), `StoreCheckpointBlocks`,
  `StoreTables`, `RepairReply` (lowest faulty slot only), `ReplyWriteDone`, `DuplicateRequest`, `WrapSlot`, `LosePermanently`.
- Granularity: storing the parts of a checkpoint must be separate steps, and reply writes must survive `StartSync`. Acknowledge
  with exactly the test in the code and state the documented meaning as an invariant.
- First configuration: N=3, 8 slots, compaction 2, pipeline 2, interval 2, one or two clients, 1 permanent failure, 1 partition.

**Priority**: High
**Rationale**: Highest number of historical fixes after Scenario 1. The code contradicts the written definition of a durable
checkpoint, and one consequence (a lost reply and a client that hangs) was reproduced in 25 of 25 runs.

### Scenario 4: Stale primary answering clients

**Mechanism**: A primary that has been replaced but does not know it still judges client sessions, and the check that should protect
the client compares view numbers that the client may not have learned yet.

**Evidence**:
- Historical: 1d337943a (2023, #662) introduced views in replies against exactly this. b1403c5c5 and a4367a85b (2021) fixed two earlier
  variants. 2b2753992 (2026) added the missing guard to the ping path only. c28d63ba1 and ca8f92fab (2025) changed the reply's
  view to the durable `log_view`, which opened D-13.
- Code analysis:
  - D-13: the request path (`replica.zig:6663-6681`) lacks the guard of the ping path (`replica.zig:6072-6073`). A backup commits before
    its new `log_view` is durable (`replica.zig:2994-2996`) and replies with the old view (`replica.zig:9021-9026`).
  - D-14: `replica.zig:6345-6358` and `replica.zig:6102-6117` evict upgraded clients whose view is still 0.

**Affected code paths**: `ignore_request_message` (`replica.zig:6296`), `ignore_ping_client` (`replica.zig:6057`),
`send_reply_message_to_client` (`replica.zig:9006`), `on_view_set_journal` (`replica.zig:2913`), and in the client `on_eviction`
(`client.zig:431`), `on_reply` (`client.zig:532`) and `send_request_with_hedging` (`client.zig:743`).

**Suggested modeling approach**:
- Variables: `clientView`, `clientSession`, the client's open request, sessions derived from the committed prefix of each replica,
  `logViewDurable` separate from `logView`, and `release[r]` for D-14.
- Actions: `SendRequest` (to the primary of `clientView` and to one arbitrary other replica), `Reply` by the primary and by one backup
  with view max(prepare view, durable `log_view`), `Evict`, `AcceptEviction` (if its view ≥ `clientView`).
- Granularity: installing the view, making it durable and committing must be separate steps on a backup.
- First configuration: N=4 (four different roles are needed), 3 views, 1 client, 2 ops, no storage faults.

**Priority**: Medium
**Rationale**: Reproduced, and the application sees a wrong result (its live session is reported as gone). No data is lost, and the
schedule needs a primary that is cut off from the replicas but not from clients.

### Scenario 5: Time, pulses and a primary that does not step down

**Mechanism**: A primary keeps its role as long as heartbeats and any commits get through, and internal *pulse* requests bypass the
checks that client requests have to pass.

**Evidence**:
- Historical: 7e211a63e (2024) made a primary with a bad clock abdicate; a56bfbc09 (2023) introduced abdication; 049dbe761 (2023) and
  db891999d (2023, #1377) fixed elections under one-way partitions and between two primaries; 419c24312 and c35b5e6ef (2025)
  fixed timers that were not stopped or not reset; f3ecc91bf (2024) introduced the pulse timer with the raw clock; 8c7473416
  (2026) replaced the heartbeat timeout by a failure detector.
- Code analysis (all by reading):
  - D-15: `replica.zig:3975` stamps pulses with the raw clock that `clock.zig:336` forbids for this use.
  - D-16: each committed pulse cancels the abdication started by dropped requests (`replica.zig:2292-2297`, `replica.zig:2334-2336`).
  - D-17: the same timer is not stopped when the clock synchronizes (`replica.zig:1978-1981`).
  - D-18: a primary whose own disk hangs keeps sending heartbeats (`replica.zig:4324-4331`).
  - D-19, D-20: one-way loss of requests, and replicas that cannot reach the primary. Both are acknowledged in the source
    (`replica.zig:2392-2395`, `src/vopr.zig:933-940`).
  - D-21: a stale primary's prepares count as heartbeats (`replica.zig:2046`).

**Affected code paths**: `on_pulse_timeout` (`replica.zig:3963`), `on_request` (`replica.zig:1940`), `on_prepare_ok` (`replica.zig:2244`),
`primary_pipeline_prepare` (`replica.zig:7337`), `commit_pipeline` (`replica.zig:4312`), `on_primary_abdicate_timeout`
(`replica.zig:3702`), `send_commit` (`replica.zig:11418`), `on_get_view` (`replica.zig:3022`).

**Suggested modeling approach**:
- Variables: `clockOffset[r]`, `clockSynced[r]`, `clusterTime`, `expiresAt` of one pending transfer; `abdicateTimer` (off or running),
  `abdicating`, `commitStuck[r]`; the set of links that are down, per direction.
- Actions: `Pulse` (raw clock), `ClientPrepare` (synchronized clock), `StartTimer`, `StopTimer` and `TimerFires` at exactly the code's
  start and stop points, `DiskHangs`, `Heartbeat` (sent unless abdicating).
- Granularity: a timer is a boolean that may fire at any time while it runs. No tick counting is needed.
- First configuration: D-15 needs only one primary and time as small integers. The liveness questions need N=3, 2 views and fairness on
  the timeouts named in § 5. They can be a separate small specification that shares the view-change actions.

**Priority**: Medium
**Rationale**: D-15 contradicts three documents and affects balances (early expiry), but nothing here was executed. The simulator
cannot find these cases, because simulated clocks are identical and simulated disks always complete.

### Scenario 6: Upgrade decision with stale votes

**Mechanism**: "All replicas are ready for the new release" is decided from the last message of each replica, without checking that the
replica is still in that state.

**Evidence**:
- Historical: 96fd8a450 (2024) raised the quorum to all replicas so that no replica is left behind. 755f0e7b5 (2024) and 3d36c98d8 (2024)
  fixed upgrade state that was left over after state sync or a cancelled commit.
- Code analysis: D-22, `replica.zig:1869-1871` (entries are replaced but never expire) and `replica.zig:4031-4041` (they count).

**Affected code paths**: `on_ping` (`replica.zig:1845`), `on_upgrade_timeout` (`replica.zig:3993`), `release_for_next_checkpoint`
(`replica.zig:10978`).

**Suggested modeling approach**:
- Variables: `available[r]` (releases on disk), `upgradeTargets` on the primary, `release[r]`.
- Actions: `InstallBinary`, `Advertise`, `Crash`, `RestartWithOlderBinary`, `PrepareUpgrade`.
- Granularity: advertising and counting are separate steps. An abstract log (committed or not) is enough.

**Priority**: Low
**Rationale**: Reproduced with a control, but the effect is one unavailable replica and the trigger is close to an operator error.

---

## 3. Modeling Recommendations

### 3.1 Model

| What | Why | How |
|---|---|---|
| Normal operation with a pipeline of at least 2 | Baseline. Torn writes below an intact op need two writes in flight (Scenario 1) | Prepares linked by checksum; per-op acknowledgement sets on the primary |
| View change with votes, nacks, present bits and canonical headers | Baseline, and target of Scenarios 1 and 2 | Translate `quorum_headers` (`replica.zig:11876-12018`) literally, including implicit nacks and both waiting results |
| Durable and volatile `view` and `log_view` | The durability gate protects every vote (`replica.zig:9379-9414`). D-13 lives in the gap | Two copies plus one superblock write in flight. A crash keeps only the durable copy |
| Installing headers before repair | A failed new primary votes again with a higher `log_view` (`replica.zig:2737`) | Separate actions for installing, repairing and starting the view |
| WAL slots with two copies and sector-wide header writes | Scenario 1 | See Scenario 1. Use an atomic durable append in the other configurations |
| `recovering_head` | Liveness of Scenario 1 (D-4) and D-20 | A status that ignores votes and leaves only on `view` |
| Log ring, checkpoints and the acknowledgement limit | Scenario 3; baseline safety of overwriting (`replica.zig:2213-2221`) | Constants of § 1.2; the limit as an operator with the code's three cases |
| State sync that interrupts a commit | Scenario 3; the most frequent source of crashes in the history | Stages idle, cancelling, updating; one superblock write for view, log and checkpoint |
| Client sessions, replies, duplicate requests, eviction | Scenarios 3 and 4; at-most-once execution | Sessions as a function of the committed prefix; reply slots as separate state |
| Disk loss and `recover` | Scenario 2 | See Scenario 2 |
| Pulses, cluster time, abdication | Scenario 5 | Small separate specification |
| Upgrade votes | Scenario 6 | Small separate specification, or a flag in the normal-operation model |

**How the parts interact.** These crossings cause most historical bugs and should be reachable in the model:

- *Crash between installing a view and storing it.* New prepares can be on disk while the superblock still has the old view. Recovery
  drops them by view range (`journal.zig:1299-1332`).
- *State sync against a running commit.* Sync waits for steps that cannot be interrupted, cancels the rest, and leaves reply writes
  running (`replica.zig:10415-10447`, `replica.zig:10557`).
- *Checkpoint against view change.* Both write the superblock. A view update started during another one is repeated from the callback
  (`replica.zig:9633-9645`).
- *Repair against normal operation.* Repair fills in below the head and must never move it (`replica.zig:7823-7858`).
- *Retired new primary.* If the view does not start, the replica votes again from its installed headers (`replica.zig:10325-10345`).

**Suggested order**: (1) baseline with atomic log append; (2) Scenario 2, which needs nothing else; (3) the slot model for Scenario 1;
(4) checkpoints and sync for Scenario 3; (5) client sessions for Scenario 4; (6) the two small specifications.

### 3.2 Do Not Model

| What | Why |
|---|---|
| State machine and storage engine (accounts, compaction, manifest) | Deterministic execution is assumed (§ 3.4). The replication layer sees a checkpoint as an identifier plus a set of blocks |
| Superblock copies and their quorum | A separate algorithm with its own fuzzer. The model needs only one atomic durable record. D-51 is a code-level row |
| Clock agreement (Marzullo's algorithm) | Only its result matters: an interval or no agreement |
| Repair budgets, backoff, jitter, commit stall, D-37, D-38 | Performance. Use "may resend at any time" |
| Block repair of single tables, scrubber, D-25 | Repair either succeeds or not. Treat all tables of a checkpoint as one part |
| Message bus, connection slots, message pool, D-35, D-36, D-50, D-54 | Local resource handling. The network model already covers loss and delay |
| Client library threads, D-32 to D-34, D-45, D-46 | Separate process with its own concurrency (Category B). D-33 would fit a small two-thread model, but it is already reproduced |
| Append-only file, change-data capture, REPL, multiversion file parsing, D-24, D-27 to D-31, D-47 | Tools outside the replication protocol; plain code defects |
| D-6, D-12, D-58 | Wrong constants or identifiers with a single deterministic failure; a test shows them faster than a model |
| Operating system differences, D-11, D-23, D-48, D-49, D-52, D-53, D-55, D-56 | Error mapping and flushes. The fault model below states what the replication layer may rely on |
| Standbys | They never vote or acknowledge (`replica.zig:8732`). They add states without affecting the Scenarios |
| Malformed messages, D-26, D-44 | Outside the project's threat model (#3775, #2448) |
| Simulator defects, D-39, D-40, D-60 | Test code |

### 3.3 Fault Model

| Fault | Effect in this system | Relevant to |
|-------|-----------------------|-------------|
| Crash and restart | Memory is lost; superblock, log, grid and replies survive (`replica.zig:650-905`). Can strike between the prepare write and the header write (`journal.zig:1856`), between installing a view and its superblock write (`replica.zig:9508`), and during recovery's own header writes (`journal.zig:1609-1660`) | Baseline, Scenarios 1 to 4 |
| Power loss with writes in flight | Each unfinished prepare write is kept, dropped or torn on its own, on several replicas at once; header writes are lost or kept per sector (`src/testing/storage.zig:6-24`) | Scenario 1 |
| Lost or misdirected write | A completed prepare or header write has no effect and the slot keeps its old, valid content (`journal.zig:2229-2253`, `docs/concepts/safety.md:62-71`, `src/vopr.zig:484`) | Scenario 1 |
| Corrupt or unreadable sector | A prepare, header, block or reply fails its checksum; the slot becomes faulty (`journal.zig:2204-2208`) | Scenarios 1 and 3 |
| Message loss, duplication, reordering | Any message, including old votes that arrive views later (`replica.zig:4088-4094` accepts duplicates) | Baseline, Scenarios 2 to 5 |
| Partition, including one direction only | A replica may be cut off from replicas but not from clients, or may send without receiving (`docs/internals/vsr.md:120`) | Baseline, Scenarios 2, 4, 5 |
| Permanent disk loss, then `recover` | Everything the replica promised is forgotten; the new file has a chosen view, `log_view` 0 and an empty log (`replica_reformat.zig:91-177`, `docs/operating/recovering.md`) | Scenarios 2 and 3 |
| Slow or hanging disk | IO never completes while the event loop runs on, so heartbeats continue (`docs/concepts/safety.md:69-71`, `docs/concepts/safety.md:88-89`) | Scenario 5 |
| Wrong OS clock | One replica's clock is far ahead or behind, even after an operator error (`clock.zig:40-46`) | Scenario 5 |
| Mixed releases | During an upgrade replicas run and offer different releases (`src/vsr.zig:1257-1261`) | Scenarios 4 and 6 |
| Client retry at another replica | Each request also goes to one random backup (`client.zig:743-753`), so duplicates reach several replicas | Scenarios 3 and 4 |

Suggested budgets: at most f crashes at a time (f = N − view-change quorum), one lost write, one permanent disk loss. For D-2 and D-3 allow
one power loss that hits all replicas at once.

### 3.4 Assumptions

About the environment:

- Peers are correct and the network is trusted: messages may be lost but not forged (#3775 and #2448 were closed as out of scope).
- At least one intact copy of every committed op exists among the replicas (`src/testing/storage.zig:14-16`). Do not lose the last copy.
- Two lost writes on the same slot may lose data (`journal.zig:2239`). Keep the lost-write budget at one per slot.
- At most one fault per superblock area, plus one at a write pending during a crash (`src/testing/storage.zig:9-11`).
- With two replicas or fewer, grid blocks are not damaged (`src/vopr.zig:492-494`).
- Execution and storage layout are deterministic, so equal checkpoints have equal ids (`replica.zig:2176-2197` panics otherwise).
- Operators replace a lost data file with `recover`, never with `format` (`docs/operating/recovering.md`), and give all replicas the same
  configuration.

About other parts of the system, checked during the analysis:

- "If a replica sends a `join_view` for a view, all its votes for that view are identical" (`replica_reformat.zig:18-21`). Not upheld after
  `recover`: D-5.
- "Recovery will never load a header into a slot and mark that slot faulty", with the on-disk header kept invalid
  (`journal.zig:1176-1197`). Not upheld: D-1.
- "Sending a `prepare_ok` signals that the replica has a recent checkpoint fully synced" (`docs/internals/sync.md:151`). Not upheld: D-7, D-10.
- The raw clock is "never used by the state machine" (`clock.zig:336`). Not upheld: D-15.

---

## 4. Proposed Extensions

| Extension | Variables | Purpose | Scope / Contract / Scenario |
|-----------|-----------|---------|------------|
| Two-copy log slots | `diskPrepare`, `diskHeader`, `headers`, `headersRedundant`, `dirty`, `faulty`, `walWrites` | Which evidence a crash leaves behind, sector by sector | Scenario 1; `journal.zig:1169-1195` |
| Durable view record | `sb.view`, `sb.logView`, `sb.viewHeaders`, `sbWrite` | Votes only from durable state; gap between memory and disk | Baseline; `replica.zig:9379-9414` |
| Nack and present bits | fields of `join_view`, `jvReceived` | Truncation and both waiting results | Baseline, Scenarios 1 and 2; `replica.zig:11876` |
| Uncertain head | `status = recovering_head`, `nonce` | A replica that does not vote | Scenario 1 (D-4), Scenario 5 (D-20) |
| View jumps | `checkpoint[r]` in `join_view` | Views that skip numbers | Scenario 2; `replica.zig:2684-2725` |
| Rebuilt replica | `incarnation[r]`, `lost[r]` | Forgotten votes and acknowledgements | Scenario 2; `replica_reformat.zig` |
| Ring and checkpoint | `checkpoint[r]`, slot = op mod slots, `ackLimit` | When a slot may be reused | Scenario 3; `replica.zig:7172`, `replica.zig:2213-2221` |
| Checkpoint parts | `parts[r]`, `syncStage[r]`, `syncRange[r]` | What an acknowledgement really covers | Scenario 3; `docs/internals/sync.md:46-47` |
| Reply slots | `replyFaulty`, `replyWrite`, `latestReply[client]` | Lost replies, starved repair, write surviving a sync | Scenario 3 (D-7 to D-9) |
| Client view | `clientView`, `clientSession`, reply view | Which primary the client trusts | Scenario 4 |
| Cluster time | `clockOffset`, `clockSynced`, `clusterTime`, `expiresAt` | Timestamps from the raw clock | Scenario 5 (D-15) |
| Abdication | `abdicateTimer`, `abdicating`, `commitStuck` | Whether a useless primary steps down | Scenario 5 (D-16 to D-19) |
| Release votes | `available[r]`, `upgradeTargets`, `release[r]` | Decision from old votes | Scenario 6, Scenario 4 (D-14) |

---

## 5. Proposed Invariants

| Invariant | Type | Description | Targets |
|-----------|------|-------------|---------|
| CommittedOpSurvives | Safety | An op that a primary committed is in the log or checkpoint, with the same checksum, of every primary that starts a later view | Scenarios 1 and 2; D-1, D-5 |
| NoDivergentCommit | Safety | Two replicas never execute different ops at the same op number | Baseline; D-1, D-5 |
| NackSound | Safety | No replica nacks a committed op that it has acknowledged since its last `recover`. Counts explicit bits and the implicit nack of a shorter vote | Scenario 1; D-1 |
| FaultySlotSticky | Safety | If the disk no longer holds an op that the replica acknowledged and that was not truncated or replaced since, the slot is faulty after every restart (`journal.zig:1169-1195`) | Scenario 1; D-1 |
| OneJoinViewPerView | Safety | All `join_view` messages of one replica for one view have the same head and headers (`replica.zig:4088-4094`, `replica_reformat.zig:18-21`) | Scenario 2; D-5 |
| SameLogViewAgree | Safety | Votes with equal `log_view` agree on every op that both list (`replica.zig:11684-11713`) | Baseline, Scenarios 1 and 2 |
| DurableViewGate | Safety | No `join_view`, `view` or `prepare_ok` leaves a replica before its `view` and `log_view` are durable (`replica.zig:9379-9414`) | Baseline |
| TruncateAboveCommitMax | Safety | Truncation never reaches the highest known commit (`replica.zig:11991-11993`) | Baseline; D-5, D-41 |
| ForfeitFindsPrimary | Safety | A forfeiting primary always finds a later view to jump to (`replica.zig:2715` is `unreachable`) | Baseline, Scenario 2 |
| WalOverwriteSafe | Safety | A slot is reused only if its old op is covered by a checkpoint that counts as durable (`replica.zig:2213-2221`) | Baseline, Scenario 3 |
| RepairNeverMovesHead | Safety | Repair never changes the head op (`replica.zig:7823-7858`, `replica.zig:2508`) | Baseline |
| CheckpointContentDurable | Safety | When a checkpoint counts as durable, a replication quorum holds all its parts, client replies included (`docs/internals/sync.md:16`, `docs/internals/sync.md:46-47`) | Scenario 3; D-7, D-10 |
| LatestReplyObtainable | Safety | While a client waits for the reply to an executed request, some replica that is not permanently lost has the reply, or still has the prepare unexecuted | Scenario 3; D-7 |
| ReplyWriteConsistent | Safety | A reply slot is never marked faulty while a write of that same reply is in flight and can be read (`client_replies.zig:166-177`) | Scenario 3; D-9 |
| EvictionSound | Safety | A client accepts `no_session` only if a committed `register` evicted its session, and `client_release_too_high` only if the cluster has not reached its release | Scenario 4; D-13, D-14 |
| ReplyViewCovers | Safety | If a client holds a reply with view v, every normal primary with a view ≥ v has that op (`replica.zig:9013-9016`) | Scenario 4; D-13 |
| AtMostOnce | Safety | No client request is executed twice, and no request is *prepared* after its session was evicted. Do not require "never executes after eviction", see D-43 | Baseline, Scenario 4 |
| PulseTimestampBounded | Safety | Every timestamp is at most max(previous + 1, upper bound of the agreed time interval) | Scenario 5; D-15 |
| UpgradeQuorumCurrent | Safety | When an upgrade is prepared, every replica that was counted still has the target release available | Scenario 6; D-22 |
| ViewChangeCompletes | Liveness | If a view-change quorum of replicas stays up and connected, some later view starts. Guaranteed actions: `exit_view` resend (`replica.zig:3739`), view-change timeout (`replica.zig:3751`), `join_view` resend (`replica.zig:3759`), `get_view` resend (`replica.zig:3774`), repair (`replica.zig:7604`). Crashes, storage faults and message loss inside that quorum must stop. No acknowledged op may have lost all copies | Scenario 1; D-2, D-3, D-4 |
| PrimaryServesOrSteps | Liveness | If a client keeps sending and a view-change quorum is healthy, its request commits or a later view starts. Guaranteed actions: request resend (`client.zig:666`), abdication timer while it runs (`replica.zig:3702`), missed heartbeats (`replica.zig:3739`). Partitions between healthy replicas must stop; the fault under test (clock, disk, request loss) may stay | Scenario 5; D-16, D-18 to D-20 |
| RepliesEventuallyRepaired | Liveness | A missing reply that a connected peer holds is eventually stored. Guaranteed action: repair timeout (`replica.zig:3795`). Crashes and message loss must stop; one other reply may be unobtainable for ever | Scenario 3; D-8 |

NoDivergentCommit, CommittedOpSurvives and the liveness rows are the properties to report. NackSound, FaultySlotSticky and
OneJoinViewPerView fail earlier in the same schedules and give shorter counterexamples.

---

## 6. Findings Pending Verification

### 6.1 Model-Checkable

| ID | Description | Expected invariant violation | Scenario |
|----|-------------|----------------------------|------------|
| MC-1 | Can a replica that lost one prepare write nack that op after two restarts, so that a committed op is truncated? (D-1) | FaultySlotSticky, NackSound, CommittedOpSurvives | Scenario 1 |
| MC-2 | Can a power loss with two prepares in flight leave an unacknowledged op that no quorum can serve or nack? (D-2, D-3) | ViewChangeCompletes | Scenario 1 |
| MC-3 | Can a crash between the two log writes leave a running quorum unable to elect a primary because one member is in `recovering_head`? (D-4) | ViewChangeCompletes | Scenario 1 |
| MC-4 | Can a vote sent before a disk loss complete a quorum that misses an op acknowledged after `recover`? For which N, and which offset is enough? (D-5) | OneJoinViewPerView, CommittedOpSurvives | Scenario 2 |
| MC-5 | Can a checkpoint count as durable while the latest reply of a waiting client is missing, and can one permanent failure then lose it? (D-7) | CheckpointContentDurable, LatestReplyObtainable | Scenario 3 |
| MC-6 | Can one unobtainable reply keep all others from being repaired? (D-8) | RepliesEventuallyRepaired | Scenario 3 |
| MC-7 | Can a reply write that survives a state sync meet a slot marked faulty for the same reply? (D-9) | ReplyWriteConsistent | Scenario 3 |
| MC-8 | Can a synced replica vouch for a checkpoint before that checkpoint's own blocks are stored, and does log replay always compensate? (D-10) | CheckpointContentDurable | Scenario 3 |
| MC-9 | Can a replaced primary evict a session that is alive in the current view? With which N? (D-13) | EvictionSound, ReplyViewCovers | Scenario 4 |
| MC-10 | Can a primary on the old release evict a client that the upgraded cluster accepts? (D-14) | EvictionSound | Scenario 4 |
| MC-11 | Can a pulse move cluster time beyond what a quorum of clocks supports? (D-15) | PulseTimestampBounded | Scenario 5 |
| MC-12 | Can a primary that serves no client keep its role for ever, because of pulses, a hanging disk or one-way loss? (D-16, D-18, D-19, D-20) | PrimaryServesOrSteps | Scenario 5 |
| MC-13 | Can the abdication timer fire on a healthy primary, or a stale primary delay the failover without bound? (D-17, D-21) | None expected: D-17 costs one view change, D-21 a bounded delay. Check that neither can repeat for ever (PrimaryServesOrSteps) | Scenario 5 |
| MC-14 | Can the cluster upgrade while a counted replica no longer has the release? (D-22) | UpgradeQuorumCurrent | Scenario 6 |

### 6.2 Defect Ledger

Sixty suspected defects at the analyzed commit. The Evidence column says for each row whether it was reproduced or found by reading only.
Reproduction files are under `/mnt/run/tmp/ca/`; the report explains how to run them. "PR" and "#" numbers refer to the GitHub
repository.

| ID | Location | Trigger | Wrong behavior | Evidence | Category | Verification | Scenario | Known |
|----|----------|---------|----------------|----------|----------|--------------|----------|-------|
| D-1 | `src/vsr/journal.zig:1292`, `src/vsr/journal.zig:1574`, `src/vsr/journal.zig:1690`, `src/vsr/journal.zig:2154`, `src/vsr/replica.zig:8878` | A backup acknowledges op X, but its prepare write was lost or misdirected (one storage fault). It restarts and marks the slot faulty. Before X is repaired, any redundant-header write to the same 16-header sector happens (a recovery fix or a neighbour's append) and the backup restarts again. A view change then runs without the replica that still holds X. | After the second restart the slot loads as clean, so the backup nacks X in its `join_view`. An op that was committed and acknowledged to the client is truncated and a different op is committed in its place. | `src/vsr/journal.zig:1572-1575` invalidates the redundant header of a faulty slot, then `src/vsr/journal.zig:1292-1297` overwrites all redundant headers with the valid in-memory ones and `src/vsr/journal.zig:1690` asserts that both are equal, so the branch meant to write an invalid header (`src/vsr/journal.zig:2154-2159`) never runs. This breaks the rule stated at `src/vsr/journal.zig:1176-1195`. Regression from ed329c5c2 (0.16.25). Reproduced with N=3 on unmodified journal code: the fork is caught at `src/testing/cluster/state_checker.zig:234`; a control that keeps the invalid headers is safe. The simulator avoids this fault (`src/testing/storage.zig:572-579`). Files: `/mnt/run/tmp/ca/scratch_main/s1.log`, `s1_control.log`. | protocol | MC | Scenario 1 | none |
| D-2 | `src/vsr/journal.zig:1779`, `src/vsr/journal.zig:1455` | Op N is queued. While its prepare write is in flight, another header of the same 16-header sector is written. A power loss then tears N on a replication quorum (2 of 3 replicas). | Queueing N reset its in-memory redundant header to `reserved`, and the neighbour's write put that on disk. Recovery can no longer prove that N was torn, so N is not truncated and no view change completes, or the replicas open in `recovering_head`. N was never acknowledged. | `src/vsr/journal.zig:1779-1780` resets the header; `src/vsr/journal.zig:1455` gives up when it finds a reserved one. Reproduced with N=3 in two write layouts; with the reset limited to never-used slots, one layout recovers alone and the other recovers together with PR #3901, which on its own fixes neither. From ed329c5c2 (0.16.25). Files: `/mnt/run/tmp/ca/work_i1/`. | protocol | MC | Scenario 1 | none |
| D-3 | `src/vsr/journal.zig:1391`, `src/vsr/journal.zig:1378`, `src/vsr/journal.zig:1381`, `src/vsr/journal.zig:1433` | Power loss with several prepares in flight: op N is torn on a replication quorum and intact nowhere, while the later op N+1 reached the disk. | N lies below the range searched for torn prepares, so it stays faulty and is neither nacked nor present. The new primary reports `complete_invalid` and no view ever starts, although N was never acknowledged. | Range starts above the newest intact op (`src/vsr/journal.zig:1391-1403`), other slots are skipped (`src/vsr/journal.zig:1433-1435`); deadlock result at `src/vsr/replica.zig:11997-12005`. Reproduced with 2 or 3 of 3 and 3 or 6 of 6 replicas torn. Files: `/mnt/run/tmp/ca/work_i1/`. | protocol | MC | Scenario 1 | PR #3901 (open, not merged) fixes this layout but not D-2 |
| D-4 | `src/vsr/journal.zig:2341`, `src/vsr/replica.zig:7085`, `src/vsr/replica.zig:6834`, `src/vsr/replica.zig:6907` | After a view change an op is prepared again in the new view. A backup crashes between the prepare write and the redundant-header write (or restarts while the stale slot is still on disk), and the primary is lost before the backup receives a `view` message. | Recovery case @O marks the slot faulty, so the head is uncertain and the backup opens in `recovering_head`, where it ignores `exit_view` and `join_view`. With 2 of 3 intact replicas running, no view change completes. No storage fault is needed. | Case @O at `src/vsr/journal.zig:2341`; head check `src/vsr/replica.zig:7085`; ignored messages `src/vsr/replica.zig:6834-6840`, `src/vsr/replica.zig:6907-6913`; only exit is `on_view` (`src/vsr/replica.zig:2763`). Reproduced in three variants with controls. Files: `/mnt/run/tmp/ca/work_i2/m1_repro.patch`, `repro3.log`. | protocol | MC | Scenario 1 | #1376 (open) covers the non-voting `recovering_head`; #1787 reported this deadlock and is closed, but its fix (PR #1821) was removed by PR #2711 |
| D-5 | `src/vsr/replica_reformat.zig:173`, `src/vsr/replica.zig:2701` | N=5 or 6. A lagging would-be primary R forfeits view x, jumps several views ahead and sends its `join_view` for x+k to W, which is then partitioned. R's disk is lost. The other replicas start view x+1, and `tigerbeetle recover` gives the new R the view `client.view + 2`, which is below x+k. The new R acknowledges an op there; then W is reconnected and completes its quorum with the old `join_view`. | View x+k starts without the op, which was committed and acknowledged to the client. The loss is silent if the only replica that knew of the commit is down; otherwise a replica panics at `src/vsr/replica.zig:9696`. | The reasoning at `src/vsr/replica_reformat.zig:14-21` assumes that views advance by one, but a forfeiting primary jumps up to N-1 views (`src/vsr/replica.zig:2701-2725`) and a syncing replica skips one more (`src/vsr/replica.zig:10238-10247`). Reproduced for N=5 (also silently) and N=6; with `client.view + replica_count` the op survives. N=4 is reasoned only; N=3 cannot lose data. Files: `/mnt/run/tmp/ca/scratch_d6/d6_repro_tests.patch`, `B1_silent.log`, `B1_r5.log`, `B1_r6.log`. | protocol | MC | Scenario 2 | none |
| D-6 | `src/tigerbeetle/main.zig:643` | The cluster was formatted with release A, upgraded to B, and has not passed its third checkpoint (op 2879 in production). An operator runs `tigerbeetle recover` with the current binary B. | The new file's root checkpoint carries release B, so its checkpoint id differs from the rest of the cluster. The recovered replica panics on every start until the cluster has passed its third checkpoint. | The release is part of the checkpoint id (`src/vsr/superblock.zig:384-388`, `src/vsr/superblock.zig:444-446`). Reproduced: panics at `src/vsr/replica.zig:7985` and `src/vsr/superblock.zig:1057`; recovering with release A works. The simulator always reformats with the first release (`src/testing/cluster.zig:864`). Files: `/mnt/run/tmp/ca/scratch_d6/rel_production.log`, `rel_late.log`. | low-level | CR | — | none |
| D-7 | `src/vsr/replica.zig:7174`, `src/vsr/replica.zig:10800` | N=3. Replica B2 state-syncs to a checkpoint that only A0 has and still lacks a client's latest reply, yet acknowledges ops beyond that checkpoint. The WAL wraps, the view changes, and B1, which had prepared but not executed the request, syncs past it. A0 then fails for good. | The checkpoint counts as durable although one of its parts is missing. The client's reply no longer exists on any replica, so the client retries forever. | `op_prepare_ok_max` checks only tables (`src/vsr/replica.zig:10804`), not `sync_content_done` (`src/vsr/replica.zig:10776`), while `docs/internals/sync.md:16`, `docs/internals/sync.md:46-47` and `docs/internals/sync.md:151` include client replies. Reproduced in 25 of 25 seeds; 0 of 25 with the earlier gate. The gate was relaxed on purpose in d4d444099 (PR #3023) to fix a liveness bug, so restoring it is not a fix. Files: `/mnt/run/tmp/ca/work_d3/run/directed_p6_*.log`. | protocol | MC | Scenario 3 | none |
| D-8 | `src/vsr/replica.zig:7767` | A replica has several faulty client-reply slots, and no reachable peer has the reply of the lowest one while that client is idle. | Repair always asks for the lowest faulty slot, so the replies in all higher slots are never requested although peers have them. This keeps the window of D-7 open without limit. | `faulty.first_set()` at `src/vsr/replica.zig:7767` is the only background request for replies; block repair rotates its queue "to avoid starvation" (`src/vsr/replica.zig:11346`). Reproduced in 25 of 25 seeds; 0 of 25 with a random slot. Files: `/mnt/run/tmp/ca/work_d3/`. | protocol | MC | Scenario 3 | none |
| D-9 | `src/vsr/client_replies.zig:176`, `src/vsr/replica.zig:1010` | A client-reply write is still in flight when state sync installs a checkpoint with the same session entry. A duplicate request or a peer's `get_reply` arrives before the write or the repair completes. | `read_reply_sync` finds a matching write for a slot marked faulty, its assertion fails and the replica panics. | `src/vsr/replica.zig:998-1012` marks the slot faulty without looking at pending writes, and `src/vsr/replica.zig:10557-10560` clears only the faulty bits. Callers: `src/vsr/replica.zig:6710`, `src/vsr/replica.zig:3241`. Reproduced by holding the write back; not seen in 2,977 random simulator runs. #1486 and #1511 fixed only the case of a non-matching write. Files: `/mnt/run/tmp/ca/work_d3/run/directed1.log`. | concurrency | MC | Scenario 3 | none |
| D-10 | `src/vsr/replica.zig:3499`, `src/vsr/replica.zig:10804`, `src/vsr/replica.zig:10899` | State sync completes and no table lies in the sync range, for example after a long read-only phase. | The replica acknowledges ops that vouch for the checkpoint before the free-set, client-session and manifest blocks of that checkpoint are on its disk. | `fulfill_block` runs the read callbacks (`src/vsr/replica.zig:3499`) before the local write is submitted (`src/vsr/replica.zig:3538`), and nothing waits for those writes. State reproduced in 15 of 15 seeds; WAL replay compensated and no data was lost. Files: `/mnt/run/tmp/ca/work_d3/directed_p1.py`. | protocol | MC | Scenario 3 | none |
| D-11 | `src/storage.zig:411`, `src/vsr.zig:205`, `src/stdx/io/darwin.zig:22` | macOS only: power loss after a state-synced replica has acknowledged and before its next flush. | Grid blocks that the acknowledgement vouched for were written without a flush and can be lost. | Grid writes are not synchronous (`src/vsr.zig:205`, `src/stdx/io/darwin.zig:22`) and the commit path flushes only at a checkpoint (`src/vsr/replica.zig:5143-5151`), while the acknowledgement leaves at `src/vsr/replica.zig:10899`. By reading; the sync range in the superblock limits the damage. | low-level | CR | — | none |
| D-12 | `src/vsr/journal.zig:1395` | Production configuration: the newest op in a replica's WAL is exactly a checkpoint op, the replica state-syncs to that checkpoint in a quiet cluster, and it restarts (crash or automatic upgrade) before a newer prepare arrives. | An assertion that can never hold with the production constants fails on every start, so the replica stays down until its data file is replaced. | `assert(op_prepare_max_slot.index == op_checkpoint_slot.index)` needs `op_prepare_max` to be one WAL length above the checkpoint, but it is checkpoint + 1008 with 1024 slots (`src/vsr.zig:1689-1693`); with the test constants it always holds. Reproduced in the simulated cluster with a pipeline of 3, and with an edited production data file (3 of 3 starts). From 87cb2cbff (0.16.4). PR #3901 would remove this code. Files: `/mnt/run/tmp/ca/work_i1/tb_vopr/`. | low-level | CR | — | none |
| D-13 | `src/vsr/replica.zig:6679`, `src/vsr/replica.zig:9021`, `src/vsr/client.zig:444` | N>=4. A client's `register` from view v is unknown to the primary of v+1, which is cut off from the replicas but not from clients, and commits in v+2. A backup that has just entered v+2 replies with view v, the primary's reply is lost, and the client's next request reaches the primary of v+1. | That stale primary sends a `no_session` eviction, which the client accepts. The application is told that its session is gone although it is alive. | The request path (`src/vsr/replica.zig:6663-6681`) lacks the guard `commit_min >= session` that the ping path has (`src/vsr/replica.zig:6072-6073`). The reply keeps the old view because the backup commits before its log view is durable (`src/vsr/replica.zig:2994-2996`, `src/vsr/replica.zig:9021-9026`). Reproduced with 5 replicas. From 0.16.58. Files: `/mnt/run/tmp/ca/work_d4/f2_run2.log`. | protocol | MC | Scenario 4 | none |
| D-14 | `src/vsr/replica.zig:6353`, `src/vsr/replica.zig:6111` | During an upgrade the primary on the old release is cut off from the replicas but not from clients. The others finish the upgrade, and an upgraded client (still at view 0) sends a request or ping to the old primary. | The client is evicted with `client_release_too_high` although the cluster already runs its release. | Both paths require only status normal and being primary (`src/vsr/replica.zig:6345-6358`, `src/vsr/replica.zig:6102-6117`); a new client's view 0 passes the client's own check (`src/vsr/client.zig:444`). Reproduced with N=3. The simulator's clients always use the first release (`src/vopr.zig:426`). Files: `/mnt/run/tmp/ca/work_d4/f3_run.log`. | protocol | MC | Scenario 4 | none |
| D-15 | `src/vsr/replica.zig:3975`, `src/vsr/replica.zig:1974` | The primary's OS clock is ahead of the others, its pipeline is idle for 100 ms and a pulse is due (always the case after a start or a state sync). | The pulse is stamped with the unsynchronized clock and every replica adopts it. Pending transfers expire early, and cluster time stays ahead even after the clock is corrected. | `src/vsr/replica.zig:3975` reads the raw clock although `src/vsr/clock.zig:335-336` says it "should never be used by the state machine"; the clock check is skipped for client 0 (`src/vsr/replica.zig:1974`); the value survives `src/vsr/replica.zig:7386-7394` and `src/vsr/replica.zig:5502`. Contradicts `docs/concepts/safety.md:41-44`, `docs/coding/time.md:33-37` and `docs/ARCHITECTURE.md:496-499`. By reading. Simulated replicas share one clock (`src/testing/cluster.zig:262-264`). | protocol | MC | Scenario 5 | none |
| D-16 | `src/vsr/replica.zig:2336`, `src/vsr/replica.zig:2293`, `src/vsr/replica.zig:1980` | The primary's clock is unsynchronized while pending transfers keep expiring, at least one every 10 s or so. | Every client request is dropped, but each expiry pulse still commits and stops or clears the abdication timer, so the primary keeps its role and the cluster accepts no client request. | Requests start the timer (`src/vsr/replica.zig:1978-1981`); any acknowledged prepare clears it (`src/vsr/replica.zig:2292-2297`, `src/vsr/replica.zig:2334-2336`); pulses skip the clock check (`src/vsr/replica.zig:1974`). 7e211a63e added the timer on the assumption that a commit means progress. By reading. | protocol | MC | Scenario 5 | none |
| D-17 | `src/vsr/replica.zig:1980`, `src/vsr/replica.zig:3712` | One client request is dropped before the primary's clock has synchronized, then the clock synchronizes and no prepare follows for 10 s. | The timer is not stopped by the synchronization, so a healthy idle primary stops its heartbeats and forces an unnecessary view change. | Start at `src/vsr/replica.zig:1978-1981`, effect at `src/vsr/replica.zig:3702-3713` and `src/vsr/replica.zig:11428-11436`; no code stops the timer when the clock synchronizes. By reading. | protocol | MC | Scenario 5 | none |
| D-18 | `src/vsr/replica.zig:4324`, `src/vsr/replica.zig:2334`, `src/vsr/replica.zig:4904` | N>=3. The primary's disk hangs or is very slow while its event loop keeps running. | Heartbeats continue and the abdication timer is stopped once a prepare has its quorum. At most 8 more prepares are acknowledged, then the cluster accepts nothing although all backups are healthy. | `commit_pipeline` returns while a commit is in progress (`src/vsr/replica.zig:4324-4331`); the timer covers replication only (`src/vsr/replica.zig:2334-2336`); a full pipeline drops requests (`src/vsr/replica.zig:6807-6810`); disk IO has no timeout. Contradicts `docs/concepts/safety.md:54-57` and `docs/concepts/safety.md:88-89`. By reading. Simulated disks always complete. | protocol | MC | Scenario 5 | none |
| D-19 | `src/vsr/replica.zig:2392` | Requests to the primary are lost while its heartbeats still arrive, and nothing is in flight. | The primary never learns of the requests and never abdicates, so the cluster serves no client. | The gap is described at `src/vsr/replica.zig:2392-2395`; the test `src/vsr/replica_test.zig:479-495` asserts the unavailability and has the wanted behavior commented out. By reading. | protocol | MC | Scenario 5 | acknowledged TODO at `src/vsr/replica.zig:2392`, not fixed |
| D-20 | `src/vsr/replica.zig:3033`, `src/vsr/replica.zig:6243`, `src/vopr.zig:876` | A replica, especially one in `recovering_head`, loses only its link to the primary while the rest of the cluster is connected. | Only the primary answers `get_view`, so the replica cannot catch up or vote. If the primary then fails, the remaining voters may be too few. | `src/vsr/replica.zig:3033` asserts that the answering replica is primary; `get_view` is sent only to `primary_index(view)` (`src/vsr/replica.zig:3784`). The simulator exempts the case (`src/vopr.zig:875-876`, `src/vopr.zig:933-959`). By reading. | protocol | MC | Scenario 5 | acknowledged TODO at `src/vopr.zig:938`, not fixed |
| D-21 | `src/vsr/replica.zig:2046`, `src/vsr/replica.zig:2062` | A stale primary keeps resending a prepare above the backups' heads while the current primary is down. | The prepare counts as a heartbeat for the failure detector before its view is checked, which delays the failover by up to about 20 s. | The signal at `src/vsr/replica.zig:2046` precedes the view check at `src/vsr/replica.zig:2062`. By reading; the delay is bounded. | protocol | MC | Scenario 5 | none |
| D-22 | `src/vsr/replica.zig:1869`, `src/vsr/replica.zig:4032` | A replica advertises the new release and then stops. The last remaining replica receives the new binary afterwards. | The stopped replica's vote still counts, so the cluster upgrades although not all replicas are ready. If that replica returns with an older binary, it cannot start. | Entries are only replaced, never expired (`src/vsr/replica.zig:1869-1871`), and counted at `src/vsr/replica.zig:4031-4041`; `src/vsr.zig:1257-1261` requires all replicas. Reproduced with N=3 and a control. Files: `/mnt/run/tmp/ca/scratch_d6/U1.log`. | protocol | MC | Scenario 6 | none |
| D-23 | `src/storage.zig:237`, `src/storage.zig:408` | The kernel returns a byte count that is not a multiple of 4096 for a data-file read, for example because the file was truncated to an unaligned length. | The continuation of the partial read fails an alignment assertion and the replica aborts, on every start if the read happens during startup. | `src/storage.zig:237` runs before the offset is advanced at `src/storage.zig:243`, while `src/storage.zig:46-76` is written to handle such reads. Reproduced with real processes: with 512 bytes cut off the data file, 6 of 6 starts abort; without the assertion the replica runs. With 4,340 bytes cut off it depends on timing (1 of 8 clusters). The write path has the same assertion (`src/storage.zig:408`), no trigger known. Files: `/mnt/run/tmp/ca/scripts/i1_e2e_3987.py`. | low-level | CR | — | #3987 (open, not fixed) |
| D-24 | `src/cdc/amqp.zig:995`, `src/cdc/amqp.zig:977`, `src/cdc/amqp.zig:1013` | The AMQP broker sends a heartbeat while a publish has been sent only partially. | The 8 heartbeat bytes land inside the message payload and corrupt the AMQP stream, so the CDC process fails and has to publish again. | The only guard looks at the heartbeat state (`src/cdc/amqp.zig:977`), not at the pending publish (`src/cdc/amqp.zig:709-718`). Reproduced over real TCP in 3 of 3 runs. Files: `/mnt/run/tmp/ca/work_i1/tb_sym/`. | concurrency | CR | — | #3986 (open, not fixed) |
| D-25 | `src/vsr/free_set.zig:469`, `src/vsr/grid.zig:1221`, `src/vsr/replica.zig:3324` | Replicas run with different `--limit-storage` values, and the one with the larger limit requests a block beyond the other's limit. | The smaller replica trips a bit-set bounds assertion and panics instead of ignoring the request. | `maybe(grid.free_set.is_free(address))` evaluates its argument (`src/stdx/stdx.zig:400-402`), which indexes the free set with the peer's address. By reading. | low-level | CR | — | none |
| D-26 | `src/vsr/replica.zig:7528` | A peer sends a `register` request with a valid checksum and nonzero fields in the body. | The primary fails an assertion and panics instead of rejecting the request. | `src/vsr/replica.zig:7528` asserts on unvalidated input; `src/vsr/message_header.zig:628-644` checks only the size of the body. By reading; correct clients send zeros. | low-level | CR | — | none |
| D-27 | `src/aof.zig:449`, `src/aof.zig:461` | `aof recover` replays a log in which pending transfers expired. | Pulses are skipped, so nothing expires during the replay. Transfers that were accepted after an expiry are rejected and missing from the recovered cluster, and the tool exits with code 0. | `src/aof.zig:449` drops every reserved operation, which makes the `.pulse` case at `src/aof.zig:460-461` unreachable, while `src/vsr/replica.zig:11464-11465` turns native pulses off because they are "replayed". Regression from 99f176e52 (0.15.0). Reproduced with real binaries. Files: `/mnt/run/tmp/ca/scratch_d6/aof/pulse2/`. | low-level | CR | — | none |
| D-28 | `src/aof.zig:174` | `aof merge` runs on more than 1,024 entries. | The tool aborts at entry 1,025, and a log of that length with duplicates from a restart cannot be recovered. | The unflushed-entry assertion counts up (`src/aof.zig:174`), but the merge loop (`src/aof.zig:741-776`) never flushes; `test "aof merge" {}` is empty (`src/aof.zig:1072`). From 57f7eceaa. Reproduced with the real binary. Files: `/mnt/run/tmp/ca/scratch_d6/aof/merge1/`. | low-level | CR | — | none |
| D-29 | `src/aof.zig:531`, `src/aof.zig:689` | The `size` field of one AOF entry is damaged (torn entry or bit flip) and `aof merge` reads the file. | All later entries of that file are dropped as a "truncated entry at EOF", and the tool exits with code 0. | The read length comes from the unverified size (`src/aof.zig:529-535`) before the magic number and checksum are checked. Reproduced: 500 of 900 entries kept. Files: `/mnt/run/tmp/ca/scratch_d6/aof/merge3/`. | low-level | CR | — | none |
| D-30 | `src/aof.zig:427`, `src/vsr/client.zig:378`, `src/aof.zig:364`, `src/vsr.zig:1463` | `aof recover` replays a log written by clients of two releases, or is run a second time against the same cluster. | The first case aborts on an assertion. A second run hangs, or with another release leaves a cluster that panics on its next start. | The tool copies the logged release (`src/aof.zig:427`), which the client asserts to be its own (`src/vsr/client.zig:378`); the client id is fixed (`src/aof.zig:364`); the second register carries timestamp 1, which later fails `src/vsr.zig:1463`. Reproduced with real binaries, N=1. Files: `/mnt/run/tmp/ca/scratch_d6/aof/a3*/`. | low-level | CR | — | none |
| D-31 | `src/multiversion.zig:1093` | The file at the binary path is 64 MiB or larger (128 MiB for debug builds). | The replica aborts on an assertion instead of rejecting the file. | `src/multiversion.zig:1132` expects that the buffer can be full, then `binary_read` is called again and asserts that it is not. Reproduced at startup; the one-second monitor uses the same functions. Files: `/mnt/run/tmp/ca/scratch_d6/aof/m1/`. | low-level | CR | — | none |
| D-32 | `src/clients/c/tb_client/context.zig:786`, `src/clients/c/tb_client/context.zig:577` | The C client is evicted while one request is in flight and at least one more batch is queued. | The queued batches never complete, and the next submit fails an assertion that aborts the host application. | Eviction cancels only the request in flight (`src/clients/c/tb_client/context.zig:786-787`); the next submit asserts that nothing is queued (`src/clients/c/tb_client/context.zig:576-577`). Regression from 7fc2b414c (0.18.0). Reproduced with the real server and library. Files: `/mnt/run/tmp/ca/work_d4/f1/f1.c`. | low-level | CR | — | none |
| D-33 | `src/clients/c/tb_client/signal.zig:132`, `src/clients/c/tb_client/signal.zig:54`, `src/clients/c/tb_client/signal.zig:100` | The application calls `tb_client_deinit` while the IO thread handles an earlier notification and has already read `listening` as true. | The stop notification is lost, the IO thread waits forever and `tb_client_deinit` never returns. | Reading `listening` and changing the state are two steps (`src/clients/c/tb_client/signal.zig:132-142`), and `notify` returns early when already notified (`src/clients/c/tb_client/signal.zig:100`); the caller blocks at `src/clients/c/tb_client/context.zig:945-946`. From 8fa614b98 (0.16.26). Reproduced with the real library after 7,059 to 36,692 open/submit/close cycles. Files: `/mnt/run/tmp/ca/work_d4/f1/f11.c`, `sig/stress.zig`. | concurrency | CR | — | none |
| D-34 | `src/clients/c/tb_client/signal.zig:45`, `src/clients/c/tb_client/context.zig:389` | `tb_client_init` cannot create its IO thread, for example because of a process limit. | The error path fails an assertion and aborts the host application instead of returning `TB_INIT_SYSTEM_RESOURCES`. | `errdefer context.signal.deinit()` (`src/clients/c/tb_client/context.zig:389`) runs while the signal is still listening, which `src/clients/c/tb_client/signal.zig:45` forbids. Reproduced. Files: `/mnt/run/tmp/ca/work_d4/f1/f7.c`. | low-level | CR | — | none |
| D-35 | `src/message_bus.zig:342`, `src/message_bus.zig:515` | Creating a socket fails while a client reconnects, for example because the application is out of file descriptors. | The failure is documented as tolerated, but the caller then fails an assertion and the process aborts. | `src/message_bus.zig:507` says "Failure is silent and returns the connection to an unused state"; `src/message_bus.zig:342` asserts that the connections are used. From bbfb444d3 (0.16.32). Reproduced on the client side. Files: `/mnt/run/tmp/ca/work_d4/f1/f4.c`. | low-level | CR | — | none |
| D-36 | `src/vsr/client.zig:328`, `src/message_bus.zig:477`, `src/message_bus.zig:902` | A replica is unreachable while enough new clients connect to fill every connection slot of another replica. | The returning replica gets no slot for up to about 30 s, which can keep the cluster unavailable that much longer. | New clients count as `client_likely`, which `reclaim_connection` does not evict (`src/message_bus.zig:474-477`) although its comment lists any client. The identifying ping (`src/vsr/client.zig:326-328`) is dropped because no connection exists yet. Reproduced with 2 real replicas and 10 slots. Files: `/mnt/run/tmp/ca/work_d4/f5/f5.c`. | low-level | CR | — | none |
| D-37 | `src/vsr.zig:772` | The network drops messages for a while during sustained pipelining, then the oldest prepare reaches its quorum. | `Timeout.reset()` keeps the backed-off interval, so the next lost prepare is resent only after up to several seconds instead of 250 ms. | `reset` clears `attempts` and `ticks` but not `after_dynamic` (`src/vsr.zig:772-778`), which only `start` restores (`src/vsr.zig:845-852`). Used at `src/vsr/replica.zig:2332`, `src/vsr/replica.zig:3647`, `src/vsr/replica.zig:3671`. By reading. | low-level | CR | — | none |
| D-38 | `src/vsr/clock.zig:372` | A two-replica cluster, or a three-replica cluster with one replica unreachable. | The primary never measures a round-trip time (or keeps the last one), so every resend after the first uses the 300 ms default even on a fast network. | The loop skips the replica's own sample, but the count is compared with a quorum that includes it (`src/vsr/clock.zig:361-380`). Regression from 72e7087ec. By reading. | low-level | CR | — | none |
| D-39 | `src/vopr.zig:1287` | A simulated cluster fails to converge and the simulator checks whether a client reply is missing. | Replies that are never stored, or that were resent in a later view, count as lost. Runs that are really stuck are then reported as PASSED. | Header-only replies are not stored (`src/vsr/client_replies.zig:7-8`), and a resent reply gets a new checksum (`src/vsr/replica.zig:9042-9043`). Measured with an injected bug: 67 of 111 stuck clusters passed. Test code only. Files: `/mnt/run/tmp/ca/work_d3/tb_blind2/`, `tb_mut/`. | low-level | CR | — | none |
| D-40 | `src/testing/packet_simulator.zig:335` | The simulator draws the same side for all nodes in the `uniform_partition` mode. | When all nodes were already on side `true`, the correction changes nothing and no node is isolated. | `src/testing/packet_simulator.zig:333-336`; line 307 promises "Guaranteed to isolate at least one replica". Test code only. By reading. | low-level | CR | — | PR #3938 (open, not merged) |
| D-41 | `src/vsr/replica.zig:11993` | In a two-replica cluster one data file is lost and recreated with `tigerbeetle format`, which the documentation forbids. | A replica aborts on an assertion with no explanation. The assertion protects committed data, but the operator is not told what is wrong. | The empty replica nacks everything and one nack is enough with N=2; `docs/operating/recovering.md` forbids `format` here, and `recover` needs a healthy cluster. Reproduced with real processes. Files: `/mnt/run/tmp/ca/scripts/i1_e2e_3641.py`. | low-level | CR | — | #3641 (open, not fixed) |
| D-42 | `src/vsr/client_sessions.zig:291` | More clients register than `clients_max` allows, and the session with the oldest commit belongs to a client that is still alive but idle. | The live client is evicted, because only the age of the last commit is considered. | `src/vsr/client_sessions.zig:291` picks the smallest commit. The maintainers treat it as intended. | protocol | CR | — | #3944 (closed), PR #3945 (closed, not merged); by design |
| D-43 | `docs/reference/sessions.md:43`, `src/vsr/replica.zig:5842` | A session is evicted while one of its requests is already prepared. | The request still executes, although the documentation says that no future request of an evicted session will ever execute. | `src/vsr/replica.zig:5842-5843` handles this case on purpose. Reproduced; the request executes once. Documentation defect. Files: `/mnt/run/tmp/ca/work_d4/f9_run.log`. | low-level | CR | — | none |
| D-44 | `src/vsr/message_header.zig:200`, `src/vsr/replica.zig:1676`, `src/vsr/replica.zig:1777`, `src/vsr/replica.zig:1880`, `src/vsr/client.zig:507`, `src/message_buffer.zig:141` | A peer sends a header with a valid checksum but an unexpected field: reserved or unknown command, client 0, replica out of range, or an odd release list. | The receiving process panics or stops instead of dropping the message. | Each location asserts on or indexes with an unvalidated field. By reading; no correct peer of a supported release was found to send such a message. | low-level | CR | — | #316 (open, unknown command is a deliberate stop); #3775 and #2448 (closed as out of scope) |
| D-45 | `src/clients/c/tb_client/context.zig:314` | A client is created on macOS while the system-wide limit of open files is reached, or on Windows while Winsock reports that it is not ready, busy or of another version. | The host application aborts at `unreachable` instead of receiving an error. | `src/clients/c/tb_client/context.zig:311-315` maps two errors and treats the rest as impossible, but the setup can return more of them: `src/stdx/posix.zig:1079` (macOS), `src/stdx/windows.zig:367-369` (Windows). Not on Linux: since 0.18.0 clients use epoll there (`build.zig:247-251`), so the refused io_uring of #3913 no longer matters. By reading. | low-level | CR | — | #3913 (closed, fixed for Linux in 0.18.0) and PR #3914 (open, not merged) |
| D-46 | `src/clients/node/node.zig:28`, `src/clients/node/node.zig:31`, `src/clients/node/node.zig:73` | The Node client is loaded in more than one JavaScript environment, for example in worker threads. | Process-wide N-API values from one environment are used in another and the process crashes. | Module-level variables at `src/clients/node/node.zig:28` and `src/clients/node/node.zig:31`, set at `src/clients/node/node.zig:73`. By reading. | concurrency | CR | — | #3664 (open) and PR #3905 (open, not merged) |
| D-47 | `src/repl/terminal.zig:294` | The terminal answers the REPL's cursor-position queries out of order. | The REPL crashes. | `src/repl/terminal.zig:288-306` asks twice and does not match replies to requests. By reading. | low-level | CR | — | #3846 (open) and PR #3929 (open, not merged) |
| D-48 | `src/stdx/io/linux.zig:757`, `src/storage.zig:449` | A data-file write returns EAGAIN. | The replica panics with "impossible write", while a read with the same error is retried. | Writes map EAGAIN to `WouldBlock` (`src/stdx/io/linux.zig:757`); reads retry (`src/stdx/io/linux.zig:615-620`). By reading; no file system is known to do this for writes. | low-level | CR | — | none |
| D-49 | `src/stdx/io/linux.zig:1566` | The data file is a block device that is still held briefly by the previous process at a restart. | The exclusive open fails at once, whereas the lock on a regular file is retried. | `src/stdx/io/linux.zig:1566` has no retry, `src/stdx/io/linux.zig:1590` does. Inferred from the difference, not executed. | low-level | CR | — | none |
| D-50 | `src/message_pool.zig:91`, `src/message_bus.zig:117` | Every message budget of a replica is at its maximum and all connections are in use, including the extra one for an explicit shutdown. | The message pool is sized for one connection too few and could run out, which stops the process. | `src/message_pool.zig:91` counts one connection fewer than `src/message_bus.zig:117` since 9720e47bc. By reading; theoretical. | low-level | CR | — | none |
| D-51 | `src/vsr/superblock.zig:1398`, `src/vsr/superblock.zig:1423` | A damaged superblock copy is repaired at startup. | The repaired copy is never read back, so a failed repair is not noticed, although a branch exists that expects a check. | On open the write callback goes straight back to `repair` (`src/vsr/superblock.zig:1193-1197`), while every other caller reads the copies again (`src/vsr/superblock.zig:1199-1201`); the "just verified" branch (`src/vsr/superblock.zig:1398-1401`) is never reached. By reading; the other copies still form a quorum. | low-level | CR | — | none |
| D-52 | `src/stdx/io/darwin.zig:1130` | macOS: `F_FULLFSYNC` fails, for example with an IO error. | The code falls back to a plain `fsync`, which may succeed and hide the error, so data is assumed to be durable. | `src/stdx/io/darwin.zig:1127-1130`; the comment calls it "of dubious safety". By reading. | low-level | CR | — | acknowledged TODO at `src/stdx/io/darwin.zig:1127`, not fixed |
| D-53 | `src/storage.zig:432`, `src/storage.zig:433`, `src/storage.zig:456` | A write returns a temporary EIO, ETIMEDOUT or 0 bytes. | The replica panics instead of retrying. | Three panics, each with a comment that describes the case. By reading; a restart recovers. | low-level | CR | — | acknowledged TODOs at `src/storage.zig:431-456`, not fixed |
| D-54 | `src/message_bus.zig:150`, `src/message_bus.zig:335`, `src/message_bus.zig:509` | A replica's address changes, or only the lower-numbered replica is unable to open connections. | Addresses are fixed at the start and a replica dials only replicas with a higher index, so the link is not re-established until processes are restarted. | `src/message_bus.zig:150`, `src/message_bus.zig:335`. By reading. | low-level | CR | — | #74 and #3925 (closed, not planned) |
| D-55 | `src/stdx/io/windows.zig:932`, `src/storage.zig:336` | Windows: a data-file read hits a bad sector. | The error arrives as `error.Unexpected` and the replica panics, where Linux zeroes the sector and repairs it. | `src/stdx/io/windows.zig:924-933` does not map the device error; `src/storage.zig:336-351` panics on it. By reading. | low-level | CR | — | none |
| D-56 | `src/stdx/io/darwin.zig:726` | macOS: `send` returns a network error such as ENETUNREACH. | The code treats it as `unreachable` and aborts. | `src/stdx/io/darwin.zig:726`. By reading; it is not known whether macOS returns these errors on a connected socket. | low-level | CR | — | none |
| D-57 | `src/vsr/replica.zig:5634` | Replicas run with different `--limit-request` values, and a client registers through the primary with the larger one. | A backup with the smaller limit fails an assertion when it executes the register, on every replay. | `src/vsr/replica.zig:5634-5635` compares the agreed limit with the local one. By reading; a configuration mismatch. | low-level | CR | — | none |
| D-58 | `src/tigerbeetle/main.zig:297` | The replicas of a new cluster are formatted with different releases. | Their root checkpoints differ, and replicas panic once prepares carry the id of the first checkpoint. | Same cause as D-6; the check fails at `src/vsr/replica.zig:2176-2197`. Nothing compares the releases earlier. By reading. | low-level | CR | — | related to #621 (open): the configuration is not part of the root prepare |
| D-59 | `src/vsr/replica.zig:12447`, `src/vsr/replica_reformat.zig:78` | None at present, both functions are unused. | `PipelineCache.empty()` returns the opposite of its name, and `done()` returns a field that does not exist and would not compile if it were used. | By reading; no callers. | low-level | CR | — | none |
| D-60 | `src/vopr.zig:1102` | The simulator diagnoses a stuck cluster whose disks have the torn layout of D-2 or D-3. | Its diagnosis looks able to reach `unreachable` and crash instead of reporting the result. | `src/vopr.zig:1094-1107`. Inferred from the code, no run was made. Test code only. | low-level | CR | — | none |

---

## 7. Reference Pointers

**Full analysis**: [analysis-report.md](analysis-report.md)

**Key source files**

| Topic | Location |
|---|---|
| WAL recovery rules and case table | `journal.zig:1169-1200`, `journal.zig:1240-1700`, `journal.zig:2204-2344` |
| WAL writes | `journal.zig:1749-1960`, `journal.zig:2122-2167` |
| Start of a replica, head op | `replica.zig:650-905`, `replica.zig:7044-7098` |
| Prepare, acknowledge, commit | `replica.zig:1940-2452`, `replica.zig:4401-4760`, `replica.zig:8675-8820` |
| View change | `replica.zig:2549-3018`, `replica.zig:8822-8975`, `replica.zig:9765-9960`, `replica.zig:10123-10410`, `replica.zig:11640-12080` |
| Durable view | `replica.zig:9379-9420`, `replica.zig:9508-9680` |
| Repair | `replica.zig:2455-2546`, `replica.zig:7604-8500` |
| Checkpoint and op limits | `src/vsr.zig:1580-1720`, `src/constants.zig:36-74`, `replica.zig:4994-5396`, `replica.zig:7120-7335` |
| State sync | `replica.zig:2851-2911`, `replica.zig:10415-10975` |
| Sessions, replies, eviction | `replica.zig:5746-5850`, `replica.zig:6057-6120`, `replica.zig:6296-6812`, `replica.zig:9006-9060`, `client_replies.zig`, `client.zig:431-760` |
| Time, pulses, abdication | `clock.zig:320-445`, `replica.zig:3591-3790`, `replica.zig:3963-3991`, `replica.zig:11418-11500` |
| `recover` | `replica_reformat.zig` |
| Upgrade | `replica.zig:1845-1892`, `replica.zig:3993-4060`, `replica.zig:10939-11015` |
| Simulator and its exemptions | `src/vopr.zig:800-1160`, `src/testing/storage.zig:1-60`, `src/testing/cluster/state_checker.zig` |

**Design documents in the repository**: `docs/internals/vsr.md`, `docs/internals/sync.md`, `docs/internals/upgrades.md`,
`docs/operating/recovering.md`, `docs/concepts/safety.md`, `docs/coding/time.md`. There is no TLA+ specification in the repository.

**Issues and pull requests**: open #3987, #3986, PR #3901, #1376, #3641; closed #1787, #661, #662, #1377, #1378, #1486, #1494, #1510, #1511,
#2767, #3944; merged PR #1821, PR #2711, PR #2996, PR #3023.

**Fixed defects that make good regression targets** (they must *not* occur in the current model): 97faa1caa (nack counted for a missing
header), d8e3f429f (faulty mark lost on `view`), 8b5363f80 (sync finished before replies were stored), 10e3f5106 with 200236fa2 (op without a canonical
header could not be nacked), 8ae07501b (slot reused before the checkpoint had a quorum). Details in the report.

**Papers**
- Liskov, Cowling: *Viewstamped Replication Revisited*, MIT-CSAIL-TR-2012-021.
- Alagappan et al.: *Protocol-Aware Recovery for Consensus-Based Storage*, FAST 2018 (truncation by nacks).
- Howard, Malkhi, Spiegelman: *Flexible Paxos: Quorum Intersection Revisited*, 2016.
