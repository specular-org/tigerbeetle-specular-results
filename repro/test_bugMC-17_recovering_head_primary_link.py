#!/usr/bin/env python3
"""
A replica in status=recovering_head that has lost only its link to the primary never recovers,
and the crash of the primary then stops the cluster, although enough replicas run and are connected.

Real `tigerbeetle` processes, unmodified, driven through the command line only. Every replica has a
network namespace (an IP address) of its own; all faults come from outside of the processes:

  crash    SIGKILL
  network  iptables drops the packets between one backup and the primary, and nothing else
  disk     one 4KiB sector of the data file of a stopped backup is overwritten ("sector" cases)

Each case is an independent cluster. How the backup loses the newest op of its log:

  torn-1..3      it crashes while it writes a 1MiB prepare; nobody touches its data file
  sector-1..3    it restarts with a bad sector in its newest prepare
  sector-4       it restarts with a bad sector in redundant headers of slots that were never used
  six-1          like sector-1 with 6 replicas: the primary and one more backup crash, 4/6 stay up

Then its link to the primary is cut, it restarts, and the primary crashes. The cluster must stop in
these cases. In the others one ingredient is missing, and the cluster must stay available:

  torn-ok, sector-ok, six-ok    the link is not cut
  no-crash                      the primary does not crash; the link heals at the end
  no-fault                      the log of the backup is intact

The ways out that are tried: heal the link, restart the survivors, replace the primary, and at last
restart the crashed primary.

  ./test_bugMC-17_recovering_head_primary_link.py [--tb BINARY] [--window SECONDS] [--logs DIR]
      [--cases torn-1,torn-ok,...] [--replicas N]

Exit status 0: the cluster stopped in every case where it must, and in no other.
Needs Linux with unprivileged user namespaces and iptables. The data files are in /dev/shm.
A replica takes 3.5GiB of memory; at most N of them (default 24: 84GiB) run at a time.
"""
import argparse, calendar, gzip, json, os, re, shutil, subprocess, sys, tempfile, time

SECTOR, PREPARE = 4096, 1 << 20
WAL_HEADERS = 96 * 1024  # `tigerbeetle inspect constants`: superblock 96KiB, wal_headers 256KiB.
WAL_PREPARES = WAL_HEADERS + 256 * 1024

CASES = {
    "torn-1": dict(fault="torn", cut=True, exits=["heal", "restart-primary"]),
    "torn-2": dict(fault="torn", cut=True, exits=["replace-primary"]),
    "torn-3": dict(fault="torn", cut=True, exits=["restart-survivors", "restart-primary"]),
    "torn-ok": dict(fault="torn", cut=False, exits=["replace-primary"]),
    "sector-1": dict(fault="prepare", cut=True, exits=["heal", "restart-primary"]),
    "sector-2": dict(fault="prepare", cut=True, exits=["replace-primary"]),
    "sector-3": dict(fault="prepare", cut=True, exits=["restart-survivors", "restart-primary"]),
    "sector-4": dict(fault="headers", cut=True, exits=["heal", "restart-primary"]),
    "six-1": dict(fault="prepare", cut=True, exits=["heal", "restart-primary"], replicas=6),
    "sector-ok": dict(fault="prepare", cut=False, exits=["replace-primary"]),
    "no-crash": dict(fault="prepare", cut=True, exits=[], crash=False),
    "no-fault": dict(fault=None, cut=True, exits=[]),
    "six-ok": dict(fault="prepare", cut=False, exits=[], replicas=6),
}


def must_stop(spec):
    return bool(spec["fault"] and spec["cut"] and spec.get("crash", True))


def sh(command):
    return subprocess.run(command, shell=True, check=True, text=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout


class Cluster:
    def __init__(self, tb, count):
        self.tb, self.process, self.t0, self.timeline, self.torn = tb, {}, time.time(), [], []
        self.ips = [f"10.0.0.{10 + i}" for i in range(count)]
        self.addresses = ",".join(ip + ":3000" for ip in self.ips)
        sh("mount -t tmpfs none /run && mkdir /run/netns && ip link add br0 type bridge && "
           "ip link set br0 up")
        for name, ip in [(f"r{i}", ip) for i, ip in enumerate(self.ips)] + [
                ("client", "10.0.0.100")]:
            sh(f"ip netns add {name} && ip link add v-{name} type veth peer name eth0 netns {name}"
               f" && ip link set v-{name} master br0 up && ip -n {name} addr add {ip}/24 dev eth0"
               f" && ip -n {name} link set eth0 up && ip -n {name} link set lo up")
        for i in range(count):
            sh(f"{tb} format --cluster=0 --replica={i} --replica-count={count} r{i}.tb")
            self.start(i)

    def note(self, text):
        self.timeline.append(f"{time.time() - self.t0:6.1f}s  {text}")

    def start(self, i):
        self.process[i] = subprocess.Popen(
            ["ip", "netns", "exec", f"r{i}", self.tb, "start", "--experimental", "--log-debug",
             "--cache-grid=128MiB", f"--addresses={self.addresses}", f"r{i}.tb"],
            stdin=subprocess.DEVNULL, stdout=open(f"r{i}.log", "ab"), stderr=subprocess.STDOUT)

    def crash(self, i):
        self.process[i].kill()
        self.process[i].wait()

    def log(self, i, since=0.0, until=float("inf")):
        """The log lines of a replica, with their time."""
        for line in open(f"r{i}.log", errors="replace"):
            stamp = re.match(r"(\d+-\d+-\d+ \d+:\d+:\d+)\.(\d+)Z ", line)
            if stamp:
                at = calendar.timegm(time.strptime(stamp[1], "%Y-%m-%d %H:%M:%S")) + float(
                    "0." + stamp[2])
                if since <= at <= until:
                    yield at, line.rstrip()

    def status(self, i, since=0.0):
        """The last status transition that the replica has logged, and its time."""
        last = (None, None)
        for at, line in self.log(i, since):
            found = re.search(r"transition_to_(normal|view_change|recovering_head)_\w*", line)
            if found:
                last = (found[1], at)
        return last

    def wait_status(self, i, since, wanted, seconds):
        end = time.time() + seconds
        while time.time() < end and self.status(i, since)[0] not in wanted:
            time.sleep(0.05)
        return self.status(i, since)[0]

    def primary(self):
        primaries = [(int(m[1]), i) for i in range(len(self.ips)) for _, line in self.log(i)
                     for m in [re.search(r"transition_to_normal\w*: view=\d+\.\.(\d+) primary",
                                         line)] if m]
        return max(primaries) if primaries else None

    def request(self, command, seconds):
        """One request of a client that can reach all replicas: (answer, seconds)."""
        begin = time.time()
        try:
            run = subprocess.run(
                ["ip", "netns", "exec", "client", self.tb, "repl", "--cluster=0",
                 f"--addresses={self.addresses}", f"--command={command}"], timeout=seconds,
                text=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL)
            return run.stdout, time.time() - begin
        except subprocess.TimeoutExpired:
            return None, time.time() - begin

    def transfer(self, id, seconds, text):
        answer, took = self.request(
            f"create_transfers id={id} debit_account_id=1 credit_account_id=2 amount=1 ledger=1 "
            "code=1;", seconds)
        assert answer is None or "CreateTransferStatus.created" in answer, answer
        result = f"answered in {took:.1f}s" if answer else f"NO ANSWER in {took:.0f}s"
        self.note(f"client: create_transfers id={id} {text}: {result}")
        return answer is not None, took

    def slot(self, i, slot):
        """The prepare in a slot of the write-ahead log ("||": the header and the prepare match)."""
        line = sh(f"{self.tb} inspect wal --slot={slot} r{i}.tb 2>/dev/null").splitlines()[0]
        field = lambda name: re.search(rf"\.{name}=([\w.]+)", line)[1]
        return {"match": line[:2], "op": int(field("op")), "checksum": field("checksum"),
                "operation": field("operation").split(".")[-1]}

    def crash_while_writing(self, i):
        """Crash replica i in the middle of the write of a prepare: (op, number of crashes)."""
        load = subprocess.Popen(
            ["ip", "netns", "exec", "client", self.tb, "benchmark", f"--addresses={self.addresses}",
             "--transfer-count=20000000", "--transfer-batch-delay=20ms"],
            stdin=subprocess.DEVNULL, stdout=open("load.log", "wb"), stderr=subprocess.STDOUT)
        for crashes in range(1, 11):
            # The replica logs the start of a write. The kill comes about 0.1ms later.
            end = time.time() + 20
            with open(f"r{i}.log", "rb") as file:
                file.seek(0, 2)
                write = None
                while not write:
                    assert time.time() < end and load.poll() is None, "no large write"
                    write = re.search(rb"ring=\.prepares offset=(\d+) len=\d{6,} locked",
                                      file.read())
            time.sleep(1e-4)
            self.crash(i)
            op = int(write[1]) // PREPARE
            assert op < 1000, "the log is about to wrap"
            lines = sh(f"{self.tb} inspect wal --slot={op} r{i}.tb 2>/dev/null | "
                       "grep -aE '^(\\||_|X|error)'").splitlines()
            if "error: invalid prepare body!" in lines and self.slot(
                    i, op + 1)["operation"] == "reserved":
                load.kill()
                load.wait()
                for line in lines:  # "|_" is the redundant header, "_|" the prepare.
                    fields = re.findall(r"\.(?:size|op|operation)=[^,} ]+", line)
                    self.torn.append(" ".join([line[:2]] + fields) if fields else line)
                return op, crashes
            restarted = time.time()
            self.start(i)
            assert self.wait_status(i, restarted, ("normal",), 20) == "normal"
            time.sleep(0.5)
        raise AssertionError("no torn write")

    def connections(self, i):
        """The replicas that replica i has an established TCP connection with."""
        peers = sh(f"ip netns exec r{i} ss -tnH state established")
        return [f"R{x}" for x, ip in enumerate(self.ips) if x != i and f" {ip}:" in peers]


def run_case(name, tb, window):
    spec, result = CASES[name], {}
    count = spec.get("replicas", 3)
    c = Cluster(tb, count)
    end = time.time() + 30
    while not c.primary():
        assert time.time() < end, "no primary"
        time.sleep(0.05)
    view, p = c.primary()
    b, h = (p - 1) % count, (p + 1) % count  # The backup that restarts, and the next primary.
    c.note(f"view={view}: R{p} is the primary of {count} replicas")
    answer, _ = c.request("create_accounts id=1 ledger=1 code=1, id=2 ledger=1 code=1;", 20)
    assert answer and answer.count("CreateAccountStatus.created") == 2, answer
    for id in range(1, 4):
        assert c.transfer(id, 20, "(all replicas up)")[0]
    time.sleep(1)  # Let the last op reach all replicas.

    # A backup crashes, and loses the newest op of its log (the head).
    if spec["fault"] == "torn":
        op, crashes = c.crash_while_writing(b)
        c.note(f"the backup R{b} crashes (SIGKILL) while it writes op={op}; crash no. {crashes} "
               "under load, the first that tears a write")
    else:
        c.crash(b)
        op = 0
        while c.slot(b, op + 1)["operation"] != "reserved":
            op += 1
        c.note(f"the backup R{b} crashes (SIGKILL); its newest op is op={op}")
        result["wal_backup"] = c.slot(b, op)
    if spec["fault"] in ("prepare", "headers"):
        offset = dict(prepare=WAL_PREPARES + op * PREPARE,
                      headers=WAL_HEADERS + 20 * SECTOR)[spec["fault"]]
        with open(f"r{b}.tb", "r+b") as file:
            file.seek(offset)
            file.write(os.urandom(SECTOR))
        what = dict(prepare=f"the prepare op={op}", headers="the redundant headers of the unused "
                    "slots 320..335")[spec["fault"]]
        c.note(f"one bad 4KiB sector on the disk of R{b}: {what}")
    if spec["cut"]:
        for x, y in [(b, p), (p, b)]:
            sh(f"ip netns exec r{x} iptables -A INPUT -s {c.ips[y]} -j DROP")
            sh(f"ip netns exec r{x} iptables -A OUTPUT -d {c.ips[y]} -j DROP")
        c.note(f"the network drops all packets between R{b} and the primary R{p}; all other links "
               "are fine")

    restarted = time.time()
    c.start(b)
    c.note(f"R{b} restarts: status=" +
           str(c.wait_status(b, restarted, ("recovering_head", "normal"), 15)))
    time.sleep(5)
    result["before"] = c.status(b, restarted)[0]
    c.note(f"5s later: R{b} status={result['before']}")
    assert c.transfer(10, 20, f"(R{b} is not needed)")[0]

    # The primary crashes (with 6 replicas: one more, too). Enough for a view change stay up.
    down = [] if not spec.get("crash", True) else [p] if count == 3 else [p, (p + 2) % count]
    up = [i for i in range(count) if i not in down]
    for i in down:
        c.crash(i)
    begin = time.time()
    if down:
        c.note(f"the primary R{p} crashes (SIGKILL)" + "".join(f", and R{i}" for i in down[1:]) +
               f": {len(up)}/{count} replicas are up")
        result["answered"], result["seconds"] = c.transfer(11, window, "after the crash")
    else:
        time.sleep(window)
        result["answered"], result["seconds"] = c.transfer(11, 10, f"{window}s later, no crash")
    ended = time.time()
    result["running"] = all(c.process[i].poll() is None for i in up)
    result["status"] = {f"R{i}": c.status(i)[0] for i in up}
    result["connections"] = c.connections(b)
    c.note("status: " + ", ".join(f"{k} {v}" for k, v in result["status"].items()) +
           f"; R{b} has TCP connections with {', '.join(result['connections'])}")

    # Were the timers and the handlers at work up to the end?
    result["activity"] = {}
    for label, replicas, pattern in [
        (f"R{h} misses the heartbeat of the primary", [h], "heartbeat lost"),
        (f"R{h} sends R{b} a vote to leave the view", [h], rf"sending exit_view to replica {b}:"),
        (f"R{b} ignores a vote", [b], r"on_exit_view: ignoring \(status="),
        (f"R{b} asks the primary R{p} for the view", [b], rf"sending get_view to replica {p}:"),
        (f"R{b} asks any other replica", [b], rf"sending get_view to replica [^{p}]:"),
        ("a replica gets a quorum of votes", up, r"on_exit_view: view=\d+ quorum received"),
    ]:
        times = [at - begin for i in replicas for at, line in c.log(i, begin, ended)
                 if re.search(pattern, line)]
        result["activity"][label] = [len(times)] + ([round(min(times), 1), round(max(times), 1)]
                                                    if times else [])
    result["lines"] = [found[-1] for i, pattern in [
        (b, "decision=vsr"), (b, "op_head_certain"), (b, "transition_to_recovering_head"),
        (h, "on_exit_view: .* waiting for quorum"), (b, "on_exit_view: ignoring"),
        (b, "sending get_view"), (h, "on_exit_view: .* quorum received"),
        (b, "transition_to_normal")]
        for found in [[line for _, line in c.log(i, restarted, ended) if re.search(pattern, line)]]
        if found]

    # Is there a way out, for the operator?
    result["exits"], links = {}, (b, p) if spec["cut"] else ()
    if not down:
        healed = time.time()
        for x in links:
            sh(f"ip netns exec r{x} iptables -F")
        works = c.wait_status(b, healed, ("normal",), 10) == "normal"
        result["exits"]["heal"] = works
        c.note(f"the link R{b}-R{p} heals: R{b} status={c.status(b)[0]} " +
               (f"{c.status(b, healed)[1] - healed:.1f}s later" if works else ""))
    for id, way in enumerate(spec["exits"], 20):
        if way == "heal":
            for x in links:
                sh(f"ip netns exec r{x} iptables -F")
            c.note(f"the link R{b}-R{p} heals (R{p} is still down)")
        elif way == "restart-survivors":
            for x in up:
                c.crash(x)
                c.start(x)
            c.note(f"{' and '.join(f'R{x}' for x in up)} are restarted (R{p} is still down)")
        elif way == "replace-primary":
            c.note(f"the machine of R{p} is lost: `tigerbeetle recover --replica={p}` ...")
            begin = time.time()
            code = subprocess.run(
                ["timeout", "20", "ip", "netns", "exec", f"r{p}", tb, "recover", "--cluster=0",
                 f"--addresses={c.addresses}", f"--replica={p}", f"--replica-count={count}",
                 "new.tb"], stdin=subprocess.DEVNULL, stdout=open("recover.log", "wb"),
                stderr=subprocess.STDOUT).returncode
            result["exits"][way] = code == 0
            c.note(f"... exit status {code} after {time.time() - begin:.1f}s"
                   + (" (124 = timed out)" if code == 124 else ""))
            continue
        elif way == "restart-primary":
            c.start(p)
            c.note(f"the crashed R{p} is started again, with its data file")
        result["exits"][way] = c.transfer(id, 10, f"after {way}")[0]
    for process in c.process.values():
        process.kill()
        process.wait()
    result["wal_healthy"] = c.slot(h, op)
    result.update(timeline=c.timeline, torn=c.torn, backup=b, healthy=h, op=op, up=len(up),
                  replicas=count)
    json.dump(result, open("result.json", "w"))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--tb", default="/mnt/run/tigerbeetle/tigerbeetle")
    parser.add_argument("--window", type=int, default=40, help="seconds to wait for a failover")
    parser.add_argument("--logs", help="keep the logs of the replicas in this directory")
    parser.add_argument("--cases", default=",".join(CASES))
    parser.add_argument("--replicas", type=int, default=24, help="how many may run at a time")
    parser.add_argument("--case", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.case:
        return run_case(args.case, args.tb, args.window)

    print(sh(f"{args.tb} version --verbose 2>/dev/null | grep -E '^TigerBeetle|mode=|git_commit'"))
    root, names, runs = tempfile.mkdtemp(prefix="mc17-", dir="/dev/shm"), args.cases.split(","), {}
    try:
        batches = [[]]
        for name in names:
            if sum(CASES[x].get("replicas", 3) for x in batches[-1] + [name]) > args.replicas:
                batches.append([])
            batches[-1].append(name)
        for batch in batches:
            for name in batch:
                os.mkdir(f"{root}/{name}")
                # A user, network and process namespace for each case. Nothing outlives it.
                runs[name] = subprocess.Popen(
                    ["timeout", "-k", "5", str(args.window + 170), "unshare", "-Urnm", "--pid",
                     "--fork", "--kill-child", "--mount-proc", sys.executable,
                     os.path.abspath(__file__), "--case", name, "--tb", os.path.abspath(args.tb),
                     "--window", str(args.window)],
                    cwd=f"{root}/{name}", stdin=subprocess.DEVNULL,
                    stdout=open(f"{root}/{name}/case.log", "wb"), stderr=subprocess.STDOUT)
            for name in batch:
                runs[name].wait()
                for file in os.listdir(f"{root}/{name}"):
                    if file.endswith(".tb"):
                        os.remove(f"{root}/{name}/{file}")
        results = {}
        for name in names:
            try:
                results[name] = r = json.load(open(f"{root}/{name}/result.json"))
            except FileNotFoundError:
                print(f"=== {name}: FAILED TO RUN\n" + open(f"{root}/{name}/case.log").read())
                continue
            print(f"=== {name}")
            print("\n".join(r["timeline"]))
            for label, (times, *span) in r["activity"].items():
                when = f" ({span[0]}s..{span[1]}s)" if span else ""
                print(f"         {label}: {times}x{when}")
            for line in r["torn"]:
                print(f"         op={r['op']} on the disk of R{r['backup']} after its crash: "
                      + line)
            for text, i, key in [("before the disk fault", r["backup"], "wal_backup"),
                                 ("at the end", r["healthy"], "wal_healthy")]:
                if key in r:
                    print(f"         op={r['op']} on the disk of R{i} {text}: {r[key]['match']} "
                          f"checksum={r[key]['checksum']}")
            print("\n".join("         " + line[:200] for line in r["lines"]) + "\n")
        print(f"{'case':<10}{'log fault':<12}{'link':<6}{'R0 before':<17}{'replicas up':<13}"
              f"{'R0 at the end':<17}{'write':<21}ways out")
        for name, r in results.items():
            spec = CASES[name]
            write = ("answered in %.1fs" if r["answered"] else "NO ANSWER in %.0fs") % r["seconds"]
            print(f"{name:<10}{spec['fault'] or 'none':<12}{'cut' if spec['cut'] else 'ok':<6}"
                  f"{r['before']:<17}{'%d/%d' % (r['up'], r['replicas']):<13}"
                  f"{r['status']['R%d' % r['backup']]:<17}"
                  f"{write:<21}"
                  + ", ".join(f"{k}: {'works' if v else 'NO'}" for k, v in r["exits"].items()))
        bugs = [r for name, r in results.items() if must_stop(CASES[name])]
        others = [r for name, r in results.items() if not must_stop(CASES[name])]
        stopped = [r for r in bugs if r["before"] == "recovering_head" and not r["answered"]
                   and r["running"] and len(r["connections"]) == r["up"] - 1]
        available = [r for r in others if r["answered"]]
        print("\ncluster stopped, with enough replicas up and connected: "
              f"{len(stopped)}/{len(bugs)}; other cases that stayed available: "
              f"{len(available)}/{len(others)}")
        if args.logs:
            for name in names:
                os.makedirs(f"{args.logs}/{name}", exist_ok=True)
                for file in os.listdir(f"{root}/{name}"):
                    if file.endswith((".log", ".json")):
                        with open(f"{root}/{name}/{file}", "rb") as source, gzip.open(
                                f"{args.logs}/{name}/{file}.gz", "wb") as target:
                            shutil.copyfileobj(source, target)
        complete = len(results) == len(names)
        return 0 if complete and len(stopped) == len(bugs) and len(available) == len(others) else 1
    finally:
        for run in runs.values():
            if run.poll() is None:
                run.kill()
                run.wait()
        shutil.rmtree(root)


if __name__ == "__main__":
    sys.exit(main())
