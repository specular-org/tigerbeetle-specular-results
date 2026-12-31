#!/usr/bin/env python3
"""A replaced primary that can still send, but not receive, delays the next failover.

Six real `tigerbeetle start` processes and the real `tigerbeetle repl` client. The replicas reach
each other through TCP proxies in this script. A proxy only forwards, holds back or drops whole
messages: it never changes, repeats, reorders or invents one.

One trial:
  1. The cluster is idle. The primary A of view v and one client lose their links to the other
     replicas (both directions). The client, which already has a session, sends a request. Only A
     receives it, and prepares it as op P. The client then goes away. No other replica has op P.
  2. The other five replicas elect a new primary B.
  3. mode "stale": A's outgoing links work again, its incoming links stay broken.
     mode "mute":  nothing changes, A stays cut off in both directions (the control).
  4. B is killed (SIGKILL). The four survivors are exactly a view change quorum.
  5. Healthy clients keep sending requests. Measured: how long until one is answered.

In mode "stale" A keeps resending op P of the old view v. The survivors cannot use that prepare, but
on_prepare() counts it as a sign of life of the current primary before it looks at the view. While B
is alive it also forwards every copy that it receives from A to all others.

mode "fixed" is mode "stale" with a second server binary (--fixed-binary).

--outage says what happens to messages sent while a link is broken: "drop" loses them (as when the
connection breaks), "hold" delivers them all at once when the link works again (as a stalled relay).
With "hold" the failover is not delayed. There the burst makes the survivors suspect B while it is
still alive; the summary counts how often all four did.

Trials are paired: trial i of every mode kills B at the same time after its election. A trial whose
timing missed the plan is reported as invalid and is not counted.

Usage (about a minute):
  test_bugCR-D-21_stale_prepare_delays_failover.py --binary /path/to/tigerbeetle
"""
import argparse, asyncio, ctypes, datetime, json, multiprocessing, os, pty, random, re, shutil
import signal, socket, statistics, subprocess, sys, tempfile, time

N = 6
HEADER = 256
PREPARE, COMMIT, VIEW = 6, 9, 24
CLIENT_PERIOD, CLIENT_PATIENCE = 0.5, 5.0
WAIT_MAX = 75.0
HOLE, CLIENT = 63, N         # port offset of the black hole; index of the isolated client


def die_with_parent():
    ctypes.CDLL("libc.so.6").prctl(1, signal.SIGKILL)


def spawn(argv, out, stdin=subprocess.DEVNULL):
    return subprocess.Popen(argv, stdin=stdin, stdout=out, stderr=out,
                            start_new_session=True, preexec_fn=die_with_parent)


def make_template(binary, path):
    """One formatted data file per replica, stored sparse, copied for every trial."""
    os.makedirs(path)
    def one(r):
        full = f"{path}/full{r}"
        return subprocess.Popen(
            f"timeout -k 5s 60s '{binary}' format --cluster=0 --replica={r} --replica-count={N} "
            f"--development '{full}' >/dev/null 2>'{path}/format{r}.log' "
            f"&& cp --sparse=always '{full}' '{path}/{r}.tigerbeetle' && rm '{full}'",
            shell=True, stdin=subprocess.DEVNULL)
    if any(p.wait() for p in [one(r) for r in range(N)]):
        sys.exit("format failed, see " + path)


class Trial:
    def __init__(self, cfg):
        self.__dict__.update(cfg)
        self.cut = set()          # (source, destination) pairs whose messages are dropped
        self.messages = []        # (time, source, destination, command, view, op, dropped)
        self.sent = []            # prepares sent into a broken link: (time, source, command,
                                  # view, op)
        self.commits = {}         # source -> (view, commit)
        self.changed = asyncio.Event()
        self.servers, self.probes = {}, []

    # --- network -------------------------------------------------------------------------------
    async def pump(self, reader, writer, src, dst):
        try:
            while True:
                head = await reader.readexactly(HEADER)
                size = int.from_bytes(head[96:100], "little")
                view, command = int.from_bytes(head[104:108], "little"), head[114]
                body = await reader.readexactly(size - HEADER) if size > HEADER else b""
                op = int.from_bytes(head[224:232], "little") if command == PREPARE else None
                if (src, dst) in self.cut and command == PREPARE and src != CLIENT:
                    self.sent.append((time.time(), src, command, view, op))
                while self.outage == "hold" and (src, dst) in self.cut:
                    await asyncio.sleep(0.005)
                dropped = (src, dst) in self.cut
                if command in (PREPARE, VIEW):
                    self.messages.append((time.time(), src, dst, command, view, op, dropped))
                if command == COMMIT:
                    self.commits[src] = (view, int.from_bytes(head[184:192], "little"))
                self.changed.set()
                if not dropped:
                    writer.write(head + body)
                    await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            writer.close()

    async def link(self, i, j, reader, writer):
        """Process i (a replica, or the isolated client) opened a connection to replica j."""
        try:
            r2, w2 = await asyncio.open_connection("127.0.0.1", self.port + j)
        except OSError:
            writer.close()
            return
        await asyncio.gather(self.pump(reader, w2, i, j), self.pump(r2, writer, j, i))

    async def hole(self, reader, writer):
        try:
            while await reader.read(65536):
                pass
        except OSError:
            pass
        finally:
            writer.close()

    # --- processes -----------------------------------------------------------------------------
    def addresses(self, f):
        return "--addresses=" + ",".join(f"127.0.0.1:{f(r)}" for r in range(N))

    def client(self, reach, command, name):
        """The real client. It cannot reach the replicas that are not in `reach`."""
        out = open(f"{self.dir}/{name}.log", "wb")
        return spawn([self.binary, "repl", "--cluster=0", "--command=" + command,
                      self.addresses(lambda r: self.port + (r if r in reach else HOLE))], out)

    def interactive_client(self, address):
        """The real client in a terminal: it keeps its session and knows the current view."""
        self.terminal, terminal = pty.openpty()
        os.set_blocking(self.terminal, False)
        self.screen, self.queries = b"", 0
        process = spawn([self.binary, "repl", "--cluster=0", self.addresses(address)], terminal,
                        stdin=terminal)
        os.close(terminal)
        self.terminal_task = asyncio.create_task(self.be_a_terminal())
        return process

    async def be_a_terminal(self):
        """Answer the cursor position queries of the client (two per prompt), as a terminal does."""
        seen = 0
        while True:
            try:
                self.screen += os.read(self.terminal, 65536)
            except BlockingIOError:
                await asyncio.sleep(0.01)
            except OSError:
                return
            while (at := self.screen.find(b"\x1b[6n", seen)) >= 0:
                seen, self.queries = at + 4, self.queries + 1
                os.write(self.terminal, b"\x1b[1;1R" if self.queries % 2 else b"\x1b[50;200R")

    async def until(self, what, condition, limit):
        end = time.time() + limit
        while not (value := condition()):
            if time.time() > end:
                raise TimeoutError(what)
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), 0.02)
            except asyncio.TimeoutError:
                pass
        return value

    def log_times(self, replica, text):
        with open(f"{self.dir}/{replica}.log", errors="replace") as f:
            for line in f:
                if text in line and (m := re.match(r"(\S+ \S+?)Z ", line)):
                    t = datetime.datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S.%f")
                    yield t.replace(tzinfo=datetime.timezone.utc).timestamp(), line.strip()

    # --- scenario ------------------------------------------------------------------------------
    async def run(self):
        servers = [await asyncio.start_server(self.hole, "127.0.0.1", self.port + HOLE)]
        proxy = {}
        for i in range(N + 1):             # replica i opens the connection to every j > i,
            for j in range(0 if i == CLIENT else i + 1, N):              # the client to all
                proxy[i, j] = self.port + N + len(proxy)
                servers.append(await asyncio.start_server(
                    lambda r, w, i=i, j=j: self.link(i, j, r, w), "127.0.0.1", proxy[i, j]))
        for r in range(N):
            subprocess.check_call(
                ["cp", "--sparse=always", f"{self.template}/{r}.tigerbeetle", f"{self.dir}/{r}.tb"])
            address = self.addresses(lambda j, r=r: proxy.get((r, j), self.port + j))
            self.servers[r] = spawn([self.binary, "start", address, "--development",
                                     "--cache-grid=32MiB", f"{self.dir}/{r}.tb"],
                                    open(f"{self.dir}/{r}.log", "wb"))

        # An idle, healthy cluster with some committed data.
        await self.until("first primary", lambda: self.commits, 30)
        everyone = set(range(N))
        isolated = self.servers["client"] = self.interactive_client(lambda r: proxy[CLIENT, r])
        await self.until("client prompt", lambda: self.queries == 2, 30)
        os.write(self.terminal, b"create_accounts id=1 code=1 ledger=1;\n")
        await self.until("setup", lambda: b"created" in self.screen and self.queries == 4, 30)
        idle_since, last, limit = time.time(), None, time.time() + 30
        while time.time() - idle_since < 1.5:
            if time.time() > limit:
                raise TimeoutError("idle cluster")
            await asyncio.sleep(0.05)
            now = max(self.commits.values())
            if now != last or now[1] == 0:
                idle_since, last = time.time(), now
        view, committed = last
        a = view % N

        # 1. The primary and one client lose their links to the others. The client sends a request.
        self.cut |= {(x, r) for x in (a, CLIENT) for r in everyone - {a}}
        self.cut |= {(r, x) for x in (a, CLIENT) for r in everyone - {a}}
        os.write(self.terminal, b"create_accounts id=2 code=1 ledger=1;\n")
        own = lambda: [m for m in self.sent if m[1] == a and m[3] == view and m[4] > committed]
        await self.until("op P", own, 30)
        t_prepared, op = own()[0][0], own()[0][4]
        os.killpg(isolated.pid, signal.SIGKILL)

        # 2. The others elect a new primary.
        new = lambda: [m for m in self.messages if m[3] == VIEW and m[4] > view and not m[6]]
        t_elected, b, *_ = (await self.until("new primary", new, 30))[0]
        new_view = new()[0][4]

        # 3. The old primary can send again, but still cannot receive.
        if self.mode != "mute":
            self.cut -= {(a, r) for r in everyone}

        # 4. The new primary dies.
        await asyncio.sleep(max(0, t_elected + self.kill_after - time.time()))
        os.killpg(self.servers[b].pid, signal.SIGKILL)
        t0 = time.time()
        if t_prepared > t_elected:
            raise TimeoutError("op P was prepared after the election")
        if abs(t0 - t_elected - self.kill_after) > 0.1:
            raise TimeoutError(f"killed {t0 - t_elected - self.kill_after:+.2f} s off the plan")
        if any(m[3] == PREPARE and m[4] > view for m in self.messages):
            raise TimeoutError("the new view was not idle")

        # 5. Healthy clients send requests until one is answered.
        started, answered = 0, None
        def answer():
            for t, p, name in self.probes:
                if p.poll() == 0 and b'"id": "1"' in open(f"{self.dir}/{name}.log", "rb").read():
                    return time.time()
        while not answered and time.time() - t0 < WAIT_MAX:
            if time.time() - t0 >= started * CLIENT_PERIOD:
                name = f"client{started}"
                p = self.client(everyone - {a}, "lookup_accounts id=1;", name)
                self.probes.append((time.time(), p, name))
                started += 1
            for t, p, _ in self.probes:
                if p.poll() is None and time.time() - t > CLIENT_PATIENCE:
                    os.killpg(p.pid, signal.SIGKILL)
            await asyncio.sleep(0.02)
            answered = answer()

        survivors = sorted(everyone - {a, b})
        lost = {r: next(((t - t0, line) for t, line in self.log_times(r, "heartbeat lost")
                         if t > t0), None) for r in survivors}
        # Survivors that suspected B although it was still alive and sending heartbeats.
        early = {r: line for r in survivors for t, line in self.log_times(r, "heartbeat lost")
                 if t_elected < t < t0}
        primary = [t - t0 for r in survivors for t, line in self.log_times(
            r, "transition_to_normal_from_view_change_status") if t > t0 and "primary" in line]
        # Every copy of op P of the old view that a survivor received, by sender.
        copies = {r: {q: [round(m[0] - t0, 2) for m in self.messages if m[1:6] == (
            q, r, PREPARE, view, op) and not m[6] and m[0] > t_prepared] for q in (a, b)}
            for r in survivors}
        resent = sorted({t for by_sender in copies.values() for t in by_sender[a]})
        suspected = max((x[0] for x in lost.values() if x), default=None)
        # The server logs when it last saw a sign of life: "heartbeat lost (interval=I delay=D)".
        unit = {"ms": 1e-3, "s": 1.0, "us": 1e-6}
        sign = [t - float(m[1]) * unit[m[2]] for t, line in filter(None, lost.values())
                if (m := re.search(r"delay=([\d.]+)(ms|us|s)\)", line))]
        for s in servers:
            s.close()
        return {
            "mode": self.mode, "trial": self.index, "old_primary": a, "old_view": view, "op": op,
            "committed": committed, "new_primary": b, "new_view": new_view,
            "killed_after_election": round(t0 - t_elected, 3),
            "client_wait": round(answered - t0, 2) if answered else None,
            "suspected": round(suspected, 2) if suspected else None,
            "last_sign_of_life": round(max(sign), 2) if sign else None,
            "new_primary_ready": round(min(primary), 2) if primary else None,
            "stale_prepares": [t for t in resent if t <= (suspected or WAIT_MAX)],
            "copies": {r: {f"from {q}": x for q, x in c.items()} for r, c in copies.items()},
            "log": {r: x[1] for r, x in lost.items() if x}, "suspected_alive": early,
        }

    def stop(self):
        for p in [*self.servers.values(), *(p for _, p, _ in self.probes)]:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)
            p.wait()


def run_trial(cfg):
    die_with_parent()
    async def main():
        trial = Trial(cfg)
        try:
            return await trial.run()
        except Exception as e:
            return {"mode": cfg["mode"], "trial": cfg["index"], "error": f"{type(e).__name__}: {e}"}
        finally:
            trial.stop()
    result = asyncio.run(main())
    if cfg["keep_logs"]:
        shutil.copytree(cfg["dir"], f"{cfg['keep_logs']}/{cfg['mode']}-{cfg['index']}",
                        ignore=shutil.ignore_patterns("*.tb", "client*"), dirs_exist_ok=True)
    shutil.rmtree(cfg["dir"], ignore_errors=True)
    return result


def free_port_block(root):
    while True:
        base = random.randrange(20000, 32000, 64)
        socks = []
        try:                               # the lock keeps parallel runs of this script apart
            lock = f"/dev/shm/crd21-ports-{base}"
            os.symlink(root, lock)
        except FileExistsError:
            if not os.path.exists(lock):   # its owner is gone
                os.unlink(lock)
            continue
        try:
            for p in range(base, base + 64):
                s = socket.socket()
                socks.append(s)
                s.bind(("127.0.0.1", p))
            return base
        except OSError:
            os.unlink(lock)
        finally:
            for s in socks:
                s.close()


def main():
    parser = argparse.ArgumentParser(formatter_class=argparse.RawDescriptionHelpFormatter,
                                     description=__doc__)
    parser.add_argument("--binary", required=True)
    parser.add_argument("--fixed-binary")
    parser.add_argument("--trials", type=int, default=8, help="trials per mode")
    parser.add_argument("--modes", default="stale,mute")
    parser.add_argument("--kill-after", default="0.5", help="seconds from B's election to its "
                        "death: a number, or LOW:HIGH (random)")
    parser.add_argument("--parallel", type=int, default=8, help="clusters at a time, 9 GB each")
    parser.add_argument("--outage", choices=("drop", "hold"), default="drop")
    parser.add_argument("--margin", type=float, default=2.0,
                        help="seconds a trial must exceed its paired control to count")
    parser.add_argument("--json", help="append the results to this file")
    parser.add_argument("--keep-logs", help="copy the server logs to this directory")
    args = parser.parse_args()

    available = int(re.search(r"MemAvailable:\s+(\d+)", open("/proc/meminfo").read())[1]) / 2**20
    parallel = min(args.parallel, int(available / 2 / 9))
    if parallel < 1:
        sys.exit(f"not enough free memory ({available:.0f} GiB available)")

    root = tempfile.mkdtemp(prefix="crd21-", dir="/dev/shm")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    begin = time.time()
    try:
        make_template(args.binary, f"{root}/template")
        modes, work = args.modes.split(","), []
        for index in range(args.trials):
            low, _, high = args.kill_after.partition(":")
            after = random.uniform(float(low), float(high)) if high else float(low)
            for mode in modes:             # interleaved: every mode sees the same machine load
                path = f"{root}/{mode}-{index}"
                os.makedirs(path)
                work.append(dict(
                    mode=mode, index=index, dir=path, template=f"{root}/template",
                    binary=os.path.abspath(args.fixed_binary if mode == "fixed" else args.binary),
                    outage=args.outage, kill_after=after, port=free_port_block(root),
                    keep_logs=args.keep_logs))
        with multiprocessing.get_context("fork").Pool(parallel, maxtasksperchild=1) as pool:
            results = []
            for r in pool.imap_unordered(run_trial, work, chunksize=1):
                results.append(r)
                if "error" in r:
                    print(f"{r['mode']:>5} #{r['trial']:<2} invalid: {r['error']}", flush=True)
                    continue
                late = len([t for t in r["stale_prepares"] if t > 0])
                text = (f"last sign of life at {r['last_sign_of_life']:+.2f}s, suspicion at "
                        f"{r['suspected']:.2f}s, op P of the old view received {late}x in between"
                        if r["suspected"] and r["last_sign_of_life"] is not None else
                        "no suspicion after the death of B")
                if r["suspected_alive"]:
                    text += f", {len(r['suspected_alive'])} suspected B while it was still alive"
                print(f"{r['mode']:>5} #{r['trial']:<2} B killed {r['killed_after_election']:.2f}s "
                      f"after its election. Survivors: {text}. "
                      f"Client answered at {r['client_wait']}s", flush=True)
    finally:
        shutil.rmtree(root, ignore_errors=True)
        for name in os.listdir("/dev/shm"):
            if name.startswith("crd21-ports-") and not os.path.exists("/dev/shm/" + name):
                os.unlink("/dev/shm/" + name)

    if args.json:
        with open(args.json, "a") as f:
            for r in results:
                f.write(json.dumps(r) + "\n")

    ok = {m: {r["trial"]: r for r in results if r["mode"] == m and r.get("client_wait")}
          for m in modes}
    print(f"\n{'mode':>6} {'valid':>7} | time without service after the death of B (s)")
    for m in modes:
        w = sorted(r["client_wait"] for r in ok[m].values())
        if w:
            print(f"{m:>6} {len(w):>4}/{args.trials:<2} | min {w[0]:.1f}  median "
                  f"{statistics.median(w):.1f}  mean {statistics.mean(w):.1f}  max {w[-1]:.1f}"
                  f"   {w}")
    for m in modes:
        alive = sum(len(r["suspected_alive"]) == N - 2 for r in ok[m].values())
        print(f"{m:>6}: all four survivors suspected B while it was still alive in "
              f"{alive}/{len(ok[m])} trials")
    found = 0
    for m in modes:
        if m == "mute" or "mute" not in modes:
            continue
        pairs = [(r["client_wait"] - ok["mute"][i]["client_wait"], r) for i, r in ok[m].items()
                 if i in ok["mute"]]
        if not pairs:
            print(f"\n{m}: no valid pair of trials")
            continue
        late = [(d, r) for d, r in pairs
                if d > args.margin and (r["last_sign_of_life"] or 0) > 0.05]
        early = [d for d, r in pairs if d < -args.margin]
        print(f"\n{m}: service came back more than {args.margin:g} s later than in the paired "
              f"control, with a sign of\nlife counted after the death of B: "
              f"{len(late)}/{len(pairs)} (more than {args.margin:g} s earlier: "
              f"{len(early)}/{len(pairs)}, mean difference "
              f"{statistics.mean(d for d, _ in pairs):+.1f} s)")
        if m == "stale":
            found = len(late)
            for d, r in sorted(late, key=lambda x: -x[0])[:1]:
                print(f"\nslowest: trial {r['trial']}. A = replica {r['old_primary']} (view "
                      f"{r['old_view']}), B = replica {r['new_primary']} (view {r['new_view']}), "
                      f"killed at 0.00 s\n  op P = {r['op']} of view {r['old_view']} received from "
                      f"A at (s): {r['stale_prepares']}")
                for line in r["log"].values():
                    print("  ", line)
                print(f"   first client answer at {r['client_wait']} s, in the paired control "
                      f"at {ok['mute'][r['trial']]['client_wait']} s")
    print(f"\n{'REPRODUCED' if found else 'not reproduced'} in {time.time() - begin:.0f} s")
    return 0 if found else 1


if __name__ == "__main__":
    sys.exit(main())
