#!/usr/bin/env python3
"""`aof merge` aborts on every merge that produces more than 1,024 entries.

Everything here goes through the public command line of unmodified binaries:

    tigerbeetle format / start --aof-file / benchmark
    aof debug / recover / merge

No file is edited, no state is injected and no source is patched.

Two independent histories are recorded by real replicas, at the same time:

  restart   One replica records ~300 operations and is restarted once. On startup it replays
            the operations after its last checkpoint and appends them to the log again, so the
            log backtracks. A copy is taken ("short"), then ~800 more operations are recorded
            ("long").
  cluster   Three replicas record ~1,100 operations. Nothing is restarted. Merging the logs of
            the replicas is the procedure that `aof --help` gives for a cluster.

Then the logs are given to the recovery tool:

  1. `aof recover` on the long log. It must be refused: the hash chain is broken.
  2. `aof merge` on the short log (control). It must work, and the result must be recoverable.
  3. `aof merge` on the long log and on the three cluster logs. THE BUG: the tool aborts.
  4. `aof merge` on the first 1,024 and the first 1,025 operations of the long log (controls for
     the exact limit). An append-only log cut at an entry boundary is the file as it was earlier.
  5. With --aof-fixed: the same merges with a patched tool, and a recovery from the result.

Exit status: 0 = the bug is present, 1 = it is not, 2 = the test could not run.

Usage:
    timeout -k 10s 20m python3 test_bugCR-D-28_aof_merge_aborts.py < /dev/null

The test takes under a minute. On first use it also builds the binaries from a private clone of
--repo at --commit, which takes a few minutes. Pass --server/--aof to use existing ones.

Data files go to /dev/shm when the machine has plenty of memory, because one log entry costs one
synchronous disk write. TigerBeetle supports tmpfs for this purpose, and the storage makes no
difference to the bug: use --work DIR to run on a disk.
"""
import argparse
import collections
import concurrent.futures as futures
import glob
import os
import resource
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

COMMIT = "aea893f0298328321d57015d84717082358c2d2d"
REPO = "/mnt/run/tigerbeetle"
SCRATCH = "/mnt/run/tmp/crd28"

LIMIT = 1024  # constants.journal_slot_count in the default (production) configuration.
ASSERTION = "assert(self.state.writing.unflushed < constants.journal_slot_count);"
OPS_BEFORE_RESTART = 300
OPS_AFTER_RESTART = 20
OPS_LONG = 800
OPS_CLUSTER = 1100

MAGIC = (0xBCD8D3FEE406119ED192C4F4C4FC82).to_bytes(16, "little")
HEADER_SIZE = 256
RESERVED = 128  # Operations below this belong to the protocol (register, ...), not to the data.

Entry = collections.namedtuple("Entry", "offset size op checksum parent operation")

started_at = time.monotonic()
print_lock = threading.Lock()


def say(text=""):
    with print_lock:
        for line in text.split("\n"):
            print(f"[{time.monotonic() - started_at:5.1f}s] {line}" if line else "", flush=True)


# --- processes -------------------------------------------------------------------------------

children = set()
stopping = threading.Event()


def spawn(command, cwd, log):
    if stopping.is_set():
        raise RuntimeError("stopping")
    process = subprocess.Popen(command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=log,
                               stderr=subprocess.STDOUT, start_new_session=True)
    children.add(process)
    return process


def kill_children():
    stopping.set()
    for process in list(children):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def on_terminate(*_):
    kill_children()  # Unblocks the worker threads, then main() cleans up.
    raise SystemExit(2)


def data_directory(scratch):
    """Prefer tmpfs, but only if the data files and replicas (~25 GiB) fit many times over."""
    with open("/proc/meminfo") as file:
        available = next(int(line.split()[1]) << 10 for line in file if "MemAvailable" in line)
    if (os.path.ismount("/dev/shm") and available > 128 << 30
            and shutil.disk_usage("/dev/shm").free > 64 << 30):
        return "/dev/shm"
    return scratch


def run(command, cwd, log_path, timeout=120):
    """Run a command to completion. Returns (exit status, combined output)."""
    with open(log_path, "wb") as log:
        process = spawn(command, cwd, log)
        try:
            status = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise RuntimeError(f"timed out after {timeout}s: {' '.join(command)}")
        finally:
            children.discard(process)
    with open(log_path, "r", errors="replace") as log:
        return status, log.read()


def run_ok(command, cwd, log_path, timeout=120):
    status, output = run(command, cwd, log_path, timeout)
    if status != 0:
        raise RuntimeError(f"{' '.join(command)} exited with {status}:\n{output[-2000:]}")
    return output


def free_ports(count):
    sockets = [socket.socket() for _ in range(count)]
    try:
        for s in sockets:
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in sockets]
    finally:
        for s in sockets:
            s.close()


class Replica:
    def __init__(self, server, directory, index, ports, extra):
        self.server, self.directory, self.index = server, directory, index
        self.addresses = ",".join(f"127.0.0.1:{port}" for port in ports)
        self.count, self.extra = len(ports), extra
        self.starts, self.process = 0, None

    def path(self, suffix):
        return os.path.join(self.directory, f"r{self.index}{suffix}")

    def format(self):
        run_ok([self.server, "format", "--cluster=0", f"--replica={self.index}",
                f"--replica-count={self.count}", self.path(".tigerbeetle")],
               self.directory, self.path(".format.log"))

    def start(self):
        self.starts += 1
        self.log = self.path(f".start{self.starts}.log")
        with open(self.log, "wb") as log:
            self.process = spawn(
                [self.server, "start", f"--addresses={self.addresses}", "--cache-grid=256MiB",
                 "--experimental", *self.extra, f"--aof-file={self.path('.aof')}",
                 self.path(".tigerbeetle")], self.directory, log)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                break
            with open(self.log, "r", errors="replace") as log:
                if "listening on" in log.read():
                    return
            time.sleep(0.05)
        raise RuntimeError(f"replica did not start, see {self.log}")

    def stop(self):
        """An ordinary service stop: SIGTERM."""
        if self.process is None:
            return
        self.process.send_signal(signal.SIGTERM)
        self.process.wait(timeout=30)
        children.discard(self.process)
        self.process = None


def benchmark(replica, operations, name):
    """The stock load generator: one transfer per request, so one log entry per transfer."""
    run_ok([replica.server, "benchmark", f"--addresses={replica.addresses}", "--clients=8",
            "--account-count=10", f"--transfer-count={operations}", "--transfer-batch-count=1",
            "--query-count=0"],
           replica.directory, os.path.join(replica.directory, f"benchmark-{name}.log"))


# --- reading a log without the tool under test -------------------------------------------------


def parse(path):
    """Independent reader: magic, then a 256-byte prepare header, then the body."""
    with open(path, "rb") as file:
        data = file.read()
    entries, offset = [], 0
    while offset < len(data):
        assert data[offset:offset + 16] == MAGIC, f"{path}: bad magic at {offset}"
        header = data[offset + 16:offset + 16 + HEADER_SIZE]
        size = struct.unpack_from("<I", header, 96)[0]
        assert size >= HEADER_SIZE and offset + 16 + size <= len(data), f"{path}: torn entry"
        entries.append(Entry(offset, 16 + size, struct.unpack_from("<Q", header, 224)[0],
                             header[0:16], header[128:144], header[252]))
        offset += 16 + size
    return entries


class Summary:
    def __init__(self, path):
        self.path, self.entries = path, parse(path)
        self.distinct = len({entry.checksum for entry in self.entries})
        self.backtrack = next(
            (i for i in range(1, len(self.entries))
             if self.entries[i].parent != self.entries[i - 1].checksum), None)

    def __str__(self):
        chain = ("hash chain unbroken" if self.backtrack is None else
                 f"hash chain breaks at entry {self.backtrack + 1} (op "
                 f"{self.entries[self.backtrack - 1].op} is followed by op "
                 f"{self.entries[self.backtrack].op})")
        return (f"{len(self.entries)} entries, {self.distinct} distinct, "
                f"ops {min(e.op for e in self.entries)}..{max(e.op for e in self.entries)}, "
                f"{chain}")


def cut(source, target, operations):
    """Copy the log as it was when it had recorded this many distinct operations."""
    seen, end = set(), None
    for entry in source.entries:
        seen.add(entry.checksum)
        if len(seen) == operations:
            end = entry.offset + entry.size
            break
    assert end is not None
    with open(source.path, "rb") as file, open(target, "wb") as out:
        out.write(file.read(end))
    return Summary(target)


# --- the recovery tool -------------------------------------------------------------------------

Merge = collections.namedtuple("Merge", "name status output prepared log")


def merge(aof, inputs, work, name):
    """Run `aof merge -- inputs...` in an empty directory. It writes ./prepared.aof there."""
    directory = os.path.join(work, "merge-" + name)
    os.mkdir(directory)
    log = os.path.join(directory, "merge.log")
    status, output = run([aof, "merge", "--", *inputs], directory, log)
    prepared = os.path.join(directory, "prepared.aof")
    return Merge(name, status, output, Summary(prepared) if os.path.exists(prepared) else None, log)


def describe(status):
    return f"killed by {signal.Signals(-status).name}" if status < 0 else f"exit status {status}"


def data_checksum(output):
    lines = [line for line in output.split("\n") if line.startswith("Data checksum chain:")]
    return lines[-1].split(":")[1].strip() if lines else None


def recover(server, aof, path, work, name):
    """Replay a log into a new, empty, single-replica cluster in recovery mode.

    Returns (exit status, output, data checksum of the new cluster, data operations it holds).
    """
    directory = os.path.join(work, "recover-" + name)
    os.mkdir(directory)
    target = Replica(server, directory, 0, free_ports(1), ["--aof-recovery"])
    target.format()
    target.start()
    try:
        status, output = run(
            [aof, "recover", "--cluster=0", f"--addresses={target.addresses}", path],
            directory, os.path.join(directory, "recover.log"), timeout=180)
        time.sleep(0.5)
    finally:
        target.stop()
    # The same comparison as .github/ci/test_aof.sh: the hash of all replayed data entries.
    debug_status, debug = run([aof, "debug", target.path(".aof")], directory,
                              os.path.join(directory, "debug.log"))
    replayed = sum(entry.operation >= RESERVED for entry in parse(target.path(".aof")))
    return status, output, data_checksum(debug) if debug_status == 0 else None, replayed


# --- recording the logs ------------------------------------------------------------------------


def record_restart(server, work):
    directory = os.path.join(work, "restart")
    os.mkdir(directory)
    replica = Replica(server, directory, 0, free_ports(1), [])
    replica.format()
    replica.start()
    benchmark(replica, OPS_BEFORE_RESTART, "1")
    replica.stop()
    replica.start()  # The one restart in this history.
    benchmark(replica, OPS_AFTER_RESTART, "2")
    short = os.path.join(work, "short.aof")
    shutil.copyfile(replica.path(".aof"), short)  # Idle: the load generator has finished.
    benchmark(replica, OPS_LONG, "3")
    replica.stop()
    long = os.path.join(work, "long.aof")
    shutil.copyfile(replica.path(".aof"), long)
    return Summary(short), Summary(long)


def record_cluster(server, work):
    directory = os.path.join(work, "cluster")
    os.mkdir(directory)
    ports = free_ports(3)
    replicas = [Replica(server, directory, index, ports, []) for index in range(3)]
    with futures.ThreadPoolExecutor(3) as pool:
        list(pool.map(Replica.format, replicas))
        list(pool.map(Replica.start, replicas))
    benchmark(replicas[0], OPS_CLUSTER, "1")
    time.sleep(1)  # Let the backups commit the tail.
    for replica in replicas:
        replica.stop()
    paths = []
    for replica in replicas:
        paths.append(os.path.join(work, f"cluster-r{replica.index}.aof"))
        shutil.copyfile(replica.path(".aof"), paths[-1])
    return [Summary(path) for path in paths]


# --- building ----------------------------------------------------------------------------------


def find_aof(cache):
    found = [path for path in glob.glob(os.path.join(cache, "o", "*", "aof"))
             if os.path.isfile(path) and os.access(path, os.X_OK)]
    return max(found, key=os.path.getmtime) if found else None


def build(args):
    """Build the server and the recovery tool (debug and release) in a private clone."""
    scratch, zig = args.scratch, os.path.join(args.repo, "zig", "zig")
    source = os.path.join(scratch, "src")
    os.makedirs(os.path.join(scratch, "logs"), exist_ok=True)
    if not os.path.exists(source):
        subprocess.run(["git", "clone", "-q", "--shared", "--no-checkout", args.repo, source],
                       check=True, stdin=subprocess.DEVNULL)
        subprocess.run(["git", "-C", source, "checkout", "-q", "--detach", args.commit],
                       check=True, stdin=subprocess.DEVNULL)

    def zig_build(name, *command):
        cache = os.path.join(scratch, "cache-" + name)
        split = command.index("--") if "--" in command else len(command)
        run_ok([zig, "build", *command[:split], "--cache-dir", cache, "--global-cache-dir",
                os.path.join(scratch, "global-" + name), *command[split:]],
               source, os.path.join(scratch, "logs", f"build-{name}.log"), timeout=1200)
        return cache

    server = os.path.join(scratch, "out-server", "bin", "tigerbeetle")
    jobs = {}
    with futures.ThreadPoolExecutor(3) as pool:
        if not os.path.exists(server):
            jobs["server"] = pool.submit(zig_build, "server", "install", "-Drelease", "--prefix",
                                         os.path.join(scratch, "out-server"))
        for mode, flags in (("debug", []), ("release", ["-Drelease"])):
            if not find_aof(os.path.join(scratch, "cache-aof" + mode)):
                jobs[mode] = pool.submit(zig_build, "aof" + mode, "aof", *flags, "--", "--help")
        if jobs:
            say(f"building {', '.join(jobs)} at {args.commit[:9]} ...")
        for job in jobs.values():
            job.result()
    return (server, find_aof(os.path.join(scratch, "cache-aofdebug")),
            find_aof(os.path.join(scratch, "cache-aofrelease")))


# --- main --------------------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(formatter_class=argparse.RawDescriptionHelpFormatter,
                                     description=__doc__)
    parser.add_argument("--repo", default=REPO)
    parser.add_argument("--commit", default=COMMIT)
    parser.add_argument("--scratch", default=SCRATCH, help="build directory")
    parser.add_argument("--server", help="existing tigerbeetle binary")
    parser.add_argument("--aof", help="existing aof binary, debug build")
    parser.add_argument("--aof-release", help="existing aof binary, release build")
    parser.add_argument("--aof-fixed", help="patched aof binary, for the fix control")
    parser.add_argument("--work", help="directory for data files (default: see above)")
    parser.add_argument("--save", help="copy the recorded logs and tool output here")
    args = parser.parse_args()

    server, aof, aof_release = args.server, args.aof, args.aof_release
    if not (server and aof):
        server, aof, aof_release = build(args)
    modes = [("debug", aof)] + ([("release", aof_release)] if aof_release else [])
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # The abort is expected; no core files.
    signal.signal(signal.SIGTERM, on_terminate)
    os.makedirs(args.scratch, exist_ok=True)
    work = tempfile.mkdtemp(prefix="crd28-run-", dir=args.work or data_directory(args.scratch))
    version = subprocess.run([server, "version"], capture_output=True, text=True,
                             stdin=subprocess.DEVNULL).stdout.strip()
    say(f"server: {version}, data files in {work}")

    failures = []

    def check(ok, text):
        say(f"  {'ok  ' if ok else 'FAIL'} {text}")
        if not ok:
            failures.append(text)
        return ok

    try:
        with futures.ThreadPoolExecutor(12) as pool:
            say("recording two histories with real replicas ...")
            restart, cluster = (pool.submit(record_restart, server, work),
                                pool.submit(record_cluster, server, work))
            short, long = restart.result()
            cluster = cluster.result()
            say(f"short log (one restart):   {short}")
            say(f"long log (same, later):    {long}")
            for index, log in enumerate(cluster):
                say(f"cluster log, replica {index}:    {log}")
            assert short.distinct <= LIMIT < long.distinct, "workload sizes"
            assert short.backtrack and long.backtrack, "the restart must duplicate entries"
            assert all(log.distinct > LIMIT for log in cluster), "workload sizes"

            at_limit = cut(long, os.path.join(work, "cut-1024.aof"), LIMIT)
            over_limit = cut(long, os.path.join(work, "cut-1025.aof"), LIMIT + 1)

            jobs = {}
            for mode, tool in modes:
                for name, inputs in (("short", [short]), ("long", [long]), ("cluster", cluster),
                                     ("1024", [at_limit]), ("1025", [over_limit])):
                    jobs[name, mode] = pool.submit(
                        merge, tool, [log.path for log in inputs], work, f"{name}-{mode}")
            recover_long = pool.submit(recover, server, aof, long.path, work, "long-unmerged")
            merges = {key: job.result() for key, job in jobs.items()}
            recover_short = pool.submit(
                recover, server, aof, merges["short", "debug"].prepared.path, work, "short-merged")
            fixed = {}
            if args.aof_fixed:
                fixed = {name: merge(args.aof_fixed, [log.path for log in inputs], work,
                                     f"{name}-fixed")
                         for name, inputs in (("long", [long]), ("cluster", cluster))}
                recover_fixed = pool.submit(recover, server, args.aof_fixed,
                                            fixed["long"].prepared.path, work, "long-fixed")

            say()
            say("1. recovering the long log directly (it has to be merged first)")
            status, output, _, replayed = recover_long.result()
            total_data = len({e.checksum for e in long.entries if e.operation >= RESERVED})
            check(status != 0 and "error: AOFChecksumChainMismatch" in output,
                  f"aof recover: {describe(status)}, error: AOFChecksumChainMismatch, "
                  f"{replayed} of {total_data} data operations replayed")

            say("2. control: merging the short log, then recovering it")
            for mode, _ in modes:
                result = merges["short", mode]
                check(result.status == 0 and result.prepared.distinct == short.distinct
                      and result.prepared.backtrack is None,
                      f"{mode}: {describe(result.status)}, prepared.aof has {result.prepared}")
            status, output, recovered, replayed = recover_short.result()
            _, debug = run([aof, "debug", merges["short", "debug"].prepared.path], work,
                           os.path.join(work, "debug-short.log"))
            check(status == 0 and recovered is not None and recovered == data_checksum(debug),
                  f"aof recover: {describe(status)}, {replayed} data operations replayed, "
                  f"data checksum matches the merged log")

            say("3. merging more than 1,024 entries")
            aborted = total = 0
            for name in ("long", "cluster"):
                for mode, _ in modes:
                    result, total = merges[name, mode], total + 1
                    hit = (result.status == -signal.SIGABRT
                           and "panic: reached unreachable code" in result.output
                           and result.prepared.distinct == LIMIT
                           # The release build inlines the assertion, so only the debug build can
                           # name it.
                           and (mode == "release" or ASSERTION in result.output))
                    aborted += hit
                    say(f"  {'BUG ' if hit else 'ok  '} {name}, {mode}: {describe(result.status)}, "
                        f"prepared.aof has {result.prepared}")
            say(f"  aborted: {aborted}/{total}")
            leftover = merges["long", "debug"].prepared.path
            status, _ = run([aof, "debug", leftover], work, os.path.join(work, "debug-left.log"))
            say(f"  `aof debug` on the prepared.aof that was left behind: {describe(status)}")

            say("4. controls: the exact limit")
            for mode, _ in modes:
                below, above = merges["1024", mode], merges["1025", mode]
                check(below.status == 0 and below.prepared.distinct == LIMIT,
                      f"{mode}: 1,024 operations: {describe(below.status)}, "
                      f"{below.prepared.distinct} written")
                say(f"  {'BUG ' if above.status else 'ok  '} {mode}: 1,025 operations: "
                    f"{describe(above.status)}, {above.prepared.distinct} written")

            if args.aof_fixed:
                say("5. control: the same logs with the patched tool")
                for name, inputs in (("long", [long]), ("cluster", cluster)):
                    result = fixed[name]
                    expected = {entry.checksum for log in inputs for entry in log.entries}
                    check(result.status == 0 and result.prepared.backtrack is None
                          and {entry.checksum for entry in result.prepared.entries} == expected,
                          f"{name}: {describe(result.status)}, prepared.aof has {result.prepared}")
                status, output, recovered, replayed = recover_fixed.result()
                _, debug = run([args.aof_fixed, "debug", fixed["long"].prepared.path], work,
                               os.path.join(work, "debug-fixed.log"))
                check(status == 0 and recovered is not None and recovered == data_checksum(debug),
                      f"aof recover of the long log: {describe(status)}, {replayed} of "
                      f"{total_data} data operations replayed, data checksum matches")

            say()
            say("output of `aof merge -- long.aof` (debug build):")
            shown = merges["long", "debug"].output.replace(work + "/", "").split("\n")
            say("\n".join("  | " + line for line in shown if line.strip()))

            if args.save:
                os.makedirs(args.save, exist_ok=True)
                for log in [short, long, *cluster]:
                    shutil.copy(log.path, args.save)
                for result in [*merges.values(), *fixed.values()]:
                    shutil.copy(result.log, os.path.join(args.save, f"merge-{result.name}.log"))
                shutil.copy(os.path.join(work, "recover-long-unmerged", "recover.log"),
                            os.path.join(args.save, "recover-long-unmerged.log"))
    finally:
        kill_children()
        shutil.rmtree(work, ignore_errors=True)

    say()
    if failures:
        say(f"INCONCLUSIVE: {len(failures)} control(s) failed")
        return 2
    present = aborted == total
    say(f"RESULT: {'BUG PRESENT' if present else 'bug not present'} ({aborted}/{total} merges of "
        f"more than 1,024 entries aborted; all controls passed)")
    return 0 if present else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, AssertionError, subprocess.SubprocessError) as error:
        say(f"ERROR: {error}")
        sys.exit(2)
