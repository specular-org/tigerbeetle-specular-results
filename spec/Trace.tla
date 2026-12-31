------------------------------- MODULE Trace -------------------------------
(***************************************************************************)
(* Trace validation of base.tla (Category A: one totally ordered trace).   *)
(*                                                                         *)
(* Every line of the trace is one event, and every event is one action of  *)
(* base.tla with the same name.  A wrapper matches the event, calls the    *)
(* unmodified base action with the logged arguments and compares the whole *)
(* state of the replica after the step with the logged snapshot.  Event    *)
(* names, fields, trigger points and the rule for the moment of the        *)
(* snapshot are defined in instrumentation-spec.md.                        *)
(*                                                                         *)
(* All asynchronous parts of base.tla are switched on in Trace.cfg.  Every *)
(* event has at most one successor state, so TraceMatched needs no search. *)
(*                                                                         *)
(* Usage: JSON=<file> tlc -config Trace.cfg Trace.tla                      *)
(***************************************************************************)
EXTENDS base, Json, IOUtils

(***************************************************************************)
(* The trace                                                               *)
(***************************************************************************)
JsonFile ==
    IF "JSON" \in DOMAIN IOEnv THEN IOEnv.JSON ELSE "../traces/trace.ndjson"
JsonLines == ndJsonDeserialize(JsonFile)
TraceLog == SelectSeq(JsonLines, LAMBDA x : "tag" \in DOMAIN x /\ x.tag = "trace")
ConfigLog == SelectSeq(JsonLines, LAMBDA x : "tag" \in DOMAIN x /\ x.tag = "config")
ASSUME TraceLog # <<>>

\* The first line of the trace has the tag "config" and names the constants of the
\* recorded cluster; the defaults are those of the test configuration (config.zig:235).
Config(key, default) ==
    IF ConfigLog # <<>> /\ key \in DOMAIN ConfigLog[1].config
    THEN ConfigLog[1].config[key] ELSE default
SetOf(q) == {q[i] : i \in DOMAIN q}
TraceReplicaCount == Config("replica_count", 3)
TraceClient == SetOf(Config("clients", <<"c1">>))
TraceSlotCount == Config("journal_slot_count", 32)
TraceSlotsPerSector == Config("headers_per_sector", 16)
TraceWriteIops == Config("journal_iops_write_max", 2)
TraceCompaction == Config("lsm_compaction_ops", 4)
TracePipeline == Config("pipeline_prepare_queue_max", 4)
TraceCacheCapacity == Config("pipeline_cache_capacity", 8)
TraceClientsMax == Config("clients_max", 7)
\* Releases are numbered in ascending order: 1 is the release of the formatted cluster,
\* 2 the one that is installed during the trace, if there is one.
TraceNewRelease == Config("releases", 1)

VARIABLE l                  \* the next line of TraceLog
traceVars == <<vars, l>>

logline == TraceLog[l]
ev == logline.event
IsEvent(name) == l <= Len(TraceLog) /\ ev.name = name
IsNodeEvent(name, r) == IsEvent(name) /\ ev.nid = r
IsMsgEvent(name, from, to) == IsNodeEvent(name, to) /\ ev.msg.from = from
IsClientEvent(name, c) == IsEvent(name) /\ ev.client = c

(***************************************************************************)
(* Replacements for operators of base.tla (see Trace.cfg).  base.tla joins *)
(* a request, its answer and the arrival of the answer in one step.  In a  *)
(* trace the arrival is the event.  The request and the answer lie in the  *)
(* past, and their senders may have stopped or moved on since.  So only    *)
(* the conditions that the code checks on arrival remain.                  *)
(***************************************************************************)
\* The superblock of a replica in P had this value after an earlier event
Earlier(P, key, value) ==
    \E i \in 1..(l - 1) :
        LET e == TraceLog[i].event IN
        /\ "nid" \in DOMAIN e /\ e.nid \in P
        /\ "superblock" \in DOMAIN e.state /\ e.state.superblock[key] = value

\* OpensAtOnce: state_machine_open_callback (replica.zig:1019) is an event of its own
TraceOpensAtOnce(d) == FALSE
\* Requested: ignore_repair_message (6160), on_repair (2459-2487)
TraceRequested(m, d) == RepairsAllowed(m)
\* SendsHeader, SendsPrepare, SendsBlocks, SendsTable: one other replica stands for the sender
TraceSends(p, r) == p = (r + 1) % ReplicaCount
TraceSendsItem(p, r, item) == TraceSends(p, r)
\* PingViews: a ping has carried this view
TracePingViews(r) ==
    IF IsEvent("JumpView") /\ Earlier(Replica \ {r}, "view", ev.msg.view)
    THEN {ev.msg.view} ELSE {}
\* NeedsView: the primary answers every get_view of its view (3022)
TraceNeedsView(r, view) == TRUE
\* CachesRefused, OwnVoteAtOnce and AcksUnawaited: details that model checking leaves out
TraceDetail == TRUE
\* The clock is an input of the primary.  The event of a new prepare has its reading and the number
\* of events in the batch, which the state machine adds (7415); base.tla knows no batches.  In
\* on_pulse_timeout the reading has been put into prepare_timestamp before (3982).  Timestamps are
\* encoded as 1000 per millisecond plus the nanoseconds that the code has added.
ClockInput(m, least) ==
    IF l <= Len(TraceLog) /\ "msg" \in DOMAIN ev /\ "prepare" \in DOMAIN ev.msg
    THEN Max(least, ev.msg.prepare.clock) + ev.msg.prepare.batch ELSE 0
TraceSyncClock(r) == ClockInput(rep[r], rep[r].pts + 1)
\* If the pulse is dropped, the event has the reading only.
TraceRawClock(r) ==
    IF IsEvent("PulseDropped") THEN ev.msg.clock ELSE ClockInput(rep[r], rep[r].pts)
\* RepairStuck decides in on_view whether a replica starts a state sync (2882).  The event tells the
\* two inputs that the state does not have: whether the log repair advances (8531-8532), and whether
\* a read is waiting for a block (8543).
TraceRepairAdvances == IsEvent("OnView") /\ ev.msg.repair_advanced
TraceReadWaits == IsEvent("OnView") /\ ev.msg.grid_waits

(***************************************************************************)
(* Decoding.  A prepare is written as [op, view], a reserved header as     *)
(* [slot, -1], a damaged one as [slot, -2], "none" as [].                  *)
(***************************************************************************)
Pair(p) == HeaderOf(p[1], p[2])
PairSeq(q) == [i \in DOMAIN q |-> Pair(q[i])]
PairSet(q) == {Pair(q[i]) : i \in DOMAIN q}
\* HasBody: the snapshot tells it for the latest reply of every client.  (Used only in steps of
\* replicas.)
TraceHasBody(h) ==
    \A x \in SetOf(ev.state.client_sessions) :
        "body" \in DOMAIN x /\ Pair(x.header) = h => x.body
PerSlot(q) == [s \in Slots |-> Pair(q[s + 1])]
MsgHeader == HeaderOf(ev.msg.op, ev.msg.view)
\* The event names a prepare that some primary has prepared
Prepared == MsgHeader \in DOMAIN cat

(***************************************************************************)
(* Messages.  An event has the messages that were handed to the network    *)
(* from its trigger point to the next one, and two kinds that a replica    *)
(* sends only to itself: the prepare_ok of a primary, and the exit_view    *)
(* for a view that is not durable yet.  (Requests of repairs and their     *)
(* answers are left out, see "Requested".)  Every one of them must be a    *)
(* message of the model after the step, and the step may add no message    *)
(* that the code has not sent.                                             *)
(***************************************************************************)
\* The votes with their headers and both bitsets (replica.zig:8871-8919)
VoteMatches(j, x) ==
    /\ j.from = x.from /\ j.op = x.op /\ j.logView = x.log_view
    /\ j.ckpt = x.checkpoint_op /\ j.cm = x.commit_min
    /\ [i \in DOMAIN j.hs |-> j.hs[i].h] = PairSeq(x.headers)
    /\ [i \in DOMAIN j.hs |-> j.hs[i].nack] = x.nack
    /\ [i \in DOMAIN j.hs |-> j.hs[i].present] = x.present
\* The nonce is a random number and compared in SentView
ViewMessageMatches(v, x) ==
    /\ v.t = "view" /\ v.from = x.from /\ v.view = x.view /\ v.op = x.op
    /\ v.cmax = x.commit_max /\ v.ckpt = Pair(x.checkpoint) /\ v.rel = x.release
    /\ v.hs = PairSeq(x.headers)
SentMatches(x) ==
    CASE x.command = "prepare" ->
            \* The root prepare is only sent as the answer to a request
            \/ HeaderOf(x.op, x.view) = Root
            \/ [t |-> "prepare", h |-> HeaderOf(x.op, x.view)] \in msgs'
      [] x.command = "prepare_ok" ->
            [t |-> "prepare_ok", from |-> x.from, view |-> x.view, h |-> Pair(x.prepare)] \in msgs'
      [] x.command = "commit" ->
            [t |-> "commit", from |-> x.from, view |-> x.view, commit |-> x.commit] \in msgs'
      \* "own_exit_view": the vote only counts for the replica itself, its view is not durable
      [] x.command \in {"exit_view", "own_exit_view"} ->
            [t |-> x.command, from |-> x.from, view |-> x.view] \in msgs'
      [] x.command = "join_view" ->
            \E j \in msgs' : j.t = "join_view" /\ j.view = x.view /\ VoteMatches(j, x.vote)
      [] x.command = "view" ->
            \E v \in msgs' : v.t = "view" /\ ViewMessageMatches(v, x.message)
      [] x.command = "ping" ->
            [t |-> "ping", from |-> x.from, view |-> x.view, ckpt |-> x.checkpoint_op,
             bin |-> x.release] \in msgs'
      \* The replica may have replaced the view of the prepare by its durable log_view (9042)
      [] x.command = "reply" ->
            \E view \in 0..x.view :
                LET h == HeaderOf(x.op, view) IN
                /\ [t |-> "reply", client |-> x.client, h |-> h, view |-> x.view] \in msgs'
                /\ cat'[h].req = x.request
      [] x.command = "eviction" ->
            [t |-> "eviction", client |-> x.client, view |-> x.view, reason |-> x.reason] \in msgs'
      [] OTHER -> FALSE
\* The message m of the model is x
IsSent(m, x) ==
    /\ m.t = x.command
    /\ CASE m.t = "prepare" -> m.h = HeaderOf(x.op, x.view)
         [] m.t = "prepare_ok" -> m.from = x.from /\ m.view = x.view /\ m.h = Pair(x.prepare)
         [] m.t = "commit" -> m.from = x.from /\ m.view = x.view /\ m.commit = x.commit
         [] m.t \in {"exit_view", "own_exit_view"} -> m.from = x.from /\ m.view = x.view
         [] m.t = "join_view" -> m.view = x.view /\ VoteMatches(m, x.vote)
         [] m.t = "view" -> ViewMessageMatches(m, x.message)
         [] m.t = "ping" -> /\ m.from = x.from /\ m.view = x.view
                            /\ m.ckpt = x.checkpoint_op /\ m.bin = x.release
         [] m.t = "reply" -> /\ m.client = x.client /\ m.view = x.view /\ m.h[1] = x.op
                             /\ cat'[m.h].req = x.request
         [] m.t = "eviction" -> m.client = x.client /\ m.view = x.view /\ m.reason = x.reason
         [] OTHER -> FALSE
\* Messages that base.tla adds where the code sends none, or sends them later
AddedByModel(m) ==
    \* TraceClientSend compares it
    \/ m.t = "request"
    \* Execute joins two things to an execution: the next heartbeat with the new commit_max, in
    \* the code an event of its own (SendCommit), and the reply of every backup, while the code
    \* chooses one backup (5390)
    \/ /\ ev.name = "CommitExecute"
       /\ m.t = "commit" \/ (m.t = "reply" /\ ~IsPrimary(ev.nid))
    \* Restart only changes the nonce of older messages
    \/ ev.name = "Restart" /\ m.t = "view" /\ [m EXCEPT !.nonce = ev.nid] \in msgs
SentIn(i) == IF "sent" \in DOMAIN TraceLog[i].event THEN SetOf(TraceLog[i].event.sent) ELSE {}
\* A new primary acknowledges the prepares of its pipeline to itself one after the other and handles
\* each of these messages at once (send_prepare_oks_after_view_change).  So the first one is in
\* PrimaryStartView, and the others are in the OnPrepareOk that follow without a gap.
SentNext(m) ==
    /\ ev.name = "PrimaryStartView" /\ m.t = "prepare_ok"
    /\ \E n \in 1..Min(Pipeline, Len(TraceLog) - l) :
          /\ \A i \in (l + 1)..(l + n) : LET e == TraceLog[i].event IN
                e.name = "OnPrepareOk" /\ e.nid = ev.nid /\ e.msg.from = ev.nid
          /\ \E x \in SentIn(l + n) : IsSent(m, x)
MessagesMatch ==
    /\ \A x \in SentIn(l) : SentMatches(x)
    /\ msgs' # msgs => \A m \in msgs' \ msgs :
                          AddedByModel(m) \/ SentNext(m) \/ \E x \in SentIn(l) : IsSent(m, x)
\* The event is explained
Consume == MessagesMatch /\ l' = l + 1

(***************************************************************************)
(* Comparison of the state after the step with the snapshot                *)
(*                                                                         *)
(* "partial" means: the snapshot was taken while the handler of the event  *)
(* was still running, because another event began inside of it.  The model  *)
(* has done two things then that repair() does at the end of the handler:  *)
(* it has removed dirty slots (replica.zig:8317, NotRemovedYet), and a new *)
(* primary has made its log durable (7793-7798, ViewUpdateMatches).  Only  *)
(* these values may still be the same as in the last snapshot.  Everything *)
(* else is compared, and the next event of the same handler compares them. *)
(***************************************************************************)
LastSnapshot(r) ==
    LET e == {i \in 1..(l - 1) : LET x == TraceLog[i].event IN
                                 "nid" \in DOMAIN x /\ x.nid = r /\ "headers" \in DOMAIN x.state}
    IN  TraceLog[MaxOf(e)].event.state
NotRemovedYet(m, d, st) ==
    LET lo == Slot(OpRepairMin(m, d))
        hi == Slot(m.op)
        more == {s \in SetOf(st.dirty) \ m.dirty : ~InSlotRange(s, lo, hi)}
        last == LastSnapshot(ev.nid)
    IN  IF ~st.partial \/ m.status = "recovering" \/ lo = hi \/ more = {} THEN {}
        ELSE {s \in more : /\ s \in SetOf(last.dirty)
                           /\ (s \in SetOf(last.faulty)) = (s \in SetOf(st.faulty))
                           /\ last.headers[s + 1] = st.headers[s + 1]
                           /\ last.headers_redundant[s + 1] = st.headers_redundant[s + 1]}
\* journal.zig: headers, headers_redundant, dirty, faulty, prepare_inhabited (0 = no,
\* 1 = yes with the checksum of headers[slot], 2 = yes with another checksum)
JournalMatches(m, d, st) ==
    LET late == NotRemovedYet(m, d, st)
        \* recover_fix() clears the dirty bits when it starts to write a sector, the
        \* model when the sector is written (journal.zig:1636)
        fixing == IF m.fix = {} THEN {}
                  ELSE {s \in SectorSlots(MinOf(m.fix)) : s \notin m.faulty}
    IN  /\ \A s \in Slots \ late : /\ m.hdr[s] = Pair(st.headers[s + 1])
                                   /\ m.red[s] = Pair(st.headers_redundant[s + 1])
        /\ (m.dirty \ fixing) \ late = SetOf(st.dirty) \ late
        /\ m.faulty \ late = SetOf(st.faulty) \ late
        /\ \A s \in Slots :
              LET i == m.inh[s] IN
              CASE st.inhabited[s + 1] = 0 -> IsReserved(i)
                [] st.inhabited[s + 1] = 1 -> IsValid(i) /\ i = Pair(st.headers[s + 1])
                [] st.inhabited[s + 1] = 2 -> IsValid(i) /\ i # Pair(st.headers[s + 1])
WalWritesMatch(m, st) ==
    /\ m.pw = PairSet(st.prepare_writes)
    /\ UNION {{m.hq[k][i].h : i \in DOMAIN m.hq[k]} : k \in Sectors} = PairSet(st.header_writes)

\* The commit stages of the code (replica.zig:97-117).  "start" is also the stage in which
\* the loop is entered; the model stays "idle" until the prepare has been found.
\* commit_dispatch() (4401) sets a stage before it calls the function of that stage, so three
\* stages of the code cover more than one state of the model:
\*   execute                before and after execute_op() has raised commit_min
\*   checkpoint_durable     before the checkpoint is marked as durable (5000), and until the
\*                          free set has been updated (4978)
\*   checkpoint_superblock  before the write is issued (5164), while it runs, and while its
\*                          callback runs (5292-5329), when the new checkpoint is in place
StageMatches(m, st) ==
    LET p == st.commit_prepare
        stage == st.commit_stage
        ckpt == st.superblock.checkpoint[1]
        executed == p # <<>> /\ st.commit_min >= p[1]
        writing == \E w \in SetOf(st.superblock_writes) : w.kind = "ckpt"
        installed == ckpt # 0 /\ Trigger(ckpt) = st.commit_min
    IN  IF p = <<>>
        THEN CASE stage = "idle" -> m.cs = "idle"
               [] stage \in {"start", "check_prepare"} -> m.cs \in {"idle", "start"}
               [] OTHER -> FALSE
        ELSE IF stage = "checkpoint_superblock" /\ ~writing /\ installed
        THEN m.cs = "start" /\ m.cop = NoHeader
        ELSE /\ m.cop = Pair(p)
             /\ CASE stage \in {"check_prepare", "prefetch", "stall", "reply_setup"} ->
                        m.cs = "prefetch"
                  [] stage = "execute" ->
                        m.cs \in (IF executed THEN {"durable", "compact"} ELSE {"prefetch"})
                  [] stage = "checkpoint_durable" -> m.cs \in {"durable", "compact"}
                  [] stage = "compact" -> m.cs = "compact"
                  [] stage = "checkpoint_data" -> m.cs = "ckpt_data"
                  [] stage = "checkpoint_superblock" ->
                        m.cs = (IF writing THEN "ckpt_sb" ELSE "ckpt_data")
                  [] OTHER -> FALSE

ViewChangeMatches(m, st) ==
    /\ m.jvq = st.join_view_quorum
    /\ IF st.own_join_view = <<>> THEN m.own = Nil
       ELSE m.own # Nil /\ m.own.view = m.view /\ VoteMatches(m.own, st.own_join_view)
PipelineMatches(m, st) ==
    /\ m.pipe = PairSet(st.pipeline)
    /\ m.oks = {[from |-> a[1], h |-> HeaderOf(a[2], a[3])] : a \in SetOf(st.acks)}
    /\ m.abdicating = st.primary_abdicating
    /\ m.abdTimer = st.primary_abdicate_ticking

\* client_sessions.zig and client_replies.zig.  The sessions are loaded (replica.zig:968) some
\* steps before the state machine has opened (1019); base.tla has them from the latter on.  In
\* between there is either nothing or what OpenGrid will bring.
SessionOf(st, c) ==
    LET e == {x \in SetOf(st.client_sessions) : x.client = c}
    IN  IF e = {} THEN NoEntry
        ELSE LET x == CHOOSE y \in e : TRUE
             IN  [ses |-> x.session, h |-> Pair(x.header), slot |-> x.slot]
WritesOf(st, c) ==
    LET q == SelectSeq(st.reply_writes, LAMBDA x : x.client = c)
    IN  [i \in DOMAIN q |-> [h |-> Pair(q[i].header), trig |-> q[i].trigger]]
SessionsMatch(m, st) ==
    /\ \A c \in Client : m.sess[c] = SessionOf(st, c)
    /\ m.replyFaulty = SetOf(st.replies_faulty)
ClientsMatch(m, d, st) ==
    /\ \A c \in Client : m.replyWr[c] = WritesOf(st, c)
    /\ \/ SessionsMatch(m, st)
       \/ ~m.opened /\ SessionsMatch(OpenState([m |-> m, d |-> d]).m, st)
SyncMatches(m, st) ==
    /\ m.opened = st.state_machine_opened
    /\ st.sync_view # <<>> => m.syncMsg # Nil /\ ViewMessageMatches(m.syncMsg, st.sync_view)
    /\ m.syncing = IF st.syncing \in {"canceling_commit", "canceling_grid"}
                   THEN "canceling" ELSE st.syncing
    /\ IF st.sync_checkpoint = <<>> THEN m.syncMsg = Nil
       ELSE m.syncMsg # Nil /\ m.syncMsg.ckpt = Pair(st.sync_checkpoint)
    /\ m.tables = st.sync_tables
UpgradeMatches(m, st) ==
    /\ m.rel = st.release /\ m.upgrade = st.upgrade_release
    /\ NewRelease > OldRelease =>
          \A p \in Replica :
             LET t == {x \in SetOf(st.upgrade_targets) : x.replica = p}
             IN  IF m.targets[p] = Nil THEN t = {}
                 ELSE \E x \in t : /\ m.targets[p].ckpt = x.checkpoint
                                   /\ m.targets[p].view = x.view
                                   \* on_ping() keeps only releases above its own
                                   /\ Max(m.targets[p].bin, m.rel) = x.release

\* superblock.working and the queue of superblock writes
SuperblockMatches(d, sb) ==
    /\ d.sb.view = sb.view /\ d.sb.logView = sb.log_view /\ d.sb.cmax = sb.commit_max
    /\ d.sb.vh = PairSeq(sb.headers) /\ d.sb.ckpt = Pair(sb.checkpoint)
    /\ d.sb.smin = sb.sync_op_min /\ d.sb.smax = sb.sync_op_max /\ d.sb.rel = sb.release
SuperblockWritesMatch(m, st) ==
    LET q == st.superblock_writes IN
    /\ Len(m.sbq) = Len(q)
    /\ \A i \in DOMAIN q :
          m.sbq[i].k = q[i].kind /\ SuperblockMatches([sb |-> m.sbq[i].st], q[i])
\* repair() enters the commit loop (7751) before a new primary replaces view_headers and queues the
\* superblock write for its log_view (7793-7798).  If the loop begins with an event of its own, the
\* snapshot has been taken in between.
ViewUpdateMatches(m, st) ==
    LET last == LastSnapshot(ev.nid) IN
    \/ /\ m.vh.cmd = st.view_headers.command /\ m.vh.hs = PairSeq(st.view_headers.headers)
       /\ SuperblockWritesMatch(m, st)
    \/ /\ st.partial /\ Candidate(m, ev.nid) /\ "view_headers" \in DOMAIN last
       /\ st.view_headers = last.view_headers /\ st.superblock_writes = last.superblock_writes

\* What a read of the data file returns: both rings of the log, the replies, and the blocks of the
\* checkpoint with the client sessions in them.  slot is the slot of client c, or 0 for all slots:
\* the reply may be there although the replica knows no session of c (yet).
StoredReply(x, c, slot) ==
    LET e == {y \in SetOf(x.replies) : y.client = c /\ slot \in {0, y.slot}}
    IN  IF e = {} THEN NoHeader
        ELSE Pair((CHOOSE y \in e : \A z \in e : z.header[1] <= y.header[1]).header)
StoredSession(x, c) ==
    LET e == {y \in SetOf(x.checkpoint_sessions) : y.client = c}
    IN  IF e = {} THEN NoEntry
        ELSE LET y == CHOOSE z \in e : TRUE
             IN  [ses |-> y.session, h |-> Pair(y.header), slot |-> y.slot]
\* base.tla has one reply per client and no slots on the disk, so it keeps the last reply of a
\* session that was evicted.  In the code, the client that gets the slot overwrites it.  The evicted
\* client may have registered again since then: its new session has another slot, and there is no
\* reply of it in there until the first one of the new session is written.
RepliesMatch(d, x, sess) ==
    \A c \in Client :
        LET stored == StoredReply(x, c, sess[c].slot) IN
        \/ d.reply[c] = stored
        \/ /\ stored = NoHeader /\ StoredReply(x, c, 0) \in {NoHeader, d.reply[c]}
           /\ \E e \in hist'.evicted :
                 /\ e[1] = c /\ d.reply[c][1] \in e[2]..(e[3] - 1)
                 /\ sess[c].ses = 0 \/ sess[c].ses > e[3]
DiskMatches(d, x, sess) ==
    /\ d.hdrs = PerSlot(x.headers) /\ d.prep = PerSlot(x.prepares)
    /\ RepliesMatch(d, x, sess)
    /\ d.blocksOk /\ x.checkpoint_blocks =>
          \A c \in Client : d.sb.sess[c] = StoredSession(x, c)
\* The blocks of a synced checkpoint arrive while the state machine is being opened, and each is
\* written after it has been used (3499, 3538).  base.tla has one step for all of them,
\* BlocksWritten, which is possible from OpenGrid on.  If the last one was written before, this step
\* follows directly after OpenGrid, see BlocksDue.
BlocksMatch(m, d, x) ==
    /\ d.blocksOk => x.checkpoint_blocks
    /\ m.opened /\ m.syncing = "idle" /\ x.checkpoint_blocks =>
          d.blocksOk \/ (ev.name = "OpenGrid" /\ m.blocksWr)
\* The tables that a state sync has to bring.  base.tla counts the ops that have created them, the
\* code the tables: a table has the op in its snapshot_min (10826), and several ops share one table.
\* What both know is whether something is still missing, in the range of the superblock and in the
\* range that the replica repairs now (after a second sync it completes the range of the first one
\* before, 10880-10891).  The manifest names the tables, so there is a number only if it is in the
\* memory.
MissingOps(d) == d.tmiss \cap (d.sb.smin..d.sb.smax)
MissingNow(m, d) == IF m.tables = <<>> THEN {} ELSE d.tmiss \cap (m.tables[1]..m.tables[2])
TablesMatch(m, d, st) ==
    LET Agree(missing, ops) ==
            IF missing > 0 THEN ops # {} ELSE ops = {} \/ ev.name = "OpenGrid"  \* see TablesDue
    IN  m.opened /\ m.syncing = "idle" =>
            /\ Agree(st.disk.tables_missing, MissingOps(d))
            /\ m.tables # <<>> => Agree(st.sync_tables_missing, MissingNow(m, d))
\* The ops of the ranges in which no table is missing any more, according to the snapshot
Completed(m, d, st) ==
    (IF st.disk.tables_missing = 0 THEN MissingOps(d) ELSE {})
        \cup (IF m.tables # <<>> /\ st.sync_tables_missing = 0 THEN MissingNow(m, d) ELSE {})

StateMatches(m, d, st) ==
    /\ m.status = st.status
    /\ SuperblockMatches(d, st.superblock)
    /\ DiskMatches(d, st.disk, m.sess) /\ BlocksMatch(m, d, st.disk)
    /\ m.status # "down" =>
          /\ m.view = st.view /\ m.logView = st.log_view
          /\ JournalMatches(m, d, st)
    \* recovering: Replica.open() has not computed the rest yet (replica.zig:767-912)
    /\ m.status \notin {"down", "recovering"} =>
          /\ m.op = st.op /\ m.commitMin = st.commit_min /\ m.commitMax = st.commit_max
          /\ WalWritesMatch(m, st)
          /\ StageMatches(m, st)
          /\ ViewChangeMatches(m, st)
          /\ PipelineMatches(m, st)
          /\ m.pts = st.prepare_timestamp
          /\ TablesMatch(m, d, st)
          /\ ClientsMatch(m, d, st)
          /\ SyncMatches(m, st)
          /\ UpgradeMatches(m, st)
          /\ ViewUpdateMatches(m, st)
\* clock.zig: whether the replica has a time that a quorum of the clocks agrees on
ClockMatches(r, st) ==
    st.status \notin {"down", "recovering"} => env'.synced[r] = st.clock_synchronized
ValidatePostState(r) == StateMatches(rep'[r], disk'[r], ev.state) /\ ClockMatches(r, ev.state)

\* client.zig: view, session, request_number - 1, request_inflight, evicted
ValidateClient(c) ==
    LET k == cli'[c]
        st == ev.state
    IN  /\ k.view = st.view /\ k.ses = st.session /\ k.req = st.request
        /\ k.st = st.status

Done(r) == ValidatePostState(r) /\ Consume
\* The code repeats a message or a check that changes nothing.  Only allowed where the base
\* action has no effect either.
Nothing(r, enabled) == ~enabled /\ UNCHANGED vars /\ Done(r)

(***************************************************************************)
(* Requests and prepares                                                   *)
(***************************************************************************)
\* The header of the prepare that the step has created, with its parent and commit number
NewPrepare(r, p) ==
    LET h == HeaderOf(p.op, p.view) IN
    /\ h[1] = rep[r].op + 1 /\ HasHeader(rep'[r], h)
    /\ cat'[h].pv = p.parent_view /\ cat'[h].commit = p.commit /\ cat'[h].ts = p.timestamp
\* The callback that repeats a reply after reading it (replica.zig:6733) knows the header of the
\* reply only.  A client numbers its requests, so its name and the number are enough.
SentRequest(q) ==
    LET x == ev.msg IN
    /\ q.t = "request" /\ q.client = x.client /\ q.req = x.request
    /\ x.outcome # "repeat" => /\ q.ses = x.session /\ q.view = x.view
                               /\ q.kind = x.operation /\ q.rel = x.release
TraceOnRequest(r) ==
    /\ IsNodeEvent("OnRequest", r)
    /\ \/ /\ \E q \in {x \in msgs : SentRequest(x)} : OnRequest(r, q)
          /\ CASE ev.msg.outcome = "prepare" -> NewPrepare(r, ev.msg.prepare)
               [] ev.msg.outcome = "no_clock" -> ~env.synced[r]
               [] ev.msg.outcome = "evict" ->
                    [t |-> "eviction", client |-> ev.msg.client, view |-> disk[r].sb.logView,
                     reason |-> ev.msg.reason] \in msgs'
               [] ev.msg.outcome = "repeat" ->
                    ReplyMessage(disk[r], rep[r].sess[ev.msg.client].h) \in msgs'
               [] OTHER -> FALSE
          /\ Done(r)
       \/ \* dropped without a clock while the abdication timer is already running
          /\ ev.msg.outcome = "no_clock" /\ ~env.synced[r] /\ rep[r].abdTimer
          /\ UNCHANGED vars /\ Done(r)
TraceOnPulseTimeout(r) ==
    /\ IsNodeEvent("OnPulseTimeout", r)
    /\ OnPulseTimeout(r) /\ NewPrepare(r, ev.msg.prepare) /\ Done(r)
\* While a new view is being made durable, on_pulse_timeout raises prepare_timestamp to the raw
\* clock (3982) but prepares no pulse (3983)
TracePulseDropped(r) ==
    /\ IsNodeEvent("PulseDropped", r)
    /\ IsPrimary(r) /\ ViewUpdating(rep[r])
    /\ \/ OnPulseTimeout(r) /\ Done(r)
       \/ Nothing(r, ENABLED OnPulseTimeout(r))
TracePrepareUpgrade(r) ==
    /\ IsNodeEvent("PrepareUpgrade", r)
    /\ ev.msg.prepare.clock = 0 /\ ev.msg.prepare.batch = 0     \* replica.zig:1969
    /\ PrepareUpgrade(r) /\ NewPrepare(r, ev.msg.prepare) /\ Done(r)

TraceOnPrepare(r) ==
    /\ IsNodeEvent("OnPrepare", r) /\ Prepared
    /\ cat[MsgHeader].pv = ev.msg.parent_view /\ cat[MsgHeader].commit = ev.msg.commit
    /\ cat[MsgHeader].ts = ev.msg.timestamp
    /\ OnPrepare(r, MsgHeader) /\ Done(r)
TraceOnPrepareOk(r) ==
    \E p \in Replica :
        /\ IsMsgEvent("OnPrepareOk", p, r)
        /\ OnPrepareOk(r, [t |-> "prepare_ok", from |-> p, view |-> rep[r].view,
                           h |-> MsgHeader])
        /\ Done(r)
TraceResendPrepareOk(r) ==
    /\ IsNodeEvent("ResendPrepareOk", r) /\ Prepared
    /\ \/ ResendPrepareOk(r, MsgHeader) /\ Done(r)
       \/ Nothing(r, ENABLED ResendPrepareOk(r, MsgHeader))
TraceOnCommit(r) ==
    \E p \in Replica :
        /\ IsMsgEvent("OnCommit", p, r)
        /\ OnCommit(r, [t |-> "commit", from |-> p, view |-> ev.msg.view,
                        commit |-> ev.msg.commit])
        /\ Done(r)
TraceSendCommit(r) ==
    /\ IsNodeEvent("SendCommit", r) /\ ev.msg.commit = rep[r].commitMax
    /\ \/ SendCommit(r) /\ Done(r)
       \/ IsPrimary(r) /\ Nothing(r, ENABLED SendCommit(r))
TraceOnAbdicateTimeout(r) ==
    /\ IsNodeEvent("OnAbdicateTimeout", r)
    /\ \/ OnAbdicateTimeout(r) /\ Done(r)
       \/ rep[r].abdicating /\ Nothing(r, ENABLED OnAbdicateTimeout(r))

\* clock.zig: the first agreement of the clocks (498), and its end after epoch_max without another
\* one (387)
TraceClockSynced(r) == IsNodeEvent("ClockSynced", r) /\ ClockSynced(r) /\ Done(r)
TraceClockLost(r) == IsNodeEvent("ClockLost", r) /\ ClockLost(r) /\ Done(r)

(***************************************************************************)
(* Disk                                                                    *)
(***************************************************************************)
\* "lost" comes from the storage: it has acknowledged the write and dropped its data.  The journal
\* cannot know it.
TraceWritePrepareDone(r) ==
    /\ IsNodeEvent("WritePrepareDone", r)
    /\ IF ev.msg.lost THEN LoseWrite(r, MsgHeader) ELSE WritePrepareDone(r, MsgHeader)
    /\ Done(r)
TraceWriteHeaderDone(r) ==
    LET k == SectorOf(Slot(ev.msg.op)) IN
    /\ IsNodeEvent("WriteHeaderDone", r)
    /\ rep[r].hq[k] # <<>> /\ rep[r].hq[k][1].h = MsgHeader
    /\ WriteHeaderDone(r, k) /\ Done(r)
\* The storage damages a sector (TestReplicas.corrupt in replica_test.zig).  The code notices it
\* when it reads.  The base actions CorruptPrepare and CorruptReply also demand an intact copy
\* elsewhere, which is an assumption for model checking and not a fact about a trace.
TraceCorruptPrepare(r) ==
    IsNodeEvent("CorruptPrepare", r) /\ DamagePrepare(r, ev.msg.slot) /\ Done(r)
\* The snapshot shows whose reply was in the slot
TraceCorruptReply(r) ==
    /\ IsNodeEvent("CorruptReply", r)
    /\ \E c \in Client : rep[r].sess[c].slot \in {0, ev.msg.slot} /\ DamageReply(r, c)
    /\ Done(r)
TraceReadPrepareFails(r) ==
    /\ IsNodeEvent("ReadPrepareFails", r) /\ rep[r].hdr[Slot(ev.msg.op)] = MsgHeader
    /\ ReadPrepareFails(r, Slot(ev.msg.op)) /\ Done(r)
TraceSuperblockDone(r) ==
    /\ IsNodeEvent("SuperblockDone", r)
    /\ rep[r].sbq # <<>> /\ rep[r].sbq[1].k = ev.msg.kind
    /\ SuperblockDone(r) /\ Done(r)

(***************************************************************************)
(* Commit                                                                  *)
(***************************************************************************)
TraceCommitStart(r) ==
    /\ IsNodeEvent("CommitStart", r)
    /\ CommitStart(r) /\ rep'[r].cop = MsgHeader /\ Done(r)
TraceCommitExecute(r) ==
    /\ IsNodeEvent("CommitExecute", r) /\ rep[r].cop = MsgHeader
    /\ CommitExecute(r) /\ Done(r)
TraceCommitCheckpointDurable(r) ==
    IsNodeEvent("CommitCheckpointDurable", r) /\ CommitCheckpointDurable(r) /\ Done(r)
TraceCommitCompact(r) ==
    IsNodeEvent("CommitCompact", r) /\ CommitCompact(r) /\ Done(r)
TraceCommitCheckpointData(r) ==
    IsNodeEvent("CommitCheckpointData", r) /\ CommitCheckpointData(r) /\ Done(r)
TraceCommitIdle(r) ==
    /\ IsNodeEvent("CommitIdle", r)
    /\ \/ CommitIdle(r) /\ Done(r)
       \/ \* the loop was entered and found nothing to commit
          rep[r].cs = "idle" /\ Nothing(r, ENABLED CommitStart(r))

(***************************************************************************)
(* Repair                                                                  *)
(***************************************************************************)
\* The sender is not compared; "Prepared" makes sure that the header is a real one.
\* A prepare whose header is refused only passes through the cache (CachesRefused).
TraceOnHeaders(r) ==
    /\ IsNodeEvent("OnHeaders", r) /\ Prepared
    /\ \E p \in Replica : OnHeaders(r, p, MsgHeader)
    /\ Done(r)
TraceOnRepair(r) ==
    /\ IsNodeEvent("OnRepair", r) /\ Prepared
    /\ \E p \in Replica : OnRepair(r, p, MsgHeader)
    /\ Done(r)
TraceRepairFromPipeline(r) ==
    IsNodeEvent("RepairFromPipeline", r) /\ RepairFromPipeline(r, MsgHeader) /\ Done(r)
TraceOnJournalRepairTimeout(r) ==
    /\ IsNodeEvent("OnJournalRepairTimeout", r)
    /\ \/ OnJournalRepairTimeout(r) /\ Done(r)
       \/ Nothing(r, ENABLED OnJournalRepairTimeout(r))

(***************************************************************************)
(* View change                                                             *)
(***************************************************************************)
TraceSendExitView(r) ==
    /\ IsNodeEvent("SendExitView", r) /\ ev.msg.view = rep[r].view
    /\ \/ SendExitView(r) /\ Done(r)
       \/ /\ IsBackup(r) \/ rep[r].status = "view_change"
          /\ Nothing(r, ENABLED SendExitView(r))
TraceOnExitViewQuorum(r) ==
    IsNodeEvent("OnExitViewQuorum", r) /\ OnExitViewQuorum(r) /\ Done(r)
TraceJumpView(r) ==
    /\ IsNodeEvent("JumpView", r)
    /\ ev.msg.view \in NewerViews(r) /\ JumpView(r, ev.msg.view) /\ Done(r)
TraceResendJoinView(r) ==
    /\ IsNodeEvent("ResendJoinView", r)
    /\ \/ ResendJoinView(r) /\ Done(r)
       \/ rep[r].status = "view_change" /\ Nothing(r, ENABLED ResendJoinView(r))

TraceOnJoinViewQuorum(r) ==
    /\ IsNodeEvent("OnJoinViewQuorum", r)
    /\ \E V \in DecidingVotes(r) :
          /\ Cardinality(V) = Len(ev.msg.votes)
          /\ \A x \in SetOf(ev.msg.votes) : \E j \in V : VoteMatches(j, x)
          /\ \A j \in V : \E x \in SetOf(ev.msg.votes) : VoteMatches(j, x)
          /\ OnJoinViewQuorum(r, V)
    /\ Done(r)
\* The candidate reads the prepares above commit_max one after the other from its disk into its
\* cache (repair_pipeline_read_callback, 8180) and starts the view when it has all of them.
\* base.tla does this in one step, PrimaryStartView.  An event of its own, because the cache can
\* be seen in between.
TracePipelineRead(r) ==
    LET m == rep[r] IN
    /\ IsNodeEvent("PipelineRead", r)
    /\ Candidate(m, r) /\ m.commitMin = m.commitMax /\ m.cs = "idle"  \* 8198-8219
    /\ MsgHeader[1] > m.commitMax /\ HasHeader(m, MsgHeader)          \* 8250-8262
    /\ MsgHeader \notin m.pipe /\ disk[r].prep[Slot(ev.msg.op)] = MsgHeader
    /\ Store(r, [Load(r) EXCEPT !.m.pipe = CacheInsert(@, MsgHeader)])
    /\ UNCHANGED <<cat, cli, env>>
    /\ Done(r)
TracePrimaryStartView(r) ==
    IsNodeEvent("PrimaryStartView", r) /\ PrimaryStartView(r) /\ Done(r)

TraceOnGetView(p) ==
    \E r \in Replica :
        /\ IsMsgEvent("OnGetView", r, p)
        /\ \/ OnGetView(p, r) /\ Done(p)
           \/ \* The same message has been sent before, or r has caught up meanwhile
              IsPrimary(p) /\ Nothing(p, ENABLED OnGetView(p, r))
\* A view message that answers a get_view of this process has nonce_matches = TRUE.  This
\* matters only in recovering_head, and only for such a replica base.tla sets the nonce.  It
\* may set it once too often, for a get_view that the replica sent before its restart; the
\* code has accepted the message for one of the other two reasons then (replica.zig:2764).
SentView(v, r) ==
    /\ ViewMessageMatches(v, ev.msg)
    /\ rep[r].status = "recovering_head" =>
          IF ev.msg.nonce_matches THEN v.nonce = r
          ELSE v.view > rep[r].view \/ v.op >= OpPrepareMax(disk[r])
TraceOnView(r) ==
    /\ IsNodeEvent("OnView", r)
    \* A read can only wait for a block that a state sync has not brought yet (see TraceReadWaits)
    /\ ev.msg.grid_waits =>
          ~rep[r].opened \/ ~disk[r].blocksOk \/ MissingOps(disk[r]) # {}
    /\ LET V == {v \in msgs : SentView(v, r)}
       IN  V # {} /\ \E v \in {CHOOSE x \in V : TRUE} : OnView(r, v)
    /\ Done(r)

(***************************************************************************)
(* State sync                                                              *)
(***************************************************************************)
TraceSyncCancelDone(r) ==
    IsNodeEvent("SyncCancelDone", r) /\ SyncCancelDone(r) /\ Done(r)
TraceOpenGrid(r) ==
    IsNodeEvent("OpenGrid", r) /\ OpenGrid(r) /\ Done(r)
\* One of the blocks of the checkpoint has been written.  It is the last one if the data file has
\* all of them now.  (Before OpenGrid there may be more to come, see BlocksDue.)
TraceBlocksWritten(r) ==
    /\ IsNodeEvent("BlocksWritten", r)
    /\ IF ev.state.disk.checkpoint_blocks /\ rep[r].blocksWr
       THEN BlocksWritten(r) ELSE UNCHANGED vars
    /\ Done(r)
\* All blocks of a table have been written (sync_reclaim_tables, 10904).  The trace cannot tell
\* which op of base.tla is complete by that, because the units differ (see TablesMatch), so the
\* lowest one is taken.  But the last table and the last op of the range have to coincide.
TraceRepairTable(r) ==
    /\ IsNodeEvent("RepairTable", r)
    /\ LET S == MissingNow(rep[r], disk[r])
           last == ev.state.sync_tables_missing = 0
       IN  \/ /\ Cardinality(S) = 1 <=> last
              /\ S # {} /\ \E p \in Replica : RepairTable(r, p, MinOf(S))
           \/ /\ IF last THEN S = {} ELSE Cardinality(S) = 1
              /\ UNCHANGED vars
    /\ Done(r)
TraceSyncTablesDone(r) ==
    IsNodeEvent("SyncTablesDone", r) /\ SyncTablesDone(r) /\ Done(r)
\* The arrival, the second half of the base action RepairReply.  The request was sent for the
\* lowest faulty slot of that time, and only a reply with the checksum of the entry is taken.
TraceRepairReply(r) ==
    /\ IsNodeEvent("RepairReply", r)
    /\ Receiving(r) /\ rep[r].opened /\ ev.msg.client \in rep[r].replyFaulty
    /\ Store(r, OnReply(Load(r), ev.msg.client)) /\ UNCHANGED <<cat, cli, env>>
    /\ Done(r)
TraceReadReplyFails(r) ==
    /\ IsNodeEvent("ReadReplyFails", r)
    /\ ReadReplyFails(r, ev.msg.client) /\ Done(r)
TraceReplyWriteDone(r) ==
    /\ IsNodeEvent("ReplyWriteDone", r)
    /\ ReplyWriteDone(r, ev.msg.client) /\ Done(r)

(***************************************************************************)
(* Upgrades                                                                *)
(***************************************************************************)
TraceAdvertise(r) ==
    /\ IsNodeEvent("Advertise", r)
    /\ \/ Advertise(r) /\ env.bin[r] = ev.msg.release /\ Done(r)
       \/ env.bin[r] = ev.msg.release /\ Nothing(r, ENABLED Advertise(r))
TraceOnPing(r) ==
    LET x == ev.msg
        ping == [t |-> "ping", from |-> x.from, view |-> x.view,
                 ckpt |-> x.checkpoint_op, bin |-> x.release]
    IN  /\ IsNodeEvent("OnPing", r)
        /\ \/ OnPing(r, ping) /\ Done(r)
           \/ /\ NewRelease = OldRelease \/ ping \in msgs
              /\ Nothing(r, ENABLED OnPing(r, ping))

(***************************************************************************)
(* Crash and restart                                                       *)
(***************************************************************************)
\* What the crash did to the writes in flight shows on the disk.  Blocks of a synced checkpoint
\* that were being written are there only if all of them are.
OutcomeOf(r) ==
    LET m == rep[r]
        x == ev.state.disk
        Found(h) == Pair(x.prepares[Slot(h[1]) + 1])
        Reply(c) == StoredReply(x, c, m.sess[c].slot)
    IN  [wp |-> [h \in m.pw |-> IF Found(h) = h THEN "kept"
                                ELSE IF IsCorrupt(Found(h)) THEN "torn" ELSE "lost"],
         wh |-> {k \in Sectors : /\ m.hq[k] # <<>>
                                 /\ \A s \in SectorSlots(k) :
                                       m.hq[k][1].sec[s] = Pair(x.headers[s + 1])},
         ws |-> /\ m.sbq # <<>>
                /\ SuperblockMatches([sb |-> m.sbq[1].st], ev.state.superblock),
         wr |-> [c \in {y \in Client : m.replyWr[y] # <<>>} |->
                    IF Reply(c) = m.replyWr[c][1].h THEN "kept"
                    ELSE IF Reply(c) = disk[r].reply[c] THEN "lost" ELSE "torn"],
         wb |-> m.blocksWr /\ x.checkpoint_blocks]
TraceCrash(r) ==
    /\ IsNodeEvent("Crash", r)
    /\ CrashWith(r, OutcomeOf(r))
    /\ rep'[r].status = ev.state.status
    /\ SuperblockMatches(disk'[r], ev.state.superblock)
    /\ DiskMatches(disk'[r], ev.state.disk, rep[r].sess)
    /\ BlocksMatch(rep'[r], disk'[r], ev.state.disk)
    /\ Consume
\* recover_slots() decides on both rings as they were read from the disk (journal.zig:1240)
TraceRestart(r) ==
    /\ IsNodeEvent("Restart", r)
    /\ disk[r].hdrs = PerSlot(ev.msg.headers) /\ disk[r].prep = PerSlot(ev.msg.prepares)
    /\ Restart(r) /\ Done(r)
TraceRecoverFix(r) ==
    /\ IsNodeEvent("RecoverFix", r)
    /\ rep[r].fix # {} /\ MinOf(rep[r].fix) = ev.msg.sector
    /\ RecoverFix(r) /\ Done(r)
\* The second half of the base action Recover.  The requests of its client have events of their
\* own; RequestsCommitted checks what the model expects of them.  The client learned the view
\* from a reply or a pong, so another replica had it as its durable log_view (replica.zig:1925,
\* 9021).
TraceRecover(r) ==
    LET sb == ev.state.superblock IN
    /\ IsNodeEvent("Recover", r) /\ r \in env.lost
    /\ Earlier(Replica \ {r}, "log_view", sb.view - RecoverViewOffset)
    /\ \E p \in Replica \ {r} : rep[p].rel = sb.release /\ RequestsCommitted(r, rep[p].commitMin)
    /\ FormatFile(r, sb.view, sb.release)
    /\ ValidatePostState(r) /\ Consume

(***************************************************************************)
(* Clients                                                                 *)
(***************************************************************************)
TraceClientSend(c) ==
    /\ IsClientEvent("ClientSend", c)
    /\ ClientSend(c)
    /\ \E q \in msgs' : /\ q.t = "request" /\ q.client = c /\ q.req = ev.msg.request
                        /\ q.ses = ev.msg.session /\ q.view = ev.msg.view
                        /\ q.kind = ev.msg.operation /\ q.rel = ev.msg.release
    /\ ValidateClient(c) /\ Consume
\* The view of the prepare is not in the message, because the replica may have replaced it by
\* its durable log_view (replica.zig:9042)
TraceClientOnReply(c) ==
    /\ IsClientEvent("ClientOnReply", c)
    /\ \E x \in msgs :
          /\ x.t = "reply" /\ x.client = c /\ x.view = ev.msg.view
          /\ x.h[1] = ev.msg.op /\ cat[x.h].req = ev.msg.request
          /\ ClientOnReply(c, x)
    /\ ValidateClient(c) /\ Consume
TraceClientOnEviction(c) ==
    /\ IsClientEvent("ClientOnEviction", c)
    /\ ClientOnEviction(c, [t |-> "eviction", client |-> c, view |-> ev.msg.view,
                            reason |-> ev.msg.reason])
    /\ ValidateClient(c) /\ Consume
\* Two code locations: the client learns a view from a pong (the state is that of the
\* client), or the replica answers a ping with an eviction (the state is that of the replica).
\* The ping may be older than the eviction of the client; then the next one changes nothing.
TraceClientPing(c) ==
    /\ IsClientEvent("ClientPing", c) /\ cli[c].rel = ev.msg.release
    /\ CASE ev.msg.outcome = "pong" ->
              /\ Earlier({ev.nid}, "log_view", ev.msg.view)
              /\ OnPongClient(c, ev.msg.view) /\ ValidateClient(c)
         [] ev.msg.outcome = "evict" ->
              /\ \/ cli[c].st = "evicted" /\ UNCHANGED vars
                 \/ /\ ClientPing(c, ev.nid)
                    /\ [t |-> "eviction", client |-> c, view |-> disk[ev.nid].sb.logView,
                        reason |-> ev.msg.reason] \in msgs'
              /\ ValidatePostState(ev.nid)
         [] OTHER -> FALSE
    /\ Consume

(***************************************************************************)
(* Silent steps: what happens outside of the code, and one unit that the   *)
(* code does not know.  Each is allowed only where the next event of the   *)
(* trace needs it, and never where that event is possible without it.      *)
(***************************************************************************)
Pending(name, r) == IsNodeEvent(name, r)
Silent(A) == l <= Len(TraceLog) /\ A /\ UNCHANGED l

\* The last table of a range completes all ops that are left in it.  This is a table that has been
\* repaired, or one that a compaction has read and replaced, so that the manifest does not contain
\* it any more.  The highest op comes first, so the one that remains for RepairTable lies in the
\* range that the replica repairs now.
CompleteOp(r, ops) == \E p \in Replica : RepairTable(r, p, MaxOf(ops))
SilentRepairTable(r) ==
    /\ Pending("RepairTable", r) \/ Pending("CommitCompact", r)
    /\ rep[r].opened /\ rep[r].syncing = "idle"
    /\ LET ops == Completed(rep[r], disk[r], ev.state)
       IN  Cardinality(ops) > (IF ev.name = "RepairTable" THEN 1 ELSE 0) /\ CompleteOp(r, ops)
\* What the data file had already when the state machine opened will not be written any more.  If
\* these are all blocks of the checkpoint, or all tables, BlocksWritten or RepairTable have no
\* event.
Opened(r) == l > 1 /\ TraceLog[l - 1].event.name = "OpenGrid" /\ TraceLog[l - 1].event.nid = r
BlocksDue(r) ==
    Opened(r) /\ TraceLog[l - 1].event.state.disk.checkpoint_blocks /\ rep[r].blocksWr
TablesDue(r) ==
    IF Opened(r) THEN Completed(rep[r], disk[r], TraceLog[l - 1].event.state) ELSE {}
\* An operator loses a data file, installs a binary or starts a newer client
SilentLoseDisk(r) == Pending("Recover", r) /\ r \notin env.lost /\ LoseFile(r)
SilentInstallBinary(r) ==
    \/ /\ Pending("Advertise", r) /\ env.bin[r] # ev.msg.release
       /\ InstallBinary(r, ev.msg.release)
    \/ /\ Pending("PrepareUpgrade", r) /\ rep[r].upgrade = 0 /\ env.bin[r] < NewRelease
       /\ InstallBinary(r, NewRelease)
    \/ /\ Pending("Restart", r) /\ env.bin[r] < disk[r].sb.rel
       /\ InstallBinary(r, disk[r].sb.rel)
SilentClientUpgrade(c) ==
    /\ \/ IsClientEvent("ClientSend", c)
       \/ IsClientEvent("ClientPing", c)
    /\ ev.msg.release > cli[c].rel /\ ClientUpgrade(c)

SilentStep ==
    Silent(\/ \E r \in Replica : \/ SilentRepairTable(r)
                                 \/ SilentLoseDisk(r) \/ SilentInstallBinary(r)
           \/ \E c \in Client : SilentClientUpgrade(c))

(***************************************************************************)
(* Specification                                                           *)
(***************************************************************************)
\* The trace begins when the formatted data files are opened for the first time, so the
\* first event of every replica is Restart.
TraceInit == InitFormatted /\ l = 1

TraceReplicaStep(r) ==
    \/ TraceOnRequest(r) \/ TraceOnPulseTimeout(r) \/ TracePulseDropped(r)
    \/ TracePrepareUpgrade(r)
    \/ TraceOnPrepare(r) \/ TraceOnPrepareOk(r) \/ TraceResendPrepareOk(r)
    \/ TraceOnCommit(r) \/ TraceSendCommit(r) \/ TraceOnAbdicateTimeout(r)
    \/ TraceClockSynced(r) \/ TraceClockLost(r)
    \/ TraceWritePrepareDone(r) \/ TraceWriteHeaderDone(r) \/ TraceReadPrepareFails(r)
    \/ TraceCorruptPrepare(r) \/ TraceCorruptReply(r)
    \/ TraceSuperblockDone(r)
    \/ TraceCommitStart(r) \/ TraceCommitExecute(r) \/ TraceCommitCheckpointDurable(r)
    \/ TraceCommitCompact(r) \/ TraceCommitCheckpointData(r) \/ TraceCommitIdle(r)
    \/ TraceOnHeaders(r) \/ TraceOnRepair(r) \/ TraceRepairFromPipeline(r)
    \/ TraceOnJournalRepairTimeout(r)
    \/ TraceSendExitView(r) \/ TraceOnExitViewQuorum(r) \/ TraceJumpView(r)
    \/ TraceResendJoinView(r) \/ TraceOnJoinViewQuorum(r) \/ TracePipelineRead(r)
    \/ TracePrimaryStartView(r)
    \/ TraceOnGetView(r) \/ TraceOnView(r)
    \/ TraceSyncCancelDone(r) \/ TraceOpenGrid(r) \/ TraceBlocksWritten(r)
    \/ TraceRepairTable(r) \/ TraceSyncTablesDone(r)
    \/ TraceRepairReply(r) \/ TraceReadReplyFails(r) \/ TraceReplyWriteDone(r)
    \/ TraceAdvertise(r) \/ TraceOnPing(r)
    \/ TraceCrash(r) \/ TraceRestart(r) \/ TraceRecoverFix(r) \/ TraceRecover(r)
TraceClientStep(c) ==
    \/ TraceClientSend(c) \/ TraceClientOnReply(c) \/ TraceClientOnEviction(c)
    \/ TraceClientPing(c)

TraceNext ==
    IF \E r \in Replica : BlocksDue(r) \/ TablesDue(r) # {}
    THEN \E r \in Replica :
            IF BlocksDue(r) THEN Silent(BlocksWritten(r))
            ELSE TablesDue(r) # {} /\ Silent(CompleteOp(r, TablesDue(r)))
    ELSE \/ \E r \in Replica : TraceReplicaStep(r)
         \/ \E c \in Client : TraceClientStep(c)
         \/ SilentStep

TraceSpec == TraceInit /\ [][TraceNext]_traceVars /\ WF_traceVars(TraceNext)

\* The whole trace is a behavior of base.tla
TraceMatched == <>(l > Len(TraceLog))
=============================================================================
