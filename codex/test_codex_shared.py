"""python3 codex/test_codex_shared.py — no Codex, no login, no unit: a fake server on a socket of its own."""
import base64
import importlib.machinery
import importlib.util
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = HERE + '/codex-shared'
sys.dont_write_bytecode = True


def load():
    loader = importlib.machinery.SourceFileLoader('codex_shared', SCRIPT)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader('codex_shared', loader))
    loader.exec_module(mod)
    return mod


class FakeServer:
    """Answers each call with {'echo': params}; what it got is in .got."""

    def __init__(self, path, version='1.2.3', also=None):
        self.got, self.version, self.also = [], version, also
        self.s = socket.socket(socket.AF_UNIX)
        self.s.bind(path)
        self.s.listen()
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                c, _ = self.s.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(c,), daemon=True).start()

    def frame(self, data, op=1, fin=True):
        n = len(data)
        size = bytes([n]) if n < 126 else b'\x7e' + struct.pack('>H', n) if n < 65536 else b'\x7f' + struct.pack('>Q', n)
        return bytes([(0x80 if fin else 0) | op]) + size + data

    def serve(self, c):
        f = c.makefile('rb')
        while f.readline().strip():
            pass
        c.sendall(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n')
        while True:
            h = f.read(2)
            if len(h) < 2:
                return
            n = h[1] & 127
            n = struct.unpack('>H', f.read(2))[0] if n == 126 else struct.unpack('>Q', f.read(8))[0] if n == 127 else n
            k = f.read(4)
            data = bytes(b ^ k[i % 4] for i, b in enumerate(f.read(n)))
            if h[0] & 15 != 1:
                continue
            d = json.loads(data)
            self.got.append(d)
            if 'id' in d:
                res = {'userAgent': f'x/{self.version} (Linux)'} if d['method'] == 'initialize' else {'echo': d['params']}
                out = json.dumps({'id': d['id'], 'result': res}).encode()
                if self.also:
                    c.sendall(self.frame(json.dumps(self.also).encode()))
                half = len(out) // 2  # a ping, then the answer in two frames
                c.sendall(self.frame(b'hi', 9) + self.frame(out[:half], 1, False) + self.frame(out[half:], 0))


class Shared(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.env = {k: os.environ.get(k) for k in ('XDG_RUNTIME_DIR', 'CODEX_SHARED_UNIT', 'CODEX_SHARED_HOME',
                                                   'CODEX_SHARED_REGISTER')}
        os.environ.update(XDG_RUNTIME_DIR=self.dir.name, CODEX_SHARED_UNIT='t', CODEX_SHARED_HOME=self.dir.name,
                          CODEX_SHARED_REGISTER=self.dir.name + '/register')
        self.addCleanup(lambda: [os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in self.env.items()])
        self.m = load()
        self.real_start_register = self.m.start_register
        self.m.start_register = lambda: None  # a user unit
        # Codex binaries that print a version, and say so when they are run as Codex
        self.m.PLACES = (self.dir.name + '/*/codex',)
        for v in ('0.177.0-alpha.2.1', '0.177.3'):
            os.mkdir(f'{self.dir.name}/{v}')
            with open(f'{self.dir.name}/{v}/codex', 'w') as f:
                f.write(f'#!/bin/sh\n[ "$1" = --version ] && echo codex-cli {v} && exit\necho "ran $CODEX_HOME $*"\n')
            os.chmod(f'{self.dir.name}/{v}/codex', 0o755)

    def test_the_newest_codex_is_picked(self):
        v = ['0.177.3', '0.177.0-alpha.2.1', '0.177.0', '0.99.1', '0.178.0-alpha.1']
        self.assertEqual(sorted(v, key=self.m.order), ['0.99.1', '0.177.0-alpha.2.1', '0.177.0', '0.177.3', '0.178.0-alpha.1'])
        self.assertEqual(self.m.newest()[0], '0.177.3')

    def test_only_vs_codes_private_server_becomes_a_bridge(self):
        yes = self.m.is_private_server
        self.assertTrue(yes(['-c', 'a=b', 'app-server', '--analytics-default-enabled']))
        for args in (['exec', 'hi'], ['app-server', 'proxy'], ['app-server', '--listen', 'unix://x'], ['app-server', '--help'], ['--version']):
            self.assertFalse(yes(args), args)

    def test_calls_of_every_size_come_back_whole(self):
        FakeServer(self.m.SOCK)
        c = self.m.Client()
        for n in (3, 200, 70000):
            self.assertEqual(c.call('x', {'t': 'é' * n}), {'echo': {'t': 'é' * n}})

    def launches(self, version, sessions=()):
        FakeServer(self.m.SOCK, version)
        calls = []
        self.m.launch = lambda: calls.append(1)
        self.m.Client.sessions = lambda c: [{'status': {'type': s}} for s in sessions]
        self.lock = self.m.ensure()
        return len(calls)

    def test_a_server_on_the_newest_codex_is_left_alone(self):
        self.assertEqual(self.launches('0.177.3', ['idle']), 0)

    def test_an_older_server_is_replaced_when_no_session_works(self):
        self.assertEqual(self.launches('0.177.0', ['idle']), 1)

    def test_an_older_server_stays_while_a_session_works(self):
        self.assertEqual(self.launches('0.177.0', ['idle', 'active']), 0)

    def test_an_older_server_stays_while_something_is_connected(self):
        import fcntl
        other = open(self.m.LOCK, 'a')
        fcntl.flock(other, fcntl.LOCK_SH)
        self.assertEqual(self.launches('0.177.0', ['idle']), 0)

    def test_no_server_is_started(self):
        calls = []
        self.m.launch = lambda: calls.append(1)
        self.m.ensure()
        self.assertEqual(len(calls), 1)

    def test_the_bridge_joins_stdin_and_stdout_to_the_server(self):
        srv = FakeServer(self.m.SOCK, '0.177.3')
        code = (f'import importlib.machinery as a, importlib.util as b, sys\n'
                f'sys.dont_write_bytecode = True\n'
                f'l = a.SourceFileLoader("s", {SCRIPT!r}); m = b.module_from_spec(b.spec_from_loader("s", l)); l.exec_module(m)\n'
                f'm.PLACES = ({self.dir.name + "/*/codex"!r},); m.Client.sessions = lambda c: []; m.start_register = lambda: None\n'
                f'm.main(["app-server", "--analytics-default-enabled"])')
        p = subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        p.stdin.write('{"id":7,"method":"hello","params":{"a":1}}\n')
        p.stdin.flush()
        self.assertEqual(json.loads(p.stdout.readline()), {'id': 7, 'result': {'echo': {'a': 1}}})
        p.stdin.close()
        self.assertEqual(p.wait(10), 0)
        p.stdout.close()
        self.assertIn({'id': 7, 'method': 'hello', 'params': {'a': 1}}, srv.got)

    def test_a_shared_server_that_cannot_start_leaves_vs_code_its_own(self):
        ran = []
        self.m.launch = lambda: (_ for _ in ()).throw(self.m.Down('no systemd'))
        self.m.os = type('os', (), {**{k: getattr(os, k) for k in dir(os) if not k.startswith('__')},
                                    'execv': staticmethod(lambda b, a: ran.append((b, a)))})
        err, sys.stderr = sys.stderr, open(os.devnull, 'w')
        self.addCleanup(lambda: (sys.stderr.close(), setattr(sys, 'stderr', err)))
        self.m.as_codex(['app-server', '--analytics-default-enabled'])
        self.assertEqual(ran[0][1][1:], ['app-server', '--analytics-default-enabled'])
        self.assertTrue(ran[0][0].endswith('0.177.3/codex'))
        os.environ.pop('CODEX_HOME', None)

    # ---- the register ----
    def register(self):
        reg = self.m.Register()
        self.client = type('C', (), {'threads': {}, 'sessions': lambda c: list(c.threads.values()),
                                     'call': lambda c, m, p: {'thread': c.threads[p['threadId']]}})()
        return reg

    def thread(self, tid, kind='idle', flags=(), **more):
        t = {'id': tid, 'cwd': '/work', 'name': None, 'preview': '', 'ephemeral': False, 'parentThreadId': None,
             'source': 'vscode', 'createdAt': 100, 'updatedAt': 100, 'path': f'/s/{tid}.jsonl',
             'status': {'type': kind, 'activeFlags': list(flags)}, **more}
        self.client.threads[tid] = t
        return t

    def on_disk(self, tid):
        try:
            with open(f'{self.m.REGISTER}/{tid}.json') as f:
                return json.load(f)
        except FileNotFoundError:
            return None

    def status(self, reg, tid, kind, *flags):
        reg.take(self.client, {'method': 'thread/status/changed',
                               'params': {'threadId': tid, 'status': {'type': kind, 'activeFlags': list(flags)}}})
        rec = self.on_disk(tid)
        return rec and (rec['status'], rec['waitingFor'])

    def test_a_session_is_followed_from_start_to_finish(self):
        reg = self.register()
        reg.take(self.client, {'method': 'thread/started', 'params': {'thread': self.thread('a')}})
        self.assertEqual(self.on_disk('a')['status'], 'idle')
        self.client.threads['a']['preview'] = 'Fix the\n  walk recorder'  # filled in once the first turn begins
        self.assertEqual(self.status(reg, 'a', 'active'), ('busy', ''))
        self.assertEqual(self.on_disk('a')['name'], 'Fix the walk recorder')
        self.assertEqual(self.status(reg, 'a', 'active', 'waitingOnApproval'), ('waiting', 'your permission'))
        self.assertEqual(self.status(reg, 'a', 'active', 'waitingOnUserInput'), ('waiting', 'your answer'))
        self.assertEqual(self.status(reg, 'a', 'idle'), ('idle', ''))
        self.client.threads['a']['name'] = 'walk-fix'
        reg.take(self.client, {'method': 'thread/name/updated', 'params': {'threadId': 'a'}})
        self.assertEqual(self.on_disk('a')['name'], 'walk-fix')
        reg.take(self.client, {'method': 'thread/closed', 'params': {'threadId': 'a'}})
        self.assertEqual((self.on_disk('a')['status'], self.on_disk('a')['loaded']), ('idle', False))
        reg.take(self.client, {'method': 'thread/archived', 'params': {'threadId': 'a'}})
        self.assertIsNone(self.on_disk('a'))

    def test_one_opened_only_to_read_leaves_when_it_is_closed(self):
        reg = self.register()
        reg.take(self.client, {'method': 'thread/started', 'params': {'thread': self.thread('old')}})
        self.assertEqual(self.status(reg, 'old', 'notLoaded'), None)

    def test_subagents_and_throwaway_sessions_are_not_in_it(self):
        reg = self.register()
        for tid, more in (('sub', {'parentThreadId': 'a'}), ('sub2', {'source': {'subAgent': 'review'}}), ('tmp', {'ephemeral': True})):
            self.thread(tid, **more)
            self.assertEqual(self.status(reg, tid, 'active'), None, tid)

    def test_a_new_writer_takes_the_servers_word_over_the_old_records(self):
        reg = self.register()
        for tid in ('done', 'still', 'stale'):
            reg.take(self.client, {'method': 'thread/started', 'params': {'thread': self.thread(tid)}})
            self.status(reg, tid, 'active')
        reg.put('stale', status='idle', statusUpdatedAt=0)
        threads = self.client.threads
        reg = self.register()
        self.client.threads = {'still': threads['still'] | {'status': {'type': 'active', 'activeFlags': []}}}
        self.thread('fresh', updatedAt=self.m.time.time())
        reg.catch_up(self.client)
        self.assertEqual({t: self.on_disk(t) and self.on_disk(t)['status'] for t in ('done', 'still', 'stale', 'fresh')},
                         {'done': 'idle', 'still': 'busy', 'stale': None, 'fresh': 'idle'})
        self.assertTrue(self.on_disk('fresh')['ran'])

    def test_what_arrives_while_a_call_waits_is_heard_after_it(self):
        FakeServer(self.m.SOCK, also={'method': 'thread/closed', 'params': {'threadId': 'a'}})
        c = self.m.Client()
        c.call('x', {})
        self.assertEqual(next(c.heard())['method'], 'thread/closed')

    def test_one_writer_at_a_time(self):
        import fcntl
        ran = []
        self.m.subprocess = type('S', (), {'run': staticmethod(lambda *a, **k: ran.append(a[0]))})
        self.real_start_register()
        self.assertEqual(ran[0][-1], '--register')
        with open(self.m.REGISTER_LOCK, 'a') as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.real_start_register()
            self.m.register()  # ends at once
        self.assertEqual(len(ran), 1)


if __name__ == '__main__':
    unittest.main(warnings='ignore')  # the fake server's sockets end with the process
