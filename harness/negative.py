#!/usr/bin/env python3
"""Shows that the trace spec compares what the traces contain.

  python3 harness/negative.py [<trace dir>] [--only REGEX] [--tries N] [--jobs N] [--list]

For every field that occurs in an event, one real value is changed, the trace is cut after this
event, and TLC has to reject it exactly there. Numbers are raised by one, lists lose an element and
get one more. The number 0 and the empty list are tested apart, because a comparison may only see
the difference between nothing and something. For every type of event, one event is left out, and
TLC has to reject the trace not later than at the next event of the same replica or client (or at
the event that receives its message, if it has only sent one).

One place is not enough: a flag may decide only in a special situation, and an event may do what the
next one does again. So every change is tried at up to --tries places until one is rejected. The
places come from different traces and situations: old value, name of the event, and the stages of
the replica before and after it. A change that is accepted everywhere is "NEVER REJECTED".

Exit status 0: there is none except those in EXPECTED.
"""
import argparse, collections, concurrent.futures, json, os, pathlib, re, shutil, subprocess, sys

here = pathlib.Path(__file__).resolve().parent
parser = argparse.ArgumentParser()
parser.add_argument("traces", type=pathlib.Path, nargs="?", default=here.parent / "traces")
parser.add_argument("--only", default=".", help="names of the fields, see --list")
parser.add_argument("--tries", type=int, default=60)
parser.add_argument("--jobs", type=int, default=40)
parser.add_argument("--limit", type=int, default=400, help="seconds for one TLC run")
parser.add_argument("--events", type=int, default=3000, help="only the first N events of a trace")
parser.add_argument("--work", type=pathlib.Path, default=here / "work" / "negative")
parser.add_argument("--list", action="store_true")
args = parser.parse_args()
spec = pathlib.Path(os.environ.get("SPEC_DIR", here.parent / "spec")).resolve()
runtime = os.environ.get("SPECULAR_ROOT", "/mnt/run/specular-home/runtime/09d09902058bec49")
lib = pathlib.Path(os.environ.get("TLA_LIB", runtime + "/lib"))

# Changes that no place can reject, with the reason
EXPECTED = {
    r"(replica|recovering)\.state/partial \[flip (True|False)\]":
        "the flag only allows differences (NotRemovedYet, ViewUpdateMatches in Trace.tla), it is "
        "no value of the code",
    r"replica\.state/(disk/|sync_)tables_missing \[\+1\]":
        "base.tla counts ops and not tables, so the spec compares only whether tables are missing "
        "(TablesMatch in Trace.tla)",
    r"event\.SendCommit \[leave out\]":
        "CommitExecute of base.tla adds the heartbeat already; others tell the backups nothing new",
    r"(down|recovering)\.state/disk/replies/\*/slot \[\+1\]":
        "no session in the memory names the slot; the snapshots of a running replica compare it",
    r"crash\.state/disk/checkpoint_blocks \[flip False\]":
        "the crash decides whether the write in flight has reached the disk",
    r"down\.state/disk/checkpoint_blocks \[flip False\]":
        "before OpenGrid the model does not know which blocks have arrived",
}
# Events that change nothing but the set of messages, and the events that receive them
RECEIVED = {"ResendPrepareOk": "OnPrepareOk", "SendCommit": "OnCommit"}


def leaves(value, path=()):
    """All (path, value) pairs below a value, lists and objects included."""
    yield path, value
    if isinstance(value, dict):
        for key, item in value.items():
            yield from leaves(item, path + (key,))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from leaves(item, path + (index,))


def field_name(event, path):
    """The name under which equal fields of different events are tested together."""
    text = "/".join("*" if isinstance(p, int) else p for p in path)
    if path[0] == "msg":
        return f"{event['name']}.{text}"
    if path[0] == "sent" and len(path) > 1:
        return f"sent.{event['sent'][path[1]]['command']}.{text}"
    if path[0] == "state":
        status = event["state"]["status"]
        kind = status if status in ("down", "recovering") else "replica"
        if event["name"].startswith("Client") and "disk" not in event["state"]:
            kind = "client"
        if event["name"] == "Crash":
            kind = "crash"
        return f"{kind}.{text}"
    return text


def changes_of(value, others):
    """Different values of the same kind."""
    if isinstance(value, bool):
        return [("flip", not value)]
    if isinstance(value, int):
        return [("+1" if value else "+1 from 0", value + 1)]
    if isinstance(value, str):
        return [("other", x) for x in sorted(others) if x != value][:1] or [("other", "other")]
    if isinstance(value, list):
        result = [("remove", value[:-1])] if value else []
        more = next((x for x in others if len(x) > len(value) and x[: len(value)] == value), None)
        if more is not None:
            result.append(("add" if value else "add to empty", more))
        return result
    return []


def scan(file):
    """The places of every field in one trace: at most `keep` for each situation."""
    keep = 4
    places = collections.defaultdict(list)
    values = collections.defaultdict(list)
    index = -1
    last = {}
    messages = {}
    for number, line in enumerate(file.open()):
        line = json.loads(line)
        if line["tag"] != "trace":
            continue
        index += 1
        if index >= args.events:
            break
        event = line["event"]
        state = event["state"]
        owner = event["client"] if event["name"].startswith("Client") else event["nid"]
        previous = last.get(owner)
        after = "/".join(str(state.get(x)) for x in ("status", "commit_stage", "syncing"))
        before = "" if previous is None else previous["after"] + " " + after
        if previous and previous["changes"] and previous["name"] not in RECEIVED:
            # `previous` changed the state; the trace without it ends with this event
            key = ("event." + previous["name"], "event", (previous["before"], event["name"]))
            if len(places[key]) < keep:
                places[key].append((index, str(file), number, (), previous["line"]))
        last[owner] = {
            "name": event["name"], "line": number, "before": before, "state": state, "after": after,
            "changes": previous is not None and previous["state"] != state,
        }
        message = event.get("msg", {})
        if event["name"] in RECEIVED:
            key = (RECEIVED[event["name"]], owner, message.get("op"), message.get("commit"))
            messages[key] = None if key in messages else (event["name"], number)      # sent twice?
        key = (event["name"], message.get("from"), message.get("op"), message.get("commit"))
        sent = messages.pop(key, None)
        if sent:
            places["event." + sent[0], "event", ""].append((index, str(file), number, (), sent[1]))
        for path, value in leaves(event):
            if not path or isinstance(value, dict):
                continue
            name = field_name(event, path)
            if len(values[name]) < 30 and value not in values[name]:
                values[name].append(value)
            old = str(value) if isinstance(value, (bool, str)) else ""
            kind = "empty" if value == [] or (value == 0 and value is not False) else "set"
            key = (name, kind, (old, event["name"], before))
            if len(places[key]) < keep and not (places[key] and places[key][-1][0] == index):
                places[key].append((index, str(file), number, path, value))
    return dict(places), dict(values)


def spread(situations):
    """All places, one of every situation at a time; early events (fast) and other traces first."""
    used = collections.Counter()
    rest = sorted((sorted(x, reverse=True) for x in situations.values()), key=lambda x: x[-1])
    while rest:
        for queue in rest:
            place = min(queue[-20:], key=lambda x: (x[0] + 100) * (1 + used[x[1]]))
            queue.remove(place)
            used[place[1]] += 1
            yield place
        rest = [x for x in rest if x]


def acks_that_follow(event, source):
    """A new primary acknowledges its pipeline to itself at once, one event after the other, and the
    trace spec looks ahead for them (SentNext). So the cut must not separate them."""
    result = []
    if event["name"] in ("PrimaryStartView", "OnPrepareOk"):
        for line in source:
            x = json.loads(line).get("event", {})
            if x.get("name") != "OnPrepareOk" or not x["nid"] == x["msg"]["from"] == event["nid"]:
                break
            result.append(line)
    return result


def run(job):
    number, (index, trace, line, path, value), new = job
    first = index + 1                                   # the event that TLC has to stop at
    with open(trace) as source:
        lines = [source.readline() for _ in range(line + 1)]
        event = json.loads(lines[-1])
        acks = acks_that_follow(event["event"], source)
    if path:
        target = event["event"]
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = new
    else:
        first = sum('"tag":"trace"' in x for x in lines[:value]) + 1
        del lines[value]
        index -= 1
    file = args.work / f"{number}.ndjson"
    with file.open("w") as out:
        out.writelines(lines[:-1])
        out.write(json.dumps(event) + "\n")
        out.writelines(acks)
    meta = args.work / f"{number}.meta"
    result = subprocess.run(
        ["timeout", str(args.limit), "java", "-Xmx3g", "-Xss64m", "-XX:+UseSerialGC",
         "-XX:TieredStopAtLevel=1", "-cp", f"{lib}/tla2tools.jar:{lib}/CommunityModules-deps.jar",
         "tlc2.TLC", "-workers", "1", "-metadir", str(meta), "-noGenerateSpecTE",
         "-config", "Trace.cfg", "Trace.tla"],
        cwd=spec, env={**os.environ, "JSON": str(file)}, capture_output=True, text=True)
    shutil.rmtree(meta, ignore_errors=True)
    file.unlink()
    text = result.stdout
    if result.returncode == 0 and "No error has been found" in text:
        return "accepted"
    reached = re.findall(r"^(?:/\\ )?l = (\d+)", text, re.M)
    at = int(reached[-1]) if reached else -1
    # 13 = no action explains the event; the others are evaluation errors, from malformed values
    if (result.returncode in (13, 75, 255) and min(first, index + 1) <= at <= index + 1
            and "StackOverflow" not in text):
        return "rejected"
    (args.work / f"{number}.log").write_text(text + result.stderr)
    return f"unclear(status={result.returncode},event={at} of {index + 1})"


# Every field with its places
places = collections.defaultdict(lambda: collections.defaultdict(list))
values = collections.defaultdict(list)
files = sorted(args.traces.glob("*.ndjson"), key=lambda x: -x.stat().st_size)
with concurrent.futures.ProcessPoolExecutor(args.jobs) as pool:
    for file_places, file_values in pool.map(scan, files):
        for (name, kind, situation), found in file_places.items():
            places[name, kind][situation].extend(found)
        for name, found in file_values.items():
            values[name].extend(x for x in found if x not in values[name])

# Every change of a field with its places in the order in which they are tried
groups = collections.defaultdict(list)
for (name, kind), situations in sorted(places.items()):
    if not re.search(args.only, name):
        continue
    for place in spread(situations):
        if kind == "event":
            groups[name, "leave out"].append((place, None))
        else:
            for change, new in changes_of(place[4], values[name]):
                old = f" {place[4]}" if isinstance(place[4], bool) else ""
                if len(groups[name, change + old]) < 5000:
                    groups[name, change + old].append((place, new))
groups = {key: found[: args.tries] for key, found in groups.items() if found}
if args.list:
    for (name, change), found in groups.items():
        print(f"{name} [{change}]: {len(found)} places")
    sys.exit()

shutil.rmtree(args.work, ignore_errors=True)
args.work.mkdir(parents=True)
tried = collections.Counter()
accepted = collections.defaultdict(list)
rejected = {}
unclear = []
number = 0
with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
    width = 1
    while True:
        open_groups = [x for x in groups if x not in rejected and tried[x] < len(groups[x])]
        if not open_groups:
            break
        jobs = []
        for key in open_groups:
            for place, new in groups[key][tried[key]: tried[key] + width]:
                number += 1
                jobs.append((key, (number, place, new)))
            tried[key] += width
        for (key, job), verdict in zip(jobs, pool.map(run, [job for _, job in jobs])):
            _, (index, trace, _, path, value), new = job
            where = f"{pathlib.Path(trace).stem}:{index + 1} {'/'.join(map(str, path))}: " \
                    f"{json.dumps(value)[:60]} -> {json.dumps(new)[:60]}"
            if verdict == "rejected":
                rejected.setdefault(key, where)
            elif verdict == "accepted":
                accepted[key].append(where)
            else:
                unclear.append(f"{key[0]} [{key[1]}] {where}: {verdict}")
        print(f"  {len(jobs)} runs, {len(groups) - len(rejected)} of {len(groups)} changes "
              "not rejected yet", file=sys.stderr, flush=True)
        width = min(width * 3, 27)

for key, found in sorted(accepted.items()):
    if key in rejected:
        print(f"rejected after {len(found)} other places: {key[0]} [{key[1]}] {rejected[key]}")
unexpected = 0
for key in sorted(groups):
    if key in rejected:
        continue
    text = f"{key[0]} [{key[1]}]"
    reason = next((x for pattern, x in EXPECTED.items() if re.fullmatch(pattern, text)), None)
    unexpected += reason is None
    print(f"NEVER REJECTED ({len(accepted[key])} places): {text}"
          f"{'' if reason is None else ' - as expected: ' + reason}")
    for where in accepted[key][:2] if reason is None else []:
        print(f"    {where}")
for text in unclear:
    print("unclear:", text)
print(f"{len({name for name, _ in groups})} fields and events, {len(groups)} kinds of changes, "
      f"{number} runs: {len(rejected)} rejected, {len(groups) - len(rejected)} never "
      f"({unexpected} of them unexpected)")
sys.exit(1 if unexpected else 0)
