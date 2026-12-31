#!/usr/bin/env python3
"""One power loss leaves a three-replica TigerBeetle cluster unable to ever start a view.

Runs the UNMODIFIED `tigerbeetle` binary: `tigerbeetle start` replicas (--replicas=3 or 1), a real
client load (`tigerbeetle benchmark`), and real client requests (`tigerbeetle repl`). The data files
live on `test_bugMC-2_disk.c`, a disk that acknowledges a write only once it is persistent, never
damages an acknowledged write, and can lose power: unfinished writes then stay partially persisted.

One trial:
  1. copy the image of a healthy, idle cluster whose log has already wrapped once (with --first-wrap: of a
     cluster that has just been formatted and served its first few requests);
  2. start the three replicas, prove that they serve a request, and start the client load;
  3. cut the power of all three machines once, at a uniformly random instant of --window;
  4. turn the machines back on. From here on there are no faults at all: every replica runs, every
     link works, every disk works;
  5. ask the cluster to serve one request, and wait for --observe seconds;
  6. optionally restart everything --restarts more times and ask again.

The trial is WEDGED if no request is ever served. The last lines printed say what the disks and
TigerBeetle's own `inspect wal` show for the slots that made each replica give up.

For wedged trials, optional checks follow:
  --recover         what the operator can do about it: `tigerbeetle recover` for a stuck replica;
  --patched=BINARY  start a copy of the very same disks with another binary, e.g. a candidate fix;
  --counterfactual  the cause: put back only the header-ring entries that were replaced by reserved
                    headers (i.e. the previous wrap's headers), touch nothing else, start again.

Exit status: 0 if at least one trial wedged with the signature of this bug, 1 if none did, 2 if
the experiment itself failed.
"""

import argparse
import atexit
import concurrent.futures
import json
import os
import random
import re
import signal
import socket
import subprocess
import sys
import threading
import time

REPLICAS = 3  # Set by --replicas.
SLOTS = 1024
HEADERS_AT = 96 << 10  # Data file layout, see `tigerbeetle inspect constants`.
HEADER_SIZE, HEADER_OP, HEADER_OPERATION = 256, 224, 252
HEADERS_PER_SECTOR = 16
IMAGE_SIZE = 32 << 30  # Sparse, so that the grid never has to extend the file.
HERE = os.path.dirname(os.path.abspath(__file__))

args = None
children = set()
mounts = set()
registry = threading.Lock()


def spawn(command, log, **kwargs):
    """Children die with this script, whatever happens to it."""
    process = subprocess.Popen(
        ["setpriv", "--pdeathsig", "KILL", "--", *command],
        stdout=kwargs.pop("stdout", log),
        stderr=log,
        stdin=kwargs.pop("stdin", subprocess.DEVNULL),
        **kwargs,
    )
    with registry:
        children.add(process)
    return process


def kill(processes, wait=True):
    for process in processes:
        if process.poll() is None:
            process.send_signal(signal.SIGKILL)
    for process in processes if wait else ():
        process.wait()
        with registry:
            children.discard(process)


def unmount(path):
    subprocess.run(["fusermount3", "-u", "-z", path], stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    with registry:
        mounts.discard(path)


@atexit.register
def cleanup():
    kill(list(children), wait=False)
    for path in list(mounts):
        unmount(path)


class Machines:
    """Three machines: a data file on a disk that can lose power, and a tigerbeetle process."""

    def __init__(self, directory, ram, port):
        self.directory, self.ram, self.port = directory, ram, port
        self.addresses = ",".join(f"127.0.0.1:{port + i}" for i in range(REPLICAS))
        self.disk = None
        self.replicas = []

    def path(self, name):
        return os.path.join(self.directory, name)

    def backing(self, i):
        return os.path.join(self.ram, f"{i}.img")

    def power_on(self, name, bandwidth_mib=0, latency_us=0, debug=False, binary=None):
        for i in range(REPLICAS):
            mount = self.path(f"{i}.tigerbeetle")
            open(mount, "a").close()
            with registry:
                mounts.add(mount)
        with open(self.path(f"{name}.disk.err"), "w") as log:
            self.disk = spawn(
                [os.path.join(args.work, "powerdisk"), f"--log={self.path(name)}.disk.jsonl",
                 f"--bandwidth-mib={bandwidth_mib}", f"--latency-us={latency_us}"]
                + [f"{self.path(f'{i}.tigerbeetle')}={self.backing(i)}" for i in range(REPLICAS)],
                log, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        if self.disk.stdout.readline().strip() != "ready":
            raise RuntimeError(f"{self.directory}: the disk did not start")
        for i in range(REPLICAS):
            with open(self.path(f"{name}.replica{i}.log"), "w") as log:
                self.replicas.append(spawn(
                    [binary or args.tigerbeetle, "start", f"--addresses={self.addresses}",
                     "--cache-grid=512MiB", *(["--experimental", "--log-debug"] if debug else []),
                     f"{i}.tigerbeetle"], log, cwd=self.directory))

    def cut_power(self, others=()):
        """No write reaches any disk after this instant; then every process is gone."""
        self.disk.stdin.write("cut\n")
        self.disk.stdin.flush()
        if not self.disk.stdout.readline().startswith("cut"):
            raise RuntimeError("the disk did not confirm the power cut")
        crashed = [i for i, replica in enumerate(self.replicas) if replica.poll() is not None]
        self.power_off(others)
        if crashed:
            raise RuntimeError(f"{self.directory}: replicas {crashed} died before the power cut")

    def power_off(self, others=()):
        # First stop the processes, then disconnect the disk: no replica may live to see an I/O
        # error. They can only be reaped after that, as their last writes are stuck in the disk.
        processes = [*self.replicas, *others]
        self.replicas = []
        kill(processes, wait=False)
        if self.disk:
            try:
                self.disk.stdin.write("quit\n")
                self.disk.stdin.flush()
                self.disk.wait(timeout=20)
            except (BrokenPipeError, subprocess.TimeoutExpired):
                pass
            kill([self.disk])
            self.disk = None
        kill(processes)
        for i in range(REPLICAS):
            unmount(self.path(f"{i}.tigerbeetle"))

    def request(self, name, timeout):
        """One ordinary client write. Returns the seconds it took, or None if never acknowledged."""
        account = random.getrandbits(100) + 1
        started = time.monotonic()
        with open(self.path(f"{name}.client.log"), "w") as log:
            client = spawn([args.tigerbeetle, "repl", "--cluster=0",
                            f"--addresses={self.addresses}",
                            f"--command=create_accounts id={account} code=1 ledger=1;"], log)
            try:
                client.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                pass
            kill([client])
        with open(self.path(f"{name}.client.log")) as log:
            served = "CreateAccountStatus.created" in log.read()
        return time.monotonic() - started if served else None


def build_disk():
    subprocess.run(["gcc", "-O2", "-Wall", "-Wextra", "-pthread", "-o",
                    os.path.join(args.work, "powerdisk"),
                    os.path.join(HERE, "test_bugMC-2_disk.c")], check=True)


def build_image():
    """A healthy cluster, cleanly stopped, that has written every slot of its log once (or, with
    --first-wrap, hardly any)."""
    name = f"image{REPLICAS}" + ("-first-wrap" if args.first_wrap else "")
    directory = os.path.join(args.work, name)
    ram = os.path.join(args.ram, name)
    done = os.path.join(ram, "done")
    if os.path.exists(done):
        return ram
    os.makedirs(directory, exist_ok=True)
    os.makedirs(ram, exist_ok=True)
    machines = Machines(directory, ram, args.port)
    formats = []
    for i in range(REPLICAS):
        if os.path.exists(machines.backing(i)):
            os.unlink(machines.backing(i))
        with open(machines.path(f"format{i}.log"), "w") as log:
            formats.append(spawn([args.tigerbeetle, "format", "--cluster=0", f"--replica={i}",
                                  f"--replica-count={REPLICAS}", f"{i}.img"], log, cwd=ram))
    for process in formats:
        if process.wait(timeout=60) != 0:
            raise RuntimeError("format failed")
    for i in range(REPLICAS):
        os.truncate(machines.backing(i), IMAGE_SIZE)
    machines.power_on("image")
    try:
        if machines.request("image", 30) is None:
            raise RuntimeError("the fresh cluster does not serve requests")
        with open(machines.path("load.log"), "w") as log:
            load = spawn([args.tigerbeetle, "benchmark", f"--addresses={machines.addresses}",
                          "--clients=8", "--account-count=1000", "--transfer-batch-count=16",
                          f"--transfer-count={16 * (1 if args.first_wrap else SLOTS + 80)}",
                          "--query-count=1"], log)
        if load.wait(timeout=90) != 0:
            raise RuntimeError("the load that wraps the log failed")
        time.sleep(3)  # Idle: everything is written.
    finally:
        machines.power_off()
    open(done, "w").close()
    return ram


def read_disk_log(path):
    disks = {i: [] for i in range(REPLICAS)}
    with open(path) as log:
        for line in log:
            event = json.loads(line)
            disks[event["disk"]].append(event)
    return disks


def show_op(op):
    return "reserved" if op == -1 else "invalid" if op == -2 else str(op)


def read_header_ring(path, sector):
    """The ops in one sector of the header ring, in the format of the disk's log."""
    with open(path, "rb") as disk:
        disk.seek(HEADERS_AT + sector * HEADER_SIZE)
        data = disk.read(HEADERS_PER_SECTOR * HEADER_SIZE)
    headers = [data[k:k + HEADER_SIZE] for k in range(0, len(data), HEADER_SIZE)]
    return [int.from_bytes(header[HEADER_OP:HEADER_OP + 8], "little")
            if header[HEADER_OPERATION] else -1 if any(header[:16]) else -2 for header in headers]


def explain_slot(events, slot, image):
    """What the disk saw for a slot whose prepare was torn by the power cut."""
    sector = slot - slot % HEADERS_PER_SECTOR
    index = slot % HEADERS_PER_SECTOR
    torn = next((e for e in events if e["ev"] == "torn" and e.get("zone") == "prepares"
                 and e["slot"] == slot), None)
    if torn is None:
        return None
    begin = next(e for e in reversed(events) if e["ev"] == "begin" and e["zone"] == "prepares"
                 and e["slot"] == slot and e["op"] == torn["op"])
    result = {"slot": slot, "op": torn["op"], "persisted": torn["persisted"],
              "sectors": torn["sectors"], "begin_us": begin["us"], "reset": None,
              "acknowledged_header": False}
    previous = read_header_ring(image, sector)
    for event in events:
        if event["ev"] != "end" or event["zone"] != "headers" or event["slot"] != sector:
            continue
        ops = event["ops"]
        if ops[index] == torn["op"]:
            result["acknowledged_header"] = True
        if ops[index] == -1 and previous[index] != -1:
            result["reset"] = {
                "us": event["us"], "previous": previous[index],
                "written_for": [op for op, old in zip(ops, previous) if op != old and op != -1],
                "sector": sector, "before": previous, "after": ops}
        previous = ops
    result["on_disk"] = previous[index]
    return result


def inspect_slot(machines, i, slot):
    """TigerBeetle's own view of the slot on the powered-off disk."""
    output = subprocess.run([args.tigerbeetle, "inspect", "wal", f"--slot={slot}", f"{i}.img"],
                            cwd=machines.ram, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=30, check=False).stdout
    lines = output.decode(errors="replace").splitlines()
    result = []
    for line in lines:
        match = re.match(
            r"(..)=Prepare\{.*?\.view=(\d+),.*?\.op=(\d+),.*\.operation=(.*?) \}", line)
        if match:
            ring = {"|_": "header ring ", "_|": "prepare ring", "||": "both rings  ",
                    "X_": "header ring (invalid)", "_X": "prepare ring (invalid header)"}
            result.append(f"{ring.get(match[1], match[1])}: op={match[3]} view={match[2]} "
                          f"operation={match[4].replace('vsr.Operation', '')}")
    if lines and "invalid prepare body" in lines[-1]:
        result.append("prepare ring: error: invalid prepare body!")
    return result


ACTIVITY = {
    "exit_view sent": ": sending exit_view to replica",
    "exit_view ignored": "on_exit_view: ignoring (status=.recovering_head)",
    "get_view sent": ": sending get_view to replica",
    "get_view ignored": "on_get_view: ignoring (.recovering_head)",
    "client request ignored": "on_request: ignoring (.recovering_head)",
    "exit_view timer fired": "exit_view_message_timeout fired",
    "ping timer fired": "ping_timeout fired",
    "pong received": "status=recovering_head Pong{",
}


def read_activity(path):
    """Timers and messages while the replica was stuck: count, first and last second."""
    def seconds(line):
        hours, minutes, rest = line[11:23].split(":")
        return int(hours) * 3600 + int(minutes) * 60 + float(rest)

    result, start, end = {}, None, None
    with open(path, errors="replace") as log:
        for line in log:
            if not re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}Z", line):
                continue
            end = seconds(line)
            start = end if start is None else start
            for name, pattern in ACTIVITY.items():
                if pattern in line:
                    count, first, _ = result.get(name, (0, end - start, 0))
                    result[name] = (count + 1, round(first, 1), round(end - start, 1))
    return {"log_s": round(end - start, 1) if start is not None else 0, "events": result}


def read_recovery(path):
    """What the replica said about its own recovery, and its last status."""
    result = {"head": None, "faulty_slot": None, "torn_truncated": [], "slots": {}, "status": "?",
              "error": None}
    with open(path, errors="replace") as log:
        for line in log:
            if match := re.search(r"recovered slot=(\d+) label=(\S+) decision=(\w+) "
                                  r"operation=(\S+) op=(\d+)", line):
                if match[3] not in ("eql", "nil"):
                    result["slots"][int(match[1])] = f"{match[2]}:{match[3]}"
            elif match := re.search(r"torn prepare in slot=(\d+)", line):
                result["torn_truncated"].append(int(match[1]))
            elif match := re.search(r"op_head_certain: faulty.* slot=(?:.*?index = )?(\d+)", line):
                result["faulty_slot"] = int(match[1])
            elif match := re.search(r"head_from_recovering_status:.*op_head=(\d+)", line):
                result["head"] = int(match[1])
            if match := re.search(r"WALCorrupt|WALInvalid|panic: .*", line):
                result["error"] = result["error"] or match[0]
            if match := re.search(r"\((?:replica|clock)\): \d([nvrhNVRH]):", line):
                result["status"] = match[1]
    return result


def wait_for_load(path, deadline):
    while time.monotonic() < deadline:
        with open(path) as log:
            if "tx in" in log.read():
                return
        time.sleep(0.02)
    raise RuntimeError(f"{path}: the load did not start")


def run_trial(number, image):
    rng = random.Random(f"{args.seed}/{number}")
    trial = {"trial": number}
    machines = Machines(os.path.join(args.work, args.name, f"t{number:03}"),
                        os.path.join(args.ram, args.name, f"t{number:03}"),
                        args.port + 10 * (1 + number % 400))
    os.makedirs(machines.directory)
    os.makedirs(machines.ram)
    try:
        for i in range(REPLICAS):
            subprocess.run(["cp", "--sparse=always", os.path.join(image, f"{i}.img"),
                            machines.backing(i)], check=True)

        machines.power_on("before", args.bandwidth_mib, args.latency_us)
        if machines.request("before", 40) is None:
            raise RuntimeError(f"{machines.directory}: the healthy cluster served no request")
        with open(machines.path("load.log"), "w") as log:
            load = spawn([args.tigerbeetle, "benchmark", f"--addresses={machines.addresses}",
                          f"--clients={args.clients}", "--account-count=1000",
                          f"--transfer-batch-count={args.batch}", "--transfer-count=1000000000",
                          "--print-batch-timings"], log)
        wait_for_load(machines.path("load.log"), time.monotonic() + 30)
        trial["cut_after_s"] = round(rng.uniform(*args.window), 4)
        time.sleep(trial["cut_after_s"])
        machines.cut_power([load])

        disks = read_disk_log(machines.path("before.disk.jsonl"))
        trial["torn"] = {i: [explain_slot(disks[i], e["slot"], os.path.join(image, f"{i}.img"))
                             for e in disks[i]
                             if e["ev"] == "torn" and e.get("zone") == "prepares"]
                         for i in range(REPLICAS)}
        trial["inspect"] = {i: {t["slot"]: inspect_slot(machines, i, t["slot"])
                                for t in trial["torn"][i]} for i in range(REPLICAS)}

        trial["served"], trial["observed_s"] = [], []
        for restart in range(1 + args.restarts):
            name = f"after{restart}"
            machines.power_on(name, args.bandwidth_mib, args.latency_us, debug=True)
            started = time.monotonic()
            trial["served"].append(machines.request(name, args.observe))
            if trial["served"][-1] is not None:
                time.sleep(2)  # Idle: the next restart interrupts nothing.
            dead = [i for i, replica in enumerate(machines.replicas) if replica.poll() is not None]
            trial["observed_s"].append(round(time.monotonic() - started, 1))
            machines.power_off()
            recovery = {i: read_recovery(machines.path(f"{name}.replica{i}.log"))
                        for i in range(REPLICAS)}
            if restart == 0:
                trial["recovery"], trial["dead"] = recovery, dead
            trial["status"] = "".join(recovery[i]["status"] for i in range(REPLICAS))
            trial["activity"] = {i: read_activity(machines.path(f"{name}.replica{i}.log"))
                                 for i in range(REPLICAS)}
            if trial["served"][-1] is not None and not args.restart_survivors:
                break
        classify(trial)
        if trial["wedged"] and args.recover:
            trial["recover"] = documented_recovery(machines, trial)
        if trial["wedged"] and args.patched:
            trial["patched"] = start_patched(machines)
        if trial["wedged"] and args.counterfactual:
            trial["counterfactual"] = counterfactual(machines, trial, image)
    finally:
        machines.power_off()
        for i in range(REPLICAS):
            if os.path.exists(machines.backing(i)) and not (args.keep and trial.get("wedged")):
                os.unlink(machines.backing(i))
        with open(machines.path("trial.json"), "w") as log:
            json.dump(trial, log, indent=1)
    return trial


def documented_recovery(machines, trial):
    """docs/operating/recovering.md: replace the data file of a stuck replica."""
    lost = next(i for i in range(REPLICAS) if trial["recovery"][i]["head"] is not None)
    machines.power_on("recover", args.bandwidth_mib, args.latency_us, debug=True)
    kill([machines.replicas[lost]])
    with open(machines.path("recover.log"), "w") as log:
        recover = spawn([args.tigerbeetle, "recover", "--cluster=0",
                         f"--addresses={machines.addresses}", f"--replica={lost}",
                         f"--replica-count={REPLICAS}", "recovered.img"], log, cwd=machines.ram)
        started = time.monotonic()
        try:
            status = recover.wait(timeout=args.observe)
        except subprocess.TimeoutExpired:
            status = None
        seconds = round(time.monotonic() - started, 1)
        kill([recover])
    machines.power_off()
    recovered = os.path.join(machines.ram, "recovered.img")
    if os.path.exists(recovered):
        os.unlink(recovered)
    return {"replica": lost, "exit_status": status, "seconds": seconds}


def start_patched(machines):
    """Start a copy of the same disks with the binary given by --patched."""
    copy = Machines(machines.directory + "-patched", machines.ram + "-patched", machines.port)
    os.makedirs(copy.directory)
    os.makedirs(copy.ram)
    try:
        for i in range(REPLICAS):
            subprocess.run(["cp", "--sparse=always", machines.backing(i), copy.backing(i)],
                           check=True)
        copy.power_on("patched", args.bandwidth_mib, args.latency_us, debug=True,
                      binary=os.path.abspath(args.patched))
        served = copy.request("patched", args.observe)
    finally:
        copy.power_off()
        for i in range(REPLICAS):
            if os.path.exists(copy.backing(i)):
                os.unlink(copy.backing(i))
    recovery = {i: read_recovery(copy.path(f"patched.replica{i}.log")) for i in range(REPLICAS)}
    return {"served": served,
            "truncated": {i: recovery[i]["torn_truncated"] for i in range(REPLICAS)},
            "status": "".join(recovery[i]["status"] for i in range(REPLICAS))}


def counterfactual(machines, trial, image):
    """Undo nothing but the loss of the previous wrap's headers, and start the same disks again."""
    restored = {i: [] for i in range(REPLICAS)}
    for i in range(REPLICAS):
        with open(machines.backing(i), "r+b") as disk, open(
                os.path.join(image, f"{i}.img"), "rb") as before:
            for torn in trial["torn"][i]:
                if torn["on_disk"] != -1:
                    continue
                offset = HEADERS_AT + torn["slot"] * HEADER_SIZE
                before.seek(offset)
                header = before.read(HEADER_SIZE)
                op = int.from_bytes(header[HEADER_OP:HEADER_OP + 8], "little")
                if header[HEADER_OPERATION] == 0 or op != torn["op"] - SLOTS:
                    raise RuntimeError(f"slot {torn['slot']}: no header of the previous wrap")
                disk.seek(offset)
                disk.write(header)
                restored[i].append(f"slot {torn['slot']}: op {op}")
    machines.power_on("counterfactual", args.bandwidth_mib, args.latency_us, debug=True)
    served = machines.request("counterfactual", args.observe)
    machines.power_off()
    recovery = {i: read_recovery(machines.path(f"counterfactual.replica{i}.log"))
                for i in range(REPLICAS)}
    return {"restored": restored, "served": served,
            "truncated": {i: recovery[i]["torn_truncated"] for i in range(REPLICAS)},
            "status": "".join(recovery[i]["status"] for i in range(REPLICAS))}


def classify(trial):
    """`signature`: replicas that gave up because of a slot that
    - lies above their newest intact op, and whose own write the power cut tore,
    - was never acknowledged (its header never reached the header ring),
    - held the header of the previous wrap until the header write of ANOTHER op, issued while this
      op was queued, replaced it by a reserved header. (With --first-wrap: has never held anything
      else than the reserved header written by `tigerbeetle format`.)"""
    trial["wedged"] = all(served is None for served in trial["served"])
    trial["wedged_later"] = trial["served"][0] is not None and trial["served"][-1] is None
    trial["signature"] = []
    for i in range(REPLICAS):
        recovery = trial["recovery"][i]
        if recovery["head"] is None and recovery["error"] != "WALCorrupt":
            continue
        for torn in trial["torn"][i]:
            if recovery["head"] is None:  # One replica: any slot it cannot explain is fatal.
                gave_up = recovery["slots"].get(torn["slot"]) == "@B:vsr"
            else:
                gave_up = torn["slot"] == recovery["faulty_slot"] and torn["op"] > recovery["head"]
            if (gave_up and torn["persisted"] < torn["sectors"] and not torn["acknowledged_header"]
                    and torn["on_disk"] == -1
                    and (torn["reset"] is None and torn["op"] < SLOTS if args.first_wrap else
                         torn["reset"] is not None
                         and torn["reset"]["previous"] == torn["op"] - SLOTS
                         and torn["op"] not in torn["reset"]["written_for"])):
                trial["signature"].append(i)


def is_this_bug(trial):
    """Enough replicas gave up because of it to leave the cluster without a view-change quorum."""
    return trial["wedged"] and len(trial["signature"]) >= REPLICAS // 2 + 1


def summary(trial):
    replicas = []
    for i in range(REPLICAS):
        recovery = trial["recovery"][i]
        torn = ",".join(f"{t['op']}{'r' if t['on_disk'] == -1 else ''}" for t in trial["torn"][i])
        verdict = f"gave up (head {recovery['head']})" if recovery["head"] is not None else (
            recovery["error"] if recovery["error"] else
            f"truncated {len(recovery['torn_truncated'])}" if recovery["torn_truncated"] else "ok")
        replicas.append(f"r{i}: torn [{torn}] {verdict}")
    outcome = "WEDGED" if trial["wedged"] else "served after " + ", then after a restart ".join(
        "NEVER" if s is None else f"{s:.1f}s" for s in trial["served"])
    return (f"trial {trial['trial']:03} cut +{trial['cut_after_s']:.3f}s | " + " | ".join(replicas)
            + f" | status {trial['status']} | {outcome}"
            + (" (this bug)" if is_this_bug(trial) else ""))


def details(trial):
    print(f"\n=== trial {trial['trial']:03}: no request served in "
          f"{' + '.join(str(s) for s in trial['observed_s'])} s of fault-free operation "
          f"({len(trial['served'])} starts); last status of the replicas: {trial['status']} "
          "(h/H = recovering_head)")
    for i in trial["signature"]:
        recovery = trial["recovery"][i]
        torn = next(t for t in trial["torn"][i] if recovery["faulty_slot"] in (t["slot"], None)
                    and (t["reset"] is not None or args.first_wrap))
        reset = torn["reset"]
        window = range(max(0, torn["slot"] % 16 - 4), min(16, torn["slot"] % 16 + 3))
        print(f"replica {i}: " + (f"newest intact op {recovery['head']}, gave up"
                                  if recovery["head"] is not None else recovery["error"])
              + f" because of slot {torn['slot']}, where op {torn['op']} was being written")
        for state in ("before", "after") if reset else ():
            print(f"  header ring {state:>6}: " + ", ".join(
                f"slot {reset['sector'] + k}: {show_op(reset[state][k])}" for k in window))
        print(f"  {torn['begin_us']:>10.1f} us  prepare write of op {torn['op']} issued")
        print(f"  {reset['us']:>10.1f} us  header write for op {reset['written_for']} persisted: "
              f"slot {torn['slot']} goes from op {reset['previous']} to reserved" if reset else
              "              header ring: reserved since `tigerbeetle format`")
        print(f"         0.0 us  power cut: {torn['persisted']} of {torn['sectors']} sectors of "
              f"op {torn['op']} persisted, never acknowledged")
        for line in trial["inspect"][i][torn["slot"]]:
            print(f"  tigerbeetle inspect wal --slot={torn['slot']}: {line}")
    print("during the last start (count, first and last second it was logged):")
    for i in range(REPLICAS):
        activity = trial["activity"][i]
        print(f"  replica {i} ({trial['status'][i]}), {activity['log_s']} s of log: " + "; ".join(
            f"{name} x{count} [{first}..{last}]"
            for name, (count, first, last) in activity["events"].items()))
    if "recover" in trial:
        result = trial["recover"]
        print(f"`tigerbeetle recover --replica={result['replica']}` against the two others: " + (
            f"still waiting after {result['seconds']} s" if result["exit_status"] is None else
            f"exit status {result['exit_status']} after {result['seconds']} s"))
    if "patched" in trial:
        result = trial["patched"]
        print(f"a copy of the same disks, started with {args.patched}: " + (
            f"request served after {result['served']:.1f} s" if result["served"] is not None
            else "request still not served") + f", status {result['status']}, truncated as torn: "
            + "; ".join(f"replica {i}: slots {result['truncated'][i]}" for i in range(REPLICAS)))
    if "counterfactual" in trial:
        result = trial["counterfactual"]
        print("counterfactual, the same disks with the previous wrap's headers put back:")
        for i in range(REPLICAS):
            print(f"  replica {i}: put back [{', '.join(result['restored'][i])}]; "
                  f"truncated as torn: slots {result['truncated'][i]}")
        print(f"  request served after {result['served']:.1f} s, status {result['status']}"
              if result["served"] is not None else "  request still not served")


def main():
    global args, REPLICAS
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tigerbeetle", required=True)
    parser.add_argument("--work", required=True, help="logs and mounts; needs O_DIRECT")
    parser.add_argument("--ram", required=True, help="backing files of the disks")
    parser.add_argument("--name", required=True, help="name of this batch, a new directory")
    parser.add_argument("--trials", type=int, default=8)
    parser.add_argument("--parallel", type=int, default=4)
    parser.add_argument("--replicas", type=int, choices=(1, 3), default=3)
    parser.add_argument("--first-wrap", action="store_true",
                        help="use a new cluster, whose log has not wrapped yet")
    parser.add_argument("--clients", type=int, default=8)
    parser.add_argument("--batch", type=int, default=8189, help="transfers per request")
    parser.add_argument("--bandwidth-mib", type=int, default=500)
    parser.add_argument("--latency-us", type=int, default=100)
    parser.add_argument("--window", type=float, nargs=2, default=(0.0, 3.0),
                        help="the cut is uniform in it, seconds since the first batch")
    parser.add_argument("--observe", type=float, default=30.0)
    parser.add_argument("--restarts", type=int, default=0)
    parser.add_argument("--restart-survivors", action="store_true",
                        help="do the --restarts also when the cluster survived the power cut")
    parser.add_argument("--recover", action="store_true")
    parser.add_argument("--patched", metavar="BINARY")
    parser.add_argument("--counterfactual", action="store_true")
    parser.add_argument("--port", type=int, default=24100)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--keep", action="store_true", help="keep the disks of wedged trials")
    args = parser.parse_args()
    REPLICAS = args.replicas
    args.work, args.ram = os.path.abspath(args.work), os.path.abspath(args.ram)
    args.tigerbeetle = os.path.abspath(args.tigerbeetle)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(2))

    os.makedirs(args.work, exist_ok=True)
    os.makedirs(args.ram, exist_ok=True)
    os.makedirs(os.path.join(args.work, args.name))
    for port in (args.port + 10 * k for k in range(args.trials + 1)):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", port))
    build_disk()
    image = build_image()

    trials, failures = [], 0
    with concurrent.futures.ThreadPoolExecutor(args.parallel) as pool:
        futures = {pool.submit(run_trial, k, image): k for k in range(args.trials)}
        for future in concurrent.futures.as_completed(futures):
            try:
                trials.append(future.result())
                print(summary(trials[-1]), flush=True)
            except Exception as error:  # noqa: BLE001 - a broken trial is reported, not counted.
                failures += 1
                print(f"trial {futures[future]:03} FAILED TO RUN: {error!r}", flush=True)

    trials.sort(key=lambda t: t["trial"])
    wedged = [t for t in trials if t["wedged"]]
    bug = [t for t in wedged if is_this_bug(t)]
    for trial in bug[:2]:
        details(trial)
    replicas = [t["recovery"][i] for t in trials for i in range(REPLICAS)]
    print(f"\n{args.name}: replicas={REPLICAS} clients={args.clients} batch={args.batch} "
          f"disk={args.bandwidth_mib}MiB/s,{args.latency_us}us "
          f"window={args.window[0]}..{args.window[1]}s observe={args.observe:.0f}s: "
          f"{len(trials)} power cuts, {failures} trials failed to run; "
          f"replicas that gave up: "
          f"{sum(r['head'] is not None or r['error'] is not None for r in replicas)}"
          f"/{len(replicas)}; "
          f"clusters wedged: {len(wedged)}/{len(trials)}; "
          f"wedged with the signature of this bug on a majority: {len(bug)}/{len(trials)}")
    if args.restart_survivors:
        print("clusters that survived the power cut and wedged at a later, clean restart: "
              f"{sum(t['wedged_later'] for t in trials)}/{len(trials) - len(wedged)}")
    if any("counterfactual" in t for t in wedged):
        print("wedged clusters that serve requests once the replaced headers are put back: "
              f"{sum(t['counterfactual']['served'] is not None for t in wedged)}/{len(wedged)}")
    if any("patched" in t for t in wedged):
        print("wedged clusters that serve requests once the --patched binary is started: "
              f"{sum(t['patched']['served'] is not None for t in wedged)}/{len(wedged)}")
    if any("recover" in t for t in wedged):
        print("wedged clusters where `tigerbeetle recover` completes: "
              f"{sum(t['recover']['exit_status'] is not None for t in wedged)}/{len(wedged)}")
    with open(os.path.join(args.work, args.name, "results.json"), "w") as log:
        json.dump({"args": vars(args), "failures": failures, "trials": trials}, log, indent=1)
    sys.exit(2 if failures else 0 if bug else 1)


if __name__ == "__main__":
    main()
