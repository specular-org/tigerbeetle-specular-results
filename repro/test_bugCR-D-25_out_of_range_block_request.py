#!/usr/bin/env python3
"""
A replica with a smaller --limit-storage aborts with "reached unreachable code" when a peer asks it
for a grid block whose address lies beyond the smaller limit.

Level 0: only the public command line of an unmodified `tigerbeetle` binary (format, start,
benchmark) and ordinary process restarts. No fault injection, no forged message, no source change.

Scenario ("bug"), a cluster of 6 replicas on localhost:
  1. Replica 0 runs with --limit-storage=3GiB, replicas 1-5 with the default limit (16TiB).
  2. Replica 5 goes offline, then replica 0. The other four keep serving writes until their data
     has grown past replica 0's limit and past one checkpoint.
  3. Replicas 0 and 5 come back together. Replica 5 state syncs and asks every peer for the blocks
     it lacks; replica 0 is still catching up. Replica 0 receives a request for a block address
     that its free set cannot represent, and aborts.

Other scenarios:
  no-peer      Control. As "bug", but replica 5 stays offline. Replica 0 stops with the documented
               error (exit code 4 or 5, "restart the replica increasing '--limit-storage'").
  equal-limit  Control. As "bug", but replica 0 has the default limit. Replica 0 is asked for the
               same kind of addresses, cannot serve them, ignores the requests and stays up.
  in-range     Control. As "bug", but the data still fits in replica 0's limit, and replica 5
               returns once replica 0 is up. Replica 0 is asked only for addresses within its
               limit and stays up.
               These two controls log at debug level to verify that replica 0 really was asked.
  production   As "bug", but replica 0 comes back with production flags (no --development, Direct
               IO) on a real disk. It is slow to start there, so replica 5 returns once it is up.
  backtrace    As "bug", but replica 0 runs the official debug build under gdb, to name the frames.
  quorum       What a client sees when the vote of replica 0 is needed. Replica 5 is state syncing
               when two other replicas, one of them the primary, are lost. Replica 0 comes back as
               the 4th of 6 replicas, which is exactly the quorum for electing a new primary,
               under a supervisor that restarts it when it exits. A replica that has just started
               votes after 6 seconds without a heartbeat, so it must live that long. Replica 5 runs
               the official debug build, only because that makes its sync last longer than those
               6 seconds despite the small amount of data.
  quorum-equal-limit
               Control. As "quorum", but replica 0 has the default limit.
In both quorum scenarios the question is whether the new primary is active while replica 5 is
still syncing, or only once it has finished and stops asking for blocks. The time at which the
client is served is printed but not judged: once there is a new primary, replica 0 state syncs and
stops at its own limit, as documented, so that time does not depend on the panic alone.

Usage:
  test_bugCR-D-25_out_of_range_block_request.py [--trials N] [--jobs J] [--log-debug] [SCENARIO ...]
Environment:
  TB_BIN        tigerbeetle binary under test (default: the official 0.18.2 release, downloaded)
  TB_BIN_DEBUG  binary with symbols for "backtrace" (default: the official 0.18.2 debug build)
  TB_WORK       scratch directory, about 30GiB per concurrent trial (default: /dev/shm)
  TB_DISK       directory on a real disk for "production", about 4GiB (default: the current one)
  TB_LOGS       where to keep the replica logs (default: next to the scratch directory)
"""
import argparse
import concurrent.futures
import datetime
import hashlib
import io
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "..", "confirmation", "CR-D-25", "dl")
RELEASE = "https://github.com/tigerbeetle/tigerbeetle/releases/download/0.18.2/"
OFFICIAL = {  # name -> (directory, sha256 of the zip as published on the release page)
    "tigerbeetle-x86_64-linux.zip":
        ("0.18.2", "96b2ae5a306d6df8972b8c28b701d5384573c049c30d2e6d77641b8e33634aca"),
    "tigerbeetle-x86_64-linux-debug.zip":
        ("0.18.2-debug", "40fa5204e41ee247e2ecb94cd9d696e81a14b15e75c767fd7a8d1186dd8a0987"),
}

REPLICAS = 6
SMALL = 0     # Runs with the smaller limit.
SYNCING = 5   # Falls far enough behind to need state sync.
SMALL_LIMIT = ["--limit-storage=3GiB"]
# The free set of a replica is a bit set of whole 4096-block shards. A 3GiB limit gives one shard.
SMALL_FREE_SET_BLOCKS = 4096
LIMIT_MESSAGE = "restart the replica increasing '--limit-storage'"

SCENARIOS = ["bug", "no-peer", "equal-limit", "in-range", "production", "backtrace", "quorum",
             "quorum-equal-limit"]


def official(name):
    directory, sha256 = OFFICIAL[name]
    path = os.path.join(CACHE, directory, "tigerbeetle")
    if not os.path.exists(path):
        data = urllib.request.urlopen(RELEASE + name, timeout=60).read()
        assert hashlib.sha256(data).hexdigest() == sha256, "unexpected release digest"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        zipfile.ZipFile(io.BytesIO(data)).extract("tigerbeetle", os.path.dirname(path))
        os.chmod(path, 0o755)
    return os.path.abspath(path)


class Cluster:
    def __init__(self, scenario, trial, port, options):
        self.name = f"{scenario}#{trial}"
        self.scenario = scenario
        self.options = options
        self.data = os.path.join(options.work, f"crd25-{os.getpid()}-{scenario}-{trial}")
        self.logs = os.path.join(options.logs, f"{scenario}-{trial}")
        shutil.rmtree(self.logs, ignore_errors=True)
        os.makedirs(self.logs)
        os.makedirs(self.data)
        self.addresses = ",".join(f"127.0.0.1:{port + i}" for i in range(REPLICAS))
        for i in range(REPLICAS):
            with socket.socket() as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(("127.0.0.1", port + i))  # Fail early if the port is taken.
        self.processes = {}
        self.moved = {}
        self.began = time.time()

    def say(self, *what):
        print(f"[{self.name} {time.time() - self.began:5.1f}s]", *what, flush=True)

    def file(self, replica):
        return self.moved.get(replica) or os.path.join(self.data, f"r{replica}.tigerbeetle")

    def format(self, replica):
        subprocess.run(
            [self.options.binary, "format", "--development", "--cluster=0",
             f"--replica={replica}", f"--replica-count={REPLICAS}", self.file(replica)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=True, timeout=30)

    def start(self, replica, flags=(), suffix="", binary=None, prefix=(), production=False):
        # --development only because tmpfs has no Direct IO. --limit-request restores the
        # production batch size that --development would shrink.
        log = os.path.join(self.logs, f"r{replica}{suffix}.log")
        storage = [] if production else ["--development", "--limit-request=1MiB"]
        command = [*prefix, binary or self.options.binary, "start", *storage, "--experimental",
                   f"--addresses={self.addresses}", *flags, self.file(replica)]
        with open(log, "ab") as out:
            self.processes[replica] = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
        return self.processes[replica], log

    def stop(self, replica):
        process = self.processes.pop(replica, None)
        if process is None:
            return
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()

    def load(self, batches, size, clients=1):
        with open(os.path.join(self.logs, "load.log"), "ab") as out:
            subprocess.run(
                [self.options.binary, "benchmark", f"--addresses={self.addresses}",
                 f"--transfer-count={batches * size}", f"--transfer-batch-count={size}",
                 f"--clients={clients}", "--account-count=1000", "--query-count=0"],
                stdin=subprocess.DEVNULL, stdout=out, stderr=out, check=True, timeout=60)

    def run(self):
        try:
            return self.run_scenario()
        finally:
            for replica in list(self.processes):
                self.stop(replica)
            shutil.rmtree(self.data, ignore_errors=True)
            for path in self.moved.values():
                os.unlink(path)

    def run_scenario(self):
        small = [] if self.scenario.endswith("equal-limit") else SMALL_LIMIT
        for replica in range(REPLICAS):
            self.format(replica)
        for replica in range(REPLICAS):
            self.start(replica, small if replica == SMALL else ())
        logs = [os.path.join(self.logs, f"r{replica}.log") for replica in range(REPLICAS)]
        self.wait(lambda: all("listening on" in self.read(log) for log in logs), 20)
        assert all(process.poll() is None for process in self.processes.values()), "startup failed"
        self.load(5, 500)
        self.stop(SYNCING)
        self.load(1040, 10, clients=8)  # One wrap of the log: replica 5 now needs state sync.
        self.stop(SMALL)
        self.say(f"replicas {SYNCING} and {SMALL} are offline")
        if self.scenario == "production":  # Move the data file to a real disk while offline.
            path = os.path.join(self.options.disk, os.path.basename(self.data) + ".tigerbeetle")
            shutil.copyfile(self.file(SMALL), path)
            self.moved[SMALL] = path
        large = 150 if self.scenario == "in-range" else 400
        self.load(large, 4000, clients=4)
        self.load(930 - large, 10, clients=8)
        size = os.path.getsize(self.file(1)) >> 20
        assert all(self.processes[replica].poll() is None for replica in range(1, 5))
        self.say(f"four replicas kept serving writes; data file of replica 1: {size}MiB")

        debug = self.options.log_debug or self.scenario in ("equal-limit", "in-range")
        flags = [*small, *(["--log-debug"] if debug else [])]
        if self.scenario.startswith("quorum"):
            return self.run_quorum(flags)
        if self.scenario in ("backtrace", "production", "in-range"):
            # Let replica 0 join before the syncing replica returns: the first two start slowly,
            # and with less data the sync would be over before replica 0 is connected.
            if self.scenario != "backtrace":
                process, log = self.start(
                    SMALL, flags, "-back", production=self.scenario == "production")
            else:
                process, log = self.start(
                    SMALL, flags, "-back", self.options.binary_debug,
                    ["gdb", "-q", "-batch", "-nx", "-ex", "handle SIGPIPE nostop noprint pass",
                     "-ex", "run", "-ex", "bt 14", "--args"])
            self.wait(lambda: "state_machine_open_callback" in self.read(log), 40)
            self.start(SYNCING, (), "-back")
        else:
            if self.scenario != "no-peer":
                self.start(SYNCING, (), "-back")
            process, log = self.start(SMALL, flags, "-back")
        back = [SMALL] if self.scenario == "no-peer" else [SMALL, SYNCING]
        self.say("back online: replicas", back)

        # These need longer: gdb and a real disk are slow, and without a peer replica 0 first
        # catches up for a while before it reaches its own limit.
        slow = {"backtrace": 3, "production": 3, "no-peer": 5}
        watch = self.options.watch * slow.get(self.scenario, 1)
        came_back = time.time()
        self.wait(lambda: process.poll() is not None, watch)
        self.say(f"watched replica {SMALL} for {time.time() - came_back:.1f}s")
        status = process.poll()
        self.stop(SMALL)  # If it is still up. Now the log is complete.
        return self.classify(status, self.trim(log))

    def run_quorum(self, flags):
        _, log = self.start(SYNCING, (), "-back", self.options.binary_debug)
        self.wait(lambda: "sync: ops=" in self.read(log), 40)
        assert "sync: ops=" in self.read(log), "replica 5 did not start to sync"
        views = re.findall(r"view=(?:\d+\.\.)?(\d+) (?:primary|backup)", self.read(
            os.path.join(self.logs, "r2.log")) + self.read(os.path.join(self.logs, "r3.log")))
        primary = max(map(int, views)) % REPLICAS
        full = [replica for replica in range(1, 5) if replica != primary]
        # Keep the replica that is next in line to become the primary.
        other = next(replica for replica in reversed(full) if replica != (primary + 1) % REPLICAS)
        self.stop(primary)
        self.stop(other)
        self.say(f"replica {SYNCING} is syncing; lost replicas {primary} (primary) and {other}")

        exits, stopping, began = [], threading.Event(), time.time()

        def supervise():
            while not stopping.is_set():
                attempt = len(exits)
                process, log = self.start(SMALL, flags, f"-back{attempt}")
                while process.poll() is None and not stopping.is_set():
                    time.sleep(0.02)
                if process.poll() is not None:
                    text = self.read(log)
                    kind = "PANIC" if "panic: reached unreachable code" in text else (
                        "LIMIT" if LIMIT_MESSAGE in text else f"status={process.poll()}")
                    exits.append((round(time.time() - began, 1), kind))
        supervisor = threading.Thread(target=supervise)
        supervisor.start()

        served = None
        with open(os.path.join(self.logs, "client.log"), "ab") as out:
            client = subprocess.Popen(
                [self.options.binary, "benchmark", f"--addresses={self.addresses}",
                 "--transfer-count=100", "--transfer-batch-count=10", "--account-count=10",
                 "--query-count=0"], stdin=subprocess.DEVNULL, stdout=out, stderr=out)
        try:
            client.wait(self.options.watch)
            served = round(time.time() - began, 1) if client.returncode == 0 else None
        except subprocess.TimeoutExpired:
            client.kill()
            client.wait()
        self.wait(lambda: "all tables synced" in self.read(log), self.options.watch)
        if self.scenario == "quorum":  # Does the cluster survive replica 0 reaching its limit?
            self.wait(lambda: any(kind == "LIMIT" for _, kind in exits), self.options.watch)
        stopping.set()
        supervisor.join()
        survivors = [replica for replica in self.processes
                     if replica != SMALL and self.processes[replica].poll() is None]
        elected = min(filter(None, (
            self.logged(os.path.join(self.logs, f"r{replica}.log"),
                        "transition_to_normal_from_view_change_status: .* primary", began)
            for replica in full if replica not in (primary, other))), default=None)
        synced = self.logged(log, "all tables synced", began)
        panics = [when for when, kind in exits if kind == "PANIC"]
        limits = [when for when, kind in exits if kind == "LIMIT"]
        others = [(when, kind) for when, kind in exits if kind not in ("PANIC", "LIMIT")]
        self.say(f"seconds after the primary was lost: replica {SYNCING} finished syncing: "
                 f"{synced}; new primary active: {elected}; client served: {served}")
        self.say(f"replica {SMALL} panicked at {panics}, stopped with the documented limit error"
                 f" {len(limits)} times from {limits[:1]}, other exits: {others};"
                 f" replicas {survivors} stayed up")
        prompt = elected and (synced is None or elected < synced)
        result = "ELECTION DURING SYNC" if prompt else "ELECTION HELD UP UNTIL SYNC ENDED"
        return self.scenario, f"{result} (new primary: {elected}s, panics: {len(panics)})"

    def logged(self, log, event, began):
        """When a replica first logged an event after `began`, in seconds since then."""
        for line in re.findall(rf"^(\S+ \S+)Z .*{event}", self.read(log), re.M):
            when = datetime.datetime.strptime(line, "%Y-%m-%d %H:%M:%S.%f")
            after = when.replace(tzinfo=datetime.timezone.utc).timestamp() - began
            if after >= 0:
                return round(after, 1)
        return None

    @staticmethod
    def read(path):
        with open(path, "rb") as file:
            return file.read().decode("utf-8", "replace")

    @staticmethod
    def trim(log):
        """Debug logs are huge. Of the debug lines, keep only those about block requests."""
        with open(log, "rb") as file:
            lines = [line for line in file if b" debug(" not in line or b"on_get_blocks:" in line]
        with open(log, "wb") as file:
            file.writelines(lines)
        return b"".join(lines).decode("utf-8", "replace")

    @staticmethod
    def wait(condition, seconds):
        deadline = time.time() + seconds
        while time.time() < deadline and not condition():
            time.sleep(0.02)

    def classify(self, status, text):
        lines = text.splitlines()
        decisive = [line for line in lines if re.search(
            r"panic:|error\(vsr\)|SIGABRT|transition_to_normal|^#\d+ ", line)]
        requests = re.findall(r"on_get_blocks: reading block \(replica=(\d+) address=(\d+)", text)
        beyond = [address for _, address in requests if int(address) > SMALL_FREE_SET_BLOCKS]
        if requests:  # Only with --log-debug.
            ignored = text.count("on_get_blocks: error: invalid_checksum")
            decisive.append(f"blocks requested from replica {SMALL}: {len(requests)}, of which "
                            f"{len(beyond)} beyond address {SMALL_FREE_SET_BLOCKS}; "
                            f"ignored because it does not have the block: {ignored}; "
                            f"last request: replica={requests[-1][0]} address={requests[-1][1]}")
        if self.scenario == "backtrace" and "received signal SIGABRT" in text:
            status = "SIGABRT (under gdb)"
        if "panic: reached unreachable code" in text:
            result = "PANIC"
        elif status in (4, 5) and LIMIT_MESSAGE in text:
            result = "DOCUMENTED LIMIT ERROR"
        elif status is None:
            result = "ALIVE"
            if (self.scenario == "equal-limit" and not beyond or
                    self.scenario == "in-range" and (beyond or not requests)):
                result = "INCONCLUSIVE, not asked for the addresses that this control is about"
        else:
            result = f"OTHER (status={status})"
        self.say(f"replica {SMALL}: {result}, exit status {status}")
        for line in decisive:
            print(f"    {line[:230]}", flush=True)
        return self.scenario, result


def main():
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("scenarios", nargs="*", metavar="SCENARIO", default=[])
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--port", type=int, default=21100,
                        help="first port; keep it below the ephemeral port range")
    parser.add_argument("--watch", type=float, default=12, help="seconds to watch replica 0")
    parser.add_argument("--log-debug", action="store_true")
    options = parser.parse_args()
    scenarios = options.scenarios or ["bug", "no-peer", "equal-limit", "in-range"]
    assert all(scenario in SCENARIOS for scenario in scenarios), f"scenarios: {SCENARIOS}"

    options.binary = os.environ.get("TB_BIN") or official("tigerbeetle-x86_64-linux.zip")
    if {"backtrace", "quorum", "quorum-equal-limit"} & set(scenarios):
        options.binary_debug = (os.environ.get("TB_BIN_DEBUG") or
                                official("tigerbeetle-x86_64-linux-debug.zip"))
    options.work = os.environ.get("TB_WORK", "/dev/shm")
    options.disk = os.environ.get("TB_DISK", os.getcwd())
    options.logs = os.environ.get("TB_LOGS", os.path.join(options.work, "crd25-logs"))
    version = subprocess.run([options.binary, "version"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    print("binary under test:", version.stdout.decode().strip(), flush=True)

    runs = [(scenario, trial) for trial in range(options.trials) for scenario in scenarios]
    with concurrent.futures.ThreadPoolExecutor(options.jobs) as pool:
        futures = [
            pool.submit(lambda s=scenario, t=trial, p=options.port + 10 * index:
                        Cluster(s, t, p, options).run())
            for index, (scenario, trial) in enumerate(runs)]
        results = [future.result() for future in futures]

    print("--- summary")
    for scenario in scenarios:
        outcomes = [result for name, result in results if name == scenario]
        triggered = sum(outcome.startswith(("PANIC", "ELECTION HELD UP")) for outcome in outcomes)
        print(f"{scenario:12s} {triggered}/{len(outcomes)} triggered   {outcomes}")
    expected = {"bug": "PANIC", "backtrace": "PANIC", "no-peer": "DOCUMENTED LIMIT ERROR",
                "equal-limit": "ALIVE", "in-range": "ALIVE", "production": "PANIC",
                "quorum": "ELECTION HELD UP", "quorum-equal-limit": "ELECTION DURING SYNC"}
    reproduced = all(result.startswith(expected[name]) for name, result in results)
    print("BUG REPRODUCED, controls as expected" if reproduced else "NOT ALL AS EXPECTED")
    return 0 if reproduced else 1


if __name__ == "__main__":
    sys.exit(main())
