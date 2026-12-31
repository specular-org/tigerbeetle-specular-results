#!/usr/bin/env python3
"""
A primary that receives no requests keeps its role, and every client waits for ever.

Black-box reproduction. It runs the unmodified `tigerbeetle` binary: three replicas and the real
client (`tigerbeetle repl`), each in its own network namespace, joined by a bridge. The only thing
the test controls is which IP packets the network loses. Nothing inside TigerBeetle is modified,
paused, or fed a fabricated message.

Faults (all applied after the cluster is up, before the request is issued):

  healthy        no fault.
  direct-link    every packet client -> primary is lost. Backups can still reach the primary.
  large-to-primary
                 the path towards the primary loses packets above 1400 bytes, from everyone, and no
                 ICMP error comes back (a path-MTU black hole). Packets from the primary are fine.
  large-both-ways
                 the same black hole in both directions of the primary's path.
  all-to-primary every packet towards the primary is lost, whatever its size.
  isolated       the primary is cut off completely, both directions.
  large-to-backup
                 the same black hole, in front of a backup instead of the primary.
  established-client
                 large-to-primary, but it starts while a long-lived client (`tigerbeetle benchmark`)
                 is already sending batches. Success is measured by the cluster's op number.
  established-client-isolated
                 the control for it: the primary is cut off completely under the same load.
  second-client  large-to-primary, and half way through the watch another client starts sending
                 requests that fit in one packet.
  mtu-probing    large-to-primary with net.ipv4.tcp_mtu_probing=1 on every host. Every other case
                 keeps the Linux default, 0.

The request is a batch of 20 transfers (2944 bytes), so it needs more than one full-size packet.

Usage:   test_bugMC-16_primary_keeps_role.py [--trials N] [--control-trials N] [--watch SECONDS]
             [--cases A,B] [--replicas N] [--primary I] [--parallel N] [--logs DIR]
Needs:   Linux with unprivileged user namespaces; ip, nft, nsenter, unshare, ethtool. No root.
Exit:    0 when the defect was observed and every control behaved, 1 otherwise.
"""
import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

BINARY = "/mnt/run/tigerbeetle/tigerbeetle"
REPLICA_COUNT = 3  # --replicas
SUBNET = "10.77.0."
CLIENT_IP = SUBNET + "20"
LARGE = "ip length > 1400"
# The data files go to tmpfs: this test is about the network, not about the disk.
FAST = "/dev/shm" if os.access("/dev/shm", os.W_OK) else tempfile.gettempdir()

# name -> (rules on packets arriving at the target, rules on packets leaving it, target,
#          is the defect expected here; None = observed and reported, not judged)
CASES = {
    "healthy": ([], [], "primary", False),
    "direct-link": (["ip saddr %s" % CLIENT_IP], [], "primary", False),
    "large-to-primary": ([LARGE], [], "primary", True),
    "large-both-ways": ([LARGE], [LARGE], "primary", True),
    "all-to-primary": (["ip version 4"], [], "primary", None),
    "isolated": (["ip version 4"], ["ip version 4"], "primary", False),
    "large-to-backup": ([LARGE], [], "backup", False),
    "established-client": ([LARGE], [], "primary", True),
    "established-client-isolated": (["ip version 4"], ["ip version 4"], "primary", False),
    "second-client": ([LARGE], [], "primary", None),
    "mtu-probing": ([LARGE], [], "primary", False),
}
SETTLE = 10  # Seconds after the request before the steady state is measured.


def run(cmd, text=""):
    done = subprocess.run(cmd, input=text, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          universal_newlines=True)
    if done.returncode != 0:
        raise RuntimeError("%s\n%s\n%s" % (" ".join(cmd), text, done.stdout))
    return done.stdout


def replica_ips():
    return [SUBNET + str(10 + i) for i in range(REPLICA_COUNT)]


def addresses():
    return "--addresses=" + ",".join(ip + ":3000" for ip in replica_ips())


def netns(name, cmd):
    return ["nsenter", "--net=/run/netns/" + name] + cmd


# ---------------------------------------------------------------- one cluster, inside namespaces


class Cluster:
    def __init__(self, binary, work, data):
        self.binary, self.work, self.data = binary, work, data
        self.logs = [os.path.join(work, "replica%d.log" % i) for i in range(REPLICA_COUNT)]
        self.processes = []

    def network_up(self, mtu_probing):
        run(["mount", "-t", "tmpfs", "tmpfs", "/run"])  # Private to this mount namespace.
        run(["ip", "link", "add", "br0", "type", "bridge"])
        run(["ip", "link", "set", "br0", "up"])
        nodes = [("r%d" % i, ip) for i, ip in enumerate(replica_ips())] + [("c", CLIENT_IP)]
        for name, ip in nodes:
            run(["ip", "netns", "add", name])
            run(["ip", "link", "add", "v" + name, "type", "veth",
                 "peer", "name", "eth0", "netns", name])
            run(["ip", "link", "set", "v" + name, "master", "br0", "up"])
            run(["ip", "-n", name, "addr", "add", ip + "/24", "dev", "eth0"])
            run(["ip", "-n", name, "link", "set", "eth0", "up"])
            run(["ip", "-n", name, "link", "set", "lo", "up"])
            # Without offloads every packet is a real wire packet of at most 1500 bytes.
            offloads = ["tso", "off", "gso", "off", "gro", "off"]
            run(["ethtool", "-K", "v" + name] + offloads)
            run(netns(name, ["ethtool", "-K", "eth0"] + offloads))
            if mtu_probing:
                run(netns(name, ["sh", "-c", "echo 1 > /proc/sys/net/ipv4/tcp_mtu_probing"]))

    def start(self, i):
        log = open(self.logs[i], "ab")
        return subprocess.Popen(
            netns("r%d" % i, [
                self.binary, "start", "--development", "--experimental", "--log-debug",
                "--cache-grid=256MiB", addresses(),
                os.path.join(self.data, "r%d.tigerbeetle" % i)]),
            stdin=subprocess.DEVNULL, stdout=log, stderr=log)

    def start_all(self):
        self.processes = [self.start(i) for i in range(REPLICA_COUNT)]
        self.wait_ready()

    def move_primary_to(self, wanted):
        """Restart whichever replica is primary until the wanted one has taken over."""
        while self.roles().index("N") != wanted:
            primary = self.roles().index("N")
            self.processes[primary].kill()
            self.processes[primary].wait()
            deadline = time.monotonic() + 60
            while not any(role == "N" for i, role in enumerate(self.roles()) if i != primary):
                if time.monotonic() > deadline:
                    raise RuntimeError("no new primary: " + self.roles())
                time.sleep(0.2)
            open(self.logs[primary], "wb").close()  # Forget the role it had before the restart.
            self.processes[primary] = self.start(primary)
            self.wait_ready()

    def text(self, i):
        with open(self.logs[i], errors="replace") as f:
            return f.read()

    def tail(self, i, size=200_000):
        with open(self.logs[i], "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - size))
            return f.read().decode(errors="replace")

    def roles(self):
        """Role letters straight from the log prefix: N = normal primary, n = normal backup."""
        out = []
        for i in range(REPLICA_COUNT):
            found = re.findall(r"\): %d([NnVvRrHh]): " % i, self.tail(i))
            out.append(found[-1] if found else "?")
        return "".join(out)

    def views(self):
        out = []
        for i in range(REPLICA_COUNT):
            found = re.findall(r"on_message: view=(\d+) ", self.tail(i))
            out.append(int(found[-1]) if found else None)
        return out

    def wait_ready(self, seconds=60):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            for i, p in enumerate(self.processes):
                if p.poll() is not None:
                    raise RuntimeError("replica %d exited: %s" % (i, self.tail(i, 2000)))
            if sorted(self.roles()) == ["N"] + ["n"] * (REPLICA_COUNT - 1):
                return
            time.sleep(0.2)
        raise RuntimeError("cluster did not become ready: " + self.roles())

    def client(self, arguments, log):
        return subprocess.Popen(
            netns("c", [self.binary] + arguments + [addresses()]),
            stdin=subprocess.DEVNULL, stdout=open(log, "wb"), stderr=subprocess.STDOUT)

    def request(self, command, log):
        return self.client(["repl", "--cluster=0", "--command=" + command], log)

    def op(self):
        """Highest op that any replica has prepared."""
        found = [0]
        for i in range(REPLICA_COUNT):
            found += [int(n) for n in re.findall(r"on_prepare: advancing: op=\d+\.\.(\d+) ",
                                                 self.text(i))]
        return max(found)

    def cut(self, node, arriving, leaving):
        """Lose packets on the path to (arriving) and from (leaving) one node."""
        table = "table %s fault {\n chain lossy {\n  type filter hook %s;\n%s }\n}\n"
        if arriving:
            run(netns(node, ["nft", "-f", "-"]), table % (
                "ip", "prerouting priority -300",
                "".join("  %s counter drop\n" % rule for rule in arriving)))
        if leaving:
            run(["nft", "-f", "-"], table % (
                "netdev", "ingress device v%s priority 0" % node,
                "".join("  %s counter drop\n" % rule for rule in leaving)))

    def heal(self, node):
        lost = sum(int(n) for n in re.findall(
            r"packets (\d+)", run(netns(node, ["nft", "list", "ruleset"])) +
            run(["nft", "list", "ruleset"])))
        run(netns(node, ["nft", "flush", "ruleset"]))
        run(["nft", "flush", "ruleset"])
        return lost


def stamp(epoch):
    return datetime.datetime.fromtimestamp(
        epoch, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.") + "%03dZ" % (epoch % 1 * 1000)


def replied(client, log):
    """The client ended, and it did so because all 20 transfers were created."""
    if client.poll() is None:
        return False
    with open(log, errors="replace") as f:
        created = f.read().count("CreateTransferStatus.created")
    if client.returncode != 0 or created != 20:
        raise RuntimeError("client failed: exit %d, created %d" % (client.returncode, created))
    return True


def observe(cluster, begin, end):
    """What each replica logged between two moments."""
    out = []
    for i in range(REPLICA_COUNT):
        lines = [l for l in cluster.text(i).splitlines() if stamp(begin) <= l[:24] <= stamp(end)]

        def count(pattern):
            return sum(1 for l in lines if re.search(pattern, l))
        beats = [datetime.datetime.strptime(l[:23], "%Y-%m-%d %H:%M:%S.%f")
                 for l in lines if "n: on_commit: " in l]
        gaps = [(b - a).total_seconds() for a, b in zip(beats, beats[1:])]
        out.append({
            "requests_received": count(r"on_message: .* Request\{"),
            "prepares_started": count(r"primary_pipeline_prepare: prepare"),
            "abdicate_timer_started": count(r"primary_abdicate_timeout started"),
            "abdicating": count(r"on_primary_abdicate_timeout: abdicating"),
            "requests_forwarded": count(r"on_request: forwarding "),
            "heartbeats": len(beats),
            "heartbeat_gap_max": max(gaps, default=None),
            "heartbeat_lost": count(r"heartbeat lost"),
            "view_changes": count(r"transition_to_view_change_status"),
            "connections_timed_out": count(r"ConnectionTimedOut"),
        })
    return out


def inner(args):
    arriving, leaving, target_role, _ = CASES[args.inner]
    load = args.inner.startswith("established-client")
    log = lambda name: os.path.join(args.work, name)
    cluster = Cluster(args.binary, args.work, args.data)
    cluster.network_up(mtu_probing=args.inner == "mtu-probing")
    cluster.start_all()
    if args.primary is not None:
        cluster.move_primary_to(args.primary)

    accounts = "create_accounts id=1 ledger=1 code=1, id=2 ledger=1 code=1;"
    if cluster.request(accounts, log("client_before.log")).wait(timeout=40) != 0:
        raise RuntimeError("request before the fault failed")
    if load:
        client = cluster.client(["benchmark", "--account-count=100", "--transfer-count=100000000",
                                 "--transfer-batch-count=100", "--transfer-batch-delay=50ms"],
                                log("client.log"))
        time.sleep(6)
        if cluster.op() < 50 or client.poll() is not None:
            raise RuntimeError("no load: op=%d %s" % (cluster.op(), open(log("client.log")).read()))

    roles_before, views_before = cluster.roles(), cluster.views()
    primary = roles_before.index("N")
    target = primary if target_role == "primary" else (primary + 1) % REPLICA_COUNT
    node = "r%d" % target
    op_before = cluster.op()
    cluster.cut(node, arriving, leaving)
    fault_at = time.time()

    result = {"case": args.inner, "primary": primary, "watch": args.watch,
              "tcp_mtu_probing": run(netns("c", [
                  "cat", "/proc/sys/net/ipv4/tcp_mtu_probing"])).strip(),
              "roles_before": roles_before, "views_before": views_before}
    if load:
        # The client is served as long as the cluster keeps preparing its batches.
        time.sleep(SETTLE)
        op_settled = cluster.op()
        time.sleep(args.watch - SETTLE)
        op_after = cluster.op()
        served = op_after > op_settled
        result.update(ops=[op_before, op_settled, op_after],
                      outcome="served: %d ops" % (op_after - op_settled) if served
                      else "NOT SERVED in %d s" % args.watch)
        since = fault_at
    else:
        time.sleep(1)
        transfers = "create_transfers " + ", ".join(
            "id=%d debit_account_id=1 credit_account_id=2 amount=1 ledger=1 code=1" % (n + 1)
            for n in range(20)) + ";"
        since = time.time()
        client = cluster.request(transfers, log("client.log"))
        second = second_since = None
        while client.poll() is None and time.time() < since + args.watch:
            if (args.inner == "second-client" and second is None and
                    time.time() > since + args.watch / 2):
                second_since = time.time()
                second = cluster.request("lookup_accounts id=1;", log("client_second.log"))
            time.sleep(0.05)
        served = replied(client, log("client.log"))
        result["outcome"] = ("reply after %.1f s" % (time.time() - since) if served
                             else "NO REPLY in %d s" % args.watch)
        if second:
            result["second_client_at"] = round(second_since - since, 1)
            result["second_client"] = "replied" if second.poll() is not None else "no reply"
    until = time.time()
    result.update(served=served, roles_after=cluster.roles(), views_after=cluster.views())
    # A stuck run is judged on its steady state; a served one on everything since the fault.
    begin = fault_at if served else since + SETTLE
    result["window"] = round(until - begin, 1)
    result["seen"] = observe(cluster, begin, until)

    result["packets_lost"] = cluster.heal(node)
    if not served:
        healed = time.time()
        while time.time() < healed + 40 and (
                cluster.op() <= result["ops"][2] if load else client.poll() is None):
            time.sleep(0.2)
        recovered = (cluster.op() > result["ops"][2] if load
                     else replied(client, log("client.log")))
        result["after_healing"] = ("%.1f s" % (time.time() - healed)) if recovered else "none"
    if client.poll() is None:
        client.kill()
    json.dump(result, open(log("result.json"), "w"), indent=1)


# ------------------------------------------------------------------------------- outer driver


def template(binary):
    """Format the three data files once; formatting is slow and independent of the test."""
    digest = hashlib.sha256(open(binary, "rb").read()).hexdigest()[:16]
    path = os.path.join(FAST, "tb-template-%s-%s-%d" % (os.getuid(), digest, REPLICA_COUNT))
    if not os.path.isdir(path):
        making = tempfile.mkdtemp(prefix="tb-template-making-", dir=FAST)
        formats = [subprocess.Popen(
            [binary, "format", "--cluster=0", "--replica=%d" % i,
             "--replica-count=%d" % REPLICA_COUNT, "--development",
             os.path.join(making, "r%d.tigerbeetle" % i)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for i in range(REPLICA_COUNT)]
        if any(p.wait(timeout=240) for p in formats):
            sys.exit("format failed")
        os.rename(making, path)
    return path


def one(args, source, case, trial):
    work = os.path.join(args.logs, "%s-%d" % (case, trial))
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    data = tempfile.mkdtemp(prefix="tb-data-", dir=FAST)
    for i in range(REPLICA_COUNT):
        name = "r%d.tigerbeetle" % i
        run(["cp", "--sparse=always", os.path.join(source, name), os.path.join(data, name)])
    console = os.path.join(work, "console.log")
    with open(console, "wb") as out:
        subprocess.run(
            ["timeout", "-k", "5", str(args.watch + 170),
             "unshare", "-Urnmp", "--fork", "--kill-child", "--mount-proc",
             sys.executable, os.path.abspath(__file__), "--inner", case, "--work", work,
             "--data", data, "--watch", str(args.watch), "--binary", args.binary,
             "--replicas", str(REPLICA_COUNT)] +
            ([] if args.primary is None else ["--primary", str(args.primary)]),
            stdin=subprocess.DEVNULL, stdout=out, stderr=out)
    shutil.rmtree(data, ignore_errors=True)
    path = os.path.join(work, "result.json")
    if not os.path.exists(path):
        return {"case": case, "trial": trial, "error": open(console).read()[-1500:]}
    return dict(json.load(open(path)), trial=trial)


def report(results):
    line = "%-27s %2s  %-22s %-8s %-5s %-14s | %-31s | %s"
    print(line % ("fault", "#", "client", "healed", "view", "roles", "primary saw", "backups saw"))
    for r in results:
        if "error" in r:
            print("%-27s %2d  ERROR %s" % (r["case"], r["trial"], r["error"]))
            continue
        p = r["seen"][r["primary"]]
        backups = [r["seen"][i] for i in range(REPLICA_COUNT) if i != r["primary"]]
        gaps = [b["heartbeat_gap_max"] for b in backups if b["heartbeat_gap_max"] is not None]
        top = lambda views: max(v for v in views if v is not None)
        extra = ""
        if "second_client" in r:
            extra = "; second client at %.0f s: %s" % (r["second_client_at"], r["second_client"])
        print(line % (
            r["case"], r["trial"], r["outcome"], r.get("after_healing", ""),
            "%d->%d" % (top(r["views_before"]), top(r["views_after"])),
            "%s->%s" % (r["roles_before"], r["roles_after"]),
            "requests=%d abdicate_timer=%d" % (p["requests_received"],
                                               p["abdicate_timer_started"]),
            "requests=%d heartbeats=%d in %.0f s, max gap %s, lost=%d, view changes=%d%s" % (
                sum(b["requests_forwarded"] for b in backups),
                sum(b["heartbeats"] for b in backups), r["window"],
                "%.2f s" % max(gaps) if gaps else "-",
                sum(b["heartbeat_lost"] for b in backups),
                sum(x["view_changes"] for x in r["seen"]), extra)))


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--binary", default=BINARY)
    parser.add_argument("--cases", default=",".join(CASES))
    parser.add_argument("--trials", type=int, default=1, help="trials of each defect case")
    parser.add_argument("--control-trials", type=int, default=1)
    parser.add_argument("--watch", type=int, default=120)
    parser.add_argument("--logs", default=None)
    parser.add_argument("--replicas", type=int, default=3)
    parser.add_argument("--primary", type=int, default=None,
                        help="replica that must be primary (default: the first elected, 1)")
    parser.add_argument("--parallel", type=int, default=16)
    parser.add_argument("--inner", help=argparse.SUPPRESS)
    parser.add_argument("--work", help=argparse.SUPPRESS)
    parser.add_argument("--data", help=argparse.SUPPRESS)
    args = parser.parse_args()
    global REPLICA_COUNT
    REPLICA_COUNT = args.replicas
    if args.inner:
        return inner(args)

    args.logs = args.logs or tempfile.mkdtemp(prefix="tb-mc16-")
    source = template(args.binary)
    version = subprocess.run([args.binary, "version"], capture_output=True, text=True).stdout
    print(version.strip() or "tigerbeetle", "| watch %d s | logs %s" % (args.watch, args.logs))

    jobs = [(case, trial) for case in args.cases.split(",") for trial in range(
        1, 1 + (args.trials if CASES[case][3] is not False else args.control_trials))]
    jobs.sort(key=lambda job: CASES[job[0]][3] is False)  # The long ones first.
    with concurrent.futures.ThreadPoolExecutor(args.parallel) as pool:
        results = list(pool.map(lambda job: one(args, source, *job), jobs))
    results.sort(key=lambda r: (list(CASES).index(r["case"]), r["trial"]))
    json.dump(results, open(os.path.join(args.logs, "results.json"), "w"), indent=1)
    report(results)

    bad = [r for r in results if "error" in r or (
        CASES[r["case"]][3] is not None and
        r["served"] == CASES[r["case"]][3])]
    hits = [r for r in results if "error" not in r and CASES[r["case"]][3] and not r["served"]]
    tried = [r for r in results if CASES[r["case"]][3]]
    print("defect observed in %d of %d trials; unexpected outcomes: %d" % (
        len(hits), len(tried), len(bad)))
    return 0 if hits and not bad else 1


if __name__ == "__main__":
    sys.exit(main())
