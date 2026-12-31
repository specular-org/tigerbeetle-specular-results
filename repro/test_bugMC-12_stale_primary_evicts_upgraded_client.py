#!/usr/bin/env python3
"""
During an upgrade, a primary that is cut off on the old release evicts clients that the cluster
accepts.

Black box: real `tigerbeetle` servers, the real Python client, one process for each of them. Nothing
is patched and no state is injected. The only fault is a network fault between replicas: every
connection between two replicas goes through a TCP forwarder of this script, and the forwarders of
one replica are switched off (all connections closed, new ones refused).

  1. Three replicas run the release OLD.
  2. The operator puts the binary of the release NEW in place on all replicas, as documented in
     docs/operating/upgrading.md. The cluster has to upgrade by itself.
  3. The primary loses its connections to the two other replicas, not those to the clients.
       --cut during   as soon as it has decided to upgrade
       --cut before   when only its own binary has been replaced yet
  4. The other two elect a new primary, finish the upgrade and serve requests with release NEW.
  5. Applications start with the client library of release NEW. Every one is a process of its own,
     creates one client and one account.

     --first request  they can connect at once, so the stale primary sees their first request
     --first ping     their own network is down when they start and comes up shortly before the
                      client library sends its first periodic ping, after 30 s

Two controls: applications that start at the same moment but cannot reach the stale primary, and
applications that start after the network fault is over.

  python3 test_bugMC-12_stale_primary_evicts_upgraded_client.py \
      --old 0.18.1/tigerbeetle --new 0.18.2/tigerbeetle --client-lib wheel-0.18.2/

--client-lib is a directory that contains the package `tigerbeetle` (an unpacked wheel). The files
of the replicas need a file system with O_DIRECT, or tmpfs, which is a lot faster (--work).

Exit code: 0 = reproduced, 1 = not reproduced, 2 = the scenario could not be set up.
"""
import argparse
import asyncio
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

HOST = "127.0.0.1"
START = time.monotonic()


class SetupError(Exception):
    pass


def say(text):
    print(f"[{time.monotonic() - START:5.1f}s] {text}", flush=True)


def wait_for(what, predicate, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise SetupError(f"timeout: {what}")


# --- The application: one process, one client ----------------------------------------------------

def application(lib, addresses, hold):
    sys.path.append(lib)
    import logging
    logging.basicConfig(stream=sys.stderr, format="%(message)s", level=logging.WARNING)
    import tigerbeetle as tb

    client = tb.ClientSync(cluster_id=0, replica_addresses=addresses)

    def create_account():
        try:
            results = client.create_accounts([tb.Account(id=tb.id(), ledger=1, code=1)])
            outcome = f"ok: {results[0].status.name}"
        except Exception as error:  # The application sees exactly this.
            outcome = f"{type(error).__name__}: {error}"
        print(outcome, flush=True)

    create_account()
    if hold:  # Repeat with the same client for every line of the input.
        for _ in sys.stdin:
            create_account()
    client.close()


def start_application(options, addresses, hold=False):
    return subprocess.Popen(
        [sys.executable, "-I", os.path.abspath(__file__), "--application", addresses,
         "--client-lib", os.path.abspath(options.client_lib)] + (["--hold"] if hold else []),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def next_outcome(process):
    """What the application has seen, or the reason why it is not an application at all."""
    line = process.stdout.readline().strip()
    if not line:
        raise SetupError(f"an application has crashed:\n{process.stderr.read()}")
    return line


def finish_applications(processes):
    results = []
    for process in processes:
        timer = threading.Timer(30, process.kill)
        timer.start()
        outcome = next_outcome(process)
        results.append({"outcome": outcome, "log": process.communicate()[1]})
        timer.cancel()
    return results


def summarize(results):
    counts = {}
    for result in results:
        counts[result["outcome"]] = counts.get(result["outcome"], 0) + 1
    return ", ".join(f"{count}x {outcome}" for outcome, count in sorted(counts.items()))


def evicted(results):
    return [r for r in results if r["outcome"].startswith("ClientReleaseTooHighError")]


# --- The network between the replicas -------------------------------------------------------------

class Link:
    def __init__(self, network, ends, target, up=True):
        self.ends, self.target, self.up, self.transports = ends, target, up, set()
        self.port = network.call(self.listen())

    async def listen(self):
        self.server = await asyncio.start_server(self.accept, HOST, 0)
        return self.server.sockets[0].getsockname()[1]

    async def accept(self, reader, writer):
        self.transports.add(writer.transport)
        try:
            if not self.up:
                raise ConnectionRefusedError
            peer_reader, peer_writer = await asyncio.open_connection(HOST, self.target)
        except OSError:
            self.transports.discard(writer.transport)
            writer.transport.abort()
            return
        self.transports.add(peer_writer.transport)
        if not self.up:  # Switched off while it was connecting.
            await self.switch(False)
        await asyncio.gather(self.pump(reader, peer_writer), self.pump(peer_reader, writer))
        self.transports -= {writer.transport, peer_writer.transport}

    async def pump(self, reader, writer):
        try:
            while data := await reader.read(1 << 18):
                writer.write(data)
                await writer.drain()
        except OSError:
            pass
        writer.transport.abort()

    async def switch(self, up):
        self.up = up
        if not up:
            for transport in list(self.transports):
                transport.abort()


class Network:
    def __init__(self, ports):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        # A replica connects to the replicas with a higher index.
        self.links = {(i, j): Link(self, {i, j}, ports[j])
                      for i in range(3) for j in range(i + 1, 3)}
        # Applications whose network is down when they start.
        self.late = [Link(self, {"application"}, port, up=False) for port in ports]

    def call(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(10)

    def isolate(self, replica, isolated=True):
        for link in self.links.values():
            if replica in link.ends:
                self.call(link.switch(not isolated))


# --- The replicas ---------------------------------------------------------------------------------

class Replica:
    def __init__(self, index, options, root, addresses):
        self.index, self.addresses = index, addresses
        self.dir = os.path.join(root, f"replica{index}")
        self.binary = os.path.join(self.dir, "tigerbeetle")
        self.log_path = os.path.join(self.dir, "log")
        self.process = None
        os.mkdir(self.dir)
        shutil.copy(options.old, self.binary)
        self.format = subprocess.Popen(
            [self.binary, "format", "--cluster=0", f"--replica={index}", "--replica-count=3",
             "data.tigerbeetle"], cwd=self.dir, stdout=subprocess.DEVNULL,
            stderr=open(os.path.join(self.dir, "format.log"), "w"), stdin=subprocess.DEVNULL)

    def start(self):
        if self.format.wait(60) != 0:
            raise SetupError(open(os.path.join(self.dir, "format.log")).read())
        self.process = subprocess.Popen(
            [self.binary, "start", f"--addresses={self.addresses}", "--cache-grid=256MiB",
             "data.tigerbeetle"], cwd=self.dir, stdin=subprocess.DEVNULL,
            stdout=open(self.log_path, "a"), stderr=subprocess.STDOUT)

    def install(self, binary):
        """The documented way to upgrade: replace the binary atomically, do not restart."""
        shutil.copy(binary, self.binary + "-new")
        os.rename(self.binary + "-new", self.binary)

    def log(self):
        if self.process.poll() is not None:
            raise SetupError(f"replica {self.index} exited: {self.log_tail()}")
        with open(self.log_path, errors="replace") as file:
            return file.read()

    def log_tail(self):
        with open(self.log_path, errors="replace") as file:
            return "".join(file.readlines()[-15:])

    def lines(self, pattern):
        return [line for line in self.log().splitlines() if re.search(pattern, line)]

    def release(self):
        return re.findall(r"info\(main\): release=(\S+)", self.log())[-1]

    def state(self):
        """(view, role) if the last status that the replica has logged is normal."""
        last = self.lines(r"transition_to_\w+_status|info\(main\): release=")
        match = last and re.search(r"transition_to_normal_from\w+: view=(?:\d+\.\.)?(\d+) (\w+)",
                                   last[-1])
        return (int(match[1]), match[2]) if match else None


def find_primary(replicas):
    states = [(replica.state(), replica) for replica in replicas]
    found = [(state[0], replica) for state, replica in states if state and state[1] == "primary"]
    return max(found, key=lambda item: item[0]) if found else None


# --- The scenario ---------------------------------------------------------------------------------

def run(options, root, replicas, network, ports):
    old, new = (subprocess.run([binary, "version"], capture_output=True, text=True)
                .stdout.split()[-1] for binary in (options.old, options.new))
    old_release, new_release = old.split("+")[0], new.split("+")[0]
    say(f"OLD = {old}, NEW = {new}, network fault: {options.cut}")

    direct = ",".join(f"{HOST}:{port}" for port in ports)
    for replica in replicas:
        replica.start()
    view, stale = wait_for("a primary", lambda: find_primary(replicas))
    wait_for("clocks", lambda: all(r.lines(r"synchronized: accuracy") for r in replicas))
    while options.stale is not None and stale.index != options.stale:
        # Move on to the next view: the primary is cut off for a moment.
        network.isolate(stale.index)
        others = [r for r in replicas if r is not stale]
        view, following = wait_for("a view change", lambda: (
            lambda found: found and found[0] > view and found)(find_primary(others)))
        network.isolate(stale.index, False)
        stale = following
        wait_for("the view", lambda: all((r.state() or (0,))[0] == view for r in replicas))
    others = [replica for replica in replicas if replica is not stale]
    say(f"replica {stale.index} is the primary of view {view}, all replicas run {old_release}")

    # The operator replaces the binaries.
    bundled = rf"releases_bundled new: .*{re.escape(new_release)}"
    if options.cut == "before":
        stale.install(options.new)
        wait_for("the new binary", lambda: stale.lines(bundled))
        time.sleep(2.5)  # Replicas ping every second. The others learn what this one has available.
    else:
        for replica in replicas:
            replica.install(options.new)
        wait_for("the decision", lambda: stale.lines(r"on_upgrade_timeout: upgrading from"))

    network.isolate(stale.index)
    say(f"replica {stale.index} loses its connections to replicas "
        f"{others[0].index} and {others[1].index}")
    if options.cut == "before":
        new_view, new_primary = wait_for("a new primary", lambda: find_primary(others))
        say(f"replica {new_primary.index} is the primary of view {new_view}; "
            f"now the two others get the new binary")
        for replica in others:
            replica.install(options.new)

    wait_for("the upgrade", lambda: all(r.release() == new_release for r in others), 60)
    new_view, new_primary = wait_for("a new primary", lambda: (
        all(r.state() for r in others) and find_primary(others)))
    if stale.release() != old_release or (stale.state() or (0, ""))[1] != "primary":
        raise SetupError("the network fault came too late, the old primary has upgraded as well")
    say(f"the cluster has upgraded: replicas {others[0].index} and {others[1].index} run "
        f"{new_release}, replica {new_primary.index} is the primary of view {new_view}")
    say(f"replica {stale.index}: release {stale.release()}, {stale.state()[1]} of view "
        f"{stale.state()[0]}, new release available: {bool(stale.lines(bundled))}")

    # Applications start. The address of the stale primary is a closed port for the first control.
    closed = socket.socket()
    closed.bind((HOST, 0))
    without_stale = ",".join(f"{HOST}:{closed.getsockname()[1] if i == stale.index else port}"
                             for i, port in enumerate(ports))
    late = ",".join(f"{HOST}:{link.port}" for link in network.late)
    held = [start_application(options, direct, hold=True) for _ in range(8)]
    trigger = [start_application(options, direct if options.first == "request" else late)
               for _ in range(options.clients)]
    control = [start_application(options, without_stale) for _ in range(options.clients)]
    if options.first == "ping":
        time.sleep(28.5)
        for link in network.late:
            network.call(link.switch(True))
        say("the network of the late applications comes up")
    trigger, control = finish_applications(trigger), finish_applications(control)
    say(f"applications with client {new_release}, stale primary reachable:   {summarize(trigger)}")
    say(f"applications with client {new_release}, stale primary unreachable: {summarize(control)}")

    first = [(process, next_outcome(process)) for process in held]
    evicted_client = next((process for process, outcome in first if "TooHigh" in outcome), None)

    # The network fault is over.
    network.isolate(stale.index, False)
    wait_for("the last replica to upgrade", lambda: (
        stale.release() == new_release and stale.state()), 60)
    say(f"network repaired: replica {stale.index} runs {stale.release()}, "
        f"{stale.state()[1]} of view {stale.state()[0]}")
    healed = finish_applications([start_application(options, direct)
                                  for _ in range(options.clients)])
    say(f"applications with client {new_release}, after the repair:           {summarize(healed)}")
    if evicted_client:
        evicted_client.stdin.write("again\n")
        evicted_client.stdin.flush()
        say(f"a client evicted before the repair, same object, next request:  "
            f"{next_outcome(evicted_client)}")
    for process, _ in first:
        process.communicate()

    # What the stale primary and the client have logged.
    log = stale.log()
    paths = {"request": 0, "ping": 0}
    for result in evicted(trigger):
        client = re.search(r"(\d+): session evicted", result["log"])[1]
        handler = re.search(rf"on_(request|ping)\w*: ignoring unsupported client version; "
                            rf"too high \(client={client} ", log)
        paths[handler[1]] += 1
    sent = [len(stale.lines(f"{handler}: ignoring unsupported client version; too high"))
            for handler in ("on_request", "on_ping_client")]
    print(f"\nthe {len(evicted(trigger))} rejected applications were evicted by replica "
          f"{stale.index} on a request: {paths['request']}, on a ping: {paths['ping']}")
    print(f"evictions sent by replica {stale.index} on a request: {sent[0]}, on a ping: {sent[1]}")
    handler = "on_ping_client" if options.first == "ping" else "on_request"
    first_line = next(iter(stale.lines(f"{handler}: ignoring unsupported client version")), "")
    client = re.search(r"client=(\d+)", first_line)
    for line in stale.lines(rf"client={client[1]}\b")[:2] if client else []:
        print("  " + line)
    others_sent = sum(len(r.lines(r"sending eviction message")) for r in others)
    print(f"evictions sent by replicas {others[0].index} and {others[1].index}: {others_sent}")
    if evicted(trigger):
        print("log of an evicted application:")
        for line in evicted(trigger)[0]["log"].splitlines():
            if "evicted" in line:
                print("  " + line)

    served = [sum(r["outcome"].startswith("ok") for r in results) for results in (control, healed)]
    reproduced = evicted(trigger) and served == [options.clients, options.clients]
    print(f"\n{'REPRODUCED' if reproduced else 'NOT REPRODUCED'}: {len(evicted(trigger))}/"
          f"{len(trigger)} applications rejected with ClientReleaseTooHighError although client "
          f"and cluster both run {new_release}; controls served: {served[0]}/{len(control)} "
          f"without the stale primary, {served[1]}/{len(healed)} after the repair")
    return 0 if reproduced else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--old", help="tigerbeetle binary of the release before the upgrade")
    parser.add_argument("--new", help="tigerbeetle binary of the release after the upgrade")
    parser.add_argument("--client-lib", required=True, help="directory with the Python client")
    parser.add_argument("--cut", choices=("during", "before"), default="during")
    parser.add_argument("--stale", type=int, choices=(0, 1, 2), help="index of the stale primary")
    parser.add_argument("--first", choices=("request", "ping"), default="request")
    parser.add_argument("--clients", type=int, default=20)
    parser.add_argument("--work", default=".", help="directory for the files of the replicas")
    parser.add_argument("--keep-logs", help="copy the logs of the replicas to this directory")
    parser.add_argument("--application", help=argparse.SUPPRESS)
    parser.add_argument("--hold", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.application:
        return application(options.client_lib, options.application, options.hold)
    options.old, options.new = os.path.abspath(options.old), os.path.abspath(options.new)

    sockets = [socket.create_server((HOST, 0)) for _ in range(3)]
    ports = [s.getsockname()[1] for s in sockets]
    for s in sockets:
        s.close()
    network = Network(ports)
    root = tempfile.mkdtemp(prefix="stale-primary-", dir=options.work)
    replicas = []
    try:
        for i in range(3):
            addresses = ",".join(
                f"{HOST}:{network.links[(i, j)].port if j > i else ports[j]}" for j in range(3))
            replicas.append(Replica(i, options, root, addresses))
        return run(options, root, replicas, network, ports)
    except SetupError as error:
        print(f"SETUP FAILED: {error}")
        for replica in replicas:
            if replica.process:
                print(f"--- log of replica {replica.index}\n{replica.log_tail()}")
        return 2
    finally:
        for replica in replicas:
            if replica.process:
                replica.process.kill()
                replica.process.wait()
            if options.keep_logs and os.path.exists(replica.log_path):
                os.makedirs(options.keep_logs, exist_ok=True)
                shutil.copy(replica.log_path,
                            os.path.join(options.keep_logs, f"replica{replica.index}.log"))
        shutil.rmtree(root)


if __name__ == "__main__":
    sys.exit(main())
