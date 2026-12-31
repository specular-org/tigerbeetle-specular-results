------------------------------- MODULE Cover -------------------------------
(* Trace.tla plus a record of the actions that were really taken, for coverage.py.  Some events *)
(* may also stand for a repetition that changes nothing ("Nothing" in Trace.tla).  Such a step  *)
(* does not count: an event counts only if it was explained and changed a variable of base.tla. *)
(* CoverStep is always TRUE, so the verdict about the trace is the one of Trace.cfg.            *)
EXTENDS Trace, TLC

ASSUME TLCSet(71, {})
CoverStep ==
    IF l' # l /\ vars' # vars /\ ev.name \notin TLCGet(71)
    THEN TLCSet(71, TLCGet(71) \cup {ev.name}) /\ PrintT("TAKEN " \o ev.name)
    ELSE TRUE
=============================================================================
