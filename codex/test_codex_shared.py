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

    def __init__(self, path, version='1.2.3', also=None, guards=None, **answers):
        """`answers` is by method, / as _: a result, an error when it is a string, or None for no answer. `guards` is what `hooks/list` says each of codex-shared's hooks is; none is named without it."""
        self.got, self.version, self.also, self.guards = [], version, also, guards
        self.joined, self.path, self.answers = [], path, answers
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
            self.joined.append(c)
            threading.Thread(target=self.quietly, args=(c,), daemon=True).start()

    def say(self, msg):
        """To whoever joined last."""
        self.joined[-1].sendall(self.frame(json.dumps(msg).encode()))

    def close(self):
        os.unlink(self.path)
        for s in [self.s, *self.joined]:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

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
            if d.get('method') == 'never answered' or 'method' not in d:
                continue
            if 'id' in d:
                res = {'userAgent': f'x/{self.version} (Linux)'} if d['method'] == 'initialize' else {'echo': d['params']}
                if d['method'] == 'thread/backgroundTerminals/list':
                    res = {'data': [{'command': 'x', 'processId': '1'}] if d['params']['threadId'] == 'left a command' else []}
                if d['method'] in ('thread/start', 'thread/resume'):
                    res = {'thread': {'id': d['params'].get('threadId', 'new')}}
                if d['method'] == 'hooks/list':
                    res = {'data': [{'hooks': [{'eventName': e, 'command': HERE + '/claude-hooks', 'trustStatus': self.guards}
                                               for e in ('preToolUse', 'permissionRequest', 'sessionStart', 'subagentStart')
                                               if self.guards]}]}
                if d['method'] == 'thread/loaded/list':
                    res = {'data': []}
                res = self.answers.get(d['method'].replace('/', '_'), res)
                if callable(res):  # an answer that depends on the call, or on what came before
                    res = res(d)
                if res is None:
                    continue
                out = json.dumps({'id': d['id'], **({'error': {'message': res}} if isinstance(res, str) else {'result': res})}).encode()
                if self.also:
                    c.sendall(self.frame(json.dumps(self.also).encode()))
                half = len(out) // 2  # a ping, then the answer in two frames
                c.sendall(self.frame(b'hi', 9) + self.frame(out[:half], 1, False) + self.frame(out[half:], 0))


class Shared(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.env = {k: os.environ.get(k) for k in ('XDG_RUNTIME_DIR', 'CODEX_SHARED_UNIT', 'CODEX_SHARED_HOME',
                                                   'CODEX_SHARED_REGISTER', 'CODEX_SHARED_TRAIL')}
        os.environ.update(XDG_RUNTIME_DIR=self.dir.name, CODEX_SHARED_UNIT='t', CODEX_SHARED_HOME=self.dir.name,
                          CODEX_SHARED_REGISTER=self.dir.name + '/register', CODEX_SHARED_TRAIL=self.dir.name + '/trail')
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
        self.m.Client.sessions = lambda c: [{'id': s, 'status': {'type': s}} for s in sessions]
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

    def test_an_older_server_stays_while_a_command_it_left_runs(self):
        self.assertEqual(self.launches('0.177.0', ['left a command']), 0)

    def test_an_older_server_waits_for_who_is_busy_with_it(self):
        import fcntl
        other = open(self.m.LOCK, 'a')
        fcntl.flock(other, fcntl.LOCK_SH)
        FakeServer(self.m.SOCK, '0.177.0', guards='trusted')
        done = []
        self.m.launch = lambda: done.append(1)
        self.m.Client.sessions = lambda c: []
        t = threading.Thread(target=self.m.ensure, daemon=True)
        t.start()
        t.join(1)
        self.assertEqual(done, [])
        other.close()
        t.join(10)
        self.assertEqual(done, [1])

    def test_a_server_that_does_not_answer_is_left_alone(self):
        real = self.m.Wire.__init__
        self.m.Wire.__init__ = lambda w, path=None, timeout=10: real(w, path, 0.3)
        self.serve(initialize=None)
        self.m.launch = lambda: self.fail('launched over it')
        with self.assertRaisesRegex(self.m.Down, 'may be at work'):
            self.m.ensure()

    def test_work_given_while_a_start_is_prepared_is_not_cut_off(self):
        FakeServer(self.m.SOCK, '0.177.0', guards='trusted')
        at = []
        self.m.Client.sessions = lambda c: [{'id': 'a', 'status': {'type': 'active'}}] if at else []
        self.m.guarded = lambda binary: at.append(1)

        def run(cmd, **k):
            self.assertEqual(cmd[1:], ['--version'])
            return subprocess.run(cmd, **k)
        self.m.subprocess = type('S', (), {**vars(subprocess), 'run': staticmethod(run)})
        self.m.ensure().close()
        self.assertEqual(at, [1])

    def test_an_idle_server_whose_guards_are_off_is_replaced(self):
        self.assertEqual(self.launches('0.177.3', ['idle'], guards='untrusted'), 1)

    def test_one_busy_with_an_old_server_for_long_is_said(self):
        import fcntl
        other = open(self.m.LOCK, 'a')
        fcntl.flock(other, fcntl.LOCK_SH)
        FakeServer(self.m.SOCK, '0.177.0', guards='trusted')
        self.m.Client.sessions = lambda c: []
        now = [0]

        def clock():
            now[0] += 20
            return now[0]
        self.m.time = type('T', (), {'time': staticmethod(clock), 'sleep': staticmethod(lambda s: None)})
        with self.assertRaisesRegex(self.m.Down, 'busy with it'):
            self.m.ensure()

    def test_many_at_once_start_one_server(self):
        calls, locks = [], []

        def launch():
            calls.append(1)
            self.m.time.sleep(0.3)
            FakeServer(self.m.SOCK, '0.177.3', guards='trusted')
        self.m.launch = launch
        ts = [threading.Thread(target=lambda: locks.append(self.m.ensure()), daemon=True) for _ in range(5)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(20)
        self.assertEqual((len(calls), len(locks)), (1, 5))  # and all keep theirs at once

    def test_no_server_is_started(self):
        calls = []
        self.m.launch = lambda: calls.append(1)
        self.m.ensure()
        self.assertEqual(len(calls), 1)

    def vs_code(self, restored_s=None, startup=""):
        """The bridge as VS Code runs it. Whoever starts a server from it only waits for the test's next one."""
        code = (f'import importlib.machinery as a, importlib.util as b, sys, time, os\n'
                f'sys.dont_write_bytecode = True\n'
                f'l = a.SourceFileLoader("s", {SCRIPT!r}); m = b.module_from_spec(b.spec_from_loader("s", l)); l.exec_module(m)\n'
                f'm.PLACES = ({self.dir.name + "/*/codex"!r},); m.Client.sessions = lambda c: []; m.start_register = lambda: None\n'
                f'def launch():\n'
                f'    for _ in range(100):\n'
                f'        if os.path.exists(m.SOCK): return\n'
                f'        time.sleep(0.05)\n'
                f'    raise m.Down("no server came")\n'
                f'm.launch = launch\n'
                + (f'm.RESTORED_S = {restored_s!r}\n' if restored_s is not None else '')
                + startup
                + f'm.main(["app-server", "--analytics-default-enabled"])')
        p = subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: [p.kill(), p.wait(), p.stdin.close(), p.stdout.close(), p.stderr.close()])
        return p

    def talk(self, restored_s=None):
        p = self.vs_code(restored_s)

        def say(*msgs):
            for m in msgs:
                p.stdin.write(json.dumps(m) + '\n')
            p.stdin.flush()
        return p, say, lambda: json.loads(p.stdout.readline())

    def serve(self, **answers):
        return FakeServer(self.m.SOCK, '0.177.3', guards='trusted', **answers)

    HELLO = ({'id': 1, 'method': 'initialize', 'params': {}}, {'method': 'initialized'})

    def shown(self):
        trail = self.dir.name + '/trail'
        out = {}
        for f in os.listdir(trail) if os.path.isdir(trail) else []:
            with open(f'{trail}/{f}') as fh:
                out[f[:-5]] = json.load(fh)['shownAt']
        return out

    def test_a_session_vs_code_writes_in_or_opens_counts_as_shown(self):
        self.serve()
        p, say, hear = self.talk()
        say(*self.HELLO, {'id': 2, 'method': 'thread/resume', 'params': {'threadId': 'tab'}},
            {'id': 3, 'method': 'turn/start', 'params': {'threadId': 'typed', 'input': []}})
        hear(), hear(), hear()
        self.assertEqual(set(self.shown()), {'typed'}, 'what VS Code opens as it starts is its tabs coming back')
        self.assertLess(abs(self.shown()['typed'] - self.m.time.time() * 1000), 5000)
        p2, say2, hear2 = self.talk(restored_s=0)
        say2(*self.HELLO, {'id': 2, 'method': 'thread/resume', 'params': {'threadId': 'looked'}},
             {'id': 3, 'method': 'thread/read', 'params': {'threadId': 'read'}})
        hear2(), hear2(), hear2()
        self.assertEqual(set(self.shown()), {'typed', 'looked'})
        with open(self.dir.name + '/trail/typed.json') as f:
            rec = json.load(f)
        self.assertEqual((rec['host'], rec['where']), (os.getpid(), 'vscode'), 'the window is the bridge\'s parent')
        say2({'id': 4, 'method': 'thread/unsubscribe', 'params': {'threadId': 'typed'}})
        hear2()
        with open(self.dir.name + '/trail/typed.json') as f:
            rec = json.load(f)
        self.assertGreaterEqual(rec['hiddenAt'], rec['shownAt'], 'VS Code let go of it')

    def test_a_server_lost_while_it_is_joined_is_one_more_lost(self):
        srv = self.serve()
        p, say, hear = self.talk()
        say(*self.HELLO, {'id': 2, 'method': 'thread/resume', 'params': {'threadId': 'a'}})
        hear(), hear()
        srv.close()
        mid = self.serve(thread_resume=None)
        while not [d for d in mid.got if d.get('method') == 'thread/resume']:
            self.m.time.sleep(0.01)
        mid.close()
        last = self.serve()
        while not [d for d in last.got if d.get('method') == 'thread/resume']:
            self.m.time.sleep(0.01)
        say({'id': 3, 'method': 'x', 'params': {}})
        self.assertEqual(hear(), {'id': 3, 'result': {'echo': {}}})

    def test_a_turn_that_was_there_before_vs_code_is_told_as_ended(self):
        turn = {'id': 't', 'items': [], 'status': 'inProgress'}
        thread = {'id': 'a', 'status': {'type': 'active', 'activeFlags': []}}
        for answer, says in (({'thread': thread, 'initialTurnsPage': {'data': [turn]}}, ['turn/completed', 'thread/status/changed']),
                             ({'thread': thread}, ['thread/status/changed'])):
            srv = self.serve(thread_resume=answer)
            _, say, hear = self.talk()
            say(*self.HELLO, {'id': 2, 'method': 'thread/resume', 'params': {'threadId': 'a'}})
            hear(), hear()
            srv.close()
            srv = self.serve()
            self.assertEqual([hear()['method'] for _ in says], says)
            srv.close()

    def test_only_the_connection_is_lost(self):
        active = {'thread': {'id': 'a', 'status': {'type': 'active'}}}
        for then, says in ((active, []), ({'thread': {'id': 'a', 'status': {'type': 'idle'}}}, ['completed'])):
            srv = self.serve(thread_resume=active)
            _, say, hear = self.talk()
            say(*self.HELLO, {'id': 2, 'method': 'thread/resume', 'params': {'threadId': 'a'}})
            hear(), hear()
            srv.say({'method': 'turn/started', 'params': {'threadId': 'a', 'turn': {'id': 't', 'items': [], 'status': 'inProgress'}}})
            hear()
            say({'id': 3, 'method': 'never answered', 'params': {}})
            while not [d for d in srv.got if d.get('id') == 3 and d['method'] == 'never answered']:
                self.m.time.sleep(0.01)
            srv.answers['thread_resume'] = then
            srv.joined[-1].shutdown(socket.SHUT_RDWR)
            self.assertIn('may have gone through', hear()['error']['message'])
            for how in says:
                self.assertEqual(hear()['params']['turn']['status'], how)
                hear()
            say({'id': 4, 'method': 'x', 'params': {}})
            self.assertEqual(hear()['id'], 4)  # and nothing told as interrupted
            srv.close()

    def test_a_session_begun_and_not_used_is_begun_again(self):
        srv = self.serve(thread_start={'thread': {'id': 'old-id'}})
        _, say, hear = self.talk()
        say(*self.HELLO, {'id': 2, 'method': 'thread/start', 'params': {'cwd': '/w'}})
        hear(), hear()
        srv.close()
        new = self.serve(thread_start={'thread': {'id': 'new-id'}}, thread_resume='no rollout found')
        say({'id': 3, 'method': 'turn/start', 'params': {'threadId': 'old-id'}})
        self.assertEqual(hear(), {'id': 3, 'result': {'echo': {'threadId': 'old-id'}}})
        self.assertIn({'id': 3, 'method': 'turn/start', 'params': {'threadId': 'new-id'}}, new.got)
        self.assertIn({'id': 'codex-shared', 'method': 'thread/start', 'params': {'cwd': '/w'}}, new.got)
        new.say({'method': 'turn/started', 'params': {'threadId': 'new-id', 'turn': {'id': 't', 'items': [], 'status': 'inProgress'}}})
        self.assertEqual(hear()['params']['threadId'], 'old-id')
        new.close()
        last = self.serve()
        self.assertEqual(hear()['params']['threadId'], 'old-id')  # the turn is told as ended, the session opened by its id there
        hear()
        say({'id': 4, 'method': 'x', 'params': {}})
        hear()
        self.assertEqual([d['params']['threadId'] for d in last.got if d.get('method') == 'thread/resume'], ['new-id'])

    # ---- sleep ----
    def ask_to_sleep(self, tid):
        os.makedirs(self.m.SLEEP_DIR, exist_ok=True)
        with open(f'{self.m.SLEEP_DIR}/{tid}', 'w') as f:
            f.write('x')

    def until(self, srv, found, wait=5):
        t = self.m.time.time()
        while not [d for d in srv.got if found(d)]:
            self.assertLess(self.m.time.time() - t, wait, 'never came')
            self.m.time.sleep(0.02)

    def lets_go(self, d, tid='a'):
        return d.get('method') == 'thread/unsubscribe' and d['params'] == {'threadId': tid}

    def opened_here(self, srv, *tids):
        _, say, hear = self.talk()
        say(*self.HELLO)
        hear()
        for n, tid in enumerate(tids):
            say({'id': 10 + n, 'method': 'thread/resume', 'params': {'threadId': tid, 'config': {'model': 'm'}}})
            hear()
        return say, hear

    def test_a_slept_session_is_let_go_of_and_opened_again_before_vs_code_writes_in_it(self):
        # a session let go of may still be held by the server for a minute: a turn there would reach nobody
        srv = self.serve(turn_start={'turn': {'id': 't'}}, thread_unsubscribe={'status': 'unsubscribed'})
        say, hear = self.opened_here(srv, 'a', 'b')
        self.ask_to_sleep('a')
        self.until(srv, self.lets_go)
        self.assertEqual([d['id'] for d in srv.got if d.get('method') == 'thread/unsubscribe'], ['codex-shared:sleep:a'])
        srv.say({'method': 'thread/closed', 'params': {'threadId': 'a'}})  # every connection hears it
        self.assertEqual(hear()['method'], 'thread/closed')
        say({'id': 5, 'method': 'thread/turns/list', 'params': {'threadId': 'a'}})  # only looks: stays asleep
        self.assertEqual(hear()['id'], 5)
        say({'id': 3, 'method': 'turn/start', 'params': {'threadId': 'a', 'input': 'hi'}})
        self.assertEqual(hear(), {'id': 3, 'result': {'turn': {'id': 't'}}})
        self.assertEqual([(d['id'], d['method']) for d in srv.got if d.get('params', {}).get('threadId') == 'a'][1:],
                         [('codex-shared:sleep:a', 'thread/unsubscribe'), (5, 'thread/turns/list'),
                          ('codex-shared:wake:a', 'thread/resume'), (3, 'turn/start')])
        self.assertEqual(srv.got[-2]['params'], {'threadId': 'a', 'excludeTurns': True, 'config': {'model': 'm'}})
        say({'id': 4, 'method': 'turn/start', 'params': {'threadId': 'a'}})
        self.assertEqual(hear()['id'], 4)  # awake: asked once
        self.assertEqual(len([d for d in srv.got if d.get('id') == 4]), 1)

    def test_a_slept_session_another_session_writes_in_is_followed_again(self):
        srv = self.serve()
        say, hear = self.opened_here(srv, 'a')
        self.ask_to_sleep('a')
        self.until(srv, self.lets_go)
        srv.say({'method': 'thread/status/changed', 'params': {'threadId': 'a', 'status': {'type': 'active', 'activeFlags': []}}})
        self.assertEqual(hear()['method'], 'thread/status/changed')
        self.until(srv, lambda d: d.get('id') == 'codex-shared:wake:a')
        say({'id': 3, 'method': 'turn/steer', 'params': {'threadId': 'a'}})
        self.assertEqual(hear()['id'], 3)
        self.assertEqual(len([d for d in srv.got if d.get('method') == 'thread/resume']), 2, 'opened again once')

    def test_a_session_begun_again_on_a_later_server_is_let_go_of_by_its_new_id(self):
        srv = self.serve(thread_start={'thread': {'id': 'old-id'}})
        _, say, hear = self.talk()
        say(*self.HELLO, {'id': 2, 'method': 'thread/start', 'params': {'cwd': '/w'}})
        hear(), hear()
        srv.close()
        new = self.serve(thread_start={'thread': {'id': 'new-id'}}, thread_resume='no rollout found')
        say({'id': 3, 'method': 'turn/start', 'params': {'threadId': 'old-id'}})
        hear()
        new.say({'method': 'turn/started', 'params': {'threadId': 'new-id', 'turn': {'id': 't', 'items': [], 'status': 'inProgress'}}})
        new.say({'method': 'turn/completed', 'params': {'threadId': 'new-id', 'turn': {'id': 't', 'status': 'completed'}}})
        hear(), hear()
        self.ask_to_sleep('new-id')  # the register names it by the server's id
        self.until(new, lambda d: self.lets_go(d, 'new-id'))

    def test_a_turn_just_begun_is_not_let_go_of(self):
        srv = self.serve(turn_start={'turn': {'id': 't', 'status': 'inProgress'}})
        say, hear = self.opened_here(srv, 'a')
        say({'id': 3, 'method': 'turn/start', 'params': {'threadId': 'a'}})
        hear()  # answered; turn/started not heard yet
        self.ask_to_sleep('a')
        self.m.time.sleep(1.5)
        self.assertFalse([d for d in srv.got if self.lets_go(d)])

    def test_a_session_at_work_is_let_go_of_once_its_turn_ends(self):
        srv = self.serve()
        say, hear = self.opened_here(srv, 'a')
        srv.say({'method': 'turn/started', 'params': {'threadId': 'a', 'turn': {'id': 't', 'items': [], 'status': 'inProgress'}}})
        hear()
        self.ask_to_sleep('a')
        self.m.time.sleep(1.5)
        self.assertFalse([d for d in srv.got if self.lets_go(d)])
        srv.say({'method': 'turn/completed', 'params': {'threadId': 'a', 'turn': {'id': 't', 'status': 'completed'}}})
        hear()
        self.until(srv, self.lets_go)

    def test_only_a_session_this_window_has_open_is_let_go_of(self):
        srv = self.serve(thread_start={'thread': {'id': 'new'}})
        self.ask_to_sleep('old')  # asked before the bridge began
        say, hear = self.opened_here(srv, 'old')
        say({'id': 3, 'method': 'thread/start', 'params': {}})
        hear()
        self.ask_to_sleep('elsewhere')
        self.ask_to_sleep('new')  # begun and not used: there is no file to open it again from
        self.m.time.sleep(1.5)
        self.assertFalse([d for d in srv.got if d.get('method') == 'thread/unsubscribe'])

    def test_a_slept_session_vs_code_opens_itself_is_awake(self):
        srv = self.serve()
        say, hear = self.opened_here(srv, 'a')
        self.ask_to_sleep('a')
        self.until(srv, self.lets_go)
        say({'id': 3, 'method': 'thread/resume', 'params': {'threadId': 'a'}})
        hear()
        srv.close()
        new = self.serve()
        self.until(new, lambda d: d.get('method') == 'thread/resume')  # opened on the next server, as any open one

    def test_sleep_waits_for_the_server_to_free_it(self):
        loaded = [['a', 'b'], ['a'], ['b']]
        self.serve(thread_loaded_list=lambda d: {'data': loaded.pop(0) if len(loaded) > 1 else loaded[0]})
        self.m.sleep('a')
        self.assertTrue(os.path.exists(f'{self.m.SLEEP_DIR}/a'))
        self.assertEqual(loaded, [['b']])
        self.m.LET_GO_S, self.m.FREED_S = 1, 0
        self.m.older_bridges = lambda: []  # this machine's own VS Code may have some
        with self.assertRaisesRegex(self.m.Down, 'something besides VS Code'):
            self.m.sleep('b')
        self.m.older_bridges = lambda: [1]
        with self.assertRaisesRegex(self.m.Down, 'reload that window once'):
            self.m.sleep('b')
        os.unlink(self.m.SOCK)
        self.m.sleep('c')  # no server: nothing holds it

    def test_a_bridge_from_before_sleep_is_told_apart(self):
        fake = self.dir.name + '/codex-shared'
        with open(fake, 'w') as f:
            f.write('import time\ntime.sleep(30)\n')
        old = subprocess.Popen([sys.executable, '-I', fake, 'app-server', '--analytics-default-enabled'])
        other = subprocess.Popen([sys.executable, '-I', fake, '--register'])
        self.addCleanup(lambda: (old.kill(), other.kill(), old.wait(), other.wait()))
        self.assertIn(old.pid, self.m.older_bridges())
        self.assertNotIn(other.pid, self.m.older_bridges())
        os.makedirs(self.m.BRIDGES, exist_ok=True)
        open(f'{self.m.BRIDGES}/{old.pid}', 'w').close()  # what a bridge that can let go writes
        self.assertNotIn(old.pid, self.m.older_bridges())

    def test_a_greeting_the_server_closed_on_is_answered_by_the_next(self):
        srv = self.serve()
        _, say, hear = self.talk()
        say({'id': 0, 'method': 'x', 'params': {}})
        hear()  # it is joined
        srv.answers['initialize'] = None
        say(self.HELLO[0])
        while self.HELLO[0] not in srv.got:
            self.m.time.sleep(0.01)
        srv.close()
        self.serve()
        self.assertIn('userAgent', hear()['result'])

    def test_a_bridge_that_cannot_go_on_ends(self):
        self.serve()
        p, _, _ = self.talk()
        p.stdin.write('not json\n')
        p.stdin.flush()
        self.assertEqual(p.wait(10), 1)

    def test_the_bridge_outlives_its_server(self):
        srv = FakeServer(self.m.SOCK, '0.177.3', guards='trusted')
        p, say, hear = self.talk()
        hello = {'id': 1, 'method': 'initialize', 'params': {'clientInfo': {'name': 'vs'}}}
        say(hello, {'method': 'initialized'}, {'id': 2, 'method': 'thread/resume', 'params': {'threadId': 'a', 'model': 'm', 'history': []}},
            {'id': 3, 'method': 'thread/resume', 'params': {'threadId': 'b'}}, {'id': 4, 'method': 'thread/unsubscribe', 'params': {'threadId': 'b'}})
        self.assertEqual([hear()['id'] for _ in range(4)], [1, 2, 3, 4])
        turn = {'id': 't1', 'items': [], 'status': 'inProgress'}
        srv.say({'method': 'turn/started', 'params': {'threadId': 'a', 'turn': turn}})
        srv.say({'id': 0, 'method': 'item/commandExecution/requestApproval', 'params': {'threadId': 'a'}})
        self.assertEqual([hear().get('id') for _ in range(2)], [None, 0])
        say({'id': 5, 'method': 'never answered', 'params': {}})
        while {'id': 5, 'method': 'never answered', 'params': {}} not in srv.got:
            self.m.time.sleep(0.01)

        srv.close()
        new = FakeServer(self.m.SOCK, '0.177.3', guards='trusted')
        self.assertEqual(hear(), {'method': 'serverRequest/resolved', 'params': {'threadId': 'a', 'requestId': 0}})
        self.assertEqual(hear()['params']['turn'], {**turn, 'status': 'interrupted'})
        self.assertEqual(hear()['params']['status'], {'type': 'idle'})
        self.assertEqual((lambda d: (d['id'], 'error' in d))(hear()), (5, True))

        say({'id': 0, 'result': {'decision': 'accept'}}, {'id': 6, 'method': 'x', 'params': {}})  # a click that came too late
        self.assertEqual(hear(), {'id': 6, 'result': {'echo': {}}})
        got = [d for d in new.got if d.get('method') != 'hooks/list' and d.get('params', {}).get('clientInfo', {}).get('name') != 'session_hive']
        got = [d for d in got if d != {'method': 'initialized'}]
        self.assertEqual(got, [hello, {'id': 'codex-shared', 'method': 'thread/resume', 'params': {
            'threadId': 'a', 'excludeTurns': True}}, {'id': 6, 'method': 'x', 'params': {}}])

        new.say({'id': 0, 'method': 'item/commandExecution/requestApproval', 'params': {'threadId': 'a'}})
        asked = hear()['id']
        self.assertNotEqual(asked, 0)  # so the late click could not have answered this one
        say({'id': asked, 'result': {'decision': 'accept'}})
        new.say({'method': 'serverRequest/resolved', 'params': {'threadId': 'a', 'requestId': 0}})
        self.assertEqual(hear()['params']['requestId'], asked)
        self.assertIn({'id': 0, 'result': {'decision': 'accept'}}, new.got)
        p.stdin.close()
        self.assertEqual(p.wait(10), 0)

    def test_the_bridge_gives_up_on_servers_that_keep_closing(self):
        srv = FakeServer(self.m.SOCK, '0.177.3', guards='trusted')
        p = self.vs_code()
        for i in range(self.m.Bridge.LOST):
            p.stdin.write(json.dumps({'id': i, 'method': 'x', 'params': {}}) + '\n')
            p.stdin.flush()
            while 'result' not in json.loads(p.stdout.readline()):
                pass
            srv.close()
            srv = FakeServer(self.m.SOCK, '0.177.3', guards='trusted')
        self.assertEqual(p.wait(20), 1)
        self.assertIn('the shared server closed', p.stderr.read())

    def test_the_bridge_joins_stdin_and_stdout_to_the_server(self):
        srv = FakeServer(self.m.SOCK, '0.177.3', guards='trusted')
        p = self.vs_code()
        p.stdin.write('{"id":7,"method":"hello","params":{"a":1}}\n')
        p.stdin.flush()
        self.assertEqual(json.loads(p.stdout.readline()), {'id': 7, 'result': {'echo': {'a': 1}}})
        p.stdin.close()
        self.assertEqual(p.wait(10), 0)
        self.assertIn({'id': 7, 'method': 'hello', 'params': {'a': 1}}, srv.got)

    def test_two_early_windows_wait_for_the_same_user_server(self):
        import select
        run = self.dir.name + '/runtime'
        os.environ['XDG_RUNTIME_DIR'] = run
        startup = ('m.USER_RUNTIME = m.RUN\n'
                   'm.SYSTEMD = True\n'
                   'mkdirs = os.makedirs; os.makedirs = lambda *a, **kw: os.path.exists(m.RUN) and mkdirs(*a, **kw)\n'
                   'm.guarded = lambda binary: sys.exit("fell back to private")\n')
        windows = [self.vs_code(startup=startup) for _ in range(2)]
        for p in windows:
            p.stdin.write(json.dumps(self.HELLO[0]) + '\n')
            p.stdin.flush()
        for p in windows:
            self.assertTrue(select.select([p.stderr], [], [], 5)[0])
            self.assertIn('waiting', p.stderr.readline())
        self.assertFalse(os.path.exists(run))
        os.mkdir(run)
        with open(run + '/t.settings', 'w') as f:
            json.dump(self.m.FEATURES, f)
        srv = FakeServer(run + '/t.sock', '0.177.3', guards='trusted')
        open(run + '/bus', 'w').close()
        for p in windows:
            self.assertTrue(select.select([p.stdout], [], [], 5)[0])
            self.assertEqual(json.loads(p.stdout.readline())['id'], 1)
        self.assertEqual(srv.got.count(self.HELLO[0]), 2)

    def test_boot_wait_covers_six_minutes_but_still_has_a_fallback(self):
        from unittest.mock import Mock
        self.m.USER_RUNTIME = self.m.RUN
        self.m.SYSTEMD = True
        clock = self.m.time = Mock()
        clock.monotonic.side_effect = [0, 360, 600]
        with self.assertRaisesRegex(self.m.Down, '10 minutes'):
            self.m.wait_for_login()
        clock.sleep.assert_called_once()
        open(self.m.RUN + '/bus', 'w').close()
        clock.monotonic.side_effect = None
        clock.monotonic.return_value = 0
        clock.sleep.side_effect = AssertionError('already ready')
        self.m.wait_for_login()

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
            for use in (lambda: self.m.new('hi', '/'), lambda: self.m.send('a', 'hi'), self.m.Bridge):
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

    def test_a_question_asked_without_a_status_shows_until_it_is_answered(self):
        reg = self.register()
        path = self.dir.name + '/a.jsonl'
        reg.take(self.client, {'method': 'thread/started', 'params': {'thread': self.thread('a', path=path)}})

        def write(*items, partial=''):
            with open(path, 'a') as f:
                for kind, payload in items:
                    f.write(json.dumps({'timestamp': 't', 'ordinal': 1, 'type': kind, 'payload': payload}) + '\n')
                f.write(partial)

        def ask(call):
            return ('response_item', {'type': 'function_call', 'id': 'fc_' + 'x' * 50, 'name': 'request_user_input_async',
                                      'arguments': '{"questions":[{"title":"May I?"}]}', 'call_id': call})

        def said(text):
            return ('response_item', {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': text}]})

        def now():
            reg.tick()
            rec = self.on_disk('a')
            return rec['status'], rec['waitingFor']

        self.assertEqual(self.status(reg, 'a', 'active'), ('busy', ''))
        write(ask('call_1'), ('response_item', {'type': 'function_call_output', 'call_id': 'call_1', 'output': '{"accepted":true}'}))
        self.assertEqual(now(), ('waiting', 'your answer'))  # its turn goes on working
        write(said('<cross-session-message from-name="desk">a note</cross-session-message>'),
              said('[session hive] From another session: a note'))
        self.assertEqual(now(), ('waiting', 'your answer'))  # another session's words answer nothing
        write(said('<send_user_message_question_reply>\n[{"questionItemId":"[\\"request_user_input_async\\",\\"call_1\\",0]"}]'))
        self.assertEqual(now(), ('busy', ''))

        write(ask('call_2'), partial='{"timestamp":"t","type":"response_item","payload":{"type":"message","role":"us')
        self.assertEqual(self.status(reg, 'a', 'idle'), ('waiting', 'your answer'))  # its turn ended asking
        write(partial='er","content":[{"type":"input_text","text":"go with your recommendation"}]}}\n')
        self.assertEqual(now(), ('idle', ''))  # what the user typed answers it

        write(ask('call_3'))
        self.assertEqual(now(), ('waiting', 'your answer'))
        reg.take(self.client, {'method': 'thread/closed', 'params': {'threadId': 'a'}})
        self.assertEqual((self.on_disk('a')['status'], self.on_disk('a')['loaded']), ('idle', False))
        self.assertEqual(now(), ('idle', ''))  # one the server let go of is not read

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

    def read(self, events, on_start=None):
        """What `read` gives when the server says these once its turn has started."""
        srv = self.serve(thread_start={'thread': {'id': 'r'}}, turn_start={'turn': {'id': 't', 'status': 'inProgress'}})
        out = {}

        def go():
            try:
                out['said'] = self.m.read('why?', '/', 'm', 'high')
            except BaseException as e:
                out['error'] = e
        self.m.signal = type('S', (), {'SIGTERM': 15, 'signal': staticmethod(lambda *a: None)})
        t = threading.Thread(target=go, daemon=True)
        t.start()
        while not [d for d in srv.got if d.get('method') == 'turn/start']:
            self.m.time.sleep(0.01)
        for e in events:
            srv.say(e)
        if not events:
            srv.close()
        t.join(10)
        return out, srv

    def test_a_reader_gives_its_last_words_and_goes(self):
        def said(tid, text):
            return {'method': 'item/completed', 'params': {'threadId': tid, 'item': {'type': 'agentMessage', 'text': text}}}

        def ended(**turn):
            return {'method': 'turn/completed', 'params': {'threadId': 'r', 'turn': {'id': 't', **turn}}}
        out, srv = self.read([said('r', 'looking'), said('r', 'the report'), said('another', 'x'), ended(status='completed')])
        self.assertEqual(out, {'said': 'the report'})
        start = next(d['params'] for d in srv.got if d.get('method') == 'thread/start')
        self.assertEqual((start['sandbox'], start['approvalPolicy'], start['ephemeral'], start['config']['agents.enabled']),
                         ('read-only', 'never', True, False))
        self.assertIn('thread/unsubscribe', [d.get('method') for d in srv.got])
        srv.close()
        out, srv = self.read([ended(status='failed', error={'message': 'usage limit'})])
        self.assertIn('usage limit', str(out['error']))
        srv.close()
        self.assertIsInstance(self.read([])[0]['error'], self.m.Down)  # the server went

    def test_a_reader_stopped_while_its_turn_starts_interrupts_it(self):
        handler = []
        self.m.signal = type('S', (), {'SIGTERM': 15, 'signal': staticmethod(lambda s, h: handler.append(h))})
        srv = self.serve(thread_start={'thread': {'id': 'r'}}, turn_start={'turn': {'id': 't', 'status': 'inProgress'}})
        real = self.m.Client.call

        def call(c, method, params):
            if method == 'turn/start':
                handler[-1](15, None)
            return real(c, method, params)
        self.m.Client.call = call
        with self.assertRaises(SystemExit):
            self.m.read('why?', '/')
        self.assertIn({'threadId': 'r', 'turnId': 't'}, [d['params'] for d in srv.got if d.get('method') == 'turn/interrupt'])

    def test_a_look_at_the_server_changes_nothing(self):
        self.m.launch = lambda: self.fail('launched')
        with self.assertRaises(self.m.Down):
            self.m.status()
        self.settings(['-c', 'another checkout started it'])
        FakeServer(self.m.SOCK, '0.177.0', guards='trusted')
        self.assertEqual(self.m.status()['version'], '0.177.0')

    def test_stop_never_starts_a_server(self):
        self.m.launch = lambda: self.fail('launched')
        with self.assertRaises(self.m.Down):
            self.m.stop('a')


if __name__ == '__main__':
    unittest.main(warnings='ignore')  # the fake server's sockets end with the process
