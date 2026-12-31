---------------------------- MODULE Schedules ----------------------------
(***************************************************************************)
(* Schedules: fixed sequences of base actions.                             *)
(*                                                                         *)
(* A schedule is a sequence of steps <<action name, arguments>>; Do(step)  *)
(* is the base action with these arguments and nothing else.  Schedules    *)
(* serve two purposes:                                                     *)
(*  - "Find_..." is a complete schedule for one finding of the brief       *)
(*    (section 6.1).  It proves that the finding is reachable in the base  *)
(*    specification.  Each was executed with TLC; brief-coverage.md lists  *)
(*    the length and the property that fails at the end.                   *)
(*  - "From_..." is a prefix for a hunt configuration (constant Prefix of  *)
(*    MC.tla).  Breadth-first search starts behind it, because the         *)
(*    interesting states lie 30 to 50 steps deep.                          *)
(* A schedule never adds behavior: every state it reaches is reachable in  *)
(* the base specification.  It only leaves out the alternatives before it. *)
(***************************************************************************)
EXTENDS base

(***************************************************************************)
(* The messages that a step refers to                                      *)
(***************************************************************************)
ViewsFrom(p, v) == {x \in msgs : x.t = "view" /\ x.from = p /\ x.view = v}
\* A primary sends a view message with its old checkpoint while the write of the next one
\* is in flight (replica.zig:5000), so the checkpoint is compared too
Newest(X) == CHOOSE x \in X : \A y \in X :
                 \/ x.cmax > y.cmax
                 \/ x.cmax = y.cmax /\ (x.op > y.op \/ (x.op = y.op /\ x.ckpt[1] >= y.ckpt[1]))
CommitsTo(r) == {x \in msgs : /\ x.t = "commit" /\ x.view = rep[r].view
                              /\ x.commit > rep[r].commitMax}
Highest(X) == CHOOSE x \in X : \A y \in X : x.commit >= y.commit
RequestsOf(c) == {x \in msgs : x.t = "request" /\ x.client = c}
Latest(X) == CHOOSE x \in X : \A y \in X : x.req >= y.req
\* A crash in which all writes in flight have the same outcome
SameOutcome(r, w) ==
    [wp |-> [h \in rep[r].pw |-> w],
     wh |-> IF w = "kept" THEN {k \in Sectors : rep[r].hq[k] # <<>>} ELSE {},
     ws |-> w = "kept" /\ rep[r].sbq # <<>>,
     wr |-> [c \in {x \in Client : rep[r].replyWr[x] # <<>>} |-> w],
     wb |-> w = "kept" /\ rep[r].blocksWr]

(***************************************************************************)
(* One step.  a[1] is the name of the action, a[2] the replica or client.  *)
(***************************************************************************)
Do(a) ==
  LET n == a[1]
      r == a[2] IN
  CASE n = "PrepareAnonymous" -> PrepareAnonymous(r)
    [] n = "OnRequest" -> RequestsOf(a[3]) # {} /\ OnRequest(r, Latest(RequestsOf(a[3])))
    [] n = "OnPrepare" -> OnPrepare(r, a[3])
    [] n = "OnCommit" -> CommitsTo(r) # {} /\ OnCommit(r, Highest(CommitsTo(r)))
    [] n = "ResendPrepareOk" -> ResendPrepareOk(r, a[3])
    [] n = "WritePrepareDone" -> WritePrepareDone(r, a[3])
    [] n = "WriteHeaderDone" -> WriteHeaderDone(r, a[3])
    [] n = "ReadPrepareFails" -> ReadPrepareFails(r, a[3])
    [] n = "SuperblockDone" -> SuperblockDone(r)
    [] n = "CommitStart" -> CommitStart(r)
    [] n = "CommitExecute" -> CommitExecute(r)
    [] n = "CommitCheckpointDurable" -> CommitCheckpointDurable(r)
    [] n = "CommitCompact" -> CommitCompact(r)
    [] n = "CommitCheckpointData" -> CommitCheckpointData(r)
    [] n = "CommitIdle" -> CommitIdle(r)
    [] n = "OnHeaders" -> OnHeaders(r, a[3], a[4])
    [] n = "OnRepair" -> OnRepair(r, a[3], a[4])
    [] n = "RepairFromPipeline" -> RepairFromPipeline(r, a[3])
    [] n = "OnJournalRepairTimeout" -> OnJournalRepairTimeout(r)
    [] n = "SendExitView" -> SendExitView(r)
    [] n = "OnExitViewQuorum" -> OnExitViewQuorum(r)
    [] n = "JumpView" -> a[3] \in NewerViews(r) /\ JumpView(r, a[3])
    [] n = "ResendJoinView" -> ResendJoinView(r)
    [] n = "OnJoinViewQuorum" ->                          \* a[3]: the voters
         \E V \in DecidingVotes(r) : {j.from : j \in V} = a[3] /\ OnJoinViewQuorum(r, V)
    [] n = "PrimaryStartView" -> PrimaryStartView(r)
    [] n = "OnGetView" -> OnGetView(r, a[3])
    [] n = "OnView" ->                                    \* a[3], a[4]: sender, view
         ViewsFrom(a[3], a[4]) # {} /\ OnView(r, Newest(ViewsFrom(a[3], a[4])))
    [] n = "SyncCancelDone" -> SyncCancelDone(r)
    [] n = "OpenGrid" -> OpenGrid(r)
    [] n = "BlocksWritten" -> BlocksWritten(r)
    [] n = "RepairTable" -> RepairTable(r, a[3], a[4])
    [] n = "SyncTablesDone" -> SyncTablesDone(r)
    [] n = "RepairReply" -> RepairReply(r, a[3])
    [] n = "ReadReplyFails" -> ReadReplyFails(r, a[3])
    [] n = "ReplyWriteDone" -> ReplyWriteDone(r, a[3])
    [] n = "Restart" -> Restart(r)
    [] n = "RecoverFix" -> RecoverFix(r)
    [] n = "Crash" -> CrashWith(r, SameOutcome(r, a[3]))
    [] n = "CrashTearing" ->                              \* a[3]: per op number
         CrashWith(r, [SameOutcome(r, "lost") EXCEPT !.wp = [h \in DOMAIN @ |-> a[3][h[1]]]])
    [] n = "LoseWrite" -> LoseWrite(r, a[3])
    [] n = "LoseHeaderWrite" -> LoseHeaderWrite(r, a[3])
    [] n = "CorruptPrepare" -> CorruptPrepare(r, a[3])
    [] n = "CorruptReply" -> CorruptReply(r, a[3])
    [] n = "LoseDisk" -> LoseDisk(r)
    [] n = "Recover" -> Recover(r, a[3])
    [] n = "CutLink" -> CutLink(r, a[3])
    [] n = "DiskHangs" -> DiskHangs(r)
    [] n = "PowerLoss" -> PowerLoss
    [] n = "PowerBack" -> PowerBack
    [] n = "ClientSend" -> ClientSend(r)
    [] n = "ClientOnReply" ->                             \* a[3]: view of the reply
         \E x \in msgs : x.t = "reply" /\ x.view = a[3] /\ ClientOnReply(r, x)
    [] n = "ClientOnEviction" -> \E x \in msgs : ClientOnEviction(r, x)
    [] n = "ClientPing" -> ClientPing(r, a[3])
    [] n = "ClientUpgrade" -> ClientUpgrade(r)
    [] n = "Tick" -> Tick
    [] n = "ClockJump" -> ClockJump(r, a[3])
    [] n = "ClockLost" -> ClockLost(r)
    [] n = "ClockSynced" -> ClockSynced(r)
    [] n = "OnPulseTimeout" -> OnPulseTimeout(r)
    [] n = "TransfersExpire" -> TransfersExpire
    [] n = "PulseStart" -> PulseStart(r)
    [] n = "PulseOk" -> PulseOk(r, a[3])
    [] n = "PulseCommit" -> PulseCommit(r)
    [] n = "OnPrepareOk" ->
         \E x \in msgs : /\ x.t = "prepare_ok" /\ x.from = a[3] /\ x.h = a[4]
                         /\ OnPrepareOk(r, x)
    [] n = "OnAbdicateTimeout" -> OnAbdicateTimeout(r)
    [] n = "SendCommit" -> SendCommit(r)
    [] n = "InstallBinary" -> InstallBinary(r, a[3])
    [] n = "Advertise" -> Advertise(r)
    [] n = "OnPing" -> \E x \in msgs : x.t = "ping" /\ x.from = a[3] /\ OnPing(r, x)
    [] n = "PrepareUpgrade" -> PrepareUpgrade(r)

(***************************************************************************)
(* Building blocks                                                         *)
(***************************************************************************)
Id(op, view) == HeaderOf(op, view)
SectorOfOp(op) == SectorOf(Slot(op))
One(n, r) == <<<<n, r>>>>
\* Both writes of a prepare (AsyncWal)
Write(r, h) == <<<<"WritePrepareDone", r, h>>, <<"WriteHeaderDone", r, SectorOfOp(h[1])>>>>
Stored(r, h) == <<<<"OnPrepare", r, h>>>> \o Write(r, h)
\* The backups in the sequence bs receive prepare h
RECURSIVE Receive(_, _)
Receive(bs, h) == IF bs = <<>> THEN <<>>
                  ELSE <<<<"OnPrepare", Head(bs), h>>>> \o Receive(Tail(bs), h)
\* Backup r learns the newest commit and executes n ops
Learn(r, n) == One("OnCommit", r) \o [i \in 1..n |-> <<"CommitStart", r>>]
\* An op without a client is prepared by the primary p of view v, acknowledged by bs and
\* committed
AnonymousIn(v, p, op, bs) ==
    One("PrepareAnonymous", p) \o Receive(bs, Id(op, v)) \o One("CommitStart", p)
Anonymous(op, bs) == AnonymousIn(1, 1, op, bs)
C1 == CHOOSE c \in Client : TRUE
C2 == CHOOSE c \in Client \ {C1} : TRUE
\* The same for the next request of client c, without and with the reply
Executed(c, op, bs) == <<<<"ClientSend", c>>, <<"OnRequest", 1, c>>>> \o Receive(bs, Id(op, 1))
                       \o One("CommitStart", 1)
Request(c, op, bs) == Executed(c, op, bs) \o <<<<"ClientOnReply", c, 1>>>>
\* Ops lo..hi are prepared, written and committed by the replicas 0, 1, 2 in view 1
\* (AsyncWal)
RECURSIVE Settle(_, _)
Settle(lo, hi) ==
    IF lo > hi THEN <<>>
    ELSE LET h == Id(lo, 1) IN
         One("PrepareAnonymous", 1) \o Write(1, h) \o Stored(2, h) \o Stored(0, h)
         \o One("CommitStart", 1) \o Learn(2, 1) \o Learn(0, 1) \o Settle(lo + 1, hi)
(***************************************************************************)
(* Complete schedules for the findings of the brief, section 6.1           *)
(*                                                                         *)
(* "S1" and so on name the constants: the cfg files of that Scenario have  *)
(* them.  Replica 1 is the primary of view 1, in which every run starts.   *)
(***************************************************************************)
\* MC-1 (D-1), S1.  2 acknowledges op 1 although its write had no effect.  Recovery
\* rewrites the header sector for op 2, the second restart finds a clean slot
\* (FaultySlotSticky), 2 nacks the committed op (NackSound), and the primary of
\* view 2 truncates it (CommittedOpSurvives).
D1_Lost ==
    One("PrepareAnonymous", 1) \o One("PrepareAnonymous", 1) \o Write(1, Id(1, 1))
    \o Receive(<<2>>, Id(1, 1)) \o Receive(<<2>>, Id(2, 1))
    \o <<<<"LoseWrite", 2, Id(1, 1)>>, <<"WriteHeaderDone", 2, SectorOfOp(1)>>,
         <<"CommitStart", 1>>>>
Find_D1 ==
    D1_Lost
    \o <<<<"WritePrepareDone", 2, Id(2, 1)>>,
         <<"Crash", 2, "lost">>, <<"Restart", 2>>, <<"RecoverFix", 2>>,
         <<"Crash", 2, "lost">>, <<"Restart", 2>>,
         <<"Crash", 1, "lost">>, <<"SendExitView", 2>>, <<"SendExitView", 0>>,
         <<"OnExitViewQuorum", 2>>, <<"OnExitViewQuorum", 0>>,
         <<"OnJoinViewQuorum", 2, {0, 2}>>, <<"PrimaryStartView", 2>>>>

\* Two ops are prepared at replica r (the primary 1, or a backup), nothing is on disk
TwoInFlight(r, op) ==
    IF r = 1 THEN One("PrepareAnonymous", 1) \o One("PrepareAnonymous", 1)
    ELSE <<<<"OnPrepare", r, Id(op, 1)>>, <<"OnPrepare", r, Id(op + 1, 1)>>>>
AllInFlight(op) == TwoInFlight(1, op) \o TwoInFlight(2, op) \o TwoInFlight(0, op)
\* Power loss.  o1, o2, o0: outcome per op number at the replicas 1, 2, 0
Outage(o1, o2, o0) ==
    <<<<"PowerLoss", 0>>, <<"CrashTearing", 1, o1>>, <<"CrashTearing", 2, o2>>,
      <<"CrashTearing", 0, o0>>, <<"PowerBack", 0>>>>
\* MC-2 (D-3, layout A), S1.  Op 1 is torn on two replicas, op 2 is intact on all.
Find_D3 ==
    LET torn == (1 :> "torn" @@ 2 :> "kept")
        gone == (1 :> "lost" @@ 2 :> "kept")
    IN  AllInFlight(1) \o Outage(torn, torn, gone)
        \o <<<<"Restart", 1>>, <<"RecoverFix", 1>>, <<"Restart", 2>>, <<"RecoverFix", 2>>,
             <<"Restart", 0>>, <<"RecoverFix", 0>>, <<"JumpView", 2, 2>>, <<"JumpView", 0, 2>>>>
\* MC-2, layout E, S1.  The newest op is torn while the log is filled for the first
\* time: its redundant header is still the reserved one of the formatted file.
Find_LayoutE ==
    One("PrepareAnonymous", 1) \o Receive(<<2, 0>>, Id(1, 1))
    \o Outage(1 :> "torn", 1 :> "torn", 1 :> "lost")
    \o <<<<"Restart", 1>>, <<"Restart", 2>>, <<"Restart", 0>>>>
\* MC-2 (D-2, layout C), S1 with a wrapped log of 7 slots.  Op 8 is queued, then the
\* header sector that it shares with op 7 is written; the power loss tears op 8.
Find_D2 ==
    Settle(1, 6) \o AllInFlight(7)
    \o Write(1, Id(7, 1)) \o Write(2, Id(7, 1)) \o Write(0, Id(7, 1))
    \o Outage(8 :> "torn", 8 :> "torn", 8 :> "lost")
    \o <<<<"Restart", 1>>, <<"Restart", 2>>, <<"Restart", 0>>>>
\* Control for D-2 (layout D).  Nothing else is in flight: op 8 is truncated and view
\* 2 starts, although it was torn on all replicas.
Control_D2 ==
    Settle(1, 7) \o One("PrepareAnonymous", 1) \o Receive(<<2, 0>>, Id(8, 1))
    \o Outage(8 :> "torn", 8 :> "torn", 8 :> "torn")
    \o <<<<"Restart", 1>>, <<"Restart", 2>>, <<"Restart", 0>>, <<"JumpView", 2, 2>>,
         <<"JumpView", 0, 2>>, <<"OnJoinViewQuorum", 2, {1, 2}>>, <<"CommitStart", 2>>,
         <<"PrimaryStartView", 2>>>>
\* MC-3 (D-4), S1.  Op 1 is prepared in view 1 and again in view 2; 0 crashes between
\* the two writes and opens in recovering_head; the primary of view 2 is lost.
D4_HalfWritten ==
    One("PrepareAnonymous", 1) \o Stored(0, Id(1, 1))
    \o <<<<"SendExitView", 0>>, <<"SendExitView", 2>>, <<"OnExitViewQuorum", 2>>,
         <<"OnExitViewQuorum", 1>>, <<"OnJoinViewQuorum", 2, {1, 2}>>,
         <<"PrimaryStartView", 2>>, <<"OnView", 0, 2, 2>>, <<"OnView", 1, 2, 2>>,
         <<"PrepareAnonymous", 2>>, <<"OnPrepare", 0, Id(1, 2)>>,
         <<"WritePrepareDone", 0, Id(1, 2)>>, <<"Crash", 0, "lost">>, <<"Restart", 0>>>>
Find_D4 == D4_HalfWritten \o <<<<"Crash", 2, "lost">>, <<"SendExitView", 1>>>>
\* The primary comes back, but the crash has torn its own write of op 1, and the log is
\* being filled for the first time (layout E).  Now two of three replicas are in
\* recovering_head: the cluster is stuck for good although all replicas are running.
Find_D4_all == D4_HalfWritten \o <<<<"CrashTearing", 2, 1 :> "torn">>, <<"Restart", 2>>>>

\* MC-4 (D-5), S2, N = 5.  W = 1 has checkpoint 1.  R = 2 is the primary of view 2, gives
\* way and jumps to view 6, whose primary is W.  W gets R's vote and is then cut off.
\* R loses its disk.  3, 4 and 0 start view 3 and commit ops 3 and 4, the requests of
\* "recover", which puts the new R in view 5.
D5_Jump ==
    Anonymous(1, <<2, 3>>) \o Anonymous(2, <<2, 3>>)
    \o <<<<"SendExitView", 2>>, <<"SendExitView", 3>>, <<"SendExitView", 4>>,
         <<"OnExitViewQuorum", 2>>, <<"OnExitViewQuorum", 3>>, <<"OnExitViewQuorum", 1>>,
         <<"OnJoinViewQuorum", 2, {1, 2, 3}>>, <<"JumpView", 1, 6>>>>
\* The requests of "recover" (RecoverRequests = 2), answered by the primary 3 of view 3
D5_Requests(bs) == AnonymousIn(3, 3, 3, bs) \o AnonymousIn(3, 3, 4, bs)
D5_DiskLost ==
    <<<<"LoseDisk", 2>>, <<"OnExitViewQuorum", 4>>, <<"OnExitViewQuorum", 0>>,
      <<"SendExitView", 3>>, <<"SendExitView", 4>>, <<"SendExitView", 0>>,
      <<"OnExitViewQuorum", 3>>, <<"OnExitViewQuorum", 4>>, <<"OnExitViewQuorum", 0>>,
      <<"OnJoinViewQuorum", 3, {0, 3, 4}>>, <<"CommitStart", 3>>, <<"PrimaryStartView", 3>>,
      <<"OnView", 4, 3, 3>>, <<"OnView", 0, 3, 3>>,
      <<"OnRepair", 4, 3, Id(1, 1)>>, <<"OnRepair", 4, 3, Id(2, 1)>>,
      <<"OnRepair", 0, 3, Id(1, 1)>>, <<"OnRepair", 0, 3, Id(2, 1)>>,
      <<"CommitStart", 3>>>> \o D5_Requests(<<4, 0>>) \o Learn(0, 4)
D5_Rebuild == D5_DiskLost \o <<<<"Recover", 2, 3>>, <<"Restart", 2>>>>
\* The same with N = 4: all three other replicas are needed for every view change, so W = 1
\* takes part in view 3 while R's vote for view 5 = 3 + 2 is still on its way.  "recover"
\* puts the new R in view 5, and its restart sends the second vote: OneJoinViewPerView
D5_DiskLostOfFour ==
    Anonymous(1, <<3, 2>>) \o Anonymous(2, <<3, 2>>) \o Learn(3, 2)
    \o <<<<"SendExitView", 2>>, <<"SendExitView", 0>>, <<"SendExitView", 3>>,
         <<"OnExitViewQuorum", 2>>, <<"OnExitViewQuorum", 0>>, <<"OnExitViewQuorum", 1>>,
         <<"OnExitViewQuorum", 3>>, <<"OnJoinViewQuorum", 2, {0, 1, 2}>>, <<"LoseDisk", 2>>,
         <<"SendExitView", 0>>, <<"SendExitView", 1>>, <<"SendExitView", 3>>,
         <<"OnExitViewQuorum", 3>>, <<"OnExitViewQuorum", 0>>, <<"OnExitViewQuorum", 1>>,
         <<"OnJoinViewQuorum", 3, {0, 1, 3}>>, <<"PrimaryStartView", 3>>,
         <<"OnView", 0, 3, 3>>, <<"OnView", 1, 3, 3>>>> \o D5_Requests(<<0, 1>>)
Find_D5_four == D5_DiskLostOfFour \o <<<<"Recover", 2, 3>>, <<"Restart", 2>>>>
\* The new R votes in view 6 too: OneJoinViewPerView
Find_D5_votes == D5_Jump \o D5_Rebuild \o <<<<"JumpView", 2, 6>>>>
\* The new R follows view 5 and executes ops 1 and 2 again: without a checkpoint of its own
\* it may not acknowledge op 5 (replica.zig:7175)
D5_ViewFive ==
    D5_Rebuild
    \o <<<<"JumpView", 0, 5>>, <<"JumpView", 3, 5>>, <<"OnJoinViewQuorum", 0, {0, 2, 3}>>,
         <<"PrimaryStartView", 0>>, <<"OnView", 2, 0, 5>>, <<"OnView", 3, 0, 5>>,
         <<"OnRepair", 2, 0, Id(1, 1)>>, <<"OnRepair", 2, 0, Id(2, 1)>>,
         <<"CommitStart", 2>>, <<"CommitStart", 2>>>>
\* Op 5 is committed in view 5 by 0, 2 and 3.  W decides with its own vote, the old one
\* of R and that of 4, which has not heard of op 5: CommittedOpSurvives
Find_D5 ==
    D5_Jump \o D5_ViewFive
    \o <<<<"PrepareAnonymous", 0>>, <<"OnPrepare", 2, Id(5, 5)>>, <<"OnPrepare", 3, Id(5, 5)>>,
         <<"CommitStart", 0>>, <<"JumpView", 4, 6>>, <<"OnJoinViewQuorum", 1, {1, 2, 4}>>,
         <<"OnRepair", 1, 4, Id(3, 3)>>, <<"OnRepair", 1, 4, Id(4, 3)>>, <<"CommitStart", 1>>,
         <<"PrimaryStartView", 1>>>>

\* Replica r, which knows commit_max, state-syncs from the primary 1
Sync(r) ==
    <<<<"OnCommit", r>>, <<"OnGetView", 1, r>>, <<"OnView", r, 1, 1>>, <<"SyncCancelDone", r>>>>
\* MC-5 (D-7), S3.  0 syncs to checkpoint 3 and acknowledges op 6 without the reply of
\* op 3 (CheckpointContentDurable).  2, which has prepared op 3 but not executed it, syncs
\* past it, and 1 is lost for good (LatestReplyObtainable).
D7_Start ==
    Request(C1, 1, <<2>>) \o Request(C2, 2, <<2>>) \o Learn(2, 2)
    \o Executed(C1, 3, <<2>>) \o Request(C2, 4, <<2>>) \o Request(C2, 5, <<2>>)
Find_D7 ==
    D7_Start \o Sync(0)
    \o <<<<"OpenGrid", 0>>, <<"RepairTable", 0, 1, 3>>, <<"RepairTable", 0, 1, 4>>,
         <<"SyncTablesDone", 0>>>>
    \o Executed(C2, 6, <<0>>) \o Sync(2) \o One("LoseDisk", 1)
\* MC-7 (D-9), S3 with asynchronous reply writes.  The write of reply 3 at replica 2 is
\* still in flight when 2 syncs over op 3: ReplyWriteConsistent
Replied(r, c) == <<<<"ReplyWriteDone", r, c>>>>
D9_Start ==
    LET Ckpt(r) == One("CommitCheckpointData", r) IN
    Request(C1, 1, <<2, 0>>) \o Replied(1, C1) \o Learn(2, 1) \o Replied(2, C1)
    \o Learn(0, 1) \o Replied(0, C1)
    \o Request(C2, 2, <<2, 0>>) \o Replied(1, C2) \o Ckpt(1) \o Learn(2, 1)
    \o Replied(2, C2) \o Ckpt(2) \o Learn(0, 1) \o Replied(0, C2) \o Ckpt(0)
    \o Request(C1, 3, <<2, 0>>) \o Replied(1, C1) \o Learn(2, 1) \o Learn(0, 1) \o Replied(0, C1)
    \o Request(C2, 4, <<0>>) \o Replied(1, C2) \o Ckpt(1) \o Learn(0, 1) \o Replied(0, C2) \o Ckpt(0)
    \o Request(C2, 5, <<0>>) \o Replied(1, C2) \o Request(C2, 6, <<0>>) \o Replied(1, C2) \o Ckpt(1)
Find_D9 == D9_Start \o Sync(2) \o One("OpenGrid", 2)
\* MC-8 (D-10), S3 without clients, asynchronous block writes.  0 has the blocks of
\* checkpoint 3 in memory only when it acknowledges op 6: CheckpointContentDurable
D10_Start ==
    Anonymous(1, <<2>>) \o Anonymous(2, <<2>>) \o Learn(2, 2)
    \o Anonymous(3, <<2>>) \o Anonymous(4, <<2>>) \o Anonymous(5, <<2>>)
Find_D10 ==
    D10_Start \o Sync(0)
    \o <<<<"OpenGrid", 0>>, <<"RepairTable", 0, 1, 1>>, <<"RepairTable", 0, 1, 2>>,
         <<"RepairTable", 0, 1, 3>>, <<"RepairTable", 0, 1, 4>>, <<"SyncTablesDone", 0>>>>
    \o Anonymous(6, <<0>>)

\* MC-8, second question.  0 restarts before its blocks are written, hears that op 6 is
\* committed, and then 1 is lost for good.  2 could execute ops 3 to 6 from its log, but in
\* a view change it must give way to 0, whose checkpoint counts as durable, and 0 cannot
\* open without the blocks: DurableCheckpointObtainable
D10_Lost ==
    Find_D10 \o <<<<"Crash", 0, "lost">>, <<"Restart", 0>>, <<"OnCommit", 0>>, <<"LoseDisk", 1>>>>
Find_D10_lost ==
    D10_Lost \o <<<<"SendExitView", 0>>, <<"SendExitView", 2>>, <<"OnExitViewQuorum", 2>>>>

\* MC-9 (D-13), S4, N = 4, asynchronous superblock.  Only 1 has the register (op 1).  2
\* starts view 2 without it and is cut off.  View 3 recovers and commits op 1.  0 replies
\* before its log_view 3 is durable, so with view 1 (ReplyViewCovers), and the next
\* request reaches 2 (EvictionSound).
D13_Stale ==
    <<<<"ClientSend", C1>>, <<"OnRequest", 1, C1>>, <<"SendExitView", 0>>,
      <<"SendExitView", 2>>, <<"SendExitView", 3>>, <<"OnExitViewQuorum", 2>>,
      <<"OnExitViewQuorum", 0>>, <<"OnExitViewQuorum", 3>>, <<"SuperblockDone", 0>>,
      <<"SuperblockDone", 3>>, <<"SuperblockDone", 2>>, <<"OnJoinViewQuorum", 2, {0, 2, 3}>>,
      <<"PrimaryStartView", 2>>, <<"SuperblockDone", 2>>>>
D13_ThirdView ==
    <<<<"SendExitView", 0>>, <<"SendExitView", 3>>, <<"JumpView", 1, 2>>, <<"SuperblockDone", 1>>,
      <<"SendExitView", 1>>, <<"OnExitViewQuorum", 3>>, <<"SuperblockDone", 3>>,
      <<"OnExitViewQuorum", 0>>, <<"SuperblockDone", 0>>, <<"OnExitViewQuorum", 1>>,
      <<"SuperblockDone", 1>>, <<"OnJoinViewQuorum", 3, {0, 1, 3}>>,
      <<"OnRepair", 3, 1, Id(1, 1)>>, <<"SuperblockDone", 3>>, <<"PrimaryStartView", 3>>>>
Find_D13 ==
    D13_Stale \o D13_ThirdView
    \o <<<<"OnView", 1, 3, 3>>, <<"SuperblockDone", 1>>, <<"OnView", 0, 3, 3>>,
         <<"CommitStart", 3>>, <<"OnRepair", 0, 3, Id(1, 1)>>, <<"OnCommit", 0>>, <<"CommitStart", 0>>,
         <<"ClientOnReply", C1, 1>>, <<"ClientSend", C1>>, <<"OnRequest", 2, C1>>,
         <<"ClientOnEviction", C1>>>>
\* All replicas have the new binary and the primary 1 knows it
Upgradable ==
    <<<<"InstallBinary", 0, 2>>, <<"InstallBinary", 1, 2>>, <<"InstallBinary", 2, 2>>,
      <<"Advertise", 0>>, <<"Advertise", 2>>, <<"OnPing", 1, 0>>, <<"OnPing", 1, 2>>>>
\* MC-10 (D-14), S4 with two releases.  1 is cut off before it commits the second upgrade
\* op.  2 and 0 commit it, restart in the new release and start view 3.  A new client of
\* the new release still has view 0 and asks 1: EvictionSound
D14_Upgraded ==
    Upgradable \o One("PrepareUpgrade", 1) \o Receive(<<2, 0>>, Id(1, 1)) \o One("CommitStart", 1)
    \o One("PrepareUpgrade", 1) \o Receive(<<2, 0>>, Id(2, 1))
    \o <<<<"SendExitView", 2>>, <<"SendExitView", 0>>, <<"OnExitViewQuorum", 2>>,
         <<"OnExitViewQuorum", 0>>, <<"OnJoinViewQuorum", 2, {0, 2}>>, <<"CommitStart", 2>>,
         <<"PrimaryStartView", 2>>, <<"OnView", 0, 2, 2>>, <<"CommitStart", 2>>>> \o Learn(0, 2)
    \o <<<<"Restart", 2>>, <<"Restart", 0>>>>
Find_D14 ==
    D14_Upgraded
    \o <<<<"JumpView", 0, 3>>, <<"OnJoinViewQuorum", 0, {0, 2}>>,
         <<"CommitStart", 0>>, <<"PrimaryStartView", 0>>, <<"ClientUpgrade", C1>>,
         <<"ClientSend", C1>>, <<"OnRequest", 1, C1>>, <<"ClientOnEviction", C1>>>>

\* MC-11 (D-15), S5 with time.  The clock of the primary is ahead: PulseTimestampBounded
Find_D15 == <<<<"ClockJump", 1, 3>>, <<"OnPulseTimeout", 1>>>>
\* MC-14 (D-22), S6.  0 advertises the new release, stops and returns with the old
\* binary; its entry still counts: UpgradeQuorumCurrent
Find_D22 ==
    <<<<"InstallBinary", 0, 2>>, <<"Advertise", 0>>, <<"OnPing", 1, 0>>, <<"Crash", 0, "lost">>,
      <<"InstallBinary", 0, 1>>, <<"Restart", 0>>, <<"InstallBinary", 2, 2>>, <<"Advertise", 2>>,
      <<"OnPing", 1, 2>>, <<"InstallBinary", 1, 2>>, <<"PrepareUpgrade", 1>>>>

(***************************************************************************)
(* Prefixes of hunt configurations                                         *)
(***************************************************************************)
\* S1.  1 and 2 have acknowledged op 1 and 1 has committed it; the write of its prepare at 2
\* had no effect.  Op 2 is in flight at 1 and 2 (D-1)
From_LostWrite == D1_Lost
\* The power fails while everything prepared so far is in flight.  Nothing of it has
\* reached the disk of 0; the outcome at 1 and 2 is free.
PowerFails == <<<<"PowerLoss", 0>>, <<"Crash", 0, "lost">>>>
\* S1 with a wrapped log.  Ops 7 and 8 are in flight on all replicas (D-3)
From_TwoInFlight == Settle(1, 6) \o AllInFlight(7) \o PowerFails
\* The same, but the prepare of op 7 is on disk everywhere and its header sector is
\* being written (D-2)
From_QueuedBehind ==
    Settle(1, 6) \o AllInFlight(7)
    \o <<<<"WritePrepareDone", 1, Id(7, 1)>>, <<"WritePrepareDone", 2, Id(7, 1)>>,
         <<"WritePrepareDone", 0, Id(7, 1)>>>> \o PowerFails
\* Control: only the newest op is in flight and torn on every replica (layout D)
From_NewestTorn ==
    Settle(1, 7) \o One("PrepareAnonymous", 1) \o Receive(<<2, 0>>, Id(8, 1))
    \o Outage(8 :> "torn", 8 :> "torn", 8 :> "torn")
\* S1.  Op 1 of view 1 was not acknowledged by a quorum; view 2 prepares op 1 again (D-4).
\* The primary 2 has its own copy on disk, so that its crash cannot tear anything.
From_SecondView ==
    One("PrepareAnonymous", 1) \o Stored(0, Id(1, 1))
    \o <<<<"SendExitView", 0>>, <<"SendExitView", 2>>, <<"OnExitViewQuorum", 2>>,
         <<"OnExitViewQuorum", 1>>, <<"OnJoinViewQuorum", 2, {1, 2}>>,
         <<"PrimaryStartView", 2>>, <<"OnView", 0, 2, 2>>, <<"OnView", 1, 2, 2>>,
         <<"PrepareAnonymous", 2>>>> \o Write(2, Id(1, 2))
\* S2.  The old replica 2 voted for view 6 and lost its disk; 3, 4 and 0 have started view 3
\* and committed ops 1 to 4, the last two for "recover", which comes next (D-5)
From_DiskLost == D5_Jump \o D5_DiskLost
From_DiskLostOfFour == D5_DiskLostOfFour
\* The same, and 2 is rebuilt, works in view 5 with 0 and 3 and has executed ops 1 and 2
From_Rebuilt == D5_Jump \o D5_ViewFive
\* S3.  0 has installed checkpoint 3 and none of its parts; 2 has prepared op 3 but not
\* executed it (D-7)
From_Synced == D7_Start \o Sync(0)
\* S3, asynchronous reply writes.  2 still writes the reply of op 3 when the cluster has
\* committed op 6 (D-9)
From_ReplyInFlight == D9_Start
\* S3 without clients, asynchronous block writes.  0 has installed checkpoint 3 and none of
\* its parts (D-10)
From_Behind == D10_Start \o Sync(0)
\* The same, but 0 has acknowledged op 6, op 6 is committed, 0 has restarted without its
\* blocks and 1 is lost (MC-8, second question)
From_BlocksLost == D10_Lost
\* S4, N = 4.  2 is the stale primary of view 2; view 3 has just started and has op 1, the
\* register of the client, not yet committed (D-13)
From_ThirdView == D13_Stale \o D13_ThirdView
\* S4 with two releases.  2 and 0 run the new release, 1 is the primary of view 1 with the
\* old one (D-14)
From_Upgraded == D14_Upgraded
\* S3.  Both clients have the reply to one request, 1 and 2 store the replies.  0 has seen
\* nothing, has installed checkpoint 3 and misses both replies.  2 has stopped (D-8)
From_TwoReplies ==
    Request(C1, 1, <<2>>) \o Request(C2, 2, <<2>>) \o Learn(2, 2)
    \o Request(C1, 3, <<2>>) \o Request(C2, 4, <<2>>) \o Learn(2, 2) \o Sync(0)
    \o <<<<"Crash", 2, "lost">>>>
\* Interactions, constants of S1 with asynchronous superblock.  Op 1 of view 1 is on disk at 0
\* only; view 2 truncates it, its primary 2 has stored the view and prepares op 1 again.  0 has
\* installed the view, but the superblock write with the new log_view is still in flight
From_ViewInstalled ==
    One("PrepareAnonymous", 1) \o Stored(0, Id(1, 1))
    \o <<<<"SendExitView", 0>>, <<"SendExitView", 2>>, <<"OnExitViewQuorum", 2>>,
         <<"SuperblockDone", 2>>, <<"OnExitViewQuorum", 1>>, <<"SuperblockDone", 1>>,
         <<"OnExitViewQuorum", 0>>, <<"SuperblockDone", 0>>, <<"OnJoinViewQuorum", 2, {1, 2}>>,
         <<"PrimaryStartView", 2>>, <<"SuperblockDone", 2>>, <<"OnView", 0, 2, 2>>,
         <<"PrepareAnonymous", 2>>>>
\* Interactions, small log with asynchronous superblock.  Op 1 is committed everywhere and
\* op 2, whose commit writes checkpoint 1, is prepared everywhere
From_BeforeCheckpoint ==
    Anonymous(1, <<2, 0>>) \o Learn(2, 1) \o Learn(0, 1)
    \o One("PrepareAnonymous", 1) \o Receive(<<2, 0>>, Id(2, 1))
\* The same with asynchronous commit.  All stages of the commit of op at r: the ops 1, 4
\* and 6 make a checkpoint durable, 2, 4 and 6 are followed by the next checkpoint
Stages(r, op) ==
    One("CommitStart", r) \o One("CommitExecute", r)
    \o (IF op \in {1, 4, 6} THEN One("CommitCheckpointDurable", r) ELSE <<>>)
    \o One("CommitCompact", r)
    \o (IF op \in {2, 4, 6} THEN One("CommitCheckpointData", r) \o One("SuperblockDone", r)
                            ELSE <<>>)
Prepared(op, bs) == One("PrepareAnonymous", 1) \o Receive(bs, Id(op, 1))
Staged(op, bs) == Prepared(op, bs) \o Stages(1, op)
\* Backup 2 commits two more ops, the second one writes a checkpoint
Follows(op) == One("OnCommit", 2) \o Stages(2, op) \o Stages(2, op + 1)
\* 0 is executing op 1 and has missed everything after op 2; 1 has committed op 6 and 2 op
\* 4, so that 0 is two checkpoints behind
From_BusyAndBehind ==
    Staged(1, <<2, 0>>) \o Staged(2, <<2, 0>>) \o Follows(1)
    \o One("OnCommit", 0) \o One("CommitStart", 0)
    \o Staged(3, <<2>>) \o Staged(4, <<2>>) \o Follows(3)
    \o Staged(5, <<2>>) \o Prepared(6, <<2>>) \o One("CommitStart", 1) \o One("CommitExecute", 1)
\* S5.  Op 1 is committed everywhere, then its prepare at 0 becomes unreadable: after a
\* restart 0 is in recovering_head and needs the primary (D-20)
From_HeadUnreadable ==
    <<<<"ClientSend", C1>>, <<"OnRequest", 1, C1>>>> \o Receive(<<2, 0>>, Id(1, 1))
    \o <<<<"OnPrepareOk", 1, 1, Id(1, 1)>>, <<"OnPrepareOk", 1, 2, Id(1, 1)>>,
         <<"CommitStart", 1>>, <<"ClientOnReply", C1, 1>>>>
    \o Learn(2, 1) \o Learn(0, 1) \o <<<<"CorruptPrepare", 0, Slot(1)>>>>
\* 0 has restarted in recovering_head
From_HeadRestarted == From_HeadUnreadable \o <<<<"Crash", 0, "lost">>, <<"Restart", 0>>>>
\* and has lost the connection to the primary, but not to 2
From_HeadCutOff == From_HeadRestarted \o <<<<"CutLink", 0, 1>>, <<"CutLink", 1, 0>>>>
=============================================================================
