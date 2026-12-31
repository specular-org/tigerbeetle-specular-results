#!/usr/bin/env python3
"""
`tigerbeetle recover` can rebuild a replica in a view that is lower than a view in which the lost
replica has already voted. The old vote still counts, so a committed transfer can disappear.

Black-box test: an unmodified release binary, driven only through its command line (`format`,
`start`, `recover`, `repl`, `benchmark`, `inspect`). Every connection between two replicas, and
between a client and a replica, goes through a small TCP forwarder in this script. The only network
fault is that such a link is down or up. No message is read, filtered, changed, delayed or forged.

Story for N=5 (W, L, P are roles; the numbers are replica indexes):

  1. View 1, W=1 is the primary. L=2 and replica 0 are cut off for a while and fall behind a
     checkpoint.
  2. W is cut off. Replicas 0, 3 and 4 start to change to view 2, whose primary would be L. L hears
     only from replica 0, then only from W. L now has the votes of 0, W and itself. It lags behind
     W's checkpoint, so it gives up view 2 and jumps to view 6, the next one that W leads
     (replica.zig, on_join_view, "lagging primary; forfeiting"). W receives L's vote for view 6.
  3. W is cut off again. The disk of L dies. Replicas 0, 3 and 4 go on in view 3.
  4. The operator follows docs/operating/recovering.md: `tigerbeetle recover`, then
     `tigerbeetle start`. The new data file has view 3 + 2 = 5 (replica_reformat.zig). The cluster
     changes to view 5, its primary is P=0, and L is a full member again: it acknowledges prepares
     in view 5, although its predecessor has promised in view 6 not to do that.
  5. The network splits into {W, 4} and {0, L, 3}. A transfer is committed in view 5 by {0, L, 3}
     and acknowledged to the client. W still has the old vote of L for view 6. With its own vote and
     the one of replica 4 it has a quorum of 3, and starts view 6 without the transfer.
  6. The network heals. All replicas follow view 6.

At every moment at most two of the five replicas are unavailable (cut off, crashed or lost).

--scenario=heal   The order above; nobody crashes. After the split, the replicas that know that the
                  transfer is committed stop with a failed assertion ("never truncate committed
                  ops"), again and again, until requests of new clients have filled the places of
                  the lost operations in view 6. This script restarts them, like a service manager.
--scenario=crash  View 6 starts first. Then the transfer is committed in view 5 and acknowledged. P
                  crashes right after the reply, and the split heals. No assertion fails.
--scenario=plain  For comparison, the same commands without any network fault: load, disk loss,
                  `recover`, `start`, transfer, crash of the primary. The transfer survives.

Two controls for `heal` and `crash`. Each changes one of the two things that the story needs, and
the transfer has to survive:

--control=restart     W's process is restarted before replica 4 reaches it. That only removes the
                      old vote, which W has in memory.
--control=later-view  The primary is restarted a few times before `recover`, so that the cluster is
                      in a later view, and the new data file gets a view beyond the old vote. W
                      still has the old vote.

Exit status: 0 = a transfer that the cluster has acknowledged is gone, 1 = it is not (for example
with a fixed binary), 2 = the test did not reach the situation, 3 = the cluster does not answer.
"""
import argparse
import asyncio
import json
import os
import pty
import random
import re
import signal
import shutil
import socket
import sys
import tempfile
import termios
import time

T0 = time.monotonic()
LEDGER = "ledger=700 code=10"
VICTIM, AMOUNT = 1000, 5000  # the transfer that is committed during the split


def say(text):
    print(f"[{time.monotonic() - T0:6.2f}s] {text}", flush=True)


class SetupError(Exception):
    pass


class Link:
    """One TCP forwarder. While it is down, its connections are closed and new ones are refused."""

    def __init__(self, target_port):
        self.target_port, self.up, self.writers = target_port, True, set()

    async def open(self):
        self.server = await asyncio.start_server(self.accept, "127.0.0.1", 0, limit=1 << 20)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    def set(self, up):
        self.up = up
        if not up:
            for writer in list(self.writers):
                writer.transport.abort()

    async def accept(self, reader, writer):
        if not self.up:
            return writer.transport.abort()
        try:
            peer_reader, peer_writer = await asyncio.open_connection(
                "127.0.0.1", self.target_port, limit=1 << 20)
        except OSError:
            return writer.transport.abort()
        if not self.up:
            peer_writer.transport.abort()
            return writer.transport.abort()
        pair = {writer, peer_writer}
        self.writers |= pair
        for w in pair:
            w.get_extra_info("socket").setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        async def pump(source, sink):
            try:
                while data := await source.read(1 << 18):
                    sink.write(data)
                    await sink.drain()
            except (OSError, asyncio.IncompleteReadError):
                pass
            finally:
                for w in pair:
                    w.transport.abort()

        try:
            await asyncio.gather(pump(reader, peer_writer), pump(peer_reader, writer),
                                 return_exceptions=True)
        finally:
            self.writers -= pair


class Replica:
    def __init__(self, cluster, index):
        self.cluster, self.index = cluster, index
        self.file = os.path.join(cluster.data, f"0_{index}.tigerbeetle")
        self.proc, self.starts, self.log = None, 0, None
        self.expected_down = True

    async def format(self):
        await self.cluster.run("format", "--cluster=0", f"--replica={self.index}",
                               f"--replica-count={self.cluster.n}", *self.cluster.development,
                               self.file, timeout=240)

    async def start(self):
        self.starts += 1
        self.log = os.path.join(self.cluster.dir, f"replica_{self.index}.{self.starts}.log")
        # --log-debug only makes the replica that holds the old vote print the votes it counts.
        debug = ["--experimental", "--log-debug"] if self.index == self.cluster.W else []
        with open(self.log, "wb") as log:
            self.proc = await asyncio.create_subprocess_exec(
                self.cluster.binary, "start",
                *(self.cluster.development or ["--cache-grid=128MiB"]), *debug,
                "--addresses=" + self.cluster.addresses(self.index), self.file,
                stdin=asyncio.subprocess.DEVNULL, stdout=log, stderr=log)
        self.expected_down = False

    async def kill(self):
        self.expected_down = True
        if self.proc.returncode is None:
            self.proc.kill()
        await self.proc.wait()

    def running(self):
        return self.proc is not None and self.proc.returncode is None

    def lines(self, pattern, log=None):
        with open(log or self.log, errors="replace") as f:
            return [line.rstrip() for line in f if re.search(pattern, line)]

    def logs(self):
        return [os.path.join(self.cluster.dir, f"replica_{self.index}.{k}.log")
                for k in range(1, self.starts + 1)]

    async def wait_log(self, pattern, timeout):
        """Returns the first line of the current log that matches."""
        deadline, rest = time.monotonic() + timeout, ""
        with open(self.log, errors="replace") as f:
            while True:
                stopped = not self.running()
                *lines, rest = (rest + f.read()).split("\n")
                for line in lines:
                    if re.search(pattern, line):
                        return line
                if stopped:
                    raise SetupError(f"replica {self.index} stopped; last lines of {self.log}:\n"
                                     + "\n".join(self.lines("")[-5:]))
                if time.monotonic() > deadline:
                    raise SetupError(f"replica {self.index}: no /{pattern}/ within {timeout}s")
                await asyncio.sleep(0.02)


class Repl:
    """An application that keeps its session: the interactive `tigerbeetle repl` on a terminal."""

    def __init__(self, cluster):
        self.cluster, self.text, self.changed = cluster, "", asyncio.Event()

    async def open(self):
        self.master, slave = pty.openpty()
        mode = termios.tcgetattr(slave)
        mode[1] &= ~termios.OPOST
        termios.tcsetattr(slave, termios.TCSANOW, mode)
        self.proc = await asyncio.create_subprocess_exec(
            self.cluster.binary, "repl", "--cluster=0", "--addresses=" + self.cluster.addresses(),
            stdin=slave, stdout=slave, stderr=slave)
        os.close(slave)
        asyncio.get_running_loop().add_reader(self.master, self.readable)
        await self.prompt()
        return self

    async def prompt(self):
        """The REPL reads what is typed only after it has asked for the cursor and the screen size.
        Its last output before that puts the cursor back to where `readable` said that it is."""
        await self.wait(lambda: self.text.endswith("\x1b[1;3H"), 30, "no prompt")

    def readable(self):
        try:
            data = os.read(self.master, 1 << 16).decode(errors="replace")
        except OSError:
            data = ""
        if not data:
            asyncio.get_running_loop().remove_reader(self.master)
        # The REPL asks the terminal for the position of the cursor, and for the size of the screen.
        for part in re.split(r"(\x1b\[6n)", data):
            if part == "\x1b[6n":
                size = self.text.endswith("\x1b[65535;65535H")
                os.write(self.master, b"\x1b[500;900R" if size else b"\x1b[1;3R")
            self.text += part
        self.changed.set()

    async def wait(self, condition, timeout, error):
        deadline = time.monotonic() + timeout
        while not condition():
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), max(0.001, deadline - time.monotonic()))
            except asyncio.TimeoutError:
                raise SetupError(f"client: {error} within {timeout}s") from None

    async def ask(self, statement, timeout=30):
        """Returns the reply as soon as its first complete object is on the screen."""
        await self.prompt()
        start = len(self.text)
        os.write(self.master, statement.encode() + b"\n")
        await self.wait(lambda: "\n}" in self.text[start:], timeout, f"no reply to: {statement}")
        reply = self.text[start:]
        return dict(re.findall(r'"(\w+)": "([^"]*)"', reply[reply.index("{"):]))

    def close(self):
        asyncio.get_running_loop().remove_reader(self.master)
        if self.proc.returncode is None:
            self.proc.kill()
        os.close(self.master)


class Cluster:
    def __init__(self, binary, directory, data, development, n):
        self.binary, self.dir, self.data, self.n = binary, directory, data, n
        self.development = ["--development"] if development else []
        self.W, self.L = 1, 2
        self.replicas = [Replica(self, i) for i in range(n)]
        self.panics = []

    async def open(self):
        self.ports = []
        while len(self.ports) < self.n:
            # Not a port that the system could give to an outgoing connection in the meantime.
            port = random.randrange(10000, 30000)
            with socket.socket() as s:
                if port not in self.ports and s.connect_ex(("127.0.0.1", port)) != 0:
                    self.ports.append(port)
        # Replica i connects to the replicas with a higher index (message_bus.zig, tick_connect).
        self.links = {(i, j): await Link(self.ports[j]).open()
                      for i in range(self.n) for j in range(i + 1, self.n)}
        self.client_links = [await Link(self.ports[j]).open() for j in range(self.n)]

    def addresses(self, replica=None):
        if replica is None:
            return ",".join(f"127.0.0.1:{link.port}" for link in self.client_links)
        return ",".join("127.0.0.1:" + str(
            self.ports[j] if j == replica else self.links[min(replica, j), max(replica, j)].port)
            for j in range(self.n))

    def connect(self, *groups, clients):
        """Only the replicas of a group reach each other. `clients`: the replicas they reach."""
        for (i, j), link in self.links.items():
            link.set(any(i in group and j in group for group in groups))
        for j, link in enumerate(self.client_links):
            link.set(j in clients)

    async def run(self, *args, timeout=60, check=True):
        proc = await asyncio.create_subprocess_exec(
            self.binary, *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            output = (await asyncio.wait_for(proc.communicate(), timeout))[0].decode()
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            if check:
                raise SetupError(f"timeout: tigerbeetle {' '.join(args)[:100]}") from None
            return None
        if check and proc.returncode != 0:
            raise SetupError(f"tigerbeetle {' '.join(args)[:100]}:\n{output[-800:]}")
        return output

    async def query(self, statement, timeout=15):
        """A new client. Returns None if there is no reply, or else the printed objects."""
        output = await self.run("repl", "--cluster=0", "--addresses=" + self.addresses(),
                                "--command=" + statement, timeout=timeout, check=False)
        if output is None:
            return None
        return [dict(re.findall(r'"(\w+)": "([^"]*)"', o))
                for o in re.findall(r"^\{\n.*?^\}", output, re.S | re.M)]

    async def supervise(self):
        """Reports every replica that stops by itself and starts it again."""
        while True:
            for r in self.replicas:
                if not r.expected_down and not r.running():
                    panic = (r.lines("panic") or ["(no message)"])[0]
                    self.panics.append((r.index, r.log, panic))
                    say(f"!!! replica {r.index} stopped by itself "
                        f"(exit status {r.proc.returncode}): {panic}")
                    r.expected_down = True
                    await asyncio.sleep(0.5)
                    await r.start()
            await asyncio.sleep(0.05)


# A replica that has fallen behind a checkpoint gets there by repairing its log or by state sync.
PAST_THE_CHECKPOINT = "commit_checkpoint_superblock_callback|sync: ops="


def durable_view(text):
    return {key: int(value) for key, value in
            re.findall(r"vsr_state\.(view|log_view|commit_max)=(\d+)", text)}


class Scenario:
    def __init__(self, cluster, args):
        self.c, self.R, self.args, self.n = cluster, cluster.replicas, args, cluster.n
        self.W, self.L, self.everyone = cluster.W, cluster.L, list(range(cluster.n))
        self.lagging = [0] if self.n == 5 else [0, 5]
        self.voters = [i for i in self.everyone if i not in (self.W, self.L)]
        self.quorum = {5: 3, 6: 4}[self.n]
        self.old_vote = 2 + (self.n - 1)  # L gives up view 2 and jumps to the next view of W

    async def run(self):
        await self.start_the_cluster()
        try:
            if self.args.scenario == "plain":
                await self.load()
                await self.lose_the_disk(cut_off=[])
                await self.recover()
                await self.commit_the_transfer("no network fault", crash=True)
            else:
                await self.fall_behind()
                await self.vote_for_a_later_view()
                await self.lose_the_disk(cut_off=[self.W])
                if self.args.control == "later-view":
                    await self.change_views()
                await self.recover()
                await self.split()
            return await self.heal_and_look_up()
        finally:
            self.app.close()

    async def start_the_cluster(self):
        await asyncio.gather(*(r.format() for r in self.R))
        say(f"{self.n} replicas are formatted")
        await self.c.open()
        await asyncio.gather(*(r.start() for r in self.R))
        await asyncio.gather(*(r.wait_log("listening on", 120) for r in self.R))
        await self.R[self.W].wait_log("status: view=1..1 primary", 120)
        say(f"{self.n} replicas are running")
        self.app = await Repl(self.c).open()
        await self.app.ask(f"create_accounts id=1 {LEDGER}, id=2 {LEDGER}")
        await self.transfer(1, 1)
        say(f"view 1, primary {self.W}; the application has a session and commits transfer 1")

    async def transfer(self, ident, amount, timeout=60, then=lambda: None):
        reply = await self.app.ask(f"create_transfers id={ident} debit_account_id=1 "
                                   f"credit_account_id=2 amount={amount} {LEDGER}", timeout)
        then()
        assert reply["status"].endswith(".created"), reply
        return reply

    async def load(self):
        """One operation per transfer: enough for a checkpoint, which takes 960 operations."""
        await self.c.run("benchmark", "--addresses=" + self.c.addresses(), "--account-count=2",
                         "--transfer-count=1010", "--transfer-batch-count=1", "--clients=8",
                         "--query-count=0", timeout=90 if self.c.development else 420)

    async def fall_behind(self):
        behind = [self.L, *self.lagging]
        ahead = [i for i in self.everyone if i not in behind]
        self.c.connect(behind, ahead, clients=ahead)
        await self.load()
        for i in ahead:
            await self.R[i].wait_log(PAST_THE_CHECKPOINT, 20)
        say(f"replicas {behind} are cut off and lag; {ahead} have passed a checkpoint")

    async def vote_for_a_later_view(self):
        c, R, W, L = self.c, self.R, self.W, self.L
        c.connect(self.voters, clients=[])
        for i in self.lagging:
            c.links[min(i, L), max(i, L)].set(True)
        await R[L].wait_log("transition_to_view_change_status: view=1..2 ", 30)
        await asyncio.sleep(0.8)  # a vote is repeated every 500 ms, a view times out after 5 s
        say(f"replica {W} is cut off; {self.voters} vote for view 2; {L} reaches only "
            f"{self.lagging} and has the votes of {self.lagging}")
        c.connect(self.voters, [W, L], clients=self.voters)
        jump = f"transition_to_view_change_status: view=2..{self.old_vote} "
        await R[L].wait_log(jump, 20)
        await R[W].wait_log(jump, 20)
        await asyncio.sleep(1.2)
        forfeit = R[L].lines("lagging primary; forfeiting")[0]
        say(f"replica {L}: {forfeit.split(': ', 1)[1]}")

    async def lose_the_disk(self, cut_off):
        c, R, L = self.c, self.R, self.L
        await R[L].kill()
        self.lost = durable_view(await c.run("inspect", "superblock", R[L].file))
        os.unlink(R[L].file)
        rest = [i for i in self.everyone if i != L and i not in cut_off]
        c.connect(rest, clients=rest)
        say(f"the machine and the disk of replica {L} are lost (its data file had {self.lost}); "
            f"cut off: {cut_off}")
        if cut_off:
            await self.primary_from(3)
            for i in self.lagging:  # nothing can be committed before: they are part of the quorum
                await R[i].wait_log(PAST_THE_CHECKPOINT, 90)
        await self.transfer(2, 1)
        if cut_off and await self.primary_from(3) != (3, 3):
            raise SetupError(f"the cluster has left view 3: {await self.primary_from(3)}")
        say(f"{rest} go on; transfer 2 is committed")

    async def change_views(self):
        view = 3
        while view + 2 <= self.old_vote:
            primary = self.R[view % self.n]
            await primary.kill()
            await primary.start()
            view, _ = await self.primary_from(view + 1)
        say(f"CONTROL: the primary was restarted several times; {self.voters} are now in view "
            f"{view}")

    async def primary_from(self, view):
        """Waits until a replica other than W has started `view`, or a later one, as its primary.
        Returns the latest such view and the replica."""
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            started = [(int(re.search(r"\.\.(\d+) primary", line)[1]), r.index)
                       for r in self.R if r.index != self.W and r.running()
                       for line in r.lines(r"status: view=\d+\.\.\d+ primary")]
            if started and max(started)[0] >= view:
                return max(started)
            await asyncio.sleep(0.1)
        raise SetupError(f"no primary for view {view} or later")

    async def recover(self):
        """docs/operating/recovering.md"""
        c, R, L = self.c, self.R, self.L
        output = await c.run("recover", "--cluster=0", "--addresses=" + c.addresses(),
                             f"--replica={L}", f"--replica-count={self.n}", *c.development,
                             R[L].file, timeout=120)
        self.state = durable_view(await c.run("inspect", "superblock", R[L].file))
        say(f"`tigerbeetle recover` for replica {L}: "
            f"{output.strip().splitlines()[-1].rsplit(': ', 1)[-1]}; the new data file has "
            f"{self.state}")
        connected = self.everyone if self.args.scenario == "plain" else sorted([*self.voters, L])
        c.connect(connected, clients=connected)
        await R[L].start()
        self.view, self.P = await self.primary_from(self.state["view"])
        await self.transfer(3, 1)
        await R[L].wait_log("status: view=.* backup", 30)
        await R[L].wait_log(PAST_THE_CHECKPOINT, 60)
        say(f"replica {L} is back and has caught up; view {self.view}, primary {self.P}; "
            f"transfer 3 is committed")
        await asyncio.sleep(4)  # everybody gets all ops and knows that they are committed

    async def split(self):
        c, R, W = self.c, self.R, self.W
        others = [i for i in self.everyone if i not in (W, self.L, self.P)]
        near, far = sorted([self.P, self.L, others[0]]), others[1:]
        if self.args.control == "restart":
            await R[W].kill()
            await R[W].start()
            say(f"CONTROL: replica {W} restarts, which removes the old vote from its memory")
            await R[W].wait_log("transition_to_view_change_status", 20)
        if self.args.scenario == "crash":
            await self.other_side_connects(near, [W, *far])
            await self.commit_the_transfer(f"split {near} | {[W, *far]}", crash=True)
        else:
            c.connect(near, [W], far, clients=near)
            await self.commit_the_transfer(f"split {near} | {[W]} | {far}", crash=False)
            await asyncio.sleep(1.0)  # all of `near` learn that it is committed
            await self.other_side_connects(near, [W, *far])

    async def other_side_connects(self, near, minority):
        """W reaches `far`. An old vote of L is the only one that it can have from `near`."""
        self.c.connect(near, minority, clients=near)
        W, reach = self.W, f"{len(minority)} of {self.n} replicas (a quorum is {self.quorum})"
        started = f"status: view={self.old_vote}..{self.old_vote} primary"
        if self.args.control == "restart" or self.view > self.old_vote:
            await asyncio.sleep(8)
            say(f"split {near} | {minority}: after 8 s, replica {W} "
                f"{'HAS' if self.R[W].lines(started) else 'has not'} started view {self.old_vote}; "
                f"it reaches {reach}")
            return
        await self.R[W].wait_log(started, 30)
        say(f"split {near} | {minority}: replica {W} has STARTED view {self.old_vote} as its "
            f"primary, with {reach}")
        for line in self.R[W].lines(r"on_join_view: jv: replica=\d")[-self.quorum:]:
            say(f"      vote counted by {W}: {line.split('jv: ', 1)[1]}")

    async def commit_the_transfer(self, situation, crash):
        primary = self.R[self.P]

        def then():
            if crash:
                primary.expected_down = True
                primary.proc.kill()

        reply = await self.transfer(VICTIM, AMOUNT, 60, then)
        say(f"{situation}: transfer {VICTIM} is committed in view {self.view}; reply to the "
            f"application: {json.dumps(reply)}")
        if crash:
            await primary.proc.wait()
            say(f"replica {self.P}, the primary of view {self.view}, has crashed right after it")

    async def heal_and_look_up(self):
        c, R = self.c, self.R
        supervisor = asyncio.create_task(c.supervise())
        try:
            c.connect(self.everyone, clients=self.everyone)
            say("all links are up")
            await asyncio.sleep(1.5)
            if self.args.scenario != "heal":
                await R[self.P].start()
                say(f"replica {self.P} starts again")
            await asyncio.sleep(4)

            asked, found = time.monotonic(), None
            while found is None and time.monotonic() - asked < 90:
                found = await c.query(f"lookup_transfers id={VICTIM}")
                if found is None:
                    say("a new client: no answer within 15 s")
            earlier = await c.query("lookup_transfers id=1, id=2, id=3") or []
            account = await c.query("lookup_accounts id=1") or [{}]
            say(f"a new client: lookup_transfers id={VICTIM}: {found}")
            say(f"a new client: lookup_transfers id=1, 2, 3: {[t.get('id') for t in earlier]}")
            say(f"a new client: lookup_accounts id=1: debits_posted="
                f"{account[0].get('debits_posted')}")
            if found == []:
                again = await c.query(f"create_transfers id={VICTIM} debit_account_id=1 "
                                      f"credit_account_id=2 amount={AMOUNT} {LEDGER}")
                say(f"a new client: create_transfers id={VICTIM} again: {again}")
            try:
                await self.app.ask("lookup_accounts id=1", 8)
                say("the application that has the acknowledgement: its next request is answered")
            except SetupError as error:
                say(f"the application that has the acknowledgement: its next request hangs: "
                    f"{error}")
            await asyncio.sleep(1)
            running = [r.index for r in R if r.running()]
        finally:
            supervisor.cancel()
        views = [(r.lines("status: view=") or ["?"])[-1].split("status: ")[-1] for r in R]
        stopped = {i: sum(p[0] == i for p in c.panics) for i in self.everyone}
        say(f"running replicas: {running}; failed assertions per replica: "
            f"{ {i: k for i, k in stopped.items() if k} }; last views: {views}")
        return "UNAVAILABLE" if found is None else "PRESENT" if found else "LOST"


async def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--binary", default=os.environ.get("TIGERBEETLE", "tigerbeetle"))
    parser.add_argument("--dir", help="for the logs (default: a temporary directory)")
    parser.add_argument("--data", help="for the data files, 1.1 GiB per replica (default: --dir)")
    parser.add_argument("--development", action="store_true",
                        help="pass --development to format, start and recover: needed for a file "
                             "system without Direct IO, for example a RAM disk")
    parser.add_argument("--replicas", type=int, default=5, choices=[5, 6])
    parser.add_argument("--scenario", default="crash", choices=["crash", "heal", "plain"])
    parser.add_argument("--control", choices=["restart", "later-view"])
    parser.add_argument("--keep-data", action="store_true", help="do not delete the data files")
    args = parser.parse_args()
    args.binary = shutil.which(args.binary) or sys.exit(f"no such binary: {args.binary}")
    directory = args.dir or tempfile.mkdtemp(prefix="recover_forgotten_vote_")
    os.makedirs(directory, exist_ok=True)
    data = args.data or directory
    os.makedirs(data, exist_ok=True)
    cluster = Cluster(args.binary, directory, data, args.development, args.replicas)
    say(f"replicas={args.replicas} scenario={args.scenario} control={args.control} "
        f"development={args.development} logs={directory}")
    try:
        say((await cluster.run("version")).strip())
        outcome = await Scenario(cluster, args).run()
        meaning = {
            "LOST": f"BUG: the cluster has acknowledged transfer {VICTIM}, and it is gone",
            "UNAVAILABLE": f"the cluster has acknowledged transfer {VICTIM}, and does not answer",
            "PRESENT": f"the acknowledged transfer {VICTIM} is still there",
        }[outcome]
        say(f"RESULT {outcome}: {meaning}")
        return {"LOST": 0, "PRESENT": 1, "UNAVAILABLE": 3}[outcome]
    except SetupError as error:
        say(f"SETUP FAILED: {error}")
        return 2
    finally:
        for r in cluster.replicas:
            if r.running():
                r.expected_down = True
                r.proc.send_signal(signal.SIGKILL)
                await r.proc.wait()
            if not args.keep_data and os.path.exists(r.file):
                os.unlink(r.file)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)  # clean up
    sys.exit(asyncio.run(main()))
