"""Checks for the promises an ended session leaves (e1225-04), run against a throwaway HOME:
python3 -m unittest test_stranded, in this folder."""
import json, os, re, subprocess, sys, time, unittest

import test_hive   # not its classes by name: unittest would run them here too

HIVE, H, A, C = test_hive.HIVE, test_hive.Hive, test_hive.Asleep, test_hive.HandOffChain
OLD = 5 * 86400


class Stranded(unittest.TestCase):
    """work-bb (peer-0002) is the Desk of ~/hire; work-aa (me-0001) is any session whose turn ends."""
    register, transcript, fake_claude, run_hive, add_log, snapshot, since = (
        H.register, H.transcript, H.fake_claude, H.run_hive, H.add_log, H.snapshot, H.since)
    iso, job = A.iso, A.job
    write, up, ledger = C.write, C.up, C.ledger

    def setUp(self):
        test_hive.Hive.setUp(self)
        self.repo = os.path.join(self.home, 'hire')
        os.makedirs(self.repo)
        self.role('work-bb', 'peer-0002')

    def role(self, name, sid, role='desk', area='hire', workspace=None, ago=60):
        self.add_log({'at': time.time() - ago, 'dir': 'role', 'from': name, 'fromId': sid, 'area': area, 'role': role,
                      'workspace': workspace or self.repo})

    def owe(self, name, sid, n=1, **fields):
        pid = f'p-{n:06x}'
        self.write({'dir': 'promised', 'id': pid, 'from': name, 'fromId': sid, 'workspace': self.repo, 'text': f'job {n}', **fields})
        return pid

    def passed(self, pid, to, sid, **fields):
        self.write({'dir': 'passed', 'id': pid, 'from': 'x', 'to': to, 'toId': sid, **fields})

    def kids(self, *kids):
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
            json.dump([{'at': time.time() - OLD, 'cwd': self.repo, **k} for k in kids], f)

    def gone(self, name, short, state='stopped', at=None, **kw):
        """A session whose process ended five days ago and that no panel lists."""
        return self.job(name, short, state=state, at=at or time.time() - OLD, cwd=self.repo, **kw)

    def sweep(self, who='me-0001'):
        """The turn-end's worker, as a new one: the ten minutes since the last are over."""
        stamp = os.path.join(self.home, '.claude', 'session-hive', 'closing', 'promise-sweep')
        if os.path.exists(stamp):
            os.utime(stamp, (1, 1))
        return self.run_hive('crew-sweep', self_id=who)

    def held_by(self, sid):
        return re.findall(r'^- (p-[0-9a-f]{6}) \(', self.run_hive('promises', self_id=sid), re.M)

    def moves(self):
        with open(os.path.join(self.home, '.claude', 'session-hive', 'log.ndjson')) as f:
            return [r for r in map(json.loads, f) if r['dir'] == 'passed']

    # --- an ended session's go to the Desk ---

    def test_an_ended_sessions_promise_reaches_the_desk_which_hears_it_once(self):
        pid = self.owe('errand-1', self.gone('errand-1', 'aaaa1111'))
        self.assertEqual(self.held_by('peer-0002'), [])
        self.sweep()
        self.assertEqual(self.held_by('peer-0002'), [pid])
        said = self.since('--take', who='peer-0002')
        self.assertEqual(said.count(pid), 1, said)
        self.assertIn(f'- {pid} (errand-1, ', said)
        self.assertIn('ended', said)
        self.assertNotIn(pid, self.since('--take', who='peer-0002'))

    def test_running_it_again_changes_nothing(self):
        self.owe('errand-1', self.gone('errand-1', 'aaaa1111'))
        self.sweep()
        with open(self.ledger) as f:
            was = f.read()
        self.sweep()
        self.sweep('peer-0002')
        with open(self.ledger) as f:
            self.assertEqual(f.read(), was)
        self.assertEqual(len(self.moves()), 1)

    def test_two_sweeps_at_once_move_each_promise_once(self):
        sid = self.gone('errand-1', 'aaaa1111')
        pids = [self.owe('errand-1', sid, n) for n in range(1, 9)]
        env = dict(os.environ, HOME=self.home)
        ran = [subprocess.Popen([sys.executable, '-I', HIVE, '--self', who, 'crew-sweep'], env=env, stderr=subprocess.PIPE)
               for who in ('me-0001', 'peer-0002') * 3]
        self.assertEqual([p.communicate()[1] for p in ran], [b''] * 6)
        with open(self.ledger) as f:
            to = [r['id'] for r in map(json.loads, f) if r['dir'] == 'passed']
        self.assertEqual(sorted(to), pids)

    def test_a_turns_end_starts_it_in_any_session(self):
        pid = self.owe('errand-1', self.gone('errand-1', 'aaaa1111'))
        self.run_hive('turn-end', '--turn', 't1', '--tokens', '1000')
        for _ in range(100):
            if self.held_by('peer-0002'):
                break
            time.sleep(0.1)
        self.assertEqual(self.held_by('peer-0002'), [pid])

    def test_a_session_the_hive_closed_has_ended_though_its_job_and_row_are_kept(self):
        at = time.time() - 4000
        sid = self.job('sit-1', 'aaaa1111', state='blocked', at=at, cwd=self.repo)
        self.snapshot([{'id': sid, 'name': 'sit-1', 'state': 'asleep', 'retired': 'idle'}])
        self.add_log({'at': at + 5, 'dir': 'closed', 'from': 'x', 'to': 'sit-1', 'toId': sid})
        pid = self.owe('sit-1', sid)
        self.sweep()
        self.assertEqual(self.held_by('peer-0002'), [pid])

    def test_a_chain_whose_last_session_ended_has_ended_though_an_earlier_one_is_asleep(self):
        first = self.job('lead-1', 'aaaa1111', state='done', at=time.time() - OLD, cwd=self.repo)
        last = self.gone('lead-2', 'bbbb2222')
        pid = self.owe('lead-1', first)
        self.passed(pid, 'lead-2', None, token='t0')
        self.write({'dir': 'handed', 'from': 'lead-1', 'fromId': first, 'to': 'lead-2', 'toId': last[:8], 'token': 't0'})
        self.sweep()
        self.assertEqual(self.held_by('peer-0002'), [pid])

    def test_a_finished_asleep_errand_whose_parent_ended_leaves_them_to_the_desk(self):
        kid = self.job('errand-1', 'aaaa1111', state='done', cwd=self.repo)
        self.add_log({'at': time.time() - 3000, 'dir': 'done', 'from': 'errand-1', 'fromId': kid})
        pid = self.owe('errand-1', kid)
        self.passed(pid, 'top-1', self.gone('top-1', 'bbbb2222'))
        self.sweep()
        self.assertEqual(self.held_by('peer-0002'), [pid])

    def test_a_row_not_running_for_days_has_ended_and_one_since_a_restart_has_not(self):
        old, new = self.gone('sit-1', 'aaaa1111'), self.gone('sit-2', 'bbbb2222', at=time.time() - 86400)
        self.snapshot([{'id': i, 'state': 'not running', 'folder': 'fleet'} for i in (old, new)])
        a = self.owe('sit-1', old)
        self.owe('sit-2', new, 2)
        self.sweep()
        self.assertEqual(self.held_by('peer-0002'), [a])

    # --- a session that has not ended keeps its own ---

    def stays(self, pid):
        self.sweep()
        self.assertEqual(self.held_by('peer-0002'), [])
        self.assertEqual(self.moves(), [])
        self.assertNotIn(pid, self.since('--take', who='peer-0002'))

    def test_an_asleep_sessions_promise_stays_put(self):
        for n, (state, mark) in enumerate([('done', None), ('blocked', None), ('done', 'paused')], 1):
            with self.subTest(state=state, mark=mark):
                sid = self.job(f'asleep-{n}', f'aaaa111{n}', state=state, at=time.time() - 9 * 86400, cwd=self.repo)
                if mark:
                    self.add_log({'at': time.time() - 9 * 86400, 'dir': mark, 'from': f'asleep-{n}', 'fromId': sid})
                self.stays(self.owe(f'asleep-{n}', sid, n))

    def test_what_a_panel_shows_parked_or_asleep_stays_put(self):
        a, b = self.gone('sit-1', 'aaaa1111'), self.gone('sit-2', 'bbbb2222')
        self.snapshot([{'id': a, 'state': 'not running', 'parked': True}, {'id': b, 'state': 'asleep'}])
        self.owe('sit-1', a)
        self.stays(self.owe('sit-2', b, 2))

    def test_a_live_session_keeps_its_own_whatever_its_status(self):
        sid = 'cccc3333-1111-2222-3333-444455556666'
        self.up(sid, 'busy-1', self.repo)
        self.stays(self.owe('busy-1', sid))

    def test_one_live_under_the_id_a_wake_gave_it_keeps_its_own(self):
        old, new = self.gone('kid-1', 'aaaa1111'), 'cccc3333-1111-2222-3333-444455556666'
        self.up(new, 'kid-1', self.repo)
        self.add_log({'at': time.time() - 500, 'dir': 'woke', 'to': 'kid-1', 'toId': old, 'job': new[:8]})
        self.stays(self.owe('kid-1', old))

    def test_one_the_user_reopened_as_a_copy_keeps_its_own(self):
        old, new = self.gone('kid-1', 'aaaa1111'), 'cccc3333-1111-2222-3333-444455556666'
        self.transcript(new, self.repo, [{'type': 'derived-from', 'sessions': [{'id': old, 'via': 'fork'}]}])
        self.up(new, 'renamed', self.repo)
        self.stays(self.owe('kid-1', old))

    def test_a_live_successor_answers_for_the_chain(self):
        first, new = self.gone('lead-1', 'aaaa1111'), 'cccc3333-1111-2222-3333-444455556666'
        self.up(new, 'lead-2', self.repo)
        pid = self.owe('lead-1', first)
        self.passed(pid, 'lead-2', None, token='t0')
        self.write({'dir': 'handed', 'from': 'lead-1', 'fromId': first, 'to': 'lead-2', 'toId': new[:8], 'token': 't0'})
        self.stays(pid)

    def test_a_successor_still_starting_answers_for_the_chain(self):
        first = self.gone('lead-1', 'aaaa1111')
        pid = self.owe('lead-1', first)
        self.passed(pid, 'lead-2', None, token='t0')
        self.write({'at': time.time() - 20, 'dir': 'handing', 'from': 'lead-1', 'fromId': first, 'to': 'lead-2', 'token': 't0'})
        self.stays(pid)

    def test_one_that_stopped_a_moment_ago_or_whose_job_is_to_run_again_stays_put(self):
        self.owe('kid-1', self.gone('kid-1', 'aaaa1111', at=time.time() - 60))
        self.stays(self.owe('kid-2', self.gone('kid-2', 'bbbb2222', state='working'), 2))

    def test_one_reopened_as_a_copy_and_asleep_since_keeps_its_own(self):
        old = self.gone('kid-1', 'aaaa1111')
        self.job('kid-1', 'cccc3333', state='blocked', cwd=self.repo, head=[{'type': 'derived-from', 'sessions': [{'id': old, 'via': 'fork'}]}])
        self.stays(self.owe('kid-1', old))

    def test_an_asleep_row_that_says_ready_or_paused_instead_stays_put(self):
        a, b = self.gone('sit-1', 'aaaa1111'), self.gone('sit-2', 'bbbb2222')
        self.snapshot([{'id': a, 'state': 'ready'}, {'id': b, 'state': 'paused'}])
        self.owe('sit-1', a)
        self.stays(self.owe('sit-2', b, 2))

    def test_what_it_promised_after_its_debrief_under_an_earlier_id_stays_put(self):
        old = self.gone('kid-1', 'aaaa1111')
        new = self.job('kid-1', 'cccc3333', state='blocked', cwd=self.repo, head=[{'type': 'derived-from', 'sessions': [{'id': old, 'via': 'fork'}]}])
        self.add_log({'at': time.time() - 20000, 'dir': 'done', 'from': 'kid-1', 'fromId': old})
        self.stays(self.owe('kid-1', new))

    def test_the_newest_copy_of_a_panels_row_is_the_one_that_counts(self):
        sid = self.gone('sit-1', 'aaaa1111')
        self.snapshot([])
        for n, row in enumerate([{'id': sid, 'state': 'asleep', 'parked': True}, {'id': sid, 'state': 'not running'}]):
            with open(os.path.join(self.home, '.claude', 'sessions-panel', f'w{9 - n}.json'), 'w') as f:
                json.dump({'rows': [row], 'updatedAt': 1000 + n}, f)
        pid = self.owe('sit-1', sid)
        self.sweep()
        self.assertEqual(self.held_by('peer-0002'), [pid])

    # --- whose it is ---

    def test_a_woken_crew_sessions_route_is_found_by_the_id_it_had(self):
        lead = 'cccc3333-1111-2222-3333-444455556666'
        self.up(lead, 'lead-9', self.repo)
        self.role('lead-9', lead, 'kit-lead', 'runner')
        old, new = self.gone('builder-1', 'aaaa1111'), self.gone('builder-1', 'bbbb2222')
        self.kids({'name': 'builder-1', 'bgId': new[:8], 'wokeFrom': [old[:8]], 'parent': 'lead-8', 'parentId': 'gone',
                   'route': {'workspace': self.repo, 'area': 'runner', 'role': 'kit-lead'}})
        pid = self.owe('builder-1', old)
        self.sweep()
        self.assertEqual(self.held_by(lead), [pid])

    def test_a_promise_made_under_a_role_stays_with_its_live_holder(self):
        lead = 'cccc3333-1111-2222-3333-444455556666'
        self.up(lead, 'lead-9', self.repo)
        self.role('lead-9', lead, 'kit-lead', 'runner')
        r = {'workspace': self.repo, 'area': 'runner', 'role': 'kit-lead'}
        self.stays(self.owe('lead-1', self.gone('lead-1', 'aaaa1111'), roles=[r]))

    def test_a_role_with_nobody_in_it_leaves_its_promises_to_the_desk(self):
        old = self.gone('lead-1', 'aaaa1111')
        self.role('lead-1', old, 'kit-lead', 'runner', ago=OLD)
        pid = self.owe('lead-1', old, roles=[{'workspace': self.repo, 'area': 'runner', 'role': 'kit-lead'}])
        self.sweep()
        self.assertEqual(self.held_by('peer-0002'), [pid])

    def test_an_ended_crew_sessions_goes_to_the_role_it_worked_for(self):
        lead = 'cccc3333-1111-2222-3333-444455556666'
        self.up(lead, 'lead-9', self.repo)
        self.role('lead-9', lead, 'kit-lead', 'runner')
        sid = self.gone('builder-1', 'aaaa1111')
        self.kids({'name': 'builder-1', 'bgId': sid[:8], 'parent': 'lead-8', 'parentId': 'gone',
                   'route': {'workspace': self.repo, 'area': 'runner', 'role': 'kit-lead'}})
        pid = self.owe('builder-1', sid)
        self.sweep()
        self.assertEqual((self.held_by(lead), self.held_by('peer-0002')), ([pid], []))
        self.assertIn(pid, self.since('--take', who=lead))
        self.assertNotIn(f'- {pid}', self.since('--take', who='peer-0002'))

    def test_a_workspace_with_no_desk_keeps_them_listed_where_they_were(self):
        """An area's own desk is not the workspace's."""
        elsewhere = os.path.join(self.home, 'hq')
        self.role('work-bb', 'peer-0002', area='factory', workspace=elsewhere)
        sid = self.gone('sit-1', 'aaaa1111')
        self.kids({'name': 'sit-1', 'bgId': sid[:8], 'parent': 'x', 'route': {'workspace': elsewhere, 'area': 'factory', 'role': 'desk'}})
        pid = self.owe('sit-1', sid, workspace=elsewhere)
        self.stays(pid)
        self.assertRegex(self.run_hive('promises', '--all'), rf'(?m)^- {pid} .*nobody has it')

    def test_with_the_desk_itself_gone_they_wait_for_the_next_one(self):
        desk = self.gone('desk-1', 'dddd4444')
        self.role('desk-1', desk, ago=1)
        pid = self.owe('errand-1', self.gone('errand-1', 'aaaa1111'))
        self.sweep()
        self.assertEqual(self.moves(), [])
        self.role('work-bb', 'peer-0002', ago=0)
        self.sweep()
        self.assertEqual(self.held_by('peer-0002'), [pid])

    def test_a_desk_that_ends_untold_leaves_the_telling_to_the_next(self):
        pid = self.owe('errand-1', self.gone('errand-1', 'aaaa1111'))
        self.sweep()
        self.role('work-aa', 'me-0001', ago=0)
        said = self.since('--take', '--cwd', self.repo)
        self.assertIn(f'- {pid} ', said)
        self.assertEqual(said.count(pid), 1, said)
        self.assertNotIn(f'- {pid} ', self.since('--take', who='peer-0002'))

    def test_one_closed_before_the_desk_looks_is_not_told(self):
        pid = self.owe('errand-1', self.gone('errand-1', 'aaaa1111'))
        self.sweep()
        self.write({'dir': 'kept', 'id': pid, 'proof': 'checked 1 by CAT-5'})
        self.assertNotIn(f'- {pid} ', self.since('--take', who='peer-0002'))

    def test_a_message_tells_it_and_a_sweep_at_work_holds_no_prompt_up(self):
        import fcntl
        pid = self.owe('errand-1', self.gone('errand-1', 'aaaa1111'))
        self.sweep()
        with open(self.ledger + '.lock', 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertNotIn(f'- {pid} ', self.since('--take', who='peer-0002'))
        self.assertIn(f'- {pid} ', self.run_hive('receive', '--from', 'x', self_id='peer-0002', stdin='A question?'))
        self.assertNotIn(f'- {pid} ', self.since('--take', who='peer-0002'))

    def test_a_placing_cut_short_after_its_log_line_is_done_again_and_told_once(self):
        pid = self.owe('errand-1', self.gone('errand-1', 'aaaa1111'))
        role = {'workspace': self.repo, 'area': 'hire', 'role': 'desk'}
        self.add_log({'at': time.time(), 'dir': 'passed', 'ended': True, 'from': 'errand-1', 'to': 'work-bb', 'toId': 'peer-0002',
                      'role': role, 'ids': [pid], 'workspace': self.repo})
        self.assertNotIn(f'- {pid} ', self.since('--take', who='peer-0002'))
        self.sweep()
        self.assertIn(f'- {pid} ', self.since('--take', who='peer-0002'))

    def test_a_stamp_that_cannot_be_written_stops_nothing_else(self):
        stamp = os.path.join(self.home, '.claude', 'session-hive', 'closing', 'promise-sweep')
        os.makedirs(stamp)      # so it can't be written
        os.utime(stamp, (1, 1))
        p = self.run_hive('crew-sweep', full=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('were not placed (IsADirectoryError', p.stderr)


del H, A, C


if __name__ == '__main__':
    unittest.main()
