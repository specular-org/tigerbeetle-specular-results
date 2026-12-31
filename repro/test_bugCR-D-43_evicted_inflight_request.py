#!/usr/bin/env python3
"""
A client is told `client_evicted` for a request that the cluster executes: three replicas, C client.

The public-API reproduction is test_bugCR-D-43_rust_client.rs. This program runs UNMODIFIED servers
and the REAL C client library, on which the other clients are built, and measures what surrounds it:

--part controlled   (three replicas)
  in-flight    A request accepted before the eviction. The client's 30 s keepalive tells it
               `client_evicted` while the request is still uncommitted. Does the request execute
               afterwards? What does the application see if it then
                 same-id  repeats the transfer with the same id in a new session,
                 lookup   looks the transfer up in a new session,
                 new-id   pays with a new transfer, because it takes the error at its word?
  future       CONTROL. A request issued after the eviction. Does it ever execute?
  view-change  A request issued after the eviction, to a new primary that has not re-committed the
               evicting `register` yet.

--part lost-reply   (one replica)
  A request executes, but its reply is lost with the connection. The session is evicted before the
  client can reconnect. What is the client told when it repeats the request?

Method: controlled timing. A relay delays the backups' `prepare_ok` messages, as slow disks on the
backups would, or cuts the clients' connections. It forwards complete, unaltered messages; it never
forges or modifies one. The view-change part also SIGKILLs the primary. No server or client source
is changed.

    python3 test_bugCR-D-43_evicted_inflight_request.py --part controlled|lost-reply

Data files go to /dev/shm: `--development` is passed only because tmpfs has no direct I/O, and
`--limit-pipeline-requests=24` restores the production default of 32 client connections.
"""
import argparse
import array
import atexit
import ctypes as C
import datetime
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BUILD = os.path.join(os.path.dirname(HERE), "confirmation", "CR-D-43", "build")
CLIENTS_MAX = 64
OP_REGISTER = 2
LOOKUP_ACCOUNTS, LOOKUP_TRANSFERS, CREATE_ACCOUNTS, CREATE_TRANSFERS = 140, 141, 146, 147
CREATED, EXISTS = 0xFFFFFFFF, 46
STATUS = {0: "ok", 1: "too_much_data", 2: "client_evicted", 5: "client_closed"}
RESULT = {CREATED: "created", EXISTS: "exists"}


def wall():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-3]


def say(*args):
    print(wall(), *args, flush=True)


def wait_until(what, predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.002)
    raise TimeoutError(what)


# ---------------------------------------------------------------- the real client library (ctypes)
class Batch(C.Structure):  # tb_batch_t
    _fields_ = [("user_data", C.c_void_p), ("data", C.c_void_p), ("data_size", C.c_uint32),
                ("user_tag", C.c_uint16), ("operation", C.c_uint8), ("status", C.c_uint8),
                ("opaque", C.c_uint8 * 64)]


COMPLETION = C.CFUNCTYPE(None, C.c_size_t, C.POINTER(Batch), C.c_uint64, C.c_void_p, C.c_uint32)
LOG = C.CFUNCTYPE(None, C.c_int, C.POINTER(C.c_uint8), C.c_uint32)
pending, client_log = {}, []


@COMPLETION
def on_completion(_context, batch, _timestamp, result, size):
    request = pending.pop(C.addressof(batch.contents))
    request.wall = wall()
    request.status = STATUS.get(batch.contents.status, str(batch.contents.status))
    request.body = C.string_at(result, size) if result and size else b""
    request.done.set()


@LOG
def on_log(level, message, size):
    if level <= 1:
        client_log.append(C.string_at(message, size).decode(errors="replace"))


class Request:
    def __init__(self, operation, words):
        self.words, self.batch, self.done = array.array("Q", words), Batch(), threading.Event()
        self.batch.data, length = self.words.buffer_info()
        self.batch.data_size, self.batch.operation = length * 8, operation
        self.status = self.body = self.wall = None

    def wait(self, timeout=30):
        if not self.done.wait(timeout):
            raise TimeoutError("no completion")
        return self

    def results(self):  # create_*: {timestamp: u64, status: u32, reserved: u32}
        return [RESULT.get(s, s) for s in
                (int.from_bytes(self.body[i + 8:i + 12], "little")
                 for i in range(0, len(self.body), 16))]

    def outcome(self):
        return self.status if self.status != "ok" else "ok:" + ",".join(map(str, self.results()))


class Client:
    def __init__(self, lib, addresses):
        self.lib, self.handle, self.open = lib, (C.c_uint64 * 4)(), True
        status = lib.tb_client_init(self.handle, b"\0" * 16, addresses, len(addresses), 0,
                                    on_completion)
        assert status == 0, f"tb_client_init={status}"
        raw = C.create_string_buffer(80)  # tb_init_parameters_t needs 16-byte alignment.
        aligned = (C.addressof(raw) + 15) & ~15
        assert lib.tb_client_init_parameters(self.handle, aligned) == 0
        self.id = int.from_bytes(C.string_at(aligned + 16, 16), "little")

    def submit(self, operation, words):
        request = Request(operation, words)
        pending[C.addressof(request.batch)] = request
        assert self.lib.tb_client_submit(self.handle, C.byref(request.batch)) == 0
        return request

    def register(self):  # Returns once the session exists and has committed one request.
        assert self.submit(LOOKUP_ACCOUNTS, [1, 0]).wait().status == "ok"
        return self

    def close(self):
        if self.open:
            self.open = False
            self.lib.tb_client_deinit(self.handle)


def account(id_):
    return [id_, 0] + [0] * 12 + [1 | 1 << 32, 0]


def transfer(id_, debit, amount):
    return [id_, 0, debit, 0, 1, 0, amount, 0] + [0] * 6 + [1 | 1 << 32, 0]


# ------------------------------------------------------- relay between replicas (delays, never alters)
class Network:
    """Relays whole messages. `hold_acks_above`: delay prepare_ok for ops above this one.
    `drop_commits_from`: lose the primary's heartbeats that announce this commit or a later one.
    `link_fails`: the next reply is lost with its connection, and new connections fail."""
    PREPARE, PREPARE_OK, REPLY, COMMIT = 6, 7, 8, 9

    def __init__(self):
        self.lock, self.hold_acks_above, self.drop_commits_from = threading.Lock(), None, None
        self.held, self.prepares, self.op_max, self.link_fails = [], {}, 0, False

    def relay(self, target_port):
        listener = socket.create_server(("127.0.0.1", 0))

        def accept():
            while True:
                a, _ = listener.accept()
                if self.link_fails:
                    a.close()
                    continue
                try:
                    b = socket.create_connection(("127.0.0.1", target_port))
                except OSError:
                    a.close()
                    continue
                for src, dst in ((a, b), (b, a)):
                    src.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    threading.Thread(target=self.pump, args=(src, dst), daemon=True).start()
        threading.Thread(target=accept, daemon=True).start()
        return listener.getsockname()[1]

    def pump(self, src, dst):
        try:
            stream = src.makefile("rb")
            while True:
                header = stream.read(256)
                if len(header) < 256:
                    break
                size = int.from_bytes(header[96:100], "little")
                message = header + (stream.read(size - 256) if size > 256 else b"")
                command, op = header[114], int.from_bytes(header[224:232], "little")
                if command == self.REPLY and self.link_fails:
                    break
                with self.lock:
                    if command == self.PREPARE:
                        self.op_max = max(self.op_max, op)
                        self.prepares[op] = (header[252], int.from_bytes(header[208:224], "little"))
                    if command == self.PREPARE_OK and self.hold_acks_above is not None \
                            and op > self.hold_acks_above:
                        self.held.append((op, dst, message))
                        continue
                    if command == self.COMMIT and self.drop_commits_from is not None and \
                            int.from_bytes(header[184:192], "little") >= self.drop_commits_from:
                        continue
                    dst.sendall(message)
        except (OSError, ValueError):
            pass
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def release(self, up_to=None):
        with self.lock:
            self.hold_acks_above = up_to
            keep = []
            for op, dst, message in self.held:
                if up_to is not None and op > up_to:
                    keep.append((op, dst, message))
                else:
                    try:
                        dst.sendall(message)
                    except OSError:
                        pass
            self.held = keep


# ------------------------------------------------------------------------------- the real servers
class Cluster:
    def __init__(self, tigerbeetle, root, replica_count, network, flags=()):
        self.tigerbeetle, self.root = tigerbeetle, root
        sockets = [socket.create_server(("127.0.0.1", 0)) for _ in range(replica_count)]
        self.ports = [s.getsockname()[1] for s in sockets]
        for s in sockets:
            s.close()
        relays = [network.relay(p) if network else p for p in self.ports]
        self.addresses = ",".join(f"127.0.0.1:{p}" for p in self.ports).encode()
        self.logs = [os.path.join(root, f"replica{i}.log") for i in range(replica_count)]
        formats = [subprocess.Popen(
            [tigerbeetle, "format", "--cluster=0", f"--replica={i}",
             f"--replica-count={replica_count}", "--development", self.path(i)],
            stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL) for i in range(replica_count)]
        assert all(p.wait(60) == 0 for p in formats)
        self.servers = []
        for i in range(replica_count):
            peers = [self.ports[j] if j == i else relays[j] for j in range(replica_count)]
            self.servers.append(subprocess.Popen(
                [tigerbeetle, "start", "--addresses=" + ",".join(f"127.0.0.1:{p}" for p in peers),
                 "--development", "--experimental", "--log-debug", "--limit-pipeline-requests=24",
                 *flags, self.path(i)],
                stderr=open(self.logs[i], "w"), stdout=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL))
        atexit.register(self.stop)

    def path(self, i):
        return os.path.join(self.root, f"0_{i}.tigerbeetle")

    def log(self, replica, start=0):
        with open(self.logs[replica], errors="replace") as f:
            f.seek(start)
            return f.read()

    def mark(self, replica):
        return os.path.getsize(self.logs[replica])

    def primary(self):
        """The replica that most recently became primary. (A new cluster starts with a view change,
        so this is normally replica 1, not replica 0.)"""
        views = {}
        for i in range(len(self.servers)):
            for view in re.findall(r"transition_to_normal_from_\w+_status: view=(?:\d+\.\.)?(\d+) "
                                   r"primary", self.log(i)):
                views[int(view)] = i
        return views[max(views)]

    def stop(self):
        for server in self.servers:
            if server.poll() is None:
                server.kill()
            server.wait()


def fill(lib, cluster, count):
    """`count` short-lived clients: each registers, commits one lookup and disconnects. Their
    sessions stay in the client table, as those of any restarted process do."""
    while count > 0:
        group = [Client(lib, cluster.addresses) for _ in range(min(count, 12))]
        requests = [c.submit(LOOKUP_ACCOUNTS, [1, 0]) for c in group]
        assert all(r.wait().status == "ok" for r in requests)
        for c in group:
            c.close()
        count -= len(group)


def timeline(log, client_id):
    """Times at which the primary processed the events of one client, from its own debug log."""
    lines = log.splitlines()
    stamp = lambda line: line[11:23]
    out = dict.fromkeys(("op", "prepared", "evicted", "told", "executed"))
    for i, line in enumerate(lines):
        if f"evicting client={client_id}" in line:
            out["evicted"] = (i, stamp(line))
        elif f"sending eviction message to client={client_id} " in line and out["told"] is None:
            out["told"] = (i, stamp(line))
        elif line.endswith(f"client={client_id}") and "primary_pipeline_prepare: request" in line:
            for j in range(i + 1, len(lines)):
                found = re.search(r"primary_pipeline_prepare: prepare .* op=(\d+)", lines[j])
                if found:
                    out["op"], out["prepared"] = int(found[1]), (i, stamp(line))
                    break
    if out["op"]:
        for i, line in enumerate(lines):
            if re.search(rf"execute_op: executing .* op={out['op']} ", line):
                out["executed"] = (i, stamp(line))
                break
    return out


# --------------------------------------------------------------------------------------- parts
def controlled(lib, tigerbeetle, root):
    network = Network()
    cluster = Cluster(tigerbeetle, root, 3, network)
    connect = lambda: Client(lib, cluster.addresses)
    plans = ["same-id", "lookup", "new-id"] * 2
    trials = len(plans)

    admin = connect().register()  # A new cluster needs a moment before it accepts requests.

    # The clients under test register next. Theirs will be the least recently used sessions.
    victims = [connect() for _ in plans]
    for victim in victims:
        victim.register()
    registered = time.monotonic()
    say(f"{trials} clients registered; filling the {CLIENTS_MAX}-entry client table with newer ones")
    accounts = sum((account(100 + k) for k in range(trials + 16)), account(1))
    assert set(admin.submit(CREATE_ACCOUNTS, accounts).wait().results()) == {"created"}
    fill(lib, cluster, CLIENTS_MAX - trials - 1)
    admin.register()

    # ---- in-flight ------------------------------------------------------------------------------
    time.sleep(max(0, registered + 27.9 - time.monotonic()))
    p = cluster.primary()
    mark, delayed = cluster.mark(p), time.monotonic()
    base = network.op_max
    network.hold_acks_above = base  # The backups' acks are slow from here on.
    newcomers = [connect() for _ in range(trials)]
    wait_until("registers prepared", lambda: sum(
        network.prepares[op][0] == OP_REGISTER for op in network.prepares if op > base) == trials, 5)
    op_register_last = max(op for op in network.prepares if network.prepares[op][0] == OP_REGISTER)
    originals = [v.submit(CREATE_TRANSFERS, transfer(1000 + k, 100 + k, 1000))
                 for k, v in enumerate(victims)]
    wait_until("requests accepted",
               lambda: cluster.log(p, mark).count("on_request: new request") >= trials, 5)
    say(f"the primary has accepted {trials} registers and then the {trials} clients' transfers; "
        f"no session is evicted yet")
    network.release(up_to=op_register_last)
    wait_until("evictions", lambda: cluster.log(p, mark).count("evicting client=") >= trials, 5)
    say(f"the registers committed and evicted all {trials} clients; their transfers are uncommitted")

    # The application's reaction, in a new session, as soon as it is told `client_evicted`.
    retries, sessions = [None] * trials, [None] * trials

    def application(k):
        originals[k].wait(12)
        if originals[k].status != "client_evicted":
            return
        sessions[k] = connect()
        retries[k] = {
            "same-id": lambda: sessions[k].submit(
                CREATE_TRANSFERS, transfer(1000 + k, 100 + k, 1000)),
            "new-id": lambda: sessions[k].submit(
                CREATE_TRANSFERS, transfer(2000 + k, 100 + k, 1000)),
            "lookup": lambda: sessions[k].submit(LOOKUP_TRANSFERS, [1000 + k, 0]),
        }[plans[k]]()
    threads = [threading.Thread(target=application, args=(k,)) for k in range(trials)]
    for t in threads:
        t.start()
    while time.monotonic() < delayed + 6.0 and not all(o.done.is_set() for o in originals):
        time.sleep(0.01)
    told = sum(o.status == "client_evicted" for o in originals)
    executed_early = sum(timeline(cluster.log(p, mark), v.id)["executed"] is not None
                         for v in victims)
    network.release()  # The backups' acks arrive.
    say(f"told `client_evicted`: {told}/{trials}; of their transfers executed so far: "
        f"{executed_early}; now the backups' acks arrive, {time.monotonic() - delayed:.1f} s late")
    for t in threads:
        t.join()
    for request in originals + [r for r in retries if r]:
        request.wait()
    ids = [1000 + k for k in range(trials)] + [2000 + k for k in range(trials)]
    found = admin.submit(LOOKUP_TRANSFERS, sum(([i, 0] for i in ids), [])).wait().body
    present = {int.from_bytes(found[i:i + 16], "little") for i in range(0, len(found), 128)}
    body = admin.submit(LOOKUP_ACCOUNTS, sum(([100 + k, 0] for k in range(trials)), [])).wait().body
    debits = [int.from_bytes(body[128 * k + 32:128 * k + 48], "little") for k in range(trials)]

    log = cluster.log(p, mark)
    print(f"\n[in-flight] primary's own log (UTC), {trials} clients\n"
          f"{'#':>2} {'op':>4} {'prepared':>13} {'evicted':>13} {'told no_session':>16} "
          f"{'executed':>13}  app got          retry -> outcome{'':14} debited")
    after = 0
    for k, victim in enumerate(victims):
        t = timeline(log, victim.id)
        cell = lambda name: t[name][1] if t[name] else "-"
        after += bool(t["told"] and t["executed"] and t["evicted"][0] < t["told"][0] < t["executed"][0]
                      and originals[k].status == "client_evicted" and 1000 + k in present)
        if retries[k] is None:
            outcome = "-"
        elif plans[k] == "lookup":
            outcome = "found" if len(retries[k].body) == 128 else "NOT FOUND"
        else:
            outcome = retries[k].outcome()
        print(f"{k:>2} {t['op'] or '-':>4} {cell('prepared'):>13} {cell('evicted'):>13} "
              f"{cell('told'):>16} {cell('executed'):>13}  {originals[k].status:<16} "
              f"{plans[k] + ' -> ' + outcome:<30} {debits[k]:>7}")
    print(f"RESULT in-flight: transfer executed AFTER the application was told `client_evicted`: "
          f"{after}/{trials}")
    for plan, expected in (("same-id", 1000), ("lookup", 1000), ("new-id", 2000)):
        rows = [k for k in range(trials) if plans[k] == plan]
        print(f"RESULT in-flight, {plan:>7}: debited {expected} (intended 1000): "
              f"{sum(debits[k] == expected for k in rows)}/{len(rows)}")
    print("client library:", next((l for l in client_log if "session evicted" in l), "-"), "\n",
          flush=True)
    for c in victims + newcomers + [s for s in sessions if s] + [admin]:
        c.close()

    # ---- future (control) -------------------------------------------------------------------------
    idle = [connect().register() for _ in range(4)]
    late = connect().register()  # For the view-change part: evicted by the next register.
    p = cluster.primary()
    mark = cluster.mark(p)
    fill(lib, cluster, CLIENTS_MAX - 1)
    evicted = cluster.log(p, mark)
    assert all(f"evicting client={c.id}\n" in evicted for c in idle)
    assert f"evicting client={late.id}\n" not in evicted
    say(f"{len(idle)} idle clients were evicted; now each of them issues a transfer")
    requests = [c.submit(CREATE_TRANSFERS, transfer(3000 + k, 110 + k, 1000))
                for k, c in enumerate(idle)]
    print("[future]    the applications got:", [r.wait().outcome() for r in requests], flush=True)

    # ---- view-change --------------------------------------------------------------------------------
    op_register = network.op_max + 1
    network.drop_commits_from = op_register  # The crash also loses the primary's last heartbeat.
    mark = [cluster.mark(i) for i in range(3)]
    newcomer = connect()
    wait_until("late client evicted",
               lambda: f"evicting client={late.id}\n" in cluster.log(p, mark[p]), 5)
    wait_until("newcomer registered",
               lambda: re.search(r"execute_op: replying to client: ", cluster.log(p, mark[p])), 5)
    cluster.servers[p].kill()
    q = (p + 1) % 3  # The primary of the next view.
    network.hold_acks_above = op_register - 1  # The surviving backup's acks are slow.
    say(f"[view-change] op={op_register} committed on the primary and evicted the client; "
        f"primary killed")
    wait_until("new primary", lambda: re.search(
        rf" {q}N: transition_to_normal_from_view_change_status: view=\d+\.\.\d+ primary",
        cluster.log(q, mark[q])), 20)
    request = late.submit(CREATE_TRANSFERS, transfer(4000, 120, 1000))
    issued = wall()
    try:
        wait_until("accepted by the new primary",
                   lambda: re.search(rf"primary_pipeline_prepare: request .*client={late.id}\n",
                                     cluster.log(q, mark[q])), 6)
        accepted = True
    except TimeoutError:
        accepted = False
    network.release()
    request.wait()
    old, new = timeline(cluster.log(p, mark[p]), late.id), timeline(cluster.log(q, mark[q]), late.id)
    time_of = lambda event: event[1] if event else "-"
    print(f"[view-change] evicted on old primary {time_of(old['evicted'])}; request issued {issued}; "
          f"accepted by new primary={accepted}; new primary evicted {time_of(new['evicted'])}, "
          f"executed {time_of(new['executed'])}; application got {request.outcome()}", flush=True)

    # Wait well past every retry before concluding that a refused request never executes.
    time.sleep(3)
    admin = connect()
    found = admin.submit(LOOKUP_TRANSFERS, sum(([i, 0] for i in range(3000, 3004)), [])).wait().body
    print(f"RESULT future: transfers issued after the eviction that executed: "
          f"{len(found) // 128}/{len(idle)}")
    found = admin.submit(LOOKUP_TRANSFERS, [4000, 0]).wait().body
    print(f"RESULT view-change: transfer issued after the eviction executed: {len(found) // 128}/1, "
          f"application got {request.outcome()}", flush=True)
    for c in idle + [late, newcomer, admin]:
        c.close()


def lost_reply(lib, tigerbeetle, root):
    network = Network()
    cluster = Cluster(tigerbeetle, root, 1, None)
    trials = 6
    relay = f"127.0.0.1:{network.relay(cluster.ports[0])}".encode()
    victims = [Client(lib, relay) for _ in range(trials)]
    for victim in victims:
        victim.register()
    admin = Client(lib, cluster.addresses)
    accounts = sum((account(100 + k) for k in range(trials)), account(1))
    assert set(admin.submit(CREATE_ACCOUNTS, accounts).wait().results()) == {"created"}
    network.link_fails = True
    originals = [v.submit(CREATE_TRANSFERS, transfer(1000 + k, 100 + k, 1000))
                 for k, v in enumerate(victims)]
    wait_until("executed", lambda: all(timeline(cluster.log(0), v.id)["executed"] for v in victims), 5)
    say(f"{trials} transfers executed; their replies were lost with the connections")
    fill(lib, cluster, CLIENTS_MAX)
    network.link_fails = False
    say(f"{CLIENTS_MAX} other clients registered meanwhile; the link works again")
    for original in originals:
        original.wait(40)
    observer = Client(lib, cluster.addresses)
    found = observer.submit(LOOKUP_TRANSFERS,
                            sum(([1000 + k, 0] for k in range(trials)), [])).wait().body
    present = {int.from_bytes(found[i:i + 16], "little") for i in range(0, len(found), 128)}
    log, hits = cluster.log(0), 0
    print(f"\n[lost-reply] replica's own log (UTC)\n{'#':>2} {'executed':>13} {'evicted':>13} "
          f"{'told no_session':>16}  app got          transfer exists")
    for k, victim in enumerate(victims):
        t = timeline(log, victim.id)
        cell = lambda name: t[name][1] if t[name] else "-"
        hits += originals[k].status == "client_evicted" and 1000 + k in present
        print(f"{k:>2} {cell('executed'):>13} {cell('evicted'):>13} {cell('told'):>16}  "
              f"{originals[k].status:<16} {1000 + k in present}")
    print(f"RESULT lost-reply: told `client_evicted`, but the transfer had executed: {hits}/{trials}",
          flush=True)
    for c in victims + [admin, observer]:
        c.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--part", choices=("controlled", "lost-reply"), default="controlled")
    parser.add_argument("--tigerbeetle", default=os.path.join(BUILD, "out", "bin", "tigerbeetle"))
    parser.add_argument("--client-library", default=os.path.join(
        BUILD, "src", "src", "clients", "c", "lib", "x86_64-linux-gnu.2.27", "libtb_client.so"))
    parser.add_argument("--keep-logs", help="copy the replicas' logs to this directory")
    args = parser.parse_args()
    lib = C.CDLL(args.client_library)
    lib.tb_client_init.argtypes = [C.c_void_p, C.c_char_p, C.c_char_p, C.c_uint32, C.c_size_t,
                                   COMPLETION]
    lib.tb_client_init_parameters.argtypes = [C.c_void_p, C.c_void_p]
    lib.tb_client_submit.argtypes = [C.c_void_p, C.POINTER(Batch)]
    lib.tb_client_deinit.argtypes = [C.c_void_p]
    assert lib.tb_client_register_log_callback(on_log, False) == 0
    print(subprocess.run([args.tigerbeetle, "version"], capture_output=True, text=True).stdout.strip(),
          "| part:", args.part, flush=True)
    root = tempfile.mkdtemp(prefix="crd43-", dir="/dev/shm")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        {"controlled": controlled, "lost-reply": lost_reply}[args.part](lib, args.tigerbeetle, root)
    finally:
        if args.keep_logs:
            os.makedirs(args.keep_logs, exist_ok=True)
            for name in os.listdir(root):
                if name.endswith(".log"):
                    shutil.copy(os.path.join(root, name),
                                os.path.join(args.keep_logs, f"{args.part}-{name}"))
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
