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

    def __init__(self, path, version='1.2.3', also=None, guards=None):
        """`guards` is what `hooks/list` says each of codex-shared's hooks is; none is named without it."""
        self.got, self.version, self.also, self.guards = [], version, also, guards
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
            threading.Thread(target=self.quietly, args=(c,), daemon=True).start()

    def quietly(self, c):
        try:
            self.serve(c)
        except OSError:
            pass  # it only looked whether someone answers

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
                if d['method'] == 'hooks/list':
                    res = {'data': [{'hooks': [{'eventName': e, 'command': HERE + '/claude-hooks', 'trustStatus': self.guards}
                                               for e in ('preToolUse', 'permissionRequest', 'sessionStart', 'subagentStart')
                                               if self.guards]}]}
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
        self.settings(self.m.FEATURES)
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

    def settings(self, now):
        with open(self.m.STARTED_AS, 'w') as f:
            json.dump(now, f)

    def launches(self, version, sessions=(), guards='trusted'):
        FakeServer(self.m.SOCK, version, guards=guards)
        calls = []
        self.m.launch = lambda: calls.append(1)
        self.m.Client.sessions = lambda c: [{'status': {'type': s}} for s in sessions]
        self.lock = self.m.ensure()
        return len(calls)

    def test_a_server_on_the_newest_codex_is_left_alone(self):
        self.assertEqual(self.launches('0.177.3', ['idle']), 0)

    def test_an_older_server_is_replaced_when_no_session_works(self):
        self.assertEqual(self.launches('0.177.0', ['idle']), 1)

    def test_a_server_started_with_other_settings_is_replaced_the_same_way(self):
        self.settings(['-c', 'what it was before'])
        self.assertEqual(self.launches('0.177.3', ['idle']), 1)

    def test_a_server_started_with_other_settings_stays_while_a_session_works(self):
        self.settings(['-c', 'what it was before'])
        self.assertEqual(self.launches('0.177.3', ['active']), 0)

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
        srv = FakeServer(self.m.SOCK, '0.177.3', guards='trusted')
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
        self.addCleanup(lambda: os.environ.pop('CODEX_HOME', None))
        self.codex_with_hooks()
        self.m.as_codex(['app-server', '--analytics-default-enabled'])
        self.assertEqual(ran[0][1][1:-4], self.m.FEATURES)  # its tools and guards, and the guards' trust
        self.assertTrue(ran[0][1][-3].startswith('hooks.state='))
        self.assertEqual(ran[0][1][-2:], ['app-server', '--analytics-default-enabled'])
        self.assertTrue(ran[0][0].endswith('0.177.3/codex'))
        self.m.as_codex(['exec', 'hi'])
        self.assertEqual(ran[1][1][1:], ['exec', 'hi'])
        for broken in ({'untrusting': 'SessionStart'}, {'off': 'PreToolUse', 'only_in': self.dir.name}):  # its login's home
            self.codex_with_hooks(**broken)
            with self.assertRaises(self.m.Unguarded):
                self.m.as_codex(['app-server'])
        self.codex_with_hooks()
        self.m.launch = lambda: (_ for _ in ()).throw(self.m.Unguarded('the shared one has none'))
        with self.assertRaises(self.m.Unguarded):  # no way round it through a private one
            self.m.as_codex(['app-server'])
        self.assertEqual(len(ran), 2)

    # ---- the guards ----
    def codex_with_hooks(self, untrusting='', without='', off='', only_in=''):
        """A Codex that lists the hooks its settings name, trusted when they also give the right fingerprint."""
        path = f'{self.dir.name}/0.177.3/codex'
        with open(path, 'w') as f:
            f.write(f"""#!{sys.executable} -I
import json, os, re, sys
if sys.argv[1] == '--version':
    sys.exit(print('codex-cli 0.177.3'))
said = ' '.join(sys.argv)
hooks = []
for event, command in re.findall(r'hooks\\.(\\w+)=\\[.*?command="([^"]*)"', said):
    name = event[0].lower() + event[1:]
    ok = f'"k:{{event}}"={{{{enabled=true,trusted_hash="h:{{event}}"}}}}' in said and event != {untrusting!r}
    if event != {without!r}:
        hooks.append({{'key': 'k:' + event, 'eventName': name, 'command': command, 'currentHash': 'h:' + event,
                       'enabled': event != {off!r} or {only_in!r} not in ('', os.environ['CODEX_HOME']), 'trustStatus': 'trusted' if ok else 'untrusted'}})
hooks.append({{'key': 'x', 'eventName': 'preToolUse', 'command': 'another', 'trustStatus': 'untrusted'}})
with open({self.dir.name!r} + '/homes', 'a') as f:
    f.write(os.environ['CODEX_HOME'] + '\\n')
for line in sys.stdin:
    m = json.loads(line)
    if 'id' in m:
        print(json.dumps({{'method': 'noise', 'id': 2}}))
        print(json.dumps({{'id': m['id'], 'result': {{'data': [{{'hooks': hooks}}]}} if m['id'] == 2 else {{}}}}), flush=True)
""")
        return path

    def test_a_server_gets_its_guards_trusted(self):
        binary = self.codex_with_hooks()
        self.assertEqual(set(self.m.trust(self.m.throwaway(binary, self.m.FEATURES)).values()), {'untrusted'})
        settings = self.m.guarded(binary)
        self.assertEqual(set(self.m.trust(self.m.throwaway(binary, settings)).values()), {'trusted'})
        with open(self.dir.name + '/homes') as f:  # never the login's
            self.assertFalse([h for h in f.read().split() if h == self.dir.name or os.path.exists(h)])

    def test_a_guard_that_is_not_on_stops_the_start(self):
        self.m.subprocess = type('S', (), {**vars(subprocess), 'run': staticmethod(
            lambda cmd, **k: subprocess.run(cmd, **k) if cmd[1:] == ['--version'] else self.fail(cmd))})
        for broken in ({'untrusting': 'PreToolUse'}, {'without': 'PreToolUse'}, {'off': 'SubagentStart'}):
            self.codex_with_hooks(**broken)
            with self.assertRaisesRegex(self.m.Down, list(broken.values())[0]):
                self.m.launch()  # the server that runs is not stopped for one that can't start

    def test_a_started_server_whose_guards_are_off_is_stopped(self):
        self.codex_with_hooks()
        FakeServer(self.m.SOCK, '0.177.3')  # answers hooks/list with no hooks
        ran = []

        def run(cmd, **k):
            if cmd[1:] == ['--version']:
                return subprocess.run(cmd, **k)
            ran.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, '', '')
        self.m.subprocess = type('S', (), {**vars(subprocess), 'run': staticmethod(run)})
        self.m.os = type('os', (), {**{k: getattr(os, k) for k in dir(os) if not k.startswith('__')},
                                    'unlink': staticmethod(lambda p: None)})
        with self.assertRaisesRegex(self.m.Down, 'guards are not all on'):
            self.m.launch()
        self.assertEqual([c[:3] for c in ran], [['systemctl', '--user', 'stop'], ['systemd-run', '--user', '--quiet'],
                                                ['systemctl', '--user', 'stop']])

    def test_a_running_server_without_the_guards_is_not_used(self):
        self.settings(['-c', 'from before the guards'])
        for guards in (None, 'untrusted'):
            if os.path.exists(self.m.SOCK):
                os.unlink(self.m.SOCK)
            srv = FakeServer(self.m.SOCK, '0.177.3', guards=guards)
            self.m.launch = lambda: self.fail('launched over a working session')
            self.m.Client.sessions = lambda c: [{'id': 'a', 'status': {'type': 'active'}}]
            for use in (lambda: self.m.new('hi', '/'), lambda: self.m.send('a', 'hi'), self.m.bridge):
                with self.assertRaisesRegex(self.m.Unguarded, 'systemctl --user stop'):
                    use()
            self.assertNotIn('thread/start', [d['method'] for d in srv.got])
            self.assertNotEqual(set(self.m.status()['guards'].values()), {'trusted'})  # it can still be looked at

    def test_a_start_cut_short_is_not_taken_for_a_good_one(self):
        self.codex_with_hooks()
        FakeServer(self.m.SOCK, '0.177.3', guards='trusted')
        ran = []

        def run(cmd, **k):
            if cmd[1:] == ['--version']:
                return subprocess.run(cmd, **k)
            ran.append(cmd[2])
            return subprocess.CompletedProcess(cmd, 0, '', '')
        self.m.subprocess = type('S', (), {**vars(subprocess), 'run': staticmethod(run)})
        self.m.os = type('os', (), {**{k: getattr(os, k) for k in dir(os) if not k.startswith('__')},
                                    'unlink': staticmethod(lambda p: None if p == self.m.SOCK else os.unlink(p))})
        self.m.launch()
        self.assertTrue(self.m.same_settings())

        def gone(c):
            raise BrokenPipeError
        self.m.hooks_of = gone
        with self.assertRaises(BrokenPipeError):
            self.m.launch()
        self.assertFalse(self.m.same_settings())
        self.assertEqual(ran[-1], 'stop')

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
            f.write(self.m.version_stamp())
            f.flush()
            self.real_start_register()
            self.m.register()  # ends
            self.assertEqual(len(ran), 1)
            f.truncate(0)
            f.write(SCRIPT.replace('/codex-shared', '/test_codex_shared.py') + ' 1')  # another checkout's: left alone
            f.flush()
            self.real_start_register()
            self.assertEqual(len(ran), 1)
            f.truncate(0)
            f.write('/removed/codex-shared 1')
            f.flush()
            self.real_start_register()
        self.assertEqual([ran[1][2], ran[1][3], ran[2][-1]], ['stop', 't-register', '--register'])

    def test_a_subagents_question_shows_on_its_session(self):
        reg = self.register()
        for tid, more in (('a', {}), ('b', {'parentThreadId': 'a'}), ('c', {'parentThreadId': 'b'})):
            self.thread(tid, **more)
            self.status(reg, tid, 'active')
        self.status(reg, 'c', 'active', 'waitingOnApproval')
        self.assertEqual((self.on_disk('a')['status'], self.on_disk('a')['waitingFor']), ('waiting', 'your permission'))
        self.status(reg, 'c', 'active')
        self.assertEqual(self.on_disk('a')['status'], 'busy')
        self.status(reg, 'c', 'active', 'waitingOnApproval')
        self.status(reg, 'c', 'notLoaded')
        self.assertEqual(self.status(reg, 'a', 'idle'), ('idle', ''))
        self.assertEqual((self.on_disk('b'), self.on_disk('c')), (None, None))

    def test_a_refused_read_loses_no_session(self):
        reg = self.register()
        self.thread('a')
        real, tries = self.client.call, []

        def call(m, p):
            tries.append(p)
            if len(tries) == 1:
                raise self.m.Refused('busy')
            return real(m, p)
        self.client.call = call
        self.assertEqual(self.status(reg, 'a', 'active', 'waitingOnApproval'), ('waiting', 'your permission'))
        self.client.threads = {'a': {'id': 'a', 'status': {'type': self.m.UNREADABLE}}}
        reg.catch_up(self.client)
        self.assertEqual(self.on_disk('a')['status'], 'waiting')  # loaded, though nothing more is known

    def test_the_writer_outlives_a_lost_connection_and_ends_without_a_server(self):
        self.m.GONE_S = 0.5
        seen = []
        self.m.time = type('T', (), {'time': staticmethod(self.m.time.time), 'sleep': staticmethod(lambda s: None)})

        class C:
            def __init__(c, name):
                seen.append(name)
                if len(seen) > 3:
                    raise self.m.Down('gone')

            def sessions(c):
                return [self.thread('a', 'active')]

            def heard(c):
                raise BrokenPipeError
        self.register()
        self.m.Client = C
        self.m.register()
        self.assertGreater(len(seen), 3)
        self.assertEqual(self.on_disk('a')['status'], 'idle')

    def test_quiet_sessions_leave_after_a_while_on_a_server_that_stays_up(self):
        reg = self.register()
        self.thread('a')
        self.status(reg, 'a', 'active')
        self.status(reg, 'a', 'notLoaded')
        reg.put('a', statusUpdatedAt=0)
        reg.swept = 0
        reg.take(self.client, {'method': 'account/updated', 'params': {}})
        self.assertIsNone(self.on_disk('a'))

    def test_a_server_that_answers_is_not_replaced_over_a_failed_read(self):
        FakeServer(self.m.SOCK, '0.177.0', guards='trusted')
        calls = []
        self.m.launch = lambda: calls.append(1)

        def broken(c):
            raise self.m.Down('thread/read: timed out')
        self.m.Client.sessions = broken
        self.m.ensure()
        self.m.Client.sessions = lambda c: [{'status': {'type': self.m.UNREADABLE}}]
        self.m.ensure()
        self.assertEqual(calls, [])

    def test_stop_reaches_the_subagents_too(self):
        calls = []

        class C:
            def sessions(c):
                return [{'id': 'a'}, {'id': 'b', 'parentThreadId': 'a'}, {'id': 'c', 'parentThreadId': 'b'},
                        {'id': 'other'}, {'id': 'x', 'parentThreadId': 'other'}]

            def call(c, m, p):
                if m == 'turn/interrupt':
                    calls.append(p['threadId'])
                return {'data': [{'id': 't', 'status': 'completed' if p['threadId'] == 'b' else 'inProgress'}]}
        self.m.Client = C
        self.m.stop('a')
        self.assertEqual(calls, ['a', 'c'])

    def test_what_a_session_left_running(self):
        left = {'a': ['sleep 9'], 'b': ['npm test'], 'other': ['make']}

        class C:
            def sessions(c):
                return [{'id': 'a', 'status': {'type': 'active'}}, {'id': 'b', 'parentThreadId': 'a', 'name': 'look',
                                                                    'status': {'type': 'active'}},
                        {'id': 'c', 'parentThreadId': 'b', 'status': {'type': 'idle'}}, {'id': 'other'}]

            def call(c, m, p):
                return {'data': [{'command': x, 'processId': '7'} for x in left.get(p['threadId'], [])]}
        self.m.Client = C
        self.assertEqual(self.m.still_open('a'), [])  # no server, nothing runs
        s = socket.socket(socket.AF_UNIX)
        s.bind(self.m.SOCK)
        s.close()
        self.assertEqual(self.m.still_open('a'), [])  # a server that died and left its socket
        os.unlink(self.m.SOCK)
        FakeServer(self.m.SOCK)
        self.assertEqual([(t['tool'], t['what']) for t in self.m.still_open('a')],
                         [('command', 'sleep 9'), ('subagent', 'look'), ('command', 'npm test')])
        self.assertEqual(self.m.still_open('gone'), [])

    def test_a_subagents_question_shows_when_its_session_cannot_be_read(self):
        reg = self.register()
        self.thread('a')
        self.status(reg, 'a', 'active')
        reg = self.m.Register()
        self.client.threads = {'a': {'id': 'a', 'status': {'type': self.m.UNREADABLE}}}
        self.thread('b', 'active', ['waitingOnApproval'], parentThreadId='a')
        reg.catch_up(self.client)
        self.assertEqual(self.on_disk('a')['status'], 'waiting')

    def test_stop_never_starts_a_server(self):
        self.m.launch = lambda: self.fail('launched')
        with self.assertRaises(self.m.Down):
            self.m.stop('a')


if __name__ == '__main__':
    unittest.main(warnings='ignore')  # the fake server's sockets end with the process
