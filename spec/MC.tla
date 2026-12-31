-------------------------------- MODULE MC --------------------------------
(***************************************************************************)
(* Model checking of base.tla.                                             *)
(*                                                                         *)
(*  - Everything that brings nondeterminism from outside is counted in     *)
(*    "faultCounters": faults, timeouts that start a view change, client   *)
(*    requests, pulses, binaries.  A wrapper checks and increments its     *)
(*    counter in the same step.                                            *)
(*  - Everything that reacts to a message, an IO completion or a retry     *)
(*    timer is unbounded and passes through unchanged.                     *)
(*  - No wrapper merges, splits or removes a step of base.tla, and none    *)
(*    removes a guard of the code.                                         *)
(*                                                                         *)
(* MC.cfg                    standard and structural properties            *)
(* MC_hunt_<scenario>*.cfg   one or more per Scenario of the brief         *)
(* MC_hunt_interactions_*.cfg   the interactions of the brief, section 3.1 *)
(* MC_hunt_<scenario>*_live.cfg   liveness, SPECIFICATION LiveSpec         *)
(*                                                                         *)
(* A hunt can start behind a fixed schedule ("Prefix", see Schedules.tla). *)
(* All its states are reachable in base.tla; what the prefix skips is not  *)
(* explored by that configuration and is written down in the cfg file.     *)
(***************************************************************************)
EXTENDS Schedules

CONSTANTS
    Prefix,             \* schedule that runs first; NoPrefix = none
    MaxView,            \* no replica votes to leave this view
    MaxOp,              \* highest op number
    MaxMessages,        \* message buffer constraint

    PrepareLimit,       \* ops without a client (Client = {})
    RequestLimit,       \* client requests, registers included
    ClientPingLimit,    \* client pings that are answered
    TimeoutLimit,       \* exit_view votes: lost heartbeats, slow view changes
    CrashLimit,         \* crashes of single replicas
    PowerLossLimit,     \* power losses of the whole cluster
    LoseWriteLimit,     \* completed WAL writes without effect
    CorruptLimit,       \* prepares or replies that become unreadable
    LoseDiskLimit,      \* permanent losses of a data file
    CutLimit,           \* links of CutLinks that fail
    HangLimit,          \* disks that hang
    ClockLimit,         \* clocks that jump or lose the agreement
    TickLimit,          \* passing of time (TrackTime)
    PulseLimit,         \* pulses that get an op (TrackTime)
    TransferLimit,      \* 1: pulses are due again and again (TrackAbdication)
    BinaryLimit,        \* installations of another binary

    FaultyReplicas,     \* replicas that crash, lose or damage writes, hang
    CutLinks,           \* pairs <<from, to>> that may fail
    CrashWhenQuiet,     \* TRUE: a replica crashes only when no other step is left
    FaultsInLastView    \* FALSE: no fault once a replica has entered view MaxView

VARIABLE faultCounters
mc_vars == <<vars, faultCounters>>

\* The unmodified base specification, for the property BaseSteps
baseSpec == INSTANCE base

(***************************************************************************)
(* Counters and the prefix                                                 *)
(***************************************************************************)
\* free: the prefix is finished.  A flag, because TLC would build the schedule again for
\* every guard that compares pos with its length.
InitCounters ==
    [free |-> Len(Prefix) = 0,
     pos |-> 0, prepare |-> 0, request |-> 0, ping |-> 0, timeout |-> 0,
     crash |-> 0, power |-> 0, loseWrite |-> 0, corrupt |-> 0, loseDisk |-> 0,
     cut |-> 0, hang |-> 0, clock |-> 0, tick |-> 0, pulse |-> 0, transfer |-> 0,
     binary |-> 0]
Counted(n) == faultCounters' = [faultCounters EXCEPT ![n] = @ + 1]
Uncounted == UNCHANGED faultCounters

\* The prefix has been executed and there is power
Free == env.power /\ faultCounters.free
Allowed(n, limit) == Free /\ faultCounters[n] < limit

\* A step of the prefix uses up the budget of its counter
CounterOf(n) ==
    CASE n = "PrepareAnonymous" -> "prepare"
      [] n = "ClientSend" -> "request"
      [] n = "ClientPing" -> "ping"
      [] n = "SendExitView" -> "timeout"
      [] n \in {"Crash", "CrashTearing"} /\ env.power -> "crash"
      [] n = "PowerLoss" -> "power"
      [] n \in {"LoseWrite", "LoseHeaderWrite"} -> "loseWrite"
      [] n \in {"CorruptPrepare", "CorruptReply"} -> "corrupt"
      [] n = "LoseDisk" -> "loseDisk"
      [] n = "CutLink" -> "cut"
      [] n = "DiskHangs" -> "hang"
      [] n \in {"ClockJump", "ClockLost"} -> "clock"
      [] n = "Tick" -> "tick"
      [] n = "OnPulseTimeout" -> "pulse"
      [] n = "TransfersExpire" -> "transfer"
      [] n = "InstallBinary" -> "binary"
      [] OTHER -> "none"
MCScheduled ==
    /\ ~faultCounters.free
    /\ \E a \in {Prefix[faultCounters.pos + 1]} :
          /\ Do(a)
          /\ faultCounters' =
                LET n == CounterOf(a[1])
                    c == [faultCounters EXCEPT
                            !.pos = @ + 1, !.free = faultCounters.pos + 1 = Len(Prefix)]
                IN  IF n = "none" THEN c ELSE [c EXCEPT ![n] = @ + 1]
\* A schedule that cannot go on would make a run look clean
PrefixExecutable ==
    ~faultCounters.free => ENABLED Do(Prefix[faultCounters.pos + 1])

(***************************************************************************)
(* Not bounded: a message is delivered (replica.zig:1725 on_message)       *)
(*                                                                         *)
(* Quantifiers over sets that depend on the state are inside the named     *)
(* wrapper, so that TLC prints its name in a counterexample.               *)
(***************************************************************************)
MCOnRequest(r) == Free /\ (\E x \in msgs : OnRequest(r, x)) /\ Uncounted
MCOnPrepare(r) == Free /\ (\E h \in DOMAIN cat : OnPrepare(r, h)) /\ Uncounted
MCOnPrepareOk(r) ==
    Free /\ TrackAbdication /\ (\E x \in msgs : OnPrepareOk(r, x)) /\ Uncounted
MCOnCommit(r) == Free /\ (\E x \in msgs : OnCommit(r, x)) /\ Uncounted
MCResendPrepareOk(r) ==
    Free /\ (\E h \in DOMAIN cat : ResendPrepareOk(r, h)) /\ Uncounted
MCOnHeaders(r, p) == Free /\ (\E h \in DOMAIN cat : OnHeaders(r, p, h)) /\ Uncounted
MCOnRepair(r, p) == Free /\ (\E h \in DOMAIN cat : OnRepair(r, p, h)) /\ Uncounted
MCOnExitViewQuorum(r) == Free /\ OnExitViewQuorum(r) /\ Uncounted
MCJumpView(r) == Free /\ (\E v \in NewerViews(r) : JumpView(r, v)) /\ Uncounted
MCOnJoinViewQuorum(r) ==
    Free /\ (\E V \in DecidingVotes(r) : OnJoinViewQuorum(r, V)) /\ Uncounted
MCOnGetView(r, p) == Free /\ OnGetView(r, p) /\ Uncounted
MCOnView(r) == Free /\ (\E x \in msgs : OnView(r, x)) /\ Uncounted
MCOpenGrid(r) == Free /\ OpenGrid(r) /\ Uncounted
MCRepairTable(r, p) ==
    Free /\ (\E op \in disk[r].tmiss : RepairTable(r, p, op)) /\ Uncounted
MCRepairReply(r, p) == Free /\ RepairReply(r, p) /\ Uncounted
MCOnPing(r) == Free /\ (\E x \in msgs : OnPing(r, x)) /\ Uncounted
DeliverLog(r) ==
    MCOnPrepare(r) \/ MCOnPrepareOk(r) \/ MCOnCommit(r) \/ MCResendPrepareOk(r)
DeliverRepair(r) ==
    \/ MCOpenGrid(r)
    \/ \E p \in Replica : \/ MCOnHeaders(r, p) \/ MCOnRepair(r, p)
                          \/ MCRepairTable(r, p) \/ MCRepairReply(r, p)
DeliverVotes(r) == MCOnExitViewQuorum(r) \/ MCJumpView(r) \/ MCOnJoinViewQuorum(r)
DeliverViews(r) == MCOnView(r) \/ \E p \in Replica : MCOnGetView(r, p)
Deliver(r) ==
    \/ MCOnRequest(r) \/ DeliverLog(r) \/ DeliverRepair(r) \/ DeliverVotes(r)
    \/ DeliverViews(r) \/ MCOnPing(r)

(***************************************************************************)
(* Not bounded: an IO completes or a step that waited for it goes on       *)
(***************************************************************************)
MCWritePrepareDone(r) == Free /\ (\E h \in rep[r].pw : WritePrepareDone(r, h)) /\ Uncounted
MCWriteHeaderDone(r, k) == Free /\ WriteHeaderDone(r, k) /\ Uncounted
MCReadPrepareFails(r, s) == Free /\ ReadPrepareFails(r, s) /\ Uncounted
MCSuperblockDone(r) == Free /\ SuperblockDone(r) /\ Uncounted
MCCommitStart(r) == Free /\ CommitStart(r) /\ Uncounted
MCCommitExecute(r) == Free /\ CommitExecute(r) /\ Uncounted
MCCommitCheckpointDurable(r) == Free /\ CommitCheckpointDurable(r) /\ Uncounted
MCCommitCompact(r) == Free /\ CommitCompact(r) /\ Uncounted
MCCommitCheckpointData(r) == Free /\ CommitCheckpointData(r) /\ Uncounted
MCCommitIdle(r) == Free /\ CommitIdle(r) /\ Uncounted
MCRepairFromPipeline(r) ==
    Free /\ (\E h \in rep[r].pipe : RepairFromPipeline(r, h)) /\ Uncounted
MCPrimaryStartView(r) == Free /\ PrimaryStartView(r) /\ Uncounted
MCSyncCancelDone(r) == Free /\ SyncCancelDone(r) /\ Uncounted
MCBlocksWritten(r) == Free /\ BlocksWritten(r) /\ Uncounted
MCSyncTablesDone(r) == Free /\ SyncTablesDone(r) /\ Uncounted
MCReplyWriteDone(r, c) == Free /\ ReplyWriteDone(r, c) /\ Uncounted
MCReadReplyFails(r, c) == Free /\ ReadReplyFails(r, c) /\ Uncounted
MCRecoverFix(r) == Free /\ RecoverFix(r) /\ Uncounted
Complete(r) ==
    \/ MCWritePrepareDone(r)
    \/ \E k \in Sectors : MCWriteHeaderDone(r, k)
    \/ \E s \in Slots : MCReadPrepareFails(r, s)
    \/ MCSuperblockDone(r)
    \/ MCCommitStart(r)
    \/ MCCommitExecute(r)
    \/ MCCommitCheckpointDurable(r)
    \/ MCCommitCompact(r)
    \/ MCCommitCheckpointData(r)
    \/ MCCommitIdle(r)
    \/ MCRepairFromPipeline(r)
    \/ MCPrimaryStartView(r)
    \/ MCSyncCancelDone(r)
    \/ MCBlocksWritten(r)
    \/ MCSyncTablesDone(r)
    \/ \E c \in Client : MCReplyWriteDone(r, c)
    \/ \E c \in Client : MCReadReplyFails(r, c)
    \/ MCRecoverFix(r)

(***************************************************************************)
(* Not bounded: timers that repeat something (replica.zig:1553 tick)       *)
(***************************************************************************)
MCOnJournalRepairTimeout(r) == Free /\ OnJournalRepairTimeout(r) /\ Uncounted
MCResendJoinView(r) == Free /\ ResendJoinView(r) /\ Uncounted
MCOnAbdicateTimeout(r) == Free /\ OnAbdicateTimeout(r) /\ Uncounted
MCSendCommit(r) == Free /\ SendCommit(r) /\ Uncounted
MCAdvertise(r) == Free /\ Advertise(r) /\ Uncounted
MCPrepareUpgrade(r) == Free /\ rep[r].op < MaxOp /\ PrepareUpgrade(r) /\ Uncounted
Timers(r) ==
    \/ MCOnJournalRepairTimeout(r)
    \/ MCResendJoinView(r)
    \/ MCOnAbdicateTimeout(r)
    \/ MCSendCommit(r)
    \/ MCAdvertise(r)
    \/ MCPrepareUpgrade(r)

(***************************************************************************)
(* Not bounded once transfers expire: pulses (TrackAbdication)             *)
(***************************************************************************)
MCPulseStart(r) == Free /\ PulseStart(r) /\ Uncounted
MCPulseOk(r, p) == Free /\ PulseOk(r, p) /\ Uncounted
MCPulseCommit(r) == Free /\ PulseCommit(r) /\ Uncounted
Pulses(r) ==
    \/ MCPulseStart(r)
    \/ \E p \in Replica : MCPulseOk(r, p)
    \/ MCPulseCommit(r)

(***************************************************************************)
(* Not bounded: the clients                                                *)
(***************************************************************************)
MCClientOnReply(c) == Free /\ (\E x \in msgs : ClientOnReply(c, x)) /\ Uncounted
MCClientOnEviction(c) == Free /\ (\E x \in msgs : ClientOnEviction(c, x)) /\ Uncounted
MCClientUpgrade(c) == Free /\ ClientUpgrade(c) /\ Uncounted
ClientReceive(c) == MCClientOnReply(c) \/ MCClientOnEviction(c)

(***************************************************************************)
(* Not bounded: recovery from a fault                                      *)
(***************************************************************************)
\* The former primary of the last view would open in a view beyond the bound
MCRestart(r) ==
    /\ Free
    /\ LET sb == disk[r].sb IN
       sb.view + (IF sb.logView = sb.view /\ Primary(sb.view) = r THEN 1 ELSE 0) <= MaxView
    /\ Restart(r) /\ Uncounted
MCRecover(r, p) ==
    /\ Free /\ rep[p].view + RecoverViewOffset <= MaxView
    /\ Recover(r, p) /\ Uncounted
MCClockSynced(r) == Free /\ ClockSynced(r) /\ Uncounted

(***************************************************************************)
(* Bounded: workload and timeouts that start a view change                 *)
(***************************************************************************)
MCPrepareAnonymous(r) ==
    /\ Allowed("prepare", PrepareLimit) /\ rep[r].op < MaxOp
    /\ PrepareAnonymous(r) /\ Counted("prepare")
MCClientSend(c) ==
    Allowed("request", RequestLimit) /\ ClientSend(c) /\ Counted("request")
MCClientPing(c, r) ==
    Allowed("ping", ClientPingLimit) /\ ClientPing(c, r) /\ Counted("ping")
MCOnPulseTimeout(r) ==
    /\ Allowed("pulse", PulseLimit) /\ rep[r].op < MaxOp
    /\ OnPulseTimeout(r) /\ Counted("pulse")
MCSendExitView(r) ==
    /\ Allowed("timeout", TimeoutLimit) /\ rep[r].view < MaxView
    /\ SendExitView(r) /\ Counted("timeout")

(***************************************************************************)
(* Bounded: faults (brief, section 3.3)                                    *)
(***************************************************************************)
\* A fault in the last view of the model can be repaired in the next view only, which the
\* model does not have.  The liveness configurations exclude it, otherwise the bound
\* MaxView would look like a cluster that is stuck.
FaultAllowed(n, limit) ==
    /\ Allowed(n, limit)
    /\ FaultsInLastView \/ \A p \in Replica : rep[p].view < MaxView

\* Nothing is left to do: no message to deliver, no IO to complete, nothing to repeat.
\* A step that changes nothing, like a duplicate that is ignored, does not count.
Quiet ==
    /\ \A r \in Replica : ~ENABLED <<Deliver(r) \/ Complete(r) \/ Timers(r)>>_vars
    /\ \A c \in Client : ~ENABLED <<ClientReceive(c)>>_vars
\* At most f = N - view-change quorum replicas are down at a time
MayStop(r) ==
    /\ r \in FaultyReplicas
    /\ Cardinality({p \in Replica : ~Up(p)} \cup {r}) <= ReplicaCount - QuorumViewChange
MCCrash(r) ==
    /\ FaultAllowed("crash", CrashLimit) /\ MayStop(r)
    /\ CrashWhenQuiet => Quiet
    /\ Crash(r) /\ Counted("crash")
MCLoseDisk(r) ==
    FaultAllowed("loseDisk", LoseDiskLimit) /\ MayStop(r) /\ LoseDisk(r) /\ Counted("loseDisk")
MCPowerLoss == FaultAllowed("power", PowerLossLimit) /\ PowerLoss /\ Counted("power")
\* The crashes of a power loss touch different replicas and commute: one order
MCPowerCrash(r) ==
    /\ ~env.power /\ faultCounters.free
    /\ Up(r) /\ \A p \in Replica : p < r => ~Up(p)
    /\ Crash(r) /\ Uncounted
MCPowerBack == faultCounters.free /\ PowerBack /\ Uncounted
MCLoseWrite(r) ==
    /\ FaultAllowed("loseWrite", LoseWriteLimit) /\ r \in FaultyReplicas
    /\ \E h \in rep[r].pw : LoseWrite(r, h)
    /\ Counted("loseWrite")
MCLoseHeaderWrite(r, k) ==
    /\ FaultAllowed("loseWrite", LoseWriteLimit) /\ r \in FaultyReplicas
    /\ LoseHeaderWrite(r, k) /\ Counted("loseWrite")
MCCorruptPrepare(r, s) ==
    /\ FaultAllowed("corrupt", CorruptLimit) /\ r \in FaultyReplicas
    /\ CorruptPrepare(r, s) /\ Counted("corrupt")
MCCorruptReply(r, c) ==
    /\ FaultAllowed("corrupt", CorruptLimit) /\ r \in FaultyReplicas
    /\ CorruptReply(r, c) /\ Counted("corrupt")
MCCutLink ==
    /\ FaultAllowed("cut", CutLimit)
    /\ \E l \in CutLinks : CutLink(l[1], l[2])
    /\ Counted("cut")
MCDiskHangs(r) ==
    /\ FaultAllowed("hang", HangLimit) /\ r \in FaultyReplicas
    /\ DiskHangs(r) /\ Counted("hang")
MCClockJump(r) ==
    /\ FaultAllowed("clock", ClockLimit) /\ r \in FaultyReplicas
    /\ ClockJump(r, 3) /\ Counted("clock")
MCClockLost(r) ==
    /\ FaultAllowed("clock", ClockLimit) /\ r \in FaultyReplicas
    /\ ClockLost(r) /\ Counted("clock")
MCTick == Allowed("tick", TickLimit) /\ Tick /\ Counted("tick")
MCTransfersExpire ==
    Allowed("transfer", TransferLimit) /\ TransfersExpire /\ Counted("transfer")
MCInstallBinary(r, b) ==
    Allowed("binary", BinaryLimit) /\ InstallBinary(r, b) /\ Counted("binary")

(***************************************************************************)
(* Specification                                                           *)
(***************************************************************************)
Faults ==
    \/ \E r \in Replica : \/ MCCrash(r) \/ MCLoseDisk(r) \/ MCPowerCrash(r) \/ MCLoseWrite(r)
                          \/ MCDiskHangs(r) \/ MCClockJump(r) \/ MCClockLost(r)
    \/ \E r \in Replica, k \in Sectors : MCLoseHeaderWrite(r, k)
    \/ \E r \in Replica, s \in Slots : MCCorruptPrepare(r, s)
    \/ \E r \in Replica, c \in Client : MCCorruptReply(r, c)
    \/ MCCutLink
    \/ MCPowerLoss
Surroundings ==
    \/ MCScheduled
    \/ \E r \in Replica : \/ MCPrepareAnonymous(r) \/ MCOnPulseTimeout(r)
                          \/ MCRestart(r) \/ MCClockSynced(r)
    \/ \E r, p \in Replica : MCRecover(r, p)
    \/ MCPowerBack \/ MCTick \/ MCTransfersExpire
    \/ \E r \in Replica, b \in {OldRelease, NewRelease} : MCInstallBinary(r, b)
    \/ \E c \in Client : \/ MCClientSend(c) \/ MCClientUpgrade(c)
                         \/ MCClientOnReply(c) \/ MCClientOnEviction(c)
                         \/ \E r \in Replica : MCClientPing(c, r)

MCInit == Init /\ faultCounters = InitCounters
MCNext ==
    \/ Surroundings
    \/ Faults
    \/ \E r \in Replica : Deliver(r) \/ Complete(r) \/ Timers(r) \/ Pulses(r) \/ MCSendExitView(r)
MCSpec == MCInit /\ [][MCNext]_mc_vars

(***************************************************************************)
(* State space                                                             *)
(***************************************************************************)
\* Only clients are interchangeable: the primary of a view is a function of the
\* replica's index.  Not for configurations with a prefix that names C1 or C2.
Symmetry == Permutations(Client)
\* The counters limit the exploration, they are not part of the state.  TLC goes on only from
\* the first path to a state, whatever that path has used up of the limits.  So a search with
\* this view is not exhaustive even if it ends (changelog.md, round 2).  Without the VIEW line
\* in the cfg it is.
View == <<vars, faultCounters.pos>>
StateConstraint ==
    /\ \A r \in Replica : rep[r].view <= MaxView /\ rep[r].op <= MaxOp
    /\ Cardinality(msgs) <= MaxMessages
\* Replaces StateConstraint to replay a schedule and nothing else
PrefixOnly == ~faultCounters.free

(***************************************************************************)
(* Structural invariants (see also MemoryConsistent in base.tla)           *)
(***************************************************************************)
CheckpointSequence == {0} \cup {CheckpointInterval - 1 + i * CheckpointInterval : i \in 0..MaxOp}
DiskConsistent ==
    \A r \in Replica :
        LET sb == disk[r].sb IN
        /\ sb.logView <= sb.view
        /\ IsValid(sb.vh[1]) /\ Len(sb.vh) <= Pipeline + 3
        /\ \A i \in 1..(Len(sb.vh) - 1) : sb.vh[i][1] > sb.vh[i + 1][1]
        /\ IF Checkpointing THEN sb.ckpt[1] \in CheckpointSequence ELSE sb.ckpt = Root
        /\ sb.smin <= sb.smax
\* A primary's pipeline is exactly its uncommitted suffix, linked by checksums
PipelineConsistent ==
    \A r \in Replica : IsPrimary(r) =>
        /\ {h[1] : h \in rep[r].pipe} = (rep[r].commitMax + 1)..rep[r].op
        /\ Cardinality(rep[r].pipe) <= Pipeline
        /\ ChainBetween(rep[r], Max(rep[r].commitMin, CkptOp(disk[r]) + 1), rep[r].op)
\* Every reference to a prepare is in the catalog
CatalogComplete ==
    /\ hist.exec \subseteq DOMAIN cat
    /\ \A r \in Replica, s \in Slots :
          IsValid(rep[r].hdr[s]) => rep[r].hdr[s] \in DOMAIN cat

(***************************************************************************)
(* Temporal properties that are checked on every step                      *)
(***************************************************************************)
SameDisk(r) == env'.inc[r] = env.inc[r]
DurableViewMonotonic ==
    [][\A r \in Replica : SameDisk(r) =>
          /\ disk'[r].sb.view >= disk[r].sb.view
          /\ disk'[r].sb.logView >= disk[r].sb.logView]_mc_vars
CheckpointMonotonic ==
    [][\A r \in Replica : SameDisk(r) => CkptOp(disk'[r]) >= CkptOp(disk[r])]_mc_vars
CommitMonotonic ==
    [][\A r \in Replica : (Up(r) /\ rep'[r].status # "down") =>
          /\ rep'[r].commitMin >= rep[r].commitMin
          /\ rep'[r].commitMax >= rep[r].commitMax]_mc_vars
\* The MC layer adds no behavior (expensive; for a small configuration)
BaseSteps == [][baseSpec!Next]_vars

(***************************************************************************)
(* Liveness (brief, section 5)                                             *)
(***************************************************************************)
\* Does the failure detector of backup b still get signals?  It counts heartbeats
\* (replica.zig:2431) and new prepares (2046); a pulse is a new prepare.
SignalsReach(b) ==
    LET p == Primary(rep[b].view) IN
    \/ HeartbeatsReach(b)
    \/ /\ IsPrimary(p) /\ rep[p].view = rep[b].view /\ Linked(p, b)
       /\ rep[p].pulse = "pending"
\* A backup votes to leave a view only after the signals have stopped
\* (replica.zig:1587-1631); in status view_change the vote is repeated (3751).
LiveSendExitView(r) ==
    /\ rep[r].status = "normal" => ~SignalsReach(r)
    /\ MCSendExitView(r)

LiveNext ==
    \/ Surroundings
    \/ Faults
    \/ \E r \in Replica : Deliver(r) \/ Complete(r) \/ Timers(r) \/ Pulses(r) \/ LiveSendExitView(r)

\* Weak fairness for every replica, separately for the three sources of events that
\* its loop serves (src/tigerbeetle/main.zig:592-593 replica.tick() and io.run_for_ns()):
\*  - every delivered message is handled.  Messages are handled in the order of arrival
\*    (replica.zig:1642-1676), so one kind cannot hold up another for ever, for example
\*    duplicates of an old view message a reply.  What gets lost is sent again: exit_view
\*    3739, join_view 3759, get_view 3774, repair 3795, prepare 3632, request
\*    client.zig:666;
\*  - every IO completes unless the disk hangs;
\*  - every timer that keeps running fires (replica.zig:1553-1580).
\* Pulses are a separate group, because they can go on for ever and must not stand in
\* for the other steps.  Nothing is claimed about faults, restarts, the return of the
\* power, clocks or new requests.
Fairness ==
    \A r \in Replica :
        /\ WF_mc_vars(MCOnRequest(r))
        /\ WF_mc_vars(DeliverLog(r))
        /\ WF_mc_vars(DeliverRepair(r))
        /\ WF_mc_vars(DeliverVotes(r))
        /\ WF_mc_vars(DeliverViews(r))
        /\ WF_mc_vars(MCOnPing(r))
        /\ WF_mc_vars(Complete(r))
        /\ WF_mc_vars(Timers(r) \/ LiveSendExitView(r))
        /\ WF_mc_vars(Pulses(r))
\* src/clients/c/tb_client/context.zig:457-459: the client's loop handles every message
ClientFairness == \A c \in Client : WF_mc_vars(ClientReceive(c))
LiveSpec == MCInit /\ [][LiveNext]_mc_vars /\ Fairness /\ ClientFairness

\* A view-change quorum that runs and is connected.  Not during a prefix or a power loss:
\* nothing is promised there.  Without the primary of the last view the bound MaxView
\* would end the view change, therefore it must be in the quorum and able to vote.
LastPrimaryVotes == rep[Primary(MaxView)].status # "recovering_head"
QuorumHealthy ==
    /\ Free /\ LastPrimaryVotes
    /\ \E Q \in SUBSET Replica :
          /\ Cardinality(Q) >= QuorumViewChange /\ Primary(MaxView) \in Q
          /\ \A r \in Q : Up(r) /\ ~env.hang[r]
          /\ \A p, r \in Q : p # r => Linked(p, r)
\* All replicas run and are connected
AllHealthy ==
    /\ Free /\ LastPrimaryVotes
    /\ \A r \in Replica : Up(r) /\ ~env.hang[r]
    /\ \A p, r \in Replica : p # r => Linked(p, r)
QuorumServing ==
    \E r \in Replica :
        /\ IsPrimary(r)
        /\ Cardinality({q \in Replica : /\ rep[q].status = "normal"
                                        /\ rep[q].view = rep[r].view}) >= QuorumReplication
ViewChangeCompletes == []<>(~QuorumHealthy) \/ []<>QuorumServing
\* Weaker: a cluster that violates it is stuck for good, not only until a missing replica
\* returns.  A violation is also one of ViewChangeCompletes.
ViewChangeCompletesWithAll == []<>(~AllHealthy) \/ []<>QuorumServing

Waiting == \E c \in Client : cli[c].st = "waiting"
LaterView(v) == \E r \in Replica : IsPrimary(r) /\ rep[r].view > v
PrimaryServesOrSteps ==
    \A v \in 1..(MaxView - 1) :
        (Waiting /\ QuorumHealthy /\ ~LaterView(v))
            ~> (~Waiting \/ LaterView(v) \/ ~QuorumHealthy)

MissingReply(r, c) == Free /\ Up(r) /\ rep[r].opened /\ c \in rep[r].replyFaulty
PeerHoldsReply(r, c) ==
    \E p \in Replica : /\ Peer(p, r) /\ rep[p].sess[c].h = rep[r].sess[c].h
                       /\ ReplyAvailable(p, c)
RepairableReply(r, c) == MissingReply(r, c) /\ PeerHoldsReply(r, c)
\* Implies RepairableReply(r, c) ~> ~RepairableReply(r, c) for every r and c.  With a
\* bounded workload both say the same, because only finitely many replies get lost; TLC
\* would need one liveness graph for every pair <<r, c>>.
RepliesEventuallyRepaired ==
    []<>(\A r \in Replica, c \in Client : ~RepairableReply(r, c))

\* The premises say something: each of these invariants must be violated
NeverWithoutPrimary == ~(QuorumHealthy /\ ~QuorumServing)
NeverAllWithoutPrimary == ~(AllHealthy /\ ~QuorumServing)
NeverWaiting == ~(Waiting /\ QuorumHealthy /\ ~LaterView(1))
NeverMissingReply == \A r \in Replica, c \in Client : ~RepairableReply(r, c)

\* The same for the interactions of the brief, section 3.1 (MC_hunt_interactions_*.cfg).
\* A prepare of the new view is on disk, but the superblock still has the old log_view
NeverCrashBeforeStored ==
    \A r \in Replica : rep[r].status = "down" =>
        \A s \in Slots : IsValid(disk[r].prep[s]) => disk[r].prep[s][2] <= disk[r].sb.logView
\* State sync waits for a step of a commit that cannot be interrupted
NeverSyncDuringCommit ==
    \A r \in Replica : rep[r].syncing = "canceling" => rep[r].cs \in {"idle", "start"}
\* A checkpoint and a view wait for the superblock at the same time
NeverCheckpointAndView == \A r \in Replica : Len(rep[r].sbq) < 2
\* A backup in status normal has a gap below its head
NeverGapBelowHead ==
    \A r \in Replica : IsBackup(r) =>
        \A op \in (CkptOp(disk[r]) + 1)..(rep[r].op - 1) : HeaderWithOp(rep[r], op) # NoHeader
\* A new primary has installed its log, has not started the view and votes again
NeverRetiredPrimary ==
    \A j \in JoinViews :
        ~(/\ j.logView < j.view /\ j.logView > 1 /\ Primary(j.logView) = j.from
          /\ ~\E x \in msgs : x.t = "view" /\ x.view = j.logView)

(***************************************************************************)
(* Values for the cfg files                                                *)
(***************************************************************************)
NoPrefix == <<>>
\* For RecoverViewOffset of base.tla: which view would be high enough? (D-5)
OffsetThree == 3
OffsetFour == 4
NoLinks == {}
\* All requests to replica 1 are lost, its own messages arrive (D-19)
RequestsToOne == {<<Nil, 1>>}
\* Replicas 0 and 1 cannot reach each other (D-20)
BetweenZeroAndOne == {<<0, 1>>, <<1, 0>>}
=============================================================================
