#!/usr/bin/env python3
"""A healthy replica stops when it receives a prepare from a larger cluster with the same cluster ID.

Cluster A has one replica. Cluster B has three, and its third replica is down. A listens on the
address that B's --addresses list still gives for that third replica. Both clusters were formatted
with --cluster=0, the ID used throughout the TigerBeetle guides.

Public interface only: official, unmodified binaries, their command line, and the official CLI
client. Nothing is injected, delayed, proxied or patched.

  reproduce-1..3  B's primary is replica 1, so its prepares say replica=1. A has only replica 0.
  reproduce-full  the same, and B's clients also use B's full list, which includes A's address.
  control-own-id  the same as reproduce, but A has its own cluster ID.
  control-idle    the same, but nobody writes to B, so A gets pings and commit heartbeats only.
  related-index0  the same, but B's primary is replica 0, an index that exists in A.
Optional, if A's binary was built from source in $CRD44_DIR/fix (see SOURCE below):
  source-base     the same as reproduce, with A on an unmodified build of the affected commit.
  source-fixed    the same, with A on that commit plus evidence/foreign-prepare-fix.patch.
  fixed-index0    the same as related-index0, with the patched build.

Usage: test_bugCR-D-44_foreign_prepare_stops_replica.py [scenario ...]     (default: all)
Needs the official 0.18.2 Linux binaries: $CRD44_DIR/dl/0.18.2/tigerbeetle, and the debug asset of
the same release in dl/0.18.2-debug for stack traces. Data files live in /dev/shm while it runs.
Exit status: 0 if A stopped at the expected line in every reproduce-* start and in no control run.
"""
import atexit, itertools, json, os, random, re, shutil, signal, socket, subprocess, sys, tempfile, threading, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BASE = Path(os.environ.get("CRD44_DIR", Path(__file__).resolve().parent.parent / "confirmation" / "CR-D-44"))
RELEASE, DEBUG = (BASE / "dl" / v / "tigerbeetle" for v in ("0.18.2", "0.18.2-debug"))
# zig build -Drelease -Dconfig-release=0.18.2 -Dconfig-release-client-min=0.16.4 --prefix fix/out-<name>
SOURCE = {v: BASE / "fix" / f"out-{v}" / "bin" / "tigerbeetle" for v in ("base", "patched")}
LOGS = BASE / "evidence" / "foreign-prepare-logs"
SITE = "vsr/replica.zig:1777"                      # assert(message.header.replica < self.node_count)
SHM, CHILDREN = Path(tempfile.mkdtemp(prefix="crd44-", dir="/dev/shm")), []


def cleanup():
    for p in CHILDREN:
        if p.poll() is None: p.kill()
    shutil.rmtree(SHM, ignore_errors=True)
atexit.register(cleanup)
signal.signal(signal.SIGTERM, lambda *_: (cleanup(), os._exit(143)))

PORTS, PORT_LOCK = set(), threading.Lock()
def free_ports(n):
    """Ports that no other scenario of this run gets, below the range the kernel uses for clients."""
    got = []
    with PORT_LOCK:
        while len(got) < n:
            port = random.randrange(20000, 32000)
            if port in PORTS: continue
            PORTS.add(port)
            with socket.socket() as s:
                try: s.bind(("127.0.0.1", port))
                except OSError: continue
            got.append(port)
    return got

def wait(what, check, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        if (v := check()) is not None and v is not False: return v
        time.sleep(0.05)
    raise TimeoutError(f"timed out after {timeout}s: {what}")


class Replica:
    def __init__(self, scenario, name, cluster, index, count, addresses):
        self.data, self.log, self.name = SHM / f"{scenario}-{name}.tigerbeetle", LOGS / scenario, name
        self.addresses, self.starts, self.p = ",".join(map(str, addresses)), 0, None
        self.log.mkdir(parents=True, exist_ok=True)
        subprocess.run([RELEASE, "format", f"--cluster={cluster}", f"--replica={index}", f"--replica-count={count}",
                        "--development", self.data], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    def start(self, binary=RELEASE):
        self.starts += 1; self.path = self.log / f"{self.name}.{self.starts}.log"
        self.p = subprocess.Popen([binary, "start", f"--addresses={self.addresses}", "--development", "--cache-grid=256MiB",
                                   self.data], stdin=subprocess.DEVNULL, stdout=open(self.path, "wb"), stderr=subprocess.STDOUT)
        CHILDREN.append(self.p)
        wait(f"{self.name} listening", lambda: "listening on" in self.text() or self.p.poll() is not None)
        if "listening on" not in self.text(): raise RuntimeError(f"{self.name} did not start: {self.text()[-200:]}")
    def text(self): return self.path.read_text(errors="replace")
    def stop(self): self.p.kill(); self.p.wait()
    def alive(self): return self.p.poll() is None

def client(cluster, addresses, command, timeout=10):
    """The official CLI client: one short-lived session per call. Returns its output, or None."""
    p = subprocess.Popen([RELEASE, "repl", f"--cluster={cluster}", f"--addresses={','.join(map(str, addresses))}",
                          f"--command={command}"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    CHILDREN.append(p)
    try: output, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired: p.kill(); p.communicate(); return None
    return output if p.returncode == 0 else None

VIEW = re.compile(r"transition_to_normal_from_view_change_status: view=(\d+)")
def view_of(replicas): return max([int(v) for r in replicas for v in VIEW.findall(r.text())] or [0])


def scenario(name, a_cluster=0, primary=1, writers=4, full_list=False, a_binaries=(RELEASE, DEBUG), starts=4, watch=60):
    pa, p0, p1 = free_ports(3); b_list = [p0, p1, pa]; out = dict(a_runs=[])
    a = Replica(name, "a", a_cluster, 0, 1, [pa])
    b = [Replica(name, f"b{i}", 0, i, 3, b_list) for i in (0, 1)]
    done, written, lock = threading.Event(), itertools.count(1), threading.Lock(); acked = []
    b_clients, threads = b_list if full_list else b_list[:2], []
    try:
        # A works on its own and has data.
        a.start(); assert client(a_cluster, [pa], "create_accounts id=1 code=1 ledger=1;"); a.stop()
        # B works with two of its three replicas. Restart its primary until the wanted replica leads.
        for r in b: r.start()
        assert client(0, b_list[:2], "create_accounts id=1 code=1 ledger=1;", 60)
        while (view := view_of(b)) % 3 != primary:
            leader = b[view % 3] if view % 3 < 2 else None
            if leader: leader.stop(); time.sleep(0.5); leader.start()
            wait("view change in B", lambda: view_of(b) > view, 90)
        out["b_primary"] = primary
        def write():                               # B's own clients: one new session and account at a time
            while not done.is_set():
                with lock: n = next(written) + 1
                if client(0, b_clients, f"create_accounts id={n} code=1 ledger=1;", 10):
                    with lock: acked.append(1)
        for _ in range(writers): threads.append(threading.Thread(target=write, daemon=True)); threads[-1].start()

        for k in range(starts):                    # what a supervisor does: start A again after it stopped
            binary = a_binaries[k % len(a_binaries)]
            a.start(binary); t0, before, served, over = time.time(), len(acked), [], threading.Event()
            def use():                             # A's own client, all the time
                while a.alive() and not over.is_set(): served.append(bool(client(a_cluster, [pa], "lookup_accounts id=1;", 3)))
            user = threading.Thread(target=use, daemon=True); user.start()
            while a.alive() and time.time() - t0 < watch: time.sleep(0.02)
            seconds, text = time.time() - t0, a.text(); over.set(); user.join()
            run = dict(binary=str(binary.relative_to(BASE)), stopped=not a.alive(), exit=a.p.poll(), watched_s=round(seconds, 1),
                       own_client_calls_served=sum(served), writes_acked_by_b=len(acked) - before,
                       connections_dropped_as_misdirected=text.count("terminating connection: invalid misdirected"),
                       connections_dropped_for_cluster_id=text.count("terminating connection: invalid header_cluster"),
                       panic=next((l for l in text.splitlines() if "panic" in l), None),
                       stack=re.findall(r"src/((?:vsr/)?\w+\.zig:\d+)", text.partition("panic")[2])[:4])
            out["a_runs"].append(run)
            if a.alive(): a.stop(); break          # it survived the whole time; no need to repeat
            if k == 0: out["own_client_after_the_stop"] = client(a_cluster, [pa], "lookup_accounts id=1;", 5) or "no answer in 5 s"
        out["b_replicas_stopped"] = [r.name for r in b if not r.alive()]
        done.set()
        for r in b: r.stop()
        # Without B, does A come back with its data?
        a.start(); reply = client(a_cluster, [pa], "lookup_accounts id=1;") or ""
        out["a_after_b_is_gone"] = "running, account 1 found" if a.alive() and re.search(r'"?id"?\s*[:=]\s*"?1"?', reply) else reply[-300:]
        return out
    finally:
        done.set()
        for t in threads: t.join()                 # leave no client behind that could reach another cluster
        for r in [a, *b]:
            if r.p and r.alive(): r.stop()
            r.data.unlink(missing_ok=True)

SCENARIOS = {
    **{f"reproduce-{k}": dict() for k in (1, 2, 3)},
    "reproduce-full": dict(full_list=True),
    "control-own-id": dict(a_cluster=1, watch=40),
    "control-idle": dict(writers=0, watch=40),
    "related-index0": dict(primary=0, watch=40),
}
if all(p.exists() for p in SOURCE.values()):
    SCENARIOS |= {
        "source-base": dict(a_binaries=(SOURCE["base"],), starts=2),
        "source-fixed": dict(a_binaries=(SOURCE["patched"],), watch=60),
        "fixed-index0": dict(a_binaries=(SOURCE["patched"],), primary=0, watch=40),
    }

def main():
    names = sys.argv[1:] or list(SCENARIOS)
    for n in names: shutil.rmtree(LOGS / n, ignore_errors=True)
    t0, results = time.time(), {}
    with ThreadPoolExecutor(5) as ex:              # at most 15 replicas at a time
        futures = {n: ex.submit(scenario, n, **SCENARIOS[n]) for n in names}
        for n, f in futures.items():
            try: results[n] = f.result()
            except Exception as e: results[n] = dict(error=f"{type(e).__name__}: {e}", a_runs=[])
            print(f"=== {n}\n{json.dumps(results[n], indent=1)}", flush=True)
    (BASE / "evidence" / "foreign-prepare-result.json").write_text(json.dumps(results, indent=1))
    print(f"\n=== summary ({time.time() - t0:.0f}s; logs: {LOGS})")
    for n, r in results.items():
        runs = r["a_runs"]; stopped = [x for x in runs if x["stopped"]]
        where = sorted({x["stack"][0] for x in stopped if x["stack"]})
        dropped = [sum(x[k] for x in runs) for k in ("connections_dropped_as_misdirected", "connections_dropped_for_cluster_id")]
        print(f"{n:15} A stopped in {len(stopped)}/{len(runs)} starts" + (f" at {', '.join(where)}" if where else "")
              + (f", after {', '.join(str(x['watched_s']) for x in stopped)} s" if stopped else "")
              + "".join(f", ran {x['watched_s']} s" for x in runs if not x["stopped"])
              + f"; dropped connections: {dropped[0]} misdirected, {dropped[1]} wrong cluster ID"
              + (f"  ERROR {r['error']}" if "error" in r else ""))
    def runs(prefix): return [x for n, r in results.items() if n.startswith(prefix) for x in r["a_runs"]]
    ok = all("error" not in r for r in results.values())
    ok &= all(x["exit"] == -signal.SIGABRT and x["stack"][:1] == ([SITE] if "debug" in x["binary"] else [])
              and x["panic"].endswith("panic: reached unreachable code") for x in runs("reproduce") + runs("source-base"))
    ok &= not any(x["stopped"] for x in runs("control") + runs("source-fixed"))
    ok &= all(x["connections_dropped_for_cluster_id"] for x in runs("control-own-id"))  # foreign messages did arrive
    ok &= all(x["connections_dropped_as_misdirected"] for x in runs("control-idle") + runs("source-fixed"))
    n = runs("reproduce"); sites = [x["stack"][0] for x in n if x["stack"]]
    print(f"reproduce-*: A stopped in {sum(x['stopped'] for x in n)}/{len(n)} starts; {sites.count(SITE)}/{len(sites)} stack traces end at {SITE}")
    print("RESULT:", "as claimed" if ok else "NOT as claimed"); sys.exit(not ok)
if __name__ == "__main__": main()
