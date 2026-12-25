"""Checks for hire_login.py (e1224-35): the rule on its own, then `spawn` with it over the runner kit's real code, in a
throwaway HOME: python3 -m unittest discover -s mod/skills/session-hive/scripts"""
import json, os, time, unittest

import hire_login
import test_hive   # its fixtures; the class by name here would run its tests again
from hire_login import Account

HOUR = 3600
REAL_KIT = hire_login.KIT


def account(name, used=0.2, resets=1000.0, full='', fresh=True):
    return Account(name, '/' + name, used, resets, full, fresh)


class Rule(unittest.TestCase):
    def picked(self, *accounts):
        """Every account the rule may answer with: a level pair is settled at random."""
        return {hire_login.pick(accounts)[0].name for _ in range(40)}

    def test_the_week_that_resets_soonest_even_when_it_is_the_more_used(self):
        self.assertEqual(self.picked(account('a', 0.1, 90 * HOUR), account('b', 0.8, 20 * HOUR)), {'b'})

    def test_two_that_reset_together_the_less_used(self):
        self.assertEqual(self.picked(account('a', 0.3, 20 * HOUR), account('b', 0.2, 20 * HOUR + 0.6),
                                     account('c', 0.0, 21 * HOUR)), {'b'})

    def test_two_level_ones_share_the_starts(self):
        self.assertEqual(self.picked(account('a'), account('b'), account('c', 0.21)), {'a', 'b'})

    def test_a_full_account_is_skipped(self):
        self.assertEqual(self.picked(account('a', 0.95, 1.0, full='95% of its week used'), account('b')), {'b'})

    def test_one_never_read_is_skipped_and_an_old_reading_ranks_behind_a_new_one(self):
        self.assertEqual(self.picked(account('a', None, 1.0, fresh=False), account('b')), {'b'})
        self.assertEqual(self.picked(account('a', 0.1, 1.0, fresh=False), account('b')), {'b'})
        self.assertEqual(self.picked(account('a', 0.1, 1.0, fresh=False), account('b', None, fresh=False)), {'a'})

    def test_an_unknown_reset_ranks_last(self):
        self.assertEqual(self.picked(account('a', 0.0, None), account('b', 0.9)), {'b'})
        self.assertEqual(self.picked(account('a', 0.0, None)), {'a'})

    def test_all_full_or_none_read_names_why_for_each(self):
        got, why = hire_login.pick([account('b', None), account('a', 0.96, full='96% of its week used')])
        self.assertIsNone(got)
        self.assertEqual(why, 'no HIRE account can take it: a 96% of its week used, b could not be read')
        self.assertEqual(hire_login.pick([]), (None, 'no HIRE account folder is signed in'))


@unittest.skipUnless(os.path.isfile(os.path.join(REAL_KIT, 'crew_login.py')), 'needs the HIRE runner kit on this PC')
class Spawned(unittest.TestCase):
    """`spawn` from ~/hire, with the kit's own reader over stored readings (all new, so no network)."""
    (register, transcript, fake_claude, spawns, run_hive, log, spawn, kind_flags, state, crew_folder) = (
        getattr(test_hive.CrewLogin, name) for name in ('register', 'transcript', 'fake_claude', 'spawns', 'run_hive',
                                                        'log', 'spawn', 'kind_flags', 'state', 'crew_folder'))
    default_kind = 'errand'

    def setUp(self):
        test_hive.CrewLogin.setUp(self)
        self.hire = os.path.join(self.home, 'hire')
        kit = os.path.join(self.hire, 'docs', 'pass-off', 'runner', 'kit')
        os.makedirs(os.path.dirname(kit))
        os.symlink(REAL_KIT, kit)
        with open(os.path.join(REAL_KIT, 'runner.json')) as f:
            lanes = [ln for ln in json.load(f)['lanes'] if ln.get('crew_home')]
        self.folders = {}
        for ln in lanes:
            folder = os.path.join(self.home, os.path.basename(ln['crew_home']))
            if not os.path.isdir(folder):
                self.crew_folder(os.path.basename(folder))
            with open(os.path.join(folder, '.claude.json'), 'w') as f:
                json.dump({'oauthAccount': {'emailAddress': ln['expect_account']}}, f)
            self.folders[ln['name']] = folder
        self.me = self.register(os.getpid(), 'me-0001', 'work-aa', self.hire)

    def readings(self, **used):
        """hire_max1=(week, five_hour, hours to the weekly reset): what state/usage.json holds, read just now."""
        now = time.time()
        state = os.path.join(self.home, 'hire-runner', 'state')
        os.makedirs(state, exist_ok=True)
        with open(os.path.join(state, 'usage.json'), 'w') as f:
            json.dump({name.replace('_', '-'): {'at': now, 'windows': {
                'seven_day': [week, now + hours * HOUR], 'five_hour': [five, now + HOUR]}}
                for name, (week, five, hours) in used.items()}, f)

    def test_an_errand_and_a_plain_successor_start_on_the_account_that_resets_soonest(self):
        self.readings(hire_max1=(0.1, 0.0, 90), hire_max2=(0.5, 0.1, 20), hire_seat=(0.2, 0.0, 40))
        r = self.spawn('look-into-it')
        self.assertEqual((r['action'], r.get('configDir')), ('started', self.folders['hire-max2']), r)
        self.assertEqual(self.spawns()[-1]['config'], self.folders['hire-max2'])
        r = self.spawn('carry-on', '--successor')
        self.assertEqual(r.get('configDir'), self.folders['hire-max2'], r)

    def test_a_session_in_a_worktree_starts_its_own_in_the_workspace_and_names_its_folder(self):
        self.readings(hire_max1=(0.1, 0.0, 90), hire_max2=(0.5, 0.1, 20), hire_seat=(0.2, 0.0, 40))
        for i, tree in enumerate(('docs/pass-off/.claude/worktrees/desk-9', '.claude/worktrees/x/apps', '.worktrees/x')):
            there = os.path.join(self.hire, tree)
            os.makedirs(there)
            self.me = self.register(os.getpid(), 'me-0001', 'work-aa', there)
            for kind in ('errand', 'sit-down'):
                r = self.spawn(f'{kind}-{i}', '--kind', kind)
                self.assertEqual((r['action'], self.spawns()[-1]['cwd']), ('started', self.hire), r)
                self.assertIn(f'You start in `{self.hire}`, which other sessions share; work-aa works in the worktree `{there}`', self.spawns()[-1]['argv'][-1])
            self.assertEqual(self.spawn(f'next-{i}', '--successor')['action'], 'started')
            self.assertEqual(self.spawns()[-1]['cwd'], self.hire)

    def test_any_other_folder_is_where_its_sub_sessions_start(self):
        self.readings(hire_max1=(0.1, 0.0, 90))
        other = os.path.join(self.home, 'other', '.claude', 'worktrees', 'x')
        os.makedirs(other)
        for i, there in enumerate((self.hire, os.path.join(self.hire, 'docs'), other)):
            self.me = self.register(os.getpid(), 'me-0001', 'work-aa', there)
            self.spawn(f'look-{i}')
            self.assertEqual(self.spawns()[-1]['cwd'], there)
            self.assertNotIn('You start in', self.spawns()[-1]['argv'][-1])

    def test_a_full_week_or_five_hour_window_passes_the_start_on(self):
        self.readings(hire_max1=(0.1, 0.0, 90), hire_max2=(0.95, 0.0, 20), hire_seat=(0.2, 0.5, 40))
        self.assertEqual(self.spawn('look-into-it').get('configDir'), self.folders['hire-max1'])

    def test_all_full_or_nothing_read_starts_on_the_default_login_and_says_so(self):
        self.readings(hire_max1=(0.96, 0.0, 90), hire_max2=(0.95, 0.0, 20), hire_seat=(0.2, 0.6, 40))
        r = self.spawn('look-into-it')
        self.assertEqual(r['action'], 'started')
        self.assertNotIn('configDir', r)
        self.assertIsNone(self.spawns()[-1]['config'])
        self.assertIn('hire-max1 96% of its week used', r['loginNote'])
        self.assertIn('hire-seat 60% of its five hours used', r['loginNote'])
        self.readings()   # no reading kept, and these folders hold no login to read one with
        r = self.spawn('look-into-it-too')
        self.assertEqual(r['action'], 'started')
        self.assertIsNone(self.spawns()[-1]['config'])
        self.assertIn('hire-max2 could not be read', r['loginNote'])

    def test_a_sit_down_a_desk_successor_and_another_workspace_stay_on_the_default_login(self):
        self.readings(hire_max1=(0.1, 0.0, 90), hire_max2=(0.5, 0.1, 20), hire_seat=(0.2, 0.0, 40))
        r = self.spawn('go-through-it', '--kind', 'sit-down', env_extra={'CLAUDE_CONFIG_DIR': self.max2})
        self.assertEqual((r['action'], self.spawns()[-1]['config']), ('started', None), r)
        self.run_hive('role', '--workspace', self.hire, '--area', '2x', '--role', 'desk')
        r = self.spawn('desk-next', '--successor')
        self.assertEqual((r['action'], self.spawns()[-1]['config']), ('started', None), r)
        self.assertEqual(self.spawn('a-desks-errand').get('configDir'), self.folders['hire-max2'])
        self.me = self.register(os.getpid(), 'me-0001', 'work-aa', self.repo)
        r = self.spawn('elsewhere')
        self.assertEqual((r['action'], self.spawns()[-1]['config']), ('started', None), r)
        self.assertNotIn('loginNote', r)


if __name__ == '__main__':
    unittest.main()
