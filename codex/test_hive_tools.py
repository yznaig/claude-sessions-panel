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
        self.p = subprocess.Popen([sys.executable, '-I', SCRIPT], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                  env={'PATH': os.environ['PATH'], 'HOME': self.home, 'HIVE_TOOLS_PLAIN': '1'})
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
