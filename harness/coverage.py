#!/usr/bin/env python3
"""Validates the traces with the current trace spec and counts the actions of base.tla they cover.

  python3 harness/coverage.py [--only REGEX] [--jobs N] [--limit SECONDS]

An action counts if an event with its name was explained and changed the state, in a trace that the
spec accepts from the first event to the last. Rejected and incomplete traces count for nothing.
The script prints a verdict for every trace, then for every action the number of accepted traces
that cover it, and the first line for trace-coverage.md. The table is also written to coverage.tsv.
With --only it prints the same for these traces and leaves coverage.tsv as it is.
Exit status 0: all traces are accepted and all findings violate the invariant they are known for.
"""
import argparse
import collections
import concurrent.futures
import glob
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time

HARNESS = pathlib.Path(__file__).resolve().parent
SPEC = HARNESS.parent / "spec"
TRACES = HARNESS.parent / "traces"

# The denominator: all actions of base.tla that have a counterpart in the code, in the order of
# instrumentation-spec.md, section 2.
ACTIONS = """
OnRequest OnPulseTimeout PrepareUpgrade OnPrepare OnPrepareOk ResendPrepareOk OnCommit SendCommit
OnAbdicateTimeout ClockSynced ClockLost
WritePrepareDone WriteHeaderDone ReadPrepareFails RepairFromPipeline RecoverFix
SuperblockDone CommitStart CommitExecute CommitCheckpointDurable CommitCompact CommitCheckpointData
CommitIdle
OnHeaders OnRepair OnJournalRepairTimeout
SendExitView OnExitViewQuorum JumpView ResendJoinView OnJoinViewQuorum PrimaryStartView OnGetView
OnView
SyncCancelDone OpenGrid BlocksWritten RepairTable SyncTablesDone RepairReply ReadReplyFails
ReplyWriteDone
Advertise OnPing
Crash Restart Recover
ClientSend ClientOnReply ClientOnEviction ClientPing
""".split()
# Actions without a counterpart, with the reasons in trace-coverage.md and section 2.11.
EXCLUDED = """
PrepareAnonymous CutLink LoseWrite LoseHeaderWrite DiskHangs PowerLoss PowerBack CorruptPrepare
CorruptReply LoseDisk Tick ClockJump TransfersExpire InstallBinary ClientUpgrade PulseStart PulseOk
PulseCommit
""".split()
# Runs that violate an invariant of the model: traces/findings/.
FINDINGS = {"recover_old_vote": "CommittedOpSurvives", "wal_lost_write": "CommittedOpSurvives"}

parser = argparse.ArgumentParser()
parser.add_argument("--only", default=".", help="only traces whose names match this expression")
parser.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 4) * 2 // 3))
parser.add_argument("--limit", type=int, default=900, help="seconds for one trace")
args = parser.parse_args()


def library():
    """The directory with tla2tools.jar and CommunityModules-deps.jar."""
    candidates = [os.environ.get("TLA_LIB"), os.environ.get("SPECULAR_ROOT", "") + "/lib"]
    candidates += sorted(glob.glob("/mnt/run/specular-home/runtime/*/lib"))
    for path in candidates:
        if path and os.path.exists(path + "/tla2tools.jar"):
            return path
    sys.exit("tla2tools.jar not found, set TLA_LIB")


def actions_of_model():
    """The names of the actions in Next of base.tla."""
    text = (SPEC / "base.tla").read_text()
    groups = {"ReplicaStep": "(r)", "ClientStep": "(c)", "FaultStep": "", "Next": ""}
    names = set()
    for name, parameter in groups.items():
        start = text.index(f"\n{name}{parameter} ==")
        body = text[start:text.index("\n\n", start)].split("==", 1)[1]
        # without comments and without the sets of the quantifiers
        body = re.sub(r"\\\*.*|\\in \w+", "", body)
        names |= set(re.findall(r"\b[A-Z]\w+", body))
    return {x for x in names - set(groups) if re.search(rf"^{x}(\(.*\))? ==", text, re.M)}


def validate(trace):
    lines = trace.read_text().splitlines()
    events = sum(line.startswith('{"tag":"trace"') for line in lines)
    if lines[-1] != f'{{"tag":"end","events":{events}}}':
        return trace, "INCOMPLETE", events, 0, set(), "the last line is missing"
    log = work / (trace.stem + ("-finding" if trace.parent != TRACES else "") + ".txt")
    start = time.time()
    with log.open("w") as out:
        status = subprocess.run(
            ["timeout", str(args.limit), "java", "-Xmx4g", "-Xss16m", "-XX:+UseParallelGC",
             "-XX:ParallelGCThreads=2", f"-DTLA-Library={SPEC}",
             "-cp", f"{lib}/tla2tools.jar:{lib}/CommunityModules-deps.jar", "tlc2.TLC",
             "-workers", "1", "-metadir", str(work / (log.stem + ".states")), "-noGenerateSpecTE",
             "-config", "Cover.cfg", "Cover.tla"],
            cwd=work, env={**os.environ, "JSON": str(trace)}, stdout=out,
            stderr=subprocess.STDOUT).returncode
    text = log.read_text()
    seconds = round(time.time() - start)
    if status == 0 and "No error has been found" in text:
        return trace, "ACCEPTED", events, seconds, set(re.findall(r"TAKEN (\w+)", text)), ""
    reached = re.findall(r"^/\\ l = (\d+)", text, re.M)
    reason = re.search(r"^Error: (Invariant \w+ is violated|.*)", text, re.M)
    reason = reason.group(1) if reason else f"exit status {status}"
    # In the last state l is the number of the next event: the first one that no action explains,
    # or the one after the event whose step has violated the invariant.
    event = int(reached[-1]) - reason.startswith("Invariant") if reached else "?"
    if trace.parent != TRACES and reason == f"Invariant {FINDINGS.get(trace.stem)} is violated":
        return trace, "EXPECTED", events, seconds, set(), f"{reason} at event {event}"
    kept = HARNESS / "work" / "rejected" / log.name
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_text(text)
    return (trace, "REJECTED", events, seconds, set(),
            f"{reason.rstrip('.')} at event {event} ({kept})")


lib = library()
listed, model = set(ACTIONS) | set(EXCLUDED), actions_of_model()
if listed != model:
    print("warning: ACTIONS and EXCLUDED differ from Next in base.tla:", sorted(listed ^ model))

names = sorted(TRACES.glob("*.ndjson")) + sorted(TRACES.glob("findings/*.ndjson"))
names = [x for x in names if re.search(args.only, x.stem)]
if not names:
    sys.exit("no trace has such a name")
names.sort(key=lambda x: -x.stat().st_size)
covered = collections.defaultdict(list)
unexpected = 0
with tempfile.TemporaryDirectory() as directory:
    work = pathlib.Path(directory)
    (work / "Cover.tla").write_text((HARNESS / "Cover.tla").read_text())
    (work / "Cover.cfg").write_text(
        (SPEC / "Trace.cfg").read_text() + "\nACTION_CONSTRAINT\n    CoverStep\n")
    with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
        for job in concurrent.futures.as_completed([pool.submit(validate, x) for x in names]):
            trace, verdict, events, seconds, taken, reason = job.result()
            name = str(trace.relative_to(TRACES))
            if trace.parent != TRACES:
                unexpected += verdict != "EXPECTED"
            else:
                unexpected += verdict != "ACCEPTED"
                for action in taken:
                    covered[action].append((events, trace.stem))
            print(f"{verdict:10} {name}  {events} events, {seconds} s  {reason}", flush=True)

print()
table = ["action\taccepted traces\tnames, the shortest traces first\n"]
for action in ACTIONS:
    found = [name for _, name in sorted(covered[action])]
    print(f"{action:24} {len(found):3}  {', '.join(found[:4])}")
    table.append(f"{action}\t{len(found)}\t{' '.join(found)}\n")
others = sorted(set(covered) - set(ACTIONS))
print("events outside of the denominator:", ", ".join(others))
count = sum(bool(covered[action]) for action in ACTIONS)
percent = 100 * count / len(ACTIONS)
if args.only == ".":
    (HARNESS / "coverage.tsv").write_text("".join(table))
    print(f"\nReal coverage: {count}/{len(ACTIONS)} ({percent:.1f}%)"
          + ("" if percent >= 90 else " - below the 90% target"))
else:
    print(f"\n{count} of {len(ACTIONS)} actions in the accepted ones of these traces")
sys.exit(1 if unexpected else 0)
