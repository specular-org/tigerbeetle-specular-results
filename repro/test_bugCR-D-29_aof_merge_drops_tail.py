#!/usr/bin/env python3
"""
`aof merge` drops every entry after one damaged `size` field and still exits 0.

Everything here is the unmodified TigerBeetle server, its bundled clients (`tigerbeetle benchmark`,
`tigerbeetle repl`) and the unmodified `aof` tool. Nothing in the server or in an AOF is edited,
except in the part called `bitflip`, which flips single bits in a copy of an AOF.

Parts (all of them run in parallel by default):

  single   One replica. The volume that holds the AOF fills up, the server stops in the middle of an
           entry. Space is freed, the server restarts and keeps serving. Then: `aof merge`, and
           `aof recover` into a new cluster. The amount of free space is chosen so that the entry is
           cut in front of its size field; `sweep` measures how often that happens by itself.
  cluster  The same with three replicas. Their AOFs are identical, so volumes of equal size fill up
           at the same byte. Merges two AOFs (the documented minimum) and all three.
  sweep    The `single` crash and restart for 33 consecutive amounts of free space. This visits every
           possible cut position of a 528-byte entry (one transfer per request) exactly once.
  bitflip  Flips one bit at a time in the 16 + 256 bytes in front of the body of one entry, and
           merges the result with a second AOF that has an intact copy of that entry.

Usage:

  python3 test_bugCR-D-29_aof_merge_drops_tail.py [--out DIR] [part ...]

  TB_BIN     server and client binary
  AOF_BIN    unmodified aof tool
  AOF_FIXED  optional: aof tool with the suggested fix, used only for an extra control

Build commands (commit aea893f0298328321d57015d84717082358c2d2d, Zig 0.16.0, a clone with tags):

  zig/zig build install -Drelease          # ./tigerbeetle
  zig/zig build aof -Drelease -- --help    # .zig-cache/o/*/aof

It needs Linux with unprivileged user namespaces: the small volumes are tmpfs mounts in a private
namespace, so no root is needed and nothing is left behind.

Exit code: 0 if the defect was reproduced in every selected part, 1 otherwise.
"""
import argparse
import concurrent.futures as futures
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time

DEFAULTS = "/mnt/run/tmp/crd29"
TB = os.environ.get("TB_BIN", DEFAULTS + "/out-server/bin/tigerbeetle")
AOF = os.environ.get("AOF_BIN", DEFAULTS + "/aof-release")
AOF_FIXED = os.environ.get("AOF_FIXED", "")

PAGE = 4096
MAGIC = (0xBCD8D3FEE406119ED192C4F4C4FC82).to_bytes(16, "little")
HEADER = 256
SIZE_AT = 16 + 96  # Offset of Header.Prepare.size in an AOF entry.
OP_AT = 16 + 224
OPERATION_AT = 16 + 252
PARTS = ("single", "cluster", "sweep", "bitflip")
START = time.time()


def say(part, *text):
    print("[%5.1fs] %-8s" % (time.time() - START, part), *text, flush=True)


# --- Reading AOFs (only to describe them; every verdict comes from the aof tool itself) -----------


def segments(data):
    """Split at the magic numbers: (offset, length, size field or None, op or None, complete)."""
    out, offset = [], 0
    while offset < len(data):
        end = data.find(MAGIC, offset + 16)
        end = len(data) if end < 0 else end
        have = end - offset
        size = struct.unpack_from("<I", data, offset + SIZE_AT)[0] if offset + SIZE_AT + 4 <= len(data) else None
        # A piece that is shorter than a header is never complete, whatever the bytes behind it say.
        whole_header = have >= 16 + HEADER
        op = struct.unpack_from("<Q", data, offset + OP_AT)[0] if whole_header else None
        out.append((offset, have, size, op, whole_header and have == 16 + size))
        offset = end
    return out


def ops(path):
    with open(path, "rb") as f:
        return {s[3] for s in segments(f.read()) if s[4]}


def merge(tool, cwd, inputs, name):
    """Run `aof merge` in its own directory, return (exit code, stdout, ops in prepared.aof)."""
    directory = os.path.join(cwd, "merge-" + name)
    os.makedirs(directory)
    run = subprocess.run([tool, "merge", "--"] + inputs, cwd=directory, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    with open(directory + "/merge.log", "wb") as f:
        f.write(run.stdout + run.stderr)
    prepared = directory + "/prepared.aof"
    merged = ops(prepared) if os.path.exists(prepared) else set()
    return run.returncode, run.stdout.decode(), merged


# --- Processes ------------------------------------------------------------------------------------


class Replica:
    def __init__(self, directory, template, name, index=0, addresses="0", volume_free=None):
        self.directory, self.name, self.index, self.addresses = directory, name, index, addresses
        self.data = "%s/%s.tigerbeetle" % (directory, name)
        self.runs = 0
        self.process = None
        subprocess.run(["cp", "--sparse=always", template, self.data], check=True)
        if volume_free is None:
            self.volume = directory
        else:
            # A real, small filesystem. `other-files` stands for whatever else fills the volume.
            self.volume = "%s/volume-%s" % (directory, name)
            os.mkdir(self.volume)
            subprocess.run(["mount", "-t", "tmpfs", "-o", "size=64m", "tmpfs", self.volume], check=True)
            with open(self.volume + "/other-files", "wb") as f:
                f.write(b"\0" * (64 * 1024 * 1024 - volume_free))
            assert os.statvfs(self.volume).f_bavail * PAGE == volume_free
        self.aof = "%s/%s.aof" % (self.volume, name)

    def start(self, *flags):
        self.runs += 1
        self.log = "%s/%s-run%d.log" % (self.directory, self.name, self.runs)
        self.process = subprocess.Popen(
            [TB, "start", "--development", "--experimental", "--addresses=" + self.addresses,
             "--aof-file=" + self.aof, *flags, self.data],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=open(self.log, "wb"))
        if self.addresses == "0":
            self.port = self.process.stdout.readline().decode().strip()
            assert self.port, open(self.log).read()[-800:]
        return self

    def alive(self):
        return self.process.poll() is None

    def stop(self):
        self.process.kill()
        self.process.wait()

    def free_space(self):
        os.unlink(self.volume + "/other-files")

    def panic(self):
        return [line for line in open(self.log, errors="replace") if "panic" in line][-1].strip()


def benchmark(addresses, transfers, batch, seed, log, stop_when=lambda: False, timeout=60):
    """The bundled load client. It asserts that every single account and transfer was `created`."""
    client = subprocess.Popen(
        [TB, "benchmark", "--addresses=" + addresses, "--account-count=2", "--query-count=0",
         "--transfer-count=%d" % transfers, "--transfer-batch-count=%d" % batch, "--seed=%d" % seed],
        stdin=subprocess.DEVNULL, stdout=open(log, "wb"), stderr=subprocess.STDOUT)
    deadline = time.time() + timeout
    while client.poll() is None:
        if stop_when() or time.time() > deadline:
            client.kill()
            client.wait()
            return None
        time.sleep(0.01)
    return client.returncode


def repl(addresses, command):
    run = subprocess.run([TB, "repl", "--cluster=0", "--addresses=" + addresses, "--command=" + command],
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         timeout=30, check=True)
    return run.stdout.decode()


def accounts(addresses):
    """{account id: debits_posted} as any client sees it."""
    text = repl(addresses, "query_accounts limit=100")
    return dict(zip(re.findall(r'"id": "(\d+)"', text), map(int, re.findall(r'"debits_posted": "(\d+)"', text))))


def recover(directory, templates, prepared, name):
    """`aof recover` a merged AOF into a new cluster, restart it normally, and ask it for its accounts."""
    replica = Replica(directory, templates[1], name).start("--aof-recovery")
    subprocess.run([AOF, "recover", "--cluster=0", "--addresses=" + replica.port, prepared],
                   check=True, timeout=60, stdin=subprocess.DEVNULL,
                   stdout=open(os.path.dirname(prepared) + "/recover.log", "wb"), stderr=subprocess.STDOUT)
    replica.stop()
    replica.start()
    result = accounts(replica.port)
    replica.stop()
    return result


def format_template(ram, count, index=0):
    path = "%s/template-%d-of-%d.tigerbeetle" % (ram, index, count)
    subprocess.run([TB, "format", "--development", "--cluster=0", "--replica=%d" % index,
                    "--replica-count=%d" % count, path], check=True, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return path


def torn_entry(path):
    """The only incomplete entry of an AOF, and what the reader finds where its size should be."""
    data = open(path, "rb").read()
    torn = [s for s in segments(data) if not s[4]]
    return data, (torn[0] if torn else None)


# --- Parts ----------------------------------------------------------------------------------------


def part_single(ram, out, templates):
    directory = ram + "/single"
    os.makedirs(directory)
    say("single", "1 replica, 116 KiB free on the AOF volume, one transfer per request")
    replica = Replica(directory, templates[1], "r0", volume_free=116 * 1024).start()
    benchmark(replica.port, 1000, 1, 1, directory + "/client1.log", lambda: not replica.alive())
    assert not replica.alive(), "the volume did not fill up"
    replica.process.wait()
    before = os.path.getsize(replica.aof)
    say("single", "server stopped: %s" % replica.panic())

    replica.free_space()
    replica.start()
    say("single", "space freed, server restarted on the same files, AOF was %d bytes" % before)
    code = benchmark(replica.port, 100000, 200, 2, directory + "/client2.log")
    assert code == 0, open(directory + "/client2.log").read()[-800:]
    repl(replica.port, "create_accounts id=1 code=10 ledger=700, id=2 code=10 ledger=700")
    repl(replica.port, "create_transfers id=1 debit_account_id=1 credit_account_id=2 amount=1_000_000 ledger=700 code=10")
    original = accounts(replica.port)
    replica.stop()
    say("single", "after the restart: 100000 transfers in 500 requests acknowledged, "
                  "then transfer id=1 (1000000 from account 1 to 2)")

    aof = out + "/single-r0.aof"
    shutil.copy(replica.aof, aof)
    data, torn = torn_entry(aof)
    present = ops(aof)
    say("single", "AOF: %d bytes, incomplete entry at %d has %d bytes, %d intact bytes follow; "
                  "size field reads %d" % (len(data), torn[0], torn[1], len(data) - torn[0] - torn[1], torn[2]))
    say("single", "AOF holds a complete copy of ops 1..%d (%d distinct)" % (max(present), len(present)))

    code, text, merged = merge(AOF, out, [aof], "single")
    for line in text.splitlines():
        say("single", "  | " + line)
    say("single", "aof merge: exit code %d, prepared.aof has ops 1..%d, %d of %d ops missing" % (
        code, max(merged), len(present - merged), len(present)))

    # Control: the same bytes without the incomplete entry, same unmodified tool.
    cut = out + "/single-r0-without-torn-bytes.aof"
    with open(cut, "wb") as f:
        f.write(data[:torn[0]] + data[torn[0] + torn[1]:])
    control_code, _, control = merge(AOF, out, [cut], "single-control")
    say("single", "control, same file minus the %d torn bytes: exit code %d, ops 1..%d, %d missing" % (
        torn[1], control_code, max(control), len(present - control)))

    with futures.ThreadPoolExecutor() as pool:
        lost = pool.submit(recover, directory, templates, out + "/merge-single/prepared.aof", "recovered")
        kept = pool.submit(recover, directory, templates, out + "/merge-single-control/prepared.aof", "recovered-control")
        lost, kept = lost.result(), kept.result()
    say("single", "original cluster:   %d accounts, sum of debits %d, account 1 debits %s" % (
        len(original), sum(original.values()), original.get("1")))
    say("single", "recovered cluster:  %d accounts, sum of debits %d, account 1 debits %s" % (
        len(lost), sum(lost.values()), lost.get("1", "NOT FOUND")))
    say("single", "recovered, control: %d accounts, sum of debits %d, account 1 debits %s" % (
        len(kept), sum(kept.values()), kept.get("1", "NOT FOUND")))
    if AOF_FIXED:
        fixed_code, _, fixed = merge(AOF_FIXED, out, [aof], "single-fixed")
        say("single", "fixed tool, original file: exit code %d, ops 1..%d, %d missing" % (
            fixed_code, max(fixed), len(present - fixed)))
        assert fixed_code == 0 and fixed == present
    assert control_code == 0 and control == present and kept == original, "control failed"
    return code == 0 and len(present - merged) > 0 and lost != original


def part_cluster(ram, out, templates):
    directory = ram + "/cluster"
    os.makedirs(directory)
    sockets = [socket.socket() for _ in range(3)]
    for s in sockets:
        s.bind(("127.0.0.1", 0))
    addresses = ",".join("127.0.0.1:%d" % s.getsockname()[1] for s in sockets)
    for s in sockets:
        s.close()
    say("cluster", "3 replicas, 116 KiB free on each AOF volume, one transfer per request")
    replicas = [Replica(directory, templates[(3, i)], "r%d" % i, i, addresses, 116 * 1024).start() for i in range(3)]
    try:
        down = lambda n: sum(not r.alive() for r in replicas) >= n
        benchmark(addresses, 1000, 1, 1, directory + "/client1.log", lambda: down(2))
        assert down(2), "two volumes should have filled up"
        first = [r for r in replicas if not r.alive()]
        say("cluster", "stopped: " + "; ".join("r%d %s" % (r.index, r.panic().split("panic: ")[1]) for r in first))
        for r in first:
            r.free_space()
            r.start()
        say("cluster", "space freed on those two volumes and both restarted")
        # The third volume is still full, so the third replica stops as soon as it commits that op.
        third = next(r for r in replicas if r not in first)
        deadline = time.time() + 30
        while third.alive() and time.time() < deadline:
            time.sleep(0.02)
        assert not third.alive(), "the third volume should have filled up"
        say("cluster", "stopped: r%d %s; space freed and restarted" % (third.index, third.panic().split("panic: ")[1]))
        third.free_space()
        third.start()
        code = benchmark(addresses, 20000, 200, 2, directory + "/client2.log")
        assert code == 0, open(directory + "/client2.log").read()[-800:]
        say("cluster", "after the restarts: 20000 transfers in 100 requests acknowledged")
        # Let the backups commit the last op as well.
        last = max(max(ops(r.aof)) for r in replicas)
        deadline = time.time() + 15
        while time.time() < deadline and any(last not in ops(r.aof) for r in replicas):
            time.sleep(0.1)
    finally:
        for r in replicas:
            r.stop()
    aofs = []
    for r in replicas:
        aofs.append("%s/cluster-r%d.aof" % (out, r.index))
        shutil.copy(r.aof, aofs[-1])
        data, torn = torn_entry(aofs[-1])
        say("cluster", "r%d.aof: %d bytes, incomplete entry at %d has %d bytes, holds ops 1..%d (%d distinct)" % (
            r.index, len(data), torn[0], torn[1], max(ops(aofs[-1])), len(ops(aofs[-1]))))
    present = set().union(*map(ops, aofs))
    results = []
    for name, inputs in (("two", aofs[:2]), ("three", aofs)):
        code, text, merged = merge(AOF, out, inputs, "cluster-" + name)
        say("cluster", "aof merge of %s AOFs: exit code %d, ops 1..%d, %d of %d ops missing" % (
            name, code, max(merged), len(present - merged), len(present)))
        results.append(code == 0 and len(present - merged) > 0)
    if AOF_FIXED:
        code, _, fixed = merge(AOF_FIXED, out, aofs[:2], "cluster-fixed")
        say("cluster", "fixed tool, two AOFs: exit code %d, ops 1..%d, %d missing" % (code, max(fixed), len(present - fixed)))
        assert code == 0 and fixed == present
    return all(results)


def sweep_trial(ram, out, templates, pages):
    directory = "%s/sweep-%d" % (ram, pages)
    os.makedirs(directory)
    replica = Replica(directory, templates[1], "r0", volume_free=pages * PAGE).start()
    benchmark(replica.port, 1000, 1, 1, directory + "/client1.log", lambda: not replica.alive())
    assert not replica.alive()
    replica.free_space()
    replica.start()
    assert benchmark(replica.port, 2000, 100, 2, directory + "/client2.log") == 0
    replica.stop()
    aof = "%s/sweep-%02d.aof" % (out, pages)
    shutil.copy(replica.aof, aof)
    data, torn = torn_entry(aof)
    present = ops(aof)
    code, _, merged = merge(AOF, out, [aof], "sweep-%02d" % pages)
    fixed_ok = None
    if AOF_FIXED:
        fixed_code, _, fixed = merge(AOF_FIXED, out, [aof], "sweep-fixed-%02d" % pages)
        fixed_ok = fixed_code == 0 and fixed == present
    subprocess.run(["umount", replica.volume], check=True)
    shutil.rmtree(directory)
    return pages, torn[1] if torn else 0, code, len(present - merged), len(present), fixed_ok


def part_sweep(ram, out, templates):
    sizes = range(4, 37)
    with futures.ThreadPoolExecutor(8) as pool:
        rows = list(pool.map(lambda pages: sweep_trial(ram, out, templates, pages), sizes))
    lost = [r for r in rows if r[3] > 0]
    for pages, cut, code, missing, total, _ in lost:
        say("sweep", "%3d KiB free: entry cut after %3d bytes, exit code %d, %d of %d ops missing" % (
            pages * 4, cut, code, missing, total))
    say("sweep", "entries lost in %d of %d runs; cut positions seen: %d different, %d..%d bytes; positions that lose entries: %s" % (
        len(lost), len(rows), len({r[1] for r in rows}), min(r[1] for r in rows), max(r[1] for r in rows),
        sorted(r[1] for r in lost)))
    say("sweep", "exit codes: %s" % sorted({r[2] for r in rows}))
    if AOF_FIXED:
        say("sweep", "fixed tool recovers everything in %d of %d runs" % (sum(bool(r[5]) for r in rows), len(rows)))
    return bool(lost) and all(r[2] == 0 for r in rows)


def part_bitflip(ram, out, templates):
    directory = ram + "/bitflip"
    os.makedirs(directory)
    replica = Replica(directory, templates[1], "r0").start()
    assert benchmark(replica.port, 40000, 100, 1, directory + "/client.log") == 0
    replica.stop()
    data = open(replica.aof, "rb").read()
    entries = segments(data)
    victim = len(entries) // 4
    offset = entries[victim][0]
    # The second AOF is from a replica that went away early, but it has the damaged entry.
    second = out + "/bitflip-second.aof"
    with open(second, "wb") as f:
        f.write(data[:entries[victim + 10][0]])
    everything = {s[3] for s in entries}
    say("bitflip", "AOF with %d entries, %d bytes; one bit flipped in entry %d (%d bytes follow it)" % (
        len(entries), len(data), victim, len(data) - entries[victim + 1][0]))

    def flip(tool, position, bit):
        work = tempfile.mkdtemp(dir=directory)
        damaged = bytearray(data)
        damaged[offset + position] ^= 1 << bit
        with open(work + "/damaged.aof", "wb") as f:
            f.write(damaged)
        code, _, merged = merge(tool, work, [work + "/damaged.aof", second], "flip")
        shutil.rmtree(work)
        return position, bit, code, len(everything - merged)

    in_size = [(SIZE_AT + bit // 8, bit % 8) for bit in range(32)]
    elsewhere = [(p, p % 8) for p in range(16 + HEADER) if not SIZE_AT <= p < SIZE_AT + 4]
    with futures.ThreadPoolExecutor(16) as pool:
        size_rows = list(pool.map(lambda f: flip(AOF, *f), in_size))
        other_rows = list(pool.map(lambda f: flip(AOF, *f), elsewhere))
        fixed_rows = list(pool.map(lambda f: flip(AOF_FIXED, *f), in_size)) if AOF_FIXED else []
    lost = [r for r in size_rows if r[3]]
    say("bitflip", "size field:       entries lost for %d of 32 bits (bits %s), %s of %d entries each, exit codes %s" % (
        len(lost), ",".join(str((r[0] - SIZE_AT) * 8 + r[1]) for r in lost), sorted({r[3] for r in lost}),
        len(everything), sorted({r[2] for r in lost})))
    say("bitflip", "all other bytes:  entries lost for %d of %d flips, exit codes %s" % (
        sum(bool(r[3]) for r in other_rows), len(other_rows), sorted({r[2] for r in other_rows})))
    if AOF_FIXED:
        say("bitflip", "fixed, size field: entries lost for %d of 32 bits" % sum(bool(r[3]) for r in fixed_rows))
    return bool(lost) and all(r[2] == 0 for r in lost) and not any(r[3] for r in other_rows)


# --- Main -----------------------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("parts", nargs="*", metavar="part")
    parser.add_argument("--out", help="directory for AOFs and logs (default: a new temporary directory)")
    args = parser.parse_args()
    parts = args.parts or list(PARTS)
    assert set(parts) <= set(PARTS), parts

    if os.environ.get("AOF_TEST_NAMESPACE") != "1":
        out = os.path.abspath(args.out or tempfile.mkdtemp(prefix="aof-merge-"))
        os.makedirs(out, exist_ok=True)
        assert not os.listdir(out), "%s is not empty" % out
        os.environ["AOF_TEST_NAMESPACE"] = "1"
        # A private mount and PID namespace: no root needed, and nothing outlives this script.
        os.execvp("unshare", ["unshare", "--user", "--map-root-user", "--mount", "--pid", "--fork", "--kill-child",
                              "--mount-proc", sys.executable, os.path.abspath(__file__), "--out", out, *parts])

    print("server: %s" % subprocess.run([TB, "version"], capture_output=True).stdout.decode().strip())
    for binary in filter(None, (TB, AOF, AOF_FIXED)):
        print("sha256: %s" % subprocess.check_output(["sha256sum", binary]).decode().strip())
    print("output: %s" % args.out, flush=True)
    ram = args.out + "/ram"
    os.mkdir(ram)
    subprocess.run(["mount", "-t", "tmpfs", "-o", "size=48g", "tmpfs", ram], check=True)
    with futures.ThreadPoolExecutor(4) as pool:
        jobs = {1: pool.submit(format_template, ram, 1)}
        if "cluster" in parts:
            jobs.update({(3, i): pool.submit(format_template, ram, 3, i) for i in range(3)})
        templates = {key: job.result() for key, job in jobs.items()}
    say("setup", "data files formatted")
    with futures.ThreadPoolExecutor(len(parts)) as pool:
        jobs = {part: pool.submit(globals()["part_" + part], ram, args.out, templates) for part in parts}
        results = {}
        for part, job in jobs.items():
            try:
                results[part] = "REPRODUCED" if job.result() else "not reproduced"
            except Exception as error:  # Report every part, then fail.
                results[part] = "ERROR %s: %s" % (type(error).__name__, error)
    print()
    for part, result in results.items():
        print("%-8s %s" % (part, result))
    print("total %.0f s" % (time.time() - START), flush=True)
    return 0 if all(r == "REPRODUCED" for r in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
