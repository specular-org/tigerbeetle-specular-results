----------------------------- MODULE Repaired -----------------------------
(***************************************************************************)
(* The model with known defects repaired, for a second look with the hunt  *)
(* configurations.  A hunt ends at the property that its defect violates.  *)
(* To go on, one can switch this property off, but then nothing notices    *)
(* another cause for the same damage.  Here the cause is removed instead,  *)
(* and all properties stay on.                                             *)
(*                                                                         *)
(* A configuration selects a repair with  Name <- RepairedName.  Every     *)
(* operator below is a copy of the one in base.tla with the lines marked   *)
(* "repair" changed.  A repair is the smallest change that removes the     *)
(* cause in the model.  It is not a proposal for the code, see             *)
(* bug-report.md for these.                                                *)
(***************************************************************************)
EXTENDS MC

\* D-1: the redundant header of a faulty slot stays invalid (journal.zig:1574), so that a
\* write of the sector cannot make the slot clean.
RepairedRecoverSlots(d, opCheckpoint, opPrepareMax) ==
    LET ops == {d.hdrs[s][1] : s \in {x \in Slots : IsValid(d.hdrs[x])}}
               \cup {d.prep[s][1] : s \in {x \in Slots : IsValid(d.prep[x])}}
        opMax == MaxOf({0} \cup ops)
        case == [s \in Slots |->
                    RecoveryCase(d.hdrs[s], d.prep[s], opPrepareMax, opMax)]
        torn == TornSlots(d, case, opCheckpoint, opPrepareMax, opMax)
        dec == [s \in Slots |-> IF s \in torn THEN "cut_torn" ELSE case[s]]
        hdr0 == [s \in Slots |->
                    IF dec[s] \in {"eql", "fix"} THEN d.prep[s] ELSE Reserved(s)]
        faulty0 == {s \in Slots : dec[s] = "vsr"}
        dirty0 == {s \in Slots : dec[s] \in {"vsr", "fix"}}
        red0 == [s \in Slots |-> IF s \in faulty0 THEN Corrupt(s) ELSE hdr0[s]]     \* repair
        drop == {s \in Slots :
                    /\ IsValid(hdr0[s])
                    /\ LET vr == ViewForOp(d.sb.vh, hdr0[s][1], d.sb.logView)
                       IN  hdr0[s][2] < vr.min \/ hdr0[s][2] > vr.max}
    IN  [hdr |-> [s \in Slots |-> IF s \in drop THEN Reserved(s) ELSE hdr0[s]],
         red |-> [s \in Slots |-> IF s \in drop THEN Reserved(s) ELSE red0[s]],
         dirty |-> dirty0 \ drop,
         faulty |-> faulty0 \ drop,
         inh |-> [s \in Slots |->
                    IF IsValid(d.prep[s]) THEN d.prep[s] ELSE Reserved(s)]]

\* D-5: the view of a new data file is above every view that the old one may have voted for
RepairedRecoverViewOffset == ReplicaCount

\* D-7, D-10: an acknowledgement vouches for a synced checkpoint only if all its parts are on
\* the own disk: tables, blocks and replies.
RepairedOpPrepareOkMax(m, d) ==
    IF ~Checkpointing THEN SlotCount
    ELSE IF \/ SyncContentDone(m, d) /\ d.blocksOk                                  \* repair
            \/ CheckpointDurable(CkptOp(d), m.commitMax)
    THEN NextTrigger(d) + Pipeline
    ELSE Trigger(CkptOp(d)) + Pipeline

\* D-9: a reply that is just being written is not marked faulty
RepairedOpenState(S) ==
    LET sb == S.d.sb
        Writing(c) == LET q == S.m.replyWr[c]
                      IN  q # <<>> /\ q[Len(q)].h = sb.sess[c].h                    \* repair
        lost == {c \in Client : /\ sb.sess[c].ses # 0 /\ sb.smax > 0 /\ HasBody(sb.sess[c].h)
                                /\ sb.sess[c].h[1] >= sb.smin
                                /\ sb.sess[c].h[1] <= sb.smax /\ ~Writing(c)}
    IN  [S EXCEPT !.m.opened = TRUE, !.m.sess = sb.sess, !.m.replyFaulty = lost]

\* D-13: "no session" needs a primary that has committed the register of the session, as for
\* pings (replica.zig:6072).  D-14: a primary that has not heard of the newer release does not
\* evict because of it.
RepairedRequestDecision(r, q) ==
    LET m == rep[r]
        e == m.sess[q.client]
        queued == \E h \in m.pipe : cat[h].client = q.client
    IN  IF m.status # "normal" \/ q.view > m.view THEN "ignore"
        ELSE IF Primary(m.view) # r
        THEN IF e.ses # 0 /\ EntryReq(e) = q.req THEN "repeat" ELSE "ignore"
        ELSE IF q.rel > m.rel THEN "ignore"                                         \* repair
        ELSE IF ViewUpdating(m) THEN "ignore"
        ELSE IF m.upgrade # 0 \/ InPipeline(m, "upgrade") THEN "ignore"
        ELSE IF e.ses # 0
        THEN IF q.ses # 0 /\ e.ses > q.ses THEN "evict_session"
             ELSE IF q.ses # 0 /\ e.ses < q.ses THEN "ignore"
             ELSE IF EntryReq(e) = q.req THEN "repeat"
             ELSE IF EntryReq(e) + 1 # q.req THEN "ignore"
             ELSE IF queued \/ ~CanPrepare(r) THEN "ignore"
             ELSE "prepare"
        ELSE IF q.ses # 0 /\ ~queued
        THEN IF m.commitMin >= q.ses THEN "evict_no_session" ELSE "ignore"          \* repair
        ELSE IF queued \/ ~CanPrepare(r) THEN "ignore"
        ELSE "prepare"

\* D-15: a pulse gets the time that a quorum of clocks agrees on, or no new time at all.  (This is
\* SyncClock without its use of RawClock.  OnPulseTimeout adds 1, which is a nanosecond in the code
\* but as much as the tolerance in the model, so it is taken off here.)
RepairedRawClock(r) ==
    IF ~TrackTime \/ ~env.synced[r] THEN 0                                          \* repair
    ELSE SubSat(Max(env.time - ClockTolerance,
                    Min(env.time + ClockTolerance, env.time + env.skew[r])), 1)

\* D-2: queueing an op keeps the old redundant header, which proves until the end of the
\* prepare write that this write was not finished.  Only an invalid header is replaced.
RepairedSetHeaderAsDirty(m, h) ==
    LET s == Slot(h[1])
        e == m.hdr[s]
    IN  IF e = h THEN m
        ELSE IF IsReserved(e)
        THEN [m EXCEPT !.hdr[s] = h, !.dirty = @ \cup {s}]
        ELSE [m EXCEPT !.hdr[s] = h,
                       !.red[s] = IF IsCorrupt(@) THEN Reserved(s) ELSE @,          \* repair
                       !.dirty = @ \cup {s},
                       !.faulty = @ \ {s}]

\* D-3 and a log that is filled for the first time: a damaged prepare next to a valid header that
\* is reserved or from before the checkpoint was never acknowledged, wherever its slot is.
\* This is sound only together with the repairs of D-1 and D-2, because otherwise a reserved
\* header is also written for slots that the replica has acknowledged.
RepairedTornSlots(d, case, opCheckpoint, opPrepareMax, opMax) ==
    {s \in Slots : /\ case[s] = "vsr" /\ IsCorrupt(d.prep[s])
                   /\ \/ IsReserved(d.hdrs[s])                                      \* repair
                      \/ IsValid(d.hdrs[s]) /\ d.hdrs[s][1] <= opCheckpoint}

\* D-4, first half: header and prepare name the same op in two views.  If only the prepare fits
\* the durable log view, the prepare is the newer one and the slot is not faulty.  Not enough:
\* the crash can also tear the new prepare.
RepairedRecoverSlotsTwoViews(d, opCheckpoint, opPrepareMax) ==
    LET Fits(h) == LET vr == ViewForOp(d.sb.vh, h[1], d.sb.logView)
                   IN  vr.min <= h[2] /\ h[2] <= vr.max
        two == {s \in Slots : /\ IsValid(d.hdrs[s]) /\ IsValid(d.prep[s])
                              /\ d.hdrs[s][1] = d.prep[s][1] /\ d.hdrs[s][2] # d.prep[s][2]
                              /\ Fits(d.prep[s]) /\ ~Fits(d.hdrs[s])}
        \* as if the crash had come before the header of the older view was written
        d1 == [d EXCEPT !.hdrs = [s \in Slots |-> IF s \in two THEN Reserved(s) ELSE @[s]]]  \* repair
    IN  RepairedRecoverSlots(d1, opCheckpoint, opPrepareMax)

\* D-4, both halves: a header that does not fit the durable log view names an op that was replaced
\* or truncated there, and says nothing about the slot any more.  A damaged prepare next to it is
\* this old op, or a new one whose header is missing, so that it was never acknowledged.
RepairedRecoverSlotsOldView(d, opCheckpoint, opPrepareMax) ==
    LET Old(h) == LET vr == ViewForOp(d.sb.vh, h[1], d.sb.logView)
                  IN  IsValid(h) /\ (h[2] < vr.min \/ h[2] > vr.max)
        torn == {s \in Slots : Old(d.hdrs[s]) /\ IsCorrupt(d.prep[s])}
        d1 == [d EXCEPT !.prep = [s \in Slots |-> IF s \in torn THEN Reserved(s) ELSE @[s]],   \* repair
                        !.hdrs = [s \in Slots |-> IF s \in torn THEN Reserved(s) ELSE @[s]]]
    IN  RepairedRecoverSlotsTwoViews(d1, opCheckpoint, opPrepareMax)

\* D-8: repair asks for the missing replies in turn, so any of them may be the next one
RepairedRepairReply(r, p) ==
    LET S == Load(r) IN
    \E c \in S.m.replyFaulty :                                                      \* repair
        LET S1 == Check(S, "reply_sync", ReplySyncOk(rep[p], c)) IN
        /\ Receiving(r) /\ Peer(p, r) /\ Requested(S.m, S.d)
        /\ rep[p].sess[c].ses # 0 /\ rep[p].sess[c].h = S.m.sess[c].h
        /\ ReplyAvailable(p, c)
        /\ Store(r, OnReply(S1, c))
        /\ UNCHANGED <<cat, cli, env>>

\* From_BlocksLost for the repair of D-10.  0 receives op 6 and does not acknowledge it, because its
\* blocks are not on disk, so op 6 is not committed.  The rest is the same: 0 restarts without the
\* blocks, and 1 is lost for good.
RepairedFrom_BlocksLost ==
    D10_Start \o Sync(0)
    \o <<<<"OpenGrid", 0>>, <<"RepairTable", 0, 1, 1>>, <<"RepairTable", 0, 1, 2>>,
         <<"RepairTable", 0, 1, 3>>, <<"RepairTable", 0, 1, 4>>, <<"SyncTablesDone", 0>>,
         <<"PrepareAnonymous", 1>>, <<"OnPrepare", 0, Id(6, 1)>>,
         <<"Crash", 0, "lost">>, <<"Restart", 0>>, <<"LoseDisk", 1>>>>

\* The same, and then "recover" rebuilds 1 in view 4.  Before that, 2 and 0 commit op 6 and the two
\* requests in view 2.  0 knows op 5 only by its header.  To acknowledge the second request, op 8, it
\* has to execute op 6 first.  Without the requests, 0 and the new 1 could both nack op 5 in view 6.
RepairedFrom_Rebuilt ==
    RepairedFrom_BlocksLost
    \o <<<<"OnPrepare", 2, Id(6, 1)>>, <<"CommitStart", 2>>, <<"CommitStart", 2>>, <<"CommitStart", 2>>,
         <<"OpenGrid", 0>>, <<"BlocksWritten", 0>>, <<"SyncTablesDone", 0>>,
         <<"SendExitView", 0>>, <<"SendExitView", 2>>, <<"OnExitViewQuorum", 0>>, <<"OnExitViewQuorum", 2>>,
         <<"OnJoinViewQuorum", 2, {0, 2}>>, <<"OnView", 0, 2, 2>>, <<"PrimaryStartView", 2>>,
         <<"CommitStart", 2>>>>
    \o AnonymousIn(2, 2, 7, <<0>>)
    \o <<<<"OnRepair", 0, 2, Id(4, 1)>>, <<"OnRepair", 0, 2, Id(5, 1)>>,
         <<"CommitStart", 0>>, <<"CommitStart", 0>>, <<"CommitStart", 0>>>>
    \o AnonymousIn(2, 2, 8, <<0>>)
    \o <<<<"Recover", 1, 2>>, <<"Restart", 1>>>>

\* From_Rebuilt for the repair of D-5: "recover" puts the new 2 into view 8 = 3 + N, whose primary is
\* 3, and view 8 starts with 0, 2 and 3.  The old vote of 2 for view 6 still waits at 1.
RepairedFrom_RebuiltDiskLoss ==
    From_DiskLost
    \o <<<<"Recover", 2, 3>>, <<"Restart", 2>>, <<"JumpView", 0, 8>>, <<"JumpView", 3, 8>>,
         <<"OnJoinViewQuorum", 3, {0, 2, 3}>>, <<"PrimaryStartView", 3>>, <<"OnView", 2, 3, 8>>, <<"OnView", 0, 3, 8>>,
         <<"OnRepair", 2, 3, Id(1, 1)>>, <<"OnRepair", 2, 3, Id(2, 1)>>, <<"CommitStart", 2>>, <<"CommitStart", 2>>>>

\* The power losses after which the original model is stuck, without the steps that follow, for the
\* repairs of D-2 and D-3.  Small enough for a complete search: every way out of this state.
RepairedFrom_TornNewest ==      \* D-2: op 7 was being written, op 8 was queued behind its sector
    Settle(1, 6) \o AllInFlight(7) \o Write(1, Id(7, 1)) \o Write(2, Id(7, 1)) \o Write(0, Id(7, 1))
    \o Outage(8 :> "torn", 8 :> "torn", 8 :> "lost")
RepairedFrom_TornBelow ==       \* D-3: op 7 is torn, op 8 is intact
    Settle(1, 6) \o AllInFlight(7)
    \o Outage(7 :> "torn" @@ 8 :> "kept", 7 :> "torn" @@ 8 :> "kept", 7 :> "lost" @@ 8 :> "lost")

\* The same for D-4: 0 has crashed between the two writes of an op that it knows in two views, or
\* during the first of them.  The loss of the primary 2 is left to TLC.
RepairedFrom_TwoViews == D4_HalfWritten
RepairedFrom_TornNewView ==
    SubSeq(D4_HalfWritten, 1, Len(D4_HalfWritten) - 3)
    \o <<<<"CrashTearing", 0, 1 :> "torn">>, <<"Restart", 0>>>>

\* D-16: no pulse without a synchronized clock, so that it cannot stop the abdication timer
RepairedPulseStart(r) ==
    LET m == rep[r] IN
    /\ TrackAbdication /\ ~TrackTime /\ env.pulses
    /\ env.synced[r]                                                                \* repair
    /\ CanPrepare(r) /\ m.pulse = "none" /\ m.upgrade = 0
    /\ rep' = [rep EXCEPT ![r].pulse = "pending", ![r].abdTimer = TRUE]
    /\ UNCHANGED <<disk, msgs, cat, cli, env, hist>>

\* D-18: a primary also steps down when its disk does not answer any more
RepairedOnAbdicateTimeout(r) ==
    /\ IsPrimary(r) /\ ~rep[r].abdicating
    /\ rep[r].abdTimer \/ env.hang[r]                                               \* repair
    /\ rep' = [rep EXCEPT ![r].abdicating = TRUE]
    /\ UNCHANGED <<disk, msgs, cat, cli, env, hist>>

(***************************************************************************)
(* A search without a violation says something only if it gets as far as   *)
(* the defect did.  Each of these invariants must therefore be violated,  *)
(* checked alone with the constants of the repaired configuration.        *)
(***************************************************************************)
\* D-1: a replica has restarted twice and still marks the slot
NeverFaultyAfterTwoRestarts ==
    ~(Free /\ faultCounters.crash >= 2 /\ \E r \in Replica : Up(r) /\ rep[r].faulty # {})
\* D-5: the rebuilt replica acknowledges an op
NeverRebuiltAcks == \A r \in Replica : env.inc[r] > 0 => hist.acked[r] = {}
\* D-7, D-10: a checkpoint counts as durable at a replica that got it by state sync
SyncedDurable(r) ==
    /\ Free /\ Up(r) /\ rep[r].opened /\ disk[r].sb.smax > 0
    /\ CheckpointDurable(CkptOp(disk[r]), rep[r].commitMax)
NeverSyncedDurable == \A r \in Replica : ~SyncedDurable(r)
\* D-7: and after that a disk is lost while a client waits for the reply to an executed request
NeverLostAfterDurable ==
    ~(/\ env.lost # {} /\ \E r \in Replica : SyncedDurable(r)
      /\ \E c \in Client, h \in hist.exec :
            cli[c].st = "waiting" /\ cat[h].client = c /\ cat[h].req = cli[c].req)
\* D-9: a synced replica opens its checkpoint while it writes the reply that the checkpoint names
NeverOpenedWhileWriting ==
    \A r \in Replica, c \in Client :
        LET q == rep[r].replyWr[c] IN
        ~(rep[r].opened /\ disk[r].sb.smax > 0 /\ q # <<>> /\ q[Len(q)].h = rep[r].sess[c].h)
\* D-13: a request with a session reaches a primary that does not know the session
NeverUnknownSession ==
    \A r \in Replica, c \in Client :
        ~(/\ Free /\ IsPrimary(r) /\ cli[c].st = "waiting" /\ cli[c].ses # 0
          /\ rep[r].sess[c].ses = 0 /\ rep[r].view >= cli[c].view)
\* D-14: a client is newer than a primary that it asks
NeverNewerClient ==
    \A r \in Replica, c \in Client :
        ~(Free /\ IsPrimary(r) /\ cli[c].st = "waiting" /\ cli[c].rel > rep[r].rel)
\* D-15: a primary with a wrong clock prepares a pulse
NeverPulseWithWrongClock ==
    \A r \in Replica : ~(env.skew[r] # 0 /\ InPipeline(rep[r], "pulse"))
=============================================================================
