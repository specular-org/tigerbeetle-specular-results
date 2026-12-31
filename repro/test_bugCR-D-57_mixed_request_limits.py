#!/usr/bin/env python3
"""
What happens when the replicas of one cluster run with different request size limits?

Black-box test (escalation level 0). It only runs the real `tigerbeetle` binary with real command
line flags: `format`, `start`, `repl`, `benchmark` and `inspect`. Nothing is patched, injected or
delayed.

    test_bugCR-D-57_mixed_request_limits.py [--tigerbeetle PATH] [--work DIR] [--logs DIR]
                                            [--only NAME[,NAME...]]

The replica that prepares a client's `register` stamps its own limit into it. Every replica then
asserts, while executing that register, that the stamped limit fits its own limit
(src/vsr/replica.zig, execute_op_register).

A replica that restarts as the primary of its view starts a view change, so replica 1 (view 1) is
the primary of a freshly started cluster. The script reads the primary from the replicas' logs.

Scenarios, all run in parallel, each on its own three replica cluster:

  mixed            limits 1MiB, 1MiB (primary), 32KiB. The claim: replica 2 aborts once a client
                   registers, and aborts again on every restart until its limit is raised.
  mixed-quorum     limits 32KiB, 1MiB (primary), 32KiB. Both backups abort: no quorum is left.
  development      the same mismatch with stable flags only: one replica has `--development`.
  control-small    limits 32KiB everywhere.                      Nothing may abort.
  control-large    limits 1MiB everywhere.                       Nothing may abort.
  control-primary  limits 1MiB, 32KiB (primary), 1MiB.           Nothing may abort.

Three further scenarios are not the claim. They check what `tigerbeetle --help` says about changing
the limit of an existing cluster:

  rolling-raise    `--development` everywhere, then restart replicas one at a time without it.
  uniform-shrink   no `--development`, then stop all replicas and restart all of them with it, so
                   that the limits are equal at any time. The register is still in the WAL.
  uniform-shrink-checkpointed
                   the same, but after enough requests for a checkpoint to cover the register.

The script reports what it observed. Whether that is a defect is decided from the documentation and
the design record, not here. It exits with 0 if every scenario matched its expectation.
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
import threading
import time

DEFAULT_BINARY = "/mnt/run/tigerbeetle/tigerbeetle"

LARGE = ["--cache-grid=256MiB", "--experimental", "--limit-request=1MiB"]
SMALL = ["--cache-grid=256MiB", "--experimental", "--limit-request=32KiB"]
PRODUCTION = ["--cache-grid=256MiB"]  # The default limit is 1MiB.
DEVELOPMENT = ["--development"]  # The default limit is 32KiB.

START_TIMEOUT = 40.0
ABORT_TIMEOUT = 20.0
SETTLE = 4.0  # How long a replica has to survive to count as "stays up".

ports_lock = threading.Lock()
ports_used = set()


def ports_allocate(count):
    ports = []
    with ports_lock:
        while len(ports) < count:
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            if port not in ports_used:
                ports_used.add(port)
                ports.append(port)
    return ports


def no_core_dumps():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


class Cluster:
    def __init__(self, options, name):
        self.options = options
        self.name = name
        self.directory = os.path.join(options.scratch, name)
        self.logs = os.path.join(options.logs, name)
        os.makedirs(self.directory)
        os.makedirs(self.logs, exist_ok=True)
        self.addresses = ",".join(f"127.0.0.1:{p}" for p in ports_allocate(3))
        self.processes = [None, None, None]
        self.runs = [0, 0, 0]
        self.log_paths = [None, None, None]
        self.notes = []
        for i in range(3):
            subprocess.run(
                ["cp", "--sparse=always", f"{options.template}/{i}.tigerbeetle", self.path(i)],
                check=True,
            )

    def path(self, i):
        return os.path.join(self.directory, f"0_{i}.tigerbeetle")

    def note(self, text):
        self.notes.append(f"{time.monotonic() - self.options.started:6.1f}s  {text}")

    def start(self, i, flags):
        assert self.processes[i] is None or self.processes[i].poll() is not None
        self.runs[i] += 1
        self.log_paths[i] = os.path.join(self.logs, f"replica{i}.run{self.runs[i]}.log")
        command = [self.options.tigerbeetle, "start", f"--addresses={self.addresses}"]
        command += flags + [self.path(i)]
        with open(self.log_paths[i], "wb") as log:
            log.write((" ".join(command) + "\n").encode())
            log.flush()
            self.processes[i] = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                preexec_fn=no_core_dumps,
            )
        self.note(f"replica {i}: start {' '.join(flags)}")

    def log(self, i):
        with open(self.log_paths[i], errors="replace") as f:
            return f.read()

    def wait_listening(self, *replicas):
        deadline = time.monotonic() + START_TIMEOUT
        for i in replicas:
            while "listening on" not in self.log(i):
                if self.processes[i].poll() is not None:
                    return False
                if time.monotonic() > deadline:
                    raise RuntimeError(f"{self.name}: replica {i} did not start in time")
                time.sleep(0.05)
        return True

    def start_all(self, flags):
        for i in range(3):
            self.start(i, flags[i])
        if self.wait_listening(0, 1, 2):
            self.wait_primary()

    def alive(self, i):
        return self.processes[i].poll() is None

    def primary(self):
        """The live replica whose log says that it is the primary of the newest view."""
        best = (-1, None)
        for i in range(3):
            if not self.alive(i):
                continue
            transitions = re.findall(
                r"(transition_to_\w+): view=(?:\d+\.\.)?(\d+) ?(primary|backup)?", self.log(i)
            )
            if transitions and transitions[-1][2] == "primary":
                best = max(best, (int(transitions[-1][1]), i))
        return best[1]

    def wait_primary(self):
        deadline = time.monotonic() + 15.0
        while self.primary() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.note(f"primary: replica {self.primary()}")
        return self.primary()

    def wait_abort(self, i):
        """
        Returns the crash message if the replica fails an assertion, None if it stays up.
        Any other exit is not an observation, but a broken run.
        """
        try:
            code = self.processes[i].wait(ABORT_TIMEOUT)
        except subprocess.TimeoutExpired:
            return None
        lines = self.log(i).splitlines()
        panics = [n for n, line in enumerate(lines) if "panic:" in line]
        message = lines[panics[0]] if panics else "(no panic message)"
        if code != -signal.SIGABRT or not message.endswith("panic: reached unreachable code"):
            raise RuntimeError(f"replica {i} exited with {code}: {message}")
        self.note(f"replica {i}: EXITED with SIGABRT: {message}")
        # With an unstripped binary the trace names the source line of the failed assertion.
        frames = [line for line in lines[panics[0] + 1 :] if "src/vsr/replica.zig" in line]
        for frame in frames[:2]:
            self.note(f"    {frame.split('src/vsr/', 1)[1]}")
        if frames and "in execute_op_register" not in frames[0]:
            raise RuntimeError(f"replica {i} failed a different assertion")
        return message

    def wait_aborts(self, count):
        """Wait until `count` replicas have aborted. Returns the replicas that have."""
        deadline = time.monotonic() + ABORT_TIMEOUT
        while time.monotonic() < deadline and sum(not self.alive(i) for i in range(3)) < count:
            time.sleep(0.05)
        return [i for i in range(3) if not self.alive(i) and self.wait_abort(i) is not None]

    def stop(self, *replicas):
        for i in replicas:
            if not self.alive(i):
                raise RuntimeError(f"replica {i} was already down")
            self.processes[i].send_signal(signal.SIGTERM)
        for i in replicas:
            self.processes[i].wait(20)
            self.note(f"replica {i}: stopped by the operator")

    def repl(self, statement, timeout=15.0):
        """One new client: registers, then runs one statement. None if it gets no reply."""
        command = [
            self.options.tigerbeetle,
            "repl",
            "--cluster=0",
            f"--addresses={self.addresses}",
            f"--command={statement}",
        ]
        primary = self.primary()
        try:
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=timeout,
                preexec_fn=no_core_dumps,
            )
        except subprocess.TimeoutExpired:
            self.note(f"client (primary: replica {primary}): {statement} -> NO REPLY ({timeout}s)")
            return None
        output = result.stdout.decode(errors="replace")
        summary = re.findall(r'"(?:status|id)": "?([^",\n]*)', output)
        self.note(f"client (primary: replica {primary}): {statement} -> {summary or output!r}")
        return summary if result.returncode == 0 else None

    def load(self, batches):
        """One client session that sends many small batches. True if all of them are served."""
        command = [
            self.options.tigerbeetle,
            "benchmark",
            f"--addresses={self.addresses}",
            "--clients=1",
            "--account-count=10",
            "--transfer-batch-count=10",
            f"--transfer-count={batches * 10}",
            "--query-count=1",
        ]
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=40,
            preexec_fn=no_core_dumps,
        )
        done = f"{batches} batches in" in result.stdout.decode(errors="replace")
        self.note(f"client: benchmark, {batches} batches in one session -> {done}")
        return result.returncode == 0 and done

    def checkpoint(self, i):
        """The op of the checkpoint that a stopped replica will restart from."""
        output = subprocess.run(
            [self.options.tigerbeetle, "inspect", "superblock", self.path(i)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=20,
        ).stdout.decode(errors="replace")
        header = re.search(r"vsr_state\.checkpoint\.header=Prepare\{(.*)", output).group(1)
        op = int(re.search(r"\.op=(\d+)", header).group(1))
        self.note(f"replica {i}: checkpoint op {op}")
        return op

    def settled(self):
        """Which replicas are still up after a while?"""
        time.sleep(SETTLE)
        up = [i for i in range(3) if self.alive(i)]
        self.note(f"replicas up: {up}")
        return up

    def kill(self):
        for process in self.processes:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait()
        shutil.rmtree(self.directory, ignore_errors=True)


CREATE_1 = "create_accounts id=1 code=10 ledger=700;"
CREATE_2 = "create_accounts id=2 code=10 ledger=700;"
LOOKUP_1 = "lookup_accounts id=1;"


def mismatch(c, large, small):
    """Limits: large, large, small."""
    checks = {}
    c.start_all([large, large, small])
    checks["the primary has the larger limit"] = c.primary() in (0, 1)
    checks["nothing aborts before a client registers"] = c.settled() == [0, 1, 2]
    checks["the client is served"] = c.repl(CREATE_1) is not None
    checks["replica 2 (smaller limit) aborts"] = c.wait_abort(2) is not None
    aborts = 0
    for _ in range(c.options.restarts):
        c.start(2, small)
        aborts += c.wait_abort(2) is not None
    checks[f"replica 2 aborts on {c.options.restarts}/{c.options.restarts} restarts"] = (
        aborts == c.options.restarts
    )
    checks["replicas 0 and 1 stay up and serve"] = (
        c.alive(0) and c.alive(1) and c.repl(LOOKUP_1) is not None
    )
    c.start(2, large)
    c.wait_listening(2)
    checks["replica 2 recovers with the same limit as the others"] = (
        c.repl(CREATE_2) is not None and c.settled() == [0, 1, 2]
    )
    return checks


def scenario_mixed(c):
    return mismatch(c, LARGE, SMALL)


def scenario_development(c):
    return mismatch(c, PRODUCTION, DEVELOPMENT)


def scenario_mixed_quorum(c):
    checks = {}
    c.start_all([SMALL, LARGE, SMALL])
    checks["the primary has the larger limit"] = c.primary() == 1
    c.repl(CREATE_1, timeout=8.0)  # May or may not get a reply before the backups abort.
    checks["both backups (smaller limit) abort"] = (
        c.wait_abort(0) is not None and c.wait_abort(2) is not None
    )
    checks["the cluster has no quorum, a client gets no reply"] = c.repl(CREATE_2, 10.0) is None
    c.start(0, LARGE)
    c.start(2, LARGE)
    c.wait_listening(0, 2)
    checks["the cluster recovers with equal limits"] = (
        c.repl(CREATE_2) is not None and c.settled() == [0, 1, 2]
    )
    return checks


def control(c, flags, client_after_restart=True):
    checks = {}
    c.start_all(flags)
    checks["the primary is replica 1"] = c.primary() == 1
    checks["a client is served"] = c.repl(CREATE_1) is not None
    checks["nothing aborts"] = c.settled() == [0, 1, 2]
    c.stop(0, 1, 2)
    c.start_all(flags)
    checks["nothing aborts when the register is replayed"] = (
        not client_after_restart or c.repl(LOOKUP_1) is not None
    ) and c.settled() == [0, 1, 2]
    return checks


def scenario_control_small(c):
    return control(c, [SMALL, SMALL, SMALL])


def scenario_control_large(c):
    return control(c, [LARGE, LARGE, LARGE])


def scenario_control_primary(c):
    # The restart moves the primary to replica 2, which has the larger limit. A new client would
    # then be the trigger of the claim, so only replay the register of the first client.
    return control(c, [LARGE, SMALL, LARGE], client_after_restart=False)


def scenario_rolling_raise(c):
    checks = {}
    c.start_all([DEVELOPMENT] * 3)
    checks["a client is served"] = c.repl(CREATE_1) is not None
    checks["nothing aborts while the limits are equal"] = c.settled() == [0, 1, 2]
    # Restart a backup (the next primary) first, then the primary.
    for i in (2, 1):
        c.stop(i)
        c.start(i, PRODUCTION)
        c.wait_listening(i)
    checks["the primary has the larger limit"] = c.wait_primary() in (1, 2)
    checks["a client is served halfway through"] = c.repl(CREATE_2, 25.0) is not None
    checks["replica 0 (not restarted yet) aborts"] = c.wait_abort(0) is not None
    c.start(0, PRODUCTION)
    c.wait_listening(0)
    checks["the finished roll is healthy"] = (
        c.repl(LOOKUP_1) is not None and c.settled() == [0, 1, 2]
    )
    return checks


def scenario_uniform_shrink(c):
    checks = {}
    c.start_all([PRODUCTION] * 3)
    checks["a client is served"] = c.repl(CREATE_1) is not None
    checks["nothing aborts while the limits are equal"] = c.settled() == [0, 1, 2]
    c.stop(0, 1, 2)
    for i in range(3):
        c.start(i, DEVELOPMENT)
    # Without a quorum the last replica cannot commit, so it does not get as far as the register.
    checks["two replicas abort although all limits are equal"] = len(c.wait_aborts(2)) >= 2
    checks["the cluster has no quorum, a client gets no reply"] = c.repl(LOOKUP_1, 8.0) is None
    c.stop(*[i for i in range(3) if c.alive(i)])
    c.start_all([PRODUCTION] * 3)
    checks["the old limit recovers the cluster and its data"] = (
        c.repl(LOOKUP_1) is not None and c.settled() == [0, 1, 2]
    )
    return checks


def scenario_uniform_shrink_checkpointed(c):
    checks = {}
    c.start_all([PRODUCTION] * 3)
    checks["one client sends 1200 small batches"] = c.load(1200)
    checks["nothing aborts while the limits are equal"] = c.settled() == [0, 1, 2]
    c.stop(0, 1, 2)
    # Without this, the scenario would silently repeat the previous one.
    checks["a checkpoint covers the only register"] = min(map(c.checkpoint, range(3))) >= 959
    c.start_all([DEVELOPMENT] * 3)
    checks["nothing aborts with the smaller limits, a new client is served"] = (
        c.repl(CREATE_1) is not None and c.settled() == [0, 1, 2]
    )
    return checks


SCENARIOS = {
    "mixed": scenario_mixed,
    "mixed-quorum": scenario_mixed_quorum,
    "development": scenario_development,
    "control-small": scenario_control_small,
    "control-large": scenario_control_large,
    "control-primary": scenario_control_primary,
    "rolling-raise": scenario_rolling_raise,
    "uniform-shrink": scenario_uniform_shrink,
    "uniform-shrink-checkpointed": scenario_uniform_shrink_checkpointed,
}


def run(options, name):
    cluster = Cluster(options, name)
    try:
        checks = SCENARIOS[name](cluster)
        error = None
    except Exception as e:  # Report a broken run as such. It is not an observation.
        checks, error = {}, repr(e)
    finally:
        cluster.kill()
    return name, checks, error, cluster.notes


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--tigerbeetle", default=DEFAULT_BINARY)
    shared_memory = "/dev/shm" if os.path.isdir("/dev/shm") else tempfile.gettempdir()
    parser.add_argument("--work", default=shared_memory, help="where data files go")
    parser.add_argument("--logs", default=None, help="keep the replicas' logs here")
    parser.add_argument("--only", default=",".join(SCENARIOS))
    parser.add_argument("--restarts", type=int, default=2)
    options = parser.parse_args()
    options.started = time.monotonic()
    options.scratch = tempfile.mkdtemp(prefix="mixed-limits-", dir=options.work)
    options.logs = options.logs or tempfile.mkdtemp(prefix="mixed-limits-logs-")
    names = options.only.split(",")

    version = subprocess.run(
        [options.tigerbeetle, "version", "--verbose"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    ).stdout
    for key in ("TigerBeetle version", "build.mode", "process.verify", "process.git_commit"):
        print(next((line for line in version.splitlines() if line.startswith(key)), key + "=?"))

    ok = True
    options.template = tempfile.mkdtemp(prefix="mixed-limits-template-", dir=shared_memory)
    try:
        formats = [
            subprocess.Popen(
                [
                    options.tigerbeetle,
                    "format",
                    "--cluster=0",
                    f"--replica={i}",
                    "--replica-count=3",
                    f"{options.template}/{i}.tigerbeetle",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for i in range(3)
        ]
        assert all(p.wait() == 0 for p in formats), "format failed"

        with concurrent.futures.ThreadPoolExecutor(len(names)) as pool:
            results = list(pool.map(lambda name: run(options, name), names))
    finally:
        shutil.rmtree(options.template, ignore_errors=True)
        shutil.rmtree(options.scratch, ignore_errors=True)

    for name, checks, error, notes in results:
        print(f"\n=== {name}")
        for note in notes:
            print(f"  {note}")
        if error:
            ok = False
            print(f"  BROKEN RUN: {error}")
        for check, passed in checks.items():
            ok = ok and passed
            print(f"  [{'observed' if passed else 'NOT OBSERVED'}] {check}")
    print(f"\nlogs: {options.logs}")
    print(f"elapsed: {time.monotonic() - options.started:.0f}s")
    print("result:", "every expectation was observed" if ok else "SOME EXPECTATIONS FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
