#!/usr/bin/env python3
"""
A client is told "session evicted: no_session" although its session is alive.

The property under test (docs/reference/sessions.md): a session ends only if the client
terminates, or if the cluster evicts it because `clients_max` (64) other sessions are active.

What runs
---------
  * An UNMODIFIED `tigerbeetle` binary: `format`, `start` (one process per replica), and the
    official client in `tigerbeetle repl --command=...`.
  * A TCP proxy between every pair of processes. It forwards complete messages byte for byte, and
    it can drop the messages of a link, per direction. It never creates, changes, or reorders a
    message. This is the only fault that is injected.

A trial counts as "live session evicted" only if all of this is true:
  * the client process reports that its session was evicted,
  * afterwards, the current primary still answers the client's own request (the test sends the
    recorded bytes once more). It can only do that if it has the session,
  * fewer than 64 sessions were ever registered, so that no session had to make room.

Roles (a new cluster starts in view 1, so its primary is R1)
------------------------------------------------------------
  P = R1  primary of view 1; it prepares the client's `register`
  S = R2  primary of view 2; it is cut off from the other replicas as soon as it is elected
  T = R3  primary of view 3; it commits the `register`
  O       the other replicas

Methods
-------
  fixed     Level 0. The links change at fixed times that are written down below (FIXED_TIMES).
            Nothing in the cluster is observed to choose these times. 5 or 6 replicas.
  observed  Level 1. Every cut is symmetric, and a link changes when the proxy sees a given
            message pass (for example the last vote for S). 4, 5, or 6 replicas.

Clients
-------
  repl      `tigerbeetle repl --command=...` creates one account.
  python    An application on the official Python client (--python-client=<directory that contains
            the built package `tigerbeetle`>) creates one account. When the call has returned, the
            network is healed completely, and the application uses the same client again.

Control (--control, only with --method=observed)
------------------------------------------------
  The same schedule, but the client gets the reply of T to its `register`, which carries view 3,
  before it can reach S. S must then be unable to evict the client.

Exit code: 0 if no live session was evicted, 1 if a live session was evicted, 2 if the harness
failed.

Example:
  test_bugMC-11_live_session_evicted.py --method=fixed --replicas=6 --trials=10 --jobs=5 \\
      --output=/tmp/logs --data=/dev/shm
"""

import argparse
import asyncio
import ctypes
import json
import os
import pathlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import time

BINARY_DEFAULT = "/mnt/run/tigerbeetle/tigerbeetle"

P, S, T = 1, 2, 3

# Level 0: seconds after the first link failure, which is also when the client starts.
FIXED_TIMES = {
    "P and T lose each other": 8.0,
    "S loses its last replica link": 12.5,
    "P is reachable again": 18.0,
    "deadline for the client": 32.0,
}

CLIENTS_MAX = 64
ACCOUNT_VICTIM = 777

HEADER_SIZE = 256
COMMANDS = {
    1: "ping", 2: "pong", 3: "ping_client", 4: "pong_client", 5: "request", 6: "prepare",
    7: "prepare_ok", 8: "reply", 9: "commit", 10: "exit_view", 11: "join_view", 13: "get_view",
    14: "get_headers", 15: "get_prepare", 16: "get_reply", 17: "headers", 18: "eviction",
    19: "get_blocks", 20: "block", 24: "view",
}
EVICTION_REASONS = {1: "no_session"}
OPERATION_REGISTER = 2


# ---------------------------------------------------------------------------------------------
# Which backup replies to the client (a copy of `execute_op_reply_to_client` and stdx.PRNG).
# It is used to choose the op of the `register`, and to report who was expected to reply.


class PRNG:
    MASK = (1 << 64) - 1

    def __init__(self, seed):
        self.s = []
        for _ in range(4):
            seed = (seed + 0x9E3779B97F4A7C15) & self.MASK
            z = seed
            z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & self.MASK
            z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & self.MASK
            self.s.append(z ^ (z >> 31))

    def next(self):
        def rotl(x, k):
            return ((x << k) | (x >> (64 - k))) & self.MASK

        s = self.s
        r = (rotl((s[0] + s[3]) & self.MASK, 23) + s[0]) & self.MASK
        t = (s[1] << 17) & self.MASK
        s[2] ^= s[0]
        s[3] ^= s[1]
        s[1] ^= s[2]
        s[0] ^= s[3]
        s[2] ^= t
        s[3] = rotl(s[3], 45)
        return r

    def range_inclusive_u8(self, minimum, maximum):
        less_than = maximum - minimum + 1
        m = (self.next() & 0xFF) * less_than
        if (m & 0xFF) < less_than:
            threshold = (256 - less_than) % less_than
            while (m & 0xFF) < threshold:
                m = (self.next() & 0xFF) * less_than
        return minimum + (m >> 8)


def replying_backup(op, primary, replica_count):
    return (primary + PRNG(op).range_inclusive_u8(1, replica_count - 1)) % replica_count


# ---------------------------------------------------------------------------------------------
# The network.


class Message:
    """The fields of a message header (src/vsr/message_header.zig) which are needed here."""

    def __init__(self, source, destination, header, body):
        def uint(offset, size):
            return int.from_bytes(header[offset : offset + size], "little")

        self.source, self.destination = source, destination
        self.raw = header + body
        self.view = uint(104, 4)
        self.command = COMMANDS.get(header[114], str(header[114]))
        self.fields = {}
        f = self.fields
        if self.command == "request":
            f.update(client=uint(160, 16), session=uint(176, 8), request=uint(192, 4),
                     operation=header[196])
        elif self.command == "prepare":
            f.update(client=uint(208, 16), op=uint(224, 8), commit=uint(232, 8),
                     request=uint(248, 4), operation=header[252])
        elif self.command == "prepare_ok":
            f.update(client=uint(208, 16), op=uint(224, 8))
        elif self.command == "reply":
            f.update(client=uint(192, 16), op=uint(208, 8), commit=uint(216, 8),
                     request=uint(232, 4), operation=header[236])
        elif self.command == "commit":
            f.update(commit=uint(184, 8))
        elif self.command == "view":
            f.update(op=uint(144, 8), commit_max=uint(152, 8))
        elif self.command == "join_view":
            f.update(op=uint(160, 8), commit_min=uint(168, 8), log_view=uint(184, 4))
        elif self.command == "eviction":
            f.update(client=uint(128, 16), reason=EVICTION_REASONS.get(header[255], header[255]))

    def __str__(self):
        fields = " ".join(
            f"{key}={value if key != 'client' else format(value, 'x')[:8]}"
            for key, value in self.fields.items()
        )
        return f"{self.command} view={self.view} {fields}"


def name(process):
    return f"R{process}" if isinstance(process, int) else process


class Network:
    """One proxied TCP connection per pair of processes; `down` holds the dead directions."""

    def __init__(self, replica_count, log_path):
        # Trials run in parallel, and a development build accepts only the cluster ID 0. So each
        # trial has its own loopback address. Otherwise two trials could get the same port.
        self.host = "127.{}.{}.{}".format(*(1 + b % 250 for b in os.urandom(3)))
        self.replica_count = replica_count
        self.down = set()
        self.log = open(log_path, "w", buffering=1)
        self.epoch = time.monotonic()
        self.messages = []  # (time, message, delivered), without pings and pongs.
        self.observer = None
        self.servers = []
        self.replica_ports = {}

    def now(self):
        return time.monotonic() - self.epoch

    def note(self, text):
        self.log.write(f"{self.now():9.3f} ---- {text}\n")

    def cut(self, sources, destinations, both=True):
        self._change(sources, destinations, both, self.down.add)

    def heal(self, sources, destinations, both=True):
        self._change(sources, destinations, both, self.down.discard)

    def _change(self, sources, destinations, both, change):
        for source in sources:
            for destination in destinations:
                if source != destination:
                    change((source, destination))
                    if both:
                        change((destination, source))

    async def listen(self, source, destination):
        """Returns the port on which `source` can reach the replica `destination`."""

        async def accept(reader, writer):
            try:
                upstream = await asyncio.open_connection(
                    self.host, self.replica_ports[destination])
            except OSError:
                writer.close()
                return
            writers = (writer, upstream[1])
            pumps = [
                asyncio.ensure_future(self.pump(reader, upstream[1], source, destination)),
                asyncio.ensure_future(self.pump(upstream[0], writer, destination, source)),
            ]
            try:
                await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for pump in pumps:
                    pump.cancel()
                for w in writers:
                    w.close()

        server = await asyncio.start_server(accept, self.host, 0, limit=1 << 22)
        self.servers.append(server)
        return server.sockets[0].getsockname()[1]

    async def pump(self, reader, writer, source, destination):
        try:
            while True:
                header = await reader.readexactly(HEADER_SIZE)
                size = int.from_bytes(header[96:100], "little")
                body = await reader.readexactly(size - HEADER_SIZE)
                message = Message(source, destination, header, body)
                delivered = (source, destination) not in self.down
                if message.command not in ("ping", "pong"):
                    self.messages.append((self.now(), message, delivered))
                    self.log.write(
                        f"{self.now():9.3f} {name(source):>7} -> {name(destination):<7} "
                        f"{'     ' if delivered else 'LOST '}{message}\n")
                if delivered:
                    writer.write(message.raw)
                if self.observer is not None:
                    # What the observer changes applies to the next message, not to this one.
                    self.observer(message, delivered)
                if delivered:
                    await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass

    def find(self, command, **conditions):
        """The recorded messages with this command, and with these fields and attributes."""
        delivered_wanted = conditions.pop("delivered", None)
        for when, message, delivered in self.messages:
            if message.command != command:
                continue
            if delivered_wanted is not None and delivered != delivered_wanted:
                continue
            if all(
                (getattr(message, key) if key in ("source", "destination", "view")
                 else message.fields[key]) == value
                for key, value in conditions.items()
            ):
                yield when, message, delivered

    def close(self):
        for server in self.servers:
            server.close()
        self.log.close()


# ---------------------------------------------------------------------------------------------
# The processes.


def die_with_parent():
    ctypes.CDLL(None).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG


def free_port(host):
    with socket.socket() as s:
        s.bind((host, 0))
        return s.getsockname()[1]


class Cluster:
    def __init__(self, options, directory, data_directory):
        self.options = options
        self.count = options.replicas
        self.directory, self.data_directory = directory, data_directory
        self.network = Network(self.count, directory / "network.log")
        self.replicas, self.clients = {}, []

    def data_file(self, replica):
        return self.data_directory / f"0_{replica}.tigerbeetle"

    async def run(self, *arguments):
        process = await asyncio.create_subprocess_exec(
            self.options.binary, *arguments, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, preexec_fn=die_with_parent)
        output, _ = await process.communicate()
        if process.returncode != 0:
            raise RuntimeError(f"{arguments}: {output.decode(errors='replace')}")

    async def start(self):
        await asyncio.gather(*(
            self.run("format", "--development", "--cluster=0", f"--replica={i}",
                     f"--replica-count={self.count}", str(self.data_file(i)))
            for i in range(self.count)))
        ports = self.network.replica_ports
        for i in range(self.count):
            ports[i] = free_port(self.network.host)
        for i in range(self.count):
            addresses = [
                ports[i] if j == i else await self.network.listen(i, j)
                for j in range(self.count)
            ]
            log = open(self.directory / f"replica_{i}.log", "wb")
            self.replicas[i] = await asyncio.create_subprocess_exec(
                self.options.binary, "start", "--development", "--experimental", "--log-debug",
                "--addresses=" + ",".join(f"{self.network.host}:{port}" for port in addresses),
                str(self.data_file(i)), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                preexec_fn=die_with_parent)

    async def spawn_client(self, client_name, arguments, **options):
        """Starts a client process. "ADDRESSES" stands for its own proxied links."""
        addresses = ",".join([
            f"{self.network.host}:{await self.network.listen(client_name, j)}"
            for j in range(self.count)])
        process = await asyncio.create_subprocess_exec(
            *(argument.replace("ADDRESSES", addresses) for argument in arguments),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, preexec_fn=die_with_parent,
            **options)
        self.clients.append(process)
        return process

    async def client(self, client_name, command, timeout):
        """Runs the REPL once. Returns its exit code (None if it was killed) and its output."""
        process = await self.spawn_client(client_name, [
            self.options.binary, "repl", "--cluster=0", "--log-debug",
            "--addresses=ADDRESSES",
            f"--command={command}"], stdin=subprocess.DEVNULL)
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout)
            code = process.returncode
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            output, code = b"(killed by the test: no result in time)", None
        output = output.decode(errors="replace")
        (self.directory / f"client_{client_name}.log").write_text(output)
        return code, output

    async def client_checked(self, client_name, command, timeout=30):
        code, output = await self.client(client_name, command, timeout)
        if code != 0:
            raise RuntimeError(f"client {client_name}: exit code {code}: {output[-2000:]}")
        return output

    async def stop(self):
        for process in [*self.clients, *self.replicas.values()]:
            if process.returncode is None:
                process.kill()
                await process.wait()
        self.network.close()


def application(package, addresses):
    """The user's side: an application with the official Python client. One line per call."""
    sys.path.insert(0, package)
    import tigerbeetle as tb

    def call(label, function):
        try:
            outcome = function()
        except Exception as error:
            outcome = f"{type(error).__name__}: {error}"
        print(f"{label}: {outcome}", flush=True)

    def account_ids(client):
        return [account.id for account in client.lookup_accounts([ACCOUNT_VICTIM])]

    client = tb.ClientSync(cluster_id=0, replica_addresses=addresses)
    call("create_accounts", lambda: [
        result.status.name for result in client.create_accounts(
            [tb.Account(id=ACCOUNT_VICTIM, ledger=700, code=10)])])
    sys.stdin.readline()  # The test has healed the network.
    call("lookup_accounts, same client, healed network", lambda: account_ids(client))
    client_new = tb.ClientSync(cluster_id=0, replica_addresses=addresses)
    call("lookup_accounts, new client", lambda: account_ids(client_new))
    os._exit(0)


# ---------------------------------------------------------------------------------------------
# The two fault schedules. Each returns when the client may start its `register`.


def isolate_client(net, victim):
    """The client can reach P and T only."""
    net.cut([victim], [i for i in range(net.replica_count) if i not in (P, T)])


async def schedule_fixed(cluster, victim, control):
    """
    Level 0: a timetable.

      0.0 s  {P T client} {S} {O}   No group can commit or elect. The client's `register` reaches
                                    P, which prepares it. T has it, too. That is no quorum.
      8.0 s  {P client} {T O}       T and O give up P and elect S. S hears O, but O does not hear
                                    S (asymmetric loss), so nobody but S takes part in view 2.
     12.5 s  S hears nobody.        T and O give up S and elect T, which commits the `register`.
     18.0 s  {P T O} {S}            P rejoins. The client can now reach P and S, but not T.
    """
    net, others = cluster.network, [i for i in range(cluster.count) if i not in (P, S, T)]

    async def timetable(start):
        async def at(key):
            await asyncio.sleep(start + FIXED_TIMES[key] - time.monotonic())
            net.note(f"{FIXED_TIMES[key]:.1f} s: {key}")

        await at("P and T lose each other")
        net.cut([P], [T])
        net.cut([victim], [T])
        net.heal([T], others)
        net.heal(others, [S], both=False)
        await at("S loses its last replica link")
        net.cut([S], others)
        await at("P is reachable again")
        net.heal([P], [T, *others])
        net.heal([victim], [S])

    isolate_client(net, victim)
    net.note("0.0 s: partition {P T client} {S} {O}")
    net.cut([P, T], [S, *others])
    net.cut([S], others)
    return asyncio.ensure_future(timetable(time.monotonic()))


async def schedule_observed(cluster, victim, control):
    """
    Level 1: every partition is symmetric, and it starts right after a given message has passed.

      5 or 6 replicas                               4 replicas (T cannot have the `register`
                                                    beside P, because two replicas commit it)
      P gets the `register`:
        {P T client} {S O}                            {P client} {S T O}
      S gets its last vote for view 2:
        {S} {P client} {T O}                          {S} {P client} {P T O}
      P has given T its vote and the prepare for view 3:
        (not needed)                                  {S} {P client} {T O}
      T has committed the `register`:
        {S} {P T O}, and the client can reach P and S, but not T

    Control: the link between the client and T stays up until T's reply to the `register` has
    passed. The last change happens then.
    """
    net, count = cluster.network, cluster.count
    others = [i for i in range(count) if i not in (P, S, T)]
    votes_needed = {4: 3, 5: 3, 6: 4}[count] - 1  # quorum_view_change, without S itself.
    votes, committed = set(), asyncio.Event()
    state = {"step": "client", "op": None}

    def observer(message, delivered):
        step, command, fields = state["step"], message.command, message.fields
        source, destination = message.source, message.destination

        if step == "client" and command == "request" and destination == P and delivered \
                and fields["operation"] == OPERATION_REGISTER:
            state["step"] = "elect S"
            if count == 4:
                net.note("P got the `register`: partition {P client} {S T O}")
                net.cut([P, victim], [S, *others])
                net.cut([P] if control else [P, victim], [T])
            else:
                net.note("P got the `register`: partition {P T client} {S O}")
                net.cut([P, T], [S, *others])

        if command == "prepare" and source == P and message.view == 1 and step == "elect S" \
                and fields["operation"] == OPERATION_REGISTER:
            state["op"] = fields["op"]

        if step == "elect S" and command == "join_view" and destination == S and delivered \
                and message.view == 2:
            votes.add(source)
            if len(votes) == votes_needed:
                state["step"] = "elect T"
                net.cut([S], [P, T, *others])
                if count == 4:
                    net.note("S got its last vote for view 2: partition {S} {P client} {P T O}")
                    net.heal([P], [T, *others])
                else:
                    net.note("S got its last vote for view 2: partition {S} {P client} {T O}")
                    net.cut([P] if control else [P, victim], [T])
                    net.heal([T], others)

        if count == 4 and step in ("elect T", "repair T") and delivered \
                and source == P and destination == T:
            if command == "join_view" and message.view == 3:
                state["step"] = "repair T"
            elif command == "prepare" and step == "repair T" and fields["op"] == state["op"]:
                net.note("P gave T its vote and the prepare for view 3: "
                         "partition {S} {P client} {T O}")
                net.cut([P], [T, *others])

        if control:
            last = command == "reply" and source == T and destination == victim and delivered
        else:
            last = command == "commit" and source == T and message.view == 3 \
                and fields["commit"] >= state["op"]
        if step in ("elect T", "repair T") and last:
            state["step"] = "done"
            net.note(("The client has T's reply" if control else "T has committed the `register`")
                     + ": partition {S} {P T O}; the client can reach P and S")
            net.cut([victim], [T])
            net.heal([P], [T, *others])
            net.heal([victim], [S])
            committed.set()

    isolate_client(net, victim)
    net.observer = observer
    return asyncio.ensure_future(committed.wait())


# ---------------------------------------------------------------------------------------------
# One trial.


async def ask_primary(net, victim, raw):
    """
    Sends a recorded request of the client to T once more, as the network may do, and returns T's
    answer. T answers on the connection which it has to this client. That is the test's own
    connection if the client process is gone, and else the client's proxied one.
    """
    seen = len(net.messages)
    reader, writer = await asyncio.open_connection(net.host, net.replica_ports[T])
    direct = asyncio.ensure_future(reader.readexactly(HEADER_SIZE))
    try:
        writer.write(raw)
        for _ in range(100):
            await asyncio.wait([direct], timeout=0.1)
            if direct.done():
                return Message(T, victim, direct.result(), b"")
            for _, message, _ in net.messages[seen:]:
                if message.source == T and message.destination == victim \
                        and message.command in ("reply", "eviction"):
                    return message
        raise RuntimeError("T did not answer")
    finally:
        direct.cancel()
        writer.close()


async def trial(options, directory, data_directory):
    cluster = Cluster(options, directory, data_directory)
    net, victim = cluster.network, "victim"
    result = {"method": options.method, "replicas": options.replicas, "client": options.client,
              "control": options.control}
    try:
        await cluster.start()

        # Ordinary work: two clients come and go. They use the ops 1 to 5 (one is a pulse).
        await cluster.client_checked("first", "create_accounts id=1 code=10 ledger=700", 60)
        await cluster.client_checked("second", "create_accounts id=2 code=10 ledger=700")
        await asyncio.sleep(1.5)  # The backups commit, too.

        schedule = {"fixed": schedule_fixed, "observed": schedule_observed}[options.method]
        faults = await schedule(cluster, victim, options.control)
        deadline = FIXED_TIMES["deadline for the client"]
        if options.client == "repl":
            code, output = await cluster.client(
                victim, f"create_accounts id={ACCOUNT_VICTIM} code=10 ledger=700", deadline)
            result["client_result"] = "ok" if code == 0 else "none" if code is None else "failed"
            result["client_evicted"] = "session evicted: no_session" in output
            result["client_output"] = [
                line for line in output.splitlines()
                if re.search(r"session evicted|\"status\"|killed by the test", line)][:4]
        else:
            app = await cluster.spawn_client(
                victim, [sys.executable, os.path.abspath(__file__), "--application=ADDRESSES",
                         f"--python-client={options.python_client}", f"--output={directory}"],
                stdin=subprocess.PIPE)

            async def first_result():
                while True:  # The client library prints some warnings about socket buffers.
                    line = (await app.stdout.readline()).decode()
                    if line.startswith("create_accounts:") or line == "":
                        return line

            try:
                line = await asyncio.wait_for(first_result(), deadline)
            except asyncio.TimeoutError:
                line = ""
            result["client_result"] = "ok" if "CREATED" in line else "failed" if line else "none"
            result["client_evicted"] = "ClientEvictedError" in line
            result["client_output"] = [line.strip()]
        faults.cancel()
        net.observer = None
        await asyncio.sleep(1.5)

        # What the wire shows.
        def wire(entry):
            when, message, delivered = entry
            return (f"{when:.3f} {name(message.source)} -> {name(message.destination)} "
                    f"{'' if delivered else 'LOST '}{message}")

        client_id = next(net.find("request", source=victim))[1].fields["client"]
        prepared = [m.fields["op"] for _, m, _ in net.find(
            "prepare", source=P, view=1, operation=OPERATION_REGISTER, client=client_id)]
        result["register_op"] = prepared[0] if prepared else None
        if prepared:
            result["expected_replying_backup"] = replying_backup(prepared[0], T, cluster.count)
        replies = [e for e in net.find("reply", destination=victim)
                   if e[1].fields["operation"] == OPERATION_REGISTER]
        result["replies_to_register"] = [wire(e) for e in replies]
        requests = [e for e in net.find("request", source=victim, request=1)]
        result["requests_after_register"] = [wire(e) for e in requests]
        result["evictions"] = [wire(e) for e in net.find("eviction", destination=victim)]
        # S as the primary of view 2 was asked by a client that has a session.
        result["requests_received_by_S"] = [
            wire(e) for e in net.find("request", source=victim, destination=S, delivered=True)
            if e[1].fields["session"] > 0]
        result["registers_committed"] = len({
            m.fields["op"] for _, m, _ in net.find("prepare", operation=OPERATION_REGISTER)})

        # Is the session alive? The current primary T gets the client's own request once more.
        # T can only reply to it if it has the session: a request without one is evicted.
        if requests:
            answer = await ask_primary(net, victim, requests[0][1].raw)
            result["answer_of_T_to_the_same_request"] = str(answer)
            result["session_alive"] = answer.command == "reply" and \
                answer.fields["request"] == 1 and \
                answer.fields["client"] == requests[0][1].fields["client"]

        # The network is healthy again. S learns that it was replaced.
        net.note("the network is healed completely")
        net.down.clear()
        await asyncio.sleep(3)
        if options.client == "python":
            output, _ = await asyncio.wait_for(app.communicate(b"\n"), 60)
            result["client_output"] += [
                line for line in output.decode(errors="replace").splitlines()
                if line.startswith(("create_accounts", "lookup_accounts"))]
            (directory / f"client_{victim}.log").write_text("\n".join(result["client_output"]))

        # Was the request of the evicted client executed? Another client looks.
        code, output = await cluster.client(
            "reader", f"lookup_accounts id={ACCOUNT_VICTIM}", 30)
        if code != 0 and "No accounts were found" not in output:
            raise RuntimeError(f"client reader: exit code {code}: {output[-2000:]}")
        result["account_exists"] = f'"id": "{ACCOUNT_VICTIM}"' in output

        own = {m.fields["client"] for _, m, _ in net.find("request")
               if isinstance(m.source, str)} | {0}
        foreign = {m.fields["client"] for command in ("request", "prepare", "reply")
                   for _, m, _ in net.find(command)} - own
        if foreign:
            raise RuntimeError(f"traffic of another cluster: {foreign}")

        result["bug"] = bool(
            result["client_evicted"] and result.get("session_alive")
            and result["registers_committed"] < CLIENTS_MAX)
        # Is it this mechanism? P replied with the old view 1, and S evicted with view 2.
        result["mechanism"] = bool(
            [1 for _, m, d in replies if d and m.source == P and m.view == 1]
            and [1 for _, m, d in net.find("eviction", destination=victim, source=S, view=2) if d])
    except Exception as error:  # Report it as a failure of the harness, not as a result.
        result["error"] = f"{type(error).__name__}: {error}"
    finally:
        await cluster.stop()
        for i in range(cluster.count):
            try:
                os.unlink(cluster.data_file(i))
            except FileNotFoundError:
                pass
    (directory / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def summary_line(index, result):
    if "error" in result:
        return f"trial {index:2}: HARNESS ERROR {result['error'][:300]}"
    outcome = "LIVE SESSION EVICTED" if result["bug"] else (
        {"ok": "client ok", "none": "no result in time", "failed": "other failure"}[
            result["client_result"]])
    return (f"trial {index:2}: {outcome:20} register: op {result['register_op']}; "
            f"session alive at the primary: {result.get('session_alive')}; "
            f"request executed: {result['account_exists']}; "
            f"asked S: {len(result['requests_received_by_S'])}; "
            f"sessions registered: {result['registers_committed']}/{CLIENTS_MAX}")


def main():
    parser = argparse.ArgumentParser(description="See the comment at the top of this file.")
    parser.add_argument("--method", choices=("fixed", "observed"), default="fixed")
    parser.add_argument("--replicas", type=int, choices=(4, 5, 6), default=6)
    parser.add_argument("--client", choices=("repl", "python"), default="repl")
    parser.add_argument("--python-client", type=pathlib.Path, default=None)
    parser.add_argument("--control", action="store_true")
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--jobs", type=int, default=4, help="trials that run at the same time")
    parser.add_argument("--binary", default=BINARY_DEFAULT)
    parser.add_argument("--output", type=pathlib.Path, required=True, help="directory for logs")
    parser.add_argument("--data", type=pathlib.Path, default=None,
                        help="directory for the data files, 1.1 GiB per replica "
                             "(default: --output); the files are deleted after each trial")
    parser.add_argument("--trial", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--application", default=None, help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.application is not None:
        application(str(options.python_client), options.application)
    if options.client == "python" and options.python_client is None:
        parser.error("--client=python needs --python-client")
    if options.control and options.method != "observed":
        parser.error("--control needs --method=observed")
    if options.method == "fixed" and options.replicas == 4:
        parser.error("the fixed timetable needs 5 or 6 replicas; use --method=observed")

    def directories(index):
        output = options.output / f"trial_{index:02}"
        data = (options.data or options.output) / f"data_{os.getpid()}_{index:02}"
        output.mkdir(parents=True, exist_ok=True)
        data.mkdir(parents=True, exist_ok=True)
        return output, data

    if options.trial is not None:  # A child process: one trial.
        output, data = directories(options.trial)
        try:
            asyncio.run(trial(options, output, data))
        finally:
            shutil.rmtree(data, ignore_errors=True)
        return 0

    print(f"binary: {options.binary}")
    print(f"method={options.method} replicas={options.replicas} client={options.client} "
          f"control={options.control} trials={options.trials}", flush=True)
    started = time.monotonic()
    pending, running, results = list(range(options.trials)), {}, {}
    while pending or running:
        while pending and len(running) < options.jobs:
            index = pending.pop(0)
            running[index] = subprocess.Popen(
                [sys.executable, os.path.abspath(__file__), *sys.argv[1:], f"--trial={index}"],
                stdin=subprocess.DEVNULL, preexec_fn=die_with_parent)
            time.sleep(0.3)
        for index, process in list(running.items()):
            if process.poll() is not None:
                del running[index]
                path = options.output / f"trial_{index:02}" / "result.json"
                results[index] = json.loads(path.read_text()) if path.exists() else {
                    "error": f"no result (exit code {process.returncode})"}
                print(summary_line(index, results[index]), flush=True)
        time.sleep(0.1)

    errors = [r for r in results.values() if "error" in r]
    bugs = [r for r in results.values() if r.get("bug")]
    print(f"live session evicted: {len(bugs)}/{len(results) - len(errors)} trials "
          f"(harness errors: {len(errors)}; {time.monotonic() - started:.0f} s)")
    if bugs:
        shown = bugs[0]
        index = min(i for i, r in results.items() if r is shown)
        print(f"\nThe first one, trial {index}:")
        for key in ("client_output", "replies_to_register", "requests_after_register", "evictions",
                    "answer_of_T_to_the_same_request", "mechanism"):
            value = shown.get(key)
            if isinstance(value, list):
                print(f"  {key}:")
                for line in value[:8]:
                    print(f"    {line}")
            else:
                print(f"  {key}: {value}")
    return 1 if bugs else 2 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
