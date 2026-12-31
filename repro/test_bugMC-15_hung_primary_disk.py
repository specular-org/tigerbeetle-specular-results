#!/usr/bin/env python3
"""A primary whose disk stops answering keeps its role, and the cluster answers nobody.

Black-box: three unmodified `tigerbeetle start` processes, and the stock `tigerbeetle repl` as the
client. The data file of each replica lies on hangfs (test_bugMC-15_hangfs.c), a passthrough file
system that can stop completing reads and writes without returning an error, like a stuck device.
No root is needed: Linux with /dev/fuse and fusermount3, gcc, and about 2.4 GiB of RAM per replica.

Every trial has its own cluster, and all trials run at the same time:
  primary-hangs     the disk of the primary stops answering; after the window the primary is killed
  primary-recovers  the same, but after the window the disk answers again
  backup-hangs      control: the disk of a backup stops answering
  primary-errors    control: the disk of the primary fails with EIO instead of hanging
Only with --only:
  primary-slow      every I/O of the primary takes 4 seconds
  backup-slow       every I/O of a backup takes 4 seconds

usage: test_bugMC-15_hung_primary_disk.py [--tigerbeetle PATH] [--window SECONDS] [--trials N]
                                          [--only SCENARIO[,SCENARIO]] [--client-every SECONDS]
                                          [--logs DIR]

Exit status: 0 if the bug shows in every trial of the primary-hangs and primary-recovers scenarios and
the controls keep serving, 1 otherwise.
"""
import argparse
import collections
import concurrent.futures
import datetime
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
FAULT = {"primary-hangs": "hang", "primary-recovers": "hang", "backup-hangs": "hang",
         "primary-errors": "error", "primary-slow": "delay 4000", "backup-slow": "delay 4000"}


def stamp(moment):
    """A moment in the format of the logs, whose order is that of the strings."""
    return f"{datetime.datetime.fromtimestamp(moment, datetime.timezone.utc):%Y-%m-%d %H:%M:%S.%f}"[:-3]


def moment(line):
    return datetime.datetime.strptime(line[:23] + "+0000", "%Y-%m-%d %H:%M:%S.%f%z").timestamp()


class HangFS:
    def __init__(self, binary, backing, mount):
        os.makedirs(mount)
        self.mount = mount
        self.process = subprocess.Popen([binary, backing, mount], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, text=True)
        if self.process.stdout.readline().strip() != "mounted":
            raise RuntimeError("hangfs did not mount")

    def command(self, line):
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()
        return self.process.stdout.readline().strip()

    def close(self):
        self.process.stdin.close()
        self.process.wait()
        subprocess.run(["fusermount3", "-u", "-z", self.mount], stderr=subprocess.DEVNULL)


class Client:
    """A new client session that makes one transfer. The client itself retries until it is answered."""

    def __init__(self, cluster, transfer):
        self.started, self.answered = time.time(), None
        self.process = subprocess.Popen(cluster.repl(
            f"create_transfers id={transfer} debit_account_id=1 credit_account_id=2 amount=1 "
            "ledger=1 code=1"), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.thread = threading.Thread(target=self.run)
        self.thread.start()

    def run(self):
        output = self.process.communicate()[0]
        if self.process.returncode == 0 and b"CreateTransferStatus.created" in output:
            self.answered = time.time()


class Cluster:
    def __init__(self, options, template, data, logs):
        self.binary, self.logs = options.tigerbeetle, logs
        sockets = [socket.socket() for _ in range(3)]
        for s in sockets:
            s.bind(("127.0.0.1", 0))
        self.addresses = ",".join(str(s.getsockname()[1]) for s in sockets)
        for s in sockets:
            s.close()
        os.makedirs(logs, exist_ok=True)
        self.disks, self.replicas = [], []
        for i in range(3):
            os.makedirs(f"{data}/disk{i}")
            subprocess.run(["cp", "--sparse=always", f"{template}/{i}", f"{data}/disk{i}/data"],
                           check=True)
            self.disks.append(HangFS(options.hangfs, f"{data}/disk{i}", f"{data}/mount{i}"))
        for i in range(3):
            with open(f"{logs}/replica{i}.log", "wb") as log:
                self.replicas.append(subprocess.Popen(
                    [self.binary, "start", f"--addresses={self.addresses}", "--cache-grid=256MiB",
                     "--experimental", "--log-debug", f"{data}/mount{i}/data"],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=log))

    def repl(self, command):
        return [self.binary, "repl", "--cluster=0", f"--addresses={self.addresses}",
                f"--command={command};"]

    def query(self, command, timeout):
        return subprocess.run(self.repl(command), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=timeout).stdout.decode()

    def log(self, replica, begin="", end="~"):
        """The lines that this replica logged from one stamp until just before the other."""
        with open(f"{self.logs}/replica{replica}.log", errors="replace") as file:
            return [line.rstrip("\n") for line in file if begin <= line[:23] < end]

    def primary(self):
        """(view, replica) of the newest view that has started."""
        started = re.compile(r"transition_to_normal_from_\w+: view=(?:\d+\.\.)?(\d+) primary")
        return max([(0, 0)] + [(int(match[1]), i) for i in range(3) for line in self.log(i)
                               if (match := started.search(line))])

    def close(self):
        for disk in self.disks:
            disk.command("release")  # A process cannot exit while its I/O is stuck.
        for replica in self.replicas:
            replica.kill()
        for replica in self.replicas:
            replica.wait()
        for disk in self.disks:
            disk.close()


def evidence(cluster, view, primary, begin, end):
    """What the logs of the replicas say about the window, during which the fault is active."""
    logs = [cluster.log(i, end=end) for i in range(3)]
    window = [[line for line in log if line >= begin] for log in logs]
    op_of, quorum, executed, stage_line = {}, [], set(), ""
    abdicate_started, abdicate_ran, timers = None, [], collections.Counter()
    for line in logs[primary]:
        if match := re.search(r"primary_pipeline_prepare: prepare checksum=(\w+) op=(\d+)", line):
            op_of[match[1]] = int(match[2])
        elif match := re.search(r"on_prepare_ok: quorum received, prepare_checksum=(\w+)", line):
            quorum.append(op_of.get(match[1]))
        elif match := re.search(r"execute_op: executing .* op=(\d+) ", line):
            executed.add(int(match[1]))
    for line in window[primary]:
        if "commit_pipeline: already committing" in line:
            stage_line = line
        elif match := re.search(r": (\w+) (started|stopped|fired)$", line):
            timers[match[1]] += match[2] == "fired"
            if match[1] == "primary_abdicate_timeout" and match[2] == "started":
                abdicate_started = moment(line)
            elif match[1] == "primary_abdicate_timeout" and abdicate_started:
                abdicate_ran.append(moment(line) - abdicate_started)
                abdicate_started = None
    waiting = sorted(op for op in quorum if op and op not in executed)
    backups = [i for i in range(3) if i != primary]
    acked = [{int(match[1]) for line in window[i]
              if (match := re.search(r"send_prepare_ok: op=(\d+) ", line))} for i in backups]
    everyone = window[0] + window[1] + window[2]
    return dict(
        waiting=waiting, held=[len(acks.intersection(waiting)) for acks in acked],
        stage=(re.findall(r"already committing \((.*?);", stage_line) or [None])[0],
        stage_line=stage_line, timers=timers,
        abdicate_ran=abdicate_ran, abdicate_ticking=abdicate_started is not None,
        abdicated=sum("on_primary_abdicate_timeout" in line for line in everyone),
        view_changes=sum("transition_to_view_change_status" in line for line in everyone),
        heartbeats=[sum(f"view={view} status=normal Commit{{" in line for line in window[i])
                    for i in backups])


def trial(options, template, scenario, number):
    name = f"{scenario}-{number}"
    data = f"{options.data}/{name}"
    os.makedirs(data)
    report = [f"== {name}"]
    cluster = Cluster(options, template, data, f"{options.logs}/{name}")
    clients, answered = [], lambda: sum(c.answered is not None for c in clients)
    try:
        # A healthy cluster serves.
        output = cluster.query("create_accounts id=1 code=1 ledger=1, id=2 code=1 ledger=1", 60)
        assert output.count("CreateAccountStatus.created") == 2, output
        for transfer in range(1, 4):
            clients.append(Client(cluster, transfer))
        for client in clients:
            client.thread.join(20)
        assert answered() == 3, "the healthy cluster does not serve"
        before = max(c.answered - c.started for c in clients)

        # The fault. The network and the processes stay healthy.
        view, primary = cluster.primary()
        faulty = primary if scenario.startswith("primary") else (primary + 1) % 3
        cluster.disks[faulty].command(FAULT[scenario])
        begin, clients = time.time(), []
        report.append(f"view {view}, primary = replica {primary}; 3 of 3 clients answered, "
                      f"slowest {before:.2f} s")
        report.append(f"T = {stamp(begin)}Z: disk of replica {faulty}: {FAULT[scenario]}")
        while (now := time.time()) < begin + options.window:
            if now >= begin + len(clients) * options.client_every:
                clients.append(Client(cluster, 100 + len(clients)))
            time.sleep(0.05)
        end = time.time()

        # What ends the outage.
        done = [c for c in clients if c.answered and c.answered <= end]
        waiting = [c for c in clients if c not in done]
        last = max((c.answered for c in done), default=begin)
        held = cluster.disks[faulty].command("stats")
        alive = cluster.replicas[primary].poll() is None
        if scenario == "primary-hangs":
            cluster.replicas[primary].kill()
            what = f"kill -9 replica {primary}, its disk still hangs"
        elif scenario == "primary-recovers":
            cluster.disks[faulty].command("release")
            what = f"disk of replica {faulty} answers again"
        else:
            what = "nothing changed"
        for client in clients:
            client.thread.join(max(0.0, end + 30 - time.time()))

        found = evidence(cluster, view, primary, stamp(begin), stamp(end))
        report.append(f"T+{end - begin:.0f}s: {len(done)} of {len(clients)} new clients answered, "
                      f"the last one at T+{last - begin:.1f}s" +
                      (f", slowest {max(c.answered - c.started for c in done):.2f} s" if done else ""))
        report.append(f"  hangfs of replica {faulty}: {held}")
        if alive:
            report.append(f"  replica {primary}: prepares with a quorum that it has not executed: "
                          f"{found['waiting']}; commit stage: {found['stage']}")
            if found["waiting"]:
                report.append(f"  the backups hold and have acknowledged {found['held']} of these "
                              f"{len(found['waiting'])} prepares")
            timers = ", ".join(f"{timer} {found['timers'][timer]}" for timer in (
                "ping_timeout", "commit_message_timeout", "prepare_timeout",
                "primary_abdicate_timeout"))
            report.append(f"  replica {primary}: timers that fired: {timers}")
            if found["abdicate_ran"]:
                report.append(f"  replica {primary}: primary_abdicate_timeout (10 s) was started and "
                              f"stopped {len(found['abdicate_ran'])} times, after at most "
                              f"{max(found['abdicate_ran']) * 1000:.0f} ms; ticking at the end: "
                              f"{'yes' if found['abdicate_ticking'] else 'no'}")
        else:
            report.append(f"  replica {primary}: the process has exited "
                          f"(status {cluster.replicas[primary].returncode})")
        report.append(f"  heartbeats of view {view} that the backups got: {found['heartbeats']}; "
                      f"abdications: {found['abdicated']}; view changes: {found['view_changes']}")
        if found["stage_line"]:
            report.append(f"  last such line of replica {primary}: {found['stage_line']}")
        if waiting:
            answers = sorted(c.answered - end for c in waiting if c.answered)
            report.append(f"{what}: {len(answers)} of {len(waiting)} waiting clients answered" +
                          (f", the first one after {answers[0]:.1f} s and the last one after "
                           f"{answers[-1]:.1f} s" if answers else ""))
        report.append(f"now in view {cluster.primary()[0]}")
        if all(c.answered for c in clients):
            debits = re.search(r'"debits_posted": "(\d+)"',
                               cluster.query("lookup_accounts id=1", 30))
            report.append(f"debits_posted={debits and debits[1]} after {3 + len(clients)} transfers")

        silence = end - last  # How long nobody has been answered, at the end of the window.
        stuck = (alive and silence > 0.8 * (end - begin) and len(found["waiting"]) > 0 and
                 found["abdicated"] == 0 and found["view_changes"] == 0 and
                 min(found["heartbeats"]) > (end - begin))
        return scenario, stuck, silence < 2 * options.client_every + 2, "\n".join(report)
    finally:
        for client in clients:
            client.process.kill()
        cluster.close()
        shutil.rmtree(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tigerbeetle", default="./tigerbeetle")
    parser.add_argument("--window", type=float, default=50.0)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--only")
    # A replica remembers at most 64 sessions: keep the number of clients of a trial below that.
    parser.add_argument("--client-every", type=float, default=3.0)
    parser.add_argument("--logs", default="hung_primary_disk_logs")
    options = parser.parse_args()
    options.tigerbeetle = os.path.abspath(options.tigerbeetle)
    options.logs = os.path.abspath(options.logs)
    options.data = tempfile.mkdtemp(prefix="hung_primary_disk.",
                                    dir="/dev/shm" if os.path.isdir("/dev/shm") else None)
    scenarios = [("primary-hangs", n + 1) for n in range(options.trials)] + [
        ("primary-recovers", 1), ("backup-hangs", 1), ("primary-errors", 1)]
    if options.only:
        scenarios = [(name, n + 1) for name in options.only.split(",") for n in range(options.trials)]
    try:
        options.hangfs = f"{options.data}/hangfs"
        subprocess.run(["gcc", "-O2", "-o", options.hangfs, f"{HERE}/test_bugMC-15_hangfs.c"],
                       check=True)
        template = f"{options.data}/template"
        os.makedirs(template)
        for i in range(3):
            subprocess.run([options.tigerbeetle, "format", "--cluster=0", f"--replica={i}",
                            "--replica-count=3", f"{template}/{i}"], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        version = subprocess.run([options.tigerbeetle, "version"], stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL).stdout.decode().strip()
        print(f"{version}, window {options.window:.0f} s\n", flush=True)
        with concurrent.futures.ThreadPoolExecutor(len(scenarios)) as pool:
            results = []
            for future in [pool.submit(trial, options, template, *s) for s in scenarios]:
                results.append(future.result())
                print(results[-1][3] + "\n", flush=True)
    finally:
        shutil.rmtree(options.data, ignore_errors=True)

    primary = [r for r in results if r[0] in ("primary-hangs", "primary-recovers")]
    others = [r for r in results if r not in primary]
    shown = sum(r[1] for r in primary)
    if primary:
        print(f"The primary kept its role and served nobody in {shown} of {len(primary)} trials.")
    for scenario, _, serving, _ in others:
        print(f"{scenario}: {'the cluster kept serving' if serving else 'THE CLUSTER STOPPED SERVING'}")
    return 0 if shown == len(primary) and all(r[2] for r in others) else 1


if __name__ == "__main__":
    sys.exit(main())
