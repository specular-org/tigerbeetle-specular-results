#!/usr/bin/env python3
"""A primary with a wrong wall clock moves the time of the whole cluster through a pulse.

Starts real three-replica clusters from an unmodified `tigerbeetle` binary and talks to them only
through `tigerbeetle repl`. The one fault is the wall clock of a single replica, which
test_bugMC-13_wallclock.c shifts from outside the process. The other two replicas always have the
correct time, so a quorum of clocks agrees throughout.

All scenarios run the same steps; they differ only in whose clock is moved, and when:

  bug      primary-steps      the primary's clock steps 2 h ahead while a 1 h hold is open
  bug      ahead-at-start     the clock of the first primary is already ahead when the cluster starts
  control  no-fault           no clock is moved
  control  backup-steps       the clock of a backup steps ahead
  control  primary-no-expiry  the primary's clock steps ahead, but the open hold has no timeout, so no
                              pulse is due and only client requests are stamped

  ./test_bugMC-13_pulse_clock.py --binary ./tigerbeetle --logs ./logs [--trials 10] [--controls 4]

Exit status: 0 if every bug trial shows the bug and every control is clean, otherwise 1. To check a
fix, pass --fixed: then every trial has to be clean.

If the machine stalls for about a second, the cluster elects a new primary, and the wrong clock may end
up on the wrong side. A clean result then proves nothing. Such a trial is reported as SETUP LOST and
fails the run; use a lower --parallel on a busy machine.
"""
import argparse, concurrent.futures, fcntl, json, os, random, re, shutil, signal, socket, struct
import subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
SHORT_TIMEOUT = 1        # Seconds the last hold should stay open.
SHORT_WAIT = 4           # Seconds to wait before checking that the last hold is gone.
TIME_ERROR_MAX = 10      # clock_offset_tolerance_max: the largest error the cluster allows itself.
OPERATIONS = {"140": "lookup_accounts", "146": "create_accounts", "147": "create_transfers"}

SCENARIOS = {            # name: (is bug, whose clock moves, ahead from the start, first hold expires)
    "primary-steps":     (True, "primary", False, True),
    "ahead-at-start":    (True, "primary", True, True),
    "no-fault":          (False, None, False, True),
    "backup-steps":      (False, "backup", False, True),
    "primary-no-expiry": (False, "primary", False, False),
}


def reserve_port():
    """A port that no other cluster of this test uses until the returned lock is closed. It is below
    the range from which the system picks ports for outgoing connections."""
    while True:
        port = random.randrange(10000, 32000)
        lock = open(os.path.join(tempfile.gettempdir(), "pulse-clock-port-%d" % port), "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with socket.socket() as s:
                s.bind(("127.0.0.1", port))
            return port, lock
        except OSError:
            lock.close()


class Cluster:
    def __init__(self, options, name, templates, clocks):
        self.options, self.name = options, name
        self.data = os.path.join(options.data, name)
        self.logs = os.path.join(options.logs, name)
        os.makedirs(self.data)
        os.makedirs(self.logs, exist_ok=True)
        self.ports = [reserve_port() for _ in range(3)]
        self.addresses = ",".join("127.0.0.1:%d" % port for port, _ in self.ports)
        for i in range(3):
            subprocess.run(["cp", "--sparse=always", templates[i], self.path(i)], check=True)
            self.set_clock(i, clocks[i])
        self.start()

    def start(self):
        self.processes = []
        for i in range(3):
            with open(self.log_path(i), "ab") as log:
                self.processes.append(subprocess.Popen(
                    [self.options.shim, self.path(i, "clock"), self.options.binary, "start"] +
                    self.options.start_flags + ["--addresses=" + self.addresses, self.path(i)],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True))

    def path(self, i, suffix="tigerbeetle"):
        return os.path.join(self.data, "0_%d.%s" % (i, suffix))

    def log_path(self, i):
        return os.path.join(self.logs, "replica_%d.log" % i)

    def log(self, i):
        with open(self.log_path(i), errors="replace") as f:
            return f.read()

    def set_clock(self, i, seconds):
        mode = "r+b" if os.path.exists(self.path(i, "clock")) else "wb"
        with open(self.path(i, "clock"), mode) as f:
            f.write(struct.pack("<q", int(seconds * 10**9)))

    def primary(self):
        best = (-1, None)
        for i in range(3):
            if self.processes[i].poll() is None:
                for view in re.findall(r"view=(?:\d+\.\.)?(\d+) primary", self.log(i)):
                    best = max(best, (int(view), i))
        return best[1]

    def request(self, command):
        """One request from a new client. Returns the objects printed by the REPL."""
        run = subprocess.run(
            [self.options.binary, "repl", "--cluster=0", "--addresses=" + self.addresses,
             "--command=" + command.strip()],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
        with open(os.path.join(self.logs, "client.log"), "a") as f:
            f.write("> %s\n%s\n" % (command, run.stdout))
        assert run.returncode == 0 and "{" in run.stdout, "request failed: " + run.stderr[-300:]
        objects, text = [], run.stdout.strip()
        while text:
            value, end = json.JSONDecoder().raw_decode(text)
            objects.append(value)
            text = text[end:].strip()
        return objects

    def transfer(self, fields):
        """Returns (status, how far the assigned timestamp is ahead of the true time)."""
        result = self.request("create_transfers " + fields)[0]
        return (result["status"].split(".")[-1], int(result["timestamp"]) / 1e9 - time.time())

    def pending(self):
        return int(self.request("lookup_accounts id=1")[0]["debits_pending"])

    def crash(self, i):
        self.processes[i].send_signal(signal.SIGKILL)    # The shim takes the replica down with it.
        self.processes[i].wait()

    def wal(self, i, count):
        """The first prepares in the write-ahead log of a stopped replica."""
        entries = []
        for slot in range(1, count + 1):
            out = subprocess.run(
                [self.options.binary, "inspect", "wal", "--slot=%d" % slot, self.path(i)],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30).stdout
            line = re.search(r"^\|\|=Prepare\{.*", out, re.M)
            if not line or ".command=vsr.Command.prepare" not in line[0]:
                break
            get = lambda key: re.search(r"\.%s=([^,} ]+)" % key, line[0])[1]
            if get("operation").endswith(".reserved"):
                break
            operation = get("operation").split(".")[-1]
            operation = OPERATIONS.get(operation.strip("Operation()"), operation)
            entries.append(dict(op=int(get("op")), view=int(get("view")), client=get("client"),
                                operation=operation,
                                timestamp=int(get("timestamp")), checksum=get("checksum")))
        return entries

    def stop(self):
        for i in range(3):
            if i < len(self.processes) and self.processes[i].poll() is None:
                self.crash(i)

    def delete(self):
        self.stop()
        shutil.rmtree(self.data, ignore_errors=True)
        for _, lock in self.ports:
            os.unlink(lock.name)
            lock.close()


def trial(options, templates, scenario, number):
    is_bug, moves, from_start, hold_expires = SCENARIOS[scenario]
    ahead = options.ahead
    # Replica 1 is the first primary of a new cluster, unless it is slow to start.
    clocks = [ahead if from_start and i == 1 else 0 for i in range(3)]
    started = time.time()
    c = Cluster(options, "%s-%02d" % (scenario, number), templates, clocks)
    r = dict(scenario=scenario, trial=number, started=started)
    try:
        c.request("create_accounts id=1 ledger=1 code=1, id=2 ledger=1 code=1")
        first = r["first_primary"] = c.primary()
        assert first == 1 or not from_start, "setup: replica 1 did not become the first primary"
        victim = {"primary": first, "backup": (first + 1) % 3, None: None}[moves]
        accounts = "debit_account_id=1 credit_account_id=2 ledger=1 code=1 "

        # 1. A hold (pending transfer) that should stay open for an hour by default.
        _, r["error_before"] = c.transfer("id=100 amount=100 flags=pending " + accounts +
                                          ("timeout=%d" % options.hold if hold_expires else ""))
        r["pending_before"] = c.pending()

        # 2. One wall clock steps ahead.
        if victim is not None and not from_start:
            c.set_clock(victim, ahead)
        stepped = time.time()
        time.sleep(1)
        r["pending_after"] = c.pending()
        r["pending_after_seconds"] = time.time() - stepped
        r["post"], _ = c.transfer("id=101 pending_id=100 amount=100 flags=post_pending_transfer")
        _, r["error_ahead"] = c.transfer("id=102 amount=1 " + accounts)
        if victim is not None:
            deadline = time.time() + 8
            while time.time() < deadline and "clamping" not in c.log(victim):
                time.sleep(0.2)
            seen = re.search(r"\S+: system time is .* ahead, clamping.*", c.log(victim))
            r["clock_warning"] = seen[0] if seen else None

        # 3. The clock is corrected.
        if victim is not None:
            c.set_clock(victim, 0)
        time.sleep(1)
        _, r["error_corrected"] = c.transfer("id=103 amount=1 " + accounts)

        # 4. The primary crashes, and a replica takes over whose own clock is right.
        assert all(p.poll() is None for p in c.processes), "setup: not all replicas are running"
        old = c.primary()
        c.crash(old)
        _, r["error_failover"] = c.transfer("id=104 amount=1 " + accounts)
        r["second_primary"] = c.primary()
        assert r["second_primary"] not in (None, old), "no fail-over"

        # 5. All replicas restart, with correct clocks.
        c.stop()
        c.start()
        _, r["error_restart"] = c.transfer("id=105 amount=1 " + accounts)

        # 6. A hold that should be gone after one second.
        base = c.pending()
        c.transfer("id=200 amount=7 flags=pending timeout=%d %s" % (SHORT_TIMEOUT, accounts))
        time.sleep(SHORT_WAIT)
        r["short_hold_left"] = c.pending() - base
        r["finished"] = time.time()
        c.stop()

        # 7. Which operation brought the wrong time in? Read it from the logs of all replicas.
        logs = [c.wal(i, 32) for i in range(3)]
        r["wal"] = logs[r["second_primary"]]
        limit = (r["finished"] + TIME_ERROR_MAX) * 1e9
        wrong = [e for e in r["wal"] if e["timestamp"] > limit]
        r["first_wrong"] = wrong[0] if wrong else None
        r["first_wrong_on"] = [i for i in range(3)
                               if wrong and wrong[0]["checksum"] in [e["checksum"] for e in logs[i]]]

        # 8. Was the wrong clock where the scenario needs it? Requests 4 to 6 were sent while it was
        # wrong, and the primary that stamped them follows from their view.
        requests = [e for e in r["wal"] if e["operation"] not in ("register", "pulse")]
        r["stamped_by"] = [e["view"] % 3 for e in requests[3:6]]
        r["setup_held"] = moves is None or \
            all((i == victim) == (moves == "primary") for i in r["stamped_by"])
    except Exception as error:
        r["error"] = "%s: %s" % (type(error).__name__, error)
    finally:
        c.delete()
    if "error" not in r:
        r["expired_early"] = hold_expires and not from_start and \
            r["pending_before"] == 100 and r["pending_after"] == 0
        r["post_refused"] = r["post"] == "pending_transfer_expired"
        r["wrong_time"] = [abs(r[k]) > TIME_ERROR_MAX
                           for k in ("error_ahead", "error_corrected", "error_failover", "error_restart")]
        r["short_hold_stuck"] = r["short_hold_left"] == 7
        by_pulse = r["first_wrong"] is not None and r["first_wrong"]["operation"] == "pulse"
        harm = all(r["wrong_time"]) and r["short_hold_stuck"] and by_pulse
        if scenario == "primary-steps":
            harm = harm and r["expired_early"] and r["post_refused"]
        clean = not (any(r["wrong_time"]) or r["short_hold_stuck"] or r["expired_early"] or
                     r["post_refused"] or r["first_wrong"])
        r["result"] = "BUG" if harm else "UNCLEAR" if not clean else "clean" if r["setup_held"] else \
            "SETUP LOST: replica %d has the wrong clock, but the primaries were %s" % (
                victim, r["stamped_by"])
        r["as_expected"] = r["result"] == ("BUG" if is_bug and not options.fixed else "clean")
    with open(os.path.join(c.logs, "result.json"), "w") as f:
        json.dump(r, f, indent=1)
    return r


def describe(r, options):
    print("\n--- %s, trial %d: first primary is replica %d" % (
        r["scenario"], r["trial"], r["first_primary"]))
    s = lambda x: "%+.1f s" % x
    print("  hold of 100, %s: timestamp off by %s, debits_pending = %d" % (
        "timeout %d s" % options.hold if SCENARIOS[r["scenario"]][3] else "no timeout",
        s(r["error_before"]), r["pending_before"]))
    print("  %.1f s %s: debits_pending = %d; posting the hold -> %s" % (
        r["pending_after_seconds"],
        "after the clock step" if r["scenario"].endswith(("steps", "expiry")) else "later",
        r["pending_after"], r["post"]))
    print("  new transfer, clock wrong:       timestamp off by " + s(r["error_ahead"]))
    print("  new transfer, clock corrected:   timestamp off by " + s(r["error_corrected"]))
    print("  new transfer, replica %d primary: timestamp off by %s" % (
        r["second_primary"], s(r["error_failover"])))
    print("  new transfer, cluster restarted: timestamp off by " + s(r["error_restart"]))
    print("  hold of 7 for %d s: %d still pending after %d s" % (
        SHORT_TIMEOUT, r["short_hold_left"], SHORT_WAIT))
    if r.get("clock_warning"):
        print("  log of the replica with the wrong clock: " + r["clock_warning"])
    if r["first_wrong"]:
        print("  write-ahead log (timestamp relative to the start of the trial):")
        for e in r["wal"][:max(6, r["first_wrong"]["op"] + 2)]:
            print("    op %2d  view %d  %-22s client %-8s  %+10.3f s%s" % (
                e["op"], e["view"], e["operation"], e["client"][:8],
                e["timestamp"] / 1e9 - r["started"],
                "   <-- first wrong timestamp, on replicas %s" % r["first_wrong_on"]
                if e["op"] == r["first_wrong"]["op"] else ""))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", required=True)
    parser.add_argument("--trials", type=int, default=10, help="trials per bug scenario")
    parser.add_argument("--controls", type=int, default=4, help="trials per control")
    parser.add_argument("--only", nargs="*", choices=SCENARIOS, default=list(SCENARIOS))
    parser.add_argument("--ahead", type=int, default=7200, help="size of the clock error in seconds")
    parser.add_argument("--hold", type=int, default=3600, help="timeout of the first hold in seconds")
    parser.add_argument("--parallel", type=int, default=16, help="clusters running at once")
    parser.add_argument("--data", help="directory for data files (default: temporary, in memory)")
    parser.add_argument("--logs", required=True, help="directory for logs and results")
    parser.add_argument("--fixed", action="store_true",
                        help="the binary has a fix: expect the bug scenarios to be clean as well")
    parser.add_argument("--production", action="store_true",
                        help="start replicas without --development (needs O_DIRECT)")
    options = parser.parse_args()
    options.binary = os.path.abspath(options.binary)
    options.logs = os.path.abspath(options.logs)
    scratch = tempfile.mkdtemp(prefix="pulse-clock-", dir="/dev/shm")
    options.data = tempfile.mkdtemp(prefix="pulse-clock-", dir=options.data) if options.data \
        else scratch
    options.start_flags = [] if options.production else ["--development"]
    options.shim = os.path.join(scratch, "wallclock")
    begin = time.time()
    try:
        subprocess.run(["gcc", "-O2", "-o", options.shim,
                        os.path.join(HERE, "test_bugMC-13_wallclock.c")], check=True)
        version = subprocess.run([options.binary, "version"], capture_output=True, text=True).stdout
        print(version.strip())
        templates = [os.path.join(scratch, "template_%d" % i) for i in range(3)]
        for p in [subprocess.Popen(
                [options.binary, "format", "--cluster=0", "--replica=%d" % i, "--replica-count=3",
                 "--development", templates[i]],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                for i in range(3)]:
            assert p.wait(120) == 0, "format failed"
        jobs = [(s, n) for n in range(1, max(options.trials, options.controls) + 1)
                for s in options.only
                if n <= (options.trials if SCENARIOS[s][0] else options.controls)]
        with concurrent.futures.ThreadPoolExecutor(options.parallel) as pool:
            results = list(pool.map(lambda job: trial(options, templates, *job), jobs))
    finally:
        shutil.rmtree(options.data, ignore_errors=True)
        shutil.rmtree(scratch, ignore_errors=True)

    for s in options.only:
        done = [r for r in results if r["scenario"] == s and "error" not in r]
        if done:
            describe(next((r for r in done if r["as_expected"]), done[0]), options)
    row = "%-18s %-8s %7s  %-11s %-8s %-34s %-9s %s"
    print("\n" + row % ("scenario", "kind", "trials", "long hold", "post",
                        "timestamps wrong while clock is", "1 s hold", "wrong time"))
    print(row % ("", "", "", "lost early", "refused", "wrong/corrected/fail-over/restart", "stuck",
                 "from pulse"))
    good = True
    for s in options.only:
        rs = [r for r in results if r["scenario"] == s]
        done = [r for r in rs if "error" not in r]
        n = lambda f: "%d/%d" % (sum(1 for r in done if f(r)), len(rs))
        print(row % (
            s, "bug" if SCENARIOS[s][0] else "control", len(rs),
            "n/a" if SCENARIOS[s][2] or not SCENARIOS[s][3] else n(lambda r: r["expired_early"]),
            n(lambda r: r["post_refused"]),
            " ".join(n(lambda r, k=k: r["wrong_time"][k]) for k in range(4)),
            n(lambda r: r["short_hold_stuck"]),
            n(lambda r: r["first_wrong"] and r["first_wrong"]["operation"] == "pulse")))
        for r in rs:
            if "error" in r or not r["as_expected"]:
                good = False
                print("    trial %d: %s" % (r["trial"], r.get("error") or r["result"]))
    kinds = [SCENARIOS[s][0] for s in options.only]
    shown = "BUG SCENARIOS CLEAN" if options.fixed else "BUG REPRODUCED"
    outcome = ", ".join([shown] * (True in kinds) + ["CONTROLS CLEAN"] * (False in kinds))
    print("\n%s in %.0f s" % (outcome if good else "NOT AS EXPECTED", time.time() - begin))
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
