#!/usr/bin/env python3
"""A new cluster whose data files were formatted by different releases stops at op 960.

Only the public interface is used: official release binaries (`format`, `start`, `inspect`) and the
official Python client. No source is patched, no state is injected, no timing is controlled. A
replica that exits is started again, as docs/operating/deploying/README.md asks for ("There's a
supervisor process to restart a replica process after a crash").

    python3 test_bugCR-D-58_mixed_format_release.py [--cache DIR] [--data DIR] [--logs DIR]
        [--trials N] [--only a,b] [--commit-binary PATH] [--production] [--startup SECONDS]

All scenarios run at the same time and take about a minute together:

    odd_primary             formatted by 0.18.1, 0.18.2, 0.18.1; every machine keeps its own binary
    three_releases          formatted by 0.18.0, 0.18.1, 0.18.2; every machine keeps its own binary
    odd_backup              formatted by 0.18.1, 0.18.1, 0.18.2; every machine keeps its own binary
    auto_upgrade            formatted by 0.18.2, 0.18.1, 0.18.2; every machine runs 0.18.2
    commit_odd_primary      formatted and run by 0.18.2, --commit-binary, 0.18.2
    commit_majority         formatted and run by --commit-binary, 0.18.2, --commit-binary
    control_mixed_binaries  all formatted by 0.18.1; the binaries are 0.18.1, 0.18.2, 0.18.1
    control_upgrade         all formatted by 0.18.1; every machine runs 0.18.2

--commit-binary is a release build of the commit under test. --production leaves out
`--development`, so that replicas use Direct I/O and the default sizes; pass --data on a real disk
and expect several minutes on a slow one.
Exit status 0: every mixed-format cluster failed as described and every control stayed healthy.
"""

import argparse
import collections
import ctypes
import hashlib
import os
import platform
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile

RELEASES = {  # sha256 of tigerbeetle-x86_64-linux.zip, as published by the GitHub releases API
    "0.18.0": "cef82bad3ddedaddb69f9f09f6fdde317c81702a8d4d40647557982bf37577bd",
    "0.18.1": "9e8f2cd6e0e4b80a846caf73ec3e881cc3dae92f1196e136caab358124d29a49",
    "0.18.2": "96b2ae5a306d6df8972b8c28b701d5384573c049c30d2e6d77641b8e33634aca",
}
# Not newer than any replica, as the docs require. The wheel imports typing_extensions on older
# Python versions, but does not declare it.
CLIENT = ["tigerbeetle==0.18.0", "typing_extensions"]
URL = "https://github.com/tigerbeetle/tigerbeetle/releases/download/{}/tigerbeetle-x86_64-linux.zip"
LIBC = ctypes.CDLL("libc.so.6")


def client_worker(site, cluster, addresses, first, count):
    """The application: one transfer per request, one request at a time, no timeout of its own."""
    sys.path.insert(0, site)
    import tigerbeetle as tb

    client = tb.ClientSync(cluster_id=int(cluster), replica_addresses=addresses)
    if int(first) == 1:
        client.create_accounts([tb.Account(id=i, ledger=700, code=10) for i in (1, 2)])
    for n in range(int(first), int(first) + int(count)):
        results = client.create_transfers([tb.Transfer(
            id=n, debit_account_id=1, credit_account_id=2, amount=1, ledger=700, code=10)])
        assert len(results) == 1 and results[0].status == tb.CreateTransferStatus.CREATED, results
        print("acked", n, flush=True)
    print("balance", client.lookup_accounts([1])[0].debits_posted, flush=True)


def die_with_parent():
    LIBC.prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG: never leave a replica behind


def fetch(cache, version):
    directory = os.path.join(cache, version)
    archive = os.path.join(directory, "tigerbeetle-x86_64-linux.zip")
    os.makedirs(directory, exist_ok=True)
    if not os.path.exists(archive):
        with urllib.request.urlopen(URL.format(version), timeout=60) as r, open(archive, "wb") as f:
            shutil.copyfileobj(r, f)
    with open(archive, "rb") as f:
        assert hashlib.sha256(f.read()).hexdigest() == RELEASES[version], f"{archive}: bad digest"
    binary = os.path.join(directory, "tigerbeetle")
    if not os.path.exists(binary):
        with zipfile.ZipFile(archive) as z:
            z.extract("tigerbeetle", directory)
        os.chmod(binary, 0o755)
    return binary


def fetch_client(cache):
    site = os.path.join(cache, "client")
    if not os.path.isdir(os.path.join(site, "tigerbeetle")):
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--only-binary", ":all:",
                        "--target", site, *CLIENT], check=True, stdin=subprocess.DEVNULL)
    return site


class Replica:
    def __init__(self, cluster, index, binary):
        self.cluster, self.index, self.binary = cluster, index, binary
        self.path = os.path.join(cluster.data, f"0_{index}.tigerbeetle")
        self.log = os.path.join(cluster.logs, f"replica{index}.log")
        self.exits = []
        self.process = None
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self.supervise, daemon=True)

    def supervise(self):
        while True:
            with open(self.log, "ab") as log:
                with self.lock:
                    if self.stopping.is_set():
                        return
                    log.write(f"=== start {self.binary}\n".encode())
                    log.flush()
                    self.process = subprocess.Popen(
                        [self.binary, "start", *self.cluster.flags,
                         "--addresses=" + self.cluster.addresses, self.path],
                        stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                        preexec_fn=die_with_parent)
                code = self.process.wait()
            if self.stopping.is_set():
                return
            self.exits.append((self.cluster.elapsed(), code))
            self.stopping.wait(0.5)

    def stop(self):
        with self.lock:
            self.stopping.set()
            if self.process and self.process.poll() is None:
                self.process.kill()
        if self.thread.is_alive():
            self.thread.join()

    def text(self):
        with open(self.log, errors="replace") as f:
            return f.read()

    def panics(self):
        return dict(collections.Counter(re.findall(r"^thread \d+ panic: (.*)$", self.text(), re.M)))

    def diverged(self):
        """The (op, line) of every checkpoint divergence that this replica reported."""
        return [(int(m.group(2)), m.group(1)) for m in re.finditer(
            r"(on_prepare: checkpoint diverged \(op=(\d+) .*\))", self.text())]

    def superblock(self, binary):
        out = subprocess.run([binary, "inspect", "superblock", self.path], capture_output=True,
                             text=True, timeout=30, stdin=subprocess.DEVNULL).stdout
        op = re.search(r"checkpoint\.header=Prepare\{.*?\.op=(\d+)", out)
        return dict(format=re.search(r" release_format=(\S+)", out).group(1),
                    release=re.search(r" vsr_state\.checkpoint\.release=(\S+)", out).group(1),
                    checkpoint_op=int(op.group(1)))


class Cluster:
    def __init__(self, options, name, formats, binaries):
        self.options, self.name = options, name
        self.id = random.getrandbits(127) | 1
        self.data = os.path.join(options.data, name)
        self.logs = os.path.join(options.logs, name)
        for directory in (self.data, self.logs):
            shutil.rmtree(directory, ignore_errors=True)
            os.makedirs(directory)
        self.flags = [] if options.production else ["--development"]
        sockets = [socket.create_server(("127.0.0.1", 0)) for _ in formats]
        self.addresses = ",".join(f"127.0.0.1:{s.getsockname()[1]}" for s in sockets)
        for s in sockets:
            s.close()
        self.replicas = [Replica(self, i, b) for i, b in enumerate(binaries)]
        self.next_transfer = 1
        processes = [subprocess.Popen(
            [b, "format", f"--cluster={self.id}", f"--replica={i}",
             f"--replica-count={len(formats)}", *self.flags, r.path],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, preexec_fn=die_with_parent,
            stderr=open(r.log + ".format", "w")) for i, (b, r) in
            enumerate(zip(formats, self.replicas))]
        for p in processes:
            assert p.wait(120) == 0, f"{name}: format failed"
        self.started = time.time()
        for r in self.replicas:
            r.thread.start()

    def elapsed(self):
        return round(time.time() - self.started, 1)

    def client(self, count, patience):
        """Send transfers. Stop waiting once no reply arrives for `patience` seconds.

        The first reply of a cluster may take longer: replicas read their whole log at startup.
        `gap` is the longest time between two replies, `gap_after` the replies received before it.
        """
        result = dict(acked=0, balance=None, silent=0.0, gap=0.0, gap_after=0)
        errors = open(os.path.join(self.logs, "client.log"), "a")
        process = subprocess.Popen(
            [sys.executable, "-I", os.path.abspath(__file__), "--client-worker",
             self.options.client, str(self.id), self.addresses, str(self.next_transfer),
             str(count)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors,
            text=True, preexec_fn=die_with_parent)
        last = [time.time()]

        def read():
            for line in process.stdout:
                before, last[0] = last[0], time.time()
                word, value = line.split()
                if word == "acked":
                    if result["acked"] and last[0] - before > result["gap"]:
                        result["gap"], result["gap_after"] = last[0] - before, result["acked"]
                    result["acked"] += 1
                    self.next_transfer = int(value) + 1
                else:
                    result["balance"] = int(value)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        while process.poll() is None and time.time() - last[0] < (
                patience if self.next_transfer > 1 else max(patience, self.options.startup)):
            time.sleep(0.05)
        result["finished"] = process.poll() == 0
        result["no_reply"] = process.poll() is None
        if result["no_reply"]:
            result["silent"] = round(time.time() - last[0], 1)
            process.kill()
        process.wait()
        reader.join()
        return result

    def exits(self):
        return [len(r.exits) for r in self.replicas]

    def close(self):
        for r in self.replicas:
            r.stopping.set()
        for r in self.replicas:
            r.stop()
        shutil.rmtree(self.data, ignore_errors=True)


def first_divergence(replica):
    found = replica.diverged()
    return found[0] if found else (None, None)


def warned_before(replica):
    """Warnings or errors about releases, checkpoints or formats before the first divergence."""
    text = replica.text().split("checkpoint diverged")[0]
    lines = [x for x in text.splitlines()[:-1] if re.search(r"Z (warning|error)\(", x)]
    return [x for x in lines if re.search(r"release|checkpoint|format|version", x)]


def odd_primary(c, say):
    first = c.client(1500, patience=45)
    if first["no_reply"]:
        first["gap"], first["gap_after"] = first["silent"], first["acked"]
    say(f"client: {first['gap_after']} transfers acknowledged, then no reply for "
        f"{first['gap']:.1f} s" + (" (gave up)" if first["no_reply"] else
                                   ", then the rest acknowledged by a new primary"))
    ok = 900 <= first["gap_after"] < 960 and first["gap"] > 3
    for i in (0, 2):
        op, line = first_divergence(c.replicas[i])
        say(f"replica {i}: exited {len(c.replicas[i].exits)} times, {c.replicas[i].panics()}")
        say(f"           {line}")
        say(f"           earlier warnings about releases or checkpoints: "
            f"{len(warned_before(c.replicas[i]))}")
        ok = ok and op == 960 and {x for _, x in c.replicas[i].exits} == {-signal.SIGABRT}
    say(f"replica 1: exited {len(c.replicas[1].exits)} times, {c.replicas[1].panics()}")
    c.replicas[1].stop()
    second = c.client(200, patience=60)
    say(f"operator stops replica 1: {second['acked']} more transfers acknowledged, "
        f"balance {second['balance']}")
    return ok and second["finished"] and second["balance"] == first["acked"] + second["acked"]


def three_releases(c, say):
    first = c.client(1500, patience=20)
    say(f"client: {first['acked']} transfers acknowledged, then no reply for {first['silent']} s")
    second = c.client(1, patience=15)
    say(f"new client: {second['acked']} transfers acknowledged, no reply for {second['silent']} s")
    for r in c.replicas:
        say(f"replica {r.index}: exited {len(r.exits)} times, {r.panics()}")
        say(f"           {first_divergence(r)[1]}")
    return (first["no_reply"] and second["no_reply"] and
            sum(bool(r.diverged()) for r in c.replicas) >= 2)


def odd_backup(c, say):
    first = c.client(4000, patience=20)
    say(f"client: {first['acked']} transfers acknowledged, balance {first['balance']}")
    before = c.exits()
    time.sleep(14)
    after = c.exits()
    second = c.client(200, patience=20)
    odd = c.replicas[2]
    say(f"replica 2: {first_divergence(odd)[1]}")
    say(f"replica 2: exited {len(odd.exits)} times, {after[2] - before[2]} of them after the "
        f"cluster had passed op 3839; {odd.panics()}")
    c.replicas[2].stop()
    s = [r.superblock(c.options.newest) for r in c.replicas]
    say(f"replica 2 superblock: {s[2]}")
    return (first["finished"] and second["finished"] and first_divergence(odd)[0] == 960 and
            after[2] - before[2] >= 2 and before[:2] == [0, 0])


def auto_upgrade(c, say):
    first = c.client(50, patience=20)
    say(f"client: {first['acked']} transfers acknowledged, balance {first['balance']}")
    deadline = time.time() + 15
    while time.time() < deadline and not (c.replicas[0].exits and c.replicas[2].exits):
        time.sleep(0.1)
    second = c.client(1, patience=12)
    say(f"after the automatic upgrade starts: {second['acked']} acknowledged, "
        f"no reply for {second['silent']} s")
    c.replicas[1].stop()
    before = c.exits()
    third = c.client(1, patience=25)
    say(f"operator stops replica 1: {third['acked']} acknowledged, "
        f"no reply for {third['silent']} s")
    after = c.exits()
    for i in (0, 2):
        r = c.replicas[i]
        say(f"replica {i}: exited {len(r.exits)} times, first after {r.exits[0][0]} s, "
            f"{after[i] - before[i]} times without replica 1; {r.panics()}")
    return (first["finished"] and second["no_reply"] and third["no_reply"] and
            any(after[i] > before[i] for i in (0, 2)) and
            all("attempt to use null value" in c.replicas[i].panics() for i in (0, 2)))


def control(c, say, settle=0):
    time.sleep(settle)
    first = c.client(2500, patience=20)
    exits = c.exits()
    for r in c.replicas:
        r.stop()
    s = [r.superblock(c.options.newest) for r in c.replicas]
    say(f"client: {first['acked']} transfers acknowledged, balance {first['balance']}; "
        f"exits {exits}")
    say(f"superblocks: {s}")
    return (first["finished"] and first["balance"] == 2500 and exits == [0, 0, 0] and
            all(x["checkpoint_op"] >= 1919 for x in s))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache", default=os.path.join(tempfile.gettempdir(), "tb-mixed-format"))
    parser.add_argument("--data", default="/dev/shm" if os.path.isdir("/dev/shm") else None)
    parser.add_argument("--logs")
    parser.add_argument("--trials", type=int, default=3, help="trials of odd_primary")
    parser.add_argument("--only")
    parser.add_argument("--production", action="store_true")
    parser.add_argument("--commit-binary")
    parser.add_argument("--startup", type=float, default=60, help="seconds until the first reply")
    options = parser.parse_args()
    if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        sys.exit("this test uses the official x86_64 Linux binaries")
    options.data = tempfile.mkdtemp(prefix="tb-mixed-format-", dir=options.data)
    options.logs = os.path.abspath(options.logs) if options.logs else tempfile.mkdtemp()
    options.cache = os.path.abspath(options.cache)
    a, b, c = (fetch(options.cache, v) for v in RELEASES)
    options.client = fetch_client(options.cache)
    head = options.commit_binary and os.path.abspath(options.commit_binary)
    options.newest = head or c

    runs = {f"odd_primary_{i + 1}": (odd_primary, [b, c, b], [b, c, b])
            for i in range(options.trials)}
    runs["three_releases"] = (three_releases, [a, b, c], [a, b, c])
    runs["odd_backup"] = (odd_backup, [b, b, c], [b, b, c])
    runs["auto_upgrade"] = (auto_upgrade, [c, b, c], [c, c, c])
    if head:
        runs["commit_odd_primary"] = (odd_primary, [c, head, c], [c, head, c])
        runs["commit_majority"] = (odd_primary, [head, c, head], [head, c, head])
    runs["control_mixed_binaries"] = (control, [b, b, b], [b, c, b])
    runs["control_upgrade"] = (lambda *x: control(*x, settle=12), [b, b, b], [c, c, c])
    if options.only:
        keep = tuple(options.only.split(","))
        runs = {k: v for k, v in runs.items() if k.startswith(keep)}

    def version(path):
        out = subprocess.run([path, "version"], capture_output=True, text=True).stdout
        return out.split()[-1]

    def terminated(*_):
        shutil.rmtree(options.data, ignore_errors=True)
        os._exit(143)  # replicas and clients follow: see die_with_parent()

    signal.signal(signal.SIGTERM, terminated)
    versions = {p: version(p) for p in {a, b, c, options.newest}}
    output, verdicts = {}, {}

    def run(name):
        scenario, formats, binaries = runs[name]
        lines = output[name] = []
        cluster = None
        try:
            cluster = Cluster(options, name, formats, binaries)
            verdicts[name] = bool(scenario(cluster, lines.append))
        except Exception as e:  # noqa: BLE001
            lines.append(f"harness error: {e!r}")
            verdicts[name] = False
        finally:
            if cluster:
                cluster.close()

    threads = [threading.Thread(target=run, args=(name,)) for name in runs]
    began = time.time()
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        shutil.rmtree(options.data, ignore_errors=True)

    for name, (_, formats, binaries) in runs.items():
        print(f"== {name}")
        print("   formatted by " + ", ".join(versions[x] for x in formats) +
              "; running " + ", ".join(versions[x] for x in binaries))
        for line in output[name]:
            print("   " + line)
        is_control = name.startswith("control")
        print("   => " + (("healthy" if verdicts[name] else "NOT HEALTHY") if is_control else
                          ("REPRODUCED" if verdicts[name] else "not reproduced")))
    mixed = [n for n in runs if not n.startswith("control")]
    controls = [n for n in runs if n.startswith("control")]
    resumed = [n for n in mixed if "by a new primary" in " ".join(output[n])]
    print(f"\nmixed-format clusters that failed as described: "
          f"{sum(verdicts[n] for n in mixed)}/{len(mixed)}")
    print(f"of these, clusters that served clients again without an operator: {len(resumed)}")
    print(f"control clusters that stayed healthy: "
          f"{sum(verdicts[n] for n in controls)}/{len(controls)}")
    print(f"flags: {'production defaults' if options.production else '--development'}; "
          f"{time.time() - began:.0f} s; replica logs: {options.logs}")
    sys.exit(0 if all(verdicts.values()) else 1)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--client-worker"]:
        client_worker(*sys.argv[2:])
    else:
        main()
