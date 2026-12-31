------------------------------ MODULE base ------------------------------
(***************************************************************************)
(* TigerBeetle replication (Viewstamped Replication Revisited with         *)
(* protocol-aware recovery and flexible quorums).                          *)
(*                                                                         *)
(* Source: tigerbeetle/tigerbeetle at commit aea893f02983.                 *)
(* Files without a directory are in src/vsr/, "client.zig" is              *)
(* src/vsr/client.zig, "vsr.zig" is src/vsr.zig, "constants.zig" is        *)
(* src/constants.zig.                                                      *)
(*                                                                         *)
(* The module models the implementation, not the paper.  A handler of the   *)
(* code is an operator that maps the state of one replica to its next      *)
(* state; an action applies one handler.  One message handler, one timeout *)
(* handler or one IO completion is one atomic step (replica.zig is a       *)
(* single-threaded event loop).                                            *)
(*                                                                         *)
(* Abstractions that hold everywhere                                       *)
(*  - A checksum is the pair <<op, view>>.  A primary prepares every op at *)
(*    most once per view, so the pair identifies a prepare; PrepareIdUnique*)
(*    checks this.  Everything else in a prepare header is in "cat".       *)
(*  - The network is a set of messages.  A message is never removed, so it *)
(*    can be lost (never received), duplicated, delayed and reordered.     *)
(*    Resending an identical message is a stuttering step.                 *)
(*  - Quorums are evaluated on the messages that exist when the quorum     *)
(*    acts.  Receiving a vote that does not complete a quorum has no       *)
(*    effect of its own.                                                   *)
(*  - Requests for repair (get_view, get_headers, get_prepare, get_reply,  *)
(*    get_blocks) are implicit: the responding step is enabled exactly when*)
(*    the requester would send the request.                                *)
(*  - Every reply has a body (HasBody).  A reply without one is rebuilt    *)
(*    from the session table and never needs repair.                       *)
(*  - A single replica (solo) and standbys are not modelled.               *)
(***************************************************************************)
EXTENDS Integers, Sequences, FiniteSets, TLC

CONSTANTS
    ReplicaCount,       \* number of voting replicas, >= 2
    Client,             \* clients; {} = the primary prepares anonymous ops
    Nil,                \* "no client"

    SlotCount,          \* constants.zig: journal_slot_count
    SlotsPerSector,     \* journal.zig: headers_per_sector (16 in production)
    WriteIops,          \* constants.zig:523 journal_iops_write_max
    Compaction,         \* constants.zig: lsm_compaction_ops
    Pipeline,           \* constants.zig: pipeline_prepare_queue_max
    CacheCapacity,      \* replica.zig:12410 PipelineCache.capacity
    ClientsMax,         \* constants.zig:81 clients_max

    Checkpointing,      \* FALSE: the log is never wrapped, checkpoint 0 for ever
    AsyncWal,           \* FALSE: a prepare and its header are durable at once
    AsyncSuperblock,    \* FALSE: a superblock write completes in the same step
    AsyncCommit,        \* FALSE: a commit (and its checkpoint data) is one step
    AsyncReplies,       \* FALSE: client_replies.zig writes complete at once
    TrackTime,          \* timestamps and clocks (Scenario 5, D-15)
    TrackAbdication,    \* abdication timer, heartbeats, hanging disk (Scenario 5)
    OldRelease,         \* release that every replica runs at the start
    NewRelease          \* release that can be installed; = OldRelease: no upgrade

ASSUME
    /\ ReplicaCount \in 2..6
    /\ SlotCount % SlotsPerSector = 0
    /\ Pipeline >= 1 /\ CacheCapacity >= Pipeline
    /\ OldRelease <= NewRelease

(***************************************************************************)
(* Quorums, vsr.zig:1212-1273                                              *)
(***************************************************************************)
Min(a, b) == IF a < b THEN a ELSE b
Max(a, b) == IF a > b THEN a ELSE b
SubSat(a, b) == IF a > b THEN a - b ELSE 0          \* Zig "-|"
CeilDiv(a, b) == (a + b - 1) \div b
MaxOf(S) == CHOOSE x \in S : \A y \in S : y <= x
MinOf(S) == CHOOSE x \in S : \A y \in S : x <= y
\* The guard P as one value.  TLC follows every true branch of a guard, and generates the
\* same successor once for each combination: 2^n times for n ops with two true branches.
Once(P) == P = TRUE

Replica == 0..(ReplicaCount - 1)

\* vsr.zig:1221-1229; quorum_replication_max = 3 (config.zig:157)
QuorumReplication ==
    IF ReplicaCount = 2 THEN 2 ELSE Min(3, CeilDiv(ReplicaCount, 2))
\* vsr.zig:1231-1234
QuorumViewChange ==
    IF ReplicaCount = 2 THEN 2 ELSE ReplicaCount - QuorumReplication + 1
\* vsr.zig:1244-1246
QuorumNack == ReplicaCount - QuorumReplication + 1
\* vsr.zig:1253-1264
QuorumUpgrade == ReplicaCount

\* replica.zig:6948
Primary(view) == view % ReplicaCount

(***************************************************************************)
(* Checkpoint arithmetic, vsr.zig:1652-1720 and constants.zig:40-74        *)
(***************************************************************************)
CheckpointInterval ==
    SlotCount - Compaction - Compaction * CeilDiv(2 * Pipeline, Compaction)

CheckpointAfter(c) == IF c = 0 THEN CheckpointInterval - 1
                               ELSE c + CheckpointInterval
\* Only defined for c > 0 (null for the root checkpoint).
Trigger(c) == c + Compaction
PrepareMax(c) == Trigger(c) + 2 * Pipeline
CheckpointDurable(c, commit) == c = 0 \/ commit > Trigger(c) + Pipeline

ASSUME Checkpointing =>
    /\ CheckpointInterval >= Pipeline                    \* constants.zig:71
    /\ CheckpointInterval >= Compaction                  \* constants.zig:72
    /\ CheckpointInterval % Compaction = 0               \* constants.zig:73

(***************************************************************************)
(* Prepare headers                                                         *)
(***************************************************************************)
HeaderOf(n, v) == LET pair == <<n, v>> IN pair
Root == HeaderOf(0, 0)                  \* Header.Prepare.root
NoHeader == HeaderOf(-1, -1)
Reserved(s) == HeaderOf(s, -1)          \* Header.Prepare.reserve: op = slot index
Corrupt(s) == HeaderOf(s, -2)           \* fails its checksum
Blank(op) == HeaderOf(op, -1)           \* vsr.zig:1376 Headers.jv_blank

IsValid(h) == h[2] >= 0
IsReserved(h) == h[2] = -1
IsCorrupt(h) == h[2] = -2

Slots == 0..(SlotCount - 1)
Slot(op) == op % SlotCount                           \* journal.zig slot_for_op
Sectors == 0..((SlotCount \div SlotsPerSector) - 1)
SectorOf(s) == s \div SlotsPerSector
SectorSlots(k) == {s \in Slots : SectorOf(s) = k}

(***************************************************************************)
(* Variables                                                               *)
(***************************************************************************)
VARIABLES
    rep,    \* rep[r]: memory of replica r (lost in a crash)
    disk,   \* disk[r]: superblock, WAL, grid and replies of replica r
    msgs,   \* messages sent so far
    cat,    \* contents of every prepare: <<op, view>> -> record
    cli,    \* cli[c]: state of client c
    env,    \* environment: lost disks, incarnations, clocks, links, binaries
    hist    \* history variables, used by properties only (see "History")

vars == <<rep, disk, msgs, cat, cli, env, hist>>

(***************************************************************************)
(* rep[r] is a record:                                                     *)
(*  status     "down", "recovering", "recovering_head", "normal",          *)
(*             "view_change"                                               *)
(*  view, logView, op, commitMin, commitMax                                *)
(*  hdr, red   journal.headers, journal.headers_redundant                  *)
(*  dirty, faulty   sets of slots                                          *)
(*  inh        prepare_inhabited + prepare_checksums                       *)
(*  pw         prepares whose write to the prepare ring is in flight       *)
(*  hq         per header sector the FIFO of header writes [h, sec]        *)
(*  fix        sectors that recover_fix() still has to rewrite             *)
(*  pipe       prepares in the pipeline queue or cache                     *)
(*  vh         view_headers: [cmd, hs], hs from high to low op             *)
(*  jvq, own   join_view_quorum; the would-be primary's vote to itself     *)
(*  sbq        superblock writes in flight, [k, st]                        *)
(*  cs, cop    commit stage (see "Commit stages"), the prepare committed   *)
(*  opened     state_machine_opened                                        *)
(*  sess       client_sessions: per client [ses, h, slot], ses = 0 = no    *)
(*             entry, h = the prepare whose reply is the latest one        *)
(*  syncing    "idle", "canceling", "updating_checkpoint"                  *)
(*  syncMsg    the view message that state sync works on                   *)
(*  tables     sync_tables_op_range, <<>> = null                           *)
(*  blocksWr   checkpoint blocks received but not yet written to the grid  *)
(*  replyFaulty, replyWr   client_replies.faulty; per client the writes in *)
(*             flight and queued, [h, trig]                                *)
(*  pts        state_machine.prepare_timestamp (Scenario 5)                *)
(*  abdicating, abdTimer, oks, pulse   Scenario 5                          *)
(*  rel, targets, upgrade   running release and upgrade state (Scenario 6) *)
(*                                                                         *)
(* disk[r] is a record:                                                    *)
(*  sb         superblock.working: [view, logView, vh, cmax, ckpt, sess,   *)
(*             smin, smax, rel]; ckpt is the header of the checkpoint op,  *)
(*             sess the client sessions in the checkpoint                  *)
(*  prep, hdrs the two WAL rings                                           *)
(*  blocksOk   the current checkpoint's own blocks are in the grid;        *)
(*  prevOk     the same for the previous checkpoint                        *)
(*  tmiss      ops whose tables are missing in the grid                    *)
(*  reply      per client the prepare whose reply is stored                *)
(***************************************************************************)

(***************************************************************************)
(* Journal in memory, journal.zig                                          *)
(***************************************************************************)
\* journal.zig:460 header_with_op
HeaderWithOp(m, op) ==
    IF op < 0 THEN NoHeader
    ELSE LET e == m.hdr[Slot(op)]
         IN  IF IsValid(e) /\ e[1] = op THEN e ELSE NoHeader

HasHeader(m, h) == m.hdr[Slot(h[1])] = h
\* journal.zig:540 has_prepare
HasPrepare(m, h) == HasHeader(m, h) /\ Slot(h[1]) \notin m.dirty

\* journal.zig:2179 writing: the prepares being written to slot s (at most one)
WritesAt(m, s) ==
    {h \in m.pw : Slot(h[1]) = s} \cup
    {m.hq[SectorOf(s)][i].h : i \in {j \in DOMAIN m.hq[SectorOf(s)] :
                                Slot(m.hq[SectorOf(s)][j].h[1]) = s}}
WritingExact(m, h) == h \in WritesAt(m, Slot(h[1]))
WritesExecuting(m) ==
    Cardinality(m.pw) +
    Cardinality(UNION {{<<k, i>> : i \in DOMAIN m.hq[k]} : k \in Sectors})

\* journal.zig:499 op_maximum
JournalOpMaximum(m) ==
    MaxOf({0} \cup {m.hdr[s][1] : s \in {x \in Slots : IsValid(m.hdr[x])}})

\* journal.zig:1724 remove_entry (prepare_inhabited is kept on purpose)
RemoveEntries(m, S) ==
    [m EXCEPT !.hdr = [s \in Slots |-> IF s \in S THEN Reserved(s) ELSE @[s]],
              !.red = [s \in Slots |-> IF s \in S THEN Reserved(s) ELSE @[s]],
              !.dirty = @ \ S,
              !.faulty = @ \ S]

\* journal.zig:1705 remove_entries_from: a reserved header has op = slot index
\* and is removed (and becomes clean) by the same comparison, line 1715.
RemoveEntriesFrom(m, opMin) ==
    RemoveEntries(m, {s \in Slots : m.hdr[s][1] >= opMin})

\* journal.zig:1749 set_header_as_dirty
SetHeaderAsDirty(m, h) ==
    LET s == Slot(h[1])
        e == m.hdr[s]
    IN  IF e = h THEN m                                          \* line 1762
        ELSE IF IsReserved(e)
        THEN [m EXCEPT !.hdr[s] = h, !.dirty = @ \cup {s}]       \* line 1771
        ELSE [m EXCEPT !.hdr[s] = h,                             \* line 1775
                       !.red[s] = Reserved(s),                   \* line 1779 (D-2)
                       !.dirty = @ \cup {s},
                       !.faulty = @ \ {s}]

(***************************************************************************)
(* WAL recovery, journal.zig:1240-1701                                     *)
(***************************************************************************)
\* journal.zig:2302-2343: decision for more than one replica.  "hd" is the
\* redundant header and "pr" the header of the prepare, both as read from disk.
RecoveryCase(hd, pr, opPrepareMax, opMax) ==
    IF IsCorrupt(pr) THEN "vsr"                                  \* @A @B @C
    ELSE IF IsCorrupt(hd) /\ IsReserved(pr) THEN "vsr"           \* @D
    ELSE IF IsValid(pr) /\ pr[1] > opPrepareMax THEN "cut"       \* @H
    ELSE IF IsCorrupt(hd)
         THEN IF pr[1] = opMax THEN "fix" ELSE "vsr"             \* @F @E
    ELSE IF IsReserved(hd)
         THEN IF IsReserved(pr) THEN "nil" ELSE "fix"            \* @L @G
    ELSE IF hd[1] > opPrepareMax THEN "cut"                      \* @I @J
    ELSE IF IsReserved(pr) THEN "vsr"                            \* @K
    ELSE IF hd[1] < pr[1] THEN "fix"                             \* @M
    ELSE IF hd[1] > pr[1] THEN "vsr"                             \* @N
    ELSE IF hd[2] # pr[2] THEN "vsr"                             \* @O (D-4)
    ELSE "eql"                                                   \* @P

\* vsr.zig SlotRange.contains for head # tail, wrapping around the ring
InSlotRange(s, head, tail) ==
    IF head < tail THEN head <= s /\ s <= tail
                   ELSE s >= head \/ s <= tail

\* journal.zig:1359-1483 torn_prepares: slots that may be emptied because the
\* damaged prepare was certainly never acknowledged.
TornSlots(d, case, opCheckpoint, opPrepareMax, opMax) ==
    LET pmSlot == Slot(opPrepareMax)
        head == Slot(opMax + 1)
        tail == IF opCheckpoint > 0 /\ opMax = opCheckpoint
                THEN Slot(opPrepareMax - 1) ELSE pmSlot          \* line 1394
        InRange(s) == IF head = tail THEN s = pmSlot             \* line 1430
                                     ELSE InSlotRange(s, head, tail)
        cand == {s \in Slots : case[s] = "vsr" /\ InRange(s)}
    IN  IF \/ opMax < opCheckpoint                               \* line 1378
           \/ opMax >= opPrepareMax                              \* line 1381
           \/ \E s \in cand :
                 \/ ~IsValid(d.hdrs[s])                          \* 1447, 1455
                 \/ ~IsCorrupt(d.prep[s])                        \* line 1459
           \/ Cardinality(cand) > WriteIops                      \* line 1471
        THEN {}
        ELSE cand

\* vsr.zig:1490 view_for_op.  hs: headers from high to low op.
ViewForOp(hs, op, logView) ==
    LET valid == {i \in DOMAIN hs : IsValid(hs[i])}
        oldest == hs[MaxOf(valid)]
        exact == {i \in valid : hs[i][1] = op}
        above == {i \in valid : hs[i][1] > op}
        below == {i \in valid : hs[i][1] < op}
    IN  IF op < oldest[1] THEN [min |-> 0, max |-> oldest[2]]     \* line 1506
        ELSE IF op > hs[1][1] THEN [min |-> logView, max |-> logView]
        ELSE IF exact # {}
             THEN LET v == hs[MaxOf(exact)][2] IN [min |-> v, max |-> v]
        ELSE [min |-> hs[MinOf(below)][2], max |-> hs[MaxOf(above)][2]]

\* journal.zig:1240-1341 recover_slots.  Returns the journal part of the memory.
RecoverSlots(d, opCheckpoint, opPrepareMax) ==
    LET ops == {d.hdrs[s][1] : s \in {x \in Slots : IsValid(d.hdrs[x])}}
               \cup {d.prep[s][1] : s \in {x \in Slots : IsValid(d.prep[x])}}
        opMax == MaxOf({0} \cup ops)                             \* line 1260
        case == [s \in Slots |->
                    RecoveryCase(d.hdrs[s], d.prep[s], opPrepareMax, opMax)]
        torn == TornSlots(d, case, opCheckpoint, opPrepareMax, opMax)
        dec == [s \in Slots |-> IF s \in torn THEN "cut_torn" ELSE case[s]]
        \* journal.zig:1485-1577 recover_slot
        hdr0 == [s \in Slots |->
                    IF dec[s] \in {"eql", "fix"} THEN d.prep[s] ELSE Reserved(s)]
        faulty0 == {s \in Slots : dec[s] = "vsr"}
        dirty0 == {s \in Slots : dec[s] \in {"vsr", "fix"}}
        \* journal.zig:1572-1575 invalidates the redundant header of a faulty
        \* slot, and lines 1292-1297 then copy "headers" over all of them, so
        \* that the invalid header is lost again (D-1).
        red0 == hdr0
        \* journal.zig:1313-1332: drop headers that do not fit the log view
        drop == {s \in Slots :
                    /\ IsValid(hdr0[s])
                    /\ LET vr == ViewForOp(d.sb.vh, hdr0[s][1], d.sb.logView)
                       IN  hdr0[s][2] < vr.min \/ hdr0[s][2] > vr.max}
    IN  [hdr |-> [s \in Slots |-> IF s \in drop THEN Reserved(s) ELSE hdr0[s]],
         red |-> [s \in Slots |-> IF s \in drop THEN Reserved(s) ELSE red0[s]],
         dirty |-> dirty0 \ drop,
         faulty |-> faulty0 \ drop,
         \* journal.zig:1270-1274
         inh |-> [s \in Slots |->
                    IF IsValid(d.prep[s]) THEN d.prep[s] ELSE Reserved(s)]]

\* journal.zig:2122 header_sector: a copy of headers_redundant
HeaderSector(m, k) == [s \in SectorSlots(k) |-> m.red[s]]

(***************************************************************************)
(* Limits of one replica                                                   *)
(***************************************************************************)
\* replica.zig:7101 op_checkpoint: from superblock.working, i.e. durable
CkptOp(d) == d.sb.ckpt[1]
\* replica.zig:7106 op_checkpoint_sync
CkptOpSync(m, d) ==
    IF m.syncing = "updating_checkpoint" THEN m.syncMsg.ckpt[1] ELSE CkptOp(d)
\* replica.zig:7114 op_checkpoint_next
CkptOpNext(d) == CheckpointAfter(CkptOp(d))

PrepareMaxFor(c) ==
    IF Checkpointing THEN PrepareMax(CheckpointAfter(c)) ELSE SlotCount - 1
OpPrepareMax(d) == PrepareMaxFor(CkptOp(d))                       \* 7138
OpPrepareMaxSync(m, d) == PrepareMaxFor(CkptOpSync(m, d))         \* 7143
\* replica.zig:7130 op_checkpoint_next_trigger; never reached without checkpoints
NextTrigger(d) == IF Checkpointing THEN Trigger(CkptOpNext(d)) ELSE SlotCount
NextDurable(d, commit) ==
    Checkpointing /\ CheckpointDurable(CkptOpNext(d), commit)

\* replica.zig:10800 sync_grid_done
SyncGridDone(m) == m.opened /\ m.tables = <<>>

\* replica.zig:7172-7191 op_prepare_ok_max: "sync_grid_done" covers the tables,
\* not the client replies (D-7) and not blocks whose local write is still
\* in flight (D-10).
OpPrepareOkMax(m, d) ==
    IF ~Checkpointing THEN SlotCount
    ELSE IF \/ SyncGridDone(m)                                    \* line 7174
            \/ CheckpointDurable(CkptOp(d), m.commitMax)          \* line 7180
    THEN NextTrigger(d) + Pipeline
    ELSE Trigger(CkptOp(d)) + Pipeline                            \* line 7188

\* replica.zig:7250-7292 op_repair_min
OpRepairMin(m, d) ==
    LET c == CkptOpSync(m, d) IN
    IF ~Checkpointing THEN 0
    ELSE IF CheckpointDurable(c, m.commitMax)
         THEN IF m.op = c THEN c                                  \* line 7262
              ELSE IF m.op > OpPrepareMaxSync(m, d)
                   THEN SubSat(m.op + 1, SlotCount)               \* line 7274
              ELSE IF c = 0 THEN 0 ELSE c + 1                     \* line 7277
         ELSE SubSat(c + 1, CheckpointInterval)                   \* line 7282

\* replica.zig:7297-7310 op_repair_max
OpRepairMax(m, d) ==
    Min(m.commitMax, Max(OpPrepareMaxSync(m, d), m.op))

\* replica.zig:11075-11123 valid_hash_chain_between
ChainBetween(m, lo, hi) ==
    \A op \in lo..hi :
        LET h == HeaderWithOp(m, op) IN
        /\ h # NoHeader
        /\ op > lo => cat[h].pv = HeaderWithOp(m, op - 1)[2]

\* replica.zig:11019-11071 valid_hash_chain
ValidHashChain(m, d) ==
    /\ m.op >= OpRepairMax(m, d)                                  \* line 11026
    /\ m.op # CkptOp(d)                                           \* line 11040
    /\ ChainBetween(m, Max(m.commitMin, CkptOp(d) + 1), m.op)     \* line 11057

\* A prepare that this replica can read: from the pipeline cache, or from the
\* WAL if the read succeeds (journal.zig:723-932)
Readable(m, d, h) ==
    LET s == Slot(h[1]) IN m.inh[s] = h /\ d.prep[s] = h
Available(m, d, h) == Once(h \in m.pipe \/ Readable(m, d, h))

\* replica.zig:12480 PipelineCache.insert
CacheInsert(pipe, h) ==
    {x \in pipe : x[1] % CacheCapacity # h[1] % CacheCapacity} \cup {h}

(***************************************************************************)
(* A handler works on S = [m, d, out, g]: memory and disk of the replica,  *)
(* messages sent in this step, history.                                    *)
(***************************************************************************)
Load(r) == [m |-> rep[r], d |-> disk[r], out |-> {}, g |-> hist]
Send(S, msg) == [S EXCEPT !.out = @ \cup {msg}]
\* An assertion of the code.  A failure would crash the replica; here it is
\* recorded, and an invariant reports it.
Check(S, name, cond) ==
    IF cond THEN S ELSE [S EXCEPT !.g.failed = @ \cup {name}]

\* superblock.zig:1096 write_staging: "staging" is the write at the head of the
\* queue; there are at most two, of different kinds (superblock.zig:1442).
Staging(S) == IF S.m.sbq = <<>> THEN S.d.sb ELSE S.m.sbq[1].st

\* replica.zig:9379-9414: a message to another replica leaves only if the view
\* (and, for join_view, view and prepare_ok, the log_view) is durable.
Gate(S) == S.d.sb.view >= S.m.view /\ S.d.sb.logView >= S.m.logView

(***************************************************************************)
(* prepare_ok                                                              *)
(***************************************************************************)
\* replica.zig:8675-8773 send_prepare_ok.  The primary's message to itself does
\* not pass the gate (loopback, line 9379).
SendPrepareOk(S, r, h) ==
    LET m == S.m IN
    IF /\ m.status = "normal"                                     \* line 8683
       /\ h[1] <= m.op                                            \* line 8691
       /\ m.syncing = "idle"                                      \* line 8698
       /\ h[1] <= OpPrepareOkMax(m, S.d)                          \* line 8705
       /\ HasPrepare(m, h)                                        \* line 8725
       /\ Checkpointing => h[1] + CheckpointInterval > CkptOp(S.d)  \* line 8734
       /\ Primary(m.view) = r \/ Gate(S)
    THEN [S EXCEPT !.out = @ \cup {[t |-> "prepare_ok", from |-> r,
                                    view |-> m.view, h |-> h]},
                   !.g.acked[r] = @ \cup {<<h, m.view>>},
                   !.g.owed[r] = @ \cup {h}]
    ELSE S

\* replica.zig:8807-8820 send_prepare_oks_from
RECURSIVE SendPrepareOksFrom(_, _, _)
SendPrepareOksFrom(S, r, op) ==
    IF op > S.m.op THEN S
    ELSE LET h == HeaderWithOp(S.m, op)
         IN  SendPrepareOksFrom(IF h = NoHeader THEN S ELSE SendPrepareOk(S, r, h),
                                r, op + 1)

\* replica.zig:11249-11290 write_prepare and journal.zig:1789-1852
WritePrepare(S, r, h) ==
    LET m == S.m
        s == Slot(h[1])
    IN  IF ~HasHeader(m, h) \/ WritesAt(m, s) # {} THEN S         \* 11260, 11270
        ELSE IF s \notin m.dirty THEN SendPrepareOk(S, r, h)      \* line 1811
        ELSE IF AsyncWal \/ env.hang[r]
        THEN IF WritesExecuting(m) >= WriteIops THEN S            \* line 1824
             ELSE [S EXCEPT !.m.inh[s] = Reserved(s),             \* line 1848
                            !.m.pw = @ \cup {h}]
        ELSE SendPrepareOk([S EXCEPT !.m.inh[s] = h, !.m.red[s] = h,
                                     !.m.dirty = @ \ {s}, !.m.faulty = @ \ {s},
                                     !.d.prep[s] = h, !.d.hdrs[s] = h], r, h)

(***************************************************************************)
(* Headers for join_view and view messages                                 *)
(***************************************************************************)
\* replica.zig:10325-10412 update_join_view_headers.  At most Pipeline + 1
\* headers, from the head down to the first op at or below commit_max.
JoinViewHeaders(m) ==
    LET repairing == m.status = "view_change" /\ m.logView = m.view   \* 10334
        vtop == m.vh.hs[1][1]
        top == IF repairing THEN m.op ELSE Max(m.op, vtop)             \* 10364
        low == IF m.commitMax >= top THEN top ELSE m.commitMax         \* 10403
        FromView(op) ==                                                \* 10369
            LET i == vtop - op + 1 IN
            IF repairing \/ i < 1 \/ i > Len(m.vh.hs) THEN NoHeader
            ELSE IF m.vh.hs[i][1] = op /\ IsValid(m.vh.hs[i])
                 THEN m.vh.hs[i] ELSE NoHeader
        Entry(op) ==
            LET j == HeaderWithOp(m, op) IN
            IF j # NoHeader THEN j
            ELSE IF FromView(op) # NoHeader THEN FromView(op) ELSE Blank(op)
    IN  [cmd |-> "join_view", hs |-> [i \in 1..(top - low + 1) |-> Entry(top - i + 1)]]

\* replica.zig:5907-5991 update_view_headers: Pipeline + 1 headers from opMax
\* down (config.zig:156 view_change_headers_suffix_max) and up to two "hook"
\* headers, the prepare_max of the two preceding checkpoints.
ViewHeaders(m, d, opMax) ==
    LET start == SubSat(m.op + 1, SlotCount)                      \* line 5970
        chainMin == MinOf({lo \in start..opMax : ChainBetween(m, lo, opMax)}
                          \cup {opMax})                           \* line 5971
        low == SubSat(opMax, Pipeline)
        suffix == [i \in 1..(opMax - low + 1) |-> HeaderWithOp(m, opMax - i + 1)]
        hook1 == SubSat(OpPrepareMax(d), CheckpointInterval)      \* line 5933
        hook2 == SubSat(OpPrepareMax(d), 2 * CheckpointInterval)
        use1 == Checkpointing /\ low > hook1 /\ hook1 >= chainMin
        low1 == IF use1 THEN hook1 ELSE low
        use2 == Checkpointing /\ low1 > hook2 /\ hook2 >= chainMin
    IN  [cmd |-> "view",
         hs |-> suffix \o (IF use1 THEN <<HeaderWithOp(m, hook1)>> ELSE <<>>)
                       \o (IF use2 THEN <<HeaderWithOp(m, hook2)>> ELSE <<>>)]

\* replica.zig:8871-8919: nack and present bits of one join_view header
JoinViewEntry(m, h) ==
    LET s == Slot(h[1])
        j == HeaderWithOp(m, h[1])
    IN  [h |-> h,
         nack |-> \/ j = NoHeader /\ s \notin m.faulty             \* case 1, 8878
                  \/ IsValid(h) /\ j = h /\ s \in m.dirty /\ s \notin m.faulty
                                                                  \* case 2, 8886
                  \/ IsValid(h) /\ j # NoHeader /\ j # h,         \* case 3, 8893
         present |-> IsValid(h) /\ (\/ m.inh[s] = h                \* line 8900
                                    \/ WritingExact(m, h)
                                    \/ h \in m.pipe)]

JoinViewMessage(S, r) ==
    LET m == S.m IN
    [t |-> "join_view", from |-> r, view |-> m.view, logView |-> m.logView,
     ckpt |-> CkptOp(S.d), cm |-> m.commitMin, op |-> m.vh.hs[1][1],
     hs |-> [i \in DOMAIN m.vh.hs |-> JoinViewEntry(m, m.vh.hs[i])],
     inc |-> env.inc[r]]                          \* inc: history, sender's disk

\* replica.zig:8843-8970 send_join_view: to the would-be primary itself at once
\* (loopback, once per view), to the others through the gate.
SendJoinView(S, r) ==
    LET j == JoinViewMessage(S, r)
        S1 == IF Primary(S.m.view) = r /\ S.m.own = Nil
              THEN [S EXCEPT !.m.own = j] ELSE S
    IN  IF Gate(S)
        THEN Send(Check(S1, "join_view_headers_durable",          \* line 9415
                        S.d.sb.vh = S.m.vh.hs), j)
        ELSE S1

\* replica.zig:5849-5905 create_view_message, 9575 primary_send_view.  nonce is
\* the requester if it is in recovering_head and has not restarted since
\* (Header.GetView.nonce), -1 otherwise.
SendView(S, r, nonce) ==
    LET vh == ViewHeaders(S.m, S.d, S.m.op)
        S1 == Check([S EXCEPT !.m.vh = vh], "view_headers_present",
                    \A i \in DOMAIN vh.hs : IsValid(vh.hs[i]))
    IN  IF Gate(S)
        THEN Send(S1, [t |-> "view", from |-> r, view |-> S.m.view, op |-> S.m.op,
                       cmax |-> S.m.commitMax, ckpt |-> S.d.sb.ckpt,
                       sess |-> S.d.sb.sess, rel |-> S.d.sb.rel,
                       hs |-> vh.hs, nonce |-> nonce])
        ELSE S1

(***************************************************************************)
(* Superblock updates                                                      *)
(***************************************************************************)
\* replica.zig:9500 view_durable_updating
ViewUpdating(m) == \E i \in DOMAIN m.sbq : m.sbq[i].k = "view"

\* replica.zig:9508-9573 view_durable_update: one write for view, log_view,
\* headers, commit_max and, while syncing, the new checkpoint and its range.
\* The write is queued behind a running one (superblock.zig:1439).
ViewDurableUpdate(S) ==
    LET m == S.m
        st == Staging(S)
        c == CkptOp(S.d)
        sminNew == IF c = 0 THEN 0 ELSE Trigger(c) + 1            \* line 9549
        plain == [st EXCEPT !.view = m.view, !.logView = m.logView,
                            !.vh = m.vh.hs, !.cmax = m.commitMax]
        new == IF m.syncing = "updating_checkpoint"
               THEN [plain EXCEPT
                        !.ckpt = m.syncMsg.ckpt, !.sess = m.syncMsg.sess,
                        !.rel = m.syncMsg.rel,
                        !.smin = IF st.smax > 0 THEN Min(st.smin, sminNew)
                                                ELSE sminNew,     \* line 9559
                        !.smax = Trigger(m.syncMsg.ckpt[1])]          \* line 9564
               ELSE plain
    IN  IF ViewUpdating(m) THEN S                                 \* line 9523
        ELSE [S EXCEPT !.m.sbq = Append(@, [k |-> "view", st |-> new])]

\* replica.zig:9593-9677 view_durable_update_callback, after superblock.working
\* (S.d.sb) has been replaced
ViewDurableCallback(S, r) ==
    LET \* lines 9615-9631 and 10591-10675 sync_superblock_update_finish
        S1 == IF /\ S.m.syncing = "updating_checkpoint"
                 /\ S.m.syncMsg.ckpt = S.d.sb.ckpt
              THEN [S EXCEPT !.m.syncing = "idle", !.m.syncMsg = Nil,
                             !.m.upgrade = 0]                     \* line 10644
              ELSE S
        m == S1.m
        st == Staging(S1)
        update == st.logView < m.logView \/ st.view < m.view      \* line 9635
        updateJv == update /\ m.logView < m.view
        updateView == update /\ m.logView = m.view
                      /\ (Primary(m.view) # r \/ m.status = "normal")
        updateCkpt == m.syncing = "updating_checkpoint"
        S2 == IF updateJv \/ updateView \/ updateCkpt             \* line 9645
              THEN ViewDurableUpdate(S1) ELSE S1
    IN  IF m.status = "normal"
        THEN IF Primary(m.view) = r THEN SendView(S2, r, -1)    \* line 9655
             ELSE SendPrepareOksFrom(S2, r, m.commitMax + 1)      \* line 9657
        ELSE IF m.status = "view_change"
        THEN IF m.logView < m.view
             THEN IF m.jvq THEN S2 ELSE SendJoinView(S2, r)       \* line 9662
             ELSE IF Primary(m.view) = r /\ m.vh.cmd = "view"
                  THEN SendView(S2, r, -1) ELSE S2              \* line 9670
        ELSE S2

(***************************************************************************)
(* Choosing the log of a new view: JVQuorum, replica.zig:11681-12018       *)
(* V is a set of join_view messages with different senders.                *)
(***************************************************************************)
VoteCkptMax(V) == MaxOf({j.ckpt : j \in V})                       \* 11791
VoteLogView(V) == MaxOf({j.logView : j \in V})                    \* 11807
\* replica.zig:11823 commit_max
VoteCommitMax(V) ==
    MaxOf(UNION {{j.hs[Len(j.hs)].h[1],                           \* line 11831
                  SubSat(j.op, Pipeline),                         \* line 11835
                  j.cm,                                           \* line 11840
                  IF IsValid(j.hs[1].h) THEN cat[j.hs[1].h].commit ELSE 0}
                 : j \in V})

VoteHas(j, op) == j.op >= op /\ j.op - op < Len(j.hs)
VoteAt(j, op) == j.hs[j.op - op + 1]

\* replica.zig:11920-11932: valid header of op in a vote with the highest log_view
CanonicalHeader(V, op) ==
    LET H == {VoteAt(j, op).h :
                j \in {x \in V : x.logView = VoteLogView(V) /\ VoteHas(x, op)}}
        valid == {h \in H : IsValid(h)}
    IN  IF valid = {} THEN NoHeader ELSE CHOOSE h \in valid : TRUE

\* replica.zig:11936-11986
VoteNacks(V, op) ==
    Cardinality({j \in V :
        \/ ~VoteHas(j, op)                                        \* 11937, 11944
        \/ VoteAt(j, op).nack                                     \* line 11967
        \/ /\ IsValid(VoteAt(j, op).h)                            \* 11970-11984
           /\ VoteAt(j, op).h # CanonicalHeader(V, op)})
VoteCopies(V, op) ==
    Cardinality({j \in V : /\ VoteHas(j, op)
                           /\ VoteAt(j, op).present
                           /\ IsValid(VoteAt(j, op).h)
                           /\ VoteAt(j, op).h = CanonicalHeader(V, op)})

\* replica.zig:11876-12018 quorum_headers.  res is "awaiting_quorum",
\* "awaiting_repair", "complete_invalid" or "complete_valid"; head is the head
\* op of the new view and low the lowest op with a canonical header.
QuorumHeaders(V) ==
    LET low == VoteCommitMax(V)                                   \* line 11915
        high == MaxOf({j.op : j \in {x \in V : x.logView = VoteLogView(V)}})
        Cut(op) == VoteNacks(V, op) >= QuorumNack                 \* line 11991
        Unknown(op) ==                                            \* line 11997
            CanonicalHeader(V, op) = NoHeader \/ VoteCopies(V, op) = 0
        stops == {op \in low..high : Cut(op) \/ Unknown(op)}
        stop == MinOf(stops)
    IN  IF Cardinality(V) < QuorumViewChange
        THEN [res |-> "awaiting_quorum", head |-> 0, low |-> 0]
        ELSE IF stops = {}
        THEN [res |-> "complete_valid", head |-> high, low |-> low]
        ELSE IF Cut(stop)
        THEN [res |-> "complete_valid", head |-> stop - 1, low |-> low]
        ELSE IF Cardinality(V) < ReplicaCount
        THEN [res |-> "awaiting_repair", head |-> 0, low |-> 0]
        ELSE [res |-> "complete_invalid", head |-> 0, low |-> 0]

(***************************************************************************)
(* Changing the log                                                        *)
(***************************************************************************)
\* replica.zig:9679-9741 set_op_and_commit_max
SetOpAndCommitMax(S, op, commit) ==
    LET m == S.m
        cut == op < Min(m.op, OpPrepareMaxSync(m, S.d))           \* line 9695
        m1 == RemoveEntriesFrom([m EXCEPT !.op = op], op + 1)     \* line 9724
        S1 == [S EXCEPT !.m = [m1 EXCEPT !.commitMax = Max(@, commit)]]
    IN  Check(Check(S1, "truncate_above_commit_max",              \* line 9696
                    cut => op >= Max(commit, m.commitMax)),
              "truncate_at_most_pipeline",                        \* line 9697
              cut => m.op <= op + Pipeline)

\* replica.zig:8550-8580 replace_header
ReplaceHeader(S, h) ==
    LET m == S.m
        old == HeaderWithOp(m, h[1])
        S1 == Check(Check(S, "replace_committed_header",          \* line 8562
                    CkptOpSync(m, S.d) < h[1] /\ h[1] <= m.commitMin /\ old # NoHeader
                        => m.syncing = "updating_checkpoint" \/ old = h),
              "replace_header_checkpoint_parent",                 \* line 8568
              h[1] = CkptOp(S.d) + 1 => cat[h].pv = S.d.sb.ckpt[2])
    IN  IF h[1] < OpRepairMin(m, S.d) THEN S1                     \* line 8574
        ELSE [S1 EXCEPT !.m = SetHeaderAsDirty(m, h)]

\* replica.zig:7859-7991 repair_header: would the header be accepted?
RepairHeaderOk(m, d, h) ==
    /\ m.syncing # "updating_checkpoint"                          \* line 7864
    /\ h[2] <= m.view                                             \* line 7866
    /\ h[1] <= m.op                                               \* line 7876
    /\ h[1] = m.op => HasHeader(m, h)                             \* line 7884
    /\ h[1] >= OpRepairMin(m, d)                                  \* line 7895
    /\ ~HasPrepare(m, h)                                          \* line 7905
    /\ Once(\/ HeaderWithOp(m, m.op)[2] = h[2]                    \* line 7959
            \/ h[1] = m.op                                        \* line 8011
            \/ /\ ChainBetween(m, h[1] + 1, m.op)                 \* line 8005
               /\ HeaderWithOp(m, h[1] + 1) # NoHeader
               /\ cat[HeaderWithOp(m, h[1] + 1)].pv = h[2])
RepairHeader(S, h) ==
    IF ~RepairHeaderOk(S.m, S.d, h) THEN S
    ELSE Check([S EXCEPT !.m = SetHeaderAsDirty(S.m, h)],
               "repair_committed_header",                         \* line 7978
               CkptOp(S.d) < h[1] /\ h[1] <= S.m.commitMin
                   /\ HeaderWithOp(S.m, h[1]) # NoHeader => HasHeader(S.m, h))

\* Applies ReplaceHeader / RepairHeader to a sequence of headers
RECURSIVE ReplaceHeaders(_, _)
ReplaceHeaders(S, hs) ==
    IF hs = <<>> THEN S ELSE ReplaceHeaders(ReplaceHeader(S, Head(hs)), Tail(hs))

\* replica.zig:4215 advance_commit_max
AdvanceCommitMax(S, commit) == [S EXCEPT !.m.commitMax = Max(@, commit)]

(***************************************************************************)
(* Repair predicates                                                       *)
(***************************************************************************)
\* The candidate of a view change that has chosen its log
Candidate(m, r) ==
    m.status = "view_change" /\ m.jvq /\ Primary(m.view) = r
\* replica.zig:8500 repairs_allowed
RepairsAllowed(m) == m.status = "normal" \/ (m.status = "view_change" /\ m.jvq)

\* replica.zig:8059 primary_journal_headers_repaired
HeadersRepaired(m, d) == ChainBetween(m, OpRepairMin(m, d), m.op)
\* replica.zig:8043 primary_journal_prepares_repaired
PreparesRepaired(m, d) ==
    \A op \in OpRepairMin(m, d)..m.op : Slot(op) \notin m.dirty

\* replica.zig:8317 repair_clean_out_of_bound_prepares
CleanOutOfBound(m, d) ==
    LET lo == Slot(OpRepairMin(m, d))
        hi == Slot(m.op)
    IN  IF lo = hi THEN {}
        ELSE {s \in m.dirty : ~InSlotRange(s, lo, hi)}

\* repair() gets past its first conditions (replica.zig:7604-7678).  A head from an older
\* view that is behind waits for the view message.
Repairing(m, d) ==
    /\ RepairsAllowed(m) /\ m.syncing # "updating_checkpoint" /\ m.opened
    /\ m.op < OpRepairMax(m, d) => HeaderWithOp(m, m.op)[2] = m.view  \* line 7668

\* The part of repair() that acts at once (replica.zig:7604-7821): remove dirty
\* slots outside of the repaired range, and let a candidate announce its view
\* and make its log_view durable as soon as its headers are connected.
Repair(S, r) ==
    LET m == S.m
        S1 == [S EXCEPT !.m = RemoveEntries(m, CleanOutOfBound(m, S.d))]
    IN  IF ~Repairing(m, S.d) THEN S
        ELSE IF /\ Candidate(m, r)
                /\ HeadersRepaired(S1.m, S1.d)                    \* line 7788
        THEN LET S2 == SendView(S1, r, -1)                      \* line 7793
             IN  IF S2.m.logView > Staging(S2).logView            \* line 7796
                 THEN ViewDurableUpdate(S2) ELSE S2
        ELSE S1

(***************************************************************************)
(* Status transitions                                                      *)
(***************************************************************************)
\* replica.zig:10227-10323 transition_to_view_change_status
TransitionToViewChange(S, r, viewMin) ==
    LET m == S.m
        \* a syncing replica does not become primary, line 10238
        view == IF m.syncing = "idle" \/ Primary(viewMin) # r
                THEN viewMin ELSE viewMin + 1
        m1 == IF m.logView = m.view                               \* line 10257
              THEN [m EXCEPT !.vh = JoinViewHeaders(m)] ELSE m
        m2 == [m1 EXCEPT !.status = "view_change", !.view = view,
                         !.jvq = FALSE, !.own = Nil,              \* line 10318
                         !.abdicating = FALSE, !.abdTimer = FALSE, \* 10297, 10316
                         !.oks = {}, !.pulse = "none"]
        S1 == [S EXCEPT !.m = m2]
        S2 == IF m.view = view THEN S1 ELSE ViewDurableUpdate(S1) \* line 10276
    IN  SendJoinView(S2, r)                                       \* line 10322

\* replica.zig:10123-10220 transition_to_normal_from_view_change_status
TransitionToNormal(S, view) ==
    LET m == S.m
        changed == m.logView # view \/ m.view # view              \* line 10186
        m1 == [m EXCEPT !.status = "normal", !.view = view, !.logView = view,
                        !.jvq = FALSE, !.own = Nil, !.oks = {}]
        S1 == [S EXCEPT !.m = m1]
    IN  IF changed THEN ViewDurableUpdate(S1) ELSE S1             \* line 10192

\* Connections: env.cut holds the pairs <<from, to>> whose messages are lost for
\* as long as the pair stays in the set; the sender Nil stands for the clients.
\* Transient loss needs no fault: a message may simply never be received.
Linked(p, r) == <<p, r>> \notin env.cut

(***************************************************************************)
(* Client sessions and execution, replica.zig:5398-5845                    *)
(***************************************************************************)
NoEntry == [ses |-> 0, h |-> NoHeader, slot |-> 0]
EntryReq(e) == cat[e.h].req

\* replica.zig:5746 client_table_entry_create, 5804 client_table_entry_update,
\* client_sessions.zig:291 evictee: the entry with the oldest commit
Evictee(sess) ==
    LET present == {c \in Client : sess[c].ses # 0}
    IN  CHOOSE c \in present : \A x \in present : sess[c].h[1] <= sess[x].h[1]
EvictNeeded(sess) == Cardinality({c \in Client : sess[c].ses # 0}) = ClientsMax
\* A new session takes the first free slot (client_sessions.zig put): slots become free
\* only by an eviction, and at once the new session takes the place of the old one.
SessionsAfter(sess, h) ==
    LET c == cat[h].client IN
    IF c = Nil THEN sess
    ELSE IF cat[h].kind = "register"
    THEN LET full == EvictNeeded(sess)                            \* line 5771
             s1 == IF full THEN [sess EXCEPT ![Evictee(sess)] = NoEntry] ELSE sess
             slot == IF full THEN sess[Evictee(sess)].slot
                     ELSE Cardinality({x \in Client : sess[x].ses # 0}) + 1
         IN  [s1 EXCEPT ![c] = [ses |-> h[1], h |-> h, slot |-> slot]]  \* line 5798
    ELSE IF cat[h].kind = "request" /\ sess[c].ses # 0            \* line 5812
    THEN [sess EXCEPT ![c].h = h]                                 \* line 5833
    ELSE sess

\* A reply that consists of its header only is kept in the session table and rebuilt from
\* there; it is not written and never faulty (replica.zig:1009, 5836, 6700).  The requests of
\* the model all have results; Trace.cfg replaces this operator.
HasBody(h) == TRUE

\* client_replies.zig:328 write_reply: clears "faulty" before the write starts
\* (line 379); at most one write per slot is in flight and one is queued, a
\* newer one replaces the queued one (line 393).
WriteReply(S, c, h, trig) ==
    LET q == S.m.replyWr[c]
        w == [h |-> h, trig |-> trig]
    IN  IF ~HasBody(h) THEN [S EXCEPT !.m.replyFaulty = @ \ {c}]  \* line 320 remove_reply
        ELSE IF AsyncReplies
        THEN [S EXCEPT !.m.replyFaulty = @ \ {c},
                       !.m.replyWr[c] = IF q = <<>> THEN <<w>> ELSE <<q[1], w>>]
        ELSE [S EXCEPT !.m.replyFaulty = @ \ {c}, !.d.reply[c] = h]

\* client_replies.zig:133 reply_durable
ReplyDurable(m, c) == c \notin m.replyFaulty /\ m.replyWr[c] = <<>>

\* replica.zig:10780 sync_client_replies_done, 10776 sync_content_done
SyncRepliesDone(m, d) ==
    /\ m.opened
    /\ \A c \in Client :
          (m.sess[c].ses # 0 /\ m.sess[c].h[1] >= d.sb.smin
               /\ m.sess[c].h[1] <= d.sb.smax) => ReplyDurable(m, c)
SyncContentDone(m, d) == SyncRepliesDone(m, d) /\ SyncGridDone(m)

\* replica.zig:9006-9046 send_reply_message_to_client: the reply carries the
\* view of its prepare, raised to the sender's durable log_view (line 9021).
ReplyMessage(d, h) ==
    [t |-> "reply", client |-> cat[h].client, h |-> h,
     view |-> Max(h[2], d.sb.logView)]

\* replica.zig:5549 op_compacted: ops up to the checkpoint's trigger are
\* executed again after a restart but neither change the session table nor
\* write a reply.
Compacted(d, op) ==
    Checkpointing /\ CkptOp(d) # 0 /\ op <= Trigger(CkptOp(d))

\* replica.zig:5398-5608 execute_op.  The reply is sent by the primary and one
\* backup chosen by a hash of the op (line 5390); here every backup may send it.
Execute(S, r, h) ==
    LET m == S.m
        op == h[1]
        c == cat[h].client
        primary == m.status = "normal" /\ Primary(m.view) = r
        old == m.sess
        new == IF Compacted(S.d, op) THEN old ELSE SessionsAfter(old, h)
        gone == {x \in Client : old[x].ses # 0 /\ new[x].ses # old[x].ses}
        S1 == [S EXCEPT
                 !.m.commitMin = op,                              \* line 5517
                 !.m.commitMax = Max(@, op),                      \* line 5519
                 !.m.pipe = IF primary THEN @ \ {h} ELSE @,       \* line 5505
                 !.m.sess = new,
                 !.m.pts = IF TrackTime THEN Max(@, cat[h].ts) ELSE @,
                 !.m.oks = {a \in @ : a.h # h},
                 !.m.upgrade = IF cat[h].kind = "upgrade" /\ cat[h].rel > m.rel
                               THEN cat[h].rel ELSE @,            \* line 5734
                 !.m.replyFaulty = @ \ gone,
                 !.g.exec = @ \cup {h},
                 !.g.committed = IF primary THEN @ \cup {<<h, m.view>>} ELSE @,
                 !.g.evicted = @ \cup {<<x, old[x].ses, op>> : x \in gone}]
        S2 == IF c # Nil /\ new[c].h = h /\ ~Compacted(S.d, op)   \* 5801, 5839
              THEN WriteReply(S1, c, h, "commit") ELSE S1
        S3 == IF c # Nil THEN Send(S2, ReplyMessage(S.d, h)) ELSE S2
        S4 == Check(S3, "execute_parent",                         \* line 5424
                    m.commitMin = CkptOp(S.d)
                        => cat[h].pv = S.d.sb.ckpt[2])
    IN  \* heartbeat with the new commit_max (replica.zig:11418 send_commit)
        IF primary /\ ~m.abdicating
        THEN Send(S4, [t |-> "commit", from |-> r, view |-> m.view, commit |-> op])
        ELSE S4

(***************************************************************************)
(* Commit stages, replica.zig:4401-4760 and 4994-5330                      *)
(*                                                                         *)
(*  "idle"      no commit runs                                             *)
(*  "prefetch"  the next prepare is chosen, its blocks are being read      *)
(*  "durable"   executed; the op makes the checkpoint durable              *)
(*  "compact"   executed; compaction runs                                  *)
(*  "ckpt_data" the content of the next checkpoint is being written        *)
(*  "ckpt_sb"   the superblock with the next checkpoint is being written   *)
(*  "start"     the commit is finished, the loop looks for the next op     *)
(*                                                                         *)
(* Without AsyncCommit the choice of the op, its execution and compaction  *)
(* are one step, and only "idle", "ckpt_data" and "ckpt_sb" occur.         *)
(***************************************************************************)
\* Senders of a prepare_ok that the primary of this view has (or can have)
Acks(M, view, h) ==
    {a.from : a \in {x \in M : x.t = "prepare_ok" /\ x.view = view /\ x.h = h}}

\* commit_start: header of the op that can be committed next, or NoHeader
NextCommit(S, r) ==
    LET m == S.m
        op == m.commitMin + 1
        h == HeaderWithOp(m, op)
        quorum == IF TrackAbdication
                  THEN Cardinality({a \in m.oks : a.h = h}) >= QuorumReplication
                  ELSE Cardinality(Acks(msgs \cup S.out, m.view, h)) >= QuorumReplication
    IN  IF h = NoHeader \/ m.syncing # "idle" \/ ~m.opened THEN NoHeader
        ELSE IF m.status = "normal" /\ Primary(m.view) = r
        THEN IF op <= m.op /\ quorum THEN h ELSE NoHeader         \* line 4605
        ELSE IF /\ m.commitMin < m.commitMax /\ m.commitMin < m.op \* line 4646
                /\ \/ ValidHashChain(m, S.d)                      \* line 4654
                   \/ m.status = "normal" /\ HeaderWithOp(m, m.op)[2] = h[2]
                /\ \/ h \in m.pipe                                \* line 4663
                   \/ /\ Readable(m, S.d, h)                      \* line 4673
                      /\ m.status = "normal" \/ Primary(m.view) = r  \* line 4709
        THEN h ELSE NoHeader

\* replica.zig:10978 release_for_next_checkpoint: the next checkpoint gets the
\* new release if all ops after it up to the trigger are upgrades.
ReleaseForNextCheckpoint(S) ==
    LET c == CkptOpNext(S.d)
        ops == (c + 1)..Trigger(c)
    IN  IF \A op \in ops : LET h == HeaderWithOp(S.m, op)
                           IN  h # NoHeader /\ cat[h].kind = "upgrade"
        THEN S.m.upgrade ELSE S.m.rel

\* replica.zig:5164-5290 commit_checkpoint_superblock: the new checkpoint,
\* together with view, log_view, headers and commit_max
CheckpointSuperblock(S, r) ==
    LET m == S.m
        d == S.d
        m1 == IF m.status = "view_change" /\ m.view = m.logView
              THEN [m EXCEPT !.vh = JoinViewHeaders(m)]           \* line 5231
              ELSE IF m.vh.hs[1][1] < NextTrigger(d)              \* line 5235
              THEN [m EXCEPT !.vh = ViewHeaders(m, d,
                                      IF Primary(m.view) = r THEN m.op
                                                             ELSE m.commitMin)]
              ELSE m
        done == SyncContentDone(m, d)                             \* line 5196
        st == [Staging(S) EXCEPT
                 !.ckpt = HeaderWithOp(m, CkptOpNext(d)), !.sess = m.sess,
                 !.rel = ReleaseForNextCheckpoint(S),
                 !.view = m.view, !.logView = m.logView, !.vh = m1.vh.hs,
                 !.cmax = m.commitMax,
                 !.smin = IF done THEN 0 ELSE @,
                 !.smax = IF done THEN 0 ELSE @]
    IN  [S EXCEPT !.m = [m1 EXCEPT !.cs = "ckpt_sb",
                                   !.sbq = Append(@, [k |-> "ckpt", st |-> st])]]

\* replica.zig:5016-5133 commit_checkpoint_data: the replies of committed ops
\* must be on disk (client_replies.zig:479 waits for .commit writes only); the
\* blocks of the checkpoint are written in the same stage.
CommitRepliesWritten(m) ==
    \A c \in Client : \A i \in DOMAIN m.replyWr[c] : m.replyWr[c][i].trig # "commit"

\* replica.zig:4996-5009: the op at commit_min is the one that makes the checkpoint
\* durable.  With the root checkpoint, which is always durable, it is the first op that a
\* process commits (free_set.zig:61, the flag starts as false).
BecomesDurable(S) ==
    LET c == CkptOp(S.d)
    IN  Checkpointing /\ S.m.commitMin = IF c = 0 THEN 1 ELSE Trigger(c) + Pipeline + 1
\* line 5000: the primary announces it, so that lagging replicas can sync
AnnounceDurable(S, r) ==
    IF S.m.status = "normal" /\ Primary(S.m.view) = r THEN SendView(S, r, -1) ELSE S

\* All stages that follow the execution of the op at commit_min, in one step (without
\* AsyncCommit).  The view message after the first op of the root checkpoint is left out;
\* get_view brings the same.
FinishCommit(S, r) ==
    LET S1 == IF BecomesDurable(S) /\ CkptOp(S.d) # 0 THEN AnnounceDurable(S, r) ELSE S
    IN  IF Checkpointing /\ S.m.commitMin = NextTrigger(S.d)      \* line 5023
        THEN IF CommitRepliesWritten(S.m) THEN CheckpointSuperblock(S1, r)
             ELSE [S1 EXCEPT !.m.cs = "ckpt_data"]
        ELSE S1

\* replica.zig:4528-4546: the commit is finished and the loop goes on
CommitLoop(S, r) ==
    [S EXCEPT !.m.cs = IF AsyncCommit THEN "start" ELSE "idle", !.m.cop = NoHeader]

(***************************************************************************)
(* Initial memory and disk of a replica                                    *)
(***************************************************************************)
EmptySlots == [s \in Slots |-> Reserved(s)]
NoSessions == [c \in Client |-> NoEntry]
\* Memory of a process that does not run
EmptyMemory ==
    [status |-> "down", view |-> 0, logView |-> 0, op |-> 0,
     commitMin |-> 0, commitMax |-> 0,
     hdr |-> EmptySlots, red |-> EmptySlots, dirty |-> {}, faulty |-> {},
     inh |-> EmptySlots, pw |-> {}, hq |-> [k \in Sectors |-> <<>>], fix |-> {},
     pipe |-> {}, vh |-> [cmd |-> "view", hs |-> <<Root>>], jvq |-> FALSE,
     own |-> Nil, sbq |-> <<>>, cs |-> "idle", cop |-> NoHeader,
     opened |-> FALSE, sess |-> NoSessions, syncing |-> "idle", syncMsg |-> Nil,
     tables |-> <<>>, blocksWr |-> FALSE, replyFaulty |-> {},
     replyWr |-> [c \in Client |-> <<>>], pts |-> 0,
     abdicating |-> FALSE, abdTimer |-> FALSE, oks |-> {}, pulse |-> "none",
     rel |-> OldRelease, targets |-> [p \in Replica |-> Nil], upgrade |-> 0]

\* `tigerbeetle format`, replica_format.zig: op 0 is the root prepare
FormattedDisk ==
    [sb |-> [view |-> 0, logView |-> 0, vh |-> <<Root>>, cmax |-> 0, ckpt |-> Root,
             sess |-> NoSessions, smin |-> 0, smax |-> 0, rel |-> OldRelease],
     prep |-> [EmptySlots EXCEPT ![0] = Root], hdrs |-> [EmptySlots EXCEPT ![0] = Root],
     blocksOk |-> TRUE, prevOk |-> FALSE, tmiss |-> {},
     reply |-> [c \in Client |-> NoHeader]]

(***************************************************************************)
(* Completion of a superblock write                                        *)
(***************************************************************************)
\* Tables of a checkpoint that were created by ops in lo..hi.  Only requests
\* that write data create tables; the grid content of a checkpoint is a function
\* of the committed log.
TableOps(lo, hi) ==
    {h[1] : h \in {x \in hist.exec : /\ x[1] >= lo /\ x[1] <= hi
                                    /\ cat[x].kind = "request"}}

\* The disk after a superblock write.  A write of kind "view" that carries a new
\* checkpoint comes from state sync: none of its blocks and tables are here.
InstallSuperblock(d, w) ==
    LET synced == w.k = "view" /\ w.st.ckpt # d.sb.ckpt
        lo == IF d.sb.ckpt[1] = 0 THEN 0 ELSE Trigger(d.sb.ckpt[1]) + 1
    IN  [d EXCEPT
           !.sb = w.st,
           !.blocksOk = IF synced THEN FALSE
                        ELSE IF w.k = "ckpt" THEN TRUE ELSE @,
           !.prevOk = IF synced THEN FALSE
                      ELSE IF w.k = "ckpt" THEN d.blocksOk ELSE @,
           !.tmiss = IF synced THEN @ \cup TableOps(lo, Trigger(w.st.ckpt[1])) ELSE @]

\* replica.zig:5292-5330 commit_checkpoint_superblock_callback
CheckpointCallback(S, r) ==
    LET c == CkptOp(S.d)
        S1 == SendPrepareOksFrom(S, r, Max(S.m.commitMax + 1,     \* line 8794
                                           Trigger(c) + Pipeline + 1))
    IN  CommitLoop(S1, r)

\* History: an acknowledged prepare is owed until this replica removes its
\* header in the normal course of the protocol (truncation, replacement by
\* another valid header, wrap around of the log).  The empty memory of a process
\* that has been replaced says nothing about that.
OwedAfter(S, r) ==
    IF S.m.status = "down" THEN S.g.owed[r]
    ELSE {h \in S.g.owed[r] : HasHeader(S.m, h) \/ Slot(h[1]) \in S.m.faulty}

CompleteSuperblock(S, r) ==
    LET w == S.m.sbq[1]
        S1 == [S EXCEPT !.d = InstallSuperblock(S.d, w), !.m.sbq = Tail(@)]
        \* replica.zig:4534, 10620, 10939 release_transition: the process is replaced by the
        \* release of the new checkpoint; Restart is a step of its own.  After a checkpoint
        \* the callback sends its prepare_oks first (5324), after a state sync it does not
        \* get that far (9626).
        replaced == S1.d.sb.rel > S1.m.rel
        S2 == IF w.k = "ckpt" THEN CheckpointCallback(S1, r)
              ELSE IF replaced THEN S1 ELSE ViewDurableCallback(S1, r)
    IN  IF replaced THEN [S2 EXCEPT !.m = EmptyMemory, !.g.owed[r] = OwedAfter(S2, r)]
        ELSE S2

\* Without AsyncSuperblock a write completes in the step that starts it.
RECURSIVE Drain(_, _, _)
Drain(S, r, n) ==
    IF AsyncSuperblock \/ env.hang[r] \/ S.m.sbq = <<>> \/ n = 0 THEN S
    ELSE Drain(CompleteSuperblock(S, r), r, n - 1)

(***************************************************************************)
(* Store the result of a handler                                           *)
(***************************************************************************)
\* TLC evaluates a LET of an action again for every reference, but the element of a
\* one-element set and a LET inside an expression only once.  Therefore the effect of
\* a handler is one expression, the argument S0.
Store(r, S0) ==
    \E S \in {Drain(S0, r, 4)} :
        /\ rep' = [rep EXCEPT ![r] = S.m]
        /\ disk' = [disk EXCEPT ![r] = S.d]
        /\ msgs' = msgs \cup S.out
        /\ hist' = [S.g EXCEPT !.owed[r] = OwedAfter(S, r)]

Up(r) == rep[r].status # "down"
\* replica.zig:1725 on_message drops everything while a commit is cancelled
\* for state sync.
Receiving(r) ==
    /\ rep[r].status \in {"normal", "view_change", "recovering_head"}
    /\ rep[r].syncing # "canceling"
IsPrimary(r) == rep[r].status = "normal" /\ Primary(rep[r].view) = r
IsBackup(r) == rep[r].status = "normal" /\ Primary(rep[r].view) # r

(***************************************************************************)
(* Commit steps                                                            *)
(***************************************************************************)
\* commit_prepare is set (4630, 4670, 4731).  The loop is entered from commit_pipeline()
\* (4312) or commit_journal() (4337) and goes on after every op, also when a view change
\* has begun.  Without AsyncCommit this step also executes the op and, at the trigger,
\* starts the checkpoint.
CommitStart(r) ==
    /\ \/ rep[r].cs = "idle" /\ (rep[r].status = "normal" \/ Candidate(rep[r], r))
       \/ rep[r].cs = "start"
    /\ ~env.hang[r]
    /\ \E h \in {NextCommit(Load(r), r)} :
          /\ h # NoHeader
          /\ Store(r, IF AsyncCommit
                      THEN [Load(r) EXCEPT !.m.cs = "prefetch", !.m.cop = h]
                      ELSE FinishCommit(Execute(Load(r), r, h), r))
    /\ UNCHANGED <<cat, cli, env>>

\* replica.zig:4437, 4546-4553: there is no next op (any more), the loop ends
CommitIdle(r) ==
    /\ Up(r) /\ rep[r].cs = "start" /\ rep[r].syncing = "idle"
    /\ NextCommit(Load(r), r) = NoHeader
    /\ Store(r, [Load(r) EXCEPT !.m.cs = "idle"])
    /\ UNCHANGED <<cat, cli, env>>

\* replica.zig:4742 commit_prefetch has read its blocks: commit_execute (4920)
CommitExecute(r) ==
    /\ Up(r) /\ rep[r].cs = "prefetch" /\ rep[r].syncing = "idle"
    /\ ~env.hang[r]
    /\ Store(r, LET S1 == Execute(Load(r), r, rep[r].cop)
                IN  [S1 EXCEPT !.m.cs = IF BecomesDurable(S1) THEN "durable" ELSE "compact"])
    /\ UNCHANGED <<cat, cli, env>>

\* replica.zig:4994-5014 commit_checkpoint_durable.  A step of its own, because the primary
\* may have prepared more ops since the execution (4926-4965).
CommitCheckpointDurable(r) ==
    /\ Up(r) /\ rep[r].cs = "durable" /\ rep[r].syncing = "idle"
    /\ Store(r, AnnounceDurable([Load(r) EXCEPT !.m.cs = "compact"], r))
    /\ UNCHANGED <<cat, cli, env>>

\* replica.zig:4970, 4984 commit_compact_callback; 5016 commit_checkpoint_data
CommitCompact(r) ==
    /\ Up(r) /\ rep[r].cs = "compact" /\ rep[r].syncing = "idle"
    /\ ~env.hang[r]
    /\ Store(r, IF Checkpointing /\ rep[r].commitMin = NextTrigger(disk[r])
                THEN [Load(r) EXCEPT !.m.cs = "ckpt_data"]
                ELSE CommitLoop(Load(r), r))
    /\ UNCHANGED <<cat, cli, env>>

\* replica.zig:5114-5162: all writes of the checkpoint are done and flushed
CommitCheckpointData(r) ==
    /\ Up(r) /\ rep[r].cs = "ckpt_data" /\ CommitRepliesWritten(rep[r])
    /\ ~env.hang[r]
    /\ Store(r, CheckpointSuperblock(Load(r), r))
    /\ UNCHANGED <<cat, cli, env>>

(***************************************************************************)
(* Clock of a replica, clock.zig (Scenario 5)                              *)
(***************************************************************************)
\* Half the width of the interval that a quorum of clocks agrees on
ClockTolerance == 1
\* clock.zig:335 realtime: the raw clock
RawClock(r) == IF TrackTime THEN env.time + env.skew[r] ELSE 0
\* clock.zig:346 realtime_synchronized: the raw clock clamped to that interval
SyncClock(r) ==
    IF TrackTime THEN Max(env.time - ClockTolerance, Min(env.time + ClockTolerance, RawClock(r)))
                 ELSE 0

(***************************************************************************)
(* Normal operation: the primary                                           *)
(***************************************************************************)
\* The first checkpoint at or after op; op 0 is the root checkpoint itself
CheckpointCovering(op) ==
    IF op = 0 THEN 0 ELSE CeilDiv(op + 1, CheckpointInterval) * CheckpointInterval - 1
\* The op that is overwritten must be covered by a checkpoint that counts as durable.  The
\* code asserts this for the own checkpoint of the replica (replica.zig:2213-2221) and, for a
\* backup that lags, for the next one (line 2155).  It relies on op_prepare_max (7138) and on
\* the length of the interval (constants.zig:40-74) that no other op is overwritten.
OverwriteSafe(S, op) ==
    LET c == CheckpointCovering(SubSat(op, SlotCount)) IN
    Check(S, "wal_overwrite",
          Checkpointing => c <= CkptOpNext(S.d) /\ CheckpointDurable(c, S.m.commitMax))

InPipeline(m, kind) == \E h \in m.pipe : cat[h].kind = kind
\* replica.zig:1943-1947, 7338-7343: conditions for preparing the next op
CanPrepare(r) ==
    LET m == rep[r] IN
    /\ IsPrimary(r) /\ m.syncing = "idle"
    /\ ~ViewUpdating(m)                                           \* line 6435
    /\ m.op - m.commitMax < Pipeline                              \* line 1993

\* replica.zig:7337-7475 primary_pipeline_prepare.  The prepare reaches the
\* primary itself through the loopback queue (on_prepare, 2017); "realtime" is
\* the wall clock of the request.
PrepareOpChecked(r, kind, client, req, rel, realtime, name, cond) ==
    LET m == rep[r]
        h == HeaderOf(m.op + 1, m.view)
        ts == IF TrackTime THEN Max(m.pts + 1, realtime) ELSE 0   \* line 7386
        new == [pv |-> HeaderWithOp(m, m.op)[2], commit |-> m.commitMax,
                kind |-> kind, client |-> client, req |-> req, rel |-> rel, ts |-> ts]
    IN  /\ cat' = (h :> new) @@ cat
        /\ Store(r,
             LET m1 == [SetHeaderAsDirty(m, h) EXCEPT
                          !.op = h[1], !.pipe = @ \cup {h}, !.pts = ts,
                          !.abdTimer = IF TrackAbdication THEN TRUE ELSE @]  \* line 7489
                 S1 == Send([Load(r) EXCEPT !.m = m1], [t |-> "prepare", h |-> h])
                 S2 == Check(OverwriteSafe(S1, h[1]), "prepare_id_unique",
                             h \notin DOMAIN cat)
                 S3 == Check(Check(S2, "timestamp_bounded",
                                   TrackTime => ts <= Max(m.pts + 1, env.time + ClockTolerance)),
                             name, cond)
             IN  WritePrepare(S3, r, h))
PrepareOp(r, kind, client, req, rel, realtime) ==
    PrepareOpChecked(r, kind, client, req, rel, realtime, "none", TRUE)

\* An op without a client, for configurations without clients.  It stands for
\* any request; the sessions are not modelled then.
PrepareAnonymous(r) ==
    /\ Client = {} /\ CanPrepare(r)
    /\ PrepareOp(r, "request", Nil, 0, OldRelease, 0)
    /\ UNCHANGED <<cli, env>>

(***************************************************************************)
(* Requests, replica.zig:1940-1998 and 6296-6813                           *)
(***************************************************************************)
\* The decision for request q in the order of the filters of the code
RequestDecision(r, q) ==
    LET m == rep[r]
        e == m.sess[q.client]
        queued == \E h \in m.pipe : cat[h].client = q.client
    IN  IF m.status # "normal" \/ q.view > m.view THEN "ignore"   \* 6302, 6312
        ELSE IF Primary(m.view) # r                               \* line 6455
        THEN IF e.ses # 0 /\ EntryReq(e) = q.req THEN "repeat" ELSE "ignore"
        ELSE IF q.rel > m.rel THEN "evict_release"                \* line 6345
        ELSE IF ViewUpdating(m) THEN "ignore"                     \* line 6435
        ELSE IF m.upgrade # 0 \/ InPipeline(m, "upgrade") THEN "ignore"  \* 6530, 6542
        ELSE IF e.ses # 0
        THEN IF q.ses # 0 /\ e.ses > q.ses THEN "evict_session"   \* line 6569
             ELSE IF q.ses # 0 /\ e.ses < q.ses THEN "ignore"     \* line 6586
             ELSE IF EntryReq(e) = q.req THEN "repeat"            \* line 6613
             ELSE IF EntryReq(e) + 1 # q.req THEN "ignore"        \* 6610, 6640
             ELSE IF queued \/ ~CanPrepare(r) THEN "ignore"       \* 6771, 6807
             ELSE "prepare"
        ELSE IF q.ses # 0 /\ ~queued THEN "evict_no_session"      \* line 6679 (D-13)
        ELSE IF queued \/ ~CanPrepare(r) THEN "ignore"
        ELSE "prepare"

\* client_replies.zig:141-178 read_reply_sync and 182 read_reply: the reply is
\* sent if it is in a write in flight or on disk
ReplyAvailable(r, c) ==
    LET q == rep[r].replyWr[c]
        h == rep[r].sess[c].h
    IN  IF ~HasBody(h) \/ (q # <<>> /\ q[Len(q)].h = h) THEN TRUE
        ELSE c \notin rep[r].replyFaulty /\ disk[r].reply[c] = h
\* The assertions in read_reply_sync (lines 172 and 176)
ReplySyncOk(m, c) ==
    LET q == m.replyWr[c] IN
    q # <<>> /\ HasBody(m.sess[c].h)
        => (c \in m.replyFaulty <=> q[Len(q)].h # m.sess[c].h)

Evict(S, c, reason) ==                               \* replica.zig:8981-9004
    Send(S, [t |-> "eviction", client |-> c, view |-> S.d.sb.logView, reason |-> reason])

OnRequest(r, q) ==
    LET S == Load(r)
        c == q.client
    IN  /\ q.t = "request" /\ q \in msgs /\ Receiving(r) /\ Linked(Nil, r)
        /\ \E what \in {RequestDecision(r, q)} :
           \/ /\ what = "prepare"
              /\ env.synced[r]                                    \* line 1977
              /\ PrepareOp(r, q.kind, c, q.req, q.rel, SyncClock(r))
           \/ \* line 1978: dropped, but the abdication timer starts (D-16, D-17)
              /\ what = "prepare" /\ ~env.synced[r]
              /\ TrackAbdication /\ ~S.m.abdTimer
              /\ Store(r, [S EXCEPT !.m.abdTimer = TRUE])
              /\ UNCHANGED cat
           \/ /\ what \in {"evict_release", "evict_session", "evict_no_session"}
              /\ Store(r, Evict(S, c, what))
              /\ UNCHANGED cat
           \/ /\ what = "repeat"                                  \* line 6685
              /\ Store(r, IF ReplyAvailable(r, c)
                          THEN Send(Check(S, "reply_sync", ReplySyncOk(S.m, c)),
                                    ReplyMessage(S.d, S.m.sess[c].h))
                          ELSE Check(S, "reply_sync", ReplySyncOk(S.m, c)))
              /\ UNCHANGED cat
        /\ UNCHANGED <<cli, env>>

(***************************************************************************)
(* Normal operation: the backups                                           *)
(***************************************************************************)
\* A new prepare comes from the primary of its view only: replicate() sends it to all other
\* replicas (8610), prepare_timeout repeats it (3632), and a backup does not pass it on.
PrepareReaches(r, h) == [t |-> "prepare", h |-> h] \in msgs /\ Linked(Primary(h[2]), r)

\* replica.zig:2017-2242 on_prepare in the view of the prepare
OnPrepare(r, h) ==
    LET m == rep[r]
        d == disk[r]
        op == h[1]
    IN  /\ h[2] = m.view /\ op > m.op                             \* 2062, 2079
        /\ PrepareReaches(r, h) /\ Receiving(r)
        /\ IsBackup(r) /\ m.syncing = "idle"                      \* 2057, 2071
        /\ Store(r,
             LET S1 == AdvanceCommitMax(Load(r), cat[h].commit)   \* line 2104
                 cacheMin == IF op <= OpPrepareMax(d) THEN m.commitMin + 1
                             ELSE OpPrepareMax(d) + 1             \* line 2131
                 S2 == IF op < cacheMin + CacheCapacity           \* line 2137
                       THEN [S1 EXCEPT !.m.pipe = CacheInsert(@, h)] ELSE S1
                 tooFar == /\ op > OpPrepareMax(d)                \* line 2153
                           /\ op > Min(m.commitMin + SlotCount, CkptOpNext(d) + SlotCount - 1)
                 \* 2200 (a gap moves the head to op - 1 first), 2238
                 S3 == OverwriteSafe([S2 EXCEPT !.m = [SetHeaderAsDirty(S2.m, h)
                                                         EXCEPT !.op = op]], op)
             IN  Repair(IF tooFar THEN S2 ELSE WritePrepare(S3, r, h), r))  \* line 2107
        /\ UNCHANGED <<cat, cli, env>>

\* replica.zig:2396-2453 on_commit (heartbeat of the primary)
OnCommit(r, c) ==
    /\ c.t = "commit" /\ c.commit > rep[r].commitMax
    /\ c \in msgs /\ Linked(c.from, r)
    /\ Receiving(r) /\ IsBackup(r) /\ c.view = rep[r].view
    /\ Store(r, AdvanceCommitMax(Load(r), c.commit))
    /\ UNCHANGED <<cat, cli, env>>

\* The primary repeats a prepare that waits for its quorum (3632 on_prepare_timeout), and a
\* replica that has it on disk acknowledges it again (on_repair, line 2510).  There is no lower
\* limit for the op: a new primary may need the answer of a replica that knows already that the op
\* is committed.
\* An acknowledgement that no primary waits for is ignored (line 2269).  It is left out of model
\* checking; Trace.cfg switches it on.
AcksUnawaited == FALSE
AckAwaited(r, h) ==
    LET p == Primary(rep[r].view)
    IN  IsPrimary(p) /\ rep[p].view = rep[r].view /\ h \in rep[p].pipe /\ Linked(p, r)
ResendPrepareOk(r, h) ==
    /\ Receiving(r) /\ rep[r].status = "normal"
    /\ IsValid(h) /\ HasHeader(rep[r], h) /\ Once(AckAwaited(r, h) \/ AcksUnawaited)
    /\ [t |-> "prepare_ok", from |-> r, view |-> rep[r].view, h |-> h] \notin msgs
    /\ \E S \in {SendPrepareOk(Load(r), r, h)} : S.out # {} /\ Store(r, S)
    /\ UNCHANGED <<cat, cli, env>>

(***************************************************************************)
(* Writing the WAL, journal.zig:1789-1975                                  *)
(***************************************************************************)
\* journal.zig:1856-1908 write_prepare_header: the prepare is on disk.  The
\* sector with its header is copied now and written when the sector is free.
WritePrepareDone(r, h) ==
    LET m == rep[r]
        s == Slot(h[1])
        k == SectorOf(s)
    IN  /\ Up(r) /\ h \in m.pw /\ ~env.hang[r]
        /\ Store(r,
             LET m1 == [m EXCEPT !.pw = @ \ {h}, !.inh[s] = h]    \* line 1866
                 m2 == [m1 EXCEPT !.red[s] = h]                   \* line 1882
                 m3 == IF HasHeader(m, h)
                       THEN [m2 EXCEPT !.hq[k] = Append(@, [h |-> h, sec |-> HeaderSector(m2, k)])]
                       ELSE [m1 EXCEPT !.dirty = @ \cup {s}]      \* line 1873
             IN  [Load(r) EXCEPT !.m = m3, !.d.prep[s] = h])
        /\ UNCHANGED <<cat, cli, env>>

WriteSector(d, k, sec) ==
    [d EXCEPT !.hdrs = [s \in Slots |-> IF SectorOf(s) = k THEN sec[s] ELSE @[s]]]

\* journal.zig:1910-1956 write_prepare_on_write_header, 11292 write_prepare_callback
WriteHeaderDone(r, k) ==
    LET m == rep[r] IN
    /\ Up(r) /\ m.hq[k] # <<>> /\ ~env.hang[r]
    /\ Store(r,
         LET w == m.hq[k][1]
             s == Slot(w.h[1])
             S1 == [Load(r) EXCEPT !.d = WriteSector(@, k, w.sec), !.m.hq[k] = Tail(@)]
             complete == HasHeader(m, w.h) /\ m.red[s] = w.h /\ m.inh[s] = w.h  \* 1914-1948
         IN  IF complete
             THEN SendPrepareOk([S1 EXCEPT !.m.dirty = @ \ {s},
                                           !.m.faulty = @ \ {s}], r, w.h)
             ELSE S1)
    /\ UNCHANGED <<cat, cli, env>>

\* journal.zig:916-927: a read of a prepare fails (for a commit, for a peer or
\* for the pipeline of a new primary); the slot becomes faulty.
ReadPrepareFails(r, s) ==
    LET S == Load(r)
        h == S.m.hdr[s]
    IN  /\ Up(r) /\ S.m.status \notin {"recovering"}
        /\ IsValid(h) /\ S.m.inh[s] = h /\ S.d.prep[s] # h
        /\ s \notin S.m.faulty
        /\ Store(r, [S EXCEPT !.m.dirty = @ \cup {s}, !.m.faulty = @ \cup {s}])
        /\ UNCHANGED <<cat, cli, env>>

(***************************************************************************)
(* Superblock                                                              *)
(***************************************************************************)
\* superblock.zig:1476-1522: the write at the head of the queue is on disk
SuperblockDone(r) ==
    /\ Up(r) /\ rep[r].sbq # <<>> /\ ~env.hang[r]
    /\ Store(r, CompleteSuperblock(Load(r), r))
    /\ UNCHANGED <<cat, cli, env>>

(***************************************************************************)
(* Repair of headers and prepares, replica.zig:7604-8500                   *)
(***************************************************************************)
\* A header, prepare or reply arrives because repair() has asked for it.  Request, answer
\* and arrival are one step here, so the condition for the request is the one for the step.
\* (In a trace the request lies in the past; Trace.cfg replaces this operator.)
Requested(m, d) == Repairing(m, d)

\* Every status except "recovering" answers get_headers, get_prepare and
\* get_reply (replica.zig:6160-6294).
Peer(p, r) ==
    /\ p # r /\ Receiving(p) /\ Linked(p, r) /\ Linked(r, p)

\* The other half of the step: what p sends to r now.  An answer that is still on its way when p
\* stops or gives the item up is not modelled; r gets the item only while a running peer has it.
\* (In a trace the answer lies in the past as well; Trace.cfg replaces the operators "Sends...".)
SendsHeader(p, r, h) == Peer(p, r) /\ HasHeader(rep[p], h)
\* A request without a checksum is answered with the prepare of p's own header (line 3070).
SendsPrepare(p, r, h) ==
    /\ Peer(p, r) /\ Available(rep[p], disk[p], h) /\ ~env.hang[p]
    /\ HeaderWithOp(rep[r], h[1]) = NoHeader => HasHeader(rep[p], h)

\* Repair fills in below the head and never moves it (7823-7858, 2508)
SameHead(S, S1) ==
    Check(S1, "repair_moves_head",
          S1.m.op = S.m.op /\ HeaderWithOp(S1.m, S.m.op) = HeaderWithOp(S.m, S.m.op))

\* get_headers (3159) and headers (3300).  One header of the message per step.
OnHeaders(r, p, h) ==
    LET S == Load(r) IN
    /\ SendsHeader(p, r, h) /\ ~HasHeader(rep[r], h) /\ IsValid(h)
    /\ Receiving(r) /\ Requested(S.m, S.d)
    /\ RepairHeaderOk(S.m, S.d, h)
    /\ Store(r, SameHead(S, Repair(RepairHeader(S, h), r)))
    /\ UNCHANGED <<cat, cli, env>>

\* on_repair (2517) puts a prepare of an op that is not executed into the cache before
\* repair_header decides about its header.  A late prepare of an old view whose header is
\* refused can so push the right one out of the cache, and a peer has to send that one again.
\* It only takes copies away, so it is left out of model checking; Trace.cfg switches it on.
CachesRefused == FALSE

\* get_prepare (3056) and on_repair (2455)
OnRepair(r, p, h) ==
    LET m == rep[r]
        accepted == RepairHeaderOk(m, disk[r], h)
        caching == /\ Primary(m.view) # r                         \* line 2517
                   /\ h[1] > m.commitMin /\ h[1] <= m.commitMin + CacheCapacity
    IN
    /\ p # r /\ Receiving(r)
    /\ cat[h].kind = "upgrade" \/ cat[h].rel <= m.rel             \* line 2495
    /\ IF accepted
       THEN /\ SendsPrepare(p, r, h) /\ Requested(m, disk[r])
            /\ m.status = "view_change" => h[2] < m.view          \* line 2472
       ELSE /\ CachesRefused /\ caching /\ m.status = "normal"
            /\ [t |-> "prepare", h |-> h] \in msgs
            /\ h[2] <= m.view /\ h[1] <= m.op /\ ~HasPrepare(m, h)  \* 2464-2512
    /\ Store(r,
         LET S == Load(r)
             S1 == IF caching THEN [S EXCEPT !.m.pipe = CacheInsert(@, h)] ELSE S
             S2 == RepairHeader(S1, h)
         IN  SameHead(S, IF ~accepted \/ WritesAt(m, Slot(h[1])) # {} THEN S2  \* line 2524
                         ELSE Repair(WritePrepare(S2, r, h), r)))
    /\ UNCHANGED <<cat, cli, env>>

\* replica.zig:8410: repair_prepare finds the prepare in the replica's own
\* pipeline queue or cache
RepairFromPipeline(r, h) ==
    LET S == Load(r)
        s == Slot(h[1])
    IN  /\ s \in rep[r].dirty /\ h \in rep[r].pipe /\ HasHeader(rep[r], h)
        /\ Repairing(S.m, S.d)
        /\ h[1] >= OpRepairMin(S.m, S.d) /\ WritesAt(S.m, s) = {}
        /\ Store(r, WritePrepare(S, r, h))
        /\ UNCHANGED <<cat, cli, env>>

\* replica.zig:3795 on_journal_repair_timeout
OnJournalRepairTimeout(r) ==
    /\ rep[r].status \in {"normal", "view_change"}
    /\ \E S \in {Repair(Load(r), r)} :
          /\ S.m # rep[r] \/ S.out \ msgs # {}
          /\ Store(r, S)
    /\ UNCHANGED <<cat, cli, env>>

(***************************************************************************)
(* View change                                                             *)
(***************************************************************************)
\* The vote of r counts for r itself at once (8837), but it leaves r only when the view is
\* durable (9379).  Counting it earlier lets r give up a view that is not on its disk, which
\* no other replica can observe.  This is left out of model checking; Trace.cfg switches it on.
OwnVoteAtOnce == FALSE

\* replica.zig:1626 (heartbeat lost), 3751 (view change takes too long) and
\* 3739 (repeat).  A primary never votes against its own view (line 1597).
SendExitView(r) ==
    LET m == rep[r]
        sent == disk[r].sb.view >= m.view                         \* line 9379
        x == [t |-> IF sent THEN "exit_view" ELSE "own_exit_view", from |-> r, view |-> m.view]
    IN  /\ Receiving(r)
        /\ IsBackup(r) \/ m.status = "view_change"
        /\ Once(sent \/ OwnVoteAtOnce)
        /\ x \notin msgs
        /\ msgs' = msgs \cup {x}
        /\ UNCHANGED <<rep, disk, cat, cli, env, hist>>

\* replica.zig:2549-2592 on_exit_view
OnExitViewQuorum(r) ==
    LET m == rep[r]
        votes == {x.from : x \in {y \in msgs :
                     \/ /\ y.t = "exit_view" /\ y.view = m.view
                        /\ y.from = r \/ Linked(y.from, r)
                     \/ y.t = "own_exit_view" /\ y.view = m.view /\ y.from = r}}
    IN  /\ Receiving(r) /\ m.status \in {"normal", "view_change"}
        /\ m.syncing = "idle"                                     \* line 6843
        /\ Cardinality(votes) >= QuorumViewChange
        /\ Store(r, TransitionToViewChange(Load(r), r, m.view + 1))
        /\ UNCHANGED <<cat, cli, env>>

\* Pings and pongs carry the sender's durable view (replica.zig:1860, 3598).
PingViews(r) == {disk[p].sb.view : p \in {q \in Replica \ {r} : Up(q) /\ Linked(q, r)}}
\* replica.zig:11125 jump_view on a join_view, exit_view, ping or pong of a
\* newer view
NewerViews(r) ==
    {x.view : x \in {y \in msgs : /\ y.t \in {"join_view", "exit_view"}
                                 /\ y.view > rep[r].view /\ Linked(y.from, r)}}
    \cup {v \in PingViews(r) : v > rep[r].view}
JumpView(r, view) ==
    /\ Receiving(r) /\ rep[r].status \in {"normal", "view_change"}
    /\ view \in NewerViews(r)
    /\ Store(r, TransitionToViewChange(Load(r), r, view))
    /\ UNCHANGED <<cat, cli, env>>

\* replica.zig:3759 on_join_view_message_timeout: the vote is built again and
\* may have other bits
ResendJoinView(r) ==
    /\ rep[r].status = "view_change" /\ rep[r].logView < rep[r].view
    /\ ~rep[r].jvq /\ Gate(Load(r))
    /\ \E S \in {SendJoinView(Load(r), r)} : S.out \ msgs # {} /\ Store(r, S)
    /\ UNCHANGED <<cat, cli, env>>

\* The votes that candidate r may have received when a vote made it decide: its
\* own vote is there from the start (line 2623); every earlier arrival did not
\* lead to a decision.
RECURSIVE Undecided(_, _)
Undecided(V, own) ==
    \/ Cardinality(V) < QuorumViewChange
    \/ /\ QuorumHeaders(V).res # "complete_valid"
       /\ \E j \in V \ {own} : Undecided(V \ {j}, own)
WaitsForVotes(r) ==
    /\ Receiving(r) /\ rep[r].status = "view_change" /\ rep[r].syncing = "idle"
    /\ Primary(rep[r].view) = r /\ ~rep[r].jvq /\ rep[r].own # Nil
DecidingVotes(r) ==
    LET own == rep[r].own
        J == {j \in msgs : /\ j.t = "join_view" /\ j.view = rep[r].view
                           /\ j.from # r /\ Linked(j.from, r)}
        sets == {{own} \cup W : W \in {X \in SUBSET J :
                    /\ Cardinality(X) >= QuorumViewChange - 1
                    /\ \A a, b \in X : a.from = b.from => a = b}}
    IN  IF ~WaitsForVotes(r) THEN {}
        ELSE {V \in sets : /\ QuorumHeaders(V).res = "complete_valid"
                           /\ \E j \in V \ {own} : Undecided(V \ {j}, own)}

\* Votes with an older log_view, their valid headers in order (line 9834)
RECURSIVE UncanonicalHeaders(_)
UncanonicalHeaders(V) ==
    IF V = {} THEN <<>>
    ELSE LET j == CHOOSE x \in V : \A y \in V : x.from <= y.from
             hs == [i \in DOMAIN j.hs |-> [h |-> j.hs[i].h, committed |-> j.hs[i].h[1] <= j.cm]]
         IN  SelectSeq(hs, LAMBDA e : IsValid(e.h)) \o UncanonicalHeaders(V \ {j})
RECURSIVE ApplyUncanonical(_, _)
ApplyUncanonical(S, es) ==
    IF es = <<>> THEN S
    ELSE ApplyUncanonical(IF es[1].committed THEN ReplaceHeader(S, es[1].h)  \* 9851
                                             ELSE RepairHeader(S, es[1].h),  \* 9853
                          Tail(es))

\* replica.zig:9765-9857 primary_set_log_from_join_view_messages
SetLogFromVotes(S, V, q) ==
    LET S1 == Check(Check(S, "new_head_covers_commit_max",        \* 9803-9807
                          q.head >= Max(q.low, Max(S.m.commitMax, CkptOp(S.d)))),
                    "new_log_hash_chain",                         \* line 12060
                    \A op \in (q.low + 1)..q.head :
                       cat[CanonicalHeader(V, op)].pv = CanonicalHeader(V, op - 1)[2])
        S2 == SetOpAndCommitMax(S1, q.head, VoteCommitMax(V))     \* line 9818
        S3 == ReplaceHeaders(S2, [i \in 1..(q.head - q.low + 1) |->
                                    CanonicalHeader(V, q.head - i + 1)])
        S4 == ApplyUncanonical(S3, UncanonicalHeaders(
                                {j \in V : j.logView < VoteLogView(V)}))
        heads == {cat[j.hs[1].h].ts : j \in {x \in V : IsValid(x.hs[1].h)}}
    IN  IF TrackTime
        THEN [S4 EXCEPT !.m.pts = MaxOf(heads \cup {@})]          \* line 9790
        ELSE S4

\* replica.zig:2608-2749 on_join_view of the vote that completes the decision.
\* V is the set of votes that r has received, its own included.
OnJoinViewQuorum(r, V) ==
    /\ V \in DecidingVotes(r)
    /\ Store(r,
         LET S == Load(r)
             m == S.m
             ckptMax == VoteCkptMax(V)
             commit == Max(m.commitMax, VoteCommitMax(V))         \* line 2677
             forfeit ==                                           \* line 2689
                 Checkpointing
                 /\ \/ CheckpointDurable(CkptOpNext(S.d), commit)
                    \/ ckptMax > CkptOp(S.d) /\ m.view - m.logView < ReplicaCount
             next == {v \in (m.view + 1)..(m.view + ReplicaCount - 1) :
                         \E j \in V : j.from = Primary(v) /\ j.ckpt = ckptMax}
             S1 == SetLogFromVotes([S EXCEPT !.m.jvq = TRUE], V, QuorumHeaders(V))
         IN  IF forfeit
             THEN IF next = {}                                    \* line 2715
                  THEN Check(S, "forfeit_finds_primary", FALSE)
                  ELSE TransitionToViewChange(S, r, MinOf(next))
             ELSE Repair([S1 EXCEPT !.m.logView = m.view], r))
    /\ UNCHANGED <<cat, cli, env>>

\* replica.zig:7801-7819 and 9902-9959: the candidate has all prepares and has
\* committed everything up to commit_max; the uncommitted rest is read into the
\* pipeline (8069-8276).  The only caller is repair() (line 7817), which has sent the
\* view message and started the write of log_view just before (7793-7798).  Without that
\* write the primary could prepare ops in a view that it forgets in a crash.
PrimaryStartView(r) ==
    LET m == rep[r] IN
    /\ Candidate(m, r) /\ m.opened /\ m.syncing = "idle"
    /\ m.commitMin = m.commitMax /\ m.cs = "idle"
    /\ HeadersRepaired(m, disk[r]) /\ PreparesRepaired(m, disk[r])
    /\ \E rest \in {{HeaderWithOp(m, op) : op \in (m.commitMax + 1)..m.op}} :
          /\ \A h \in rest : Available(m, disk[r], h)
          /\ Store(r,
               LET S0 == Repair(Load(r), r)                       \* 7788-7798
                   S1 == TransitionToNormal(
                            [S0 EXCEPT !.m.pipe = rest,
                               !.m.abdTimer = TrackAbdication /\ rest # {}],  \* 10168
                            m.view)
               IN  SendPrepareOksFrom(S1, r, m.commitMax + 1))    \* line 9958
    /\ UNCHANGED <<cat, cli, env>>

(***************************************************************************)
(* Installing a view: view and get_view messages                           *)
(***************************************************************************)
\* Two inputs of repair_stuck() that the state does not have; Trace.cfg replaces them by what the
\* replica knew.
\* Lines 8531-8532: commit_min has grown since on_repair_sync_timeout (3803) has looked at it the
\* last time but one.  This only delays the answer: the timer can fire twice before the next commit.
RepairAdvances == FALSE
\* Line 8543: a read waits for a block that has to come from another replica.  Such a read can be
\* there as long as the state machine opens or a commit runs, and blocks are missing.
ReadWaits == TRUE
\* replica.zig:8520 repair_stuck
RepairStuck(m, d) ==
    LET h == HeaderWithOp(m, m.commitMin + 1) IN
    /\ m.commitMin # m.commitMax
    /\ m.cs \notin {"ckpt_data", "ckpt_sb"} /\ m.status # "recovering_head"
    /\ ~RepairAdvances
    /\ \/ ~ValidHashChain(m, d)                                   \* line 8538
       \/ h = NoHeader \/ Slot(m.commitMin + 1) \in m.dirty       \* line 8541
       \/ /\ ReadWaits                                            \* line 8543
          /\ ~m.opened \/ (m.cs \in {"prefetch", "compact"} /\ d.tmiss # {})

\* get_view is sent by a view change that takes too long (3774), by jump_view
\* (11206), by a replica whose head is behind (7635) or stuck (3803).  Only a
\* normal primary of the same view answers (3022, 6160-6294).
NeedsView(r, view) ==
    LET m == rep[r] IN
    /\ Receiving(r)
    /\ \/ m.view < view
       \/ m.view = view /\ m.status \in {"view_change", "recovering_head"}
       \/ m.view = view /\ m.status = "normal"
          /\ \/ m.op < OpRepairMax(m, disk[r]) \/ m.op < m.vh.hs[1][1]
             \/ RepairStuck(m, disk[r])
OnGetView(p, r) ==
    /\ p # r /\ IsPrimary(p) /\ Receiving(p)
    /\ Linked(r, p) /\ Once(NeedsView(r, rep[p].view))
    /\ \E S \in {SendView(Load(p), p,
                          IF rep[r].status = "recovering_head" THEN r ELSE -1)} :
          S.out \ msgs # {} /\ Store(p, S)
    /\ UNCHANGED <<cat, cli, env>>

\* replica.zig:2913-3020 on_view_set_journal
SetJournal(S, r, v) ==
    LET m == S.m
        pm == OpPrepareMaxSync(m, S.d)
        fits == {i \in DOMAIN v.hs : v.hs[i][1] <= pm /\          \* line 2942
                    (m.logView < m.view \/ v.hs[i][1] >= m.op)}
        S1 == IF fits = {} THEN AdvanceCommitMax(S, v.cmax)       \* line 2975
              ELSE SetOpAndCommitMax(S, v.hs[MinOf(fits)][1], v.cmax)
        S2 == IF fits # {} /\ m.syncing = "updating_checkpoint"
              THEN [S1 EXCEPT !.m.commitMin = m.syncMsg.ckpt[1]]  \* line 2961
              ELSE S1
        S3 == [ReplaceHeaders(S2, SelectSeq(v.hs, LAMBDA h : h[1] <= pm))
                 EXCEPT !.m.vh = [cmd |-> "view", hs |-> v.hs]]   \* line 2985
        SyncUpdate(X) == IF X.m.syncing = "updating_checkpoint"
                         THEN ViewDurableUpdate(X) ELSE X
        \* 10069 transition_to_normal_from_recovering_head_status
        S4 == [S3 EXCEPT !.m.status = "normal", !.m.logView = v.view]
    IN  Repair(IF m.status = "view_change"
               THEN SendPrepareOksFrom(TransitionToNormal(S3, v.view), r,
                                       S3.m.commitMax + 1)        \* line 2994
               ELSE IF m.status = "recovering_head"
               THEN SyncUpdate(IF m.logView # v.view
                               THEN ViewDurableUpdate(S4) ELSE S4)  \* line 2999
               ELSE SyncUpdate(S3), r)                            \* line 3005

\* replica.zig:2759-2849 on_view, 2851-2911 on_view_set_checkpoint
OnView(r, v) ==
    LET m0 == rep[r]
        d == disk[r]
    IN  /\ v.t = "view" /\ v.from # r /\ v \in msgs /\ Linked(v.from, r)
        /\ Receiving(r)
        /\ v.view >= m0.view                                      \* line 6867
        /\ v.cmax >= CkptOp(d)                                    \* line 6888
        /\ m0.status = "recovering_head" =>                       \* line 2764
              v.view > m0.view \/ v.op >= OpPrepareMax(d) \/ v.nonce = r
        /\ ~(v.view = m0.logView /\ v.op < m0.op)                 \* line 2800
        /\ Store(r,
             LET S0 == Load(r)
                 S1 == IF m0.status = "recovering_head" THEN [S0 EXCEPT !.m.view = v.view]
                       ELSE IF m0.view < v.view THEN TransitionToViewChange(S0, r, v.view)
                       ELSE S0
                 m == S1.m
                 far == CheckpointDurable(CkptOpNext(d) + CheckpointInterval, v.cmax)
                 stuck == m.syncing = "idle" /\ RepairStuck(m, d)
                 sync == Checkpointing /\ NextDurable(d, v.cmax) /\ (far \/ stuck)  \* 2868-2882
                 busy == m.cs \in {"ckpt_data", "ckpt_sb"} \/ m.syncing = "updating_checkpoint"
             IN  IF ~sync THEN SetJournal(S1, r, v)
                 ELSE IF busy THEN S1                             \* lines 2892-2894
                 ELSE Check([S1 EXCEPT !.m.syncing = "canceling", !.m.syncMsg = v],
                            "sync_forward", v.ckpt[1] > CkptOp(d)))  \* line 2906
        /\ UNCHANGED <<cat, cli, env>>

(***************************************************************************)
(* State sync (Scenario 3), replica.zig:10415-10975 and 945-1062           *)
(***************************************************************************)
\* replica.zig:10484-10531 sync_cancel_grid_callback: grid IO has stopped, the
\* commit in progress is dropped; 10533-10589 sync_superblock_update_start resets
\* the state machine, its timestamps (state_machine.zig:1025) and the sessions, but not
\* the reply writes in flight.
SyncCancelDone(r) ==
    LET m == rep[r] IN
    /\ Up(r) /\ m.syncing = "canceling"
    /\ Store(r,
         LET c == CkptOp(disk[r])
             v == m.syncMsg
             range == IF m.tables # <<>> THEN m.tables            \* line 10566
                      ELSE <<IF c = 0 THEN 0 ELSE Trigger(c) + 1, Trigger(v.ckpt[1])>>
             S1 == [Load(r) EXCEPT
                      !.m.syncing = "updating_checkpoint",
                      !.m.cs = "idle", !.m.cop = NoHeader,        \* line 10498
                      !.m.opened = FALSE, !.m.blocksWr = FALSE,
                      !.m.pts = 0,                                \* line 10547
                      !.m.sess = [x \in Client |-> NoEntry],
                      !.m.replyFaulty = {},                       \* line 10558
                      !.m.tables = range]
         IN  SetJournal(S1, r, v))                                \* line 10530
    /\ UNCHANGED <<cat, cli, env>>

\* Another replica p still has the blocks of checkpoint c: it is its current
\* checkpoint, or the previous one while the current one is not durable
\* (replica.zig:5316: only then are old blocks released).
HoldsCheckpoint(p, c) ==
    LET d == disk[p] IN
    \/ CkptOp(d) = c /\ (d.blocksOk \/ rep[p].blocksWr)
    \/ /\ CkptOp(d) = CheckpointAfter(c) /\ d.prevOk
       /\ ~CheckpointDurable(CkptOp(d), rep[p].commitMax)
\* replica.zig:3324 on_get_blocks: p answers r, which repairs the blocks of its checkpoint or
\* the table of op
SendsBlocks(p, r) == Peer(p, r) /\ HoldsCheckpoint(p, CkptOp(disk[r]))
SendsTable(p, r, op) == SendsBlocks(p, r) /\ op \notin disk[p].tmiss

\* replica.zig:945 grid_open_callback, 968 client_sessions_open_callback, 1019
\* state_machine_open_callback.  Replies of ops in the sync range are marked
\* faulty without looking at the writes in flight (line 1010, D-9).
OpenState(S) ==
    LET sb == S.d.sb
        lost == {c \in Client : /\ sb.sess[c].ses # 0 /\ sb.smax > 0 /\ HasBody(sb.sess[c].h)
                                /\ sb.sess[c].h[1] >= sb.smin
                                /\ sb.sess[c].h[1] <= sb.smax}
    IN  [S EXCEPT !.m.opened = TRUE, !.m.sess = sb.sess, !.m.replyFaulty = lost]

\* The blocks of the checkpoint are read from the local grid or from a peer
\* (on_block 3454).  A block from a peer is used at once (line 3499) and written
\* to the grid afterwards (line 3538, D-10).
OpenGrid(r) ==
    LET S == Load(r)
        S1 == OpenState(S)
    IN  /\ Up(r) /\ ~S.m.opened /\ S.m.syncing = "idle"
        /\ S.m.status # "recovering" /\ S.m.cs = "idle"
        /\ \/ S.d.blocksOk /\ Store(r, S1)
           \/ /\ ~S.d.blocksOk
              /\ \E p \in Replica : SendsBlocks(p, r)
              /\ Store(r, IF AsyncReplies THEN [S1 EXCEPT !.m.blocksWr = TRUE]
                                          ELSE [S1 EXCEPT !.d.blocksOk = TRUE])
        /\ UNCHANGED <<cat, cli, env>>

\* replica.zig:3538-3590: the write of the repaired blocks is done
BlocksWritten(r) ==
    /\ Up(r) /\ rep[r].blocksWr
    /\ Store(r, [Load(r) EXCEPT !.m.blocksWr = FALSE, !.d.blocksOk = TRUE])
    /\ UNCHANGED <<cat, cli, env>>

\* replica.zig:10808 sync_enqueue_tables, 3454 on_block: one table is complete
RepairTable(r, p, op) ==
    /\ Up(r) /\ rep[r].opened /\ rep[r].syncing = "idle"
    /\ op \in disk[r].tmiss /\ SendsTable(p, r, op)
    /\ Store(r, [Load(r) EXCEPT !.d.tmiss = @ \ {op}])
    /\ UNCHANGED <<cat, cli, env>>

\* replica.zig:10873-10901: no table of the range is missing; continue with the
\* rest of the superblock's range or finish and acknowledge what was held back
\* (send_prepare_oks_after_syncing_tables, 8780).  Client replies are not
\* considered (D-7).
SyncTablesDone(r) ==
    LET S == Load(r)
        m == S.m
        S1 == [S EXCEPT !.m.tables = <<>>]
        trigger == IF CkptOp(S.d) = 0 THEN 0 ELSE Trigger(CkptOp(S.d))
    IN  /\ Up(r) /\ m.opened /\ m.syncing = "idle" /\ m.tables # <<>>
        /\ S.d.tmiss \cap (m.tables[1]..m.tables[2]) = {}
        /\ Store(r, IF m.tables[2] < S.d.sb.smax
                    THEN [S EXCEPT !.m.tables = <<m.tables[2] + 1, S.d.sb.smax>>]
                    ELSE SendPrepareOksFrom(S1, r, Max(m.commitMax + 1,
                                                       trigger + Pipeline + 1)))
        /\ UNCHANGED <<cat, cli, env>>

\* replica.zig:7767: repair asks for the reply of the first faulty slot only (D-8)
LowestFaulty(m) ==
    CHOOSE c \in m.replyFaulty : \A x \in m.replyFaulty : m.sess[c].slot <= m.sess[x].slot
\* replica.zig:2342 on_reply: r receives the reply that its entry of c names
OnReply(S, c) == WriteReply(S, c, S.m.sess[c].h, "repair")
\* get_reply (3213) and on_reply in one step
RepairReply(r, p) ==
    LET S == Load(r)
        c == LowestFaulty(S.m)
        S1 == Check(S, "reply_sync", ReplySyncOk(rep[p], c))
    IN  /\ Receiving(r) /\ Peer(p, r) /\ Requested(S.m, S.d)
        /\ S.m.replyFaulty # {}
        /\ rep[p].sess[c].ses # 0 /\ rep[p].sess[c].h = S.m.sess[c].h  \* line 3228
        /\ Store(r, IF ReplyAvailable(p, c) THEN OnReply(S1, c) ELSE S1)
        /\ UNCHANGED <<cat, cli, env>>

\* on_get_reply_read_callback (3264-3283) and on_request_repeat_reply_callback
\* (6733-6751): the slot holds another reply or a damaged one and becomes faulty
ReadReplyFails(r, c) ==
    LET S == Load(r)
        m == S.m
    IN  /\ Up(r) /\ m.opened /\ m.sess[c].ses # 0 /\ HasBody(m.sess[c].h)
        /\ c \notin m.replyFaulty /\ m.replyWr[c] = <<>>
        /\ S.d.reply[c] # m.sess[c].h
        /\ Store(r, [S EXCEPT !.m.replyFaulty = @ \cup {c}])
        /\ UNCHANGED <<cat, cli, env>>

\* client_replies.zig:431 write_reply_callback
ReplyWriteDone(r, c) ==
    LET S == Load(r)
        q == S.m.replyWr[c]
    IN  /\ Up(r) /\ q # <<>> /\ ~env.hang[r]
        /\ Store(r, [S EXCEPT !.d.reply[c] = q[1].h, !.m.replyWr[c] = Tail(q)])
        /\ UNCHANGED <<cat, cli, env>>

(***************************************************************************)
(* Restart, replica.zig:650-929                                            *)
(***************************************************************************)
\* replica.zig:7044-7098 op_head_certain
OpHeadCertain(m, d) ==
    LET pmSlot == Slot(OpPrepareMax(d))
        head == Slot(m.op + 1)
    IN  \/ m.op = OpPrepareMax(d)                                 \* line 7050
        \/ /\ Slot(m.op) \notin m.faulty                          \* line 7058
           /\ pmSlot \notin m.faulty                              \* line 7069
           /\ \A s \in m.faulty :                                 \* line 7086
                 IF head = pmSlot THEN s # pmSlot ELSE ~InSlotRange(s, head, pmSlot)

\* line 926 grid.open() with the blocks of the checkpoint in the local grid: the state
\* machine opens in the same step.  An operator of its own, so that Trace.tla can make it a
\* step of its own (OpenGrid), as it is in the code.
OpensAtOnce(d) == d.blocksOk

\* replica.zig:767-929: after the journal has been recovered, find the head op
\* and choose the first status.
Open(S, r) ==
    LET m == S.m
        d == S.d
        sb == d.sb
        \* line 788: only a log that belongs to the current view has its head on disk
        head0 == IF sb.logView = sb.view
                 THEN MaxOf({-1} \cup {m.hdr[s][1] : s \in {x \in Slots : IsValid(m.hdr[x])}})
                 ELSE -1
        fits == {i \in DOMAIN sb.vh : /\ IsValid(sb.vh[i])        \* line 823
                                     /\ sb.vh[i][1] <= OpPrepareMax(d)
                                     /\ sb.vh[i][1] >= head0}
        m1 == IF fits # {} THEN SetHeaderAsDirty(m, sb.vh[MinOf(fits)])  \* line 831
              ELSE IF head0 = -1
                      /\ \/ JournalOpMaximum(m) < CkptOp(d)       \* line 840
                         \/ JournalOpMaximum(m) = 0 /\ HeaderWithOp(m, 0) = NoHeader
              THEN SetHeaderAsDirty(m, sb.ckpt)                   \* line 848
              ELSE m
        op == IF fits # {} THEN sb.vh[MinOf(fits)][1]
              ELSE IF head0 # -1 THEN head0 ELSE JournalOpMaximum(m1)
        m2 == [m1 EXCEPT !.op = op, !.commitMin = CkptOp(d),
                         !.commitMax = MaxOf({sb.cmax, CkptOp(d),
                                              SubSat(op, Pipeline)}),  \* line 860
                         !.tables = IF sb.smax # 0                \* line 910
                                    THEN <<sb.smin, sb.smax>> ELSE <<>>,
                         !.fix = {}]
        S1 == Check([S EXCEPT !.m = m2], "open_head",             \* line 856
                    op >= CkptOp(d) /\ HeaderWithOp(m2, op) # NoHeader)
        S2 == IF sb.logView < sb.view
              THEN TransitionToViewChange(S1, r, sb.view)         \* line 901
              ELSE IF ~OpHeadCertain(m2, d)
              THEN [S1 EXCEPT !.m.status = "recovering_head"]     \* line 895
              ELSE IF Primary(sb.view) = r
              THEN TransitionToViewChange(S1, r, sb.view + 1)     \* line 890
              ELSE [S1 EXCEPT !.m.status = "normal"]              \* line 892
    IN  IF OpensAtOnce(d) THEN OpenState(S2) ELSE S2

\* Property FaultySlotSticky, evaluated when the journal has been recovered: an
\* owed op is still there or its slot is faulty.
StickyOk(j, r) ==
    \A h \in hist.owed[r] :
        \/ j.hdr[Slot(h[1])] = h
        \/ Slot(h[1]) \in j.faulty
        \/ h[1] > OpPrepareMax(disk[r])

\* replica.zig:763 journal.recover, journal.zig:1240 recover_slots.  If headers
\* must be repaired on disk, recover_fix writes one sector per step (RecoverFix).
\* The clock of a new process has no agreement with the others yet (clock.zig:231).  Without
\* TrackTime the clocks agree again before anything depends on it.
RestartEffect(r, j) ==
    LET d == disk[r]
        fix == {SectorOf(s) : s \in j.dirty \ j.faulty}
        m == [EmptyMemory EXCEPT
                !.status = "recovering", !.view = d.sb.view, !.logView = d.sb.logView,
                !.hdr = j.hdr, !.red = j.red, !.dirty = j.dirty, !.faulty = j.faulty,
                !.inh = j.inh, !.fix = fix, !.rel = d.sb.rel,
                !.vh = [cmd |-> IF d.sb.logView = d.sb.view THEN "view" ELSE "join_view",
                        hs |-> d.sb.vh]]
        S == Check([Load(r) EXCEPT !.m = m], "faulty_slot_sticky", StickyOk(j, r))
    IN  IF fix = {} THEN Open(S, r) ELSE S
Restart(r) ==
    LET d == disk[r]
        \* view messages that answer this process have not been sent yet
        old == {x \in msgs : x.t = "view" /\ x.nonce = r}
    IN  /\ ~Up(r) /\ r \notin env.lost
        /\ d.sb.rel \in OldRelease..env.bin[r]                    \* line 754
        /\ \E j \in {RecoverSlots(d, CkptOp(d), OpPrepareMax(d))} :
              /\ j.faulty # Slots                                 \* line 767
              /\ \E S \in {Drain(RestartEffect(r, j), r, 4)} :
                    /\ rep' = [rep EXCEPT ![r] = S.m]
                    /\ disk' = [disk EXCEPT ![r] = S.d]
                    /\ msgs' = (msgs \ old) \cup {[x EXCEPT !.nonce = -1] : x \in old} \cup S.out
                    /\ hist' = S.g
        /\ env' = IF TrackTime THEN [env EXCEPT !.synced[r] = FALSE] ELSE env
        /\ UNCHANGED <<cat, cli>>

\* journal.zig:1609-1701 recover_fix: write one header sector from
\* headers_redundant, in which every faulty slot is a valid reserved header (D-1)
RecoverFix(r) ==
    LET m == rep[r] IN
    /\ m.status = "recovering" /\ m.fix # {}
    /\ Store(r,
         LET k == MinOf(m.fix)
             m1 == [m EXCEPT !.fix = @ \ {k},
                             !.dirty = @ \ {s \in SectorSlots(k) : s \notin m.faulty}]
             S1 == [Load(r) EXCEPT !.m = m1, !.d = WriteSector(@, k, HeaderSector(m, k))]
         IN  IF m1.fix = {} THEN Open(S1, r) ELSE S1)
    /\ UNCHANGED <<cat, cli, env>>

(***************************************************************************)
(* Faults                                                                  *)
(***************************************************************************)
\* The disk after a crash.  Every write in flight is on its own kept, lost or
\* torn; header sectors are atomic, only the first write of a queue has started;
\* the superblock has several copies and is atomic (testing/storage.zig:6-24).
CrashedDisk(d, m, wp, wh, ws, wr, wb) ==
    LET d1 == [d EXCEPT
                 !.prep = [s \in Slots |->
                    IF \E h \in m.pw : Slot(h[1]) = s
                    THEN LET h == CHOOSE x \in m.pw : Slot(x[1]) = s
                         IN  IF wp[h] = "kept" THEN h
                             ELSE IF wp[h] = "torn" THEN Corrupt(s) ELSE @[s]
                    ELSE @[s]],
                 !.hdrs = [s \in Slots |->
                    IF SectorOf(s) \in wh THEN m.hq[SectorOf(s)][1].sec[s] ELSE @[s]],
                 !.reply = [c \in Client |->
                    IF m.replyWr[c] = <<>> THEN @[c]
                    ELSE IF wr[c] = "kept" THEN m.replyWr[c][1].h
                    ELSE IF wr[c] = "torn" THEN NoHeader ELSE @[c]],
                 !.blocksOk = @ \/ (m.blocksWr /\ wb)]
    IN  IF ws THEN InstallSuperblock(d1, m.sbq[1]) ELSE d1

\* What happens to the writes in flight: o.wp per prepare, o.wh the header sectors
\* that are written, o.ws the superblock, o.wr per reply, o.wb the blocks
Outcomes == {"kept", "lost", "torn"}
CrashOutcomes(r) ==
    LET m == rep[r] IN
    [wp : [m.pw -> Outcomes],
     wh : SUBSET {k \in Sectors : m.hq[k] # <<>>},
     ws : IF m.sbq = <<>> THEN {FALSE} ELSE BOOLEAN,
     wr : [{c \in Client : m.replyWr[c] # <<>>} -> Outcomes],
     wb : IF m.blocksWr THEN BOOLEAN ELSE {FALSE}]
CrashWith(r, o) ==
    /\ Up(r) /\ o \in CrashOutcomes(r)
    /\ disk' = [disk EXCEPT ![r] = CrashedDisk(@, rep[r], o.wp, o.wh, o.ws, o.wr, o.wb)]
    /\ rep' = [rep EXCEPT ![r] = EmptyMemory]
    /\ UNCHANGED <<msgs, cat, cli, env, hist>>
Crash(r) == \E o \in CrashOutcomes(r) : CrashWith(r, o)

\* Power loss of the whole cluster: all replicas crash, one after the other
\* without any other step in between, and what they had sent is lost.
PowerLoss ==
    /\ env.power
    /\ env' = [env EXCEPT !.power = FALSE]
    /\ msgs' = {x \in msgs : x.t \in {"request", "reply", "eviction"}}
    /\ UNCHANGED <<rep, disk, cat, cli, hist>>
PowerBack ==
    /\ ~env.power /\ \A r \in Replica : ~Up(r)
    /\ env' = [env EXCEPT !.power = TRUE]
    /\ UNCHANGED <<rep, disk, msgs, cat, cli, hist>>

\* A completed write of a prepare that never reached the disk; the slot keeps its
\* old content (journal.zig:2229-2253).
LoseWrite(r, h) ==
    LET S == Load(r)
        m == S.m
        s == Slot(h[1])
        k == SectorOf(s)
        m1 == [m EXCEPT !.pw = @ \ {h}, !.inh[s] = h, !.red[s] = h]
    IN  /\ Up(r) /\ h \in m.pw /\ HasHeader(m, h)
        /\ Store(r, [S EXCEPT !.m = [m1 EXCEPT !.hq[k] =
                                Append(@, [h |-> h, sec |-> HeaderSector(m1, k)])]])
        /\ UNCHANGED <<cat, cli, env>>
\* The same for the write of a header sector.
LoseHeaderWrite(r, k) ==
    LET S == Load(r)
        m == S.m
        h == m.hq[k][1].h
        s == Slot(h[1])
    IN  /\ Up(r) /\ m.hq[k] # <<>>
        /\ HasHeader(m, h) /\ m.red[s] = h /\ m.inh[s] = h
        /\ Store(r, SendPrepareOk([S EXCEPT !.m.hq[k] = Tail(@),
                                            !.m.dirty = @ \ {s},
                                            !.m.faulty = @ \ {s}], r, h))
        /\ UNCHANGED <<cat, cli, env>>

\* Another replica has an intact copy of h or a checkpoint that covers it
\* (testing/storage.zig:14-16: the last copy is never damaged)
CopyElsewhere(r, h) ==
    Once(\E p \in Replica \ {r} :
            /\ p \notin env.lost
            /\ \/ disk[p].prep[Slot(h[1])] = h
               \/ Checkpointing /\ h[1] <= CkptOp(disk[p]))

\* A slot of the prepare ring fails its checksum from now on (latent sector error)
DamagePrepare(r, s) ==
    /\ disk' = [disk EXCEPT ![r].prep[s] = Corrupt(s)]
    /\ UNCHANGED <<rep, msgs, cat, cli, env, hist>>
CorruptPrepare(r, s) ==
    LET h == disk[r].prep[s] IN
    IsValid(h) /\ CopyElsewhere(r, h) /\ DamagePrepare(r, s)

\* The same for a stored reply; one other replica keeps an intact copy
\* (testing/storage.zig:1119-1160 damages at most replication quorum - 1 copies)
DamageReply(r, c) ==
    /\ disk' = [disk EXCEPT ![r].reply[c] = NoHeader]
    /\ UNCHANGED <<rep, msgs, cat, cli, env, hist>>
CorruptReply(r, c) ==
    LET h == disk[r].reply[c] IN
    /\ IsValid(h)
    /\ \E p \in Replica \ {r} : p \notin env.lost /\ disk[p].reply[c] = h
    /\ DamageReply(r, c)

\* Permanent loss of a data file
LoseFile(r) ==
    /\ rep' = [rep EXCEPT ![r] = EmptyMemory]
    /\ env' = [env EXCEPT !.lost = @ \cup {r}]
    /\ UNCHANGED <<disk, msgs, cat, cli, hist>>
LoseDisk(r) ==
    /\ r \notin env.lost
    /\ \A h \in hist.exec : CopyElsewhere(r, h)
    /\ LoseFile(r)

\* replica_reformat.zig:173: the view of the new file is the client's view plus this.
\* An operator of its own, so that a cfg can ask which offset would be enough.
RecoverViewOffset == 2

\* replica_reformat.zig:92 format: a new data file for r
FormatFile(r, view, release) ==
    /\ disk' = [disk EXCEPT ![r] = [FormattedDisk EXCEPT !.sb.view = view, !.sb.rel = release]]
    /\ env' = [env EXCEPT !.lost = @ \ {r}, !.inc[r] = @ + 1]
    /\ hist' = [hist EXCEPT !.acked[r] = {}, !.owed[r] = {}]
    /\ UNCHANGED <<rep, msgs, cat, cli>>

\* The requests of `tigerbeetle recover`: a register and noops, one pipeline in total, each
\* sent after the reply to the one before (replica_reformat.zig:108-177).  The primary that
\* has replied prepares the next one with a commit at or above the one before.  So the logs
\* of the survivors prove that all requests except the last are committed.  This needs two:
\* the tool sends 8 (config.zig:155), but Pipeline may be 1 here.  Left out: a new primary
\* that prepares a request before it knows that the one before is committed.
RecoverRequests == Max(Pipeline, 2)
\* Are they committed, the last one at or below op `last`?  They are requested after the
\* loss, which the state does not show.  Instead: the old replica has not acknowledged
\* them, and they lie above every committed op that it has acknowledged.
RequestsCommitted(r, last) ==
    LET old == {a[1] : a \in hist.acked[r]}
        done == {e[1] : e \in hist.committed}
        new == {h \in done \ old : \A g \in done \cap old : g[1] < h[1]}
        RECURSIVE Chain(_)          \* the longest sequence of requests up to op
        Chain(op) == LET s == {h \in new : h[1] <= op} IN
                     IF s = {} THEN 0
                     ELSE 1 + Chain(cat[CHOOSE h \in s : \A g \in s : g[1] <= h[1]].commit)
    IN  Chain(last) >= RecoverRequests

\* `tigerbeetle recover`, replica_reformat.zig:81-177.  Its requests are committed, and
\* everything the old replica may have acknowledged is committed or truncated; the new
\* file has the client's view + 2 (line 173, D-5), log_view 0 and an empty log.  p is the
\* primary that answers the client: every reply tells the client a view (client.zig:609).
Recover(r, p) ==
    /\ r \in env.lost /\ ReplicaCount >= 3                        \* line 62
    /\ p # r /\ IsPrimary(p)
    /\ Cardinality({q \in Replica \ {r} : rep[q].status = "normal"
                       /\ rep[q].view = rep[p].view}) >= QuorumReplication
    /\ Once(\A a \in hist.acked[r] :
               \/ a[1][1] <= rep[p].commitMin
               \/ rep[p].op >= a[1][1] /\ HeaderWithOp(rep[p], a[1][1]) # a[1])
    /\ Once(RequestsCommitted(r, rep[p].commitMin))
    /\ FormatFile(r, rep[p].view + RecoverViewOffset, rep[p].rel)

\* Links that lose every message, in one direction (Scenario 5)
CutLink(p, r) ==
    /\ Linked(p, r)
    /\ env' = [env EXCEPT !.cut = @ \cup {<<p, r>>}]
    /\ UNCHANGED <<rep, disk, msgs, cat, cli, hist>>

\* The disk of r accepts IO that never completes; the event loop goes on
DiskHangs(r) ==
    /\ ~env.hang[r]
    /\ env' = [env EXCEPT !.hang[r] = TRUE]
    /\ UNCHANGED <<rep, disk, msgs, cat, cli, hist>>

(***************************************************************************)
(* Clients, client.zig                                                     *)
(***************************************************************************)
\* register() and raw_request(): one request at a time.  A resent request is the
\* same message (line 672), also when the client learned a newer view.
ClientSend(c) ==
    LET k == cli[c]
        register == k.ses = 0
        req == IF register THEN 0 ELSE k.req + 1
    IN  /\ k.st = "idle"
        /\ cli' = [cli EXCEPT ![c].st = "waiting", ![c].req = req]
        /\ msgs' = msgs \cup {[t |-> "request", client |-> c,
                              kind |-> IF register THEN "register" ELSE "request",
                              req |-> req, ses |-> k.ses, view |-> k.view, rel |-> k.rel]}
        /\ UNCHANGED <<rep, disk, cat, env, hist>>

\* client.zig:532-645 on_reply
ClientOnReply(c, x) ==
    LET k == cli[c] IN
    /\ x.t = "reply" /\ x.client = c /\ x \in msgs
    /\ k.st = "waiting" /\ cat[x.h].req = k.req                   \* line 554
    /\ cli' = [cli EXCEPT ![c].st = "idle", ![c].view = Max(@, x.view),  \* line 609
                          ![c].ses = IF cat[x.h].kind = "register"
                                     THEN x.h[1] ELSE @,          \* line 632
                          ![c].got = [h |-> x.h, view |-> x.view]]
    /\ UNCHANGED <<rep, disk, msgs, cat, env, hist>>

\* Is it true what an eviction says?  no_session: a committed register has
\* evicted the session; client_release_too_high: no primary runs the release.
EvictionTrue(c, reason) ==
    IF reason = "evict_release"
    THEN ~\E p \in Replica : IsPrimary(p) /\ rep[p].rel >= cli[c].rel
    ELSE \E e \in hist.evicted : e[1] = c /\ e[2] = cli[c].ses

\* client.zig:431-470 on_eviction
ClientOnEviction(c, x) ==
    /\ x.t = "eviction" /\ x.client = c /\ x \in msgs
    /\ cli[c].st # "evicted"
    /\ x.view >= cli[c].view                                      \* line 444
    /\ cli' = [cli EXCEPT ![c].st = "evicted",
                          ![c].misled = ~EvictionTrue(c, x.reason)]
    /\ UNCHANGED <<rep, disk, msgs, cat, env, hist>>

\* client.zig:487 on_pong_client: the client learns a newer view
OnPongClient(c, view) ==
    /\ cli[c].st # "evicted" /\ view > cli[c].view
    /\ cli' = [cli EXCEPT ![c].view = view]
    /\ UNCHANGED <<rep, disk, msgs, cat, env, hist>>

\* client.zig:647 on_ping_timeout; replica.zig:1915 on_ping_client, 6057
\* ignore_ping_client.  Ping and pong are one step.  A pong carries the durable
\* log_view of r (1925).
ClientPing(c, r) ==
    LET k == cli[c]
        m == rep[r]
        S == Load(r)
        evict == IF k.ses # 0 /\ m.sess[c].ses = 0 /\ IsPrimary(r)
                    /\ m.commitMin >= k.ses THEN "evict_no_session"  \* line 6072
                 ELSE IF k.rel > m.rel
                 THEN IF IsPrimary(r) THEN "evict_release" ELSE "ignore"  \* line 6102
                 ELSE "pong"
    IN  /\ k.st # "evicted" /\ Receiving(r) /\ Linked(Nil, r)
        /\ \/ evict = "pong" /\ OnPongClient(c, disk[r].sb.logView)
           \/ /\ evict \in {"evict_no_session", "evict_release"}
              /\ Store(r, Evict(S, c, evict))
              /\ UNCHANGED <<cat, cli, env>>

\* A client of the new release starts (Scenario 4, D-14)
ClientUpgrade(c) ==
    /\ cli[c].st = "idle" /\ cli[c].ses = 0 /\ cli[c].rel < NewRelease
    /\ cli' = [cli EXCEPT ![c].rel = NewRelease]
    /\ UNCHANGED <<rep, disk, msgs, cat, env, hist>>

(***************************************************************************)
(* Time and pulses (Scenario 5)                                            *)
(***************************************************************************)
Tick ==
    /\ TrackTime
    /\ env' = [env EXCEPT !.time = @ + 1]
    /\ UNCHANGED <<rep, disk, msgs, cat, cli, hist>>
\* The operating system clock of r is ahead of the others by "skew"
ClockJump(r, skew) ==
    /\ TrackTime /\ env.skew[r] # skew
    /\ env' = [env EXCEPT !.skew[r] = skew]
    /\ UNCHANGED <<rep, disk, msgs, cat, cli, hist>>
\* clock.zig: r loses or regains agreement with a quorum of clocks
ClockLost(r) ==
    /\ env.synced[r]
    /\ env' = [env EXCEPT !.synced[r] = FALSE]
    /\ UNCHANGED <<rep, disk, msgs, cat, cli, hist>>
ClockSynced(r) ==
    /\ ~env.synced[r]
    /\ env' = [env EXCEPT !.synced[r] = TRUE]
    /\ UNCHANGED <<rep, disk, msgs, cat, cli, hist>>

\* Clients have created pending transfers, so from now on timeouts expire again
\* and again and each one needs a pulse (state_machine.zig pulse_needed)
TransfersExpire ==
    /\ ~env.pulses
    /\ env' = [env EXCEPT !.pulses = TRUE]
    /\ UNCHANGED <<rep, disk, msgs, cat, cli, hist>>

\* Only one op without a client is in the pipeline (replica.zig:6652)
NoInternalOp(m) == ~InPipeline(m, "pulse") /\ ~InPipeline(m, "upgrade")

\* replica.zig:3963-3991 on_pulse_timeout: raises prepare_timestamp to the raw
\* clock (line 3982, D-15) and prepares a pulse; on_request (line 1974) does not
\* ask for a synchronized clock.  While a new view is being made durable, there is
\* no pulse, but the timestamp is raised all the same (line 3983).
OnPulseTimeout(r) ==
    LET m == rep[r]
        ts == Max(m.pts, RawClock(r))
    IN  /\ TrackTime /\ IsPrimary(r) /\ m.syncing = "idle"
        /\ m.op - m.commitMax < Pipeline                          \* line 3970
        /\ m.upgrade = 0 /\ NoInternalOp(m)                       \* line 11459
        /\ IF ViewUpdating(m)
           THEN /\ ts # m.pts /\ UNCHANGED cat
                /\ Store(r, Check([Load(r) EXCEPT !.m.pts = ts], "timestamp_bounded",
                                  ts <= Max(m.pts, env.time + ClockTolerance)))
           ELSE PrepareOp(r, "pulse", Nil, 0, m.rel, ts + 1)
        /\ UNCHANGED <<cli, env>>

(***************************************************************************)
(* Abdication (Scenario 5)                                                 *)
(***************************************************************************)
\* With TrackAbdication every prepare_ok is received by its own step, because it
\* also acts on the abdication timer.  Pulses are abstract there: they go through
\* the pipeline (none, pending, committing) but get no op number, so that a run
\* with infinitely many pulses can be finite.
PulseId == HeaderOf(0, -3)
OkQuorum(oks, h) == Cardinality({a \in oks : a.h = h}) >= QuorumReplication
OkEffect(m, a) ==
    LET oks == m.oks \cup {a}
        first == OkQuorum(oks, a.h) /\ ~OkQuorum(m.oks, a.h)      \* line 2303
        pending == \/ \E h \in m.pipe : ~OkQuorum(oks, h)
                   \/ m.pulse = "pending" /\ ~OkQuorum(oks, PulseId)
    IN  [m EXCEPT !.oks = oks, !.abdicating = FALSE,              \* line 2293
                  !.abdTimer = IF first /\ ~pending THEN FALSE ELSE @]  \* line 2336

\* replica.zig:2244-2340 on_prepare_ok
OnPrepareOk(r, x) ==
    LET a == [from |-> x.from, h |-> x.h] IN
    /\ TrackAbdication /\ x.t = "prepare_ok" /\ x \in msgs
    /\ Receiving(r) /\ IsPrimary(r) /\ x.view = rep[r].view
    /\ Once(x.from = r \/ Linked(x.from, r))
    /\ x.h \in rep[r].pipe /\ a \notin rep[r].oks                 \* line 2269
    /\ rep' = [rep EXCEPT ![r] = OkEffect(@, a)]
    /\ UNCHANGED <<disk, msgs, cat, cli, env, hist>>

\* A pulse is due (pending transfers expire): on_pulse_timeout or commit_execute
\* (4933); primary_pipeline_prepare starts the timer (7489).
PulseStart(r) ==
    LET m == rep[r] IN
    /\ TrackAbdication /\ ~TrackTime /\ env.pulses
    /\ CanPrepare(r) /\ m.pulse = "none" /\ m.upgrade = 0
    /\ rep' = [rep EXCEPT ![r].pulse = "pending", ![r].abdTimer = TRUE]
    /\ UNCHANGED <<disk, msgs, cat, cli, env, hist>>
\* Replica p has the pulse on disk and its prepare_ok arrives at the primary
PulseOk(r, p) ==
    LET a == [from |-> p, h |-> PulseId]
        m1 == OkEffect(rep[r], a)
    IN  /\ IsPrimary(r) /\ rep[r].pulse = "pending" /\ a \notin rep[r].oks
        /\ ~env.hang[p]
        /\ p # r => /\ IsBackup(p) /\ rep[p].view = rep[r].view
                    /\ Linked(r, p) /\ Linked(p, r)
        /\ rep' = [rep EXCEPT ![r] = IF OkQuorum(m1.oks, PulseId)
                                     THEN [m1 EXCEPT !.pulse = "committing"] ELSE m1]
        /\ UNCHANGED <<disk, msgs, cat, cli, env, hist>>
PulseCommit(r) ==
    /\ IsPrimary(r) /\ rep[r].pulse = "committing" /\ ~env.hang[r]
    /\ rep' = [rep EXCEPT ![r].pulse = "none",
                          ![r].oks = {a \in @ : a.h # PulseId}]
    /\ UNCHANGED <<disk, msgs, cat, cli, env, hist>>

\* replica.zig:3702 on_primary_abdicate_timeout: no more heartbeats
OnAbdicateTimeout(r) ==
    /\ IsPrimary(r) /\ rep[r].abdTimer /\ ~rep[r].abdicating
    /\ rep' = [rep EXCEPT ![r].abdicating = TRUE]
    /\ UNCHANGED <<disk, msgs, cat, cli, env, hist>>

\* replica.zig:3715 on_commit_message_timeout, 11418 send_commit
SendCommit(r) ==
    LET x == [t |-> "commit", from |-> r, view |-> rep[r].view, commit |-> rep[r].commitMax]
    IN  /\ IsPrimary(r) /\ ~rep[r].abdicating                     \* line 11428
        /\ disk[r].sb.view >= rep[r].view /\ x \notin msgs
        /\ msgs' = msgs \cup {x}
        /\ UNCHANGED <<rep, disk, cat, cli, env, hist>>

\* Does the failure detector of backup b get its heartbeats?
HeartbeatsReach(b) ==
    LET p == Primary(rep[b].view) IN
    /\ IsPrimary(p) /\ rep[p].view = rep[b].view
    /\ ~rep[p].abdicating /\ Linked(p, b)

(***************************************************************************)
(* Upgrades (Scenario 6)                                                   *)
(***************************************************************************)
\* An operator installs another binary; it contains all releases up to "newest"
InstallBinary(r, newest) ==
    /\ env.bin[r] # newest /\ newest \in {OldRelease, NewRelease}
    /\ Up(r) => newest >= rep[r].rel
    /\ env' = [env EXCEPT !.bin[r] = newest]
    /\ UNCHANGED <<rep, disk, msgs, cat, cli, hist>>

\* replica.zig:3591 on_ping_timeout: the ping lists the installed releases
Advertise(r) ==
    LET x == [t |-> "ping", from |-> r, view |-> disk[r].sb.view,
              ckpt |-> CkptOp(disk[r]), bin |-> env.bin[r]]
    IN  /\ NewRelease > OldRelease /\ Receiving(r) /\ x \notin msgs
        /\ msgs' = msgs \cup {x}
        /\ UNCHANGED <<rep, disk, cat, cli, env, hist>>

\* replica.zig:1867-1891 on_ping: an entry is replaced by a newer one but never
\* expires (D-22)
OnPing(r, x) ==
    LET old == rep[r].targets[x.from]
        new == [ckpt |-> x.ckpt, view |-> x.view, bin |-> x.bin]
    IN  /\ x.t = "ping" /\ x.from # r /\ x \in msgs /\ Linked(x.from, r)
        /\ Receiving(r) /\ rep[r].status # "recovering_head"
        /\ old # new
        /\ IF old = Nil THEN TRUE ELSE old.ckpt <= x.ckpt /\ old.view <= x.view
        /\ rep' = [rep EXCEPT ![r].targets[x.from] = new]
        /\ UNCHANGED <<disk, msgs, cat, cli, env, hist>>

\* replica.zig:3993-4062 on_upgrade_timeout and 4958 (after a commit): decide for
\* the upgrade, or prepare one more upgrade op until the next checkpoint gets the
\* new release.  Its release is known when its trigger is committed (10982); if an op
\* of the last bar was not an upgrade, the upgrades go on at once towards the
\* checkpoint after it.
PrepareUpgrade(r) ==
    LET m == rep[r]
        counted == {p \in Replica \ {r} : m.targets[p] # Nil /\ m.targets[p].bin >= NewRelease}
        decide == /\ m.upgrade = 0 /\ m.rel < NewRelease /\ env.bin[r] >= NewRelease
                  /\ Cardinality(counted) + 1 >= QuorumUpgrade    \* line 4039
        continue == /\ m.upgrade # 0                              \* lines 4007, 4961
                    /\ \/ m.commitMin < NextTrigger(disk[r])
                       \/ ReleaseForNextCheckpoint(Load(r)) # m.upgrade
    IN  /\ NewRelease > OldRelease /\ CanPrepare(r) /\ NoInternalOp(m)
        /\ Once(decide \/ continue)
        /\ PrepareOpChecked(r, "upgrade", Nil, 0, NewRelease, 0, "upgrade_quorum_current",
                            decide => \A p \in counted : env.bin[p] >= NewRelease)
        /\ UNCHANGED <<cli, env>>

(***************************************************************************)
(* Specification                                                           *)
(***************************************************************************)
\* hist is a record:
\*   failed     names of code assertions that would have failed
\*   acked[r]   <<h, view>>: prepare_ok sent by r since its last recover
\*   owed[r]    acknowledged prepares that r has not removed since
\*   committed  <<h, view>>: committed by the primary of that view
\*   exec       prepares executed by any replica
\*   evicted    <<client, session, op of the register that evicted it>>
InitHistory ==
    [failed |-> {}, acked |-> [r \in Replica |-> {}], owed |-> [r \in Replica |-> {}],
     committed |-> {}, exec |-> {}, evicted |-> {}]
\* env is a record:
\*   lost       replicas whose data file is lost;  inc[r]  number of recovers
\*   cut        links that lose everything;  hang[r]  the disk of r hangs
\*   power      FALSE during a power loss
\*   time, skew[r], synced[r]   exact time, clock error, clock agreement
\*   pulses     pulses are due again and again
\*   bin[r]     newest release in the installed binary
InitEnvironment ==
    [lost |-> {}, inc |-> [r \in Replica |-> 0], cut |-> {},
     hang |-> [r \in Replica |-> FALSE], power |-> TRUE,
     time |-> 0, skew |-> [r \in Replica |-> 0], synced |-> [r \in Replica |-> TRUE],
     pulses |-> FALSE, bin |-> [r \in Replica |-> OldRelease]]
\* The root prepare, vsr/message_header.zig Header.Prepare.root
InitCatalog ==
    Root :> [pv |-> -1, commit |-> 0, kind |-> "root", client |-> Nil, req |-> 0,
             rel |-> OldRelease, ts |-> 0]
InitClients ==
    [c \in Client |-> [st |-> "idle", view |-> 0, ses |-> 0, req |-> 0,
                       rel |-> OldRelease, got |-> [h |-> NoHeader, view |-> 0],
                       misled |-> FALSE]]
InitCommon ==
    /\ msgs = {} /\ cat = InitCatalog /\ cli = InitClients
    /\ env = InitEnvironment /\ hist = InitHistory

\* A new cluster: every replica has a formatted file and does not run yet.
InitFormatted ==
    /\ rep = [r \in Replica |-> EmptyMemory]
    /\ disk = [r \in Replica |-> FormattedDisk]
    /\ InitCommon

\* The state in which a new cluster begins to serve: replica 0 opened as the
\* former primary of view 0 and forced view 1 (replica.zig:890), all replicas
\* installed view 1 and made it durable, nothing is prepared.
Init ==
    /\ rep = [r \in Replica |->
                [EmptyMemory EXCEPT !.status = "normal", !.view = 1, !.logView = 1,
                                    !.hdr[0] = Root, !.red[0] = Root, !.inh[0] = Root,
                                    !.opened = TRUE]]
    /\ disk = [r \in Replica |->
                 [FormattedDisk EXCEPT !.sb.view = 1, !.sb.logView = 1]]
    /\ InitCommon

\* Steps of replica r that are not faults and need no operator
ReplicaStep(r) ==
    \/ PrepareAnonymous(r)
    \/ \E x \in msgs : \/ OnRequest(r, x) \/ OnCommit(r, x) \/ OnView(r, x)
                       \/ OnPrepareOk(r, x) \/ OnPing(r, x)
    \/ \E h \in DOMAIN cat : \/ OnPrepare(r, h) \/ ResendPrepareOk(r, h)
                             \/ WritePrepareDone(r, h) \/ RepairFromPipeline(r, h)
                             \/ \E p \in Replica : OnHeaders(r, p, h) \/ OnRepair(r, p, h)
    \/ \E k \in Sectors : WriteHeaderDone(r, k)
    \/ \E s \in Slots : ReadPrepareFails(r, s)
    \/ SuperblockDone(r)
    \/ CommitStart(r) \/ CommitExecute(r) \/ CommitCheckpointDurable(r) \/ CommitCompact(r)
    \/ CommitCheckpointData(r) \/ CommitIdle(r)
    \/ OnJournalRepairTimeout(r) \/ SendExitView(r) \/ OnExitViewQuorum(r)
    \/ \E v \in NewerViews(r) : JumpView(r, v)
    \/ ResendJoinView(r) \/ PrimaryStartView(r)
    \/ \E V \in DecidingVotes(r) : OnJoinViewQuorum(r, V)
    \/ \E p \in Replica : OnGetView(r, p)
    \/ SyncCancelDone(r) \/ OpenGrid(r) \/ BlocksWritten(r) \/ SyncTablesDone(r)
    \/ \E p \in Replica : \/ RepairReply(r, p)
                          \/ \E op \in disk[r].tmiss : RepairTable(r, p, op)
    \/ \E c \in Client : ReplyWriteDone(r, c) \/ ReadReplyFails(r, c)
    \/ RecoverFix(r)
    \/ SendCommit(r) \/ OnAbdicateTimeout(r)
    \/ OnPulseTimeout(r) \/ PulseStart(r) \/ PulseCommit(r)
    \/ \E p \in Replica : PulseOk(r, p)
    \/ Advertise(r) \/ PrepareUpgrade(r)

ClientStep(c) ==
    \/ ClientSend(c)
    \/ \E x \in msgs : ClientOnReply(c, x) \/ ClientOnEviction(c, x)
    \/ \E r \in Replica : ClientPing(c, r)

FaultStep ==
    \/ \E r \in Replica :
          \/ Crash(r) \/ Restart(r) \/ LoseDisk(r) \/ DiskHangs(r)
          \/ \E p \in Replica : Recover(r, p)
          \/ \E h \in rep[r].pw : LoseWrite(r, h)
          \/ \E k \in Sectors : LoseHeaderWrite(r, k)
          \/ \E s \in Slots : CorruptPrepare(r, s)
          \/ \E c \in Client : CorruptReply(r, c)
          \/ \E p \in Replica \cup {Nil} : p # r /\ CutLink(p, r)
          \/ ClockJump(r, 3) \/ ClockLost(r) \/ ClockSynced(r)
          \/ \E b \in {OldRelease, NewRelease} : InstallBinary(r, b)
    \/ PowerLoss \/ Tick \/ TransfersExpire \/ \E c \in Client : ClientUpgrade(c)

Next ==
    \/ /\ env.power
       /\ \/ \E r \in Replica : ReplicaStep(r)
          \/ \E c \in Client : ClientStep(c)
          \/ FaultStep
    \/ /\ ~env.power
       /\ PowerBack \/ \E r \in Replica : Crash(r)

Spec == Init /\ [][Next]_vars

(***************************************************************************)
(* Invariants (brief, section 5)                                           *)
(***************************************************************************)
\* Assertions of the code that have a property of their own
NamedChecks ==
    {"faulty_slot_sticky", "truncate_above_commit_max", "new_head_covers_commit_max",
     "forfeit_finds_primary", "wal_overwrite", "repair_moves_head", "reply_sync",
     "timestamp_bounded", "upgrade_quorum_current", "prepare_id_unique"}
\* All other assertions of the code that are checked in the handlers
CodeAssertionsHold == hist.failed \subseteq NamedChecks

\* The pair <<op, view>> identifies a prepare (abstraction of the checksum)
PrepareIdUnique == "prepare_id_unique" \notin hist.failed

ReplicaHasOp(r, h) ==
    \/ h[1] <= CkptOp(disk[r])
    \/ HeaderWithOp(rep[r], h[1]) = h

\* An op that a primary committed is in the log or checkpoint of every primary of
\* a later view, and at or below the head that a candidate has chosen.
CommittedOpSurvives ==
    \A e \in hist.committed, r \in Replica :
        /\ (IsPrimary(r) /\ rep[r].view > e[2]) => ReplicaHasOp(r, e[1])
        /\ (Candidate(rep[r], r) /\ rep[r].view > e[2]) => rep[r].op >= e[1][1]

NoDivergentCommit ==
    \A a, b \in hist.exec : a[1] = b[1] => a = b

\* Votes that exist: sent, or recorded by the would-be primary itself
JoinViews == {x \in msgs : x.t = "join_view"} \cup
             {rep[r].own : r \in {q \in Replica : rep[q].own # Nil}}

VoteNacksOp(j, h) ==
    \/ h[1] > j.op                                    \* implicit, line 11937
    \/ /\ VoteHas(j, h[1])
       /\ \/ VoteAt(j, h[1]).nack                     \* explicit, line 11967
          \/ IsValid(VoteAt(j, h[1]).h) /\ VoteAt(j, h[1]).h # h

\* Since its last recover, no replica nacks an op that it acknowledged in or after the
\* view that committed it.  Acknowledged before: may be truncated and come back (799-806).
NackSound ==
    \A j \in JoinViews :
        j.inc = env.inc[j.from] =>
            \A a \in hist.acked[j.from] :
                (a[2] < j.view /\ \E e \in hist.committed : e[1] = a[1] /\ e[2] <= a[2])
                    => ~VoteNacksOp(j, a[1])

FaultySlotSticky == "faulty_slot_sticky" \notin hist.failed

OneJoinViewPerView ==
    \A i, j \in JoinViews :
        (i.from = j.from /\ i.view = j.view) =>
            /\ i.op = j.op /\ i.logView = j.logView
            /\ [x \in DOMAIN i.hs |-> i.hs[x].h] = [x \in DOMAIN j.hs |-> j.hs[x].h]

SameLogViewAgree ==
    \A i, j \in JoinViews :
        i.logView = j.logView =>
            \A op \in 0..Min(i.op, j.op) :
                (VoteHas(i, op) /\ VoteHas(j, op) /\ IsValid(VoteAt(i, op).h)
                     /\ IsValid(VoteAt(j, op).h)) => VoteAt(i, op).h = VoteAt(j, op).h

\* join_view, view and prepare_ok are sent to others only from a durable view and
\* log_view (replica.zig:9379-9414).  Replicas that lost their file are exempt.
DurableViewGate ==
    \A x \in msgs :
        (x.t \in {"join_view", "view", "prepare_ok"}
             /\ x.from \notin env.lost /\ env.inc[x.from] = 0
             /\ ~(x.t = "prepare_ok" /\ x.from = Primary(x.view))) =>
            /\ disk[x.from].sb.view >= x.view
            /\ disk[x.from].sb.logView >= (IF x.t = "join_view" THEN x.logView ELSE x.view)

TruncateAboveCommitMax ==
    {"truncate_above_commit_max", "new_head_covers_commit_max"} \cap hist.failed = {}
ForfeitFindsPrimary == "forfeit_finds_primary" \notin hist.failed
WalOverwriteSafe == "wal_overwrite" \notin hist.failed
RepairNeverMovesHead == "repair_moves_head" \notin hist.failed

\* All parts of checkpoint c, or of a later one, are on the disk of p: its own
\* blocks, all tables and the latest reply of every session (a reply without a body
\* is in the session table).  A lost disk counts with what it had.
HoldsAllParts(p, c) ==
    LET d == disk[p] IN
    /\ CkptOp(d) >= c /\ d.blocksOk /\ d.tmiss = {}
    /\ \A x \in Client :
          (d.sb.sess[x].ses # 0 /\ HasBody(d.sb.sess[x].h))
              => d.reply[x][1] >= d.sb.sess[x].h[1]
CheckpointOps ==
    IF Checkpointing THEN {CkptOp(disk[r]) : r \in Replica} \ {0} ELSE {}
CheckpointContentDurable ==
    \A c \in CheckpointOps :
        (\E r \in Replica : Up(r) /\ CheckpointDurable(c, rep[r].commitMax)) =>
            Cardinality({p \in Replica : HoldsAllParts(p, c)}) >= QuorumReplication

\* Not in the brief's table; it answers the second question of MC-8, whether replaying a
\* log always makes up for missing checkpoint blocks.  A replica that is behind a durable
\* checkpoint may not become primary (replica.zig:2689), and outside of status normal it
\* commits nothing from its log (4709).  So once a running replica knows that c is
\* durable, some replica that is not lost has the blocks of c or of a later checkpoint, or
\* is a normal one that can still execute its log up to the trigger of c.
CanReplay(p, c) ==
    /\ rep[p].status = "normal" /\ rep[p].opened /\ rep[p].commitMax >= Trigger(c)
    /\ \A op \in (rep[p].commitMin + 1)..Trigger(c) : HeaderWithOp(rep[p], op) # NoHeader
DurableCheckpointObtainable ==
    \A c \in CheckpointOps :
        (\E r \in Replica : Up(r) /\ CheckpointDurable(c, rep[r].commitMax)) =>
            \E p \in Replica \ env.lost :
                \/ CkptOp(disk[p]) >= c /\ (disk[p].blocksOk \/ rep[p].blocksWr)
                \/ CanReplay(p, c)

\* While client c waits for the reply to an executed request, some replica that is
\* not lost has the reply, is writing it, or can still execute the prepare.
LatestReplyObtainable ==
    \A c \in Client, h \in hist.exec :
        (cli[c].st = "waiting" /\ cat[h].client = c /\ cat[h].req = cli[c].req) =>
            \E p \in Replica \ env.lost :
                \/ disk[p].reply[c] = h
                \/ \E i \in DOMAIN rep[p].replyWr[c] : rep[p].replyWr[c][i].h = h
                \/ /\ ~Compacted(disk[p], h[1])
                   /\ disk[p].prep[Slot(h[1])] = h \/ h \in rep[p].pipe

\* client_replies.zig:166-177: a slot with a write in flight is faulty exactly if
\* the write is not the latest reply.
ReplyWriteConsistent ==
    /\ "reply_sync" \notin hist.failed
    /\ \A r \in Replica, c \in Client :
          (rep[r].opened /\ rep[r].sess[c].ses # 0) => ReplySyncOk(rep[r], c)

EvictionSound == \A c \in Client : ~cli[c].misled

\* A client that holds a reply of view v can rely on every primary of v or later
ReplyViewCovers ==
    \A c \in Client, r \in Replica :
        (cli[c].got.h # NoHeader /\ IsPrimary(r) /\ rep[r].view >= cli[c].got.view)
            => ReplicaHasOp(r, cli[c].got.h)

\* No request is executed twice, and none is prepared by a primary that has
\* already committed the eviction of its session.
AtMostOnce ==
    /\ \A a, b \in {h \in hist.exec : cat[h].kind = "request" /\ cat[h].client # Nil} :
          (cat[a].client = cat[b].client /\ cat[a].req = cat[b].req) => a = b
    /\ \A h \in {x \in DOMAIN cat : cat[x].kind = "request"}, e \in hist.evicted :
          (cat[h].client = e[1] /\ h[1] > e[2]) => cat[h].commit < e[3]

PulseTimestampBounded == "timestamp_bounded" \notin hist.failed
UpgradeQuorumCurrent == "upgrade_quorum_current" \notin hist.failed

\* Structure of the state
MemoryConsistent ==
    \A r \in Replica :
        LET m == rep[r] IN
        /\ m.faulty \subseteq m.dirty
        /\ m.commitMin <= m.commitMax
        /\ Len(m.sbq) <= 2 /\ (Len(m.sbq) = 2 => m.sbq[1].k # m.sbq[2].k)
        /\ m.logView <= m.view
        /\ m.jvq => m.logView = m.view
        /\ m.status \in {"normal", "view_change"} =>
              /\ m.view >= disk[r].sb.view
              /\ m.commitMin >= CkptOp(disk[r]) \/ m.syncing # "idle"
              /\ HeaderWithOp(m, m.op) # NoHeader
        /\ m.status = "normal" => m.logView = m.view
        /\ IsPrimary(r) => m.commitMin = m.commitMax /\ m.syncing = "idle"
=============================================================================
