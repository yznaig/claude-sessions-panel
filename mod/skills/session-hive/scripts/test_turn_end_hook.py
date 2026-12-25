"""Checks for turn_end_hook.py, the settings Stop hook, over the real hive.py in a throwaway HOME:
python3 -m unittest discover -s mod/skills/session-hive/scripts"""
import json, os, subprocess, sys, time, unittest

import test_hive   # its fixtures; the class by name here would run its tests again

HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'turn_end_hook.py')


class TurnEndHook(unittest.TestCase):
    def setUp(self):
        self.hive = test_hive.Hive('run_hive')
        self.hive.setUp()
        self.home = self.hive.home
        self.hive.add_log({'at': time.time() - 60, 'dir': 'role', 'from': 'work-aa', 'fromId': 'me-0001', 'area': 'hire',
                           'role': 'desk', 'workspace': os.path.join(self.home, 'hire')})
        self.at(262_000)

    def at(self, tokens):
        self.hive.transcript('me-0001', '/work/repo', [{'type': 'assistant', 'message': {'usage': {
            'input_tokens': 10, 'cache_read_input_tokens': tokens}}}])

    def stamp(self, text, sid='me-0001'):
        d = os.path.join(self.home, '.claude', 'session-hive', 'turn')
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, sid + '.json'), 'w') as f:
            f.write(text if isinstance(text, str) else json.dumps(text))

    def stop(self, script=HOOK, stdin=None, entrypoint='cli', **fields):
        """What the hook answers Claude Code: its JSON, or None for silence. It always exits 0."""
        e = {'session_id': 'me-0001', 'hook_event_name': 'Stop', 'stop_hook_active': False, **fields}
        p = subprocess.run([sys.executable, '-I', script], input=json.dumps(e) if stdin is None else stdin,
                           capture_output=True, text=True, timeout=30,
                           env=dict(os.environ, HOME=self.home, CLAUDE_CODE_ENTRYPOINT=entrypoint))
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout) if p.stdout.strip() else None

    def test_a_stop_the_mod_never_heard_is_sent_back_once_with_hives_words(self):
        self.stamp({'turn': 't1', 'heard': False})
        said = self.stop()
        self.assertEqual(said['decision'], 'block')
        self.assertTrue(said['reason'].startswith('[session hive] This turn is ending at 262k'), said)
        self.assertIsNone(self.stop(), 'the same turn')
        self.stamp({'turn': 't2', 'heard': False})
        self.assertEqual(self.stop()['decision'], 'block', 'once per turn: the next one too')

    def test_a_stop_the_mod_heard_is_the_mods_to_answer(self):
        self.stamp({'turn': 't1', 'heard': True})
        self.assertIsNone(self.stop())
        self.assertFalse(os.path.exists(os.path.join(self.home, '.claude', 'session-hive', 'turn-ends.ndjson')))

    def test_no_stamp_or_a_broken_one_ends_the_turn(self):
        self.assertIsNone(self.stop(), 'a session without the mod, or one that runs its older code')
        for bad in ({'turn': '', 'heard': False}, {'turn': 't1'}, {'heard': False}, '', '[]', '{"turn": "t1", "hea'):
            self.stamp(bad)
            self.assertIsNone(self.stop(), bad)

    def test_a_stop_already_sent_back_a_subagents_and_a_headless_runs_are_left_alone(self):
        self.stamp({'turn': 't1', 'heard': False})
        self.assertIsNone(self.stop(stop_hook_active=True))
        self.assertIsNone(self.stop(agent_id='a1'))
        self.assertIsNone(self.stop(entrypoint='sdk-cli'), 'a scripted resume of a session that left a stamp')
        self.assertIsNotNone(self.stop(), 'none used up the telling')

    def test_a_session_under_its_mark_or_with_no_role_ends_its_turn(self):
        self.stamp({'turn': 't1', 'heard': False})
        self.at(249_000)
        self.assertIsNone(self.stop())
        self.stamp({'turn': 't1', 'heard': False}, 'peer-0002')
        self.at(262_000)
        self.assertIsNone(self.stop(session_id='peer-0002'))

    def test_input_that_is_no_stop_ends_the_turn(self):
        for bad in ('', 'x', '[]', '{}', json.dumps({'session_id': '../me-0001'}), json.dumps({'session_id': 7})):
            self.assertIsNone(self.stop(stdin=bad), bad)

    def beside(self, body):
        """The hook in a folder of its own, beside a stand-in for hive.py."""
        d = os.path.join(self.home, 'scripts')
        os.makedirs(d, exist_ok=True)
        with open(HOOK) as f, open(os.path.join(d, 'turn_end_hook.py'), 'w') as out:
            out.write(f.read())
        with open(os.path.join(d, 'hive.py'), 'w') as f:
            f.write(body)
        return os.path.join(d, 'turn_end_hook.py')

    def test_a_failed_or_slow_check_ends_the_turn_inside_ten_seconds_and_only_hives_line_blocks(self):
        self.stamp({'turn': 't1', 'heard': False})
        for body in ('import sys; print("[session hive] x"); sys.exit(2)', 'print("error: no role log")', 'syntax error'):
            self.assertIsNone(self.stop(self.beside(body)), body)
        began = time.time()
        self.assertIsNone(self.stop(self.beside('import time; time.sleep(20)')))
        self.assertLess(time.time() - began, 10)


if __name__ == '__main__':
    unittest.main()
