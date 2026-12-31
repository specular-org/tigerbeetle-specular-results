#!/usr/bin/env python3
"""A replica aborts when the file at its binary path fills its read buffer, instead of rejecting it.

The buffer is 64 MiB for a production build on Linux and 128 MiB for a debug build. A smaller
invalid file is logged and ignored, and the replica keeps serving. A file of the size of the buffer
or larger hits an assertion.

Black box: only the public command line (format, start, repl) and the documented upgrade step, which
is to `mv` another file over the binary. No source change, no injected state, no timing help.

Every swap trial has its own control: the running replica first gets a file that is one byte smaller
than the buffer. It has to reject that file and keep serving. Then the same process gets the larger
file. The trials of a case run one after the other on the same data files: after an abort the good
binary is put back and the replica is restarted, like an operator would do.

Build the revision under test (about two minutes), outside of any shared checkout:
    git clone --shared --no-checkout /mnt/run/tigerbeetle src
    git -C src checkout --detach aea893f0298328321d57015d84717082358c2d2d
    (cd src && /mnt/run/tigerbeetle/zig/zig build -Drelease --cache-dir ../cache \
        --global-cache-dir ../gcache --prefix ../out/install)

Run (about one minute):
    python3 test_bugCR-D-31_oversized_binary_aborts_replica.py \
        --tigerbeetle out/install/bin/tigerbeetle --work /some/disk/with/direct-io

Exit status: 0 = every file was rejected and the replicas kept serving (fixed),
             1 = defect reproduced, 2 = a control failed or the setup did not work (no conclusion).
"""
import argparse
import concurrent.futures
import os
import re
import resource
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

START_TIMEOUT = 60  # Seconds until a replica listens; generous because the disk may be busy.
SWAP_WAIT = 30  # Upper bound for a busy disk; the replica checks its binary every second.
CLIENT_TIMEOUT = 4
CLIENT_TIMEOUT_DEAD = 2  # Nobody listens at the address.

REJECTED = "binary does not contain valid multiversion data"


def free_ports(count):
    sockets = [socket.socket() for _ in range(count)]
    for s in sockets:
        s.bind(("127.0.0.1", 0))
    ports = [s.getsockname()[1] for s in sockets]
    for s in sockets:
        s.close()
    return ports


def buffer_size(tigerbeetle):
    """The size of the read buffer, from the public `version --verbose`."""
    text = subprocess.run([tigerbeetle, "version", "--verbose"], capture_output=True, text=True,
                          timeout=60, stdin=subprocess.DEVNULL).stdout
    base = int(re.search(r"multiversion_binary_platform_size_max=(\d+)", text).group(1))
    mode = re.search(r"build\.mode=.*?(\w+)\s*$", text, re.M).group(1)
    commit = re.search(r"git_commit=\W*([0-9a-f]{40})", text)
    return base * (1 if mode == "ReleaseSafe" else 2), mode, commit.group(1) if commit else "?"


def format_data_files(args):
    """`tigerbeetle format`, once for each kind of replica. The trials start from sparse copies.

    A formatted data file is 1 GiB of mostly zeros, which is slow on a disk. So format it in memory;
    this needs --development, because there is no Direct I/O. The bytes are the same. The replicas
    run on the disk, and without that flag.
    """
    args.formatted = {}
    os.makedirs(f"{args.work}/formatted", exist_ok=True)
    with tempfile.TemporaryDirectory(dir="/dev/shm") as memory:
        for index, count in ((0, 1), (0, 3), (1, 3), (2, 3)) if args.cluster else ((0, 1),):
            path = args.formatted[index, count] = f"{args.work}/formatted/{index}_{count}"
            subprocess.run([args.tigerbeetle, "format", "--development", "--cluster=0",
                            f"--replica={index}", f"--replica-count={count}", f"{memory}/data"],
                           check=True, capture_output=True, timeout=90, stdin=subprocess.DEVNULL)
            subprocess.run(["cp", "--sparse=always", f"{memory}/data", path], check=True)
            os.remove(f"{memory}/data")


class Replica:
    def __init__(self, args, directory, index, ports, log):
        self.path = os.path.join(directory, f"host{index}", "tigerbeetle")  # One "host" each.
        self.data = os.path.join(directory, f"host{index}", "0.tigerbeetle")
        self.addresses = ",".join(str(p) for p in ports)
        self.log_path = log
        self.process = None
        self.original = args.tigerbeetle
        os.makedirs(os.path.dirname(self.path))
        subprocess.run(["cp", "--sparse=always", args.formatted[index, len(ports)], self.data],
                       check=True, timeout=60)

    def start(self):
        with open(self.log_path, "ab") as log:
            self.process = subprocess.Popen(
                [self.path, "start", f"--addresses={self.addresses}", "--cache-grid=64MiB",
                 self.data], stdout=log, stderr=log, stdin=subprocess.DEVNULL)

    def log(self):
        with open(self.log_path, errors="replace") as f:
            return f.read()

    def wait_listening(self, offset=0):
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            if "listening on" in self.log()[offset:]:
                return True
            if self.process.poll() is not None:
                return False
            time.sleep(0.05)
        return False

    def restore_binary(self):
        shutil.copy2(self.original, self.path + "-new")
        os.rename(self.path + "-new", self.path)

    def replace_binary(self, source):
        """The documented upgrade step: put the file on the same file system, then mv."""
        os.rename(source, self.path)

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.kill()
            self.process.wait()


def client(tigerbeetle, replica, command, timeout=CLIENT_TIMEOUT):
    try:
        result = subprocess.run([tigerbeetle, "repl", "--cluster=0",
                                 f"--addresses={replica.addresses}", f"--command={command}"],
                                capture_output=True, text=True, timeout=timeout,
                                stdin=subprocess.DEVNULL)
        return result.returncode == 0, result.stdout + result.stderr
    except subprocess.TimeoutExpired:
        return False, "timeout"


def make_file(path, size=None, source=None):
    if source:
        shutil.copyfile(source, path)
        if size:
            os.truncate(path, size)  # Zeros after the last section: the binary still runs.
    else:
        with open(path, "wb") as f:
            f.truncate(size)
    os.chmod(path, 0o755)


def resolve(binary, lines):
    """The replica cannot symbolize its trace, because its file was replaced. Use the original."""
    addresses = [re.search(r"(0x[0-9a-f]+) in \?\?\?", line) for line in lines]
    before = [hex(int(m.group(1), 16) - 1) for m in addresses if m]  # Step back into the call.
    if not before:
        return lines
    try:
        output = subprocess.run(["addr2line", "-f", "-e", binary, *before], capture_output=True,
                                text=True, timeout=90).stdout.split("\n")
    except (OSError, subprocess.TimeoutExpired):
        return lines
    names = iter(zip(output[0::2], output[1::2]))
    return [f"{m.group(1)} in {' ('.join(next(names))})" if m else line
            for m, line in zip(addresses, lines)]


def describe(process):
    code = process.poll()
    if code is None:
        return "alive"
    return f"killed by {signal.Signals(-code).name}" if code < 0 else f"exit {code}"


def swap(args, case, directory, replicas, size=None, source=None):
    """Replaces the binary of every replica, then waits until each one rejected it or died."""
    for i in range(len(replicas)):
        make_file(f"{directory}/new{i}", size, source)
    offsets = [len(r.log()) for r in replicas]
    begin = time.monotonic()
    for i, r in enumerate(replicas):
        r.replace_binary(f"{directory}/new{i}")
    while time.monotonic() - begin < SWAP_WAIT:
        if all(r.process.poll() is not None or REJECTED in r.log()[o:]
               for r, o in zip(replicas, offsets)):
            break
        time.sleep(0.02)
    seconds = time.monotonic() - begin
    logs = [r.log()[o:] for r, o in zip(replicas, offsets)]
    states = [describe(r.process) for r in replicas]
    alive = "alive" in states
    for _ in range(3 if alive else 1):  # The machine may be busy.
        found, text = client(args.tigerbeetle, replicas[0], "lookup_accounts id=1;",
                             CLIENT_TIMEOUT if alive else CLIENT_TIMEOUT_DEAD)
        served = found and '"id": "1"' in text
        if served:
            break
    return {"states": states, "logs": logs, "served": served, "seconds": seconds,
            "aborted": all("panic: reached unreachable code" in x for x in logs) and
            all(x == "killed by SIGABRT" for x in states),
            "rejected": served and all(REJECTED in x for x in logs) and
            all(x == "alive" for x in states)}


def run_swap(args, case, directory, replicas, trial, created):
    """The file changes while the replicas run: first the control, then the file of the case."""
    offsets = [len(r.log()) for r in replicas]
    for r in replicas:
        r.restore_binary()
        r.start()
    if not all(r.wait_listening(o) for r, o in zip(replicas, offsets)):
        return {"error": "the replica did not start"}
    # The first trial creates an account. Later ones find it again: the data survived the abort.
    command = "lookup_accounts id=1;" if created else "create_accounts id=1 code=10 ledger=700;"
    for _ in range(5):  # A cluster needs a moment to elect its primary.
        ok, text = client(args.tigerbeetle, replicas[0], command)
        if ok and (not created or '"id": "1"' in text):
            break
    else:
        return {"error": "the client was not served before the swap"}

    control = swap(args, case, directory, replicas, size=args.limit - 1)
    if not control["rejected"]:
        return {"error": f"control: {control['states']}, served={control['served']}"}
    result = swap(args, case, directory, replicas, case.get("size"), case.get("file"))
    result["control"] = control
    if result["aborted"]:
        offset = len(replicas[0].log())
        try:  # What a supervisor such as systemd does next.
            replicas[0].start()
            result["restart"] = "runs" if replicas[0].wait_listening(offset) else \
                f"fails ({describe(replicas[0].process)})"
        except OSError as error:
            result["restart"] = f"fails ({error.strerror})"
    return result


def run_startup(args, case, directory, replicas, trial, created):
    """The replica starts from a file of this size: the binary under test with zeros appended."""
    r = replicas[0]
    offset = len(r.log())
    make_file(f"{directory}/new", case["size"], args.tigerbeetle)
    r.replace_binary(f"{directory}/new")
    begin = time.monotonic()
    r.start()
    listening = r.wait_listening(offset)
    seconds = time.monotonic() - begin
    served = listening and client(args.tigerbeetle, r,
                                  f"create_accounts id={trial} code=10 ledger=700;")[0]
    state, log = describe(r.process), r.log()[offset:]
    return {"states": [state], "logs": [log], "served": served, "seconds": seconds,
            "aborted": "panic: reached unreachable code" in log and state == "killed by SIGABRT",
            "rejected": served and REJECTED in log and state == "alive"}


def run_case(args, case):
    """All trials of one case, one after the other."""
    directory = os.path.join(args.work, "run", case["name"])
    shutil.rmtree(directory, ignore_errors=True)
    os.makedirs(directory)
    logs = [f"{args.work}/logs/{case['name']}-r{i}.log" for i in range(case.get("replicas", 1))]
    for path in logs:
        open(path, "w").close()
    results = []
    replicas = []
    try:
        ports = free_ports(len(logs))
        replicas = [Replica(args, directory, i, ports, path) for i, path in enumerate(logs)]
        for trial in range(1, case["trials"] + 1):
            run = run_swap if "replicas" in case else run_startup
            created = any("error" not in r for r in results)
            try:
                results.append(run(args, case, directory, replicas, trial, created))
            finally:
                for r in replicas:
                    r.stop()
    except Exception as error:  # Report it as an inconclusive trial, never as a reproduction.
        results.append({"error": repr(error)})
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    print(f"  {case['name']}: {len(results)} trials done", flush=True)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--tigerbeetle", required=True, help="the binary under test")
    parser.add_argument("--work", required=True, help="scratch directory (needs Direct I/O)")
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--extra", action="append", default=[], metavar="FILE",
                        help="also swap in this real file, e.g. an official debug build")
    parser.add_argument("--only", default="", help="run only the cases whose name has this prefix")
    args = parser.parse_args()
    args.tigerbeetle = os.path.abspath(args.tigerbeetle)
    args.work = os.path.abspath(args.work)
    os.makedirs(os.path.join(args.work, "logs"), exist_ok=True)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    limit, mode, commit = buffer_size(args.tigerbeetle)
    args.limit = limit
    print(f"binary under test: {args.tigerbeetle}\n  mode={mode} git_commit={commit} "
          f"size={os.path.getsize(args.tigerbeetle)}\n  read buffer={limit} bytes "
          f"({limit // 2**20} MiB)")

    n = args.trials
    cases = [
        dict(name="cluster3-over-limit", replicas=3, size=limit + 1, trials=1, bad=True),
        dict(name="swap-at-limit", replicas=1, size=limit, trials=n, bad=True),
        dict(name="swap-over-limit", replicas=1, size=limit + 1, trials=n, bad=True),
        dict(name="startup-under-limit", size=limit - 1, trials=min(n, 2), bad=False),
        dict(name="startup-at-limit", size=limit, trials=n, bad=True),
    ]
    for i, path in enumerate(args.extra):
        size = os.path.getsize(path)
        print(f"extra file {i}: {path} ({size} bytes)")
        cases.append(dict(name=f"swap-extra{i}", replicas=1, file=path, trials=n, bad=size >= limit,
                          display=size))
    cases = [c for c in cases if c["name"].startswith(args.only)]
    args.cluster = any(c.get("replicas") == 3 for c in cases)
    format_data_files(args)

    lanes = [[c for c in cases if "replicas" not in c]] + [[c] for c in cases if "replicas" in c]
    with concurrent.futures.ThreadPoolExecutor(len(lanes)) as pool:
        results = {}
        for lane in pool.map(lambda lane: [(c["name"], run_case(args, c)) for c in lane], lanes):
            results.update(lane)
    shutil.rmtree(f"{args.work}/formatted")

    print(f"\n{'case':<21}{'file bytes':>11}  {'aborted':>7}  {'rejected, still serving':>23}  "
          f"trial 1")
    reproduced = inconclusive = False

    def row(name, size, trials, note):
        aborted = sum(bool(r["aborted"]) for r in trials)
        rejected = sum(bool(r["rejected"]) for r in trials)
        print(f"{name:<21}{size:>11}  {f'{aborted}/{len(trials)}':>7}  "
              f"{f'{rejected}/{len(trials)}':>23}  {note}")
        return aborted, rejected

    controls = [r["control"] for c in cases for r in results[c["name"]] if "control" in r]
    if controls:
        row("(control of swaps)", limit - 1, controls, "alive")
    for c in cases:
        trials = results[c["name"]]
        errors = [r["error"] for r in trials if "error" in r]
        if errors:
            inconclusive = True
            print(f"{c['name']:<21} {len(errors)}/{len(trials)} trials without a result: "
                  f"{errors[0]}")
            continue
        first = trials[0]
        note = "/".join(first["states"])
        if first["aborted"]:
            note += f" after {first['seconds']:.1f} s"
        if "restart" in first:
            note += f"; restart {first['restart']}"
        aborted, rejected = row(c["name"], c.get("size") or c["display"], trials, note)
        if c["bad"]:
            reproduced = reproduced or aborted > 0
        if aborted + rejected != len(trials) or (not c["bad"] and aborted):
            inconclusive = True  # Neither of the two known outcomes: look at the logs.

    for c in cases:  # The decisive lines, verbatim, of the first trial of each case.
        result = results[c["name"]][0]
        print(f"\n--- {c['name']}, trial 1, log of replica 0")
        if "error" in result:
            print(result["error"])
            continue
        text = (result["control"]["logs"][0] if "control" in result else "") + result["logs"][0]
        for line in resolve(args.tigerbeetle, text.splitlines()):
            if re.search(r"binary change detected|panic:|" + REJECTED +
                         r"|multiversion(ing)?\.zig:\d+|main\.zig:\d+", line):
                print(line.replace(args.work, "$WORK"))

    print()
    if inconclusive:
        print("RESULT: INCONCLUSIVE - a control or the setup did not behave as expected")
        return 2
    if reproduced:
        print("RESULT: DEFECT REPRODUCED - a file that fills the read buffer aborts the replica; "
              "a file one byte smaller is rejected and the replica keeps serving")
        return 1
    print("RESULT: NOT REPRODUCED - every file was rejected and the replicas kept serving")
    return 0


if __name__ == "__main__":
    sys.exit(main())
