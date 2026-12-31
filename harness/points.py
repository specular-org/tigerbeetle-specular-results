#!/usr/bin/env python3
"""Lists all trace points of patches/instrumentation.patch: the table in INSTRUMENTATION.md.

  python3 harness/points.py

For each point: the event, file:line in the patched tree, the line of the original source that it
stands in front of, and the function. The source tree is only read, and it does not matter whether
the patch is applied there. If you have changed the instrumentation in the tree, run save.sh before.
"""
import os
import pathlib
import re
import subprocess
import tempfile

HARNESS = pathlib.Path(__file__).resolve().parent
PATCH = HARNESS / "patches" / "instrumentation.patch"
BASE = (HARNESS / "patches" / "BASE").read_text().strip()
ARTIFACT = os.environ.get("TIGERBEETLE_SOURCE", "/mnt/run/tigerbeetle")

# Calls that open an event under a fixed name
EVENTS = {
    "begin_crash": "Crash", "begin_recover": "Recover", "begin_client_ping_evict": "ClientPing",
    "tla_begin_send": "ClientSend", "tla_begin_evict": "OnRequest",
}
# Calls that open no event
HELPERS = {
    "cluster_start": "new file", "finish": "end of the file", "flush": "write the open event now",
    "amend": "add arguments to the open event", "enter": "partial: remember the depth",
    "raise": "partial: one level deeper", "hold": "hold events back",
    "release_held": "open the events held back", "write_lost": "the write is lost",
    "tla_sent": "message sent",
}
NAMED = ("begin", "begin_at", "begin_client", "begin_damage")        # the name is an argument


patch = PATCH.read_text()
with tempfile.TemporaryDirectory() as directory:
    tree = pathlib.Path(directory)
    names = re.findall(r"^\+\+\+ b/(.*)$", patch, re.M)
    for name in names:
        original = subprocess.run(["git", "-C", ARTIFACT, "show", f"{BASE}:{name}"],
                                  capture_output=True, check=True).stdout
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_bytes(original)
    subprocess.run(["git", "apply", str(PATCH)], cwd=tree, check=True)
    lines = {name: (tree / name).read_text().splitlines() for name in names}


def function(name, number):
    for line in reversed(lines[name][:number]):
        found = re.match(r"\s*(?:pub )?(?:inline )?fn (\w+)", line)
        if found:
            return found.group(1)
    return "?"


rows = []
name = old = new = None
for line in patch.splitlines():
    if line.startswith("+++ b/"):
        name = line[6:]
    elif line.startswith("@@"):
        old, new = map(int, re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)", line).groups())
    elif line.startswith(("diff ", "index ", "--- ")) or name is None:
        continue
    elif line.startswith("+"):
        for call in re.findall(r"\btla\.(\w+)\(|\b(?:self\.)(tla_\w+)\(", line):
            call = call[0] or call[1]
            if call in NAMED:
                # The name may be in one of the next lines.
                event = re.search(r'"([A-Z]\w+)"', " ".join(lines[name][new - 1:new + 4])).group(1)
            else:
                event = EVENTS.get(call) or (call in HELPERS and f"({HELPERS[call]})")
            inside = function(name, new)
            if event and not inside.startswith("tla_"):
                rows.append((event, name.removeprefix("src/"), new, old, inside))
        new += 1
    elif line.startswith("-"):
        old += 1
    else:
        old += 1
        new += 1

print("| Event | Patched tree | Original | Function |\n|---|---|---|---|")
for event, name, number, before, inside in sorted(rows, key=lambda x: (x[0].startswith("("), x)):
    text = event if event.startswith("(") else f"`{event}`"
    print(f"| {text} | `{name}:{number}` | {before} | `{inside}` |")
