#!/usr/bin/env python3
"""
`systemctl restart` leaves a replica on a block device down for good.

The replica runs as a systemd service with the settings of the unit that TigerBeetle documents
in docs/operating/deploying/systemd.md (as a transient unit, so nothing is installed). That unit
has no Restart= setting. The only additions are those without which the documented sandbox
cannot reach the data file: DeviceAllow= and SupplementaryGroups=disk for a block device,
ReadWritePaths= for a file.

Sequence: start the service, run client load against it, `systemctl restart`, and look at it.
At the first restart that fails, watch for WATCH_S seconds whether anything brings the replica
back, check that the block device itself has long been free again, then start it by hand.

  --supervise     add Restart=always (everything else at systemd's defaults)
  --data-file file  control: a regular file, on ext4, on the same kind of block device

Shares the device set-up and the load with test_bugCR-D-49_block_device_restart.py.
Exit status: 0 = every restart succeeded, 1 = the service stayed down, 2 = could not run.
"""
import argparse
import importlib.util
import os
import random
import re
import signal
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    "base", os.path.join(HERE, "test_bugCR-D-49_block_device_restart.py"))
sys.dont_write_bytecode = True
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
sudo, now_ms = base.sudo, base.now_ms

WATCH_S = 15

DOCUMENTED_UNIT = """
AmbientCapabilities=CAP_IPC_LOCK
DevicePolicy=closed
DynamicUser=true
LockPersonality=true
ProtectClock=true
ProtectControlGroups=true
ProtectHome=true
ProtectHostname=true
ProtectKernelLogs=true
ProtectKernelModules=true
ProtectKernelTunables=true
ProtectProc=noaccess
ProtectSystem=strict
RestrictAddressFamilies=AF_INET AF_INET6
RestrictNamespaces=true
RestrictRealtime=true
RestrictSUIDSGID=true
Type=exec
""".split("\n")[1:-1]


class Service:
    def __init__(self, args, device, port):
        self.unit = f"crd49-{os.getpid()}.service"
        self.port = port
        properties = list(DOCUMENTED_UNIT)
        if args.data_file == "block":
            properties += [f"DeviceAllow={device.path} rw", "SupplementaryGroups=disk"]
        else:
            properties += [f"ReadWritePaths={os.path.dirname(device.path)}"]
        if args.supervise:
            properties += ["Restart=always"]
        sudo("systemd-run", "--quiet", f"--unit={self.unit}",
             *[f"--property={p}" for p in properties],
             args.tigerbeetle, "start", "--cache-grid=1GiB", f"--addresses=127.0.0.1:{port}",
             device.path)

    def state(self):
        out = subprocess.run(
            ["systemctl", "show", self.unit, "-p", "ActiveState,SubState,Result,NRestarts"],
            check=True, text=True, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL).stdout
        return dict(line.split("=", 1) for line in out.split())

    def reachable(self):
        with socket.socket() as s:
            s.settimeout(1)
            return s.connect_ex(("127.0.0.1", self.port)) == 0

    def wait_up_or_failed(self):
        begin = now_ms()
        while now_ms() - begin < base.TIMEOUT_MS:
            state = self.state()
            if state["ActiveState"] == "failed":
                return False, state
            if state["ActiveState"] == "active" and self.reachable():
                return True, state
            time.sleep(0.05)
        raise RuntimeError(f"service neither up nor failed: {self.state()}")

    def journal(self, since):
        return sudo("journalctl", "-u", self.unit, "--no-pager", "-o", "short-precise",
                    f"--since=@{since:.3f}").splitlines()

    def close(self):
        for command in ("stop", "reset-failed"):
            subprocess.run(["sudo", "-n", "systemctl", command, self.unit],
                           stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def exclusive_open_works(path):
    code = "import os,sys; os.close(os.open(sys.argv[1], os.O_RDWR | os.O_EXCL))"
    return subprocess.run(["sudo", "-n", "python3", "-I", "-c", code, path],
                          stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def run(args):
    tag = f"[{args.data_file}{', Restart=always' if args.supervise else ''}]"
    logs = os.path.join(args.logs, f"systemd-{args.data_file}-{os.getpid()}")
    os.makedirs(logs)
    rng = random.Random(args.seed)
    device = base.Device(args)
    service = load = None
    done = retried = 0
    down = False
    try:
        subprocess.run([args.tigerbeetle, "format", "--cluster=0", "--replica=0",
                        "--replica-count=1", device.path], check=True, timeout=120,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.STDOUT)
        if args.data_file == "file":
            # The service runs as a dynamic user, and tries Direct I/O on a file it creates.
            os.chmod(device.path, 0o666)
            os.chmod(os.path.dirname(device.path), 0o777)
        port = base.free_port()
        service = Service(args, device, port)
        up, state = service.wait_up_or_failed()
        print(f"{tag} data file {device.path}, service {service.unit}: {state}", flush=True)
        if not up:
            raise RuntimeError("first start failed:\n" + "\n".join(service.journal(0)[-15:]))

        load_log = f"{logs}/benchmark.log"
        with open(load_log, "wb") as out:
            load = subprocess.Popen(
                [args.tigerbeetle, "benchmark", f"--addresses=127.0.0.1:{port}",
                 "--print-batch-timings", "--transfer-count=1000000000",
                 f"--clients={args.clients}"],
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)

        begin = now_ms()
        while done < args.trials and now_ms() - begin < args.budget_s * 1000:
            seen, since = base.batches_done(load_log), now_ms()
            while base.batches_done(load_log) < seen + 5:
                if load.poll() is not None or now_ms() - since > base.TIMEOUT_MS:
                    raise RuntimeError("the load makes no progress, see " + load_log)
                time.sleep(0.01)
            time.sleep(rng.uniform(0.2, 1.0))

            restarted = time.time()
            result = subprocess.run(["sudo", "-n", "systemctl", "restart", service.unit],
                                    stdin=subprocess.DEVNULL)
            up, state = service.wait_up_or_failed()
            done += 1
            automatic = int(state["NRestarts"])  # systemd counts from the last manual start
            retried += automatic > 0
            print(f"{tag} systemctl restart no. {done} (exit status {result.returncode}): "
                  f"{'up' if up else 'FAILED'}, after {automatic} automatic restarts",
                  flush=True)
            if up:
                continue

            down = True
            for line in service.journal(restarted):
                if re.search(r"error: |opening|exit|[Ff]ail|repeated|Stopped|Started|Stopping",
                             line):
                    print("    journal: " + re.sub(r"^(\S+ +\S+ \S+) \S+ ", r"\1 ", line))
            batches, since = base.batches_done(load_log), now_ms()
            free_after = None
            while now_ms() - since < WATCH_S * 1000:
                if free_after is None and args.data_file == "block" and \
                        exclusive_open_works(device.path):
                    free_after = now_ms() - since
                time.sleep(0.2)
            state = service.state()
            print(f"    {WATCH_S} s later: ActiveState={state['ActiveState']} "
                  f"Result={state['Result']}, port reachable: {service.reachable()}, client "
                  f"batches completed meanwhile: {base.batches_done(load_log) - batches}")
            if free_after is not None:
                print(f"    the device itself was free again at most {free_after / 1000:.1f} s "
                      f"after the failure was noticed")
            sudo("systemctl", "start", service.unit)
            up, state = service.wait_up_or_failed()
            print(f"    after a manual `systemctl start`: "
                  f"{'up' if up else 'still failing'}", flush=True)
            break
    finally:
        if load and load.poll() is None:
            load.kill()
            load.wait()
        if service:
            service.close()
        device.close()
        print(f"{tag} RESULT: {done} restarts, "
              f"{'the last one left the replica DOWN' if down else 'the replica always came back'}"
              + (f"; systemd had to start it more than once at {retried} of them"
                 if args.supervise else ""), flush=True)
    return 1 if down else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-file", choices=["block", "file"], default="block")
    ap.add_argument("--supervise", action="store_true")
    ap.add_argument("--medium", choices=["disk", "ram"], default="ram")
    ap.add_argument("--write-delay-ms", type=int, default=200, metavar="N")
    ap.add_argument("--trials", type=int, default=6)
    ap.add_argument("--budget-s", type=int, default=80)
    ap.add_argument("--clients", type=int, default=16)
    ap.add_argument("--seed", type=int, default=49)
    ap.add_argument("--size-gib", type=int, default=16)
    ap.add_argument("--tigerbeetle", default=base.TIGERBEETLE)
    ap.add_argument("--workdir", default=base.WORKDIR)
    ap.add_argument("--logs", default=os.path.join(base.WORKDIR, "logs"))
    args = ap.parse_args()
    try:
        sudo("true")
    except (OSError, subprocess.CalledProcessError):
        print("SKIP: needs passwordless sudo")
        return 2
    os.makedirs(args.workdir, exist_ok=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("terminated"))
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
