#!/usr/bin/env python3
"""
A replica whose data file is a block device fails to restart (error: DeviceBusy) while the
kernel still has the device open on behalf of the previous, already terminated process.

src/stdx/io/linux.zig, open_data_file():
  - a block device is opened with O_EXCL, exactly once: EBUSY -> error.DeviceBusy -> exit 1
  - the flock() a few lines further down is retried 40 times, 50 ms apart, because io_uring
    keeps the file of a terminated process open until its in-flight I/O has completed

Only the unmodified `tigerbeetle` binary and its public commands are used: format, start,
benchmark (the client load), SIGTERM (what `systemctl restart` sends), and start again.

  --data-file block   the data file is a loop device
  --data-file file    control: the data file is a regular file, on ext4, on such a loop device
  --medium disk|ram   the loop device is backed by a file in --workdir, or in /dev/shm

  --signal TERM|KILL  an ordinary stop, or a crash (TigerBeetle handles neither signal)

By default the signal is sent at a random moment under load. Timing help, off by default:
  --kill-at-writes N  send the signal at a moment when N writes are in flight on the device
  --write-delay-ms N  every write to the device takes N ms longer (dm-delay): slow storage

  --trace             observe (ftrace, function tracer) when the kernel drops the claim of the
                      terminated process, and how often the new one has to try flock()

Needs passwordless sudo for losetup / dmsetup / mount / ftrace on objects that the test itself
creates, and for a chown of the device node. All of it is undone at the end.

Exit status: 0 = every restart succeeded, 1 = at least one restart failed, 2 = could not run.
"""
import argparse
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import time

TIGERBEETLE = "/mnt/run/tigerbeetle/tigerbeetle"
WORKDIR = ("/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/"
           "confirmation/CR-D-49/work")
TIMEOUT_MS = 90_000


def now_ms():
    return time.monotonic_ns() / 1e6


def sudo(*args, stdin=None):
    return subprocess.run(["sudo", "-n", *args], check=True, text=True, input=stdin or "",
                          stdout=subprocess.PIPE).stdout.strip()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Device:
    """A block device of our own, and the data file on it. close() undoes everything."""

    def __init__(self, args):
        root = "/dev/shm" if args.medium == "ram" else args.workdir
        self.dir = os.path.join(root, f"crd49-{args.data_file}-{os.getpid()}")
        self.undo = [lambda: shutil.rmtree(self.dir, ignore_errors=True)]
        os.makedirs(self.dir)
        backing = os.path.join(self.dir, "disk.img")
        with open(backing, "wb") as f:
            f.truncate(args.size_gib << 30)
        direct = "off" if args.medium == "ram" else "on"  # tmpfs has no O_DIRECT
        self.node = sudo("losetup", f"--direct-io={direct}", "--find", "--show", backing)
        assert re.fullmatch(r"/dev/loop\d+", self.node), self.node
        self.undo.append(lambda loop=self.node: self.detach(loop))

        if args.write_delay_ms:
            name = os.path.basename(self.dir)
            sectors = (args.size_gib << 30) // 512
            sudo("dmsetup", "create", name, "--table",
                 f"0 {sectors} delay {self.node} 0 0 {self.node} 0 {args.write_delay_ms}")
            self.undo.append(lambda: sudo("dmsetup", "remove", "--retry", name))
            self.node = os.path.realpath(f"/dev/mapper/{name}")

        if args.data_file == "block":
            sudo("chown", str(os.getuid()), self.node)
            self.undo.append(lambda node=self.node: sudo("chown", "root:disk", node))
            self.path = self.node
        else:
            mount = os.path.join(self.dir, "mnt")
            os.mkdir(mount)
            sudo("mkfs.ext4", "-q", "-E", "nodiscard", self.node)
            sudo("mount", self.node, mount)
            self.undo.append(lambda: self.unmount(mount))
            sudo("chown", str(os.getuid()), mount)
            self.path = os.path.join(mount, "0_0.tigerbeetle")

    @staticmethod
    def unmount(mount):
        for _ in range(200):  # busy while the kernel still has the data file open
            if subprocess.run(["sudo", "-n", "umount", mount],
                              stderr=subprocess.DEVNULL).returncode == 0:
                return
            time.sleep(0.05)
        raise RuntimeError("cannot unmount " + mount)

    @staticmethod
    def detach(loop):
        sudo("losetup", "-d", loop)
        for _ in range(600):  # deferred by the kernel while anything has the device open
            if not os.path.exists(f"/sys/block/{os.path.basename(loop)}/loop/backing_file"):
                return
            time.sleep(0.05)
        raise RuntimeError("cannot detach " + loop)

    def inflight(self):
        with open(f"/sys/block/{os.path.basename(self.node)}/inflight") as f:
            reads, writes = f.read().split()
        return int(reads), int(writes)

    def close(self):
        while self.undo:
            self.undo.pop()()


class Replica:
    def __init__(self, tb, path, port, log_path):
        self.log_path = log_path
        self.log = open(log_path, "wb")
        self.started = now_ms()
        self.proc = subprocess.Popen(
            [tb, "start", f"--addresses=127.0.0.1:{port}", "--cache-grid=1GiB", path],
            stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT)

    def text(self):
        with open(self.log_path, errors="replace") as f:
            return f.read()

    def wait_listening(self):
        """True once the replica accepts clients, False if it exited instead."""
        while now_ms() - self.started < TIMEOUT_MS:
            if self.proc.poll() is not None:
                return False
            if "listening on" in self.text():
                return True
            time.sleep(0.005)
        raise RuntimeError("neither exited nor listening: " + self.text()[-800:])


class Trace:
    """A private ftrace instance. Its clock is CLOCK_MONOTONIC, the same as now_ms()."""
    FUNCTIONS = "bd_prepare_to_claim blkdev_put __x64_sys_flock"

    def __init__(self):
        self.dir = f"/sys/kernel/tracing/instances/crd49-{os.getpid()}"
        sudo("mkdir", self.dir)
        try:
            for name, value in (("trace_clock", "mono"),
                                ("set_ftrace_filter", self.FUNCTIONS),
                                ("current_tracer", "function"),
                                ("options/func_stack_trace", "1")):
                self.write(name, value)
        except subprocess.CalledProcessError:
            self.close()
            raise

    def write(self, name, value):
        sudo("tee", f"{self.dir}/{name}", stdin=value + "\n")

    def clear(self):
        self.write("trace", "")

    def events(self):
        """[(ms, task, function, [caller, ...])]"""
        found = []
        for line in sudo("cat", self.dir + "/trace").splitlines():
            m = re.match(r"\s*(.+-\d+)\s+\[\d+\]\s+\S+\s+([\d.]+): (\w+) <-", line)
            if m:
                found.append((float(m.group(2)) * 1e3, m.group(1), m.group(3), []))
            elif line.startswith(" => ") and found:
                found[-1][3].append(line[4:].strip())
        return found

    def report(self, data_file, killed, reaped, old_pid, new_pid):
        """What the kernel did with the data file around this restart."""
        events = [e for e in self.events() if e[0] >= killed]
        new = [e for e in events if e[1] == f"tigerbeetle-{new_pid}"]
        if data_file == "file":
            flocks = [e for e in new if e[2] == "__x64_sys_flock"]
            return {"held": len(flocks) > 1,
                    "text": f"flock() attempts of the new process: {len(flocks)}"}
        claim = next((e[0] - reaped for e in new if e[2] == "bd_prepare_to_claim"), None)
        puts = [e for e in events if e[2] == "blkdev_put"]
        release = next((e for e in puts if e[1] == f"tigerbeetle-{old_pid}"), None) or \
            next((e for e in puts if "delayed_fput" in e[3]), None)
        if claim is None or release is None:
            return {"held": None, "text": "incomplete trace"}
        after, task = release[0] - reaped, release[1]
        path = " < ".join(f for f in release[3] if not f.startswith(("ftrace", "0x")))
        return {"held": after > claim,
                "text": f"new process claims the device at {claim:+.1f} ms, the terminated "
                        f"process's claim is dropped at {after:+.1f} ms by {task}\n"
                        f"{'':14}({path})"}

    def close(self):
        self.write("current_tracer", "nop")
        sudo("rmdir", self.dir)


def batches_done(path):
    with open(path, errors="replace") as f:
        return len(re.findall(r"batch \d+:", f.read()))


def run(args, trace):
    tag = f"[{args.data_file}/{args.medium}]"
    logs = os.path.join(args.logs, f"{args.data_file}-{args.medium}-{os.getpid()}")
    os.makedirs(logs)
    rng = random.Random(args.seed)
    device = Device(args)
    port = free_port()
    replica = load = None
    failed = held = done = 0
    print(f"{tag} data file: {device.path}  logs: {logs}", flush=True)
    try:
        subprocess.run([args.tigerbeetle, "format", "--cluster=0", "--replica=0",
                        "--replica-count=1", device.path], check=True, timeout=120,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.STDOUT)
        replica = Replica(args.tigerbeetle, device.path, port, f"{logs}/start-0.log")
        if not replica.wait_listening():
            raise RuntimeError("first start failed: " + replica.text())

        # The same clients for the whole run. They reconnect by themselves after a restart.
        load_log = f"{logs}/benchmark.log"
        with open(load_log, "wb") as out:
            load = subprocess.Popen(
                [args.tigerbeetle, "benchmark", f"--addresses=127.0.0.1:{port}",
                 "--print-batch-timings", "--transfer-count=1000000000",
                 f"--clients={args.clients}"],
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)

        begin = now_ms()
        for trial in range(1, args.trials + 1):
            if now_ms() - begin > args.budget_s * 1000:
                print(f"{tag} time budget used up", flush=True)
                break
            seen, since = batches_done(load_log), now_ms()
            while batches_done(load_log) < seen + 5:  # the clients make progress again
                if load.poll() is not None or now_ms() - since > TIMEOUT_MS:
                    raise RuntimeError("the load makes no progress, see " + load_log)
                time.sleep(0.01)
            if trace:
                trace.clear()
            time.sleep(rng.uniform(0.2, 1.0))
            while args.kill_at_writes and device.inflight()[1] < args.kill_at_writes:
                if now_ms() - since > TIMEOUT_MS:
                    raise RuntimeError(f"never saw {args.kill_at_writes} writes in flight")

            # Restart: SIGTERM (or SIGKILL), wait until the old process is gone, start again.
            reads, writes = device.inflight()
            old_pid = replica.proc.pid
            killed = now_ms()
            replica.proc.send_signal(signal.Signals["SIG" + args.signal])
            replica.proc.wait()
            reaped = now_ms()
            replica = Replica(args.tigerbeetle, device.path, port, f"{logs}/start-{trial}.log")

            new_pid = replica.proc.pid
            up = replica.wait_listening()
            done += 1
            if up:
                outcome = "started"
            else:
                failed += 1
                error = re.search(r"\berror: \w+|panic: .*", replica.text())
                outcome = f"FAILED, exit status {replica.proc.returncode}, " \
                          f"'{error.group(0) if error else replica.text()[-200:]}'"
                failed_at = now_ms()
                again = 0
                while not up:  # start it by hand until it works, for the next trial
                    again += 1
                    replica = Replica(args.tigerbeetle, device.path, port,
                                      f"{logs}/start-{trial}-again-{again}.log")
                    up = replica.wait_listening()
                    if not up and now_ms() - failed_at > TIMEOUT_MS:
                        raise RuntimeError("the replica does not come back at all")
                outcome += f"; manual start no. {again} worked"
            print(f"{tag} restart {trial:2}: {reads}r/{writes}w in flight at SIG{args.signal}, exit took "
                  f"{reaped - killed:.0f} ms: {outcome}", flush=True)
            if trace:  # only now: after a failure, the claim is dropped later than that
                report = trace.report(args.data_file, killed, reaped, old_pid, new_pid)
                held += bool(report["held"])
                print(f"{'':10}kernel: {report['text']}", flush=True)
    finally:
        for proc in (load, replica.proc if replica else None):
            if proc and proc.poll() is None:
                proc.kill()
                proc.wait()
        device.close()
        print(f"{tag} RESULT: {failed}/{done} restarts failed" +
              (f"; file of the terminated process still open when the new one needed it: "
               f"{held}/{done}" if trace else ""), flush=True)
    return failed


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-file", choices=["block", "file"], default="block")
    ap.add_argument("--medium", choices=["disk", "ram"], default="disk")
    ap.add_argument("--trials", type=int, default=8)
    ap.add_argument("--budget-s", type=int, default=80, help="start no restart after that")
    ap.add_argument("--clients", type=int, default=16)
    ap.add_argument("--kill-at-writes", type=int, default=0, metavar="N")
    ap.add_argument("--write-delay-ms", type=int, default=0, metavar="N")
    ap.add_argument("--signal", choices=["TERM", "KILL"], default="TERM")
    ap.add_argument("--trace", action="store_true")
    ap.add_argument("--seed", type=int, default=49)
    ap.add_argument("--size-gib", type=int, default=16)
    ap.add_argument("--tigerbeetle", default=TIGERBEETLE)
    ap.add_argument("--workdir", default=WORKDIR)
    ap.add_argument("--logs", default=os.path.join(WORKDIR, "logs"))
    args = ap.parse_args()
    try:
        sudo("true")
    except (OSError, subprocess.CalledProcessError):
        print("SKIP: needs passwordless sudo to create a block device")
        return 2
    os.makedirs(args.workdir, exist_ok=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("terminated"))  # runs the finally blocks
    trace = Trace() if args.trace else None
    try:
        return 1 if run(args, trace) else 0
    finally:
        if trace:
            trace.close()


if __name__ == "__main__":
    sys.exit(main())
