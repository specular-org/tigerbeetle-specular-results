#!/usr/bin/env python3
"""tb_client_deinit() never returns when stop() lands between the two steps of Signal.on_event().

Compiles test_bugCR-D-33_close_hang.c against an unmodified libtb_client and runs it in two ways:

  public API         Many processes open a client, submit, and close. Nothing else.
  controlled timing  gdb pauses the client's IO thread at one instruction of on_event(), lets the
                     closing thread run tb_client_deinit() up to pthread_join(), then detaches.
                     Only the thread schedule is chosen. No memory, register or code is changed.
                     The IO thread is paused either before, between, or after the two steps:
                       1. load `listening`
                       2. compare-and-swap `event_state` from `notified`

usage:
  test_bugCR-D-33_close_hang.py --library <libtb_client.so|.a> --include <dir with tb_client.h>
      [--trials 20] [--processes 48] [--seconds 30] [--submitters 0] [--hold 20]
      [--address <host:port of a running cluster>] [--only timing|stress]
      [--python-site <dir with the tigerbeetle Python package>]

With --python-site, controlled timing is also applied to `await client.close()` of that package.

x86_64 Linux, gcc and gdb. The library can come from `zig build clients:c`, or from the published
language packages. Exit status: 0 = no close hung, 1 = at least one close hung, 2 = no close hung,
but not all trials ran as intended.
"""
import argparse
import concurrent.futures
import hashlib
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCE = os.path.join(HERE, "test_bugCR-D-33_close_hang.c")
PYTHON_CLIENT = os.path.join(HERE, "test_bugCR-D-33_python_client.py")
TRIAL_WAIT_SECONDS = 10  # The IO thread polls every 10 ms, a normal close takes about 100 ms.

GDB_SCRIPT = r'''
import gdb, os

# Machine code of the two steps, and the offsets at which the IO thread is paused.
VARIANTS = {
    # on_event() as released: load `listening`, then consume the notification.
    "load, then compare-and-swap": (
        "0fb64e65" "31c0" "f6c101" "0f94c0" "8d1440" "b002" "f00fb05664",
        {"before": 0, "between": 17, "after": 22}),
    # on_event() with the suggested fix: consume the notification, then load `listening`.
    "compare-and-swap, then load": (
        "f00fb04e64" "0f9545f7" "0f95c1" "84c9" "753d" "4883c6f8" "0fb6466d" "a801",
        {"before": 0, "between": 20, "after": 24}),
}
STATES = ["running", "waiting", "notified", "shutdown"]

gdb.execute("set pagination off")
gdb.execute("set confirm off")
gdb.execute("set breakpoint pending on")
gdb.execute("tbreak tb_client_init", to_string=True)
gdb.execute("run", to_string=True)
inferior = gdb.selected_inferior()
closer = gdb.selected_thread()
before = {thread.num for thread in inferior.threads()}
gdb.execute("finish", to_string=True)
io, = [thread for thread in inferior.threads() if thread.num not in before]  # Started by init.

image = os.environ["IMAGE"]
mappings = [line.split() for line in open(f"/proc/{inferior.pid}/maps") if line.rstrip().endswith(image)]
data = open(image, "rb").read()
found = [(name, data.find(bytes.fromhex(code)), offsets) for name, (code, offsets) in VARIANTS.items()
         if data.count(bytes.fromhex(code)) == 1]
assert len(found) == 1, "on_event() not found in " + image
order, offset, offsets = found[0]
for addresses, permissions, file_offset, *_ in mappings:
    start, end = (int(address, 16) for address in addresses.split("-"))
    if "x" in permissions and 0 <= offset - int(file_offset, 16) < end - start:
        entry = start + offset - int(file_offset, 16)
pause = entry + offsets[os.environ["PAUSE"]]

at_pause = gdb.Breakpoint(f"*{pause:#x}")
at_close = gdb.Breakpoint("tb_client_deinit")

# Whichever of the two threads arrives first is held there until the other one arrives.
gdb.execute("continue", to_string=True)
first = gdb.selected_thread()
assert first.num in (io.num, closer.num)
gdb.execute("set scheduler-locking on")
(closer if first.num == io.num else io).switch()
gdb.execute("continue", to_string=True)
assert (at_pause.hit_count, at_close.hit_count) == (1, 1)

io.switch()
assert int(gdb.parse_and_eval("(unsigned long)$pc")) == pause
completion = int(gdb.parse_and_eval("(unsigned long)$rsi"))
if order == "compare-and-swap, then load" and os.environ["PAUSE"] != "before":
    completion += 8  # The register was already moved from the completion to the signal.
def state():
    event_state, listening = inferior.read_memory(completion + 0x64, 2)
    return f"event_state={STATES[ord(event_state)]} listening={bool(ord(listening))}".lower()
print("order in on_event():", order)
print("IO thread paused at:", gdb.execute("x/i $pc", to_string=True).split(":", 1)[1].strip(), "|", state())

closer.switch()
gdb.execute("tbreak pthread_join", to_string=True)
gdb.execute("continue", to_string=True)
assert "pthread_join" in gdb.selected_frame().name()
print("closing thread ran tb_client_deinit() up to: pthread_join |", state())

gdb.execute("delete")
gdb.execute("set scheduler-locking off")
gdb.execute("detach", to_string=True)
print("both threads released, debugger detached")
gdb.flush()
'''

SCHEDULE = ("order in", "IO thread paused", "closing thread ran", "both threads")
OUTCOME = ("tb_client_deinit():", "client.close():", "Timeout (", "Thread 0x", "  File ")


def compile_harness(library, include, directory):
    binary = os.path.join(directory, "close_hang")
    command = ["gcc", "-O2", "-g", "-Wall", "-o", binary, SOURCE, "-I", include, library]
    if library.endswith(".so"):
        command += ["-Wl,-rpath," + os.path.dirname(library)]
    subprocess.run(command + ["-lpthread", "-lm"], check=True)
    return binary


def controlled_trial(command, image, pause, script):
    # The program outlives gdb and holds the pipe open, so this returns once the program is done.
    result = subprocess.run(
        ["timeout", "-k", "5s", "60s", "gdb", "-q", "-batch", "-nx", "-x", script, "--args", *command],
        env={**os.environ, "IMAGE": image, "PAUSE": pause, "DEBUGINFOD_URLS": ""},
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    # Lines of gdb and of the program can arrive in either order.
    lines = result.stdout.splitlines()
    schedule = [line for line in lines if line.startswith(SCHEDULE)]
    outcome = [line for line in lines if line.startswith(OUTCOME)]
    returned = any("(): returned" in line for line in outcome)
    hung = any("NEVER RETURNED" in line or line.startswith("Timeout (") for line in outcome)
    if len(schedule) != len(SCHEDULE) or returned == hung:
        return None, lines
    return hung, schedule + outcome


def controlled_timing(pool, name, command, image, trials, script):
    """Starts all trials. Returns a function that waits for them and returns (hung, not measured)."""
    started = {pause: [pool.submit(controlled_trial, command, image, pause, script) for _ in range(trials)]
               for pause in ("before", "between", "after")}

    def report():
        hung_total = broken_total = 0
        for pause, trial_futures in started.items():
            results = [future.result() for future in trial_futures]
            broken = [lines for hung, lines in results if hung is None]
            hung = [lines for hung, lines in results if hung]
            example = (hung or [lines for hung, lines in results if hung is False] or [[]])[0]
            print(f"[controlled timing] {name}, IO thread paused {pause} the two steps: "
                  f"{len(hung)}/{trials - len(broken)} closes hung")
            for line in example:
                print("    " + line)
            if broken:
                print(f"    {len(broken)} trials did not run as intended, first one:")
                print("\n".join("    | " + line for line in broken[0]))
            hung_total += len(hung)
            broken_total += len(broken)
        return hung_total, broken_total
    return report


def public_api(pool, binary, options):
    workload = (f"{options.submitters} threads submit while another closes"
                if options.submitters else "one thread submits, then closes")
    if options.address:
        workload += f", connected to {options.address}"
    limit = options.seconds + options.hold + 30
    command = ["timeout", "-k", "5s", f"{limit}s", binary, "stress", str(options.processes),
               str(options.seconds), str(options.hold), str(options.submitters)]
    if options.address:
        command.append(options.address)
    future = pool.submit(subprocess.run, command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)

    def report():
        result = future.result()
        print(f"[public API] {options.processes} processes, {options.seconds} s, {workload}")
        print("".join("    " + line + "\n" for line in result.stdout.splitlines()), end="")
        return int(result.returncode == 1), int(result.returncode not in (0, 1))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--library", required=True)
    parser.add_argument("--include", required=True)
    parser.add_argument("--trials", type=int, default=20)
    parser.add_argument("--processes", type=int, default=48)
    parser.add_argument("--seconds", type=int, default=30)
    parser.add_argument("--submitters", type=int, default=0)
    parser.add_argument("--hold", type=int, default=20)
    parser.add_argument("--address")
    parser.add_argument("--only", choices=("timing", "stress"))
    parser.add_argument("--python-site")
    options = parser.parse_args()

    library = os.path.realpath(options.library)
    with open(library, "rb") as file:
        print(f"library: {library}\n  sha256 {hashlib.sha256(file.read()).hexdigest()}", flush=True)

    # Everything runs at the same time. Most of it is waiting.
    with tempfile.TemporaryDirectory() as directory, concurrent.futures.ThreadPoolExecutor(20) as pool:
        binary = compile_harness(library, options.include, directory)
        script = os.path.join(directory, "pause.py")
        with open(script, "w") as file:
            file.write(GDB_SCRIPT)

        reports = []
        if options.only != "timing":
            reports.append(public_api(pool, binary, options))
        if options.only != "stress":
            image = library if library.endswith(".so") else os.path.realpath(binary)
            command = [binary, "once", str(TRIAL_WAIT_SECONDS)]
            reports.append(controlled_timing(pool, "C program", command, image, options.trials, script))
            if options.python_site:
                site = os.path.realpath(options.python_site)
                image = os.path.join(site, "tigerbeetle/lib/x86_64-linux-gnu.2.27/libtb_client.so")
                command = [sys.executable, "-I", PYTHON_CLIENT, site, str(TRIAL_WAIT_SECONDS)]
                reports.append(controlled_timing(pool, "Python client", command, image, options.trials, script))
        hung, broken = map(sum, zip(*[report() for report in reports]))

    if hung:
        print("RESULT: at least one close never returned")
    elif broken:
        print("RESULT: not all trials ran as intended")
    else:
        print("RESULT: every close returned")
    sys.exit(1 if hung else 2 if broken else 0)


if __name__ == "__main__":
    main()
