#!/usr/bin/env python3
"""
A primary without a synchronized clock keeps its role, and serves no client, for as long as pending
transfers keep expiring.

Three real, unmodified `tigerbeetle` processes, and the `tigerbeetle repl` client. Nothing is
injected into the program under test. The faults are faults of the environment:

  --fault clock  The wall clock of one backup (replica 2) steps 60 s ahead, and the network link
                 between the primary (replica 1) and the other backup (replica 0) goes down. The
                 primary only hears one clock besides its own, and the two disagree.
  --fault pongs  The network loses the pong messages to the primary, and nothing else. This is the
                 fault of the existing test "Cluster: network: primary no clock sync".

After 60 s the primary has no synchronized clock, and drops every client request. Replica 2 stays
synchronized, and is next in line. So the primary has to abdicate, which takes about 12 s.

  expiring  a pending transfer that was created before the faults expires every --cadence seconds.
  control   the same faults, the same transfers, the same client. Only the timeouts of the transfers
            differ: they expire in a day.

The client sends its request when the primary lost its clock. We measure when the reply arrives.

    python3 test_bugMC-14_pulse_keeps_primary.py --binary /path/to/tigerbeetle

Exit status 0: every `expiring` trial was without service until its transfers stopped expiring, and
every `control` trial recovered.
"""
import argparse
import os
import random
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

O, P, S = 0, 1, 2  # Other backup, Primary (of view 1), Successor (the primary of view 2).
DAY = 24 * 60 * 60
PONG = 2  # src/vsr.zig, Command
starting = threading.Semaphore(3)  # Clusters that start at the same time: a start is CPU-bound.
NOISE = re.compile(r"TCP (receive|send) buffer|on_connect|reserved for testing")


def free_ports(count, taken=set(), lock=threading.Lock()):
    """Ports below the ephemeral range, so that no other program is given one of them meanwhile."""
    ports = []
    with lock:
        while len(ports) < count:
            port = random.randrange(10_000, 32_000)
            try:
                if port not in taken:
                    socket.create_server(("127.0.0.1", port)).close()
                    taken.add(port)
                    ports.append(port)
            except OSError:
                pass
    return ports


class Link:
    """The TCP link between two replicas. The one with the lower index dials, and dials `port`."""

    def __init__(self, target_port):
        self.target_port = target_port
        self.up = True
        self.lost = {}  # {"to dialer" or "from dialer": the command that is lost}
        self.sockets = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                dialer, _ = self.listener.accept()
            except OSError:
                return
            try:
                if not self.up:
                    raise OSError("link is down")
                target = socket.create_connection(("127.0.0.1", self.target_port))
            except OSError:
                dialer.close()
                continue
            self.sockets += [dialer, target]
            for a, b, way in ((dialer, target, "from dialer"), (target, dialer, "to dialer")):
                a.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                threading.Thread(target=self.pump, args=(a, b, way), daemon=True).start()

    def pump(self, source, target, way):
        buffer = b""
        try:
            while data := source.recv(1 << 16):
                buffer += data
                # A message has a header of 256 bytes, with its size at 96 and its command at 114.
                while len(buffer) >= 256:
                    size, = struct.unpack_from("<I", buffer, 96)
                    if len(buffer) < size:
                        break
                    if self.lost.get(way) != buffer[114]:
                        target.sendall(buffer[:size])
                    buffer = buffer[size:]
        except OSError:
            pass
        self.close([source, target])

    def close(self, sockets):
        for s in sockets:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def cut(self):
        self.up = False
        self.close(self.sockets)


def step_wall_clock(pid, seconds):
    """
    Give one process a machine whose wall clock is wrong: what `date -s` does to a whole machine.

    The program reads its clocks with the clock_gettime() that the kernel maps into the process (the
    vDSO). Redirect that function, in the private copy of this process, to a few instructions that
    do the system call and add `seconds` to CLOCK_REALTIME. The program itself is not touched, and
    CLOCK_BOOTTIME, on which its timers run, is not changed.
    """
    maps = open(f"/proc/{pid}/maps").read()
    start, end = (int(x, 16) for x in re.search(r"(\w+)-(\w+) .*\[vdso\]", maps).groups())
    with open(f"/proc/{pid}/mem", "r+b", buffering=0) as memory:
        memory.seek(start)
        image = memory.read(end - start)
        # Find __vdso_clock_gettime in the dynamic symbol table (DT_STRTAB = 5, DT_SYMTAB = 6).
        offset, = struct.unpack_from("<Q", image, 32)
        size, count = struct.unpack_from("<HH", image, 54)
        headers = [struct.unpack_from("<IIQQQQQQ", image, offset + i * size) for i in range(count)]
        dynamic = next(h for h in headers if h[0] == 2)
        tags = {}
        for i in range(dynamic[5] // 16):
            tag, value = struct.unpack_from("<QQ", image, dynamic[2] + 16 * i)
            tags.setdefault(tag, value)
        function = None
        for i in range(64):
            name, _, _, _, value, _ = struct.unpack_from("<IBBHQQ", image, tags[6] + 24 * i)
            if image[tags[5] + name:].startswith(b"__vdso_clock_gettime\0"):
                function = value
                break
        code = bytes.fromhex(
            "b8e4000000"      # mov eax, 228       (clock_gettime)
            "0f05"            # syscall
            "85ff"            # test edi, edi      (CLOCK_REALTIME = 0)
            "750a"            # jnz ret
            "488b0d06000000"  # mov rcx, [rip + 6] (seconds)
            "48010e"          # add [rsi], rcx     (tv_sec)
            "c3" "9090"       # ret
        ) + struct.pack("<q", seconds)
        stub = end - start - 64
        assert image[stub:] == bytes(64), "no free space in the vDSO"

        # Stop the process for the change, at a point where it does not read the clock.
        while True:
            os.kill(pid, signal.SIGSTOP)
            while open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "T":
                time.sleep(0.0005)
            counter = open(f"/proc/{pid}/syscall").read().split()[-1]
            if counter != "running" and not start <= int(counter, 16) < end:
                break
            os.kill(pid, signal.SIGCONT)
            time.sleep(0.003)
        memory.seek(start + stub)
        memory.write(code)
        memory.seek(start + function)
        memory.write(b"\xe9" + struct.pack("<i", stub - (function + 5)))
        os.kill(pid, signal.SIGCONT)


class Trial(threading.Thread):
    def __init__(self, name, binary, expiring, options, work):
        super().__init__(daemon=True)
        self.name, self.binary, self.expiring, self.options = name, binary, expiring, options
        self.directory = os.path.join(work, name)
        self.processes, self.clients, self.error, self.done = [], [], None, False
        self.result = {}
        os.makedirs(self.directory)

    # The logs of the replicas. Their timestamps are wall clocks, so they are not used for
    # measurements: an event is timed when its line shows up, which is polled 5 times a second.
    def lines(self, replica, pattern, begin=0):
        with open(f"{self.directory}/replica_{replica}.log", errors="replace") as file:
            file.seek(begin)
            return [line.rstrip("\n") for line in file if re.search(pattern, line)]

    def size(self, replica):
        return os.path.getsize(f"{self.directory}/replica_{replica}.log")

    def until(self, condition, limit, what):
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            if value := condition():
                return value
            self.check_alive()
            time.sleep(0.1)
        raise RuntimeError(f"timeout: {what}")

    def check_alive(self):
        for i, process in enumerate(self.processes):
            if process.poll() is not None:
                tail = "".join(open(f"{self.directory}/replica_{i}.log").readlines()[-3:])
                raise RuntimeError(f"replica {i} exited: {tail}")

    def client(self, statements):
        path = f"{self.directory}/client_{len(self.clients)}.log"
        process = subprocess.Popen(
            [self.binary, "repl", "--cluster=0", f"--addresses={self.addresses}",
             f"--command={statements}"],
            stdin=subprocess.DEVNULL, stdout=open(path, "w"), stderr=subprocess.STDOUT)
        process.path, process.begin = path, time.monotonic()
        self.clients.append(process)
        return process

    def request(self, statements, limit=20):
        process = self.client(statements)
        process.wait(limit)
        assert process.returncode == 0, open(process.path).read()
        return "\n".join(l for l in open(process.path).read().splitlines() if not NOISE.search(l))

    def run(self):
        try:
            self.trial()
        except Exception as error:  # Reported in the summary, and never counted as a result.
            self.error = f"{type(error).__name__}: {error}"
        finally:
            for process in self.clients + self.processes:
                process.kill()
                process.wait()
            for replica in range(3):
                path = f"{self.directory}/{replica}.tigerbeetle"
                if os.path.exists(path):
                    os.remove(path)
            self.done = True

    def start_cluster(self, addresses):
        """A healthy cluster of three replicas, with synchronized clocks."""
        path = f"{self.directory}/%d.tigerbeetle"
        formats = [subprocess.Popen(
            [self.binary, "format", "--development", "--cluster=0", f"--replica={i}",
             "--replica-count=3", path % i],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for i in range(3)]
        assert [process.wait(60) for process in formats] == [0, 0, 0]
        for i in range(3):
            self.processes.append(subprocess.Popen(
                [self.binary, "start", "--development", "--experimental", "--log-debug",
                 f"--addresses={addresses[i]}", path % i],
                stdin=subprocess.DEVNULL, stdout=open(f"{self.directory}/replica_{i}.log", "w"),
                stderr=subprocess.STDOUT))
        self.until(lambda: all(self.lines(i, r"info\(clock\): \d: synchronized") for i in range(3)),
                   90, "clocks synchronized")
        self.until(lambda: self.lines(P, r"1N: transition_to_normal.* view=1\.\.1 primary"),
                   30, "replica 1 is the primary of view 1")

    def trial(self):
        options, r = self.options, self.result
        ports = free_ports(3)
        # Replica 0 dials 1, and 1 dials 2. Only the links that get a fault go through a relay.
        link_o, link_s = Link(ports[P]), Link(ports[S])
        join = lambda ports: ",".join(f"127.0.0.1:{port}" for port in ports)
        self.addresses = join(ports)
        addresses = [join([ports[O], link_o.port, ports[S]]), self.addresses, self.addresses]
        if options.fault == "pongs":
            addresses[P] = join([ports[O], ports[P], link_s.port])
        with starting:
            self.start_cluster(addresses)

        # Two accounts, and pending transfers with a timeout. All through the client.
        self.request("create_accounts id=1 ledger=1 code=1, id=2 ledger=1 code=1")
        first = 0 if self.expiring else DAY
        self.request("create_transfers " + ", ".join(
            f"id={100 + i} debit_account_id=1 credit_account_id=2 amount=1 ledger=1 code=1 "
            f"flags=pending timeout={first + options.cadence * i}"
            for i in range(1, options.transfers + 1)))
        created = time.monotonic()

        if options.fault == "clock":
            step_wall_clock(self.processes[S].pid, 60)
            link_o.cut()
        else:
            link_o.lost["from dialer"] = link_s.lost["to dialer"] = PONG
        faults = time.monotonic()
        # The primary loses its synchronized clock. From now on it cannot accept a request.
        self.until(lambda: self.lines(P, r"1: no agreement on cluster time"), 90, "clock lost")
        lost = time.monotonic()
        begin = [self.size(i) for i in range(3)]
        r["clock lost after faults"] = lost - faults

        # Clients that want to be served.
        probes = [self.client(
            f"create_transfers id={9000 + i} debit_account_id=1 credit_account_id=2 amount=7 "
            "ledger=1 code=1; lookup_accounts id=1") for i in range(options.clients)]
        last_expiry = created + options.cadence * options.transfers
        deadline = max(last_expiry, lost) + 60
        served = view = None
        with open(f"{self.directory}/replica_2.log", errors="replace") as file:
            file.seek(begin[S])
            text = ""
            while time.monotonic() < deadline and not (served and view):
                now = time.monotonic()
                text = text.rsplit("\n", 1)[-1] + file.read()
                if view is None and re.search(r"2N: transition_to_normal.* primary", text):
                    view = now
                if served is None and any(process.poll() is not None for process in probes):
                    served = now
                self.check_alive()
                time.sleep(0.2)
        r["served after"] = served - lost if served else None
        r["view change after"] = view - lost if view else None
        r["last expiry after"] = last_expiry - lost if self.expiring else None

        # What the primary did between the loss of its clock and the view change.
        with open(f"{self.directory}/replica_1.log", errors="replace") as file:
            file.seek(begin[P])
            log_p = file.read().split("1N: transition_to_view_change_status")[0]
        count = lambda pattern: len(re.findall(pattern, log_p))
        r["clock synchronized again"] = count(r"info\(clock\): 1: synchronized")
        r["requests dropped"] = count(r"on_request: dropping \(clock not synchronized\)")
        r["pulses committed"] = count(r"expire_pending_transfers: len=")
        r["abdication timer restarted"] = count(r"primary_abdicate_timeout (started|reset|stopped)")
        r["abdications"] = count(r"on_primary_abdicate_timeout: abdicating")
        r["pings sent"] = count(r"ping_timeout fired")
        # The next primary was ready all the time. (With --fault clock, replica 0 votes for it.)
        r["successor lost clock"] = len(self.lines(S, r"2: no agreement on cluster time"))
        with open(f"{self.directory}/replica_2.log", errors="replace") as file:
            file.seek(begin[S])
            log = file.read().split("2N: transition_to_normal")[0]
        r["exit votes seen by successor"] = len(re.findall(r"on_exit_view: view=1 waiting", log))
        # One period of the primary, from a pulse to the next one, for the output.
        shown = [line for line in log_p.splitlines()
                 if re.search(r"on_request: dropping|abdicate_timeout|abdicating|\(pulse\)", line)]
        pulses = [i for i, line in enumerate(shown) if "(pulse)" in line]
        middle = len(pulses) // 2
        r["excerpt"] = shown[pulses[middle - 1] + 1:pulses[middle] + 1] if len(pulses) > 1 else []
        # The transfers that expire do so, whoever is the primary.
        if served:
            time.sleep(max(0, last_expiry + 3 - time.monotonic()) if self.expiring else 0)
            r["debits_pending at the end"] = re.search(
                r'"debits_pending": "(\d+)"', self.request("lookup_accounts id=1", 60))[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--binary", default="/mnt/run/tigerbeetle/tigerbeetle")
    parser.add_argument("--trials", type=int, default=3, help="of each kind, all run in parallel")
    parser.add_argument("--kinds", default="expiring,control")
    parser.add_argument("--fault", choices=["clock", "pongs"], default="clock")
    parser.add_argument("--cadence", type=int, default=5, help="seconds between two expiries")
    parser.add_argument("--transfers", type=int, default=48, help="pending transfers")
    parser.add_argument("--clients", type=int, default=1, help="clients that wait for a reply")
    parser.add_argument("--work", default="/dev/shm", help="directory for the data files, 3.3 GB per "
                        "trial: a disk may be too slow to format many of them at the same time")
    parser.add_argument("--logs", help="keep the logs in this directory")
    options = parser.parse_args()

    version = subprocess.run([options.binary, "version"], stdin=subprocess.DEVNULL,
                             capture_output=True, text=True).stdout.strip()
    print(f"binary: {options.binary}\n{version}\nfault: {options.fault}, a transfer expires every "
          f"{options.cadence} s, {options.transfers} transfers, {options.clients} waiting client(s)")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # So that the replicas are stopped.
    work = tempfile.mkdtemp(prefix="mc14_", dir=options.work)
    trials = []
    for kind in options.kinds.split(","):
        for i in range(options.trials):
            trials.append(Trial(f"{kind}_{i + 1}", options.binary, kind == "expiring", options,
                                work))
    begin = time.monotonic()
    try:
        for trial in trials:
            trial.start()
        while not all(trial.done for trial in trials):
            time.sleep(0.2)
    finally:
        for trial in trials:
            for process in trial.clients + trial.processes:
                process.kill()
        if options.logs:
            shutil.copytree(work, options.logs, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns("*.tigerbeetle"))
        shutil.rmtree(work, ignore_errors=True)

    show = lambda value: "never" if value is None else \
        f"{value:.1f} s" if isinstance(value, float) else str(value)
    valid = passed = 0
    for trial in trials:
        print(f"\n=== {trial.name}")
        if trial.error:
            print(f"  INVALID TRIAL, not counted: {trial.error}")
            continue
        valid += 1
        for key, value in trial.result.items():
            if key == "excerpt":
                for line in value if trial.name.endswith("_1") else []:
                    print("    | " + re.sub(r"checksum=\w+ ", "", line)[:118])
            elif value is not None or key in ("served after", "view change after"):
                print(f"  {key + ':':34}{show(value)}")
        r = trial.result
        served = r["served after"]
        healthy = served and r["requests dropped"] > 0 and r["clock synchronized again"] == 0 \
            and r["successor lost clock"] == 0
        if trial.expiring:
            ok = healthy and r["last expiry after"] >= 60 and served > r["last expiry after"]
            print("  RESULT: " + ("BUG: no service until the transfers stopped expiring" if ok
                                  else "not triggered"))
        else:
            ok = healthy and served < 45 and r["pulses committed"] == 0
            print("  RESULT: " + ("recovered, the primary abdicated" if ok else "NOT RECOVERED"))
        passed += bool(ok)
    print(f"\n{passed}/{len(trials)} trials as expected ({valid} valid), "
          f"{time.monotonic() - begin:.0f} s")
    return 0 if passed == len(trials) else 1


if __name__ == "__main__":
    sys.exit(main())
