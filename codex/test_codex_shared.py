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

    def __init__(self, path, version='1.2.3'):
        self.got, self.version = [], version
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
                half = len(out) // 2  # a ping, then the answer in two frames
                c.sendall(self.frame(b'hi', 9) + self.frame(out[:half], 1, False) + self.frame(out[half:], 0))


class Shared(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.env = {k: os.environ.get(k) for k in ('XDG_RUNTIME_DIR', 'CODEX_SHARED_UNIT', 'CODEX_SHARED_HOME')}
        os.environ.update(XDG_RUNTIME_DIR=self.dir.name, CODEX_SHARED_UNIT='t', CODEX_SHARED_HOME=self.dir.name)
        self.addCleanup(lambda: [os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in self.env.items()])
        self.m = load()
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
                f'm.PLACES = ({self.dir.name + "/*/codex"!r},); m.Client.sessions = lambda c: []\n'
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


if __name__ == '__main__':
    unittest.main(warnings='ignore')  # the fake server's sockets end with the process
