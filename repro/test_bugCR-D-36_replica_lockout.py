#!/usr/bin/env python3
"""Clients that fill every connection slot of a replica lock out a returning replica.

Everything goes through public interfaces: the unmodified `tigerbeetle` binary (format/start, no
experimental flags) and the public C client library (`tb_client_init` / `tb_client_submit`).
Nothing in the system under test is slowed down, patched or injected. The test only decides when
processes are started and stopped.

With default flags a replica of a 3-replica cluster has 2 + 32 + 1 = 35 connection slots.

Scenarios (each trial is its own cluster on its own ports):

  returning  Replica 2 is down for the whole trial (the one failure the cluster tolerates).
             Replica 0 is killed, N new clients start, and replica 0 is started again after
             DELAY seconds. Two of three replicas are then healthy, so requests should complete.

  bringup    No failure at all. Replica 2 starts, N clients start, replica 1 starts, replica 0
             starts. This is the test sketched by the maintainers in PR #3748.

  established  Like `returning`, but no client is new: all clients have run for at least 33 s and
             keep sending requests. Replica 0 is killed and started again after DELAY seconds.
             The clients are started together, or evenly over SPREAD seconds.

  rejoin     Like `established`, but replica 2 is up. The cluster stays available, but the
             restarted replica 0 cannot rejoin.

  ping       One client, one replica. Shows when the replica identifies the client and what the
             client library does with the ping that is meant to identify it.

Exit code: 1 if a replica was locked out (the bug), 0 if not, 2 if a trial could not be run.

Usage:

  test_bugCR-D-36_replica_lockout.py --server BIN --lib libtb_client.so SPEC [SPEC ...]

  SPEC is scenario[:key=value,...], for example `returning:clients=40,delay=8,trials=5` or
  `established:delay=2,spread=30` (`spread` is for `established` and `rejoin`).
  All trials of one invocation run at the same time (about 2.2 GiB of memory per replica).
  Data files go to --data (tmpfs by default), logs and results to --dir.

How the binaries were built (from a clean export of the source, no changes to src/):

  zig build install    -Drelease     # tigerbeetle
  zig build clients:c  -Drelease     # src/clients/c/lib/x86_64-linux-gnu.2.27/libtb_client.so

`clients:c` builds the library for every platform. For the recorded runs, a step added to a scratch
copy of build.zig built the same x86_64-linux-gnu.2.27 library only.
"""

import argparse
import collections
import ctypes
import datetime
import hashlib
import json
import os
import random
import re
import select
import shutil
import signal
import socket
import statistics
import struct
import subprocess
import sys
import time

REPLICA_COUNT = 3
CLIENTS_LIMIT_DEFAULT = 32  # cli.zig: clients_max / 2 = pipeline 8 + 24 queued requests
SLOTS = (REPLICA_COUNT - 1) + CLIENTS_LIMIT_DEFAULT + 1  # message_bus.zig: connections_max
# A replica checks for a slot on every 10 ms tick, and connects with at most 1 s of backoff.
LOCKOUT_THRESHOLD_S = 5.0


# ------------------------------------------------------------------------------------------------
# Public C client, through ctypes.


class TBClient(ctypes.Structure):
    _fields_ = [("opaque", ctypes.c_uint64 * 4)]


class TBBatch(ctypes.Structure):
    _fields_ = [
        ("user_data", ctypes.c_void_p),
        ("data", ctypes.c_void_p),
        ("data_size", ctypes.c_uint32),
        ("user_tag", ctypes.c_uint16),
        ("operation", ctypes.c_uint8),
        ("status", ctypes.c_uint8),
        ("opaque", ctypes.c_uint8 * 64),
    ]


COMPLETION = ctypes.CFUNCTYPE(
    None,
    ctypes.c_size_t,
    ctypes.POINTER(TBBatch),
    ctypes.c_uint64,
    ctypes.c_void_p,
    ctypes.c_uint32,
)
LOG_CALLBACK = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
TB_OPERATION_CREATE_ACCOUNTS = 146
TB_CREATE_ACCOUNT_CREATED = 0xFFFFFFFF


def account(account_id):
    """One 128-byte tb_account_t."""
    zero = b"\0" * 16
    return (
        account_id.to_bytes(16, "little")
        + zero * 5
        + struct.pack("<QIIIHHQ", 0, 0, 0, 1, 1, 0, 0)  # ..., ledger=1, code=1, flags, timestamp
    )


def emit(record):
    os.write(1, (json.dumps(record) + "\n").encode())


def clients_main(lib_path, addresses, count, id_base, debug_log, think_ms, spread_ms):
    """Starts `count` clients; each creates one account. Runs until stdin is closed.

    With `think_ms`, each client creates its next account that long after the previous reply.
    With `spread_ms`, the clients are started evenly over that time instead of at once.
    """
    tb = ctypes.CDLL(lib_path)
    tb.tb_client_init.argtypes = [
        ctypes.POINTER(TBClient),
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_uint32,
        ctypes.c_size_t,
        COMPLETION,
    ]
    tb.tb_client_submit.argtypes = [ctypes.POINTER(TBClient), ctypes.POINTER(TBBatch)]

    if debug_log:

        @LOG_CALLBACK
        def on_log(_level, text, size):
            emit({"log": ctypes.string_at(text, size).decode(errors="replace"), "t": time.time()})

        assert tb.tb_client_register_log_callback(on_log, ctypes.c_bool(True)) == 0

    @COMPLETION
    def on_completion(context, batch, _timestamp, result, result_size):
        now = time.time()
        created = False
        if batch.contents.status == 0 and result_size == 16:
            _, status, _ = struct.unpack("<QII", ctypes.string_at(result, 16))
            created = status == TB_CREATE_ACCOUNT_CREATED
        emit({"done": context, "t": now, "sent": sent[context], "created": created})
        finished.append((now + think_ms / 1000, context))

    clients = [TBClient() for _ in range(count)]
    batches, bodies = [None] * count, [None] * count  # Must stay alive until the reply.
    submitted, sent = [0] * count, [0.0] * count
    finished = collections.deque()
    address_bytes = addresses.encode()

    def submit(i):
        account_id = id_base + i * 1_000_000 + submitted[i]
        bodies[i] = ctypes.create_string_buffer(account(account_id), 128)
        batches[i] = TBBatch(
            data=ctypes.addressof(bodies[i]), data_size=128, operation=TB_OPERATION_CREATE_ACCOUNTS
        )
        submitted[i] += 1
        sent[i] = time.time()
        assert tb.tb_client_submit(clients[i], batches[i]) == 0

    def start(i):
        started = time.time()
        status = tb.tb_client_init(
            clients[i], bytes(16), address_bytes, len(address_bytes), i, on_completion
        )
        assert status == 0, f"tb_client_init: {status}"
        submit(i)
        emit({"start": i, "t": started})

    begin, running, poll_s = time.time(), 0, None
    while not select.select([sys.stdin], [], [], poll_s)[0] if running else True:
        while running < count and time.time() >= begin + running * spread_ms / 1000 / count:
            start(running)
            running += 1
        while think_ms and finished and finished[0][0] <= time.time():
            submit(finished.popleft()[1])
        poll_s = 0.02 if think_ms or running < count else None
    os._exit(0)


# ------------------------------------------------------------------------------------------------
# Processes.


def copy_sparse(source, target):
    subprocess.run(["cp", "--sparse=always", source, target], check=True)


def template_path(directory, index, count):
    return f"{directory}/{index}-of-{count}.tigerbeetle"


def format_templates(server, directory):
    """Formats each data file once with `tigerbeetle format`; the trials use copies of them.

    The copies have the same content, with the zeroed parts of the 1 GiB log stored as holes.
    Together with tmpfs, which TigerBeetle supports in production mode "for removing disk speed
    from the equation" (stdx/io/linux.zig), this keeps the time to start a replica short.
    """
    os.makedirs(directory)

    def run(index, count):
        path = template_path(directory, index, count)
        return path, subprocess.Popen(
            [server, "format", "--cluster=0", f"--replica={index}", f"--replica-count={count}",
             path + ".full"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            preexec_fn=die_with_parent,
        )  # fmt: skip

    for path, process in [run(i, REPLICA_COUNT) for i in range(REPLICA_COUNT)] + [run(0, 1)]:
        assert process.wait() == 0, f"format failed: {path}"
        copy_sparse(path + ".full", path)
        os.unlink(path + ".full")


def prepare_templates(server, directory):
    """Formats the templates on first use of a server binary and keeps them for later runs."""
    with open(server, "rb") as binary:
        digest = hashlib.sha256(binary.read()).hexdigest()[:12]
    templates = os.path.abspath(f"{directory}/templates-{digest}")
    if not os.path.isdir(templates):
        staging = f"{templates}.{os.getpid()}"
        format_templates(server, staging)
        try:
            os.rename(staging, templates)
        except OSError:  # Another invocation was faster.
            shutil.rmtree(staging)
    return templates


def die_with_parent():
    ctypes.CDLL(None).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG


class Replica:
    def __init__(self, trial, index, count):
        self.trial, self.index = trial, index
        self.data = f"{trial['data']}/0_{index}.tigerbeetle"
        self.log_path = f"{trial['dir']}/r{index}.log"
        self.process = None
        copy_sparse(template_path(trial["templates"], index, count), self.data)

    def start(self):
        with open(self.log_path, "ab") as log:
            self.process = subprocess.Popen(
                [self.trial["server"], "start", f"--addresses={self.trial['addresses']}",
                 "--cache-grid=64MiB", self.data],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, preexec_fn=die_with_parent,
            )  # fmt: skip
        return time.time()

    def kill(self):
        self.process.kill()
        self.process.wait()

    def events(self, pattern, after=0.0):
        """Times (from the replica's own log) of the lines that match."""
        found = []
        regex = re.compile(pattern)
        with open(self.log_path, errors="replace") as log:
            for line in log:
                if regex.search(line):
                    stamp = datetime.datetime.strptime(line[:23], "%Y-%m-%d %H:%M:%S.%f")
                    t = stamp.replace(tzinfo=datetime.timezone.utc).timestamp()
                    if t >= after:
                        found.append((t, line.rstrip("\n")))
        return found

    def wait_for(self, pattern, after=0.0, timeout=30.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            found = self.events(pattern, after)
            if found:
                return found[0]
            assert self.process.poll() is None, f"replica {self.index} exited: {self.log_path}"
            time.sleep(0.05)
        return None

    def sockets(self):
        """(connections held by the process, connections waiting in the kernel's accept queue)"""
        inodes = set()
        for fd in os.listdir(f"/proc/{self.process.pid}/fd"):
            try:
                link = os.readlink(f"/proc/{self.process.pid}/fd/{fd}")
            except OSError:
                continue
            if link.startswith("socket:["):
                inodes.add(link[8:-1])
        port = int(self.trial["addresses"].split(",")[self.index].rsplit(":", 1)[1])
        held = waiting = 0
        with open("/proc/net/tcp") as table:
            next(table)
            for line in table:
                column = line.split()
                local_port, state = int(column[1].split(":")[1], 16), column[3]
                if state == "0A" and local_port == port:
                    waiting = int(column[4].split(":")[1], 16)  # LISTEN: accept queue length
                elif state == "01" and column[9] in inodes:
                    held += 1
        return held, waiting


class Clients:
    def __init__(self, trial, name, count, id_base, debug_log=False, think_ms=0, spread=0.0):
        self.count = count
        self.path = f"{trial['dir']}/{name}.jsonl"
        with open(self.path, "wb") as out, open(self.path + ".err", "wb") as err:
            self.process = subprocess.Popen(
                [sys.executable, "-I", os.path.abspath(__file__), "_clients", trial["lib"],
                 trial["addresses"], str(count), str(id_base), str(int(debug_log)), str(think_ms),
                 str(round(spread * 1000))],
                stdin=subprocess.PIPE, stdout=out, stderr=err, preexec_fn=die_with_parent,
            )  # fmt: skip

    def records(self, key):
        with open(self.path) as lines:
            parsed = [json.loads(line) for line in lines if line.endswith("\n")]
        return [record for record in parsed if key in record]

    def wait(self, key, count, deadline):
        while time.time() < deadline:
            records = self.records(key)
            if len(records) >= count:
                return records
            assert self.process.poll() is None, f"client process exited: {self.path}.err"
            time.sleep(0.05)
        return self.records(key)

    def stop(self):
        self.process.stdin.close()
        self.process.wait(timeout=10)


# ------------------------------------------------------------------------------------------------
# Scenarios. All times in the results are seconds after the first client started.


def identified_by(target, source, after, deadline):
    """When did `target` accept and identify the connection of the lower-numbered `source`?"""
    while time.time() < deadline:
        found = target.events(
            rf"\b{target.index}: recv_update_peer: connection from replica={source.index}\b", after
        )
        if found:
            return found[0][0]
        time.sleep(0.05)
    return None


def next_ping(replica, after, t0):
    """When did a periodic ping next let `replica` identify a connection as a client's?"""
    found = replica.events(r"recv_update_peer: connection from client=", after)
    return found[0][0] - t0 if found else None


def warm_up(trial):
    """The cluster serves a request before anything is stopped."""
    warmup = Clients(trial, "warmup", 1, 1_000_000_000)
    assert len(warmup.wait("done", 1, time.time() + 60)) == 1, "cluster unhealthy before the test"
    warmup.stop()


def trial_returning(trial, result):
    replicas = [Replica(trial, i, REPLICA_COUNT) for i in range(REPLICA_COUNT)]
    r0, r1, _r2_down = replicas
    r1.start()
    r0.start()
    warm_up(trial)

    r0.kill()
    clients = Clients(trial, "clients", trial["clients"], 1)
    t0 = clients.wait("start", 1, time.time() + 20)[0]["t"]
    time.sleep(max(0.0, t0 + trial["delay"] - time.time()))
    result["slots_used_before_return"] = r1.sockets()[0]
    returned = r0.start()
    deadline = t0 + 75

    connected = r0.wait_for(r"\b0: on_connect: connected to=1\b", after=returned)[0]
    time.sleep(0.5)
    if not r1.events(r"\b1: recv_update_peer: connection from replica=0\b", after=connected):
        result["during_lockout"] = dict(zip(("held", "accept_queue"), r1.sockets()))
    identified = identified_by(r1, r0, connected, deadline)
    done = wait_for_requests(clients, trial["clients"], deadline)

    result["tcp_connected"] = connected - t0
    result["identified"] = identified and identified - t0
    result["lockout"] = (identified or deadline) - connected
    result["next_ping"] = next_ping(r1, connected, t0)
    # Evidence that the event loop of replica 1 keeps running: its periodic reconnects to replica 2.
    result["r1_reconnect_attempts_during_lockout"] = len(
        [t for t, _ in r1.events(r"\b1: on_connect: error to=2 ") if connected <= t
         and t <= (identified or deadline)]
    )  # fmt: skip
    summarize_requests(result, done, t0, connected, trial["clients"])
    clients.stop()


def trial_bringup(trial, result):
    replicas = [Replica(trial, i, REPLICA_COUNT) for i in range(REPLICA_COUNT)]
    r0, r1, r2 = replicas
    r2.start()
    assert r2.wait_for(r"listening on"), "replica 2 did not start"
    clients = Clients(trial, "clients", trial["clients"], 1)
    t0 = clients.wait("start", 1, time.time() + 20)[0]["t"]
    time.sleep(max(0.0, t0 + trial["delay"] - time.time()))
    result["slots_used_before_return"] = r2.sockets()[0]
    returned = r1.start()
    connected = r1.wait_for(r"\b1: on_connect: connected to=2\b", after=returned)[0]
    time.sleep(max(0.0, t0 + 2 * trial["delay"] - time.time()))
    r0.start()
    deadline = t0 + 75
    connected_0 = r0.wait_for(r"\b0: on_connect: connected to=1\b")[0]
    r0.wait_for(r"\b0: on_connect: connected to=2\b")
    time.sleep(0.5)
    if not r2.events(r"\b2: recv_update_peer: connection from replica=1\b"):
        result["during_lockout"] = dict(zip(("held", "accept_queue"), r2.sockets()))
    identified = identified_by(r2, r1, connected, deadline)
    identified_0 = identified_by(r1, r0, connected_0, deadline)
    done = wait_for_requests(clients, trial["clients"], deadline)

    result["tcp_connected"] = connected - t0
    result["identified"] = identified and identified - t0
    result["lockout"] = (identified or deadline) - connected
    result["lockout_r0_r1"] = (identified_0 or deadline) - connected_0
    result["all_replicas_running"] = connected_0 - t0
    result["next_ping"] = next_ping(r2, connected, t0)
    summarize_requests(result, done, t0, connected, trial["clients"])
    clients.stop()


def trial_established(trial, result):
    trial_restart(trial, result, others=1)


def trial_rejoin(trial, result):
    trial_restart(trial, result, others=2)


def trial_restart(trial, result, others):
    replicas = [Replica(trial, i, REPLICA_COUNT) for i in range(REPLICA_COUNT)]
    r0, running = replicas[0], replicas[1 : 1 + others]
    for replica in [*running, r0]:
        replica.start()
    warm_up(trial)

    spread = trial["spread"]
    clients = Clients(trial, "clients", trial["clients"], 1, think_ms=250, spread=spread)
    t0 = clients.wait("start", 1, time.time() + 20)[0]["t"]
    time.sleep(max(0.0, t0 + spread + 33 - time.time()))  # Every client has sent its 30 s ping.
    r0.kill()
    killed = time.time()
    time.sleep(trial["delay"])
    result["slots_used_before_return"] = running[0].sockets()[0]
    returned = r0.start()
    deadline = t0 + spread + 75

    connected, lockouts = [], []
    for target in running:
        pattern = rf"\b0: on_connect: connected to={target.index}\b"
        connected.append(r0.wait_for(pattern, after=returned)[0])
    for target, start in zip(running, connected):
        identified = identified_by(target, r0, start, deadline)
        lockouts.append((identified or deadline) - start)
        if target is running[0]:
            result["identified"] = identified and identified - t0
    done = []
    while time.time() < deadline and not any(record["t"] > connected[0] for record in done):
        time.sleep(0.5)
        done = clients.records("done")
    time.sleep(max(0.0, min(deadline, time.time() + 5) - time.time()))
    done = clients.records("done")

    result["next_ping"] = next_ping(running[0], connected[0], t0)
    result["killed"] = killed - t0
    result["tcp_connected"] = connected[0] - t0
    result["lockout"] = lockouts[0]
    result["lockout_by_replica"] = {f"r{r.index}": gap for r, gap in zip(running, lockouts)}
    summarize_requests(result, done, t0, connected[0], trial["clients"])
    result["healthy"] = service(done, t0 + spread + 20, t0 + spread + 32)
    result["while_r0_down"] = service(done, killed + 5, returned)
    clients.stop()


def service(done, start, end):
    """What the application gets out of the cluster between two points in time."""
    if end - start < 5:
        return None
    latencies = sorted(r["t"] - r["sent"] for r in done if r["created"] and start <= r["t"] < end)
    if not latencies:
        return {"replies_per_s": 0.0}
    return {
        "replies_per_s": len(latencies) / (end - start),
        "latency_p50_ms": latencies[len(latencies) // 2] * 1000,
        "latency_p99_ms": latencies[len(latencies) * 99 // 100] * 1000,
        "latency_max_ms": latencies[-1] * 1000,
    }


def wait_for_requests(clients, count, deadline):
    """Waits for the first reply, and up to 5 s more for the others.

    Clients back off for up to 10 s between retries, and with one replica down the clients beyond
    the connection limit may have to wait for a slot, on any build. So `clients served` is a snapshot.
    """
    clients.wait("done", 1, deadline)
    return clients.wait("done", count, min(deadline, time.time() + 5))


def summarize_requests(result, done, t0, connected, count):
    """Replies that arrived after replica 0 (or 1, for bringup) was back and TCP-connected."""
    done = [record for record in done if record["created"] and record["t"] > connected]
    times = sorted(record["t"] for record in done)
    result["requests_ok"] = f"{len({record['done'] for record in done})}/{count}"
    result["first_reply"] = times[0] - t0 if times else None
    result["last_reply"] = times[-1] - t0 if times else None
    # How long did the application wait after two healthy replicas were running and TCP-connected?
    result["outage_after_quorum"] = (times[0] if times else time.time()) - connected


def trial_ping(trial, result):
    trial["addresses"] = trial["addresses"].split(",")[0]
    replica = Replica(trial, 0, 1)
    replica.start()
    assert replica.wait_for(r"listening on"), "replica 0 did not start"
    client = Clients(trial, "client", 1, 1, debug_log=True)
    t0 = client.wait("start", 1, time.time() + 20)[0]["t"]
    seen = replica.wait_for(r"0: recv_update_peer: connection from client=", after=t0, timeout=40)
    result["identified_as_client"] = seen and seen[0] - t0
    likely = replica.events(r"0: recv_update_peer: connection from client_likely=", after=t0)
    result["identified_as_client_likely"] = likely[0][0] - t0 if likely else None
    result["replica_log"] = [line for _, line in likely[:1] + ([seen] if seen else [])]
    result["client_log"] = [
        f"+{record['t'] - t0:.3f}s {record['log'][:200]}"
        for record in client.records("log")
        if "ping_client" in record["log"]
    ][:4]
    client.stop()


SCENARIOS = {
    "returning": trial_returning,
    "bringup": trial_bringup,
    "established": trial_established,
    "rejoin": trial_rejoin,
    "ping": trial_ping,
}


def trial_main(trial):
    result = {}
    try:
        SCENARIOS[trial["scenario"]](trial, result)
    except Exception as error:  # A trial that could not be run is not a measurement.
        result["error"] = f"{type(error).__name__}: {error}"
    finally:
        shutil.rmtree(trial["data"])
    with open(f"{trial['dir']}/result.json", "w") as out:
        json.dump({"trial": trial, "result": result}, out, indent=1)


# ------------------------------------------------------------------------------------------------
# Command line.


def free_ports(count):
    # Below the ephemeral range, so that no client socket can take the port of a stopped replica.
    ports = []
    while len(ports) < count:
        port = random.randrange(12_000, 30_000)
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
        if port not in ports:
            ports.append(port)
    return ports


def parse_spec(text):
    scenario, _, rest = text.partition(":")
    assert scenario in SCENARIOS, f"unknown scenario {scenario!r}"
    spec = {"scenario": scenario, "clients": 40, "spread": 0.0, "delay": 8.0, "trials": 1}
    for item in filter(None, rest.split(",")):
        key, value = item.split("=")
        assert key in spec, f"unknown key {key!r}"
        spec[key] = float(value) if key in ("delay", "spread") else int(value)
    return spec


def seconds(value):
    return "    -" if value is None or value == [] else f"{value:5.1f}"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--server", required=True)
    parser.add_argument("--lib", required=True)
    parser.add_argument("--dir", default="/tmp/tb-replica-lockout", help="logs and results")
    parser.add_argument("--data", default="/dev/shm/tb-replica-lockout", help="data files")
    parser.add_argument("--label", default="run")
    parser.add_argument("specs", nargs="+", metavar="SPEC")
    arguments = parser.parse_args()
    specs = [parse_spec(text) for text in arguments.specs]

    root = os.path.abspath(f"{arguments.dir}/{arguments.label}")
    shutil.rmtree(root, ignore_errors=True)
    templates = prepare_templates(os.path.abspath(arguments.server), arguments.data)
    total = sum(spec["trials"] for spec in specs)
    ports = free_ports(total * REPLICA_COUNT)
    running = []
    for spec in specs:
        for number in range(spec["trials"]):
            mine, ports = ports[:REPLICA_COUNT], ports[REPLICA_COUNT:]
            name = (f"{spec['scenario']}-n{spec['clients']}-s{spec['spread']:g}"
                    f"-d{spec['delay']:g}-{number}")  # fmt: skip
            trial = dict(
                spec, dir=f"{root}/{name}", number=number,
                data=os.path.abspath(f"{arguments.data}/{arguments.label}-{name}"),
                server=os.path.abspath(arguments.server), lib=os.path.abspath(arguments.lib),
                templates=templates, addresses=",".join(f"127.0.0.1:{port}" for port in mine),
            )  # fmt: skip
            os.makedirs(trial["dir"])
            shutil.rmtree(trial["data"], ignore_errors=True)
            os.makedirs(trial["data"])
            process = subprocess.Popen(
                [sys.executable, "-I", os.path.abspath(__file__), "_trial", json.dumps(trial)],
                stdin=subprocess.DEVNULL, preexec_fn=die_with_parent,
            )  # fmt: skip
            running.append((process, trial))

    sys.stdout.reconfigure(line_buffering=True)
    print(f"server: {arguments.server}\nclient: {arguments.lib}\nlogs:   {root}")
    print(f"slots per replica: {SLOTS}; times are seconds after the first client started\n")
    print("                             | slots   returning replica:              next    | first   wait"
          " after  clients\n"
          "scenario     N  spread delay | used    TCP conn.  accepted  LOCKOUT    ping    | reply   quorum"
          " up   served")  # fmt: skip
    results, failures = [], 0
    for process, trial in running:
        process.wait()
        with open(f"{trial['dir']}/result.json") as file:
            result = json.load(file)["result"]
        results.append((trial, result))
        if "error" in result:
            failures += 1
            print(f"{trial['scenario']:11} {trial['clients']:3} {trial['spread']:6g} {trial['delay']:5g} | "
                  f"TRIAL FAILED: {result['error']}")  # fmt: skip
        elif trial["scenario"] == "ping":
            print(f"ping: client_likely after {seconds(result['identified_as_client_likely'])} s, "
                  f"client after {seconds(result['identified_as_client'])} s")  # fmt: skip
            for line in result["client_log"]:
                print(f"    client  {line}")
            for line in result["replica_log"]:
                print(f"    replica {line}")
        else:
            print(
                f"{trial['scenario']:11} {trial['clients']:3} {trial['spread']:6g} {trial['delay']:5g} | "
                f"{result['slots_used_before_return']:2}/{SLOTS}     {seconds(result['tcp_connected'])}"
                f"     {seconds(result['identified'])}    {result['lockout']:5.2f}    "
                f"{seconds(result['next_ping'])}   | {seconds(result['first_reply'])}     "
                f"{seconds(result['outage_after_quorum'])}      {result['requests_ok']}"
            )
            for key in ("during_lockout", "lockout_by_replica", "healthy", "while_r0_down"):
                if result.get(key):
                    values = ", ".join(f"{name}={value:.4g}" for name, value in result[key].items())
                    print(f"    {key}: {values}")

    measured = [r for t, r in results if t["scenario"] != "ping" and "error" not in r]
    if measured:
        locked = [r for r in measured if r["lockout"] >= LOCKOUT_THRESHOLD_S]
        print(f"\nRESULT: replica locked out for {LOCKOUT_THRESHOLD_S:g} s or longer in "
              f"{len(locked)}/{len(measured)} trials "
              f"(median {statistics.median(r['lockout'] for r in measured):.2f} s)")  # fmt: skip
        if locked and not failures:
            sys.exit(1)
    sys.exit(2 if failures else 0)


if __name__ == "__main__":
    if sys.argv[1:2] == ["_clients"]:
        clients_main(*sys.argv[2:4], *map(int, sys.argv[4:9]))
    elif sys.argv[1:2] == ["_trial"]:
        trial_main(json.loads(sys.argv[2]))
    else:
        main()
