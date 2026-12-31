#!/usr/bin/env python3
"""
A pair of replicas stays disconnected when only the lower-numbered one cannot open connections.

A replica dials only the replicas that come after it in --addresses (src/message_bus.zig:335 and
:509). If replica 0 cannot open connections to replica 1, but replica 1 could open connections to
replica 0, nobody ever opens one, and the two stay disconnected.

The test runs unmodified replicas on separate "hosts": network namespaces with their own address,
joined by a bridge, inside of an unprivileged user namespace (root is not needed). The only thing
that differs between a scenario and its mirror image is the host that has the firewall rule

    iptables -A INPUT -p tcp --syn -s <the other replica> -j REJECT --reject-with tcp-reset

It refuses new connections from one replica, and leaves the opposite direction alone. All else is
the public interface: `tigerbeetle format`, `tigerbeetle start` and `tigerbeetle repl`.

Each trial has its own namespaces, data files and processes. In each, a client submits a request
at the end, and the test records whether there is a reply within the window. After that it removes
the obstacle, to show that nothing else is in the way.

  2 replicas:
  pair-lower-blocked    Replica 0 cannot connect to 1; 1 can connect to 0.
  pair-lower-dropped    The same with DROP in place of REJECT.
  pair-lower-restarted  The same, and both replicas are restarted halfway.
  pair-lower-later      The rule is added while the cluster runs. Then replica 1 is restarted.
  pair-higher-blocked   Control, the mirror image: 1 cannot connect to 0; 0 can connect to 1.
  pair-open             Control: no rule.

  3 replicas, of which replica 2 crashes:
  trio-lower-blocked    Replica 0 cannot connect to 1; 1 can connect to 0.
  trio-higher-blocked   Control, the mirror image.
  trio-open             Control: no rule.

  6 replicas (the recommended size), of which the primary and one more crash:
  six-lowest-blocked    Replica 0 cannot connect to any other replica; they can connect to 0.
  six-highest-blocked   Control, the mirror image: 5 cannot connect to any other replica.
  six-pair-blocked      Only one pair is affected: 0 cannot connect to 3; 3 can connect to 0.

  3 replicas, of which one moves to a new address, and then replica 1 crashes:
  move-highest          Replica 2 moves. 0 and 1 keep running with the old address.
  move-lowest           Control: replica 0 moves. 1 and 2 keep running with the old address.

Usage:  timeout -k 10s 5m python3 test_bugCR-D-54_one_way_dial.py < /dev/null
Exit:   0 reproduced (each trial has the expected outcome), 1 not reproduced, 2 set-up error
Needs:  Linux with unprivileged user namespaces, iproute2, iptables, util-linux; about 2.7 GiB of
        memory per replica (the data files are in a tmpfs that disappears with the namespace).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

TIGERBEETLE = os.environ.get("TIGERBEETLE", "/mnt/run/tigerbeetle/tigerbeetle")
PORT = 3000
ECHO_PORT = 4000
# The probes use source ports outside of the ephemeral range, so that they can be told apart from
# the connection attempts of the replicas.
PROBE_PORTS = (61001, 61400)
MEMORY_PER_REPLICA_GIB = 2.7
SETTLE_SECONDS = 5  # Several times the maximum delay between two attempts to connect, which is 1s.

# name: (function, arguments, is it repeated, is the request expected to hang on affected code)
SCENARIOS = {
    "pair-lower-blocked": ("pair", {"blocked": [(0, 1)]}, True, True),
    "pair-lower-dropped": ("pair", {"blocked": [(0, 1)], "how": "DROP"}, False, True),
    "pair-lower-restarted": ("pair", {"blocked": [(0, 1)], "restart": True}, False, True),
    "pair-lower-later": ("later", {"blocked": [(0, 1)]}, False, True),
    "pair-higher-blocked": ("pair", {"blocked": [(1, 0)]}, True, False),
    "pair-open": ("pair", {}, False, False),
    "trio-lower-blocked": ("trio", {"blocked": [(0, 1)]}, True, True),
    "trio-higher-blocked": ("trio", {"blocked": [(1, 0)]}, True, False),
    "trio-open": ("trio", {}, False, False),
    "six-lowest-blocked": ("six", {"blocked": [(0, i) for i in range(1, 6)]}, False, True),
    "six-highest-blocked": ("six", {"blocked": [(5, i) for i in range(5)]}, False, False),
    "six-pair-blocked": ("six", {"blocked": [(0, 3)]}, False, False),
    "move-highest": ("move", {"moved": 2}, False, True),
    "move-lowest": ("move", {"moved": 0}, False, False),
}
REPLICAS = {"pair": 2, "later": 2, "trio": 3, "six": 6, "move": 3}

ECHO_SERVER = """
import socket, sys, threading
server = socket.create_server(("", int(sys.argv[1])))
def echo(connection):
    while data := connection.recv(65536):
        connection.sendall(data)
    connection.close()
while True:
    threading.Thread(target=echo, args=(server.accept()[0],), daemon=True).start()
"""

PROBE = """
import socket, sys, threading
source, target, port, source_port, size = sys.argv[1], sys.argv[2], *map(int, sys.argv[3:6])
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.settimeout(3)
s.bind((source, source_port))
try:
    s.connect((target, port))
except ConnectionRefusedError:
    sys.exit(print("refused"))
except TimeoutError:
    sys.exit(print("timeout"))
if size == 0:
    sys.exit(print("connected"))
data = bytes(size)
threading.Thread(target=lambda: s.sendall(data), daemon=True).start()
received = 0
while received < size:
    received += len(s.recv(65536))
print("connected, %d KiB sent and %d KiB received" % (size // 1024, received // 1024))
"""


def run(command):
    result = subprocess.run(
        [str(argument) for argument in command],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError("%s\n%s" % (" ".join(map(str, command)), result.stdout))
    return result.stdout


class Host:
    """A network namespace with one address, which is connected to the bridge."""

    def __init__(self, name, ip):
        self.name, self.ip = name, ip
        self.holder = subprocess.Popen(["unshare", "--net", "sleep", "infinity"])
        own = os.readlink("/proc/self/ns/net")
        while os.readlink("/proc/%d/ns/net" % self.holder.pid) == own:
            time.sleep(0.01)
        run(["ip", "link", "add", "v-" + name, "type", "veth",
             "peer", "name", "eth0", "netns", self.holder.pid])
        run(["ip", "link", "set", "v-" + name, "master", "br0", "up"])
        self.run("ip", "address", "add", ip + "/24", "dev", "eth0")
        self.run("ip", "link", "set", "eth0", "up")
        self.run("ip", "link", "set", "lo", "up")

    def enter(self, *command):
        return ["nsenter", "--target", str(self.holder.pid), "--net", *map(str, command)]

    def run(self, *command):
        return run(self.enter(*command))

    def spawn(self, *command, output=subprocess.DEVNULL):
        return subprocess.Popen(
            self.enter(*command),
            stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)


class Cluster:
    """The hosts, the replicas and the client of one trial."""

    def __init__(self, replica_count, output, options):
        self.started = time.monotonic()
        self.replica_count, self.output, self.window = replica_count, output, options.window
        self.flags = [] if options.production else ["--development"]
        self.steps = (output / "steps.log").open("w")
        self.data = output / "data"
        self.data.mkdir()
        if not options.production:
            run(["mount", "-t", "tmpfs", "-o", "size=8g", "none", self.data])
        run(["mount", "-t", "tmpfs", "none", "/run"])  # For the lock file of iptables.
        run(["ip", "link", "add", "br0", "type", "bridge"])
        run(["ip", "link", "set", "br0", "up"])

        self.client_host = Host("client", "10.54.0.9")
        self.hosts = [self.replica_host("r%d" % i, "10.54.0.1%d" % i) for i in range(replica_count)]
        self.addresses = [host.ip for host in self.hosts]
        self.count_dials(self.hosts)
        self.processes = [None] * replica_count
        self.probe_port = PROBE_PORTS[0]

        for process in [
            subprocess.Popen(
                [TIGERBEETLE, "format", "--cluster=0", "--replica=%d" % i,
                 "--replica-count=%d" % replica_count, *self.flags, self.file(i)],
                stdin=subprocess.DEVNULL, stderr=(output / ("format-%d.log" % i)).open("w"))
            for i in range(replica_count)
        ]:
            assert process.wait(120) == 0

    def log(self, text):
        self.steps.write("%6.1fs  %s\n" % (time.monotonic() - self.started, text))
        self.steps.flush()

    # Replicas:

    def file(self, replica):
        return self.data / ("0_%d.tigerbeetle" % replica)

    def log_file(self, replica):
        return self.output / ("replica-%d.log" % replica)

    def start(self, *replicas, addresses=None):
        addresses = ",".join("%s:%d" % (ip, PORT) for ip in addresses or self.addresses)
        before = {}
        for i in replicas:
            assert self.processes[i] is None
            with self.log_file(i).open("a") as output:
                before[i] = self.log_file(i).read_text().count("listening on")
                self.processes[i] = self.hosts[i].spawn(
                    TIGERBEETLE, "start", "--addresses=" + addresses, *self.flags, self.file(i),
                    output=output)
        for i in replicas:
            deadline = time.monotonic() + 60
            while self.log_file(i).read_text().count("listening on") == before[i]:
                assert self.processes[i].poll() is None, "replica %d exited" % i
                assert time.monotonic() < deadline, "replica %d does not listen" % i
                time.sleep(0.05)
        self.log("start replica %s with --addresses=%s" % (
            ", ".join(map(str, replicas)), addresses))

    def stop(self, *replicas):
        for i in replicas:
            self.processes[i].kill()
        for i in replicas:
            self.processes[i].wait(30)
            self.processes[i] = None
        self.log("kill replica %s" % ", ".join(map(str, replicas)))

    def alive(self):
        return [i for i, process in enumerate(self.processes) if process and process.poll() is None]

    def status(self, replica):
        """The status and the view of the replica, according to its log."""
        return " ".join(re.findall(
            r"transition_to_(normal|view_change)\w*: view=\d+(?:\.\.(\d+))?",
            self.log_file(replica).read_text())[-1])

    # Client:

    def request(self, account, addresses=None):
        addresses = ",".join("%s:%d" % (ip, PORT) for ip in addresses or self.addresses)
        command = "create_accounts id=%d code=10 ledger=700;" % account
        path = self.output / ("client-%d.log" % account)
        self.log("client submits: %s" % command)
        return {
            "path": path,
            "since": time.monotonic(),
            "process": self.client_host.spawn(
                TIGERBEETLE, "repl", "--cluster=0", "--addresses=" + addresses,
                "--command=" + command, output=path.open("w")),
        }

    def wait(self, request, seconds):
        """Returns the time that the request took in total, or None if there is no reply yet."""
        try:
            code = request["process"].wait(seconds)
        except subprocess.TimeoutExpired:
            self.log("client has no reply after %.0fs" % (time.monotonic() - request["since"]))
            return None
        assert code == 0 and "AccountStatus.created" in request["path"].read_text(), "client failed"
        elapsed = time.monotonic() - request["since"]
        self.log("client has the reply after %.1fs: created" % elapsed)
        return round(elapsed, 1)

    def complete(self, account):
        """A request that has to succeed, because the obstacle is not yet relevant."""
        assert self.wait(self.request(account), 60) is not None, "the cluster is not available"

    # Network:

    def replica_host(self, name, ip):
        host = Host(name, ip)
        host.spawn(sys.executable, "-I", "-c", ECHO_SERVER, ECHO_PORT)
        return host

    def count_dials(self, sources):
        """Counts the packets that open a connection to a replica, except for those of a probe."""
        for target in self.hosts:
            for source in sources:
                if source is not target:
                    # A rule without a target only counts.
                    target.run("iptables", "-I", "INPUT", "-p", "tcp", "--syn", "--dport", PORT,
                               "-s", source.ip, "!", "--sport", "%d:%d" % PROBE_PORTS)

    def dials(self):
        """The number of attempts to connect from one replica to another, as source->target."""
        names = {host.ip: host.name for host in self.hosts}
        counts = {}
        for host in self.hosts:
            for line in host.run("iptables", "-v", "-S", "INPUT").splitlines():
                rule = re.search(r"-s ([\d.]+)/32 .*! --sport .* -c (\d+) \d+ *$", line)
                if rule and rule[1] in names:
                    counts["%s->%s" % (names[rule[1]], host.name)] = int(rule[2])
        return counts

    def firewall(self, change, blocked, how):
        """Refuses new connections from the first replica of each pair, on the host of the second."""
        action = ["DROP"] if how == "DROP" else ["REJECT", "--reject-with", "tcp-reset"]
        for source, target in blocked:
            rule = ["INPUT", "-p", "tcp", "--syn", "-s", self.hosts[source].ip, "-j", *action]
            self.hosts[target].run("iptables", change, *rule)
            self.log("host r%d: iptables %s %s" % (target, change, " ".join(rule)))

    def links(self):
        """The established connections between replicas, as dialer->listener."""
        names = {host.ip: host.name for host in self.hosts}
        links = set()
        for host in self.hosts:
            for line in host.run("ss", "-Htn", "state", "established").splitlines():
                ip, port = line.split()[3].rsplit(":", 1)
                if int(port) == PORT and ip in names:
                    links.add("%s->%s" % (host.name, names[ip]))
        return sorted(links)

    def probe(self, pairs):
        """Can the hosts of these replicas connect to each other, regardless of TigerBeetle?"""
        results = {}
        for a, b in pairs:
            for source, target in [(self.hosts[a], self.hosts[b]), (self.hosts[b], self.hosts[a])]:
                answers = []
                for port, size in [(PORT, 0), (ECHO_PORT, 1 << 20)]:
                    answers.append(source.run(sys.executable, "-I", "-c", PROBE, source.ip,
                                              target.ip, port, self.probe_port, size).strip())
                    self.probe_port += 1
                direction = "%s->%s" % (source.name, target.name)
                results[direction] = "port of the replica %s; echo server %s" % tuple(answers)
                self.log("probe %s: %s" % (direction, results[direction]))
        return results

    def observe(self, request, *pairs, restart=False):
        """Waits for the reply. Checks all along that the pairs are up, and which way is open."""
        probes = [self.probe(pairs)]
        dials_before = self.dials()
        completed = self.wait(request, self.window / 2)
        if completed is None:
            if restart:
                self.stop(*self.alive())
                self.start(*range(self.replica_count))
            probes.append(self.probe(pairs))
            left = self.window - (time.monotonic() - request["since"])
            completed = self.wait(request, max(left, self.window / 4 if restart else 0))
        probes.append(self.probe(pairs))
        dials = self.dials()
        result = {
            "completed": completed,
            "waited": round(time.monotonic() - request["since"]),
            "alive": self.alive(),
            "links": self.links(),
            "dials": {pair: dials[pair] - dials_before[pair] for pair in probes[-1]},
            "probes": probes[-1],
            "probes_agree": all(probe == probes[0] for probe in probes),
        }
        self.log("alive=%(alive)s links=%(links)s dials=%(dials)s" % result)
        return result

    def before_crash(self):
        time.sleep(SETTLE_SECONDS)
        state = {"links_before": self.links(), "status_before": {
            i: self.status(i) for i in range(self.replica_count)}}
        self.log("links=%(links_before)s status=%(status_before)s" % state)
        return state

    def remedy(self, request, result, description, action):
        """Removes the obstacle, to show that it is the only thing in the way of the request."""
        if result["completed"] is None:
            action()
            since = time.monotonic()
            assert self.wait(request, 60) is not None, "no reply after " + description
            result["remedy"] = description
            result["completed_after_remedy"] = round(time.monotonic() - since, 1)
            result["links_after_remedy"] = self.links()
        return result


def pair(cluster, blocked=(), how="REJECT", restart=False):
    """Two replicas, of which one might be unable to connect to the other."""
    if how == "DROP":
        # It takes 17s until an attempt fails (tcp_user_timeout_ms). Allow for several.
        cluster.window = max(cluster.window, 60)
    cluster.firewall("-A", blocked, how)
    cluster.start(0, 1)
    request = cluster.request(1)
    result = cluster.observe(request, (0, 1), restart=restart)
    return cluster.remedy(request, result, "the rule was removed",
                          lambda: cluster.firewall("-D", blocked, how))


def later(cluster, blocked):
    """The rule does not affect the connection that is open already, only the next one."""
    cluster.start(0, 1)
    cluster.complete(1)
    cluster.firewall("-A", blocked, "REJECT")
    time.sleep(SETTLE_SECONDS)
    cluster.complete(2)
    cluster.stop(1)
    cluster.start(1)
    request = cluster.request(3)
    result = cluster.observe(request, (0, 1))
    return cluster.remedy(request, result, "the rule was removed",
                          lambda: cluster.firewall("-D", blocked, "REJECT"))


def trio(cluster, blocked=()):
    """Three replicas tolerate the crash of one, if the two that are left can communicate."""
    cluster.firewall("-A", blocked, "REJECT")
    cluster.start(0, 1, 2)
    cluster.complete(1)
    state = cluster.before_crash()
    cluster.stop(2)
    request = cluster.request(2)
    result = {**cluster.observe(request, (0, 1)), **state}
    return cluster.remedy(request, result, "the rule was removed",
                          lambda: cluster.firewall("-D", blocked, "REJECT"))


def six(cluster, blocked):
    """Six replicas tolerate the crash of two, even if one of them is the primary."""
    cluster.firewall("-A", blocked, "REJECT")
    cluster.start(*range(6))
    cluster.complete(1)
    state = cluster.before_crash()
    views = {int(status.split()[1]) for status in state["status_before"].values()
             if status.startswith("normal")}
    assert views == {1}  # The primary of view 1 is replica 1.
    cluster.stop(1, 2)
    request = cluster.request(2)
    pairs = [link for link in blocked if not {1, 2} & set(link)]
    result = {**cluster.observe(request, *pairs), **state}
    return cluster.remedy(request, result, "the rules were removed",
                          lambda: cluster.firewall("-D", blocked, "REJECT"))


def move(cluster, moved):
    """A replica continues on another host. The others keep running with the old address."""
    cluster.start(0, 1, 2)
    cluster.complete(1)
    cluster.stop(moved)
    cluster.hosts[moved].run("ip", "link", "set", "eth0", "down")
    cluster.hosts[moved] = cluster.replica_host("r%dnew" % moved, "10.54.0.2%d" % moved)
    cluster.count_dials(cluster.hosts)
    addresses = [host.ip for host in cluster.hosts]
    cluster.start(moved, addresses=addresses)
    state = cluster.before_crash()
    cluster.stop(1)
    request = cluster.request(2, addresses)
    stays = 2 - moved
    result = {**cluster.observe(request, (stays, moved)), **state}

    def restart():
        cluster.stop(stays)
        cluster.start(stays, addresses=addresses)
    return cluster.remedy(request, result,
                          "replica %d was restarted with the new address" % stays, restart)


def child(options):
    function, arguments, _, _ = SCENARIOS[options.child]
    output = Path(options.output)
    cluster = Cluster(REPLICAS[function], output, options)
    try:
        result = globals()[function](cluster, **arguments)
    except Exception as error:
        cluster.log("error: %r" % error)
        raise
    finally:
        cluster.stop(*cluster.alive())
        for i in range(cluster.replica_count):
            cluster.file(i).unlink(missing_ok=True)
    result["connect_errors_of_r0"] = len(re.findall(
        r"message_bus\): 0: on_connect: error to=", cluster.log_file(0).read_text()))
    (output / "result.json").write_text(json.dumps(result, indent=1) + "\n")


def parent(options):
    output = Path(options.output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    names = options.only.split(",") if options.only else list(SCENARIOS)
    # The trials that wait for the whole window come first.
    trials = sorted(
        ((name, trial) for name in names
         for trial in range(options.trials if SCENARIOS[name][2] else 1)),
        key=lambda item: not SCENARIOS[item[0]][3])

    def memory(name):
        return REPLICAS[SCENARIOS[name][0]] * MEMORY_PER_REPLICA_GIB

    meminfo = Path("/proc/meminfo").read_text()
    budget = 0.4 * int(re.search(r"MemAvailable: *(\d+)", meminfo)[1]) / 2**20
    print(run([TIGERBEETLE, "version"]).splitlines()[-1], "|", TIGERBEETLE)
    print("kernel %s | window %ds | %s | %d trials, at most %d GiB of memory at once" % (
        os.uname().release, options.window,
        "production settings, data files on disk" if options.production else
        "--development, data files on tmpfs", len(trials), budget))
    print("logs:", output, flush=True)
    if max(memory(name) for name in names) > budget:
        print("SET-UP ERROR: too little memory")
        sys.exit(2)

    def launch(name, trial):
        directory = output / ("%s-%d" % (name, trial))
        directory.mkdir()
        command = ["unshare", "--user", "--map-root-user", "--net", "--mount", "--pid", "--fork",
                   "--kill-child", "--mount-proc", sys.executable, "-I", os.path.abspath(__file__),
                   "--child", name, "--output", str(directory), "--window", str(options.window)]
        command += ["--production"] if options.production else []
        with (directory / "test.log").open("w") as log:
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        return name, trial, directory, process, time.monotonic() + options.window + 180

    failed, results, running = False, {}, []
    while trials or running:
        used = sum(memory(name) for name, *_ in running)
        if trials and used + memory(trials[0][0]) <= budget:
            running.append(launch(*trials.pop(0)))
        for item in list(running):
            name, trial, directory, process, deadline = item
            code = process.poll()
            if code is None and time.monotonic() > deadline:
                process.kill()
                process.wait()
                code = "timeout"
            if code is None:
                continue
            running.remove(item)
            if code == 0:
                results[name, trial] = json.loads((directory / "result.json").read_text())
            else:
                failed = True
                print("%s-%d: set-up error (%s)\n%s" % (
                    name, trial, code, (directory / "test.log").read_text()[-1500:]))
        time.sleep(0.2)

    def show(values):
        return " ".join(str(value) for value in values) or "none"

    reproduced = not failed
    print("\n%-21s %-9s %-9s %-17s %-12s %s" % ("scenario", "expected", "no reply", "reply after",
                                                "waited", "links between replicas (at the end)"))
    for name in names:
        of_name = [result for (n, _), result in sorted(results.items()) if n == name]
        hangs = sum(result["completed"] is None for result in of_name)
        reproduced &= hangs == (len(of_name) if SCENARIOS[name][3] else 0)
        print("%-21s %-9s %-9s %-17s %-12s %s" % (
            name, "no reply" if SCENARIOS[name][3] else "reply", "%d/%d" % (hangs, len(of_name)),
            show("-" if r["completed"] is None else "%.1fs" % r["completed"] for r in of_name),
            show("%ds" % r["waited"] if r["completed"] is None else "-" for r in of_name),
            show(of_name[-1]["links"] if of_name else [])))

    print("\nWhile the client waits (each direction is probed three times, with the same result):")
    for name in names:
        for (_, trial), result in sorted(item for item in results.items() if item[0][0] == name):
            if result["completed"] is not None:
                continue
            print("  %s-%d, replicas alive: %s%s" % (
                name, trial, show(result["alive"]),
                "" if result["probes_agree"] else " (THE PROBES DIFFER, see steps.log)"))
            if "links_before" in result:
                print("    before the crash: links %s; status of replica 0: %s" % (
                    show(result["links_before"]), result["status_before"]["0"]))
            for direction, answer in result["probes"].items():
                print("    %s: %s; the replica dialed %d times" % (
                    direction, answer, result["dials"][direction]))
            print("    replica 0 logged %d connect errors" % result["connect_errors_of_r0"])
            print("    reply %.1fs after %s, then links: %s" % (
                result["completed_after_remedy"], result["remedy"],
                show(result["links_after_remedy"])))

    print("\n" + ("SET-UP ERROR" if failed else
                  "REPRODUCED: each trial has the expected outcome" if reproduced else
                  "NOT REPRODUCED"))
    sys.exit(2 if failed else 0 if reproduced else 1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--window", type=int, default=45, help="seconds to wait for a reply")
    parser.add_argument("--trials", type=int, default=3, help="trials of the main scenarios")
    parser.add_argument("--only", help="comma-separated names of scenarios")
    parser.add_argument("--production", action="store_true",
                        help="no --development, data files below --output instead of in a tmpfs")
    parser.add_argument("--output", default="/tmp/test_bugCR-D-54_%d" % time.time())
    parser.add_argument("--child", help=argparse.SUPPRESS)
    options = parser.parse_args()
    child(options) if options.child else parent(options)
