#!/usr/bin/env python3
"""`aof recover` never replays the expiry of pending transfers, so the recovered cluster
silently loses (or alters) transfers that the original cluster had accepted.

Only the public interface is used: `tigerbeetle format|start|repl` and `aof recover|debug`.
No failpoints, no injected state, no source changes.

What one trial does
  1. Run a cluster with an AOF. Put three 1-second holds on accounts, wait until the cluster has
     expired them, then make four payments. The cluster acknowledges each payment as `created`:
       102  spends the balance that hold 101 had reserved   (account 2 may not overdraw)
       103  spends the money that 102 just delivered        (account 3 may not overdraw)
       202  debits an account that hold 201 had temporarily closed
       302  sweeps an account's whole balance (`balancing_debit`) after hold 301 expired
  2. Recover a fresh cluster from that AOF with `aof recover`.
  3. Restart it without `--aof-recovery`, wait until it has no holds left, and compare every
     account and every transfer with the original cluster.

Control: the same accounts, holds and payments, but the holds are released by explicit
`void_pending_transfer` transfers instead of by expiry, so the log needs no expiry to be replayed.

Exit code: 0 = every recovered cluster equals its source, 1 = at least one differs (the defect),
           2 = inconclusive (a step before the comparison did not go as planned).

Building the two binaries (from the TigerBeetle source tree; `aof` is not installed by the build):
  ./zig/zig build install aof -Drelease -- --help     # then: find .zig-cache/o -name aof -perm -u+x
"""

import argparse
import concurrent.futures
import json
import pathlib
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

HERE = pathlib.Path(__file__).resolve().parent
BIN = HERE.parent / "confirmation" / "CR-D-27" / "bin" / "base"

ACCOUNTS = [1, 2, 3, 4, 5, 6, 7]
PAYMENTS = [102, 103, 202, 302]
TRANSFERS = [100, 300, 101, 201, 301] + PAYMENTS
VOIDS = [901, 902, 903]

# src/vsr/message_header.zig, `Prepare`: size@96, op@224, timestamp@240, operation@252.
AOF_MAGIC = struct.pack("<QQ", 0x9ED192C4F4C4FC82, 0xBCD8D3FEE40611)
OPERATIONS = {2: "register", 4: "pulse", 140: "lookup_accounts", 141: "lookup_transfers",
              146: "create_accounts", 147: "create_transfers"}

print_lock = threading.Lock()


class Inconclusive(Exception):
    pass


def say(name, text):
    with print_lock:
        for line in text.splitlines():
            print(f"[{name}] {line}", flush=True)


def free_addresses(count):
    sockets = [socket.socket() for _ in range(count)]
    try:
        for s in sockets:
            s.bind(("127.0.0.1", 0))
        return ",".join(f"127.0.0.1:{s.getsockname()[1]}" for s in sockets)
    finally:
        for s in sockets:
            s.close()


def aof_operations(path):
    """Read an AOF file directly: [(op, operation name, timestamp)]."""
    data, offset, out = path.read_bytes(), 0, []
    while offset < len(data):
        if data[offset:offset + 16] != AOF_MAGIC:
            raise Inconclusive(f"{path.name}: unexpected magic number at offset {offset}")
        header = data[offset + 16:offset + 16 + 256]
        size, = struct.unpack_from("<I", header, 96)
        op, _commit, timestamp = struct.unpack_from("<QQQ", header, 224)
        out.append((op, OPERATIONS.get(header[252], str(header[252])), timestamp))
        offset += 16 + size
    return out


class Trial:
    def __init__(self, options, name, release_by, directory):
        self.o, self.name, self.release_by, self.dir = options, name, release_by, directory
        self.processes = []

    # --- processes -------------------------------------------------------------------------------

    def format(self, which, index, count):
        run = subprocess.run(
            [self.o.tigerbeetle, "format", "--cluster=0", f"--replica={index}",
             f"--replica-count={count}", f"{which}_{index}.tigerbeetle"],
            cwd=self.dir, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
        if run.returncode != 0:
            raise Inconclusive(f"format {which} failed: {run.stderr[-300:]}")

    def start(self, which, phase, count, flags=lambda index: []):
        """Start all replicas of a cluster; returns (processes, addresses) once all listen."""
        addresses = free_addresses(count)
        started = []
        for index in range(count):
            log_path = self.dir / f"{which}_{index}.{phase}.log"
            with open(log_path, "wb") as log:
                process = subprocess.Popen(
                    [self.o.tigerbeetle, "start", f"--addresses={addresses}",
                     "--cache-grid=256MiB", "--experimental", *flags(index),
                     f"{which}_{index}.tigerbeetle"],
                    cwd=self.dir, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
            self.processes.append(process)
            started.append((process, log_path))
        deadline = time.monotonic() + 90
        for process, log_path in started:
            while b"listening on" not in log_path.read_bytes():
                if process.poll() is not None:
                    raise Inconclusive(f"{which} exited early: {log_path.read_text()[-300:]}")
                if time.monotonic() > deadline:
                    raise Inconclusive(f"{which} did not start listening within 90s")
                time.sleep(0.05)
        return [process for process, _ in started], addresses

    def stop(self, processes):
        for process in processes:
            process.send_signal(signal.SIGTERM)
        for process in processes:
            process.wait(timeout=30)

    def repl(self, addresses, command):
        """Run one statement. (Non-interactively, the REPL stops after the first statement.)"""
        run = subprocess.run(
            [self.o.tigerbeetle, "repl", "--cluster=0", f"--addresses={addresses}",
             f"--command={command}"],
            cwd=self.dir, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        if run.returncode != 0:
            raise Inconclusive(f"repl failed: {run.stderr[-300:]}")
        return [json.loads(o) for o in re.findall(r"^\{.*?^\}", run.stdout, re.S | re.M)]

    def write(self, addresses, command):
        return [r["status"].split(".")[-1] for r in self.repl(addresses, command)]

    # --- reading state ---------------------------------------------------------------------------

    def snapshot(self, addresses):
        ids = TRANSFERS + (VOIDS if self.release_by == "void" else [])
        transfers = self.repl(addresses, "lookup_transfers " + ", ".join(f"id={i}" for i in ids))
        return self.accounts(addresses), {int(r["id"]): r for r in transfers}

    def accounts(self, addresses):
        rows = self.repl(addresses, "lookup_accounts " + ", ".join(f"id={i}" for i in ACCOUNTS))
        return {int(r["id"]): r for r in rows}

    def wait_until_no_holds(self, addresses, where):
        """Poll until nothing is pending and no account is closed."""
        deadline = time.monotonic() + 20
        while True:
            accounts = self.accounts(addresses)
            if all(a["debits_pending"] == a["credits_pending"] == "0" and
                   "closed" not in a["flags"] for a in accounts.values()):
                return
            if time.monotonic() > deadline:
                raise Inconclusive(f"{where}: holds still pending after 20s")
            time.sleep(0.2)

    # --- the scenario ----------------------------------------------------------------------------

    def populate(self, addresses):
        limit = "flags=debits_must_not_exceed_credits"
        timeout = "timeout=1" if self.release_by == "expiry" else "timeout=0"
        base = "ledger=700 code=10"
        status = self.write(
            addresses,
            f"create_accounts id=1 {base}, id=2 {base} {limit}, id=3 {base} {limit}, id=4 {base},"
            f" id=5 {base}, id=6 {base}, id=7 {base}")
        status += self.write(
            addresses,
            f"create_transfers id=100 debit_account_id=1 credit_account_id=2 amount=100 {base},"
            f" id=300 debit_account_id=1 credit_account_id=6 amount=100 {base},"
            f" id=101 debit_account_id=2 credit_account_id=3 amount=100 {base} {timeout}"
            f" flags=pending,"
            f" id=201 debit_account_id=4 credit_account_id=5 amount=0 {base} {timeout}"
            f" flags=pending|closing_debit,"
            f" id=301 debit_account_id=6 credit_account_id=7 amount=70 {base} {timeout}"
            f" flags=pending")
        if status != ["created"] * 12:
            raise Inconclusive(f"setup was not accepted: {status}")

        if self.release_by == "void":
            status = self.write(addresses, "create_transfers " + ", ".join(
                f"id={void} pending_id={hold} amount=0 flags=void_pending_transfer"
                for void, hold in zip(VOIDS, (101, 201, 301))))
            if status != ["created"] * 3:
                raise Inconclusive(f"voids were not accepted: {status}")
        self.wait_until_no_holds(addresses, "source")

        status = self.write(
            addresses,
            f"create_transfers id=102 debit_account_id=2 credit_account_id=3 amount=100 {base},"
            f" id=103 debit_account_id=3 credit_account_id=1 amount=100 {base},"
            f" id=202 debit_account_id=4 credit_account_id=5 amount=50 {base},"
            f" id=302 debit_account_id=6 credit_account_id=7 amount=100 {base}"
            f" flags=balancing_debit")
        say(self.name, "source: payments acknowledged as " +
            ", ".join(f"{i}={s}" for i, s in zip(PAYMENTS, status)))
        if status != ["created"] * 4:
            raise Inconclusive("the source cluster did not accept all four payments")

    def recover(self, addresses):
        with open(self.dir / "recover.log", "wb") as log:
            process = subprocess.Popen(
                [self.o.aof, "recover", "--cluster=0", f"--addresses={addresses}",
                 "source.aof"],
                cwd=self.dir, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
            self.processes.append(process)
            try:
                code = process.wait(timeout=self.o.recover_timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise Inconclusive(f"`aof recover` was still running after "
                                   f"{self.o.recover_timeout:.0f}s")
        problems = [line for line in (self.dir / "recover.log").read_text().splitlines()
                    if re.search(r"error|fail|panic|reject|warning\((?!io)", line)]
        say(self.name, f"aof recover: exit code {code}, "
                       f"{len(problems)} error/warning lines about the replay {problems[:3]}")
        if code != 0:
            raise Inconclusive(f"`aof recover` failed with exit code {code}")

    def wait_until_settled(self, count):
        """Backups log the last operation a little after `aof recover` exits; wait for them."""
        last = [t for _, name, t in aof_operations(self.dir / "source.aof")
                if name == "create_transfers"][-1]
        deadline = time.monotonic() + 20
        for path in [self.dir / f"recovered_{i}.aof" for i in range(count)]:
            while True:
                try:
                    if any(t == last for _, _, t in aof_operations(path)):
                        break
                except (Inconclusive, struct.error, IndexError):
                    pass  # The replica is in the middle of writing an entry.
                if time.monotonic() > deadline:
                    raise Inconclusive(f"{path.name} did not receive the last operation")
                time.sleep(0.1)

    def data_checksum(self, which):
        out = subprocess.run([self.o.aof, "debug", f"{which}.aof"], cwd=self.dir, text=True,
                             stdin=subprocess.DEVNULL, capture_output=True, timeout=60).stdout
        return re.search(r"Data checksum chain: (\d+)", out).group(1)

    def run(self, pool):
        began = time.monotonic()
        count = self.o.replicas
        list(pool.map(lambda entry: self.format(*entry),
                      [("source", 0, 1)] + [("recovered", i, count) for i in range(count)]))
        a = pool.submit(self.start, "source", "normal", 1, lambda i: ["--aof-file=source.aof"])
        b = pool.submit(self.start, "recovered", "recovery", count,
                        lambda i: ["--aof-recovery", f"--aof-file=recovered_{i}.aof"])
        (source, source_addresses), (recovered, recovered_addresses) = a.result(), b.result()

        self.populate(source_addresses)
        accounts_source, transfers_source = self.snapshot(source_addresses)
        self.stop(source)

        self.recover(recovered_addresses)
        self.wait_until_settled(count)
        self.stop(recovered)

        log_source = aof_operations(self.dir / "source.aof")
        log_recovered = aof_operations(self.dir / "recovered_0.aof")
        shown = lambda log: " ".join(f"{op}:{name}" for op, name, _ in log
                                     if name in ("create_accounts", "create_transfers", "pulse"))
        say(self.name, f"log of the source cluster:    {shown(log_source)}")
        say(self.name, f"log of the recovered cluster: {shown(log_recovered)}")
        sums = [self.data_checksum("source"), self.data_checksum("recovered_0")]
        say(self.name, f"`aof debug` data checksums of the two logs: "
                       f"{'equal' if sums[0] == sums[1] else 'DIFFERENT'} {sums}")

        recovered, recovered_addresses = self.start("recovered", "normal", count)
        self.wait_until_no_holds(recovered_addresses, "recovered")
        accounts_recovered, transfers_recovered = self.snapshot(recovered_addresses)
        retry = self.write(recovered_addresses, "create_transfers id=102 debit_account_id=2"
                                           " credit_account_id=3 amount=100 ledger=700 code=10")
        say(self.name, f"recovered cluster, normal mode, no holds left: "
                       f"resubmitting transfer 102 returns {retry[0]}")
        self.stop(recovered)

        differences = []
        for i in sorted(transfers_source):
            want, got = transfers_source[i], transfers_recovered.get(i)
            if got is None:
                differences.append(f"transfer {i}: source amount={want['amount']}, "
                                   f"recovered: MISSING")
            elif got != want:
                differences.append(f"transfer {i}: source amount={want['amount']}, "
                                   f"recovered: amount={got['amount']}")
        balance = lambda a: (f"debits_posted={a['debits_posted']} "
                             f"credits_posted={a['credits_posted']}")
        for i in sorted(accounts_source):
            if accounts_source[i] != accounts_recovered.get(i):
                differences.append(f"account {i}: source {balance(accounts_source[i])}, "
                                   f"recovered: {balance(accounts_recovered[i])}")
        say(self.name, "\n".join(["DIFFERENCES:"] + ["  " + d for d in differences])
            if differences else
            f"recovered cluster equals the source ({len(accounts_source)} accounts, "
            f"{len(transfers_source)} transfers)")
        say(self.name, f"finished in {time.monotonic() - began:.0f}s")
        return differences

    def cleanup(self):
        for process in self.processes:
            if process.poll() is None:
                process.kill()
                process.wait()
        for data_file in self.dir.glob("*.tigerbeetle"):
            data_file.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tigerbeetle", default=str(BIN / "tigerbeetle"))
    parser.add_argument("--aof", default=str(BIN / "aof"))
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--controls", type=int, default=1)
    parser.add_argument("--replicas", type=int, default=1, help="size of the recovered cluster")
    parser.add_argument("--recover-timeout", type=float, default=30)
    parser.add_argument("--workdir", help="keep logs and AOF files here (default: temporary)")
    options = parser.parse_args()

    root = pathlib.Path(options.workdir or tempfile.mkdtemp(prefix="aof_recover_")).resolve()
    names = ([(f"expiry-{i + 1}", "expiry") for i in range(options.trials)] +
             [(f"control-{i + 1}", "void") for i in range(options.controls)])
    for name, _ in names:
        shutil.rmtree(root / name, ignore_errors=True)
        (root / name).mkdir(parents=True)

    def one(entry):
        name, release_by = entry
        trial = Trial(options, name, release_by, root / name)
        try:
            with concurrent.futures.ThreadPoolExecutor(4) as pool:
                return release_by, trial.run(pool)
        except Inconclusive as error:
            say(name, f"INCONCLUSIVE: {error}")
            return release_by, None
        finally:
            trial.cleanup()

    with concurrent.futures.ThreadPoolExecutor(len(names)) as pool:
        results = list(pool.map(one, names))

    if not options.workdir:
        shutil.rmtree(root, ignore_errors=True)
    count = lambda kind, test: sum(1 for k, d in results if k == kind and test(d))
    print(f"\nholds released by expiry: {count('expiry', bool)}/{options.trials} recovered clusters "
          f"differ from their source, {count('expiry', lambda d: d is None)} inconclusive")
    print(f"control, holds voided:    {count('void', bool)}/{options.controls} recovered clusters "
          f"differ from their source, {count('void', lambda d: d is None)} inconclusive")
    if any(d is None for _, d in results):
        return 2
    return 1 if any(d for _, d in results) else 0


if __name__ == "__main__":
    sys.exit(main())
