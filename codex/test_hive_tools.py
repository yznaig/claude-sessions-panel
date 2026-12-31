"""python3 codex/test_hive_tools.py — the tool server as Codex talks to it, over a throwaway HOME."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'hive-tools')
ME = '01a267f3-5225-7143-915a-fbab8f043331'


class Tools(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = home.name
        os.makedirs(self.home + '/.claude/codex-sessions')
        with open(f'{self.home}/.claude/codex-sessions/{ME}.json', 'w') as f:
            json.dump({'sessionId': ME, 'cwd': '/work', 'name': 'astra-aa', 'named': True, 'path': None, 'pid': 1,
                       'status': 'idle', 'statusUpdatedAt': time.time() * 1000}, f)
        self.env = {'PATH': self.home + '/.local/bin:' + os.environ['PATH'], 'HOME': self.home, 'HIVE_TOOLS_PLAIN': '1'}
        self.p = subprocess.Popen([sys.executable, '-I', SCRIPT], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                  env=self.env)
        self.addCleanup(lambda: (self.p.stdin.close(), self.p.stdout.close(), self.p.wait()))

    def ask(self, method, **params):
        self.p.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}) + '\n')
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def call(self, tool, meta={'sessionId': ME, 'threadId': 'a-subagent'}, **args):
        r = self.ask('tools/call', name=tool, arguments=args, _meta=meta)['result']
        return r['content'][0]['text'], not r['isError']

    def test_codex_asks_the_user_before_a_spawn_and_before_nothing_else(self):
        self.assertEqual(self.ask('initialize', protocolVersion='2025-06-18')['result']['protocolVersion'], '2025-06-18')
        tools = self.ask('tools/list')['result']['tools']
        self.assertEqual([t['name'] for t in tools if t['annotations'].get('destructiveHint')], ['spawn'])
        self.assertEqual(self.ask('server/discover')['error']['code'], -32601)

    def test_codex_can_name_the_step_a_spawn_serves(self):
        os.makedirs(self.home + '/hire/docs/pass-off/priorities')
        with open(self.home + '/hire/docs/pass-off/priorities/order.json', 'w') as f:
            json.dump({'steps': [{'name': 'TEST walk'}]}, f)
        with open(f'{self.home}/.claude/codex-sessions/{ME}.json') as f:
            me = json.load(f)
        with open(f'{self.home}/.claude/codex-sessions/{ME}.json', 'w') as f:
            json.dump({**me, 'cwd': self.home + '/hire'}, f)
        self.reader()   # a stand-in `claude`, so a spawn that got past the check reaches no real one
        said = self.call('spawn', name='a', kind='errand', brief='Look.')[0]
        self.assertIn('--step "<name>"', json.loads(said.splitlines()[0])['reason'])
        said = self.call('spawn', name='a', kind='errand', brief='Look.', step='TEST walk')[0]
        self.assertNotIn('TEST walk', said)

    def test_a_tool_runs_as_the_session_that_called(self):
        said, ok = self.call('peers')
        self.assertTrue(ok, said)
        self.assertIn('You are **astra-aa**', said)
        said, ok = self.call('note', text='--the parser is slow')
        self.assertTrue(ok, said)
        with open(self.home + '/.claude/session-hive/log.ndjson') as f:
            self.assertEqual(json.loads(f.read().splitlines()[-1])['from'], 'astra-aa')
        self.assertIn('the parser is slow', self.call('log')[0])

    def test_a_decision_is_recorded_in_the_users_words(self):
        said, ok = self.call('decide', workspace='/work', area='app', decision='ship the fix', words='ship the parser fix')
        self.assertTrue(ok, said)
        self.assertRegex(said, r'e\d{4}-\d+')
        self.assertFalse(self.call('decide', workspace='/work', area='app', decision='ship', words='yes')[1])

    def reader(self):
        """A `claude` that says what it was given, or waits."""
        os.makedirs(self.home + '/.local/bin', exist_ok=True)
        with open(self.home + '/.local/bin/claude', 'w') as f:
            f.write(f"""#!{sys.executable} -I
import json, os, sys, time
brief = sys.stdin.read()
if 'WAIT' in brief:
    open({self.home!r} + '/waiting', 'w').write(str(os.getpid()))
    time.sleep(60)
if 'FAIL' in brief:
    sys.exit('no login')
print(json.dumps([os.getcwd(), sys.argv[1:], brief[-40:], sorted(k for k in os.environ if k.startswith('CLAUDE'))]))
""")
        os.chmod(self.home + '/.local/bin/claude', 0o755)

    def test_a_reader_answers_and_can_only_read(self):
        self.reader()
        said, ok = self.call('reader', brief='why is it slow?', folder=self.home)
        self.assertTrue(ok, said)
        cwd, args, brief, env = json.loads(said.splitlines()[0])
        self.assertEqual((os.path.realpath(cwd), env), (os.path.realpath(self.home), []))
        self.assertEqual(args[args.index('--tools') + 1], 'Read,Glob,Grep')
        self.assertTrue(brief.endswith('The brief:\n\nwhy is it slow?'))
        said, ok = self.call('reader', brief='FAIL', folder=self.home)
        self.assertFalse(ok)
        self.assertIn('no login', said)
        self.assertIn('no folder', self.call('reader', brief='x', folder='/not/there')[0])

    def test_a_reader_holds_up_nothing_and_ends_when_cancelled(self):
        self.reader()

        def say(**m):
            self.p.stdin.write(json.dumps({'jsonrpc': '2.0', **m}) + '\n')
            self.p.stdin.flush()
        say(id=7, method='tools/call', params={'name': 'reader', 'arguments': {'brief': 'WAIT', 'folder': self.home},
                                               '_meta': {'sessionId': ME}})
        pid = self.waiting()
        self.assertTrue(self.call('peers')[1])
        say(method='notifications/cancelled', params={'requestId': 7})
        r = json.loads(self.p.stdout.readline())
        self.assertEqual((r['id'], r['result']['isError']), (7, True))
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        say(id=7, method='tools/call', params={'name': 'reader', 'arguments': {'brief': 'x', 'folder': self.home},
                                               '_meta': {'sessionId': ME}})
        self.assertFalse(json.loads(self.p.stdout.readline())['result']['isError'])  # an id used again is another call

    def test_a_reader_ends_with_whoever_called_it(self):
        self.reader()
        ask = json.dumps({'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call', 'params': {
            'name': 'reader', 'arguments': {'brief': 'WAIT', 'folder': self.home}, '_meta': {'sessionId': ME}}}) + '\n'
        for how in ('kill', 'close', 'close at once'):
            p = subprocess.Popen([sys.executable, '-I', SCRIPT], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True,
                                 env=self.env)
            p.stdin.write(ask)
            p.stdin.flush()
            pid = self.waiting() if how != 'close at once' else 0
            p.kill() if how == 'kill' else p.stdin.close()
            p.wait(10)
            p.stdin.close()
            for _ in range(100):
                try:
                    os.kill(pid or self.waiting(0), 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                self.fail(how)

    def waiting(self, tries=500):
        """The pid of the helper that waits, once it does."""
        for _ in range(tries + 1):
            if os.path.exists(self.home + '/waiting'):
                with open(self.home + '/waiting') as f:
                    pid = f.read()
                if pid:
                    os.unlink(self.home + '/waiting')
                    return int(pid)
            time.sleep(0.02)
        raise ProcessLookupError

    def test_what_cannot_be_done_says_why(self):
        self.assertIn('which session', self.call('peers', meta={})[0])
        self.assertEqual(self.call('send', to='x'), ('missing: text', False))
        self.assertEqual(self.call('rm')[1], False)
        said, ok = self.call('send', to='nobody-1', text='hello')
        self.assertFalse(ok)
        self.assertIn('no session is called nobody-1', said)
        self.assertIn('owes no debrief', self.call('debrief', text='done')[0])
        self.assertIn('Not closed', self.call('close', name='nobody-1')[0])


if __name__ == '__main__':
    unittest.main()
