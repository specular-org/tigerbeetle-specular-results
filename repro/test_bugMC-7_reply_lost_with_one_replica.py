#!/usr/bin/env python3
"""
A client waits forever for its reply although only one of three replicas fails.

Black-box test: three `tigerbeetle start` processes, the clients are `tigerbeetle repl` and
`tigerbeetle benchmark`. All messages between the replicas, and all messages of the client "victim", pass
through TCP links of this script. A link forwards a message unchanged or loses it. It never creates, changes
or reorders a message. TigerBeetle is not modified and has no test hook.

Schedule (checkpoint 1919 is made after op 1951 and counts as durable from commit 1960; checkpoint 2879 counts
as durable from commit 2920):

  1. P (primary), S and L are up. L goes away.
  2. P and S commit up to op 1950. Op 1951 = V is a create_transfers of the client "victim". S acknowledges V,
     and goes away before it hears that V is committed. The victim gets no reply.
  3. L is back. Its log is too old, so it syncs to checkpoint 1919 of P.
  4. L acknowledges ops > 1959: checkpoint 1919 counts as durable. P and L go on to op > 2919.
  5. P goes away. S is back, syncs past V. The victim can reach the cluster again and repeats its request.

Modes:
  crash-only     "away" is a crash (SIGKILL) and a restart. P is lost with its disk. No message is lost. (The
                 victim can only reach S before step 5.) --p-lost-after 1959: P is lost as soon as checkpoint
                 1919 is durable.
  control        "away" is a network failure. P is lost with its disk.
  replica-loss   Like control, and the link P -> L loses the `reply` messages (they repair the replies of L)
                 from step 3 until P is lost. At the end P is replaced (`tigerbeetle recover`).
  sector-error   Like crash-only, but P is not lost: it restarts with its disk after S is back. One sector of P
                 is bad since step 3, the one with the reply of V.

Exit status: 0 the victim gets no answer although the cluster works (the bug), 1 the victim gets its answer,
2 the schedule was not reached or the result is not clear. The bug needs all of this: the replicas received the
repeated request at least 3 times (they log "replying to duplicate request"), sent no reply, the victim waited
at least --wait seconds, a new client is served, the transfer of the victim is committed, and no data file has
a copy of the reply.
"""
import argparse
import asyncio
import os
import random
import re
import shutil
import socket
import struct
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
V = 1951                    # trigger of checkpoint 1919
DURABLE = 1959              # a commit above this makes checkpoint 1919 durable
FAR = 2919                  # a commit above this makes checkpoint 2879 durable
VICTIM_TRANSFER = 777777
CLIENTS = 6                 # `start --development` accepts 8 client connections
# The zone of the client replies in a data file: after 4 superblock copies, 1024 headers, 1024 prepares.
REPLIES_ZONE = 4 * 24 * 1024 + 1024 * 256 + 1024 * (1 << 20)
REQUEST, PREPARE, PREPARE_OK, REPLY, COMMIT, GET_REPLY = 5, 6, 7, 8, 9, 16
REGISTER = 2


def u128(b, o): return int.from_bytes(b[o:o + 16], 'little')
def u64(b, o): return struct.unpack_from('<Q', b, o)[0]
def u32(b, o): return struct.unpack_from('<I', b, o)[0]


def free_ports(count):          # below the range of the ports of outgoing connections
    ports = []
    while len(ports) < count:
        port = random.randrange(11000, 32000)
        with socket.socket() as s:
            try: s.bind(('127.0.0.1', port))
            except OSError: continue
        if port not in ports: ports.append(port)
    return ports


class Failure(Exception):
    pass


class Network:
    """The TCP links. Every message is forwarded unchanged and in order, or lost."""

    def __init__(self, test):
        self.test, self.cuts, self.connections, self.servers = test, set(), {}, []

    async def link(self, src, dst, port, target):
        async def connected(reader, writer):
            if self.is_cut(src, dst): return writer.close()
            try: reader2, writer2 = await asyncio.open_connection('127.0.0.1', target, limit=1 << 22)
            except OSError: return writer.close()
            self.connections.setdefault((src, dst), set()).update((writer, writer2))
            tasks = [asyncio.ensure_future(self.pipe(src, dst, reader, writer2)),
                     asyncio.ensure_future(self.pipe(dst, src, reader2, writer))]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in tasks: task.cancel()
            for w in (writer, writer2):
                self.connections[src, dst].discard(w)
                w.close()
        self.servers.append(await asyncio.start_server(connected, '127.0.0.1', port, limit=1 << 22))

    async def pipe(self, src, dst, reader, writer):
        try:
            while True:
                head = await reader.readexactly(256)
                body = await reader.readexactly(u32(head, 96) - 256)
                if self.is_cut(src, dst): return
                if self.test.on_message(src, dst, head):
                    writer.write(head + body)
                    self.test.after_message(src, dst, head)
                    await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass

    def is_cut(self, a, b): return a in self.cuts or b in self.cuts or {a, b} in self.cuts

    def cut(self, node):
        self.cuts.add(node)
        for link, writers in self.connections.items():
            if node in link:
                for w in list(writers): w.close()       # what was forwarded before is still sent

    def heal(self, node): self.cuts = {cut for cut in self.cuts if cut != node and node not in cut}


class Test:
    def __init__(self, options):
        self.o, self.start = options, time.monotonic()
        self.crashes = options.mode in ('crash-only', 'sector-error')
        self.dir = tempfile.mkdtemp(prefix='mc7-', dir=options.data)
        self.logs = options.logs or os.path.join(self.dir, 'logs')
        os.makedirs(self.logs, exist_ok=True)
        self.net, self.processes = Network(self), {}
        self.P = self.L = self.S = None                 # set in setup()
        self.view = self.op = self.commit = 0           # highest values in a prepare/commit message
        self.failure = None
        self.victim_id = self.victim_request = None
        self.lossy = False                              # does the link P -> L lose replies?
        self.count = dict(replies_lost=0, get_reply_V=0, reply_V_to_L=0, L_acks_past_1959=0,
                          victim_requests=0, victim_answers=0)
        self.S_acknowledged_V = False

    def say(self, text):
        print(f'[{time.monotonic() - self.start:6.2f}s] {text}', flush=True)

    # ---- the links see every message between the replicas, and all messages of the victim
    def on_message(self, src, dst, m):
        command = m[114]
        P, L = f'R{self.P}', f'R{self.L}'
        if command in (PREPARE, COMMIT):
            self.view = max(self.view, u32(m, 104))
            if command == PREPARE: self.op = max(self.op, u64(m, 224))
            self.commit = max(self.commit, u64(m, 232 if command == PREPARE else 184))
        elif command == PREPARE_OK and src == L and u64(m, 224) > DURABLE:
            if not self.count['L_acks_past_1959']:
                self.say(f'L acknowledges op {u64(m, 224)} > 1959, so it vouches for checkpoint 1919; it has asked '
                         f'{self.count["get_reply_V"]} times for the reply of V and got it '
                         f'{self.count["reply_V_to_L"]} times')
            self.count['L_acks_past_1959'] += 1
        elif command == GET_REPLY and src == L and u64(m, 176) == V:
            self.count['get_reply_V'] += 1
        elif command == REPLY and dst == L:
            if self.lossy and src == P:
                self.count['replies_lost'] += 1
                return False
            self.count['reply_V_to_L'] += u64(m, 208) == V
        elif command == REQUEST and src == 'victim':
            self.victim_id = u128(m, 160)
            if m[196] != REGISTER:
                self.victim_request = f'{u128(m, 0):032x}'
                self.count['victim_requests'] += 1
        elif command == REPLY and dst == 'victim' and u64(m, 208) == V:
            self.count['victim_answers'] += 1
        return True

    def after_message(self, src, dst, m):
        if m[114] == PREPARE_OK and src == f'R{self.S}' and u64(m, 224) == V and not self.S_acknowledged_V:
            if u128(m, 208) != self.victim_id: self.failure = 'op 1951 is not the request of the victim'
            self.S_acknowledged_V = True
            self.goes_away(self.S)
            if not self.crashes: self.net.cut('victim')

    def goes_away(self, i):
        if self.crashes: self.processes.pop(f'R{i}').kill()
        else: self.net.cut(f'R{i}')

    async def comes_back(self, i):
        if self.crashes: await self.replica(i)
        else: self.net.heal(f'R{i}')

    # ---- processes
    def path(self, i): return os.path.join(self.dir, f'0_{i}.tigerbeetle')
    def log(self, i): return os.path.join(self.logs, f'replica_{i}.log')
    def log_size(self, i): return os.path.getsize(self.log(i))

    async def run(self, *arguments, timeout=60, check=True):
        p = await asyncio.create_subprocess_exec(self.o.binary, *arguments, stdin=asyncio.subprocess.DEVNULL,
                                                 stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        self.processes[p.pid] = p
        try: out, _ = await asyncio.wait_for(p.communicate(), timeout)
        except asyncio.TimeoutError: out = b'timeout'
        finally:
            self.processes.pop(p.pid, None)
            if p.returncode is None: p.kill()
        if check and p.returncode != 0: raise Failure(f'{arguments[0]}: {out.decode()[-500:]}')
        return out.decode()

    async def replica(self, i):
        # A replica connects to the replicas after it: through the links of this script.
        addresses = [str(self.real[j] if j <= i else self.links[i, j]) for j in range(3)]
        with open(self.log(i), 'ab') as log:
            self.processes[f'R{i}'] = await asyncio.create_subprocess_exec(
                self.o.binary, 'start', '--development', '--experimental', '--log-debug',
                f'--addresses={",".join(addresses)}', self.path(i),
                stdin=asyncio.subprocess.DEVNULL, stdout=log, stderr=log)

    def addresses(self, up):
        return ','.join(str(self.real[i] if i in up else self.dead) for i in range(3))

    def repl(self, statement, addresses):
        return ['repl', '--cluster=0', f'--addresses={addresses}', f'--command={statement}']

    def load(self, clients, transfers, up):     # clients + 1 + transfers ops
        return ['benchmark', f'--addresses={self.addresses(up)}', '--account-count=2', '--account-batch-count=2',
                f'--clients={clients}', f'--transfer-count={transfers}', '--transfer-batch-count=1',
                '--query-count=0']

    async def until(self, what, condition, timeout):
        end = time.monotonic() + timeout
        while not condition():
            if self.failure: raise Failure(self.failure)
            for name, p in self.processes.items():
                if str(name)[0] == 'R' and p.returncode is not None: raise Failure(f'{name} exited: {p.returncode}')
            if time.monotonic() > end: raise Failure(f'timeout: {what}')
            await asyncio.sleep(0.02)

    def logged(self, i, pattern, start):
        with open(self.log(i), 'rb') as f:
            f.seek(start)
            return re.findall(pattern, f.read().decode(errors='replace'))

    def copies(self, i):
        """Offsets of the copies of the reply of V in a data file: a reply has one slot of 1 MiB per session."""
        found = []
        with open(self.path(i), 'rb') as f:
            for slot in range(64):
                f.seek(REPLIES_ZONE + slot * (1 << 20))
                m = f.read(256)
                if m[114] == REPLY and u128(m, 192) == self.victim_id and u64(m, 208) == V: found.append(f.tell() - 256)
        return found

    async def served(self, ident, up, timeout):
        out = await self.run(*self.repl(f'create_transfers id={ident} debit_account_id=1 credit_account_id=2 '
                                        'amount=1 ledger=1 code=1', self.addresses(up)), timeout=timeout, check=False)
        return '.created"' in out

    # ---- the schedule
    async def setup(self):
        ports = free_ports(10)
        self.real, self.dead = ports[:3], ports[9]          # nobody listens on the port `dead`
        self.links = {(0, 1): ports[3], (0, 2): ports[4], (1, 2): ports[5]}
        self.victim_ports = ports[6:9]
        await asyncio.gather(*(self.run('format', '--development', '--cluster=0', f'--replica={i}',
                                        '--replica-count=3', self.path(i)) for i in range(3)))
        for (i, j), port in self.links.items(): await self.net.link(f'R{i}', f'R{j}', port, self.real[j])
        for i in range(3): await self.net.link('victim', f'R{i}', self.victim_ports[i], self.real[i])
        for i in range(3): await self.replica(i)
        out = await self.run(*self.repl('create_accounts id=1 ledger=1 code=1, id=2 ledger=1 code=1',
                                        self.addresses([0, 1, 2])))
        if out.count('created') != 2: raise Failure(f'create_accounts: {out}')
        view, since = self.view, time.monotonic()           # start-up may need a view change
        while time.monotonic() - since < 1:
            await asyncio.sleep(0.05)
            if self.view != view: view, since = self.view, time.monotonic()
        self.P, self.L, self.S = view % 3, (view + 1) % 3, (view + 2) % 3

    async def main(self):
        out = await self.run('version', '--verbose')
        self.say('binary: ' + re.search(r'process.git_commit="(\w+)"', out)[1][:9] + ', ' +
                 re.search(r'build.mode=(\S+)', out)[1] + f'; mode: {self.o.mode}')
        await self.setup()
        P, L, S, view, mode = self.P, self.L, self.S, self.view, self.o.mode
        away = 'crashes' if self.crashes else 'loses its network'

        # Step 1. (L is up for the first ops only to save time: P is slower while a replica lags.)
        await self.run(*self.load(CLIENTS, 390, [P, L, S]))
        self.goes_away(L)
        self.say(f'view {view}: P=R{P} L=R{L} S=R{S}; L {away} at op {self.op}')

        # Step 2. Ops up to 1949. Then the victim registers (1950) and sends its request (1951).
        target = V - 2
        await self.run(*self.load(CLIENTS, target - 40 - self.op - CLIENTS - 1, [P, S]))
        await self.until('commit', lambda: self.commit == self.op, 10)
        await self.run(*self.load(1, target - self.op - 2, [P, S]))
        await self.until('commit', lambda: self.commit == self.op, 10)
        if self.op != target: raise Failure(f'op {self.op} instead of {target}')
        if self.crashes: self.net.cuts |= {frozenset(('victim', f'R{i}')) for i in (P, L)}
        start = self.log_size(P)
        victim = await asyncio.create_subprocess_exec(
            self.o.binary, *self.repl(f'create_transfers id={VICTIM_TRANSFER} debit_account_id=1 '
                                      'credit_account_id=2 amount=42 ledger=1 code=1',
                                      ','.join(map(str, self.victim_ports))),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        self.processes['victim'] = victim
        await self.until('S acknowledges V', lambda: self.S_acknowledged_V, 20)
        await self.until('checkpoint 1919', lambda: self.logged(P, r'new_checkpoint=1919\b', start), 20)
        if self.view != view: raise Failure('another view change')
        self.say(f'op {V} is the request of the victim: S acknowledged it and {away}, P committed it and is at '
                 f'checkpoint 1919')
        at = self.copies(P)
        self.say(f'copies of the reply of V: P={len(at)} S={len(self.copies(S))} L={len(self.copies(L))}')
        if len(at) != 1 or self.copies(S) or self.copies(L): raise Failure('unexpected copies')

        # Steps 3 and 4.
        if mode == 'sector-error':
            with open(self.path(P), 'r+b') as f:
                f.seek(at[0])
                f.write(os.urandom(4096))
            self.say(f'one sector of P goes bad (offset {at[0]}): the only copy of the reply')
        self.lossy, start = mode == 'replica-loss', self.log_size(L)
        await self.comes_back(L)
        back = time.monotonic()
        self.say('L is back' + ', the link P -> L loses `reply` messages' * self.lossy)
        load = asyncio.ensure_future(self.run(*self.load(CLIENTS, 1100, [P, L]), timeout=90, check=False))
        stalled_at, stalled_since, synced, read = 0, time.monotonic(), False, start
        while self.commit <= self.o.p_lost_after and time.monotonic() - stalled_since < self.o.stall:
            if not synced:                  # P and L can not go on before L has synced
                read, end = self.log_size(L), read
                synced = bool(self.logged(L, r'all tables synced', max(start, end - 200)))
                if not synced and time.monotonic() - back < 60: stalled_since = time.monotonic()
            if self.commit != stalled_at: stalled_at, stalled_since = self.commit, time.monotonic()
            await asyncio.sleep(0.005 if synced else 0.02)
        if self.commit > FAR: await asyncio.wait([load], timeout=20)
        if victim.returncode is not None: raise Failure('the victim got its answer too early')

        # Step 5.
        p = self.processes.pop(f'R{P}')
        p.kill()
        await p.wait()
        self.lossy = False
        if mode != 'sector-error': os.unlink(self.path(P))
        self.say(f'P and L are stuck at commit {self.commit}: L does not vouch' if self.commit <= DURABLE else
                 f'P and L committed up to op {self.commit} without S')
        self.say(f'L asked {self.count["get_reply_V"]} times for the reply of V and got it '
                 f'{self.count["reply_V_to_L"]} times; the link P -> L lost {self.count["replies_lost"]} replies')
        self.say('P crashes' if mode == 'sector-error' else 'P is lost with its disk')
        load.cancel()
        await self.comes_back(S)
        self.say('S is back')
        for line in self.logged(L, r'(?:sync: ops=|sync_enqueue_tables: all tables synced)[^\n]*', start):
            self.say(f'log of L: {line}')
        if not await self.served(1001, [L, S], 60): raise Failure('the cluster is not available')
        self.say('the cluster works: another client created a transfer')
        up = [L, S]
        if mode in ('sector-error', 'replica-loss'):
            if mode == 'replica-loss':      # the operator replaces the lost replica
                await self.run('recover', '--development', '--cluster=0', f'--addresses={self.addresses([L, S])}',
                               f'--replica={P}', '--replica-count=3', self.path(P))
            start = self.log_size(P)
            await self.replica(P)
            await self.until('P is up to date', lambda: self.logged(
                P, r'all tables synced' if mode == 'replica-loss' else r'transition_to_normal', start), 40)
            up = [0, 1, 2]
            self.say('P is back with its disk' if mode == 'sector-error' else
                     'P is replaced (tigerbeetle recover), the new replica has synced its tables')

        self.count['victim_requests'] = 0
        starts = [self.log_size(i) for i in range(3)]
        self.net.heal('victim')
        since = time.monotonic()
        self.say('the victim can reach all replicas')

        def repeated():         # how often did the replicas receive the repeated request, and answer it?
            return [sum(len(self.logged(i, pattern, starts[i])) for i in up) for pattern in (
                rf'on_message: [^\n]*Request\{{ .checksum={self.victim_request}[^\n]*\n[^\n]*'
                r'on_request: replying to duplicate request',
                rf'repeat reply \(client={self.victim_id} request=1\)')]
        while victim.returncode is None:
            waited = time.monotonic() - since
            if waited > self.o.wait and repeated()[0] >= 3 or waited > self.o.wait + 60: break
            await asyncio.sleep(0.2 if waited < self.o.wait else 2)
        answered = victim.returncode is not None
        if answered:
            out = (await victim.stdout.read()).decode()
            self.say('the victim got its answer: ' + ' '.join(re.findall(r'"status": "[^"]*"', out) or [out[-200:]]))
        else:
            received, replies = repeated()
            self.say(f'the victim waited {waited:.0f} s more: it sent its request {self.count["victim_requests"]} times; '
                     f'the replicas logged "replying to duplicate request" {received} times and sent {replies} replies')
        ok = await self.served(1002, up, 30)
        found = await self.run(*self.repl(f'lookup_transfers id={VICTIM_TRANSFER}', self.addresses(up)),
                               timeout=30, check=False)
        committed = bool(re.search(rf'"?id"?\s*:\s*"?{VICTIM_TRANSFER}\b', found))
        self.say(f'meanwhile: a new client is served: {ok}; the transfer of the victim is committed: {committed}')
        for i in up: self.processes.pop(f'R{i}').kill()
        await asyncio.sleep(0.3)
        for i in up: self.say(f'R{i} ({"PLS"[[P, L, S].index(i)]}): ' + await self.inspect(i))
        self.say(f'summary: {self.count}')
        if not ok or not committed: raise Failure(f'the cluster does not work: {found[-300:]}')
        if answered: return 1
        if received < 3 or replies or any(self.copies(i) for i in up): raise Failure('the result is not clear')
        return 0

    async def inspect(self, i):
        superblock, replies = [await self.run('inspect', what, self.path(i)) for what in ('superblock', 'replies')]
        for name, out in ('superblock', superblock), ('replies', replies):
            with open(os.path.join(self.logs, f'inspect_{name}_{i}.txt'), 'w') as f: f.write(out)
        checkpoint = re.search(r'vsr_state\.checkpoint\.header\.op=(\d+)', superblock) or \
            re.search(r'checkpoint.*?\bop=(\d+)', superblock, re.S)
        sync = re.findall(r'vsr_state\.sync_op_(?:min|max)=(\d+)', superblock)
        return (f'data file: checkpoint={checkpoint and checkpoint[1]} sync_op_min..max={"..".join(sync[:2])} '
                f'copies of the reply of V: {len(self.copies(i))}')

    async def close(self):
        for p in list(self.processes.values()):
            try: p.kill()
            except ProcessLookupError: pass
        await asyncio.sleep(0.3)
        if not self.o.keep: shutil.rmtree(self.dir, ignore_errors=True)


async def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--binary', default=os.path.join(HERE, '../confirmation/MC-7/bin/tigerbeetle'))
    parser.add_argument('--mode', choices=['crash-only', 'control', 'replica-loss', 'sector-error'], default='replica-loss')
    parser.add_argument('--p-lost-after', type=int, default=FAR, help='P goes away after a commit above this op')
    parser.add_argument('--data', default='/dev/shm', help='directory for the data files (3 x 1.1 GiB, sparse)')
    parser.add_argument('--logs', help='directory for the logs of the replicas')
    parser.add_argument('--wait', type=float, default=45, help='seconds that the victim waits at the end; it repeats '
                        'its request about every 10 s')
    parser.add_argument('--stall', type=float, default=12, help='seconds without a commit, after L has synced, until P and L count as stuck')
    parser.add_argument('--keep', action='store_true', help='do not delete the data files')
    options = parser.parse_args()
    options.binary = os.path.abspath(options.binary)
    test = Test(options)
    try: status = await test.main()
    except Failure as failure:
        test.say(f'FAILED: {failure}')
        status = 2
    finally: await test.close()
    print({0: 'RESULT: BUG: the victim is locked out, no replica has its reply',
           1: 'RESULT: ok: the victim got its answer', 2: 'RESULT: none (schedule not reached, or not clear)'}[status], flush=True)
    return status


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))
