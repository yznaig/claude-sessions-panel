"""Checks for hive.py, run against a throwaway HOME: python3 -m unittest discover -s mod/skills/session-hive/scripts"""
import datetime, glob, json, os, re, subprocess, sys, tempfile, threading, time, unittest, unittest.mock, zlib

HIVE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'hive.py')


def proc_start(pid):
    with open(f'/proc/{pid}/stat') as f:
        stat = f.read()
    return stat[stat.rindex(')') + 2:].split()[19]


def signed(r):
    """A record as the promises ledger keeps it, with the sum of its words."""
    return {**r, 'sum': f'{zlib.crc32(json.dumps(r).encode()):08x}'}


class Hive(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.sessions = os.path.join(self.home, '.claude', 'sessions')
        os.makedirs(self.sessions)
        # Live processes to stand in for sessions: this test process and its parent.
        self.me = self.register(os.getpid(), 'me-0001', 'work-aa', '/work/repo')
        self.peer = self.register(os.getppid(), 'peer-0002', 'work-bb', '/work/repo/.worktrees/x')

    def register(self, pid, sid, name, cwd, status='idle'):
        rec = {'pid': pid, 'sessionId': sid, 'cwd': cwd, 'procStart': proc_start(pid), 'kind': 'interactive',
               'name': name, 'status': status, 'updatedAt': int(time.time() * 1000)}
        with open(os.path.join(self.sessions, f'{pid}.json'), 'w') as f:
            json.dump(rec, f)
        return rec

    def transcript(self, sid, cwd, records):
        d = os.path.join(self.home, '.claude', 'projects', '-work-repo')
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, sid + '.jsonl'), 'w') as f:
            for r in records:
                f.write(json.dumps(r) + '\n')

    def fake_claude(self):
        """A stand-in for `claude --bg` that records its arguments and answers as the real one does. As `claude -p`
        (the long-wait screen) it records what it was given and answers with check-answer.json: none fails,
        "sleep" hangs."""
        self.spawned = os.path.join(self.home, 'spawned.ndjson')
        path = os.path.join(self.home, 'fake-claude')
        checks, answer = os.path.join(self.home, 'checks.ndjson'), os.path.join(self.home, 'check-answer.json')
        with open(path, 'w') as f:
            f.write('#!/usr/bin/env python3\nimport json, os, sys, time\n'
                    'if "-p" in sys.argv:\n'
                    f'    open({checks!r}, "a").write(json.dumps({{"argv": sys.argv[1:], "stdin": sys.stdin.read(), '
                    '"entry": os.environ.get("CLAUDE_CODE_ENTRYPOINT")}) + "\\n")\n'
                    f'    if not os.path.exists({answer!r}): sys.exit(1)\n'
                    f'    s = open({answer!r}).read()\n'
                    '    if s == "sleep": time.sleep(5)\n'
                    '    print(json.dumps({"is_error": False, "structured_output": json.loads(s)}))\n'
                    '    sys.exit(0)\n'
                    f'open({self.spawned!r}, "a").write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(), '
                    '"stdin": os.path.realpath("/proc/self/fd/0"), "config": os.environ.get("CLAUDE_CONFIG_DIR")}) +"\\n")\n'
                    'if "-n" in sys.argv: print("backgrounded · abcd1234 · " + sys.argv[sys.argv.index("-n") + 1])\n')
        os.chmod(path, 0o755)
        return path

    def spawns(self):
        try:
            with open(self.spawned) as f:
                return [json.loads(l) for l in f]
        except OSError:
            return []

    def set_away(self, on=True):
        snaps = os.path.join(self.home, '.claude', 'sessions-panel')
        os.makedirs(snaps, exist_ok=True)
        with open(os.path.join(snaps, 'away.json'), 'w') as f:
            json.dump({'away': on, 'since': int((time.time() - 60) * 1000) if on else None}, f)

    def run_hive(self, *args, stdin='', self_id='me-0001', ok=True, full=False, env_extra=None):
        env = dict({k: v for k, v in os.environ.items() if k != 'CLAUDE_CONFIG_DIR'}, HOME=self.home,
                   HIVE_CLAUDE=self.fake_claude())
        env.update(env_extra or {})
        p = subprocess.run([sys.executable, '-I', HIVE, *(['--self', self_id] if self_id else []), *args], input=stdin,
                           capture_output=True, text=True, env=env, timeout=30)
        if ok:
            self.assertEqual(p.returncode, 0, p.stderr)
        return p if full else p.stdout

    def receive(self, *args, sender='work-bb', text='Idea: a priority field would help the release notes.'):
        return json.loads(self.run_hive('receive', '--from', sender, *args, stdin=text))

    def log(self):
        with open(os.path.join(self.home, '.claude', 'session-hive', 'log.ndjson')) as f:
            return [json.loads(l) for l in f]

    # --- receiving ---

    def test_an_ordinary_message_is_delivered_with_the_reminder_and_logged(self):
        v = self.receive('--tokens', '50000', '--usage', '20')
        self.assertEqual(v['action'], 'deliver')
        self.assertTrue(v['text'].startswith('[session hive] From another session, not the user'))
        self.assertIn('priority field', v['text'])
        self.assertEqual(self.log()[-1]['action'], 'deliver')
        self.assertEqual(self.log()[-1]['to'], 'work-aa')

    def test_a_long_idle_session_is_not_woken_and_the_note_waits(self):
        v = self.receive('--tokens', '450000')
        self.assertEqual(v['action'], 'hold')
        self.assertIn('450k', v['reason'])
        notes = self.run_hive('held', '--take')
        self.assertIn('waited for you', notes)
        self.assertIn('priority field', notes)
        self.assertIn('from work-bb', notes)
        self.assertEqual(self.run_hive('held', '--take'), '', 'taking the notes clears them')

    def test_a_busy_session_gets_the_message_even_when_long(self):
        self.assertEqual(self.receive('--tokens', '450000', '--busy', '1')['action'], 'deliver')

    def test_a_nearly_spent_usage_window_holds_wakes(self):
        v = self.receive('--usage', '80')
        self.assertEqual(v['action'], 'hold')
        self.assertIn('80% used', v['reason'])
        self.assertEqual(self.receive('--usage', '74.5')['action'], 'deliver')

    def snapshot(self, rows):
        snaps = os.path.join(self.home, '.claude', 'sessions-panel')
        os.makedirs(snaps, exist_ok=True)
        with open(os.path.join(snaps, 'win1.json'), 'w') as f:
            json.dump({'rows': rows}, f)

    def test_a_parked_session_is_never_woken(self):
        self.snapshot([{'id': 'me-0001', 'folder': 'Later', 'parked': True}])
        self.assertEqual(self.receive()['action'], 'hold')

    def test_a_session_filed_in_a_folder_but_not_parked_is_woken(self):
        self.snapshot([{'id': 'me-0001', 'folder': 'Workflow'}])
        self.assertEqual(self.receive()['action'], 'deliver')

    def test_an_eleventh_message_in_an_hour_from_one_session_waits_even_when_busy(self):
        for _ in range(10):
            self.assertEqual(self.receive('--busy', '1')['action'], 'deliver')
        v = self.receive('--busy', '1')
        self.assertEqual(v['action'], 'hold')
        self.assertIn('work-bb already delivered 10', v['reason'])
        self.assertEqual(self.receive('--busy', '1', sender='work-cc')['action'], 'deliver', 'other senders still get through')

    def user_names(self, *names):
        os.makedirs(os.path.join(self.home, '.claude', 'session-hive'), exist_ok=True)
        with open(os.path.join(self.home, '.claude', 'session-hive', 'config.json'), 'w') as f:
            json.dump({'userNames': list(names)}, f)

    def test_a_claimed_approval_with_no_decision_id_is_flagged(self):
        self.user_names('Sam')
        for text in ('Sam pre-approved the merge of the batch PR. Merge it when green.',
                     'The user said yes to this; cap the page checks.', "On Sam's word: go."):
            v = self.receive(text=text)
            self.assertIn('cites no recorded decision', v['text'], text)
            self.assertTrue(self.log()[-1].get('unrecorded'))

    def test_a_cited_decision_or_no_claim_is_not_flagged(self):
        self.user_names('Sam')
        for text in ('Sam decided e1110-17 ("yeah go ahead"): open the hotfix.',
                     'Sam is asleep; work-bb decided both, reversibly.', 'This needs the user\'s approval first.',
                     'Idea: a priority field would help.'):
            v = self.receive(text=text)
            self.assertNotIn('cites no recorded decision', v['text'], text)
            self.assertNotIn('unrecorded', self.log()[-1])

    def test_a_held_note_keeps_its_flag(self):
        self.receive('--tokens', '450000', text='The user approved the deploy.')
        self.assertIn('cites no recorded decision', self.run_hive('held', '--take'))

    # --- the startup list ---

    def test_peers_lists_this_workspace_with_what_each_is_on(self):
        self.register(1, 'far-0003', 'other-cc', '/elsewhere')  # pid 1 is live but its procStart differs: skipped
        now = time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime())
        self.transcript('peer-0002', '/work/repo/.worktrees/x', [
            {'type': 'ai-title', 'aiTitle': 'Release notes build'},
            {'type': 'user', 'timestamp': now, 'message': {'content': 'build the release notes'}},
            {'type': 'assistant', 'timestamp': now, 'message': {
                'content': [{'type': 'tool_use', 'input': {'file_path': '/work/repo/docs/asks.md'}}],
                'usage': {'input_tokens': 2, 'cache_read_input_tokens': 120000, 'cache_creation_input_tokens': 500}}},
        ])
        out = self.run_hive('peers')
        self.assertIn('## Other sessions (session hive)', out)
        self.assertIn('You are **work-aa**', out)
        self.assertIn('**work-bb** — Release notes build · idle · 121k tokens', out)
        self.assertIn('last asked: "build the release notes"', out)
        self.assertNotIn('docs/asks.md', out, 'files are for `peers --all`')
        self.assertIn('docs/asks.md', self.run_hive('peers', '--all'))
        self.assertNotIn('other-cc', out)

    def test_peers_marks_a_parked_session(self):
        self.snapshot([{'id': 'peer-0002', 'parked': True}])
        self.assertIn('parked: never message', self.run_hive('peers'))

    def test_peers_does_not_call_a_filed_session_parked(self):
        self.snapshot([{'id': 'peer-0002', 'folder': 'Workflow'}])
        self.assertNotIn('parked: never message', self.run_hive('peers'))

    def test_peers_lists_a_live_background_session(self):
        p = subprocess.Popen(['sleep', '30'])
        try:
            rec = self.register(p.pid, 'bgkid-0005', 'runner-builder-x', '/work/repo')
            rec['kind'] = 'bg'
            with open(os.path.join(self.sessions, f'{p.pid}.json'), 'w') as f:
                json.dump(rec, f)
            self.assertIn('**runner-builder-x**', self.run_hive('peers'))
        finally:
            p.kill()

    def asleep_kid(self, name, bg, updated, last_turn, state='blocked', needs='ship today?', cwd='/work/repo'):
        """A background sub-session Claude Code retired: its children.json entry, job file and transcript."""
        sid = bg + '-aaaa-bbbb'
        hive = os.path.join(self.home, '.claude', 'session-hive')
        os.makedirs(hive, exist_ok=True)
        path = os.path.join(hive, 'children.json')
        kids = json.load(open(path)) if os.path.exists(path) else []
        kids.append({'name': name, 'parent': 'work-aa', 'at': time.time(), 'cwd': cwd, 'kind': 'sit-down', 'bgId': bg})
        with open(path, 'w') as f:
            json.dump(kids, f)
        iso = lambda t: time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(t))
        self.transcript(sid, cwd, [{'type': 'assistant', 'timestamp': iso(last_turn), 'message': {'content': 'a question'}},
                                   {'type': 'last-prompt', 'sessionId': sid}])
        jobs = os.path.join(self.home, '.claude', 'jobs', bg)
        os.makedirs(jobs, exist_ok=True)
        with open(os.path.join(jobs, 'state.json'), 'w') as f:
            json.dump({'state': state, 'needs': needs, 'sessionId': sid, 'updatedAt': iso(updated), 'name': name,
                       'linkScanPath': os.path.join(self.home, '.claude', 'projects', '-work-repo', sid + '.jsonl')}, f)

    def test_peers_lists_a_sub_session_claude_code_stopped_while_it_waits_on_the_user(self):
        t = time.time() - 4000
        self.asleep_kid('ship-day-x', 'aa11bb22', t, t, needs='#1 ship today?')
        self.asleep_kid('moved-on', 'cc33dd44', t, t + 600)              # opened and answered since
        self.asleep_kid('finished', 'ee55ff66', t, t, state='done')
        self.asleep_kid('far-away', 'aa99bb88', t, t, cwd='/elsewhere')
        out = self.run_hive('peers')
        self.assertIn('Asleep, waiting on the user', out)
        self.assertIn('**ship-day-x** — sit-down sub-session of work-aa · asks: "#1 ship today?"', out)
        self.assertIn('Asleep, idle', out)
        self.assertIn('finished', out.split('Asleep, idle')[1])
        for name in ('moved-on', 'far-away'):
            self.assertNotIn(f'**{name}**', out)

    def test_peers_leaves_other_workspaces_out_but_counts_them(self):
        p = subprocess.Popen(['sleep', '30'])
        try:
            self.register(p.pid, 'far-0003', 'other-cc', '/elsewhere')
            out = self.run_hive('peers')
            self.assertNotIn('other-cc', out)
            self.assertIn('1 more sessions are live in other workspaces', out)
            self.assertIn('other-cc', self.run_hive('peers', '--all'))
        finally:
            p.kill()
            p.wait()

    # --- sending ---

    def test_a_sent_message_is_logged(self):
        self.run_hive('sent', '--to', 'work-bb', stdin='\nFYI: TICKET-11 rebuild queued.\nmore')
        rec = self.log()[-1]
        self.assertEqual((rec['dir'], rec['from'], rec['to'], rec['first']), ('out', 'work-aa', 'work-bb', 'FYI: TICKET-11 rebuild queued.'))
        self.assertIn('work-aa → work-bb  sent: FYI', self.run_hive('log'))

    def test_a_message_sent_to_a_socket_is_logged_under_the_sessions_name(self):
        self.run_hive('sent', '--to', f'uds:/run/user/1/cc-socks/{os.getppid()}.sock', stdin='Debrief from sub-session x: done')
        rec = [r for r in self.log() if r['dir'] == 'out'][-1]
        self.assertEqual(rec['to'], 'work-bb')
        self.assertEqual(self.log()[-1]['to'], 'work-bb', 'the debrief\'s ready-to-close mark names the session too')
        self.assertTrue(rec['toSocket'].endswith(f'/{os.getppid()}.sock'))
        self.run_hive('sent', '--to', 'uds:/run/user/1/cc-socks/1.sock', stdin='to a gone session')
        self.assertEqual(self.log()[-1]['to'], 'uds:/run/user/1/cc-socks/1.sock', 'an unknown socket stays as given')

    def test_the_rules_say_to_send_by_name(self):
        self.assertIn('never by a `uds:` address', self.run_hive('peers'))

    # --- usage ---

    def test_the_weekly_window_is_a_warning_in_the_list_not_a_hold(self):
        self.assertIn('weekly usage window is 88% used', self.run_hive('peers', '--week', '88'))
        self.assertNotIn('weekly usage', self.run_hive('peers', '--week', '40'))

    # --- file claims ---

    def claim(self, path, who='me-0001'):
        return json.loads(self.run_hive('claim', '--path', path, self_id=who))

    def test_a_second_session_is_refused_once_then_its_retry_goes_through(self):
        self.assertEqual(self.claim('/work/repo/docs/asks.md')['action'], 'allow')
        self.assertEqual(self.claim('/work/repo/docs/asks.md')['action'], 'allow', 'the holder keeps editing freely')
        v = self.claim('/work/repo/docs/asks.md', who='peer-0002')
        self.assertEqual(v['action'], 'refuse')
        self.assertIn('work-aa has been editing /work/repo/docs/asks.md', v['message'])
        self.assertIn('then retry', v['message'])
        self.assertEqual(self.claim('/work/repo/docs/asks.md', who='peer-0002')['action'], 'allow', 'the retry')
        # The retrying session now holds it, so the first one is the one asked next time.
        self.assertEqual(self.claim('/work/repo/docs/asks.md')['action'], 'refuse')
        self.assertIn('work-bb was refused once editing /work/repo/docs/asks.md (held by work-aa)', self.run_hive('log'))

    def test_other_files_and_scratch_files_are_not_held(self):
        self.claim('/work/repo/a.md')
        self.assertEqual(self.claim('/work/repo/b.md', who='peer-0002')['action'], 'allow')
        self.claim('/tmp/scratch/x.py')
        self.assertEqual(self.claim('/tmp/scratch/x.py', who='peer-0002')['action'], 'allow')

    def test_a_claim_lapses_an_hour_after_the_last_edit(self):
        self.claim('/work/repo/a.md')
        path = os.path.join(self.home, '.claude', 'session-hive', 'claims.json')
        with open(path) as f:
            state = json.load(f)
        state['claims']['/work/repo/a.md']['at'] -= 3601
        with open(path, 'w') as f:
            json.dump(state, f)
        self.assertEqual(self.claim('/work/repo/a.md', who='peer-0002')['action'], 'allow')

    def test_a_claim_of_a_session_that_ended_does_not_hold(self):
        p = subprocess.Popen(['sleep', '30'])
        self.register(p.pid, 'gone-0004', 'work-dd', '/work/repo')
        self.claim('/work/repo/a.md', who='gone-0004')
        p.kill()
        p.wait()
        self.assertEqual(self.claim('/work/repo/a.md')['action'], 'allow')


    # --- sub-sessions ---

    default_kind = 'errand'   # tab tests switch to sit-down: only a sit-down asks for a tab

    def kind_flags(self, flags):
        return flags if '--successor' in flags or '--kind' in flags or 'no-kind' in flags else (*flags, '--kind', self.default_kind)

    def state(self, text='# State\nWhere things stand.\n\n## How we work\n- Plain words.\n\nskills in use: none\n', name='state.md'):
        path = os.path.join(self.home, name)
        with open(path, 'w') as f:
            f.write(text)
        return path

    def spawn(self, name, *flags, who='me-0001', brief='Dig into the delay-notice drafts.', full=False, env_extra=None):
        flags = tuple(f for f in self.kind_flags(flags) if f != 'no-kind')
        if '--successor' in flags and '--state' not in flags and 'no-state' not in flags:
            flags = (*flags, '--state', self.state())   # a successor starts from the state file its session wrote
        flags = tuple(f for f in flags if f != 'no-state')
        p = self.run_hive('spawn', '--name', name, *flags, stdin=brief, self_id=who, ok=False, full=True, env_extra=env_extra)
        return (json.loads(p.stdout), p) if full else json.loads(p.stdout)

    def test_a_sub_session_starts_in_the_background_knowing_its_parent(self):
        r = self.spawn('notice drafts')
        self.assertEqual(r, {'action': 'started', 'name': 'notice-drafts', 'where': 'background', 'id': 'abcd1234',
                             'kind': 'errand', 'jobDir': os.path.join(self.home, '.claude', 'jobs', 'abcd1234')})
        argv = self.spawns()[0]['argv']
        self.assertEqual(argv[:4], ['--bg', '-n', 'notice-drafts', '--'])
        self.assertIn("an errand sub-session that work-aa started with the user's yes", argv[4])
        self.assertIn('Debrief from sub-session notice-drafts', argv[4])
        self.assertIn('Dig into the delay-notice drafts.', argv[4])
        self.assertIn('work-aa started sub-session notice-drafts: errand: Dig into', self.run_hive('log'))

    # --- the kind: errand or sit-down ---

    def test_a_spawn_without_a_kind_is_refused_with_the_verb_test(self):
        r, p = self.spawn('notice drafts', 'no-kind', full=True)
        self.assertEqual(r['action'], 'refused')
        self.assertIn('--kind errand or --kind sit-down', r['reason'])
        self.assertEqual(len(r['test']), 3)
        self.assertEqual(p.returncode, 1)
        said = p.stderr.splitlines()
        self.assertEqual(len(said), 4, 'a heading and the three-line verb test')
        self.assertIn('the user does the verb', said[1])
        self.assertIn('the session does the verb', said[2])
        self.assertIn('Still unclear', said[3])
        self.assertEqual(self.spawns(), [], 'nothing started')
        self.assertNotIn('notice-drafts', self.run_hive('log'))

    def test_a_kind_outside_the_two_is_refused(self):
        p = self.run_hive('spawn', '--name', 'x', '--kind', 'huddle', stdin='Brief.', ok=False, full=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.spawns(), [])

    def test_a_successor_needs_no_kind_and_records_none(self):
        self.run_hive('role', *self.DESK_ROLE)
        r = self.spawn('desk-next', '--successor', '--kind', 'sit-down')
        self.assertEqual(r['action'], 'started')
        self.assertNotIn('kind', r)
        self.assertIsNone(self.children_file()[0]['kind'])
        self.assertNotIn('sit-down', self.spawns()[0]['argv'][4].split('## Brief')[0])

    def test_a_sit_down_is_told_to_prep_wait_for_the_user_and_fold_back_at_its_end_goal(self):
        r = self.spawn('prototypes', '--kind', 'sit-down', brief='Pick rounds. End goal: picks recorded.')
        self.assertEqual((r['where'], r['kind']), ('background', 'sit-down'))
        header = self.spawns()[0]['argv'][4].split('## Brief')[0]
        self.assertIn("a sit-down sub-session that work-aa started with the user's yes", header)
        self.assertIn('the user works in this session with you', header)
        self.assertIn("prep on your own first", header)
        self.assertIn('wait for them', header)
        self.assertIn("When the brief's end goal is done (its check passes, or the user says they are done)", header)
        self.assertIn('Debrief from sub-session prototypes', header)
        self.assertIn('time without the user is no reason to fold back', header)
        self.assertNotIn('cannot start sub-sessions', header, 'any session may start its own (e1217-34)')
        self.assertEqual(self.children_file()[0]['kind'], 'sit-down')
        spawned = [json.loads(l) for l in open(os.path.join(self.home, '.claude', 'session-hive', 'log.ndjson'))
                   if '"spawn"' in l]
        self.assertEqual(spawned[0]['kind'], 'sit-down', 'the log event carries the kind for desk.py and the panel')
        self.assertIn('started sub-session prototypes: sit-down: Pick rounds', self.run_hive('log'))
        # The startup lists show the kind: the parent's, and the sit-down's own (its fold-back line).
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'sit-0008', 'prototypes', '/work/repo')
        self.assertIn('sit-down sub-session of work-aa', self.run_hive('peers'))
        mine = self.run_hive('peers', self_id='sit-0008')
        self.assertIn('You are a sit-down sub-session of **work-aa**: the user works in you', mine)
        self.assertIn("When your brief's end goal is done", mine)

    def test_an_errands_startup_list_reads_as_before(self):
        self.spawn('notice drafts')
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'kid-0008', 'notice-drafts', '/work/repo')
        self.assertIn('errand sub-session of work-aa', self.run_hive('peers'))
        self.assertIn('You are an errand sub-session of **work-aa**. When your brief is done',
                      self.run_hive('peers', self_id='kid-0008'))

    def test_a_spawn_with_no_kind_and_no_brief_still_prints_the_verb_test(self):
        r, p = self.spawn('notice drafts', 'no-kind', brief='', full=True)
        self.assertIn('--kind errand or --kind sit-down', r['reason'])
        self.assertIn('The verb test', p.stderr)

    # --- a brief carrying the user's request quotes him under His words, and the child reads limits back (e1209-92) ---

    def spawn_log(self):
        try:
            return [r for r in self.log() if r.get('dir') == 'spawn']
        except OSError:
            return []

    def test_a_brief_naming_the_user_with_no_his_words_block_is_refused(self):
        self.user_names('Sam')
        for kind in ('errand', 'sit-down'):
            r = self.spawn('runner-health', '--kind', kind,
                           brief='Sam is low on usage: wait for his yes before dispatching subagents. Review the runner.')
            self.assertEqual(r['action'], 'refused', kind)
            self.assertIn('names Sam but has no `His words:` block (e1209-92)', r['reason'])
            self.assertIn('`His words: none`', r['reason'], 'the way out for a brief that carries no request of his')
        self.assertEqual(self.spawns(), [], 'nothing started')
        self.assertEqual(self.spawn_log(), [])

    def test_his_words_quoted_from_his_typed_turn_start_it_and_the_child_reads_limits_back(self):
        self.user_names('Sam')
        self.typed('Review the runner. It could use subagents, since this is really quite valuable.')
        brief = ('Review the runner architecture for Sam.\n\nHis words: "It could use subagents, since this is really '
                 'quite valuable."\n\nDone check: the review file lists every finding.')
        r = self.spawn('runner-architecture', '--kind', 'errand', brief=brief)
        self.assertEqual(r['action'], 'started')
        self.assertNotIn('wordsWarning', r)
        header, sent = self.spawns()[0]['argv'][4].split('## Brief', 1)
        self.assertIn("Your brief quotes the user's words under `His words:` (e1209-92)", header)
        self.assertIn('read back each limit the brief sets you (usage or subagents, scope, who files what', header)
        self.assertIn("is your parent's reading, not his", header)
        self.assertIn('His words: "It could use subagents', sent, 'the block reaches the child whole')
        self.assertEqual(self.spawn_log()[-1]['hisWords'], 'quoted')

    def test_a_sit_down_gets_the_read_back_too(self):
        self.user_names('Sam')
        self.typed('walk me through the menu, and make Catalyst look designed, not generated')
        r = self.spawn('menu', '--kind', 'sit-down',
                       brief='For Sam to walk through.\nHis words:\n> make Catalyst look designed, not generated\n')
        self.assertEqual(r['action'], 'started')
        self.assertNotIn('wordsWarning', r)
        self.assertIn('read back each limit', self.spawns()[0]['argv'][4].split('## Brief')[0])

    def test_his_words_none_starts_it_without_the_read_back(self):
        self.user_names('Sam')
        r = self.spawn('builder', '--kind', 'errand',
                       brief='Build ticket CAT-12 (Sam approved the batch, e1209-80).\nHis words: none, ticket work.')
        self.assertEqual(r['action'], 'started')
        self.assertNotIn('wordsWarning', r)
        self.assertNotIn('read back each limit', self.spawns()[0]['argv'][4])
        self.assertEqual(self.spawn_log()[-1]['hisWords'], 'none')

    def test_a_brief_that_never_names_the_user_starts_as_before(self):
        self.user_names('Sam')
        r = self.spawn('notice drafts', '--kind', 'errand', brief='Dig into the delay-notice drafts.')
        self.assertEqual(r['action'], 'started')
        self.assertNotIn('read back each limit', self.spawns()[0]['argv'][4])
        self.assertEqual(self.spawn_log()[-1]['hisWords'], 'absent')

    def test_his_words_not_found_as_his_start_it_with_a_warning(self):
        self.user_names('Sam')
        self.typed('Review the runner. It could use subagents.')
        r = self.spawn('runner-speed', '--kind', 'errand',
                       brief='His words: "Sam is low on usage, so wait for his yes before subagents"\nReview it.')
        self.assertEqual(r['action'], 'started', 'a quote the hive cannot find warns; it never blocks')
        self.assertIn('Warning, not refused (e1209-92)', r['wordsWarning'])
        self.assertIn('Sam is low on usage', r['wordsWarning'])
        self.assertEqual(self.spawn_log()[-1]['hisWords'], 'unmatched')

    def test_his_words_from_a_decision_record_count_as_his(self):
        self.user_names('Sam')
        self.run_hive('decide', '--words', 'yes to recs, item 3, briefs quote his words', '--workspace', '/work/repo',
                      '--area', 'sessions', 'briefs quote his words')
        r = self.spawn('retro-guards', '--kind', 'errand',
                       brief='Build Sam\'s pick.\nHis words: "yes to recs ... briefs quote his words"')
        self.assertEqual(r['action'], 'started')
        self.assertNotIn('wordsWarning', r)

    def test_a_successor_brief_needs_no_his_words_block(self):
        self.user_names('Sam')
        self.run_hive('role', *self.DESK_ROLE)
        r = self.spawn('desk-next', '--successor', brief="Carry on Sam's list from the state file.")
        self.assertEqual(r['action'], 'started')
        self.assertNotIn('hisWords', self.spawn_log()[-1])

    def test_the_house_rules_ask_for_his_words_in_a_brief(self):
        self.assertIn("the user's request or limits verbatim in a `His words:` block", self.run_hive('peers'))

    # --- sub-sessions in a VS Code tab ---

    def tab_setup(self, folder=None):
        """A real folder for this session, and a live panel whose window has `folder` (default: it) open."""
        self.default_kind = 'sit-down'
        self.repo = tempfile.mkdtemp()
        self.me = self.register(os.getpid(), 'me-0001', 'work-aa', self.repo)
        panels = os.path.join(self.home, '.claude', 'session-hive', 'panels')
        os.makedirs(panels, exist_ok=True)
        with open(os.path.join(panels, f'{os.getpid()}.json'), 'w') as f:
            json.dump({'pid': os.getpid(), 'procStart': proc_start(os.getpid()), 'folders': [folder or self.repo]}, f)
        self.spawn_dir = os.path.join(self.home, '.claude', 'session-hive', 'spawn')
        # A live process to stand in for the new tab's session.
        self.tab_proc = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (self.tab_proc.kill(), self.tab_proc.wait()))

    def fake_panel(self, pickup=True):
        """Stands in for the panel and the new tab: opens each request, then (pickup) takes it as the tab's
        session would. Returns the thread and the pickup answers."""
        import threading
        got = []
        def run():
            end = time.time() + 10
            while time.time() < end:
                for f in os.listdir(self.spawn_dir) if os.path.isdir(self.spawn_dir) else []:
                    if f.endswith('.json'):
                        token = f[:-5]
                        os.rename(os.path.join(self.spawn_dir, f), os.path.join(self.spawn_dir, token + '.opening'))
                        if pickup:
                            self.register(self.tab_proc.pid, 'tab-0009', 'repo-3', self.repo)
                            got.append(json.loads(self.run_hive('pickup', '--token', token, self_id='tab-0009')))
                        return
                time.sleep(0.05)
        t = threading.Thread(target=run)
        t.start()
        return t, got

    def test_with_a_panel_open_on_the_folder_a_sub_session_starts_in_a_tab(self):
        self.tab_setup()
        t, got = self.fake_panel()
        r = self.spawn('notice drafts')
        t.join()
        self.assertEqual(r, {'action': 'started', 'name': 'notice-drafts', 'where': 'tab', 'id': 'tab-0009',
                             'messageAs': 'repo-3', 'kind': 'sit-down'})
        self.assertEqual(self.spawns(), [], 'no background session')
        self.assertEqual(got[0]['action'], 'submit')
        self.assertIn("a sit-down sub-session that work-aa started with the user's yes", got[0]['text'])
        self.assertIn('Dig into the delay-notice drafts.', got[0]['text'])
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json')) as f:
            kid = json.load(f)[-1]
        self.assertEqual((kid['name'], kid['sessionId'], kid.get('pending')), ('notice-drafts', 'tab-0009', None))
        debrief = self.run_hive('debrief', self_id='tab-0009', ok=False)
        self.assertIn('work-aa', debrief, 'found by its session id, so it knows its parent')
        peers = self.run_hive('peers')
        self.assertIn('**repo-3**', peers, 'listed by the name messages reach it by')
        self.assertIn('sub-session notice-drafts of work-aa', peers)
        mine = self.run_hive('peers', self_id='tab-0009')
        self.assertIn('You are **repo-3**. Your sub-session name is notice-drafts', mine)
        self.assertIn('Debrief from sub-session notice-drafts', mine)

    def test_the_tab_session_knows_it_is_a_sub_session_as_soon_as_it_takes_the_brief(self):
        self.tab_setup()
        seen = {}
        t, got = self.fake_panel()
        orig = self.run_hive
        def spy(*args, **kw):
            out = orig(*args, **kw)
            if args[:1] == ('pickup',):
                seen['debrief'] = orig('debrief', self_id='tab-0009', ok=False)
            return out
        self.run_hive = spy
        self.spawn_quick('notice drafts')
        t.join()
        self.assertIn('work-aa', seen['debrief'], 'before spawn itself has seen the pickup')

    def test_a_spawn_interrupted_while_it_waits_leaves_no_request_and_no_entry(self):
        import signal
        self.tab_setup()
        env = dict(os.environ, HOME=self.home, HIVE_CLAUDE=self.fake_claude())
        p = subprocess.Popen([sys.executable, '-I', HIVE, '--self', 'me-0001', 'spawn', '--name', 'cut-short',
                              '--kind', 'sit-down'],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        p.stdin.write('Brief.'); p.stdin.close()
        end = time.time() + 5
        while not (os.path.isdir(self.spawn_dir) and any(f.endswith('.json') for f in os.listdir(self.spawn_dir))):
            self.assertLess(time.time(), end); time.sleep(0.05)
        p.send_signal(signal.SIGINT); p.wait(10); p.stdout.close(); p.stderr.close()
        self.assertEqual([f for f in os.listdir(self.spawn_dir) if f.endswith(('.json', '.opening'))], [])
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json')) as f:
            self.assertEqual([k['name'] for k in json.load(f)], [], 'the name is free again')

    def test_a_second_pickup_of_the_same_request_gets_nothing(self):
        self.tab_setup()
        t, got = self.fake_panel()
        self.spawn('notice drafts')
        t.join()
        token = [f for f in os.listdir(self.spawn_dir) if f.endswith('.taken')][0][:-6]
        again = json.loads(self.run_hive('pickup', '--token', token, self_id='tab-0009'))
        self.assertEqual(again['action'], 'none')

    def test_when_no_panel_opens_the_tab_it_starts_in_the_background(self):
        self.tab_setup()
        r = self.spawn_quick('notice drafts')
        self.assertEqual((r['action'], r['where'], r['id']), ('started', 'background', 'abcd1234'))
        self.assertIn('no Claude Sessions panel opened a tab', r['note'])
        self.assertEqual(len(self.spawns()), 1)
        self.assertTrue(any(f.endswith('.fallback') for f in os.listdir(self.spawn_dir)))

    def test_a_tab_whose_session_never_takes_the_brief_is_withdrawn_and_it_starts_in_the_background(self):
        self.tab_setup()
        t, _ = self.fake_panel(pickup=False)
        r = self.spawn_quick('notice drafts')
        t.join()
        self.assertEqual(r['where'], 'background')
        self.assertIn('never took the brief', r['note'])
        token = [f for f in os.listdir(self.spawn_dir) if f.endswith('.withdrawn')][0][:-10]
        late = json.loads(self.run_hive('pickup', '--token', token, self_id='me-0001'))
        self.assertEqual(late['action'], 'none', 'a late session finds nothing to take')

    def test_a_panel_on_another_folder_is_not_asked(self):
        self.tab_setup(folder='/somewhere/else')
        start = time.time()
        r = self.spawn('notice drafts')
        self.assertEqual(r['where'], 'background')
        self.assertNotIn('note', r)
        self.assertLess(time.time() - start, 5, 'no wait for a tab')

    def test_a_panel_whose_process_ended_is_not_asked(self):
        self.tab_setup()
        panels = os.path.join(self.home, '.claude', 'session-hive', 'panels')
        with open(os.path.join(panels, f'{os.getpid()}.json'), 'w') as f:
            json.dump({'pid': os.getpid(), 'procStart': '1', 'folders': [self.repo]}, f)
        self.assertNotIn('note', self.spawn('notice drafts'))

    def test_pickup_refuses_a_token_that_is_not_one(self):
        self.assertEqual(json.loads(self.run_hive('pickup', '--token', '../children'))['action'], 'none')

    def spawn_quick(self, name):
        return json.loads(self.run_hive('spawn', '--name', name, *self.kind_flags(()),
                                        stdin='Dig into the delay-notice drafts.', ok=False,
                                        env_extra={'HIVE_TAB_CLAIM_SECONDS': '1', 'HIVE_TAB_PICKUP_SECONDS': '1'}))

    def test_an_errand_never_asks_the_panel_for_a_tab(self):
        self.tab_setup()
        start = time.time()
        r = self.spawn('notice drafts', '--kind', 'errand')
        self.assertEqual((r['where'], r['kind']), ('background', 'errand'))
        self.assertNotIn('note', r)
        self.assertLess(time.time() - start, 5, 'no wait for a tab')
        self.assertEqual(os.listdir(self.spawn_dir) if os.path.isdir(self.spawn_dir) else [], [], 'no request left')

    def test_a_successor_never_asks_the_panel_for_a_tab(self):
        self.tab_setup()
        self.run_hive('role', *self.DESK_ROLE)
        r = self.spawn('desk-next', '--successor')
        self.assertEqual(r['where'], 'background')
        self.assertNotIn('note', r)
        self.assertEqual(os.listdir(self.spawn_dir) if os.path.isdir(self.spawn_dir) else [], [], 'no request left')

    def test_a_sit_down_while_the_user_is_away_starts_in_the_background(self):
        self.tab_setup()
        self.set_away()
        start = time.time()
        r = self.spawn('notice drafts')
        self.assertEqual((r['where'], r['kind']), ('background', 'sit-down'))
        self.assertIn('the user is away', r['note'], 'the parent can tell the user why it is not a tab')
        self.assertLess(time.time() - start, 5, 'no wait for a tab nobody is at')
        self.assertEqual(os.listdir(self.spawn_dir) if os.path.isdir(self.spawn_dir) else [], [], 'no request left')

    # --- a watching background session opened in VS Code ---

    def resume_note(self, sid, watching='Poll deploy for d98af1fd', age=0):
        d = os.path.join(self.home, '.claude', 'session-hive', 'resume')
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, sid + '.json'), 'w') as f:
            json.dump({'at': time.time() - age, 'watching': watching}, f)

    def test_a_session_opened_mid_watch_is_told_once_what_was_cut_off(self):
        self.resume_note('me-0001')
        said = self.run_hive('resumed')
        self.assertIn('Poll deploy for d98af1fd', said)
        self.assertIn('start it again', said)
        self.assertEqual(self.run_hive('resumed'), '', 'once')

    def test_a_session_opened_while_waiting_is_told_once_to_ask_again(self):
        self.resume_note('me-0001', watching='')
        d = os.path.join(self.home, '.claude', 'session-hive', 'resume', 'me-0001.json')
        with open(d) as f:
            note = json.load(f)
        note['waiting'] = 'approve Bash: curl -sI https://example.org'
        with open(d, 'w') as f:
            json.dump(note, f)
        said = self.run_hive('resumed')
        self.assertIn('approve Bash: curl -sI https://example.org', said)
        self.assertNotIn('Ask again now', said, 'e1211-14: no prompt fired while the user is clicking in')
        self.assertIn("Don't ask again in this turn", said)
        self.assertIn("reply 'go'", said)
        self.assertNotIn('background command', said)
        self.assertEqual(self.run_hive('resumed'), '', 'once')

    def note_fields(self, sid, **fields):
        d = os.path.join(self.home, '.claude', 'session-hive', 'resume', sid + '.json')
        os.makedirs(os.path.dirname(d), exist_ok=True)
        with open(d, 'w') as f:
            json.dump({'at': time.time(), **fields}, f)

    def test_a_session_opened_in_its_repos_window_from_a_worktree_gets_one_note_naming_its_folder(self):
        # e1210-30: the panel opens it directly; one note carries both the move and the cut-off watch.
        self.note_fields('me-0001', watching='Poll deploy', movedFrom='/repo/.claude/worktrees/wt')
        said = self.run_hive('resumed')
        self.assertIn('Poll deploy', said)
        self.assertIn('your files are still in /repo/.claude/worktrees/wt', said)
        self.assertEqual(said.count('[session hive]'), 1)
        self.assertEqual(self.run_hive('resumed'), '', 'once')

    def test_moved_while_waiting_names_its_folder_and_asks_again(self):
        self.note_fields('me-0001', waiting='ship today?', movedFrom='/repo/wt')
        said = self.run_hive('resumed')
        self.assertIn('ship today?', said)
        self.assertIn('cd into it', said)
        self.assertNotIn('background command', said)

    def test_moved_only_says_where_its_files_are_and_nothing_about_a_watch(self):
        self.note_fields('me-0001', movedFrom='/repo/wt')
        said = self.run_hive('resumed')
        self.assertIn('/repo/wt', said)
        self.assertNotIn('background command', said)
        self.assertNotIn('Ask again', said)

    def test_a_note_with_no_watch_and_no_move_says_nothing(self):
        self.note_fields('me-0001')
        self.assertEqual(self.run_hive('resumed'), '')

    def test_no_note_and_a_stale_note_say_nothing(self):
        self.assertEqual(self.run_hive('resumed'), '')
        self.resume_note('me-0001', age=7200)
        self.assertEqual(self.run_hive('resumed'), '')

    def test_another_sessions_note_is_left_for_it(self):
        self.resume_note('peer-0002')
        self.assertEqual(self.run_hive('resumed'), '')
        self.assertIn('Poll deploy', self.run_hive('resumed', self_id='peer-0002'))

    def make_peer_a_child(self):
        os.makedirs(os.path.join(self.home, '.claude', 'session-hive'), exist_ok=True)
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
            json.dump([{'name': 'work-bb', 'parent': 'work-aa', 'parentId': 'me-0001', 'at': time.time()}], f)

    def test_a_taken_name_gets_a_number(self):
        self.assertEqual(self.spawn('work-bb')['name'], 'work-bb-2')

    def test_a_plain_sub_session_starts_its_own_and_its_debrief_comes_back_to_it(self):
        """e1217-34: any session may start a sub-session, not only the Desk, the kit lead and successors."""
        self.make_peer_a_child()
        r = self.spawn('deeper', who='peer-0002')
        self.assertEqual(r['action'], 'started')
        kid = [k for k in self.children_file() if k['name'] == 'deeper'][0]
        self.assertEqual((kid['parent'], kid['parentId'], kid['route']), ('work-bb', 'peer-0002', None))
        header = self.spawns()[0]['argv'][4].split('## Brief')[0]
        self.assertIn("an errand sub-session that work-bb started with the user's yes", header)
        self.assertIn('send a one-line debrief with SendMessage to work-bb (once it has finished, to the one `python3 -I ', header)
        self.assertNotIn('cannot start sub-sessions', header)
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'abcd1234-deep', 'deeper', '/work/repo')
        self.assertEqual(self.run_hive('debrief', self_id='abcd1234-deep').strip(), 'work-bb  (your parent)')
        self.assertNotIn('cannot start its own', self.run_hive('peers', self_id='peer-0002'))

    DESK_ROLE = ('--workspace', '/work/repo', '--area', 'hire', '--role', 'desk')

    def children_file(self):
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json')) as f:
            return json.load(f)

    def test_a_sub_session_holding_a_desk_role_starts_its_own_one_level_down(self):
        self.make_peer_a_child()
        self.run_hive('role', *self.DESK_ROLE, self_id='peer-0002')
        r = self.spawn('builder', who='peer-0002')
        self.assertEqual(r['action'], 'started')
        kid = [k for k in self.children_file() if k['name'] == 'builder'][0]
        self.assertEqual((kid['parent'], kid['parentId']), ('work-bb', 'peer-0002'), "the successor's children are its own")
        self.assertEqual(kid['route'], {'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'})
        header = self.spawns()[0]['argv'][4].split('## Brief')[0]
        self.assertNotIn('cannot start sub-sessions', header, 'any session may start its own (e1217-34)')

    def test_a_desk_roles_child_starts_its_own_which_debriefs_it_by_name(self):
        self.make_peer_a_child()
        self.run_hive('role', *self.DESK_ROLE, self_id='peer-0002')
        self.spawn('builder', who='peer-0002')
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'kid-0005', 'builder', '/work/repo')
        r = self.spawn('deeper', who='kid-0005')
        self.assertEqual(r['action'], 'started')
        kid = [k for k in self.children_file() if k['name'] == 'deeper'][0]
        self.assertEqual((kid['parent'], kid['parentId'], kid['route']), ('builder', 'kid-0005', None),
                         'the builder holds no role: its own errand debriefs it, not the Desk')

    def test_a_sub_session_holding_any_role_starts_its_own(self):
        self.make_peer_a_child()
        self.run_hive('role', '--workspace', '/work/repo', '--area', 'runner', '--role', 'builder', self_id='peer-0002')
        self.assertEqual(self.spawn('deeper', who='peer-0002')['action'], 'started')

    # --- HIRE's kit lead (e1125-07): a lead role on LEAD_ROLES lifts the limit as a desk role does ---

    def kit_lead_role(self, workspace=None, area='runner', role='kit-lead'):
        return ('--workspace', workspace or os.path.join(self.home, 'hire'), '--area', area, '--role', role)

    def test_a_sub_session_holding_hires_kit_lead_role_starts_its_own_one_level_down(self):
        self.make_peer_a_child()
        self.run_hive('role', *self.kit_lead_role(), self_id='peer-0002')
        told = self.run_hive('peers', self_id='peer-0002')
        self.assertIn('you hold the kit-lead role for runner: you may start crew sub-sessions of your own '
                      '(they debrief whoever holds that role)', told)
        self.assertIn('When your brief is done', told, 'the kit lead still owes the Desk what its brief asks')
        self.assertIn('That successor owes work-aa no debrief, so send the debrief your brief asks for before you hand '
                      'off', told)
        self.assertEqual(self.run_hive('debrief', self_id='peer-0002').split()[0], 'work-aa', 'its parent, as before')
        r = self.spawn('kit-builder-a', who='peer-0002')
        self.assertEqual(r['action'], 'started')
        kid = [k for k in self.children_file() if k['name'] == 'kit-builder-a'][0]
        self.assertEqual((kid['parent'], kid['parentId']), ('work-bb', 'peer-0002'))
        self.assertEqual(kid['route'], {'workspace': os.path.join(self.home, 'hire'), 'area': 'runner', 'role': 'kit-lead'})
        header = self.spawns()[0]['argv'][4].split('## Brief')[0]
        self.assertIn('to whoever holds the kit-lead role for runner when you finish', header)
        self.assertNotIn('cannot start sub-sessions', header)
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'kid-0005', 'kit-builder-a', '/work/repo')
        r = self.spawn('deeper', who='kid-0005')
        self.assertEqual(r['action'], 'started', 'a kit builder may start its own (e1217-34)')
        kid = [k for k in self.children_file() if k['name'] == 'deeper'][0]
        self.assertEqual((kid['parent'], kid['route']), ('kit-builder-a', None), 'it debriefs the builder, not the kit lead')

    # --- sessions past the hand-off ceiling (1129-e05) ---

    def grown_to(self, sid, tokens):
        self.transcript(sid, '/work/repo', [{'type': 'assistant', 'message': {'role': 'assistant', 'content': [],
                        'usage': {'input_tokens': tokens, 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}}])

    def crew(self, **tokens):
        """The kit lead (work-aa) and a live crew session at each of `tokens`, started by an earlier kit lead."""
        self.run_hive('role', *self.kit_lead_role())
        route = {'workspace': os.path.join(self.home, 'hire'), 'area': 'runner', 'role': 'kit-lead'}
        kids = []
        for name, n in tokens.items():
            p = subprocess.Popen(['sleep', '60'])
            self.addCleanup(lambda p=p: (p.kill(), p.wait()))
            sid = f'{name}-sid'
            self.register(p.pid, sid, name, '/work/repo')
            self.grown_to(sid, n)
            kids.append({'name': name, 'sessionId': sid, 'parent': 'kit-lead-0', 'parentId': 'gone-0000',
                         'at': time.time(), 'route': route, 'kind': 'errand'})
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
            json.dump(kids, f)
        return kids

    def save_kids(self, kids):
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
            json.dump(kids, f)

    def test_a_crew_session_past_the_ceiling_is_named_to_the_lead_and_one_under_it_is_not(self):
        self.crew(over=351_000, under=349_000, at=350_000)
        said = {'crew': self.run_hive('crew'), 'since': self.run_hive('since', '--take'),
                'receive': self.receive(sender='under')['text']}
        for where, text in said.items():
            self.assertIn('Past the 350k hand-off ceiling: at (350k), over (351k).', text, where)
            self.assertNotIn('under (', text, where)
        self.assertNotIn('ceiling', self.receive('--busy', '1', sender='under')['text'], 'mid-turn, the lead is already awake')

    def test_the_spawn_answer_row_and_fold_line_name_the_crew_past_the_ceiling(self):
        self.crew(over=351_000, under=349_000)
        self.assertEqual(self.spawn('builder')['overCeiling'], ['over (351k)'])
        row = [r for r in self.log() if r['dir'] == 'spawn'][-1]
        self.assertEqual(row['overCeiling'], ['over (351k)'])
        fold = self.run_hive('since', self_id='peer-0002')
        self.assertIn('spawn work-aa started builder: errand: Dig into the delay-notice drafts. · past the 350k ceiling: over (351k)', fold)

    def test_a_parent_that_holds_no_lead_role_hears_nothing_at_spawn_either(self):
        kids = self.crew(over=351_000)
        kids[0]['parentId'] = 'peer-0002'
        self.save_kids(kids)
        self.assertNotIn('overCeiling', self.spawn('helper', who='peer-0002'))

    def test_a_crew_that_cannot_be_read_stops_no_spawn_wake_or_delivery(self):
        self.crew(over=351_000)
        d = os.path.join(self.home, '.claude', 'projects', '-work-repo')
        for x in ('a', 'b'):   # two transcripts of one id, one dangling: os.path.getsize raises
            os.makedirs(os.path.join(self.home, '.claude', 'projects', x), exist_ok=True)
            os.symlink(os.path.join(d, 'gone'), os.path.join(self.home, '.claude', 'projects', x, 'over-sid.jsonl'))
        self.assertEqual(self.run_hive('crew'), '')
        self.assertEqual(self.receive(sender='over')['action'], 'deliver')
        r = self.spawn('builder')
        self.assertEqual((r['action'], r.get('overCeiling')), ('started', None))
        self.assertEqual(self.log()[-1]['dir'], 'spawn')

    def test_an_error_row_with_no_usage_does_not_hide_a_session_past_the_ceiling(self):
        self.crew(over=351_000)
        with open(os.path.join(self.home, '.claude', 'projects', '-work-repo', 'over-sid.jsonl'), 'a') as f:
            f.write(json.dumps({'type': 'assistant', 'message': {'usage': {'input_tokens': 0, 'cache_read_input_tokens': 0,
                                                                           'cache_creation_input_tokens': 0}}}) + '\n')
        self.assertIn('over (351k)', self.run_hive('crew'))

    def test_with_the_crew_under_the_ceiling_nothing_is_said(self):
        self.crew(under=349_000)
        self.assertEqual(self.run_hive('crew'), '')
        self.assertNotIn('overCeiling', self.spawn('builder'))
        self.assertNotIn('ceiling', self.run_hive('since') + self.receive(sender='under')['text'])
        self.assertNotIn('overCeiling', [r for r in self.log() if r['dir'] == 'spawn'][-1])

    def test_the_peer_list_marks_a_crew_session_past_the_ceiling(self):
        self.crew(over=351_000, under=349_000)
        rows = self.run_hive('peers', self_id='peer-0002').split('\n')
        self.assertIn('past the 350k hand-off ceiling', next(r for r in rows if r.startswith('- **over**')))
        self.assertNotIn('ceiling', next(r for r in rows if r.startswith('- **under**')))

    def test_a_crew_session_that_handed_off_is_left_out_and_one_ready_to_close_says_so(self):
        kids = self.crew(handed=360_000, done=355_000)
        self.save_kids(kids + [{'name': 'next', 'sessionId': 'next-sid', 'successorOfId': 'handed-sid', 'at': time.time()}])
        self.run_hive('done', self_id='done-sid')
        self.assertIn('ceiling: done (355k, ready to close).', self.run_hive('crew'))

    def test_only_a_lead_hears_of_the_crew_and_only_of_its_own(self):
        self.crew(over=351_000)
        self.assertEqual(self.run_hive('crew', self_id='peer-0002'), '', 'holds no lead role')
        self.run_hive('role', '--workspace', '/work/repo', '--area', 'hire', '--role', 'desk', self_id='peer-0002')
        self.assertEqual(self.run_hive('crew', self_id='peer-0002'), '', "the kit lead's crew is not the Desk's")

    def unrouted(self, name, who):
        """`name`, started by `who` (any session may, e1217-34), debriefs `who` by name: no role routes it."""
        r = self.spawn(name, who=who)
        self.assertEqual(r['action'], 'started')
        kid = [k for k in self.children_file() if k['name'] == r['name']][0]
        return kid['route']

    def test_a_kit_lead_role_anywhere_else_and_other_roles_are_not_the_kit_lead(self):
        self.make_peer_a_child()
        for role in (self.kit_lead_role(area='hire'), self.kit_lead_role(workspace='/work/repo'),
                     self.kit_lead_role(role='triage'), self.kit_lead_role(role='builder')):
            self.run_hive('role', *role, self_id='peer-0002')
            self.assertEqual(self.spawn('deeper', who='peer-0002')['action'], 'started', role)
            self.assertNotIn('kit-lead role for', self.run_hive('peers', self_id='peer-0002'), role)

    def test_a_kit_leads_successor_takes_the_role_and_starts_the_crew(self):
        self.make_peer_a_child()
        self.run_hive('role', *self.kit_lead_role(), self_id='peer-0002')
        r = self.spawn('kit-lead-2', '--successor', who='peer-0002', brief='Carry on from the state file.')
        self.assertEqual(r['action'], 'started')
        header = self.spawns()[0]['argv'][-1].split('## Brief')[0]   # after `--`: a kit lead starts lean (e1130-84)
        self.assertIn('the successor that work-bb started to take over its kit-lead role for runner', header)
        self.assertIn(f"role --workspace {os.path.join(self.home, 'hire')} --area runner --role kit-lead", header)
        self.assertIn('you owe it no debrief', header)
        self.assertNotIn('cannot start sub-sessions', header)
        kid = [k for k in self.children_file() if k['name'] == 'kit-lead-2'][0]
        self.assertTrue(kid['successor'])
        self.assertEqual(kid['route']['role'], 'kit-lead')
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'next-0006', 'kit-lead-2', '/work/repo')
        self.assertIn('You are the successor **work-bb** started for its kit-lead role for runner',
                      self.run_hive('peers', self_id='next-0006'))
        self.assertIsNone(self.unrouted('too-soon', 'next-0006'), 'not the role\'s crew before it takes the role')
        took = self.run_hive('role', *self.kit_lead_role(), self_id='next-0006', full=True)
        self.assertEqual(took.stderr, '', 'the planned handoff does not warn that the old kit lead is still live')
        self.assertIn('you hold the kit-lead role for runner: you owe it no debrief',
                      self.run_hive('peers', self_id='next-0006'))
        self.assertEqual(self.spawn('triage', who='next-0006')['action'], 'started')
        owes = self.run_hive('debrief', self_id='next-0006', ok=False, full=True)
        self.assertEqual(owes.returncode, 1)
        self.assertIn("kit-lead-2 is work-bb's successor, so it owes work-bb no debrief", owes.stderr)
        self.assertIsNone(self.unrouted('late', 'peer-0002'), 'the route went with the role')

    # --- a lean start (e1130-84): the kit's crew starts without the tools and connectors it never uses ---

    LEAN = ['Artifact', 'ArtifactComments', 'ArtifactData', 'Workflow', 'EnterWorktree', 'ExitWorktree',
            'AskUserQuestion', 'SendFeedback', 'ScheduleWakeup', 'ReportFindings', 'DesignSync', 'RemoteTrigger']

    def lean_spawn(self, name, *flags, **kw):
        """Spawn `name` from the kit lead (work-bb): (the answer, the launch's argv, its children.json entry)."""
        self.make_peer_a_child()
        self.run_hive('role', *self.kit_lead_role(), self_id='peer-0002')
        r = self.spawn(name, *flags, who='peer-0002', **kw)
        self.assertEqual(r['action'], 'started', r)
        return r, self.spawns()[-1]['argv'], [k for k in self.children_file() if k['name'] == name][0]

    def test_the_kit_leads_triage_starts_without_the_unused_tools_skills_agents_and_connectors(self):
        r, argv, kid = self.lean_spawn('runner-triage-1130a')
        self.assertEqual(argv[:3], ['--bg', '-n', 'runner-triage-1130a'])
        self.assertEqual(argv[3:8], ['--disallowedTools', ','.join(self.LEAN + ['Skill', 'Agent']),
                                     '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}'])
        self.assertEqual(argv[8], '--', 'the prompt is never read as a value of a flag')
        self.assertEqual(len(argv), 10)
        header, brief = argv[9].split('## Brief')
        self.assertTrue(header.startswith('You are **runner-triage-1130a**, an errand sub-session'), 'the brief opening is unchanged')
        self.assertIn('You start lean', header)
        self.assertIn('without Artifact, ArtifactComments', header)
        self.assertIn('Skill, Agent, MCP servers and connectors', header)
        self.assertIn('Follow a skill by reading its `SKILL.md`', header)
        self.assertIn('SendMessage and the other deferred tools load through ToolSearch as before', header)
        self.assertIn('Dig into the delay-notice drafts.', brief)
        self.assertEqual((r['lean'], kid['lean']), ('crew-bare', 'crew-bare'))

    def test_the_kit_leads_builder_keeps_skills_and_agents(self):
        r, argv, kid = self.lean_spawn('runner-builder-a240')
        self.assertEqual(argv[3:9], ['--disallowedTools', ','.join(self.LEAN), '--strict-mcp-config', '--mcp-config',
                                     '{"mcpServers":{}}', '--'])
        self.assertNotIn('Skill', argv[4].split(','), 'a builder runs blind-review')
        self.assertNotIn('Agent', argv[4].split(','))
        header = argv[9].split('## Brief')[0]
        self.assertIn('You start lean', header)
        self.assertNotIn('SKILL.md', header)
        self.assertEqual((r['lean'], kid['lean']), ('crew', 'crew'))

    def test_the_kit_leads_successor_starts_lean_too(self):
        r, argv, kid = self.lean_spawn('kit-lead-2', '--successor', brief='Carry on from the state file.')
        self.assertEqual(argv[3:5], ['--disallowedTools', ','.join(self.LEAN + ['Skill', 'Agent'])])
        self.assertEqual(argv[5:9], ['--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}', '--'])
        header = argv[9].split('## Brief')[0]
        self.assertTrue(header.startswith('You are **kit-lead-2**, the successor that work-bb started'))
        self.assertIn('You start lean', header)
        self.assertEqual(kid['lean'], 'crew-bare')
        self.assertIn('or in your own reply when you owe no debrief', header, 'a role successor owes no debrief')

    def test_a_lean_successor_without_the_skill_tool_is_told_to_read_the_skills_it_carries_not_to_load_them(self):
        st = self.state('# S\n## How we work\n- x\n\nskills in use: going-to-bed (step 3 of 5)\n', name='kl.md')
        r, argv, kid = self.lean_spawn('kit-lead-2', '--successor', '--state', st, brief='Carry on.')
        header = argv[-1].split('## Brief')[0]
        self.assertIn('was partway through these skills: going-to-bed (step 3 of 5).', header)
        self.assertIn("Read each one's `SKILL.md` (`.claude/skills/<name>/`; you start without the Skill tool) and find "
                      'which of its steps are done', header)
        self.assertNotIn('Load each (Skill tool)', header)

    def test_every_other_session_starts_as_before(self):
        plain = lambda name: ['--bg', '-n', name, '--']
        r, argv, kid = self.lean_spawn('helper')                      # the kit lead's, but no crew name
        self.assertEqual((argv[:4], len(argv)), (plain('helper'), 5))
        self.assertNotIn('lean', r)
        self.assertNotIn('lean', kid)
        self.assertNotIn('You start lean', argv[4])
        r = self.spawn('runner-triage-x', '--kind', 'sit-down', who='peer-0002')   # the user works in a sit-down
        self.assertEqual(r['action'], 'started', r)
        argv = self.spawns()[-1]['argv']
        self.assertEqual((argv[:4], len(argv)), (plain('runner-triage-x'), 5))
        self.assertNotIn('lean', r)
        r = self.spawn('runner-triage-9')                             # a crew name from a session with no lead role
        argv = self.spawns()[-1]['argv']
        self.assertEqual((argv[:4], len(argv)), (plain('runner-triage-9'), 5))
        self.assertNotIn('You start lean', argv[4])

    def test_a_desks_sub_session_with_a_crew_name_starts_as_before(self):
        self.make_peer_a_child()
        self.run_hive('role', *self.DESK_ROLE, self_id='peer-0002')
        self.assertEqual(self.spawn('runner-builder-a1', who='peer-0002')['action'], 'started')
        argv = self.spawns()[-1]['argv']
        self.assertEqual((argv[:4], len(argv)), (['--bg', '-n', 'runner-builder-a1', '--'], 5))

    def test_a_kit_lead_role_in_another_workspace_starts_no_lean_crew(self):
        self.make_peer_a_child()
        self.run_hive('role', *self.DESK_ROLE, self_id='peer-0002')     # may start its own; holds another kit-lead too
        self.run_hive('role', *self.kit_lead_role(workspace='/work/repo'), self_id='peer-0002')
        self.assertEqual(self.spawn('runner-triage-2', who='peer-0002')['action'], 'started')
        self.assertEqual(len(self.spawns()[-1]['argv']), 5)

    def test_a_builder_that_ran_out_of_room_hands_its_lean_start_to_its_stand_in(self):
        r, argv, kid = self.lean_spawn('runner-builder-a240')
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'kid-0005', 'runner-builder-a240', '/work/repo')
        r = self.spawn('runner-builder-a240b', '--successor', who='kid-0005', brief='Finish the landing.')
        self.assertEqual(r['action'], 'started', r)
        argv = self.spawns()[-1]['argv']
        self.assertEqual(argv[3:5], ['--disallowedTools', ','.join(self.LEAN)])
        self.assertIn("to carry on runner-builder-a240's brief, which ran out of room", argv[-1])
        self.assertEqual(r['lean'], 'crew')

    def test_a_desk_role_handed_on_takes_the_route_with_it(self):
        self.make_peer_a_child()
        self.run_hive('role', *self.DESK_ROLE, self_id='peer-0002')
        self.run_hive('role', *self.DESK_ROLE)   # work-aa takes the desk back
        self.assertIsNone(self.unrouted('deeper', 'peer-0002'))

    def test_a_desk_starts_its_successor_who_takes_the_role_and_starts_its_own(self):
        self.run_hive('role', *self.DESK_ROLE)
        r = self.spawn('desk-next', '--successor', brief='Take over from the handoff block in open-items.md.')
        self.assertEqual(r['action'], 'started')
        header = self.spawns()[0]['argv'][4].split('## Brief')[0]
        self.assertIn('the successor that work-aa started', header)
        self.assertIn('take over its desk role for hire', header)
        self.assertIn('role --workspace /work/repo --area hire --role desk', header)
        self.assertIn('you owe it no debrief', header)
        self.assertNotIn('Debrief from sub-session', header)
        self.assertNotIn('cannot start sub-sessions', header)
        kid = self.children_file()[0]
        self.assertTrue(kid['successor'])
        self.assertIn('work-aa started sub-session desk-next: successor: Take over', self.run_hive('log'))
        # The successor comes up, sees it is one, takes the role, and can start builders of its own.
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'next-0006', 'desk-next', '/work/repo')
        before = self.run_hive('peers', self_id='next-0006')
        self.assertIn('You are the successor **work-aa** started for its desk role for hire', before)
        self.assertNotIn('When your brief is done', before)
        self.assertIn('successor of work-aa', self.run_hive('peers'))
        self.assertIsNone(self.unrouted('too-soon', 'next-0006'), "not the Desk's sub-session before it takes the role")
        self.run_hive('role', *self.DESK_ROLE, self_id='next-0006')
        after = self.run_hive('peers', self_id='next-0006')
        self.assertIn('you hold the desk role for hire: you owe it no debrief', after)
        self.assertEqual(self.spawn('runner-builder', who='next-0006')['action'], 'started')
        self.assertEqual(self.spawn('desk-after', '--successor', who='next-0006')['action'], 'started')
        self.assertEqual(self.spawn('more', who='me-0001')['action'], 'started', 'the old Desk is not a sub-session')
        # The next successor takes the role; the one before it is not told to take it back.
        q = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (q.kill(), q.wait()))
        self.register(q.pid, 'after-0007', 'desk-after', '/work/repo')
        took = self.run_hive('role', *self.DESK_ROLE, self_id='after-0007', full=True)
        self.assertEqual(took.stderr, '', 'the planned handoff does not warn that the old Desk is still live')
        handed = self.run_hive('peers', self_id='next-0006')
        self.assertIn('have handed its desk role for hire on to desk-after: leave the role there', handed)
        self.assertNotIn('Take it first', handed)
        self.assertIsNone(self.unrouted('late', 'next-0006'), 'the route went with the role')
        self.assertIn('you hold the desk role for hire', self.run_hive('peers', self_id='after-0007'))

    def test_taking_a_role_from_a_live_holder_still_warns_outside_a_planned_handoff(self):
        self.run_hive('role', *self.DESK_ROLE)
        p = self.run_hive('role', *self.DESK_ROLE, self_id='peer-0002', full=True)
        self.assertIn('work-aa holds desk for hire and is still live', p.stderr)

    def test_a_successor_taking_another_of_its_parents_roles_is_still_warned(self):
        self.run_hive('role', *self.DESK_ROLE)
        builder = ('--workspace', '/work/repo', '--area', 'runner', '--role', 'builder')
        self.run_hive('role', *builder)
        self.spawn('desk-next', '--successor')
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'next-0006', 'desk-next', '/work/repo')
        self.assertIn('is still live', self.run_hive('role', *builder, self_id='next-0006', full=True).stderr)
        self.assertEqual(self.run_hive('role', *self.DESK_ROLE, self_id='next-0006', full=True).stderr, '')

    def test_the_successors_role_command_is_quoted(self):
        self.run_hive('role', '--workspace', '/work/my repo', '--area', 'schema healing', '--role', 'Desk')
        self.assertEqual(self.spawn('desk-next', '--successor')['action'], 'started', 'the desk role in any case')
        header = self.spawns()[0]['argv'][4]
        self.assertIn("role --workspace '/work/my repo' --area 'schema healing' --role Desk`", header)

    def test_an_unattended_successor_reads_as_one(self):
        self.set_away()
        self.run_hive('role', *self.DESK_ROLE)
        self.spawn('desk-next', '--successor', '--unattended')
        header = self.spawns()[0]['argv'][4].split('## Brief')[0]
        self.assertIn("to take over its desk role for hire, without the user's yes: carry on only "
                      'with the work the user already approved for this role', header)
        self.assertNotIn("your parent's run", header)

    def test_a_successor_that_has_not_taken_the_role_owes_no_debrief(self):
        self.kid({'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'})
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json')) as f:
            kids = json.load(f)
        kids[0]['successor'] = True
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
            json.dump(kids, f)
        p = self.debrief(ok=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn("kid-cc is work-aa's successor, so it owes work-aa no debrief", p.stderr)


    def test_a_successor_or_a_desk_holder_owes_no_debrief(self):
        self.kid({'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'})
        self.run_hive('role', *self.DESK_ROLE, self_id='kid-0004')
        p = self.debrief(ok=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn('kid-cc holds the desk role for hire, so it owes work-aa no debrief', p.stderr)

    def test_unattended_starts_with_the_moon_off_and_says_take_on_no_new_job(self):
        """e1217-32: --unattended no longer needs the panel's moon; its brief still says approved work only."""
        r = self.spawn('night-builder', '--unattended')
        self.assertEqual(r['action'], 'started', 'the moon is off, and it starts')
        header = self.spawns()[0]['argv'][4].split('## Brief')[0]
        self.assertIn("an errand sub-session that work-aa started without the user's yes. Carry on only with work the "
                      "user already approved for your parent's run; take on no new job", header)
        self.assertNotIn('while the user is away', header)
        self.assertTrue(self.children_file()[0]['unattended'])
        self.assertIn('started sub-session night-builder: unattended: errand:', self.run_hive('log'))

    def test_unattended_has_no_count_cap_moon_or_not(self):
        for n in 'abc':   # no cap on how many (Aaron, HIRE e1116-01)
            self.assertEqual(self.spawn(n, '--unattended')['action'], 'started')
        self.set_away()
        for n in 'de':
            self.assertEqual(self.spawn(n, '--unattended')['action'], 'started')
        self.assertIn('take on no new job', self.spawns()[4]['argv'][4])
        self.assertEqual(self.spawn('f')['action'], 'started')

    def test_a_keep_going_or_new_job_note_wakes_a_long_session(self):
        for marker in ('[keep going] the runner stalled on TICKET-5', '[new job] build the poses (e1107-40)'):
            text = f'<cross-session-message from-name="work-bb">\n{marker}\n</cross-session-message>'
            v = self.receive('--tokens', '650000', text=text)
            self.assertEqual(v['action'], 'deliver', marker)
            self.assertIn(marker, v['text'])
        self.assertEqual(self.spawns(), [], 'no sub-session is started for it')

    def test_a_marker_does_not_pass_the_other_limits(self):
        self.assertEqual(self.receive('--tokens', '650000', text='an ordinary note')['action'], 'hold')
        self.assertEqual(self.receive('--usage', '80', text='[keep going] x')['action'], 'hold')
        self.snapshot([{'id': 'me-0001', 'parked': True}])
        self.assertEqual(self.receive('--tokens', '650000', text='[new job] y (e1101-01)')['action'], 'hold')

    def test_the_list_shows_sub_sessions_and_moved_threads(self):
        self.make_peer_a_child()
        self.run_hive('sent', '--to', 'work-bb', stdin='Thread moved: runner-lane design → work-aa\nDetails…')
        out = self.run_hive('peers')
        self.assertIn('sub-session of work-aa', out)
        self.assertIn('threads moved out of it: runner-lane design → work-aa', out)
        mine = self.run_hive('peers', self_id='peer-0002')
        self.assertIn('You are a sub-session of **work-aa**', mine)
        self.assertIn('A thread moved out of this session: runner-lane design → work-aa', mine)

    # --- events: decided, role, moved, note, and the fold ---

    def elsewhere(self):
        """A live session in another workspace."""
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        return self.register(p.pid, 'far-0003', 'other-cc', '/elsewhere')

    def since(self, *args, who='me-0001'):
        return self.run_hive('since', *args, self_id=who)

    def add_log(self, rec):
        os.makedirs(os.path.join(self.home, '.claude', 'session-hive'), exist_ok=True)
        with open(os.path.join(self.home, '.claude', 'session-hive', 'log.ndjson'), 'a') as f:
            f.write(json.dumps(rec) + '\n')

    def test_decide_prints_a_date_based_id_and_logs_the_decision(self):
        day = time.strftime('%m%d')
        first = self.run_hive('decide', '--words', 'yes to item 1', '--workspace', '/work/repo', '--area', 'runner', 'no fourth account').strip()
        second = self.run_hive('decide', '--words', 'yes to item 1', '--workspace', '/work/repo/', '--area', 'qa', 'ship it', self_id='peer-0002').strip()
        self.assertEqual((first, second), (f'e{day}-01', f'e{day}-02'))
        rec = self.log()[0]
        self.assertEqual({k: rec[k] for k in ('dir', 'id', 'from', 'workspace', 'area', 'text')},
                         {'dir': 'decided', 'id': f'e{day}-01', 'from': 'work-aa', 'workspace': '/work/repo',
                          'area': 'runner', 'text': 'no fourth account'})
        self.assertEqual(self.log()[1]['workspace'], '/work/repo', 'the path is normalised')
        self.assertIn(f'work-aa recorded decision [e{day}-01] runner (/work/repo): no fourth account', self.run_hive('log'))

    # A decision record quotes the user (HIRE time retro 2026-11-08: a live database fix was recorded as the
    # user's pick from "lets just do a big merge", and 11 merge words were recorded again as new decisions).

    def test_decide_without_the_users_words_or_a_box_answer_is_refused_and_writes_nothing(self):
        for extra in ((), ('--words', ''), ('--words', ' \n '), ('--box', ''), ('--box', '  '),
                      ('--words', '', '--box', 'Option A'), ('--restates', 'e0101-01', '--words', '')):
            p = self.run_hive('decide', *extra, '--workspace', '/work/repo', '--area', 'qa', 'ship it', ok=False, full=True)
            self.assertEqual(p.returncode, 2, extra)
            self.assertEqual(p.stdout, '', 'no id is printed, so there is nothing to cite')
            self.assertIn('nothing was written', p.stderr)
        bare = self.run_hive('decide', '--workspace', '/work/repo', '--area', 'qa', 'ship it', ok=False, full=True).stderr
        for way_on in ('--words', '--box', '--restates <id>'):
            self.assertIn(way_on, bare, 'the refusal names what to pass')
        self.assertFalse(os.path.exists(os.path.join(self.home, '.claude', 'session-hive', 'log.ndjson')))

    def test_decide_records_the_users_words_or_the_option_they_picked(self):
        day = time.strftime('%m%d')
        self.run_hive('decide', '--workspace', '/work/repo', '--area', 'qa', '--words', 'Yup lets\ndo the spend', 'spend approved')
        self.run_hive('decide', '--workspace', '/work/repo', '--area', 'qa', '--box', 'Option B: wait a day', 'wait a day',
                      self_id='peer-0002')
        said, picked = self.log()
        self.assertEqual((said['words'], 'box' in said), ('Yup lets do the spend', False))
        self.assertEqual((picked['box'], 'words' in picked), ('Option B: wait a day', False))
        log = self.run_hive('log')
        self.assertIn(f'[e{day}-01] qa (/work/repo): spend approved · said "Yup lets do the spend"', log)
        self.assertIn(f'[e{day}-02] qa (/work/repo): wait a day · picked "Option B: wait a day"', log)
        self.assertRegex(self.since(), rf'decided \[e{day}-02\] qa: wait a day · picked "Option B: wait a day" \(work-bb\)')

    def test_long_words_and_text_are_kept_whole_on_the_record_and_cut_only_in_the_fold(self):
        long_text = ' '.join(f'word{i}' for i in range(100))[:600]
        self.run_hive('decide', '--workspace', '/work/repo', '--area', 'qa', '--words', 'w' * 500, long_text, self_id='peer-0002')
        rec = self.log()[-1]
        self.assertEqual((len(rec['words']), rec['text']), (500, long_text))
        self.assertEqual(len(rec['text']), 600)
        self.assertFalse(rec['text'].endswith('…'))
        line = next(l for l in self.since().splitlines() if ' decided ' in l)
        self.assertLess(len(line), 300, 'the fold still shows a short line')

    def test_a_note_is_kept_whole(self):
        text = 'n' * 700
        self.run_hive('note', text)
        self.assertEqual(self.log()[-1]['text'], text)

    def test_past_the_cap_a_decision_is_refused_not_cut(self):
        p = self.run_hive('decide', '--workspace', '/work/repo', '--area', 'qa', '--words', 'item 1 ok', 'x' * 4001,
                          ok=False, full=True)
        self.assertEqual((p.returncode, p.stdout), (1, ''))
        self.assertIn('nothing was written', p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, '.claude', 'session-hive', 'log.ndjson')))

    def test_words_that_name_no_item_are_refused(self):
        for words in ('yes', 'ok do it', 'Yes to all of them', 'sounds good'):
            p = self.run_hive('decide', '--workspace', '/work/repo', '--area', 'qa', '--words', words, 'ship it',
                              ok=False, full=True)
            self.assertEqual((p.returncode, p.stdout), (2, ''), words)
            self.assertIn('names no item', p.stderr)
        self.run_hive('decide', '--workspace', '/work/repo', '--area', 'qa', '--words', '#2 yes', 'ship it')
        self.run_hive('decide', '--workspace', '/work/repo', '--area', 'qa', '--box', 'Yes', 'ship it')
        self.assertEqual(len(self.log()), 2)

    def test_agreeing_with_the_recommendation_names_no_item_unless_the_list_is_named(self):
        for words in ('go with recs', 'go with all your recommendations', 'Yep, go with the recommendation.',
                      'yes your rec is fine on both of those', 'Yes to all your recs', 'go with what you recommend',
                      "Let's go with your recommendations", "I\u2019ll go with your recs", 'we can go with your recs',
                      'do as you recommend'):
            p = self.run_hive('decide', '--workspace', '/work/repo', '--area', 'qa', '--words', words, 'ship it',
                              ok=False, full=True)
            self.assertEqual((p.returncode, p.stdout), (2, ''), words)
            self.assertIn('names no item', p.stderr)
            self.assertIn('answering', p.stderr, 'it says how to name the list')
        named = ('go with recs (answering desk-58 list items 1-5)',
                 'go with all your recommendations (answering the morning list)',
                 "go with recs on those. (answering desk-58's 10:03 report, item 22, Y118)", 'go with rec, option b on the tab',
                 'go with the right', 'go with my suggestion')
        for words in named:
            self.run_hive('decide', '--workspace', '/work/repo', '--area', 'qa', '--words', words, 'ship it')
        self.assertEqual([r['words'] for r in self.log()], list(named))

    def test_a_group_reply_about_forge_or_spend_records_with_a_warning(self):
        p = self.run_hive('decide', '--workspace', '/work/repo', '--area', 'forge', '--words', 'the rest are fine',
                          'send the Forge texts', full=True)
        self.assertIn('group reply', p.stderr)
        self.assertEqual(len(self.log()), 1)
        q = self.run_hive('decide', '--workspace', '/work/repo', '--area', 'qa', '--words', 'the rest are fine',
                          'rename the helper', full=True)
        self.assertEqual(q.stderr, '')

    def test_a_merge_word_in_the_ship_workspace_is_also_filed_where_the_ship_timer_reads(self):
        env = {'HIVE_MERGE_WORKSPACE': '/work/repo'}
        words = 'merge #999 ' + 'because it is the fix we talked about ' * 14
        words = words.strip()   # well past the old 200-character cut
        text = 'merge: #999 (' + 'Aaron, the long why ' * 30 + 'end)'
        self.assertGreater(len(text), 500)
        rec_id = self.run_hive('decide', '--workspace', '/work/repo', '--area', 'hire', '--words', words, text,
                               env_extra=env).strip()
        first, copy = self.log()
        self.assertEqual((first['area'], copy['area'], copy['filedFrom']), ('hire', 'merging', 'hire'))
        self.assertEqual((first['id'], copy['id'], copy['text'], copy['words']), (rec_id, rec_id, text, words))
        self.assertEqual(copy['workspace'], '/work/repo')
        # under merging already: one record; another area or workspace or a non-merge word: no copy
        self.run_hive('decide', '--workspace', '/work/repo', '--area', 'merging', '--words', 'merge #1 yes', 'merge: #1', env_extra=env)
        self.run_hive('decide', '--workspace', '/work/repo', '--area', 'hire', '--words', 'item 3 yes', 'use the new helper', env_extra=env)
        self.run_hive('decide', '--workspace', '/elsewhere', '--area', 'hire', '--words', 'merge #5 yes', 'merge: #5', env_extra=env)
        self.assertEqual([r['area'] for r in self.log()[2:]], ['merging', 'hire', 'hire'])
        # a restatement of the original also lands under merging
        self.run_hive('decide', '--restates', rec_id, '--workspace', '/work/repo', '--area', 'hire', '--words', 'condition met',
                      'merge: #999 (condition met)', env_extra=env)
        notes = [r for r in self.log() if r['dir'] == 'note']
        self.assertEqual([(r['area'], r['restates']) for r in notes], [('hire', rec_id), ('merging', rec_id)])
        # ...and so does one aimed at the copy's area
        self.run_hive('decide', '--restates', rec_id, '--workspace', '/work/repo', '--area', 'merging', '--words', 'met again',
                      'merge: #999 (condition met)', env_extra=env)
        self.assertEqual(self.log()[-1]['area'], 'merging')

    def test_a_standing_decision_is_written_to_standing_md_under_the_workspace(self):
        ws = os.path.join(self.home, 'proj')
        os.makedirs(ws)
        self.run_hive('decide', '--workspace', ws, '--area', 'qa', '--words', 'always run the unit tests first, item 4',
                      'tests run before a PR', '--standing')
        self.run_hive('decide', '--workspace', ws, '--area', 'qa', '--words', 'item 5 yes', 'not a standing one')
        self.run_hive('decide', '--workspace', ws, '--area', 'ops', '--box', 'Never on Fridays', 'no deploys on Fridays', '--standing',
                      self_id='peer-0002')
        self.assertTrue(self.log()[0]['standing'])
        with open(os.path.join(ws, 'docs', 'pass-off', 'sessions', 'standing.md')) as f:
            body = f.read()
        self.assertTrue(body.startswith('# Standing decisions\n>'))
        lines = [l for l in body.splitlines() if l.startswith('- ')]
        self.assertEqual(len(lines), 2)
        self.assertIn('no deploys on Fridays', lines[0])
        self.assertNotIn('Never on Fridays', body, 'the words stay in the log')
        self.assertIn('log --id', body)
        self.assertIn('tests run before a PR', lines[1])
        self.assertNotIn('not a standing one', body)
        ids = [x['id'] for x in self.log() if x.get('standing')]
        self.run_hive('standing-line', ids[0], '--workspace', ws, '--line', 'test first')
        with open(os.path.join(ws, 'docs', 'pass-off', 'sessions', 'standing.md')) as f:
            self.assertIn(f'- test first [{ids[0]}]', f.read())
        self.run_hive('standing-line', ids[1], '--workspace', ws, '--covered-by', ids[0])
        with open(os.path.join(ws, 'docs', 'pass-off', 'sessions', 'standing.md')) as f:
            self.assertNotIn(ids[1], f.read(), 'a wider standing decision says it')

    def test_a_record_made_before_words_were_kept_still_reads(self):
        self.add_log({'at': time.time(), 'dir': 'decided', 'id': 'e-old', 'from': 'work-bb', 'fromId': 'peer-0002',
                      'workspace': '/work/repo', 'area': 'qa', 'text': 'an old decision'})
        self.assertRegex(self.since(), r'(?m)decided \[e-old\] qa: an old decision \(work-bb\)$')
        self.assertRegex(self.run_hive('log'), r'(?m)\[e-old\] qa \(/work/repo\): an old decision$')

    def test_restates_writes_a_note_beside_the_decision_not_a_new_one(self):
        day = time.strftime('%m%d')
        first = self.run_hive('decide', '--words', 'merge 12 once the login check passes', '--workspace', '/work/repo',
                              '--area', 'merging', 'merge: #12 (after the login check)', self_id='peer-0002').strip()
        far = self.elsewhere()   # a session elsewhere noting it: the note counts for the decision's workspace
        p = self.run_hive('decide', '--restates', first, '--workspace', '/work/repo/', '--area', 'Merging',
                          'merge: #12 (condition met)', self_id=far['sessionId'], full=True)
        self.assertEqual(p.stdout.strip(), first, 'the id to cite is still the one decision')
        self.assertIn('no new decision', p.stderr)
        note = self.log()[-1]
        self.assertEqual({k: note.get(k) for k in ('dir', 'id', 'restates', 'workspace', 'area', 'text', 'from')},
                         {'dir': 'note', 'id': None, 'restates': first, 'workspace': '/work/repo', 'area': 'merging',
                          'text': f'restates {first}: merge: #12 (condition met)', 'from': 'other-cc'})
        self.assertEqual([r['id'] for r in self.log() if r['dir'] == 'decided'], [first])
        self.assertRegex(self.since(), rf'note restates {first}: merge: #12 \(condition met\) \(other-cc\)')
        # the next decision of the day takes the next number: the note used none
        self.assertEqual(self.run_hive('decide', '--words', 'yes to item 1', '--workspace', '/work/repo', '--area', 'qa', 'next').strip(),
                         f'e{day}-02')

    def test_restates_keeps_a_repeated_word_when_one_is_given(self):
        first = self.run_hive('decide', '--words', 'yes to item 1', '--workspace', '/work/repo', '--area', 'qa', 'ship it').strip()
        self.run_hive('decide', '--restates', f'[{first}]', '--words', 'yes, still ship it', '--workspace', '/work/repo',
                      '--area', 'qa', 'ship it (said again)')
        self.assertEqual((self.log()[-1]['dir'], self.log()[-1]['words']), ('note', 'yes, still ship it'))
        shown = f'restates {first}: ship it (said again) · said "yes, still ship it"'
        self.assertIn(f'work-aa noted: {shown}', self.run_hive('log'))
        self.assertIn(f'note {shown} (work-aa)', self.since(who='peer-0002'))

    def test_restates_refuses_an_id_the_log_does_not_hold_or_another_areas_decision(self):
        first = self.run_hive('decide', '--words', 'yes to item 1', '--workspace', '/work/repo', '--area', 'qa', 'ship it').strip()
        for args, why in ((('--restates', 'e0101-99', '--workspace', '/work/repo', '--area', 'qa'), 'no decision e0101-99'),
                          # an empty id never falls through to a new decision, words or not
                          (('--restates', '', '--words', 'yes to item 1', '--workspace', '/work/repo', '--area', 'qa'), 'is empty'),
                          (('--restates', ' [] ', '--workspace', '/work/repo', '--area', 'qa'), 'is empty'),
                          (('--restates', first, '--workspace', '/work/repo', '--area', 'runner'), 'is a decision for qa'),
                          (('--restates', first, '--workspace', '/elsewhere', '--area', 'qa'), 'is a decision for qa')):
            p = self.run_hive('decide', *args, 'again', ok=False, full=True)
            self.assertNotEqual(p.returncode, 0)
            self.assertEqual(p.stdout, '')
            self.assertIn(why, p.stderr)
        self.assertEqual(len(self.log()), 1, 'nothing was written')

    def test_the_house_rules_tell_a_session_to_quote_the_user(self):
        out = self.run_hive('peers')
        for part in ('--words "<their words that name it>"', '--box "<option>"', '`--restates <id>`',
                     "A reply that doesn't name the item is no decision"):
            self.assertIn(part, out)

    def test_decide_keeps_the_text_to_one_line(self):
        self.run_hive('decide', '--words', 'yes to item 1', '--workspace', '/work/repo', '--area', 'qa', 'first line\nsecond line')
        self.assertEqual(self.log()[-1]['text'], 'first line second line')

    def test_role_and_who_name_the_latest_holder(self):
        self.run_hive('role', '--workspace', '/work/repo', '--area', 'runner', '--role', 'builder', self_id='peer-0002')
        self.assertEqual(self.run_hive('who', '--workspace', '/work/repo', '--area', 'runner', '--role', 'builder').strip(), 'work-bb (live)')
        self.run_hive('role', '--workspace', '/work/repo', '--area', 'runner', '--role', 'builder')
        self.assertEqual(self.run_hive('who', '--workspace', '/work/repo', '--area', 'Runner', '--role', 'builder').strip(), 'work-aa (live)')
        self.assertEqual(self.run_hive('who', '--workspace', '/work/repo', '--area', 'qa', '--role', 'builder', ok=False), '')
        self.assertEqual(self.run_hive('who', '--workspace', '/elsewhere', '--area', 'runner', '--role', 'builder', ok=False), '')
        self.assertIn('work-aa holds role builder for runner (/work/repo)', self.run_hive('log'))

    def test_taking_a_role_a_live_session_holds_warns_but_records(self):
        role = ('role', '--workspace', '/work/repo', '--area', 'runner', '--role', 'builder')
        self.run_hive(*role, self_id='peer-0002')
        p = self.run_hive(*role, full=True)
        self.assertIn('work-bb holds builder for runner and is still live', p.stderr)
        self.assertEqual(self.log()[-1]['from'], 'work-aa', 'the role is still recorded')
        self.assertEqual(self.run_hive(*role, full=True).stderr, '', 're-taking your own role is silent')

    def test_a_gone_holder_reads_gone_and_taking_its_role_is_silent(self):
        role = ('role', '--workspace', '/work/repo', '--area', 'runner', '--role', 'builder')
        self.run_hive(*role, self_id='peer-0002')
        os.remove(os.path.join(self.sessions, f"{self.peer['pid']}.json"))   # the peer's process is gone
        self.assertEqual(self.run_hive('who', *role[1:]).strip(), 'work-bb (gone)')
        self.assertEqual(self.run_hive(*role, full=True).stderr, '')

    def test_the_fold_shows_other_sessions_events_one_line_each(self):
        day = time.strftime('%m%d')
        self.run_hive('decide', '--words', 'yes to item 1', '--workspace', '/work/repo', '--area', 'runner', 'no fourth account (work-10)', self_id='peer-0002')
        self.run_hive('role', '--workspace', '/work/repo', '--area', 'runner', '--role', 'builder', self_id='peer-0002')
        self.run_hive('decide', '--words', 'yes to item 1', '--workspace', '/work/repo', '--area', 'qa', 'my own decision')
        out = self.since()
        self.assertIn('Since you last looked', out)
        lines = [l for l in out.splitlines() if re.match(r'\d\d-\d\d \d\d:\d\d ', l)]
        self.assertEqual(len(lines), 2, out)
        self.assertRegex(lines[0], r'^\d\d-\d\d \d\d:\d\d role runner: work-bb is builder$')
        self.assertRegex(lines[1], rf'^\d\d-\d\d \d\d:\d\d decided \[e{day}-01\] runner: no fourth account \(work-10\) · said "yes to item 1" \(work-bb\)$')
        self.assertNotIn('my own decision', out, "a session's own events are not news to it")

    def test_the_cursor_moves_only_when_the_block_is_taken(self):
        self.run_hive('decide', '--words', 'yes to item 1', '--workspace', '/work/repo', '--area', 'qa', 'item one', self_id='peer-0002')
        self.assertIn('item one', self.since())
        self.assertIn('item one', self.since('--take'), 'a plain look does not move the cursor')
        self.assertEqual(self.since('--take'), '', 'nothing new: no block at all')
        self.run_hive('decide', '--words', 'yes to item 1', '--workspace', '/work/repo', '--area', 'qa', 'item two', self_id='peer-0002')
        out = self.since('--take')
        self.assertIn('item two', out)
        self.assertNotIn('item one', out)

    def test_the_cursor_is_per_session(self):
        far = self.elsewhere()
        self.run_hive('decide', '--words', 'yes to item 1', '--workspace', '/elsewhere', '--area', 'qa', 'far news', self_id='peer-0002')
        self.run_hive('decide', '--words', 'yes to item 1', '--workspace', '/work/repo', '--area', 'qa', 'near news', self_id='peer-0002')
        self.since('--take')
        self.assertEqual(self.since('--take'), '')
        self.assertIn('far news', self.since('--take', who=far['sessionId']), 'another session has its own cursor')

    def test_the_fold_is_capped_at_eight_lines_newest_first(self):
        for i in range(11):
            self.add_log({'at': time.time() - 100 + i, 'dir': 'decided', 'id': f'e-{i:02d}', 'from': 'work-bb',
                          'workspace': '/work/repo', 'area': 'qa', 'text': f'item {i:02d}'})
        out = self.since('--take')
        lines = [l for l in out.splitlines() if ' decided ' in l]
        self.assertEqual(len(lines), 8)
        self.assertIn('item 10', lines[0])
        self.assertIn('item 03', lines[-1])
        self.assertIn('3 more', out)

    def test_a_session_with_no_cursor_sees_only_the_past_48_hours(self):
        now = time.time()
        self.add_log({'at': now - 49 * 3600, 'dir': 'decided', 'id': 'e-old', 'from': 'work-bb',
                      'workspace': '/work/repo', 'area': 'qa', 'text': 'too old'})
        self.add_log({'at': now - 47 * 3600, 'dir': 'decided', 'id': 'e-new', 'from': 'work-bb',
                      'workspace': '/work/repo', 'area': 'qa', 'text': 'recent enough'})
        out = self.since()
        self.assertIn('recent enough', out)
        self.assertNotIn('too old', out)

    def test_the_fold_keeps_to_this_workspace_and_takes_events_aimed_at_it(self):
        far = self.elsewhere()
        # A session elsewhere deciding something about this workspace: it shows here.
        self.run_hive('decide', '--words', 'yes to item 1', '--workspace', '/work/repo', '--area', 'runner', 'cross-workspace yes', self_id='far-0003')
        # A session here deciding something about the other workspace: it shows there, not here.
        self.run_hive('decide', '--words', 'yes to item 1', '--workspace', '/elsewhere', '--area', 'qa', 'about elsewhere', self_id='peer-0002')
        mine = self.since()
        self.assertIn('cross-workspace yes', mine)
        self.assertNotIn('about elsewhere', mine)
        theirs = self.since(who=far['sessionId'])
        self.assertIn('about elsewhere', theirs)
        self.assertNotIn('cross-workspace yes', theirs)

    def test_a_thread_moved_note_is_logged_as_its_own_record_and_folded_once(self):
        self.run_hive('sent', '--to', 'work-cc', stdin='Thread moved: runner-lane design → work-bb\nDetails…', self_id='peer-0002')
        moved = [r for r in self.log() if r['dir'] == 'moved']
        self.assertEqual(len(moved), 1)
        self.assertEqual((moved[0]['from'], moved[0]['to'], moved[0]['thread'], moved[0]['holder']),
                         ('work-bb', 'work-cc', 'runner-lane design', 'work-bb'))
        self.assertEqual([r['dir'] for r in self.log()], ['out', 'moved'], 'the message is still logged as sent')
        out = self.since()
        self.assertEqual(sum(1 for l in out.splitlines() if 'runner-lane design' in l), 1, out)
        self.assertRegex(out, r'moved runner-lane design → work-bb \(work-bb to work-cc\)')
        self.assertIn('work-bb → work-cc  thread moved: runner-lane design → work-bb', self.run_hive('log'))

    def test_messages_spawns_and_claims_are_in_the_fold(self):
        self.run_hive('sent', '--to', 'work-cc', stdin='FYI: main fails the drift check', self_id='peer-0002')
        self.run_hive('sent', '--to', 'work-aa', stdin='A question for you', self_id='peer-0002')
        self.claim('/work/repo/docs/asks.md')
        self.claim('/work/repo/docs/asks.md', who='peer-0002')
        self.spawn('notes', who='peer-0002')
        out = self.since()
        self.assertRegex(out, r'message work-bb → work-cc: FYI: main fails the drift check')
        self.assertNotIn('A question for you', out, 'a message to this session reaches it anyway')
        self.assertRegex(out, r'edit work-bb is about to edit /work/repo/docs/asks.md \(held by work-aa\)')
        self.assertRegex(out, r'spawn work-bb started notes: errand: Dig into')

    def test_a_note_goes_to_the_log_and_the_fold(self):
        self.run_hive('note', 'main fails the drift check', self_id='peer-0002')
        self.assertRegex(self.since(), r'note main fails the drift check \(work-bb\)')
        self.assertIn('work-bb noted: main fails the drift check', self.run_hive('log'))

    def test_the_claim_refusal_says_the_attempt_is_in_the_holders_fold(self):
        self.claim('/work/repo/a.md')
        v = self.claim('/work/repo/a.md', who='peer-0002')
        self.assertIn("shows in work-aa's", v['message'])
        self.assertNotIn('Message work-aa first', v['message'])

    def test_the_house_rules_say_what_messages_are_for(self):
        out = self.run_hive('peers')
        self.assertIn('**Message** another session only with', out)
        self.assertIn('`decide --workspace', out)
        self.assertIn('no `decided` event', out)


    def test_an_event_appended_late_with_an_older_stamp_is_not_lost(self):
        self.since('--take')
        # Stamped an hour ago but written after this session last looked (a writer that paused).
        self.add_log({'at': time.time() - 3600, 'dir': 'note', 'from': 'work-bb', 'fromId': 'peer-0002',
                      'workspace': '/work/repo', 'text': 'late but real'})
        self.assertIn('late but real', self.since('--take'))
        self.assertEqual(self.since('--take'), '')

    def test_a_damaged_log_line_is_skipped_not_the_whole_log(self):
        day = time.strftime('%m%d')
        self.run_hive('decide', '--words', 'yes to item 1', '--workspace', '/work/repo', '--area', 'qa', 'before the damage', self_id='peer-0002')
        with open(os.path.join(self.home, '.claude', 'session-hive', 'log.ndjson'), 'a') as f:
            f.write('{"at": 1, "dir": "out", "fro\n')
        self.assertEqual(self.run_hive('decide', '--words', 'yes to item 1', '--workspace', '/work/repo', '--area', 'qa', 'after').strip(), f'e{day}-02')
        self.assertIn('before the damage', self.since())

    def test_fold_lines_stay_one_short_line(self):
        self.run_hive('role', '--workspace', '/work/repo', '--area', 'run\nner ' + 'x' * 50, '--role', 'build\ner',
                      self_id='peer-0002')
        rec = self.log()[-1]
        self.assertNotIn('\n', rec['area'] + rec['role'])
        lines = [l for l in self.since().splitlines() if ' role ' in l]
        self.assertEqual(len(lines), 1)
        self.assertLessEqual(len(lines[0]), 200)

    # --- the long-wait screen (Aaron, 11-19: after a wait, a small model passes on only what touches the work) ---

    def away_for(self, seconds, who='me-0001'):
        """Take the fold now, then backdate the cursor's stamp: the user last prompted `seconds` ago."""
        self.since('--take', who=who)
        path = os.path.join(self.home, '.claude', 'session-hive', 'cursors', who + '.json')
        with open(path) as f:
            cur = json.load(f)
        cur['at'] = time.time() - seconds
        with open(path, 'w') as f:
            json.dump(cur, f)

    def answer_check(self, relevant):
        with open(os.path.join(self.home, 'check-answer.json'), 'w') as f:
            f.write(relevant if isinstance(relevant, str) else json.dumps({'relevant': relevant}))

    def checks(self):
        try:
            with open(os.path.join(self.home, 'checks.ndjson')) as f:
                return [json.loads(l) for l in f]
        except OSError:
            return []

    def since_with_prompt(self, prompt, *args, who='me-0001', env_extra=None):
        return self.run_hive('since', '--take', *args, stdin=prompt, self_id=who, env_extra=env_extra)

    def decide_as_peer(self, text, workspace='/work/repo', area='qa', who='peer-0002'):
        return self.run_hive('decide', '--words', 'yes to item 1', '--workspace', workspace, '--area', area, text,
                             self_id=who).strip()

    def test_a_short_wait_keeps_the_plain_fold_and_runs_no_screen(self):
        self.away_for(39 * 60)
        self.decide_as_peer('item one')
        out = self.since_with_prompt('next')
        self.assertIn('Since you last looked', out)
        self.assertEqual(self.checks(), [])

    def test_after_a_long_wait_only_the_picked_events_reach_the_session_with_why(self):
        self.away_for(2 * 3600 + 10 * 60)
        self.decide_as_peer('runner lane uses three accounts', area='runner')
        self.run_hive('note', 'lunch menu updated', self_id='peer-0002')
        self.answer_check([{'ref': 'e2', 'why': 'changes the runner plan this session is writing'}])
        out = self.since_with_prompt('ok, carry on with the runner plan')
        self.assertIn("The user's last message here was 2 h 10 min ago.", out)
        self.assertIn('other sessions logged 2 events', out)
        self.assertRegex(out, r'decided \[e\d{4}-01\] runner: runner lane uses three accounts .* — changes the runner plan')
        self.assertNotIn('lunch menu', out)
        self.assertIn('say so in one line first', out)
        check = self.checks()[0]
        self.assertIn('ok, carry on with the runner plan', check['stdin'], "the screen reads the user's new message")
        self.assertRegex(check['stdin'], r'e1\. .*lunch menu updated')
        self.assertIn('--no-session-persistence', check['argv'])
        self.assertEqual(check['argv'][check['argv'].index('--model') + 1], 'sonnet')
        self.assertEqual(check['argv'][check['argv'].index('--effort') + 1], 'medium')
        self.assertIsNone(check['entry'], 'the screen runs headless, so the hive leaves it out')
        self.assertEqual(self.since_with_prompt('next'), '', 'the cursor moved: nothing new, no block')

    def test_after_a_long_wait_with_nothing_relevant_one_line_says_so(self):
        self.away_for(3600)
        self.run_hive('note', 'lunch menu updated', self_id='peer-0002')
        self.answer_check([])
        out = self.since_with_prompt('next')
        self.assertEqual(out.strip().count('\n'), 0, out)
        self.assertIn('1 h ago', out)
        self.assertIn("logged 1 event; a check (sonnet) found none that touch this session's work", out)

    def test_the_screen_passes_on_at_most_eight_picks(self):
        self.away_for(3600)
        for i in range(10):
            self.run_hive('note', f'note {i:02d}', self_id='peer-0002')
        self.answer_check([{'ref': f'e{i}', 'why': 'x'} for i in range(1, 11)])
        out = self.since_with_prompt('next')
        self.assertEqual(sum(1 for l in out.splitlines() if ' note note ' in l), 8, out)

    def test_a_pick_the_screen_made_up_is_ignored(self):
        self.away_for(3600)
        self.run_hive('note', 'lunch menu updated', self_id='peer-0002')
        self.answer_check([{'ref': 'e9', 'why': 'no such event'}])
        self.assertIn('found none', self.since_with_prompt('next'))

    def test_the_screen_reads_decisions_and_handoffs_from_other_workspaces_too(self):
        far = self.elsewhere()
        self.away_for(3600)
        self.decide_as_peer('drop the cropper', workspace='/elsewhere', who='far-0003')
        self.run_hive('note', 'a far note', self_id='far-0003')
        self.answer_check([{'ref': 'e1', 'why': 'touches this work'}])
        out = self.since_with_prompt('next')
        self.assertIn('drop the cropper', out)
        stdin = self.checks()[0]['stdin']
        self.assertIn('drop the cropper', stdin)
        self.assertNotIn('a far note', stdin, "another workspace's notes stay out")
        self.assertIsNotNone(far)

    def test_a_failed_or_slow_screen_falls_back_to_the_plain_fold_with_the_gap(self):
        self.away_for(3600)
        self.decide_as_peer('item one')
        out = self.since_with_prompt('next')   # no answer file: the screen exits 1
        self.assertIn('1 h ago', out)
        self.assertIn('could not run', out)
        self.assertIn('item one', out)
        self.away_for(3600)
        self.decide_as_peer('item two')
        self.answer_check('sleep')
        out = self.since_with_prompt('next', env_extra={'HIVE_CHECK_SECONDS': '1'})
        self.assertIn('could not run', out)
        self.assertIn('item two', out)

    def test_after_a_long_wait_with_no_news_one_line_gives_the_gap_and_no_screen_runs(self):
        self.away_for(45 * 60)
        self.assertEqual(self.since_with_prompt('next').strip(),
                         "[session hive] The user's last message here was 45 min ago. Nothing happened in the hive since.")
        self.assertEqual(self.checks(), [])

    def test_a_first_look_has_no_gap_so_no_screen(self):
        self.decide_as_peer('item one')
        out = self.since_with_prompt('next')
        self.assertIn('Since you last looked', out)
        self.assertEqual(self.checks(), [])

    def test_a_file_this_session_worked_with_that_changed_since_its_last_reply_is_screened(self):
        mine = os.path.join(self.home, 'plan.md')
        other = os.path.join(self.home, 'untouched.md')
        for p in (mine, other):
            with open(p, 'w') as f:
                f.write('v1\n')
        ended = time.time() - 600
        stamp = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(ended)) + 'Z'
        self.transcript('me-0001', '/work/repo', [
            {'type': 'user', 'message': {'content': 'write the runner plan'}},
            {'type': 'assistant', 'timestamp': stamp, 'message': {'content': [
                {'type': 'text', 'text': 'Plan written.'},
                {'type': 'tool_use', 'name': 'Edit', 'input': {'file_path': mine}},
                {'type': 'tool_use', 'name': 'Read', 'input': {'file_path': other}}]}}])
        os.utime(other, (ended - 60, ended - 60))   # last changed before the reply ended: not news
        self.away_for(3600)
        self.answer_check([{'ref': 'f1', 'why': 'its own plan was edited by someone else'}])
        out = self.since_with_prompt('next')
        self.assertIn(f'{mine} changed on disk at', out)
        self.assertIn('— its own plan was edited', out)
        stdin = self.checks()[0]['stdin']
        self.assertIn('write the runner plan', stdin)
        self.assertIn('Plan written.', stdin)
        self.assertNotIn(f'{other} changed', stdin)

    def test_a_sub_sessions_debrief_is_an_allowed_message(self):
        self.assertIn("a sub-session's one-line debrief or paused note, to the session its first message names", self.run_hive('peers'))

    # --- where a debrief goes ---

    DESK = ('--workspace', '/work/repo', '--area', 'hire', '--role', 'desk')

    def kid(self, route=None, parent_id='me-0001', parent='work-aa'):
        """A live sub-session, kid-cc, as `spawn` records it."""
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'kid-0004', 'kid-cc', '/work/repo')
        os.makedirs(os.path.join(self.home, '.claude', 'session-hive'), exist_ok=True)
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
            json.dump([{'name': 'kid-cc', 'parent': parent, 'parentId': parent_id, 'at': time.time(),
                        'route': route}], f)

    def debrief(self, ok=True):
        return self.run_hive('debrief', self_id='kid-0004', ok=ok, full=not ok)

    def test_a_role_holders_sub_session_is_told_to_debrief_whoever_holds_the_role(self):
        self.run_hive('role', *self.DESK)
        self.spawn('notice drafts')
        header = self.spawns()[0]['argv'][4].split('## Brief')[0]
        self.assertIn('to whoever holds the desk role for hire when you finish, not a fixed session', header)
        self.assertIn('debrief` names them', header)
        self.assertIn('who --workspace /work/repo --area hire --role desk', header)
        self.assertIn('falls back to work-aa, who holds it now', header)
        self.assertNotIn('SendMessage to work-aa', header)
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json')) as f:
            self.assertEqual(json.load(f)[0]['route'], {'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'})

    def test_a_session_holding_no_role_is_debriefed_by_name(self):
        self.run_hive('role', *self.DESK, self_id='peer-0002')   # the role is someone else's
        self.spawn('notice drafts')
        header = self.spawns()[0]['argv'][4].split('## Brief')[0]
        self.assertIn('send a one-line debrief with SendMessage to work-aa (once it has finished, ', header)
        self.assertNotIn('whoever holds', header)

    def test_a_role_handed_on_is_no_longer_the_old_holders_route(self):
        self.run_hive('role', *self.DESK)
        self.run_hive('role', *self.DESK, self_id='peer-0002')
        self.spawn('late')
        self.assertNotIn('whoever holds', self.spawns()[0]['argv'][4])

    def test_the_debrief_is_asked_for_as_one_line_with_questions_word_for_word(self):
        self.spawn('notice drafts')
        header = self.spawns()[0]['argv'][4].split('## Brief')[0]
        self.assertIn('one-line debrief', header)
        self.assertIn('First line `Debrief from sub-session notice-drafts: …`, and nothing after it', header)
        self.assertIn('any question for the user word for word', header)
        self.assertIn("Details go in the area's files, not the message", header)
        self.assertNotIn('short debrief', header)

    def test_debrief_names_the_current_role_holder_after_a_handoff(self):
        route = {'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'}
        self.run_hive('role', *self.DESK)
        self.kid(route)
        self.assertEqual(self.debrief().strip(), 'work-aa  (holds desk for hire)')
        self.run_hive('role', *self.DESK, self_id='peer-0002')   # the Desk hands off
        self.assertEqual(self.debrief().strip(), 'work-bb  (holds desk for hire)')

    # --- a session that finishes while a sit-down it started still runs (e1230-71) ---

    def line_of(self, *kinds, top_route=None):
        """work-aa started kid-cc (live), which started a live sub-session of each kind: deep-0, deep-1, …"""
        self.kid(top_route)
        path = os.path.join(self.home, '.claude', 'session-hive', 'children.json')
        with open(path) as f:
            kids = json.load(f)
        for i, kind in enumerate(kinds):
            p = subprocess.Popen(['sleep', '60'])
            self.addCleanup(lambda p=p: (p.kill(), p.wait()))
            self.register(p.pid, f'deep-000{i}', f'deep-{i}', '/work/repo')
            kids.append({'name': f'deep-{i}', 'parent': 'kid-cc', 'parentId': 'kid-0004', 'sessionId': f'deep-000{i}',
                         'at': time.time(), 'route': None, 'kind': kind})
        with open(path, 'w') as f:
            json.dump(kids, f)

    def says(self, text, who='kid-0004', to='work-aa'):
        return json.loads(self.run_hive('check', '--to', to, stdin=text, self_id=who))

    def test_a_live_sit_down_is_asked_about_once_named_it_holds_nothing(self):
        self.line_of('sit-down')
        v = self.says('Debrief from sub-session kid-cc: done, deep-0 goes on')
        self.assertEqual(v['action'], 'refuse', 'its name in passing is no answer')
        self.assertIn('Does your own task still need what it will bring?', v['message'])
        self.assertIn('Paused from sub-session kid-cc: waiting on', v['message'])
        self.assertIn('(still running: deep-0)', v['message'])
        text = 'Debrief from sub-session kid-cc: done; deep-0 asks the user about Zoom (still running: deep-0)'
        self.assertEqual(self.says(text)['action'], 'allow')
        self.run_hive('sent', '--to', 'work-aa', stdin=text, self_id='kid-0004')
        self.assertIn('Closed kid-cc', self.run_hive('close', '--name', 'kid-cc'))

    def test_a_live_errand_holds_whatever_the_debrief_says(self):
        self.line_of('sit-down', 'errand', None)
        v = self.says('Debrief from sub-session kid-cc: done (still running: deep-0, deep-1, deep-2)')
        self.assertEqual(v['action'], 'refuse')
        self.assertIn('2 sub-sessions you started are still live: deep-1, deep-2 (e1217-34)', v['message'])

    def test_every_live_sit_down_must_be_named(self):
        self.line_of('sit-down', 'sit-down')
        v = self.says('Debrief from sub-session kid-cc: done (still running: deep-0)')
        self.assertIn('1 sit-down you started is still live: deep-1', v['message'])
        self.assertEqual(self.says('Debrief from sub-session kid-cc: done (still running: deep-0, deep-1)')['action'], 'allow')

    def test_a_finished_sit_down_is_closed_not_left_behind(self):
        self.line_of('sit-down')
        self.run_hive('done', self_id='deep-0000')
        v = self.says('Debrief from sub-session kid-cc: done (still running: deep-0)')
        self.assertIn('close it (`close --name <name>`)', v['message'])

    def test_done_and_a_debrief_note_take_the_same_answer(self):
        self.line_of('sit-down')
        p = self.run_hive('done', self_id='kid-0004', ok=False, full=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn('Not marked yet: 1 sit-down', p.stderr)
        self.assertIn('ready to close', self.run_hive('done', '--still-running', 'deep-0', self_id='kid-0004'))
        self.run_hive('work', '--what', 'an edit', self_id='kid-0004')
        self.assertEqual(self.run_hive('note', 'Debrief from sub-session kid-cc: done', self_id='kid-0004', ok=False, full=True).returncode, 1)
        self.run_hive('note', 'Debrief from sub-session kid-cc: done (still running: deep-0)', self_id='kid-0004')
        self.assertIn('Closed kid-cc', self.run_hive('close', '--name', 'kid-cc'))

    def test_a_sit_down_started_after_the_debrief_holds_the_close(self):
        self.line_of('sit-down')
        self.add_log({'at': time.time() - 60, 'dir': 'done', 'from': 'kid-cc', 'fromId': 'kid-0004',
                      'workspace': '/work/repo', 'how': 'final debrief'})
        self.assertIn('still has its sub-session deep-0 live', self.run_hive('close', '--name', 'kid-cc', ok=False, full=True).stderr)

    def test_a_debrief_skips_a_finished_parent_and_the_one_that_gets_it_may_close(self):
        self.line_of('sit-down')
        self.assertEqual(self.run_hive('debrief', self_id='deep-0000').strip(), 'kid-cc  (your parent)')
        self.assertIn('is not a sub-session of work-aa', self.run_hive('close', '--name', 'deep-0', ok=False, full=True).stderr)
        self.run_hive('done', '--still-running', 'deep-0', self_id='kid-0004')
        self.assertEqual(self.run_hive('debrief', self_id='deep-0000').strip(),
                         'work-aa  (it started kid-cc; up the chain: kid-cc, your parent, has finished)')
        for text in ('Debrief from sub-session deep-0: done', 'Paused from sub-session deep-0: waiting on Jake'):
            v = json.loads(self.run_hive('addressed', '--to', 'kid-cc', stdin=text, self_id='deep-0000'))
            self.assertEqual((v['action'], v['holder']), ('refuse', 'work-aa'))
        v = json.loads(self.run_hive('addressed', '--to', 'kid-cc', stdin='Which page?', self_id='deep-0000'))
        self.assertEqual(v['action'], 'keep', 'a question goes as addressed')
        self.run_hive('done', self_id='deep-0000')
        self.assertIn('is not a sub-session of work-bb', self.run_hive('close', '--name', 'deep-0', self_id='peer-0002',
                                                                       ok=False, full=True).stderr)
        self.assertIn('Closed deep-0 (the session its debrief goes to', self.run_hive('close', '--name', 'deep-0'))

    def test_a_parent_back_at_work_gets_the_debrief_again(self):
        self.line_of('sit-down')
        self.run_hive('done', '--still-running', 'deep-0', self_id='kid-0004')
        self.run_hive('work', '--what', 'an edit', self_id='kid-0004')
        self.assertEqual(self.run_hive('debrief', self_id='deep-0000').strip(), 'kid-cc  (your parent)')

    def test_up_a_finished_chain_the_desks_holder_now_gets_it_and_closes(self):
        self.run_hive('role', *self.DESK)
        self.line_of('sit-down', top_route={'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'})
        self.run_hive('done', '--still-running', 'deep-0', self_id='kid-0004')
        self.run_hive('role', *self.DESK, self_id='peer-0002')
        self.assertIn('work-bb  (holds desk for hire', self.run_hive('debrief', self_id='deep-0000'))
        self.run_hive('done', self_id='deep-0000')
        self.assertIn('Closed deep-0', self.run_hive('close', '--name', 'deep-0', self_id='peer-0002'))

    def test_what_debrief_names_is_never_refused(self):
        """Two sessions that took a role from each other: neither sends the debrief back to the other."""
        self.line_of('sit-down')
        role = ('--workspace', '/work/repo', '--area', 'hire', '--role', 'builder')
        self.run_hive('role', *role)
        self.run_hive('role', *role, self_id='kid-0004')
        self.run_hive('done', '--still-running', 'deep-0', self_id='kid-0004')
        text = 'Debrief from sub-session deep-0: done'
        self.assertTrue(self.run_hive('debrief', self_id='deep-0000').startswith('work-aa '))
        self.assertEqual(json.loads(self.run_hive('addressed', '--to', 'work-aa', stdin=text, self_id='deep-0000')), {'action': 'keep'})

    def test_a_finished_holder_of_a_role_is_skipped_a_desk_is_not(self):
        for role, to in (('builder', 'work-aa '), ('desk', 'kid-cc ')):
            route = {'workspace': '/work/repo', 'area': 'hire', 'role': role}
            self.line_of('sit-down')
            path = os.path.join(self.home, '.claude', 'session-hive', 'children.json')
            with open(path) as f:
                kids = json.load(f)
            kids[1]['route'] = route
            with open(path, 'w') as f:
                json.dump(kids, f)
            self.run_hive('role', '--workspace', '/work/repo', '--area', 'hire', '--role', role, self_id='kid-0004')
            self.add_log({'at': time.time(), 'dir': 'done', 'from': 'kid-cc', 'fromId': 'kid-0004', 'workspace': '/work/repo', 'how': 'final debrief'})
            self.assertTrue(self.run_hive('debrief', self_id='deep-0000').startswith(to), role)

    def test_a_session_that_handed_off_and_is_in_use_again_still_gets_it(self):
        self.line_of('sit-down')
        self.add_log({'at': time.time(), 'dir': 'done', 'from': 'kid-cc', 'fromId': 'kid-0004', 'workspace': '/work/repo',
                      'how': 'handed off to next'})
        self.assertEqual(self.run_hive('debrief', self_id='deep-0000').strip(), 'kid-cc  (your parent)')

    def test_who_got_the_debrief_may_close_though_the_parent_is_back_at_work(self):
        self.line_of('sit-down')
        self.run_hive('done', '--still-running', 'deep-0', self_id='kid-0004')
        self.run_hive('sent', '--to', 'work-aa', stdin='Debrief from sub-session deep-0: done', self_id='deep-0000')
        self.run_hive('work', '--what', 'an edit', self_id='kid-0004')
        self.assertIn('Closed deep-0', self.run_hive('close', '--name', 'deep-0'))

    def test_a_new_session_under_the_receivers_name_may_not_close(self):
        self.line_of('sit-down')
        self.add_log({'at': time.time(), 'dir': 'done', 'from': 'deep-0', 'fromId': 'deep-0000', 'workspace': '/work/repo',
                      'how': 'final debrief', 'to': 'work-bb', 'toId': 'gone-0009'})
        self.assertIn('is not a sub-session of work-bb', self.run_hive('close', '--name', 'deep-0', self_id='peer-0002',
                                                                       ok=False, full=True).stderr)

    def test_a_finished_sit_down_that_holds_a_desk_still_waits_to_be_closed(self):
        self.line_of('sit-down')
        self.run_hive('role', '--workspace', '/work/repo', '--area', 'phones', '--role', 'desk', self_id='deep-0000')
        self.add_log({'at': time.time(), 'dir': 'done', 'from': 'deep-0', 'fromId': 'deep-0000', 'workspace': '/work/repo', 'how': 'final debrief'})
        self.assertIn('close it (`close --name <name>`)',
                      self.says('Debrief from sub-session kid-cc: done (still running: deep-0)').get('message', ''))

    def test_a_parent_woken_under_a_new_id_and_name_is_found(self):
        self.line_of('sit-down')
        path = os.path.join(self.home, '.claude', 'session-hive', 'children.json')
        with open(path) as f:
            kids = json.load(f)
        kids[1].update(parent='old-name', parentId='was-0009')
        with open(path, 'w') as f:
            json.dump(kids, f)
        self.add_log({'at': time.time(), 'dir': 'woke', 'to': 'old-name', 'toId': 'was-0009', 'job': 'kid-0004'})
        self.assertTrue(self.run_hive('debrief', self_id='deep-0000').startswith('kid-cc  (your parent'))

    def test_a_live_errand_started_with_a_state_file_holds(self):
        self.line_of('errand')
        path = os.path.join(self.home, '.claude', 'session-hive', 'children.json')
        with open(path) as f:
            kids = json.load(f)
        kids[1].update(successor=False, state='/x/state.md', successorOf='kid-cc', successorOfId='kid-0004')
        with open(path, 'w') as f:
            json.dump(kids, f)
        self.assertIn('still live: deep-0', self.says('Debrief from sub-session kid-cc: done').get('message', ''))

    def test_with_nobody_left_an_areas_own_desk_is_not_the_workspaces(self):
        self.line_of('sit-down')
        path = os.path.join(self.home, '.claude', 'session-hive', 'children.json')
        with open(path) as f:
            kids = json.load(f)
        kids[0].update(parent='old-top', parentId='gone-0009')
        with open(path, 'w') as f:
            json.dump(kids, f)
        self.run_hive('done', '--still-running', 'deep-0', self_id='kid-0004')
        for ws, area in (('/work/repo', 'phones'), ('/work/repo/sub', 'sub')):
            self.run_hive('role', '--workspace', ws, '--area', area, '--role', 'desk', self_id='peer-0002')
        self.assertIn('kid-cc  (it has finished', self.run_hive('debrief', self_id='deep-0000'))

    def test_with_nobody_left_up_the_chain_the_workspaces_desk_gets_it_else_the_finished_parent(self):
        self.line_of('sit-down')
        path = os.path.join(self.home, '.claude', 'session-hive', 'children.json')
        with open(path) as f:
            kids = json.load(f)
        kids[0].update(parent='old-top', parentId='gone-0009')
        with open(path, 'w') as f:
            json.dump(kids, f)
        self.run_hive('done', '--still-running', 'deep-0', self_id='kid-0004')
        self.assertIn('kid-cc  (it has finished', self.run_hive('debrief', self_id='deep-0000'))
        self.run_hive('role', '--workspace', '/work/repo', '--area', 'repo', '--role', 'desk', self_id='peer-0002')
        self.assertIn('work-bb  (holds the desk role here', self.run_hive('debrief', self_id='deep-0000'))

    def test_debrief_uses_the_holders_name_now_after_a_rename(self):
        self.kid({'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'})
        self.run_hive('role', *self.DESK, self_id='peer-0002')
        self.register(os.getppid(), 'peer-0002', 'Desk', '/work/repo/.worktrees/x')
        self.assertEqual(self.debrief().strip(), 'Desk  (holds desk for hire)')
        self.assertEqual(self.run_hive('who', *self.DESK).strip(), 'Desk (live, took the role as work-bb)')

    def test_debrief_falls_back_to_the_parent_when_the_holder_is_gone_or_there_is_no_role(self):
        self.kid({'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'})
        self.assertEqual(self.debrief().strip(), 'work-aa  (your parent)', 'no one holds the role')
        self.add_log({'at': time.time(), 'dir': 'role', 'from': 'old-desk', 'fromId': 'gone-0009',
                      'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'})
        self.assertEqual(self.debrief().strip(), 'work-aa  (your parent; old-desk, the last desk for hire, is gone)')
        self.kid(None)
        self.assertEqual(self.debrief().strip(), 'work-aa  (your parent)', 'spawned by a session holding no role')

    def test_debrief_with_no_one_live_says_so_and_fails(self):
        self.kid({'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'}, parent_id='gone-0008', parent='old-parent')
        self.add_log({'at': time.time(), 'dir': 'role', 'from': 'old-desk', 'fromId': 'gone-0009',
                      'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'})
        p = self.debrief(ok=False)
        self.assertEqual(p.returncode, 1)
        self.assertEqual(p.stdout, '')
        self.assertIn('old-desk, the last desk for hire, is gone; old-parent, your parent, is gone', p.stderr)

    def chain(self, mid_route=None):
        """kid-cc (live), started by mid, which work-aa started; mid has closed."""
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'kid-0004', 'kid-cc', '/work/repo')
        os.makedirs(os.path.join(self.home, '.claude', 'session-hive'), exist_ok=True)
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
            json.dump([{'name': 'mid', 'parent': 'work-aa', 'parentId': 'me-0001', 'at': time.time() - 60,
                        'route': mid_route, 'bgId': 'mid00003', 'kind': 'errand'},
                       {'name': 'kid-cc', 'parent': 'mid', 'parentId': 'mid00003-0000', 'at': time.time(),
                        'route': None, 'kind': 'errand'}], f)

    def test_a_debrief_whose_parent_closed_goes_on_up_the_chain(self):
        """e1217-34: a sub-session's own sub-session debriefs it, or on up the chain once it closed."""
        self.chain()
        self.assertEqual(self.debrief().strip(), 'work-aa  (it started mid; up the chain: mid, your parent, is gone)')
        self.run_hive('role', *self.DESK, self_id='peer-0002')
        self.chain({'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'})
        self.assertEqual(self.debrief().strip(), 'work-bb  (holds desk for hire; up the chain: mid, your parent, is gone)',
                         "mid was the Desk's sub-session: the role's holder now")

    def test_a_debrief_with_the_whole_chain_gone_says_so(self):
        self.chain()
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json')) as f:
            kids = json.load(f)
        kids[0]['parentId'], kids[0]['parent'] = 'gone-0009', 'old-top'
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
            json.dump(kids, f)
        p = self.debrief(ok=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn('mid, your parent, is gone; old-top, it started mid, is gone', p.stderr)
        self.assertIn("Put it in the area's files", p.stderr)

    def test_debrief_from_a_session_that_is_not_a_sub_session_fails(self):
        p = self.run_hive('debrief', ok=False, full=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn('not a sub-session', p.stderr)

    def test_a_sub_sessions_list_names_the_role_lookup(self):
        self.kid({'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'})
        out = self.run_hive('peers', self_id='kid-0004')
        self.assertIn('You are a sub-session of **work-aa**', out)
        self.assertIn('one-line debrief your first message describes', out)
        self.assertIn('`debrief` names who gets it', out)


    def test_a_refused_edit_reaches_a_holder_in_another_workspace(self):
        far = self.elsewhere()
        self.claim('/shared/vault/note.md', who='far-0003')
        self.claim('/shared/vault/note.md')
        self.assertRegex(self.since(who=far['sessionId']), r'edit work-aa is about to edit /shared/vault/note.md \(held by other-cc\)')

    def test_a_handoff_with_a_long_thread_or_an_ascii_arrow_names_the_holder(self):
        self.run_hive('sent', '--to', 'work-cc', stdin='Thread moved: ' + 'y' * 200 + ' -> work-bb', self_id='peer-0002')
        rec = [r for r in self.log() if r['dir'] == 'moved'][-1]
        self.assertEqual(rec['holder'], 'work-bb')
        self.assertTrue(rec['thread'].startswith('yyy'))

    def test_a_handoff_sent_to_this_session_is_not_folded_again(self):
        self.run_hive('sent', '--to', 'work-aa', stdin='Thread moved: release notes → work-bb', self_id='peer-0002')
        self.assertEqual(self.since(), '')

    def test_events_are_not_written_by_an_unknown_session(self):
        home = tempfile.mkdtemp()   # no registered sessions, so the process-tree walk finds none
        p = subprocess.run([sys.executable, '-I', HIVE, 'note', 'who wrote this'], capture_output=True, text=True,
                           env=dict(os.environ, HOME=home), timeout=30)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('--self', p.stderr)
        self.assertFalse(os.path.exists(os.path.join(home, '.claude', 'session-hive', 'log.ndjson')))

    def test_the_rules_have_no_message_for_ideas_and_say_how_to_check_a_decision(self):
        out = self.run_hive('peers')
        self.assertNotIn('only pass an idea along', out)
        self.assertIn('log --hours 168', out)
        self.assertIn('ask once for it to be recorded', out)
        self.assertIn('another workspace only with a question, an answer or a handoff', out)


    def test_a_refused_edit_reaches_the_holder_by_session_id_after_a_rename(self):
        far = self.elsewhere()
        self.claim('/shared/vault/note.md', who='far-0003')
        self.register(far['pid'], 'far-0003', 'other-cc-renamed', '/elsewhere')   # same session, new name
        self.claim('/shared/vault/note.md')
        self.assertIn('/shared/vault/note.md', self.since(who='far-0003'))

    def test_an_unknown_self_writes_no_event(self):
        p = subprocess.run([sys.executable, '-I', HIVE, '--self', 'nobody-here', 'decide', '--words', 'yes to item 1', '--workspace', '/w', '--area', 'a', 'x'],
                           capture_output=True, text=True, env=dict(os.environ, HOME=self.home), timeout=30)
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.home, '.claude', 'session-hive', 'log.ndjson')))

    def test_an_over_long_area_or_role_is_refused_not_cut(self):
        out = self.run_hive('role', '--workspace', '/work/repo', '--area', 'a' * 61, '--role', 'builder', ok=False)
        self.assertEqual(out, '')
        self.assertFalse(os.path.exists(os.path.join(self.home, '.claude', 'session-hive', 'log.ndjson')))

    def test_the_holder_is_after_the_last_arrow_and_no_arrow_logs_no_handoff(self):
        self.run_hive('sent', '--to', 'work-cc', stdin='Thread moved: build -> deploy pipeline → work-bb', self_id='peer-0002')
        self.run_hive('sent', '--to', 'work-cc', stdin='Thread moved: the runner design', self_id='peer-0002')
        moved = [r for r in self.log() if r['dir'] == 'moved']
        self.assertEqual([(r['thread'], r['holder']) for r in moved], [('build -> deploy pipeline', 'work-bb')])

    def test_a_record_with_a_bad_time_does_not_silence_the_fold(self):
        self.add_log({'at': None, 'dir': 'note', 'from': 'x', 'fromId': 'x', 'workspace': '/work/repo', 'text': 'bad'})
        self.add_log({'at': 'soon', 'dir': 'note', 'from': 'x', 'fromId': 'x', 'workspace': '/work/repo', 'text': 'bad'})
        self.run_hive('note', 'good news', self_id='peer-0002')
        self.assertIn('good news', self.since('--take'))
        self.assertIn('good news', self.run_hive('log'))

    def test_a_windows_workspace_path_is_read_as_its_wsl_path(self):
        self.run_hive('decide', '--words', 'yes to item 1', '--workspace', 'C:\\HQ\\vault', '--area', 'qa', 'x')
        self.assertEqual(self.log()[-1]['workspace'], '/mnt/c/HQ/vault')

    # --- ready to close ---

    DEBRIEF = 'Debrief from sub-session work-aa: PR 712 merged, notes in docs/ship.md'

    @staticmethod
    def call(uid, name, **inp):
        return {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': uid, 'name': name, 'input': inp}]}}

    @staticmethod
    def result(uid, text):
        return {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': uid, 'content': text}]}}

    @staticmethod
    def notified(task_id, uid=None):
        use = f'<tool-use-id>{uid}</tool-use-id>\n' if uid else ''
        return {'type': 'user', 'message': {'content': f'<task-notification>\n<task-id>{task_id}</task-id>\n{use}<status>completed</status>'}}

    def mine(self, *records):
        self.transcript('me-0001', '/work/repo', list(records))

    def check(self, text=None):
        return json.loads(self.run_hive('check', '--to', 'desk-4', stdin=text or self.DEBRIEF))

    def marks(self):
        try:
            return [r for r in self.log() if r.get('dir') in ('done', 'paused', 'cleared')]
        except FileNotFoundError:
            return []

    BG_BASH = staticmethod(lambda: (Hive.call('u1', 'Bash', command='gh run watch 99', description='Watch CI', run_in_background=True),
                                    Hive.result('u1', 'Command running in background with ID: bk1. Output is being written to: /tmp/x')))

    def test_a_debrief_with_a_background_command_open_is_refused_naming_it(self):
        self.mine(*self.BG_BASH())
        v = self.check()
        self.assertEqual(v['action'], 'refuse')
        self.assertIn('Watch CI (task bk1)', v['message'])
        self.assertIn('TaskStop', v['message'])
        self.assertIn('Paused from sub-session work-aa: waiting on <what>', v['message'])
        self.assertEqual(self.log()[-1]['dir'], 'refused')
        self.assertIn('debrief refused', self.run_hive('log'))

    def test_a_debrief_passes_once_the_task_is_notified_or_stopped(self):
        self.mine(*self.BG_BASH(), self.notified('bk1', 'u1'))
        self.assertEqual(self.check()['action'], 'allow')
        self.mine(*self.BG_BASH(), self.call('u2', 'TaskStop', task_id='bk1'))
        self.assertEqual(self.check()['action'], 'allow')

    def test_a_notice_written_before_its_call_still_ends_the_task(self):
        self.mine(self.notified('bk1', 'u1'), *self.BG_BASH())
        self.assertEqual(self.check()['action'], 'allow')

    def test_an_open_monitor_or_agent_is_refused_too_and_a_foreground_command_is_not(self):
        self.mine(self.call('m1', 'Monitor', command='tail -f x', description='Watch the lock'),
                  self.result('m1', 'Monitor started (ID: mon1)'),
                  self.call('a1', 'Agent', description='Review the diff', prompt='x'),
                  self.result('a1', 'Async agent launched successfully. agentId: ag1'),
                  self.call('b1', 'Bash', command='ls'), self.result('b1', 'a b'))
        msg = self.check()['message']
        self.assertIn('Monitor: Watch the lock', msg)
        self.assertIn('Agent: Review the diff (task ag1)', msg)
        self.assertNotIn('ls', msg.split('\n', 1)[1].split('Wait')[0])
        self.mine(self.call('m1', 'Monitor', command='tail -f x', description='Watch the lock'),
                  self.result('m1', 'Monitor started (ID: mon1)'), self.notified('mon1'),
                  self.call('a1', 'Agent', description='Review the diff', prompt='x'),
                  self.result('a1', 'Async agent launched successfully. agentId: ag1'), self.notified('ag1'))
        self.assertEqual(self.check()['action'], 'allow')

    def test_a_monitor_named_by_its_task_id_ends_with_a_stop_or_a_notice_that_gives_only_that_id(self):
        # Claude Code words a Monitor's result "Monitor started (task <id>, expires in 30m ...)"; its expiry
        # notice and a TaskStop name only that id (12-10: panel-move-direct's debrief refused for a stopped watch).
        started = 'Monitor started (task bkmz8, expires in 30m unless the source ends first)'
        self.mine(self.call('m1', 'Monitor', command='./watch.sh', description='Watch the clicks'), self.result('m1', started))
        self.assertIn('Monitor: Watch the clicks (task bkmz8)', self.check()['message'])
        self.mine(self.call('m1', 'Monitor', command='./watch.sh', description='Watch the clicks'), self.result('m1', started),
                  self.call('s1', 'TaskStop', task_id='bkmz8'))
        self.assertEqual(self.check()['action'], 'allow')
        self.mine(self.call('m1', 'Monitor', command='./watch.sh', description='Watch the clicks'), self.result('m1', started),
                  self.notified('bkmz8'))
        self.assertEqual(self.check()['action'], 'allow')

    def test_only_a_final_debrief_is_checked(self):
        self.mine(*self.BG_BASH())
        for text in ('Question: merge 712 first?', '[keep going] Debrief from sub-session work-aa: 712 merged',
                     'Paused from sub-session work-aa: waiting on the kit lock'):
            self.assertEqual(self.check(text)['action'], 'allow', text)

    def test_a_sent_debrief_marks_ready_to_close_and_only_new_work_clears_it(self):
        self.mine()
        self.run_hive('sent', '--to', 'desk-4', stdin=self.DEBRIEF)
        self.assertEqual([m['dir'] for m in self.marks()], ['done'])
        # conversation: a prompt's fold, a message in, a question out
        self.run_hive('since', '--take', '--cwd', '/work/repo')
        self.receive()
        self.run_hive('sent', '--to', 'desk-4', stdin='Question: anything else?')
        self.assertEqual([m['dir'] for m in self.marks()], ['done'])
        self.run_hive('claim', '--path', '/work/repo/a.md')
        self.assertEqual([m['dir'] for m in self.marks()], ['done', 'cleared'])
        self.assertIn('/work/repo/a.md', self.marks()[-1]['by'])
        self.run_hive('claim', '--path', '/work/repo/b.md')   # nothing left to clear
        self.assertEqual(len(self.marks()), 2)
        self.assertIn('ready to close', self.run_hive('done'))
        self.run_hive('work', '--what', 'git commit')
        self.assertEqual([m['dir'] for m in self.marks()], ['done', 'cleared', 'done', 'cleared'])
        self.assertIn('went back to work (git commit)', self.run_hive('log'))

    def test_done_is_refused_while_a_task_is_open(self):
        self.mine(*self.BG_BASH())
        p = self.run_hive('done', ok=False, full=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn('Watch CI', p.stderr)
        self.assertIn('run `done` again', p.stderr)
        self.assertEqual(self.marks(), [])

    def test_an_undelivered_debrief_or_one_with_a_task_open_marks_nothing(self):
        self.mine()
        self.run_hive('sent', '--to', 'nobody', '--undelivered', stdin=self.DEBRIEF)
        self.mine(*self.BG_BASH())
        self.run_hive('sent', '--to', 'desk-4', stdin=self.DEBRIEF)   # the check before sending failed
        self.assertEqual(self.marks(), [])

    def test_the_paused_form_is_its_own_mark_and_says_what_it_waits_on(self):
        self.run_hive('sent', '--to', 'desk-4', stdin='Paused from sub-session work-aa: waiting on the user\'s merge word for 712')
        m = self.marks()[-1]
        self.assertEqual((m['dir'], m['what']), ('paused', "the user's merge word for 712"))
        self.run_hive('work', '--what', 'a background Monitor')
        self.assertEqual(self.marks()[-1]['was'], 'paused')

    def test_the_fold_leaves_marks_out(self):
        self.run_hive('done', self_id='peer-0002')
        self.run_hive('work', '--what', 'x', self_id='peer-0002')
        self.assertEqual(self.since(), '')

    def test_a_sub_session_is_told_the_check_the_paused_form_and_done(self):
        for kind in ('errand', 'sit-down'):
            self.run_hive('spawn', '--name', f'notice-{kind}', '--kind', kind, stdin='Draft the notices.',
                          env_extra={'HIVE_SPAWN': 'bg'})
        prompts = [s['argv'][-1] for s in self.spawns()]
        self.assertEqual(len(prompts), 2)
        for kind, prompt in zip(('errand', 'sit-down'), prompts):
            self.assertIn('refused while a background task you started is still open', prompt)
            self.assertIn(f'`Paused from sub-session notice-{kind}: waiting on <what>`', prompt)
            self.assertRegex(prompt, r'hive\.py done`')

    # --- results of approved work, self-handoff, closing (retro e1119-29) ---

    def test_the_house_rules_say_results_of_approved_work_are_sent_and_how_long_sessions_hand_off(self):
        rules = self.run_hive('peers')
        self.assertIn('a result of work the user approved that it needs', rules)
        self.assertIn('yours to send without asking; tell the user in one line', rules)
        self.assertIn('Asking a session to decide something new, or to change files outside approved work, goes to the user first', rules)
        self.assertIn('Nothing goes to Slack, email', rules)
        self.assertIn('**Long sessions hand off on their own:** from 150k tokens', rules)
        self.assertIn('past 250k, finish the thread in hand and start nothing new; at 350k, hand off whatever is left', rules)
        self.assertIn('close (new work starts fresh); an errand', rules)
        self.assertIn('`spawn --successor --state <file> --name <name>`', rules)
        self.assertIn('Never ask whether it is time', rules)
        self.assertIn('`close --name <name>`', rules)
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'SKILL.md')) as f:      # the state file's parts, in full there
            skill = f.read()
        for part in ('`## How we work` block quoting each method rule', 'skills in use'):
            self.assertIn(part, skill)
        self.assertNotIn('{handoff}', rules)
        self.assertNotIn('{boundary}', rules)
        self.assertNotIn('{ceiling}', rules)
        self.assertNotIn('mid-landing', rules)

    def test_a_successor_is_refused_until_its_state_file_is_written(self):
        r = self.spawn('next', '--successor', 'no-state')
        self.assertIn('starts from a state file', r['reason'])
        self.assertIn('word for word, exceptions included', r['reason'])    # e1122-58
        self.assertIn('no state file at', self.spawn('next', '--successor', '--state', '/nowhere/state.md')['reason'])
        bare = self.state('# State\nWhere things stand.\n', name='bare.md')
        self.assertIn('has no `## How we work` block', self.spawn('next', '--successor', '--state', bare)['reason'])
        no_skills = self.state('# State\nWhere.\n\n## How we work\n- Plain.\n', name='noskills.md')
        self.assertIn('has no `skills in use: …` line', self.spawn('next', '--successor', '--state', no_skills)['reason'])
        empty = self.state('# State\n\n## How we work\n- Plain.\nskills in use:\n', name='emptyskills.md')
        self.assertIn('has no `skills in use: …` line', self.spawn('next', '--successor', '--state', empty)['reason'])
        old = self.state(name='old.md')
        os.utime(old, (time.time() - 7200, time.time() - 7200))
        self.assertIn('last written 120 minutes ago', self.spawn('next', '--successor', '--state', old)['reason'])
        self.assertEqual(self.spawns(), [], 'nothing started')

    # --- HIRE's desk hand-off check (e1124-22, D375 Left (b)) ---

    def hire_desk_check(self, body):
        """A stand-in for ~/hire/docs/pass-off/desk.py under the test HOME: `body` runs with `state` read from the
        file its handoff-check is given; each call's argv is recorded."""
        self.hire = os.path.join(self.home, 'hire')
        os.makedirs(os.path.join(self.hire, 'docs', 'pass-off'), exist_ok=True)
        self.check_calls = os.path.join(self.home, 'handoff-calls.ndjson')
        with open(os.path.join(self.hire, 'docs', 'pass-off', 'desk.py'), 'w') as f:
            f.write('import json, sys\n'
                    f'open({self.check_calls!r}, "a").write(json.dumps(sys.argv[1:]) + "\\n")\n'
                    'state = open(sys.argv[2]).read()\n' + body)
        return ('--workspace', self.hire, '--area', 'hire', '--role', 'desk')

    def check_calls_made(self):
        try:
            with open(self.check_calls) as f:
                return [json.loads(l) for l in f]
        except OSError:
            return []

    REFUSING_CHECK = ('if "DROPPED" in state:\n'
                      '    print("# Hand-off check: desk-1 -> desk-2\\n- open: aaron-send-mason.md\\nrefused")\n'
                      '    sys.exit(1)\n'
                      'print("passes")\n')

    def test_a_hire_desks_successor_starts_only_when_its_hand_off_check_passes(self):
        role = self.hire_desk_check(self.REFUSING_CHECK)
        self.run_hive('role', *role)
        bad = self.state('# State\nDROPPED an ask.\n\n## How we work\n- Plain.\n\nskills in use: none\n', name='bad.md')
        r, p = self.spawn('desk-next', '--successor', '--state', bad, full=True)
        self.assertEqual(r['action'], 'refused')
        self.assertEqual(p.returncode, 1)
        self.assertIn("hand-off check refused the state file", r['reason'])
        self.assertIn('- open: aaron-send-mason.md', r['reason'], 'its reasons, printed')
        self.assertIn(f'docs/pass-off/desk.py handoff-check {bad}', r['reason'], 'the command to run again')
        self.assertEqual(self.spawns(), [], 'nothing started')
        good = self.state(name='good.md')
        r = self.spawn('desk-next', '--successor', '--state', good)
        self.assertEqual(r['action'], 'started')
        self.assertEqual(r['handoffCheck'], 'passes', 'what a passing check said is passed on')
        self.assertEqual(len(self.spawns()), 1)
        self.assertEqual(self.check_calls_made(), [['handoff-check', bad], ['handoff-check', good]])

    def test_a_hire_desks_hand_off_check_that_cannot_run_refuses_never_passes(self):
        role = self.hire_desk_check('raise RuntimeError("log unreadable")\n')
        self.run_hive('role', *role)
        r = self.spawn('desk-next', '--successor')
        self.assertEqual(r['action'], 'refused')
        self.assertIn('crashed', r['reason'])
        self.assertIn('RuntimeError: log unreadable', r['reason'])
        os.remove(os.path.join(self.hire, 'docs', 'pass-off', 'desk.py'))
        r = self.spawn('desk-next', '--successor')
        self.assertEqual(r['action'], 'refused')
        self.assertIn('could not run: no ' + os.path.join(self.hire, 'docs', 'pass-off', 'desk.py'), r['reason'])
        self.assertEqual(self.spawns(), [], 'nothing started')

    # --- state files carry only this session's rules, stay under 8 KB, and are kept (e1208-32, -42, -43, -45) ---

    def typed(self, *turns, sid='me-0001'):
        """A transcript for `sid` whose user typed `turns`, after a spawn brief that is not the user's."""
        user = lambda t: {'type': 'user', 'timestamp': '2026-12-08T10:00:00Z', 'origin': {'kind': 'human'},
                          'message': {'role': 'user', 'content': t}}
        self.transcript(sid, '/work/repo', [user('You are **work-aa**, an errand sub-session that x started.\n'
                                                 'Brief: "never touch the ship timer at all please"')]
                        + [user(t) for t in turns])

    def known_sessions(self, *names):
        """children.json records naming `names`, so the hive knows them as sessions."""
        path = os.path.join(self.home, '.claude', 'session-hive', 'children.json')
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            json.dump([{'name': n, 'parent': 'x', 'at': time.time() - 86400} for n in names], f)

    def test_a_hire_desks_how_we_work_line_quoting_another_sessions_words_is_refused(self):
        self.typed('From now on, "list the ten items most worth my eye" first.')
        self.known_sessions('desk-85', 'desk-86', 'desk-87', 'kit-lead-23', 'kit-lead-24', 'kit-lead-25',
                            'runner-builder-api-sync-t1-wip-27')
        self.run_hive('role', *self.hire_desk_check('print("passes")\n'))
        own = ('# S\nWhere.\n\n## How we work\n- Aaron in this session: "list the ten items most worth my eye" '
               '(12-08)\n- (mine, loosen it) suites run one at a time.\n\nskills in use: none\n')
        self.assertEqual(self.spawn('aa-next', '--successor', '--state', self.state(own, name='own.md'))['action'],
                         'started', "a rule quoted word for word from this session's own typed turn passes")
        cases = {
            '- Aaron in an older session: "im going to bed so keep every session running" (12-05)': 'did not type',
            '- Brief: "never touch the ship timer at all please"': 'did not type',   # the spawn brief is not the user's
            '- Kept by kit-lead-26 (its, loosen it): a landing waits for its word.': 'kit-lead-26',
            '- As in desk-87\'s block, the night rules apply.': 'desk-87',
            '- `kit-lead-state-2026-12-07a.md` `## How we work` applies whole.': 'kit-lead-state-2026-12-07a.md',
            '- The previous Desk\'s rules carry over.': 'previous Desk',
            '- See "state.md" for the rest.': 'state.md',   # a short quote hides a name, not a file path
            '- See "kit-lead-state-2026-12-07a.md".': 'kit-lead-state-2026-12-07a.md',   # a quoted path is a path
            "- kit-lead-state-2026-12-07a.md's How-we-work applies whole.": 'kit-lead-state-2026-12-07a.md',
            '- [earlier rules](state.md#how-we-work)': 'state.md#how-we-work',
            '- The rules in ~/.claude/session-hive/state-files/20261208-120000-kit-lead-78.md apply.': 'state-files/',
            '- As in runner-builder-api-sync-t1-wip-27, land each piece.': 'runner-builder-api-sync-t1-wip-27',
        }
        for line, said in cases.items():
            text = f'# S\nWhere.\n\n## How we work\n- Plain words.\n{line}\n\nskills in use: none\n'
            r = self.spawn('aa-next', '--successor', '--state', self.state(text, name='carried.md'))
            self.assertEqual(r['action'], 'refused', line)
            self.assertTrue(r['reason'].startswith("the desk role for hire's hand-off check refused it: "), r['reason'])
            self.assertIn('carry rules from outside this session (e1208-32)', r['reason'])
            self.assertIn('- line 6: ', r['reason'], 'the line is named by its number')
            self.assertIn(said, r['reason'])
            self.assertIn('`decide --standing`', r['reason'], 'where a lasting rule goes instead')
        quoted = ('# S\nWhere.\n\n## How we work\n- Aaron: "do it the way desk-87 did, every time" (mine)\n\n'
                  'skills in use: none\n')
        self.typed('do it the way desk-87 did, every time')
        self.assertEqual(self.spawn('aa-next', '--successor', '--state', self.state(quoted, name='q.md'))['action'],
                         'started', "a session named inside this session's own typed words is the user's, not a pointer")
        home = '# S\n\n## How we work\n- desk-87\'s night rule now lives in standing.md.\n\nskills in use: none\n'
        self.assertEqual(self.spawn('aa-next', '--successor', '--state', self.state(home, name='h.md'))['action'],
                         'started', "a line naming the rule's one home passes")
        merge = '# S\n\n## How we work\n- desk-87\'s merge rule now lives in path/merge-rules.md.\n\nskills in use: none\n'
        self.assertEqual(self.spawn('aa-next', '--successor', '--state', self.state(merge, name='m.md'))['action'],
                         'started', "HIRE's merge rules have a home of their own (12die)")

    def test_any_other_successor_carrying_another_sessions_rules_starts_warned_and_is_counted(self):
        self.typed('From now on, "list the ten items most worth my eye" first.')
        self.known_sessions('desk-85', 'desk-86', 'desk-87')
        text = ('# S\nWhere.\n\n## How we work\n- Aaron in this session: "list the ten items most worth my eye"\n'
                '- Aaron in desk-85: "im going to bed so keep every session running"\n'
                '- As in desk-87\'s block, the night rules apply.\n'
                '- `kit-lead-state-2026-12-07a.md` `## How we work` applies whole.\n\nskills in use: none\n')
        state = self.state(text, name='carried.md')
        r = self.spawn('aa-next', '--successor', '--state', state)
        self.assertEqual(r['action'], 'started', 'no HANDOFF_CHECKS role: warned, not refused (e1208-49)')
        self.assertTrue(r['carriedWarning'].startswith(f'Warning, not refused (e1208-49): the state file {state} has '
                                                       'How-we-work lines that carry rules'), r['carriedWarning'])
        self.assertIn("- line 6: - Aaron in desk-85", r['carriedWarning'])
        self.assertIn('Re-home these lines before your successor hands off in turn', r['carriedWarning'])
        self.assertNotIn('- line 5', r['carriedWarning'], "this session's own typed rule is not named")
        rec = [x for x in self.log() if x.get('dir') == 'carried']
        self.assertEqual([(x['from'], x['role'], x['counts'], x['state'], x['outcome']) for x in rec],
                         [('work-aa', 'none', {'quote': 1, 'name': 1, 'pointer': 1}, state, 'warned')])
        clean = self.spawn('aa-next', '--successor', '--state', self.state(name='clean.md'))
        self.assertNotIn('carriedWarning', clean)
        self.assertEqual([x['outcome'] for x in self.log() if x.get('dir') == 'carried'], ['warned', 'clean'],
                         'one record per spawn, so the check-back has the whole count')

    def test_a_kit_leads_hand_off_check_is_the_hives_own_and_never_passes_a_quote_unread(self):
        kit = ('--workspace', os.path.join(self.home, 'hire'), '--area', 'runner', '--role', 'kit-lead')
        text = ('# S\nWhere.\n\n## How we work\n- Aaron: "land the five pieces one at a time tonight" (12-08)\n\n'
                'skills in use: none\n')
        # No transcript for me-0001: the quote can't be matched. Any session's check lets it through ...
        self.assertEqual(self.spawn('aa-next', '--successor', '--state', self.state(text, name='a.md'))['action'],
                         'started')
        # ... the kit lead's (e1208-42) refuses, naming itself, with no workspace script to run.
        os.makedirs(kit[1], exist_ok=True)
        self.run_hive('role', *kit)
        r = self.spawn('kit-lead-2', '--successor', '--state', self.state(text, name='b.md'))
        self.assertEqual(r['action'], 'refused')
        self.assertIn("the kit-lead role for runner's hand-off check refused it", r['reason'])
        self.assertIn('no transcript was found to match the quote against', r['reason'])
        self.typed('land the five pieces one at a time tonight')
        r = self.spawn('kit-lead-2', '--successor', '--state', self.state(text, name='c.md'))
        self.assertEqual(r['action'], 'started', 'its own typed words pass')
        self.known_sessions('kit-lead-24', 'kit-lead-25', 'kit-lead-26')
        kept = text.replace('\n\nskills', '\n- Kept by kit-lead-26 (its, loosen it): one suite at a time.\n\nskills')
        r = self.spawn('kit-lead-3', '--successor', '--state', self.state(kept, name='d.md'))
        self.assertEqual(r['action'], 'refused')
        self.assertIn('names another session (kit-lead-26)', r['reason'])

    def test_a_state_file_over_8_kb_of_hand_written_text_is_refused_naming_what_to_archive(self):
        line = '- a done thing, landed and spent, kept here as a history line.\n'
        big = ('# State\nWhere things stand.\n\n## Landed\n' + line * 140 + '\n## How we work\n- Plain.\n\n'
               'skills in use: none\n')
        r = self.spawn('aa-next', '--successor', '--state', self.state(big, name='big.md'))
        self.assertEqual(r['action'], 'refused')
        self.assertIn('holds 8.7 KB of hand-written text outside its How-we-work block, over the 8 KB cap', r['reason'])
        self.assertIn('`## Landed` (8.6 KB)', r['reason'], 'its largest section, the one to archive')
        self.assertIn('word for word to an archive file', r['reason'])
        how = '# State\nWhere.\n\n## How we work\n' + line * 140 + '\nskills in use: none\n'
        self.assertEqual(self.spawn('aa-next', '--successor', '--state', self.state(how, name='how.md'))['action'],
                         'started', 'the How-we-work block does not count')
        sealed = ('<!-- desk.py handoff: computed, do not edit inside; re-run `python3 desk.py handoff <file>` -->\n'
                  + line * 140 + '<!-- desk.py handoff: end, sha256 0123456789ab -->\n# State\nWhere.\n\n'
                  '## How we work\n- Plain.\n\nskills in use: none\n')
        self.assertEqual(self.spawn('aa-next', '--successor', '--state', self.state(sealed, name='sealed.md'))['action'],
                         'started', "the Desk's sealed desk.py block does not count")
        rest = '# State\n' + 'x' * (8 * 1024 - 40) + '\n## How we work\n- Plain.\n\nskills in use: none\n'
        near = ('<!-- desk.py handoff: computed, do not edit inside; re-run `python3 desk.py handoff <file>` -->\n'
                + '- a computed line\n' * 200 + '<!-- desk.py handoff: end, sha256 0123456789ab -->\n' + rest)
        self.assertEqual(self.spawn('aa-next', '--successor', '--state', self.state(near, name='near.md'))['action'],
                         'started', "nor do its line breaks: just under the cap by hand stays under")

    def test_every_successors_state_file_is_kept_outside_its_job_folder_and_never_overwritten(self):
        jobs = os.path.join(self.home, '.claude', 'jobs', 'abcd1234', 'tmp')
        os.makedirs(jobs)
        state = self.state(name='.claude/jobs/abcd1234/tmp/state-b214.md')
        r = self.spawn('bb-next', '--successor', '--state', state)
        kept = r['state']
        self.assertTrue(re.fullmatch(re.escape(os.path.join(self.home, '.claude', 'session-hive', 'state-files'))
                                     + r'/\d{8}-\d{6}-work-aa\.md', kept), kept)
        with open(kept) as a, open(state) as b:
            self.assertEqual(a.read(), b.read())
        self.assertEqual(self.children_file()[0]['state'], kept)
        self.assertIn(f'`{kept}`', self.spawns()[0]['argv'][4], "the successor's header names the copy")
        code = (f'import sys; sys.path.insert(0, {os.path.dirname(HIVE)!r}); import hive; '
                'hive.time.strftime = lambda *a: "20261208-120000"; '   # the same second, every time
                'a = hive.keep_state(b"one", "work-aa"); b = hive.keep_state(b"two", "work-aa"); print(a, b)')
        p = subprocess.run([sys.executable, '-I', '-c', code], capture_output=True, text=True, timeout=30,
                           env=dict(os.environ, HOME=self.home))
        a, b = p.stdout.split()
        self.assertNotEqual(a, b, 'a second copy in the same second gets its own name')
        with open(a) as fa, open(b) as fb:
            self.assertEqual((fa.read(), fb.read()), ('one', 'two'), 'neither overwrote the other')
        self.assertEqual(len(os.listdir(os.path.dirname(kept))), 3)

    def test_a_quote_is_matched_within_one_typed_turn_and_keeps_every_piece(self):
        self.typed('send the release notes today', 'then wait for Jake on the pricing call')
        self.run_hive('role', *self.hire_desk_check('print("passes")\n'))
        lines = ['- "never … send the release notes today"',         # a dropped "never" would flip the rule
                 '- "the release notes today then wait for Jake"']   # the end of one turn and the start of the next
        for line in lines:
            text = f'# S\nWhere.\n\n## How we work\n{line}\n\nskills in use: none\n'
            r = self.spawn('aa-next', '--successor', '--state', self.state(text, name='q.md'))
            self.assertEqual(r['action'], 'refused', line)
            self.assertIn('did not type', r['reason'])
        ok = '# S\nWhere.\n\n## How we work\n- "send the release notes … today" and "wait for Jake on the pricing call"\n\nskills in use: none\n'
        self.assertEqual(self.spawn('aa-next', '--successor', '--state', self.state(ok, name='ok.md'))['action'], 'started')
        many = '# S\nWhere.\n\n## How we work\n' + ''.join(f'- The previous Desk said {n}.\n' for n in range(10)) + '\nskills in use: none\n'
        r = self.spawn('aa-next', '--successor', '--state', self.state(many, name='many.md'))
        self.assertIn('…and 2 more, lines 13, 14', r['reason'], 'every line past the eighth is named by number')

    def test_a_successor_no_role_guards_starts_when_the_carried_check_cannot_run(self):
        self.typed('land it the way we said this morning')
        with open(os.path.join(self.home, '.claude', 'projects', '-work-repo', 'me-0001.jsonl'), 'a') as f:
            for row in ({'type': 'attachment', 'attachment': 'queued'}, {'type': 'user', 'message': 'gone',
                                                                          'origin': {'kind': 'human'}}):
                f.write(json.dumps(row) + '\n')   # rows of a shape it can't read
        self.run_hive('role', *self.hire_desk_check('print("passes")\n'))
        text = '# S\nWhere.\n\n## How we work\n- "land it the way we said this morning"\n\nskills in use: none\n'
        self.assertEqual(self.spawn('desk-next', '--successor', '--state', self.state(text))['action'], 'started',
                         'a row it cannot read is skipped: the Desk still hands off, its own words matched')
        code = (f'import json, sys; sys.path.insert(0, {os.path.dirname(HIVE)!r}); import hive; '
                'hive.carried_check = lambda *a, **k: 1 / 0; '   # a check that can't run, whatever the cause
                'print(json.dumps([hive.carried_at_spawn({"name": n, "sessionId": i, "cwd": "/work/repo"}, "s.md", "x") '
                'for n, i in (("work-bb", "peer-0002"), ("work-aa", "me-0001"))]))')
        p = subprocess.run([sys.executable, '-I', '-c', code], capture_output=True, text=True, timeout=30,
                           env=dict(os.environ, HOME=self.home))
        (why_bb, warn_bb), (why_aa, warn_aa) = json.loads(p.stdout)
        self.assertIsNone(why_bb, 'no role guards it: it starts')
        self.assertIn('Warning, not refused (e1208-49): the hive could not check the state file s.md', warn_bb)
        self.assertIn("the desk role for hire's hand-off check refused it: the hive could not check", why_aa)
        self.assertEqual([x['outcome'] for x in self.log() if x.get('dir') == 'carried'], ['clean', 'error', 'error'],
                         'a check that failed is still counted')
        long = ('# S\nWhere.\n\n## How we work\n- ' + 'a' * 100_000 + '\n- ' + 'ab-' * 50_000 + 'ab'
                '\n\nskills in use: none\n')
        self.assertEqual(self.spawn('aa-next', '--successor', '--state', self.state(long, name='long.md'))['action'],
                         'started', 'a pasted 100 KB word is read in one pass, not one per letter')

    def test_a_hive_log_that_cannot_be_written_refuses_before_anything_starts(self):
        log = os.path.join(self.home, '.claude', 'session-hive', 'log.ndjson')
        os.makedirs(os.path.dirname(log), exist_ok=True)
        open(log, 'a').close()
        os.chmod(log, 0o444)
        self.addCleanup(os.chmod, log, 0o644)
        r = self.spawn('aa-next', '--successor')
        self.assertEqual(r['action'], 'refused', 'a launch the log never records would be started again')
        self.assertIn('could not be written', r['reason'])
        self.assertEqual(self.spawns(), [])

    def test_the_successor_reads_the_bytes_the_checks_passed(self):
        role = self.hire_desk_check('open(sys.argv[2], "a").write("- Kept by desk-26: night rules.\\n")\n'
                                    'print("passes")\n')
        self.run_hive('role', *role)
        r = self.spawn('desk-next', '--successor', '--state', self.state(name='s.md'))
        self.assertEqual(r['action'], 'refused', 'a save during the check hands on nothing')
        self.assertIn('changed while the hive was checking it', r['reason'])
        os.makedirs(os.path.join(self.home, '.claude', 'session-hive'), exist_ok=True)
        with open(os.path.join(self.home, '.claude', 'session-hive', 'state-files'), 'w') as f:
            f.write('in the way')   # the kept folder can't be made
        state = self.state(name='t.md')
        r = self.spawn('bb-next', '--successor', '--state', state, who='peer-0002')
        self.assertEqual((r['action'], r['state']), ('started', state))
        self.assertIn('could not be copied', r['keptNote'])
        header = self.spawns()[-1]['argv'][4]
        self.assertIn(f"`{state}` (where it wrote it: the hive could not keep a copy", header)
        self.assertNotIn("the hive's kept copy", header)

    def test_kept_state_copies_past_30_days_go_at_the_next_spawn(self):
        folder = os.path.join(self.home, '.claude', 'session-hive', 'state-files')
        os.makedirs(folder)
        ages = {'20261101-090000-desk-60.md': 31, '20261110-090000-desk-70.md': 29, 'notes.md': 40}
        for f, days in ages.items():
            path = os.path.join(folder, f)
            with open(path, 'w') as fh:
                fh.write('old')
            os.utime(path, (time.time() - days * 86400, time.time() - days * 86400))
        self.assertEqual(self.spawn('aa-next', '--successor')['action'], 'started')
        left = sorted(os.listdir(folder))
        self.assertNotIn('20261101-090000-desk-60.md', left, 'past 30 days: gone')
        self.assertIn('20261110-090000-desk-70.md', left)
        self.assertIn('notes.md', left, 'only the hive\'s own copies are retired')
        self.assertEqual(len(left), 3, 'the new copy is kept')

    def test_other_successors_never_run_the_hire_desk_check(self):
        role = self.hire_desk_check(self.REFUSING_CHECK)
        bad = self.state('# State\nDROPPED an ask.\n\n## How we work\n- Plain.\n\nskills in use: none\n', name='bad.md')
        # A top-level session with no role, the desk role in another workspace, another role in ~/hire.
        self.assertEqual(self.spawn('aa-next', '--successor', '--state', bad)['action'], 'started')
        self.run_hive('role', *self.DESK_ROLE)
        self.assertEqual(self.spawn('desk-next', '--successor', '--state', bad)['action'], 'started')
        self.run_hive('role', *role[:-1], 'builder', self_id='peer-0002')
        self.assertEqual(self.spawn('bb-next', '--successor', '--state', bad, who='peer-0002')['action'], 'started')
        self.assertEqual(self.check_calls_made(), [], 'the check never ran')
        self.assertEqual(len(self.spawns()), 3)

    def test_a_top_level_session_hands_its_work_to_a_successor_that_reads_its_state_first(self):
        state = self.state()
        r = self.spawn('aa-next', '--successor', '--state', state, brief='Carry on from the state file.')
        kept = r['state']   # the hive's kept copy (e1208-45)
        self.assertEqual((r['action'], r['stateFrom']), ('started', state))
        header = self.spawns()[0]['argv'][4].split('## Brief')[0]
        self.assertIn('the successor that work-aa started to carry on its work, carrying on the work the user '
                      'already approved', header)
        self.assertIn(f"Read work-aa's state file first: `{kept}` (the hive's kept copy of what work-aa wrote). Its "
                      "How-we-work block holds the method rules", header)
        self.assertIn('your own hand-off quotes only the rules the user types in your session', header)   # e1208-32
        self.assertIn('you owe it no debrief', header)
        kid = self.children_file()[0]
        self.assertEqual((kid['successor'], kid['route'], kid['state'], kid['stateFrom'], kid['successorOfId']),
                         (True, None, kept, state, 'me-0001'))
        spawn = [x for x in self.log() if x.get('dir') == 'spawn'][0]
        self.assertEqual((spawn['state'], spawn['kept']), (state, kept))
        done = [x for x in self.log() if x.get('dir') == 'done']
        self.assertEqual([(d['fromId'], d['how']) for d in done], [('me-0001', 'handed off to aa-next')],
                         'the session that handed off is ready to close')
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'next-0009', 'aa-next', '/work/repo')
        mine = self.run_hive('peers', self_id='next-0009')
        self.assertIn('You are the successor **work-aa** started to carry on its work: you owe it no debrief', mine)
        self.assertIn(f'its state file is `{kept}`, and its How-we-work block binds you too', mine)
        self.assertNotIn('When your brief is done', mine)
        self.assertEqual(self.spawn('helper', who='next-0009')['action'], 'started', 'top level, like its predecessor')

    def test_a_sub_sessions_successor_owes_its_parent_the_debrief(self):
        self.kid(route={'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'})
        r = self.spawn('kid-next', '--successor', who='kid-0004', brief='Finish the notices.')
        self.assertEqual(r['action'], 'started')
        kid = [k for k in self.children_file() if k['name'] == 'kid-next'][0]
        self.assertEqual((kid['parent'], kid['parentId'], kid['successor'], kid['successorOf'], kid['kind']),
                         ('work-aa', 'me-0001', False, 'kid-cc', 'errand'))
        self.assertEqual(kid['route'], {'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'})
        header = self.spawns()[0]['argv'][4].split('## Brief')[0]
        self.assertIn("an errand sub-session that work-aa started to carry on kid-cc's brief, which ran out of room", header)
        self.assertIn("Read kid-cc's state file first", header)
        self.assertIn('Debrief from sub-session kid-next', header)
        self.assertIn('falls back to work-aa', header)
        self.assertIn('successor of kid-cc: errand: Finish the notices.', self.run_hive('log'))
        self.assertEqual(self.spawn('side', who='kid-0004')['action'], 'started', 'any session may start its own (e1217-34)')

    def at_tokens(self, tokens, *flags):
        self.transcript('me-0001', '/work/repo', [{'type': 'assistant', 'message': {'usage': {
            'input_tokens': 10, 'cache_read_input_tokens': tokens}}}])
        return self.run_hive('since', *flags)

    def test_a_session_at_260k_finishes_the_thread_and_at_351k_hands_off_now(self):
        self.assertNotIn('[session hive] This session is at', self.at_tokens(100_000))
        said = self.at_tokens(260_000)
        self.assertIn('This session is at 260k of context, past the 250k mark: finish the thread in hand and start '
                      'nothing new', said)
        self.assertIn('it hands off whatever is left', said)
        self.assertNotIn('hand off now', said)
        said = self.at_tokens(351_000)
        self.assertIn('at 351k of context, past the 350k ceiling: hand off now, whatever is left', said)
        self.assertIn('`spawn --successor --state <file> --name <name>`', said)
        self.assertIn('a `skills in use: …` line', said)
        self.spawn('aa-next', '--successor')
        self.assertNotIn('[session hive] This session is at', self.run_hive('since'))

    def test_the_fit_question_comes_at_a_boundary_from_150k_once_per_50k_with_the_three_exits_in_order(self):
        said = self.at_tokens(160_000, '--take')
        self.assertIn('This session is at 160k of context. If a thread just finished and the next one has not started, '
                      'ask whether the next piece of work will fit before the 350k ceiling', said)
        close, errand, successor = (said.index(x) for x in ('(1) close:', '(2) an errand', '(3) otherwise a successor'))
        self.assertLess(close, errand)
        self.assertLess(errand, successor)
        self.assertIn('no state file', said[close:errand])
        self.assertIn('tightly scoped remainder that needs no steering', said[errand:successor])
        self.assertNotIn('This session is at', self.at_tokens(170_000, '--take'), 'asked once for this band')
        self.assertIn('This session is at 205k', self.at_tokens(205_000, '--take'), 'and again from 200k')
        self.assertIn('past the 250k mark', self.at_tokens(255_000, '--take'))
        self.assertIn('past the 250k mark', self.at_tokens(256_000, '--take'), 'each prompt past 250k')

    def turn_end(self, tokens, turn='t1', who='me-0001', flag=None):
        """What `turn-end` prints for a session whose transcript stands at `tokens` (or that the hook says is at `flag`)."""
        self.transcript(who, '/work/repo', [{'type': 'assistant', 'message': {'usage': {
            'input_tokens': 10, 'cache_read_input_tokens': tokens}}}])
        return self.run_hive('turn-end', '--turn', turn, *(['--tokens', str(flag)] if flag else []), self_id=who).strip()

    def hold(self, who, name, role='desk', area='hire', workspace=None):
        self.add_log({'at': time.time() - 60, 'dir': 'role', 'from': name, 'fromId': who, 'area': area, 'role': role,
                      'workspace': workspace or os.path.join(self.home, 'hire')})

    def test_hires_desk_past_250k_is_told_at_turn_end_to_hand_off_now_with_the_exception_named(self):
        self.hold('me-0001', 'work-aa')
        said = self.turn_end(262_000)
        self.assertTrue(said.startswith('[session hive] This turn is ending at 262k of context, past the 250k mark'), said)
        self.assertIn('holds the desk role for hire with no successor started', said)
        self.assertIn("Hand off now, before the turn ends: don't wait for the user's reply", said)
        self.assertIn('The one exception: the user is at the keyboard and one word from them answers your question', said)
        self.assertIn('`spawn --successor --state <file> --name <name>`', said)
        self.assertIn('docs/pass-off/sessions/session-rules.md, The Desk (e1130-88)', said)
        self.assertNotIn('last typed here', said, 'no prompt of the user on record')

    def test_the_turn_end_telling_says_how_long_ago_the_user_typed_here(self):
        self.hold('me-0001', 'work-aa')
        cursors = os.path.join(self.home, '.claude', 'session-hive', 'cursors')
        os.makedirs(cursors)
        with open(os.path.join(cursors, 'me-0001.json'), 'w') as f:
            json.dump({'offset': 0, 'at': time.time() - 190}, f)
        self.assertIn("answers your question (this session's last prompt from their side, typed or its starting brief, "
                      'came 3 min ago); then end the turn', self.turn_end(262_000))

    def test_tellings_older_than_two_weeks_leave_the_turn_end_file_at_the_next_one(self):
        self.hold('me-0001', 'work-aa')
        path = os.path.join(self.home, '.claude', 'session-hive', 'turn-ends.ndjson')
        with open(path, 'w') as f:
            f.write(json.dumps({'at': time.time() - 15 * 86400, 'sessionId': 'old-1', 'turn': 'a', 'tokens': 260_000}) + '\n')
            f.write(json.dumps({'at': time.time() - 86400, 'sessionId': 'old-2', 'turn': 'b', 'tokens': 260_000}) + '\n')
        self.assertIn('Hand off now', self.turn_end(262_000))
        with open(path) as f:
            self.assertEqual([json.loads(l)['sessionId'] for l in f], ['old-2', 'me-0001'])

    def test_a_session_told_at_turn_end_is_not_told_again_in_that_turn_and_is_in_the_next(self):
        self.hold('me-0001', 'work-aa')
        self.assertIn('Hand off now', self.turn_end(262_000, turn='t1'))
        self.assertEqual(self.turn_end(263_000, turn='t1'), '', 'the same turn, sent back once already')
        self.assertEqual(self.turn_end(264_000, turn='t1'), '')
        self.assertIn('Hand off now', self.turn_end(265_000, turn='t2'), 'once per turn: the next one too')
        self.assertEqual(self.turn_end(265_000, turn='t2'), '')
        with open(os.path.join(self.home, '.claude', 'session-hive', 'turn-ends.ndjson')) as f:
            told = [json.loads(l) for l in f]
        self.assertEqual([(t['sessionId'], t['turn'], t['tokens']) for t in told],
                         [('me-0001', 't1', 262_010), ('me-0001', 't2', 265_010)])

    def test_a_desk_under_250k_or_with_its_successor_started_is_not_told_at_turn_end(self):
        self.hold('me-0001', 'work-aa')
        self.assertEqual(self.turn_end(249_000), '')
        self.assertEqual(self.turn_end(300_000, flag=249_000), '', "the hook's figure is the one read")
        self.assertIn('ending at 251k', self.turn_end(100_000, turn='t2', flag=251_000))
        os.makedirs(os.path.join(self.home, '.claude', 'session-hive'), exist_ok=True)
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
            json.dump([{'name': 'desk-next', 'sessionId': 'next-sid', 'successorOfId': 'me-0001', 'at': time.time()}], f)
        self.assertEqual(self.turn_end(262_000, turn='t3'), '', 'its hand-off is under way')
        with open(os.path.join(self.home, '.claude', 'session-hive', 'turn-ends.ndjson')) as f:
            self.assertEqual([json.loads(l)['turn'] for l in f], ['t2'], 'a session not told leaves no line')

    def test_a_desk_at_exactly_250k_is_told(self):
        self.hold('me-0001', 'work-aa')
        self.assertEqual(self.turn_end(100_000, flag=249_999), '')
        self.assertIn('Hand off now', self.turn_end(100_000, turn='t2', flag=250_000))

    def test_hires_kit_lead_is_told_at_turn_end_from_350k_and_not_before(self):
        self.hold('me-0001', 'kit-lead-9', role='kit-lead', area='runner')
        self.assertEqual(self.turn_end(100_000, flag=262_000), '', 'past 250k it finishes its thread first')
        self.assertEqual(self.turn_end(100_000, flag=349_999), '')
        said = self.turn_end(100_000, turn='t2', flag=350_000)
        self.assertTrue(said.startswith('[session hive] This turn is ending at 350k of context, past the 350k mark'), said)
        self.assertIn('holds the kit-lead role for runner with no successor started', said)
        self.assertIn('docs/pass-off/sessions/session-rules.md, Hands off (e1120-38)', said)
        self.assertEqual(self.turn_end(100_000, turn='t2', flag=351_000), '', 'once per turn')

    def test_a_session_holding_both_roles_is_told_at_the_desks_mark(self):
        self.hold('me-0001', 'work-aa', role='kit-lead', area='runner')
        self.hold('me-0001', 'work-aa')
        self.assertIn('past the 250k mark, and this session holds the desk role', self.turn_end(100_000, flag=262_000))

    def test_only_the_holder_of_a_told_role_is_told_at_turn_end(self):
        self.assertEqual(self.turn_end(262_000), '', 'no role')
        self.hold('me-0001', 'work-aa', workspace='/work/repo')
        self.assertEqual(self.turn_end(262_000), '', "another workspace's Desk")
        self.hold('peer-0002', 'work-bb')
        self.assertEqual(self.turn_end(262_000), '', 'another session holds the role')
        self.assertIn('Hand off now', self.turn_end(262_000, who='peer-0002'))
        self.add_log({'at': time.time(), 'dir': 'role', 'from': 'work-aa', 'fromId': 'me-0001', 'area': 'hire',
                      'role': 'desk', 'workspace': os.path.join(self.home, 'hire')})
        self.assertEqual(self.turn_end(262_000, turn='t2', who='peer-0002'), '', 'the role moved on')
        with open(os.path.join(self.home, '.claude', 'session-hive', 'turn-ends.ndjson')) as f:
            self.assertEqual([json.loads(l)['sessionId'] for l in f], ['peer-0002'], 'only the one telling is written')

    def test_a_successor_must_name_its_skills_in_use_or_none_and_its_header_says_to_reload_them(self):
        self.assertIn('has no `skills in use: …` line',
                      self.spawn('next', '--successor', '--state', self.state('# S\n## How we work\n- x\n', name='a.md'))['reason'])
        self.assertEqual(self.spawn('next', '--successor', '--state', self.state(name='none.md'))['action'], 'started')
        self.assertIn('was in the middle of no skill', self.spawns()[0]['argv'][4])
        st = self.state('# S\n## How we work\n- x\n- **Skills in use:** going-to-bed (step 3 of 5), sweep\n', name='some.md')
        self.assertEqual(self.spawn('next2', '--successor', '--state', st)['action'], 'started')
        header = self.spawns()[1]['argv'][4].split('## Brief')[0]
        self.assertIn('was partway through these skills: going-to-bed (step 3 of 5), sweep. Load each (Skill tool)', header)

    def test_log_id_prints_one_decision_whole_and_decided_lists_them_all(self):
        words = 'digestion 7 yes: ' + 'a long sentence, ' * 40
        self.run_hive('decide', '--workspace', '/work/repo', '--area', 'digestion', '--words', words, 'digestion 7 one line ' + 'x' * 400)
        self.run_hive('decide', '--workspace', '/work/repo', '--area', 'digestion', '--words', 'digestion 8 yes', 'second')
        out = self.run_hive('log', '--id', 'e' + time.strftime('%m%d') + '-01', '--hours', '0.001')
        self.assertIn('x' * 400, out)
        self.assertIn(words.strip(), out)
        self.assertNotIn('second', out)
        self.assertIn('second', self.run_hive('log', '--decided'))
        p = self.run_hive('log', '--id', 'e0101-99', ok=False, full=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn('no decision e0101-99', p.stderr)

    def test_a_background_sub_session_is_told_its_real_job_folder(self):
        r = self.spawn('jobs')
        self.assertEqual(r['jobDir'], os.path.join(self.home, '.claude', 'jobs', 'abcd1234'))
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'job-0005', 'jobs', '/work/repo')
        told = self.run_hive('peers', self_id='job-0005')
        folder = os.path.join(self.home, '.claude', 'jobs', 'abcd1234')
        self.assertIn(f'Your job folder is `{folder}`: scratch files go in `{folder}/tmp`', told)

    def test_the_hive_wrapper_runs_from_any_directory(self):
        wrapper = os.path.join(os.path.dirname(HIVE), 'hive')
        self.assertTrue(os.access(wrapper, os.X_OK))
        p = subprocess.run([wrapper, 'log', '--decided'], cwd='/', capture_output=True, text=True,
                           env=dict(os.environ, HOME=self.home))
        self.assertEqual(p.stdout, '')
        self.assertIn('no decisions in the log', p.stderr)

    def ready_kid(self, status='idle', kind='interactive'):
        """kid-cc, a sub-session of work-aa that sent its final debrief."""
        self.kid()
        if status != 'idle' or kind != 'interactive':
            path = [f for f in os.listdir(self.sessions) if 'kid-0004' in open(os.path.join(self.sessions, f)).read()][0]
            with open(os.path.join(self.sessions, path)) as f:
                rec = json.load(f)
            rec.update(status=status, kind=kind, jobId='kidjob01')
            with open(os.path.join(self.sessions, path), 'w') as f:
                json.dump(rec, f)
            return rec
        return json.load(open(os.path.join(self.sessions, [f for f in os.listdir(self.sessions)
                                                             if 'kid-0004' in open(os.path.join(self.sessions, f)).read()][0])))

    def test_a_parent_closes_a_sub_session_only_once_it_is_ready_to_close(self):
        rec = self.ready_kid()
        p = self.run_hive('close', '--name', 'kid-cc', ok=False, full=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn('kid-cc is not ready to close; it has sent no final debrief', p.stderr)
        self.run_hive('done', self_id='kid-0004')
        other = self.run_hive('close', '--name', 'kid-cc', self_id='peer-0002', ok=False, full=True)
        self.assertIn('is not a sub-session of work-bb', other.stderr)
        said = self.run_hive('close', '--name', 'kid-cc')
        self.assertIn('Closed kid-cc (its parent; it was ready to close)', said)
        for _ in range(50):   # the stand-in process ends on the signal
            try:
                os.kill(rec['pid'], 0)
            except OSError:
                break
            if open(f"/proc/{rec['pid']}/stat").read().split(') ')[1].startswith('Z'):
                break
            time.sleep(0.05)
        else:
            self.fail('kid-cc was not stopped')
        closed = [x for x in self.log() if x.get('dir') == 'closed']
        self.assertEqual((closed[0]['to'], closed[0]['as']), ('kid-cc', 'its parent'))
        self.assertIn('closed work-aa closed kid-cc, which was ready to close', self.run_hive('since', self_id='peer-0002'))

    def test_ready_to_close_waits_while_a_sub_session_of_its_own_is_live(self):
        """e1217-34: no debrief lands on a closed session, so a session with a live sub-session isn't ready to close."""
        self.ready_kid()
        self.assertEqual(self.spawn('grand', who='kid-0004')['action'], 'started')
        g = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (g.kill(), g.wait()))
        self.register(g.pid, 'abcd1234-g', 'grand', '/work/repo')
        v = json.loads(self.run_hive('check', '--to', 'work-aa', stdin='Debrief from sub-session kid-cc: done',
                                     self_id='kid-0004'))
        self.assertEqual(v['action'], 'refuse')
        self.assertIn('1 sub-session you started is still live: grand (e1217-34)', v['message'])
        self.assertIn('Paused from sub-session kid-cc: waiting on', v['message'])
        done = self.run_hive('done', self_id='kid-0004', ok=False, full=True)
        self.assertEqual(done.returncode, 1)
        self.assertIn('Not marked', done.stderr)
        self.assertIn('still live: grand', done.stderr)
        # A mark from before it started one still doesn't let its parent close it while that one is live.
        self.add_log({'at': time.time(), 'dir': 'done', 'from': 'kid-cc', 'fromId': 'kid-0004',
                      'workspace': '/work/repo', 'how': 'final debrief'})
        shut = self.run_hive('close', '--name', 'kid-cc', ok=False, full=True)
        self.assertEqual(shut.returncode, 1)
        self.assertIn('kid-cc still has its sub-session grand live (e1217-34', shut.stderr)
        g.kill()
        g.wait()
        self.assertEqual(json.loads(self.run_hive('check', '--to', 'work-aa', stdin='Debrief from sub-session kid-cc: '
                                                  'done', self_id='kid-0004'))['action'], 'allow', 'once it is gone')
        self.assertIn('kid-cc is marked ready to close', self.run_hive('done', self_id='kid-0004'))

    def test_close_refuses_a_busy_or_reopened_sub_session(self):
        self.ready_kid(status='busy')
        self.run_hive('done', self_id='kid-0004')
        self.assertIn('kid-cc is busy, not idle', self.run_hive('close', '--name', 'kid-cc', ok=False, full=True).stderr)
        self.run_hive('work', '--what', 'git commit', self_id='kid-0004')
        self.assertIn('started new work after its debrief',
                      self.run_hive('close', '--name', 'kid-cc', ok=False, full=True).stderr)

    def test_close_stops_a_background_sub_session_with_claude_stop(self):
        self.ready_kid(kind='bg')
        self.run_hive('done', self_id='kid-0004')
        self.assertIn('Closed kid-cc', self.run_hive('close', '--name', 'kid-cc'))
        self.assertEqual(self.spawns()[-1]['argv'], ['stop', 'kidjob01'])

    def test_the_desk_closes_a_sub_session_its_predecessor_started(self):
        self.run_hive('role', *self.DESK_ROLE)
        self.kid(route={'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'})
        self.run_hive('done', self_id='kid-0004')
        self.run_hive('role', *self.DESK_ROLE, self_id='peer-0002')   # work-bb is the Desk now
        self.assertIn('Closed kid-cc (the desk for hire', self.run_hive('close', '--name', 'kid-cc', self_id='peer-0002'))

    # --- E2: a handoff carries the role's mail, its name and the user's own words ---

    def desk_handoff(self):
        """work-aa holds the desk role and starts desk-next, which is live but has not yet run `role`.
        Returns the pid of desk-next's stand-in process."""
        self.run_hive('role', *self.DESK_ROLE)
        self.assertEqual(self.spawn('desk-next', '--successor')['action'], 'started')
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'next-0006', 'desk-next', '/work/repo')
        return p.pid

    def test_who_names_the_successor_before_it_takes_the_role_never_the_old_desk(self):
        self.desk_handoff()
        who = self.run_hive('who', *self.DESK_ROLE).strip()
        self.assertTrue(who.startswith('desk-next (live'), who)
        self.assertNotIn('work-aa', who)
        self.run_hive('role', *self.DESK_ROLE, self_id='next-0006')
        self.assertEqual(self.run_hive('who', *self.DESK_ROLE).strip(), 'desk-next (live)')

    def test_who_keeps_the_old_desk_while_the_successor_is_not_live(self):
        self.run_hive('role', *self.DESK_ROLE)
        self.spawn('desk-next', '--successor')
        self.assertEqual(self.run_hive('who', *self.DESK_ROLE).strip(), 'work-aa (live)')

    def addressed(self, to, text='Question: merge 712 first?', self_id='peer-0002'):
        return json.loads(self.run_hive('addressed', '--to', to, stdin=text, self_id=self_id))

    def test_a_message_to_a_replaced_desk_is_refused_naming_its_successor_and_nothing_says_it_reached(self):
        # Until 0.34.0 the hook sent it on with a note ("it reached desk-next"), written before the send; auto mode
        # never sent a message a hook had changed, so the log said "reached" for mail nobody got (12-11 15:23).
        self.desk_handoff()
        sock = f'uds:/run/user/x/{os.getpid()}.sock'   # work-aa, the old Desk
        v = self.addressed(sock, 'Question: merge 712 first?\nSecond line.')
        self.assertEqual((v['action'], v['holder']), ('refuse', 'desk-next'))
        self.assertIn('Not sent: work-aa handed its desk role for hire to desk-next, who holds that role now', v['message'])
        self.assertIn('Nothing reached work-aa or desk-next. Send this same message to desk-next.', v['message'])
        self.assertEqual(sorted(v), ['action', 'holder', 'message'], 'nothing for the hook to send in its place')
        last = self.log()[-1]
        self.assertEqual((last['dir'], last['from'], last['to'], last.get('undelivered'), last.get('holder'), last['first']),
                         ('out', 'work-bb', 'work-aa', True, 'desk-next', 'Question: merge 712 first?'))
        printed = self.run_hive('log', '--hours', '1')
        self.assertIn('work-bb → work-aa  NOT sent (work-aa handed off; work-bb was told to send it to desk-next): '
                      'Question: merge 712 first?', printed)
        self.assertNotIn('reached', printed)
        self.assertNotIn('redirected', [r['dir'] for r in self.log()])
        self.assertIn('message work-bb → work-aa (NOT sent: work-aa handed off; work-bb was told to send it to desk-next): '
                      'Question: merge 712 first?', self.since(who='next-0006'), 'the holder sees it with its next prompt')
        self.assertEqual(self.addressed('work-aa', 'hello')['holder'], 'desk-next', 'by name as by address')
        self.run_hive('role', *self.DESK_ROLE, self_id='next-0006')
        self.assertEqual(self.addressed(sock, 'after the claim')['action'], 'refuse',
                         'still refused once the successor has run `role`')
        # The sender writes to the holder itself: sent as addressed, and logged with its own first line.
        self.assertEqual(self.addressed('desk-next'), {'action': 'keep'})

    def test_a_send_that_never_happens_writes_no_reached_line(self):
        # 12-11 15:23: desk-104's send was refused by auto mode ("gave no verdict"); the log read
        # "NOT delivered: [… it reached kit-lead-101, who holds that role now.]".
        self.run_hive('sent', '--to', 'desk-next', '--undelivered', stdin='[new job] e1211-36: close the 23\nmore',
                      self_id='peer-0002')
        last = self.log()[-1]
        self.assertEqual((last['dir'], last.get('undelivered'), last['first']), ('out', True, '[new job] e1211-36: close the 23'))
        self.assertNotIn('was', last)
        printed = self.run_hive('log', '--hours', '1')
        self.assertIn('work-bb → desk-next  NOT delivered: [new job] e1211-36: close the 23', printed)
        self.assertNotIn('reached', printed)
        self.assertNotIn('redirected', [r['dir'] for r in self.log()])

    def test_the_old_redirect_records_print_as_what_they_were(self):
        note = ('[session hive: this was sent to kit-lead-100, who handed its kit-lead role for runner to kit-lead-101; '
                'it reached kit-lead-101, who holds that role now.]')
        now = time.time()
        self.add_log({'at': now - 30, 'dir': 'out', 'from': 'desk-104', 'fromId': 'd', 'to': 'kit-lead-101', 'first': note,
                      'undelivered': True, 'was': 'kit-lead-100'})                       # 0.33.0, the 15:23 record
        self.add_log({'at': now - 20, 'dir': 'out', 'from': 'builder-nt', 'fromId': 'n', 'to': 'kit-lead-99',
                      'first': note.replace('100', '98').replace('101', '99')})          # before 0.33.0
        self.add_log({'at': now - 20, 'dir': 'redirected', 'from': 'builder-nt', 'fromId': 'n', 'to': 'kit-lead-99',
                      'was': 'kit-lead-98', 'first': '(12nt) design'})                   # logged when decided
        self.add_log({'at': now - 10, 'dir': 'redirected', 'from': 'builder-x', 'to': 'kit-lead-99', 'toId': 'k99',
                      'was': 'kit-lead-98', 'first': 'arrived'})                         # 0.33.0, logged on arrival
        printed = self.run_hive('log', '--hours', '1')
        self.assertIn("desk-104 → kit-lead-101  NOT delivered (addressed to kit-lead-100; a redirect to kit-lead-101): "
                      "(the message's own first line was not kept)", printed)
        self.assertIn('builder-nt → kit-lead-99  redirect tried, arrival not recorded (addressed to kit-lead-98; a '
                      'redirect to kit-lead-99)', printed)
        self.assertIn('builder-nt → kit-lead-99  redirect tried, arrival not recorded (addressed to kit-lead-98): (12nt) design', printed)
        self.assertIn('builder-x → kit-lead-99  redirected (addressed to kit-lead-98): arrived', printed)
        self.assertNotIn('it reached', printed)

    def test_a_handoff_note_a_session_holding_the_role_or_its_own_message_goes_as_addressed(self):
        self.desk_handoff()
        sock = f'uds:/run/user/x/{os.getpid()}.sock'
        before = len(self.log())
        self.assertEqual(self.addressed(sock, 'Thread moved: the merge → desk-next')['action'], 'keep')
        self.assertEqual(self.addressed(sock, 'what was open?', self_id='next-0006')['action'], 'keep',
                         'the successor can still ask the old Desk a question')
        holder = self.addressed(f'uds:/x/{os.getppid()}.sock', 'hi', self_id='me-0001')
        self.assertEqual(holder['action'], 'keep', 'a session that never handed off gets its mail')
        self.assertEqual(len(self.log()), before, 'a message that goes as addressed logs nothing here')

    def test_a_session_still_holding_another_role_gets_its_mail(self):
        self.desk_handoff()
        self.run_hive('role', '--workspace', '/work/repo', '--area', 'runner', '--role', 'builder')
        sock = f'uds:/run/user/x/{os.getpid()}.sock'
        self.assertEqual(self.addressed(sock, 'x')['action'], 'keep')

    # --- a hand-off with no role in it: mail after the successor started goes to the successor ((12nx)(b)) ---

    def plain_handoff(self, name='work-next', sid='next-0006'):
        """work-aa, which holds no role, starts a successor that is live."""
        self.assertEqual(self.spawn(name, '--successor')['action'], 'started')
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, sid, name, '/work/repo')

    def test_a_message_to_a_session_whose_successor_started_is_refused_naming_the_successor(self):
        self.plain_handoff()
        kid = self.children_file()[0]
        self.assertEqual((kid['successorOf'], kid['successorOfId'], kid.get('handoff')), ('work-aa', 'me-0001', True))
        v = self.addressed('work-aa', '(12nt) design for your word')
        self.assertEqual((v['action'], v['holder']), ('refuse', 'work-next'))
        self.assertIn('Not sent: work-aa handed its work to work-next, who carries it now. Nothing reached work-aa or '
                      'work-next. Send this same message to work-next.', v['message'])
        last = self.log()[-1]
        self.assertEqual((last['dir'], last['to'], last.get('undelivered'), last.get('holder'), last['first']),
                         ('out', 'work-aa', True, 'work-next', '(12nt) design for your word'))
        self.assertEqual(self.addressed('work-aa', 'what was open?', self_id='next-0006'), {'action': 'keep'},
                         'its successor can still ask it')
        self.assertEqual(self.addressed('work-aa', 'Thread moved: the merge → work-next'), {'action': 'keep'})
        self.assertEqual(self.addressed('work-next'), {'action': 'keep'}, 'the successor gets its own mail')

    def test_debrief_names_the_successor_of_a_parent_that_handed_its_work_on(self):
        self.spawn('notice drafts')
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'kid-0004', 'notice-drafts', '/work/repo')
        self.assertTrue(self.run_hive('debrief', self_id='kid-0004').startswith('work-aa  (your parent)'))
        self.plain_handoff()
        self.assertEqual(self.run_hive('debrief', self_id='kid-0004').strip(),
                         'work-next  (your parent work-aa handed its work to it)')

    def test_a_session_holding_a_role_its_plain_successor_has_not_yet_taken_is_refused_all_the_same(self):
        # A successor that is no Desk's or lead's is told to take every role its predecessor holds.
        self.run_hive('role', '--workspace', '/work/repo', '--area', 'runner', '--role', 'builder')
        self.plain_handoff()
        self.assertEqual(self.children_file()[0].get('route'), None)
        self.assertEqual(self.addressed('work-aa')['holder'], 'work-next')

    def test_a_session_the_user_went_on_typing_to_after_its_hand_off_gets_its_mail(self):
        self.plain_handoff()
        self.assertEqual(self.addressed('work-aa')['action'], 'refuse')
        iso = time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(time.time() + 60))
        self.write_transcript('me-0001', [{'type': 'user', 'timestamp': iso, 'origin': {'kind': 'human'},
                                           'message': {'role': 'user', 'content': 'one more thing here'}}])
        self.assertEqual(self.addressed('work-aa'), {'action': 'keep'})

    def test_a_new_session_under_the_name_of_one_that_handed_off_gets_its_mail(self):
        self.plain_handoff()
        self.register(os.getpid(), 'new-0009', 'work-aa', '/work/repo')   # the hand-off names me-0001
        self.assertEqual(self.addressed('work-aa'), {'action': 'keep'})

    def test_a_successor_that_is_gone_or_an_errand_started_with_a_state_file_changes_nothing(self):
        self.assertEqual(self.spawn('work-next', '--successor')['action'], 'started')   # never came up
        kids = self.children_file()
        kids[0]['at'] = time.time() - 3600
        kids.append({'name': 'side-errand', 'parent': 'work-aa', 'parentId': 'me-0001', 'at': time.time(), 'successor': False,
                     'kind': 'errand', 'state': '/x/state.md', 'successorOf': 'work-aa', 'successorOfId': 'me-0001'})
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
            json.dump(kids, f)
        self.assertEqual(self.addressed('work-aa'), {'action': 'keep'})

    def test_a_successor_still_starting_is_named_and_the_sender_told_to_try_again(self):
        self.assertEqual(self.spawn('work-next', '--successor')['action'], 'started')   # not up yet
        v = self.addressed('work-aa')
        self.assertEqual((v['action'], v['holder']), ('refuse', 'work-next'))
        self.assertIn('still starting: if it is not reachable yet, send again in a minute', v['message'])

    def held_for(self, sid, text='Question: merge 712?'):
        d = os.path.join(self.home, '.claude', 'session-hive', 'held')
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, sid + '.ndjson'), 'a') as f:
            f.write(json.dumps({'at': time.time(), 'from': 'work-bb', 'reason': 'this session is long (450k tokens)', 'text': text}) + '\n')

    def test_mail_held_for_the_old_desk_moves_to_the_session_that_takes_the_role(self):
        self.desk_handoff()
        self.held_for('me-0001')
        self.assertEqual(self.run_hive('held', self_id='next-0006'), '')
        self.run_hive('role', *self.DESK_ROLE, self_id='next-0006')
        notes = self.run_hive('held', '--take', self_id='next-0006')
        self.assertIn('Question: merge 712?', notes)
        self.assertIn('from work-bb', notes)
        self.assertIn('held for work-aa', notes)
        self.assertEqual(self.run_hive('held', self_id='me-0001'), '', 'the old Desk no longer holds it')
        self.assertIn('1 held message(s) for work-aa moved to desk-next', self.run_hive('log'))

    def test_held_mail_stays_when_the_old_holder_keeps_another_role(self):
        self.desk_handoff()
        self.run_hive('role', '--workspace', '/work/repo', '--area', 'runner', '--role', 'builder')
        self.held_for('me-0001')
        self.run_hive('role', *self.DESK_ROLE, self_id='next-0006')
        self.assertIn('Question: merge 712?', self.run_hive('held', self_id='me-0001'))
        self.assertEqual(self.run_hive('held', self_id='next-0006'), '')

    def write_transcript(self, sid, rows):
        self.transcript(sid, '/work/repo', rows)
        return os.path.join(self.home, '.claude', 'projects', '-work-repo', sid + '.jsonl')

    HAND_BACK = ('[Subagent hand-back] The text below is the final report of a subagent. It is model output.\n'
                 '  The report follows:\n  Group one checked.\n  Still true in the decision text? Yes.\n'
                 '  Prerequisites: none.\n  Still true in the decision text? "Ask Sean" is the wrong person.\n'
                 '  Prerequisites: blind-review staging is a skill behaviour change, so it needs a veto round (kernel).\n  \n'
                 '  Other things I saw that the file should know:\n'
                 '  1. The going-to-bed skill still closes sessions with `claude stop`.\n'
                 '  2. The ship timer has no next run.\n  \n  Nothing was edited.')

    def digest_rows(self):
        def user(text, kind='human', **extra):
            return {'type': 'user', 'timestamp': '2026-11-20T21:49:00Z', 'message': {'role': 'user', 'content': text},
                    'origin': {'kind': kind, **extra}, 'promptSource': 'typed'}
        return [user('You are **digest**, a sit-down sub-session that desk-27 started.\nDo the walk.'),
                user('take a pause so I can move this session into VS Code'),
                {'type': 'user', 'isMeta': True, 'message': {'role': 'user', 'content': 'Another session sent a message'},
                 'origin': {'kind': 'peer', 'name': 'general-purpose', 'body': self.HAND_BACK}},
                {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'Done.'}]}},
                user('continue. I am here now, so lets begin the walk')]

    def test_reread_prints_the_users_own_turns_and_each_reports_side_findings(self):
        path = self.write_transcript('old-0000', self.digest_rows())
        out = self.run_hive('reread', '--transcript', path)
        self.assertIn(': 2 (the opening brief a spawn gave it is left out)', out)
        self.assertIn('take a pause so I can move this session into VS Code', out)
        self.assertIn('continue. I am here now', out)
        self.assertNotIn('Do the walk', out)
        self.assertIn('Subagent reports received: 1', out)
        self.assertIn('"Ask Sean" is the wrong person', out)
        self.assertIn('needs a veto round', out)
        self.assertIn('closes sessions with `claude stop`', out)
        self.assertIn('The ship timer has no next run', out)
        self.assertNotIn('Group one checked', out)
        self.assertNotIn('Prerequisites: none', out)
        self.assertNotIn('Nothing was edited', out)

    def test_reread_prints_what_the_user_typed_while_the_session_was_busy(self):
        def queued(prompt, kind):
            return {'type': 'attachment', 'timestamp': '2026-11-20T21:52:00Z', 'attachment': {
                'type': 'queued_command', 'commandMode': 'prompt', 'prompt': prompt, 'origin': {'kind': kind}}}
        rows = self.digest_rows()
        rows[2:2] = [queued('going to bed, keep it moving', 'human'), queued('Debrief from sub-session x', 'peer'),
                     queued([{'type': 'text', 'text': 'and drop item 4'}], 'human'),
                     queued('a watch ended', 'task-notification')]
        out = self.run_hive('reread', '--transcript', self.write_transcript('old-0000', rows))
        self.assertIn(': 4 (the opening brief', out)
        self.assertLess(out.index('take a pause'), out.index('going to bed, keep it moving'))
        self.assertLess(out.index('and drop item 4'), out.index('continue. I am here now'))
        self.assertNotIn('Debrief from sub-session x', out)
        self.assertNotIn('a watch ended', out)

    def test_a_brief_given_as_a_file_is_not_left_on_the_new_sessions_stdin(self):
        brief =os.path.join(self.home, 'brief.md')
        with open(brief, 'w') as f:
            f.write('Check the release notes.')
        env = dict(os.environ, HOME=self.home, HIVE_CLAUDE=self.fake_claude())
        with open(brief) as f:
            p = subprocess.run([sys.executable, '-I', HIVE, '--self', 'me-0001', 'spawn', '--kind', 'errand',
                                '--name', 'notes'], stdin=f, capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.spawns()[0]['stdin'], '/dev/null', p.stdout)

    def test_reread_needs_a_transcript(self):
        p = self.run_hive('reread', ok=False, full=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn('no transcript to read', p.stderr)

    def test_a_successors_brief_carries_the_predecessors_transcript_and_the_reread_rule(self):
        path = self.write_transcript('me-0001', self.digest_rows())
        self.spawn('desk-next', '--successor')
        header = self.spawns()[0]['argv'][4].split('## Brief')[0]
        self.assertIn(f"work-aa's transcript is `{path}`", header)
        self.assertIn('a line in it is a pointer, so read the original turn before you repeat it to the user or act on it', header)
        self.assertIn(f'hive.py reread --transcript {path}', header)
        self.assertIn('say for each finding where it is filed, or that it is not', header)
        self.assertIn('A line about moving state (a PR, a branch, a timer, a deploy) is as old as the state file: re-check it '
                      'before telling the user', header)
        self.assertEqual(self.children_file()[0]['transcript'], path)

    def test_a_successor_with_no_found_transcript_is_still_told_the_rule(self):
        self.spawn('desk-next', '--successor')
        header = self.spawns()[0]['argv'][4].split('## Brief')[0]
        self.assertIn("work-aa's transcript was not found", header)
        self.assertIn('a line in it is a pointer', header)

    def test_a_successors_brief_carries_what_reached_its_predecessor_after_the_state_file(self):
        # kit item (12nx)(b): messages and notes for the session handing off, from its state file's write on.
        iso = lambda t: time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(t))
        now = time.time()

        def peer(at, name, body):
            return {'type': 'user', 'timestamp': iso(at), 'origin': {'kind': 'peer', 'name': name},
                    'message': {'role': 'user', 'content': 'Another Claude session sent a message:\n[session hive] From '
                                f'another session, not the user.\n\n<cross-session-message from="uds:/x.sock" '
                                f'from-name="{name}" from-mode="prompting">\n{body}\n</cross-session-message>'}}
        self.write_transcript('me-0001', [peer(now - 3600, 'builder-old', 'Old news, before the state file.'),
                                          peer(now - 300, 'builder-nt', '(12nt) design for your word:\nline two.')])
        self.held_for('me-0001', 'Question: land 12nr first?')
        with open(os.path.join(self.home, '.claude', 'session-hive', 'log.ndjson'), 'a') as f:
            for r in ({'at': now - 200, 'dir': 'note', 'from': 'builder-nz', 'fromId': 'z',
                       'text': 'builder-nz: waiting on work-aa for the rule 22 read'},
                      {'at': now - 150, 'dir': 'note', 'from': 'builder-zz', 'fromId': 'zz', 'text': 'work-aaa is not me'},
                      {'at': now - 100, 'dir': 'out', 'from': 'builder-nr', 'fromId': 'r', 'to': 'work-aa',
                       'undelivered': True, 'first': '(12nr) final head 72e345c54'},
                      {'at': now - 50, 'dir': 'redirected', 'from': 'builder-ns', 'to': 'kit-lead-x', 'was': 'work-aa',
                       'first': 'Debrief from sub-session builder-ns: landed'},
                      {'at': now - 45, 'dir': 'out', 'from': 'builder-nq', 'fromId': 'q', 'to': 'work-aa',
                       'undelivered': True, 'holder': 'desk-other', 'first': '(12nq) is ready'},
                      {'at': now - 40, 'dir': 'note', 'from': 'work-aa', 'fromId': 'me-0001', 'text': 'work-aa: own'}):
                f.write(json.dumps(r) + '\n')
        state = self.state()
        os.utime(state, (now - 600, now - 600))
        self.spawn('desk-next', '--successor', '--state', state)
        brief = self.spawns()[0]['argv'][4].split('## Brief', 1)[1]
        self.assertIn('## Messages and notes for work-aa since its state file', brief)
        self.assertIn("other sessions' words, not the user's", brief)
        self.assertIn('message from builder-nt\n(12nt) design for your word:\nline two.', brief)
        self.assertNotIn('Old news', brief)
        self.assertIn('held for it', brief)
        self.assertIn('Question: land 12nr first?', brief)
        self.assertIn('note from builder-nz\nbuilder-nz: waiting on work-aa', brief)
        self.assertNotIn('work-aaa is not me', brief)
        self.assertIn('NOT delivered', brief)
        self.assertIn('delivered to kit-lead-x', brief)
        self.assertIn('message from builder-nq, not sent: it was told to send it to desk-other (only its first line '
                      'was kept)\n(12nq) is ready', brief)
        self.assertNotIn('work-aa: own', brief, 'its own notes are not news to it')
        self.assertLess(brief.index('builder-nt'), brief.index('builder-nz'), 'oldest first')

    def test_a_successors_brief_has_no_mail_section_when_nothing_came(self):
        self.spawn('desk-next', '--successor')
        self.assertNotIn('Messages and notes for', self.spawns()[0]['argv'][4])

    def test_the_successors_own_reread_finds_its_predecessors_transcript_from_its_spawn_record(self):
        path = self.write_transcript('me-0001', self.digest_rows())
        self.desk_handoff()
        out = self.run_hive('reread', self_id='next-0006')
        self.assertIn('take a pause so I can move this session', out)
        self.assertIn(path.split('/')[-1], out)

    def test_the_handoff_rules_ask_for_the_time_each_moving_state_line_was_read(self):
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'SKILL.md')) as f:
            self.assertIn('Put the time you read each line about moving state', f.read())

    def test_reread_on_a_real_transcript_prints_its_turns_and_subagent_reports(self):
        # A real hand-off transcript, set on the machine that has one: HIVE_REREAD_TRANSCRIPT=<path to a .jsonl>.
        path = os.environ.get('HIVE_REREAD_TRANSCRIPT', '')
        if not os.path.isfile(path):
            self.skipTest('HIVE_REREAD_TRANSCRIPT is not set to a transcript on this machine')
        out = self.run_hive('reread', '--transcript', path)
        self.assertIn("# The user's own turns in", out)
        self.assertIn('(the opening brief a spawn gave it is left out)', out)
        self.assertIn('# Subagent reports received:', out)


    # --- a crew session that hands off is done, and its successor closes it (e1208-24) ---

    @staticmethod
    def iso(t):
        from datetime import datetime, timezone
        return datetime.fromtimestamp(t, timezone.utc).isoformat().replace('+00:00', 'Z')

    def reregister(self, sid, **fields):
        for f in os.listdir(self.sessions):
            path = os.path.join(self.sessions, f)
            with open(path) as fh:
                rec = json.load(fh)
            if rec.get('sessionId') == sid:
                rec.update(fields)
                with open(path, 'w') as fh:
                    json.dump(rec, fh)
                return rec
        raise AssertionError(f'{sid} is not registered')

    def mark_now(self, sid):
        """hive.py's mark_of for a session, read as the panel and close read it."""
        code = (f'import sys; sys.path.insert(0, {os.path.dirname(HIVE)!r}); import json, hive; '
                f'print(json.dumps(hive.mark_of({sid!r})))')
        p = subprocess.run([sys.executable, '-I', '-c', code], capture_output=True, text=True, timeout=30,
                           env=dict(os.environ, HOME=self.home))
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    MONITOR = staticmethod(lambda at=None: (dict(Hive.call('w1', 'Monitor', description='watch the suites', command='tail -F x'),
                                                 **({'timestamp': Hive.iso(at)} if at else {})),
                                            Hive.result('w1', 'Monitor started')))

    def test_a_task_started_before_the_sessions_current_process_is_no_longer_open(self):
        old = time.time() - 30 * 24 * 3600   # long before this test's process (me-0001's) started
        call, res = self.BG_BASH()
        self.mine(dict(call, timestamp=self.iso(old)), res)
        ticks = self.me['procStart']
        self.reregister('me-0001', procStart=None, startedAt=None)
        p = self.run_hive('done', ok=False, full=True)
        self.assertEqual(p.returncode, 1, 'neither procStart nor startedAt: the task still counts')
        self.reregister('me-0001', procStart=ticks)
        self.assertIn('ready to close', self.run_hive('done'), 'the task died with an earlier process')
        self.mine(dict(call, timestamp=self.iso(time.time())), res)   # started by this process: still open
        self.assertEqual(self.run_hive('done', ok=False, full=True).returncode, 1)

    def test_a_crew_session_that_hands_off_is_marked_done_with_a_watch_still_open(self):
        self.reregister('me-0001', name='runner-builder-a1')
        self.mine(*self.MONITOR())
        self.assertEqual(self.spawn('runner-builder-a1b', '--successor')['action'], 'started')
        m = self.marks()[-1]
        self.assertEqual((m['dir'], m['how'], m.get('handoff'), m.get('successorName')),
                         ('done', 'handed off to runner-builder-a1b', True, 'runner-builder-a1b'))

    def test_any_other_session_that_hands_off_with_a_task_open_is_not_marked_as_before(self):
        self.mine(*self.MONITOR())
        self.assertEqual(self.spawn('work-next', '--successor')['action'], 'started')
        self.assertEqual(self.marks(), [])
        self.mine()
        self.spawn('work-next-2', '--successor')
        m = self.marks()[-1]
        self.assertEqual((m['dir'], m.get('handoff')), ('done', None), 'no task open: done, with no hand-off mark')

    def test_a_crew_hand_off_mark_holds_through_later_edits_and_paused_lines(self):
        self.reregister('me-0001', name='kit-lead-1')
        self.spawn('kit-lead-2', '--successor')
        self.run_hive('work', '--what', 'an edit of state.md')
        self.run_hive('sent', '--to', 'desk-4', stdin='Paused from sub-session kit-lead-1: waiting on the merge word')
        self.assertNotIn('cleared', [m['dir'] for m in self.marks()])
        m = self.mark_now('me-0001')
        self.assertEqual((m['dir'], m['handoff']), ('done', True))

    def handed_off(self, pred_name='kit-lead-1', me_name='kit-lead-2', kind='bg', status='idle', at=None):
        """pred-0001 (pred_name), a live crew session that handed its work to me-0001 (me_name) at `at`."""
        at = at or time.time() - 120
        self.reregister('me-0001', name=me_name)
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'pred-0001', pred_name, '/work/repo')
        self.reregister('pred-0001', kind=kind, status=status, jobId='predjob1')
        os.makedirs(os.path.join(self.home, '.claude', 'session-hive'), exist_ok=True)
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
            json.dump([{'name': me_name, 'parent': pred_name, 'parentId': 'pred-0001', 'at': at, 'successor': True,
                        'state': '/work/state.md', 'successorOf': pred_name, 'successorOfId': 'pred-0001',
                        'bgId': 'me-0001'}], f)
        self.transcript('pred-0001', '/work/repo', [{'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': self.iso(at - 600),
                                                     'message': {'content': 'You are **kit-lead-1**, the successor ...'}},
                                                    *self.MONITOR(time.time() + 1)])   # after its process began: open
        return at

    def crew_turn_end(self):
        self.run_hive('turn-end', '--turn', 't1')

    def closed(self, wait=0):
        for _ in range(int(wait * 20) + 1):
            c = [x for x in self.log() if x.get('dir') == 'closed'] if os.path.exists(
                os.path.join(self.home, '.claude', 'session-hive', 'log.ndjson')) else []
            if c or not wait:
                return c
            time.sleep(0.05)
        return []

    def test_a_crew_successor_closes_the_session_it_took_over_from_at_its_turn_end(self):
        self.handed_off()
        self.crew_turn_end()
        closed = self.closed(wait=15)
        self.assertEqual(len(closed), 1)
        self.assertEqual((closed[0]['to'], closed[0]['toId'], closed[0]['from']), ('kit-lead-1', 'pred-0001', 'kit-lead-2'))
        self.assertTrue(closed[0]['as'].endswith('(handed off)'), closed[0]['as'])
        self.assertIn(['stop', 'predjob1'], [s['argv'] for s in self.spawns()])
        m = [x for x in self.marks() if x.get('fromId') == 'pred-0001']
        self.assertEqual((m[-1]['dir'], m[-1]['handoff'], m[-1]['by']), ('done', True, 'kit-lead-2'),
                         'a hand-off from before the mark gets it first')

    def test_a_crew_successor_closes_one_that_is_only_watching(self):
        self.handed_off(status='shell')
        self.crew_turn_end()
        self.assertEqual(len(self.closed(wait=15)), 1)

    def assert_left_open(self, why, wait=0.3):
        """Left open after a turn end; `wait` gives a started worker (close --handed-off) time to refuse."""
        self.crew_turn_end()
        time.sleep(wait)
        self.assertEqual(self.closed(), [], why)
        self.assertEqual([x for x in self.marks() if x.get('fromId') == 'pred-0001'], [], why)
        self.assertNotIn(['stop', 'predjob1'], [s['argv'] for s in self.spawns()], why)

    def test_the_successor_leaves_it_open_while_its_own_background_command_runs(self):
        self.handed_off()
        call, res = self.BG_BASH()
        self.transcript('pred-0001', '/work/repo', [dict(call, timestamp=self.iso(time.time())), res])
        self.assert_left_open('a background command of its own', wait=3)

    def test_a_non_crew_successor_leaves_even_a_crew_predecessor_open(self):
        self.handed_off(pred_name='kit-lead-1', me_name='desk-2')
        self.assert_left_open('the successor is no crew session', wait=3)

    def test_a_crew_successor_leaves_a_non_crew_predecessor_open(self):
        self.handed_off(pred_name='desk-1')
        self.assert_left_open('the predecessor is no crew session')

    def test_the_close_worker_checks_again_and_refuses_one_typed_to_since_the_hook_looked(self):
        at = self.handed_off()
        self.transcript('pred-0001', '/work/repo', [{'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': self.iso(at + 60),
                                                     'message': {'content': 'hold on, one more thing'}}])
        p = self.run_hive('close', '--name', 'pred-0001', '--handed-off', ok=False, full=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn('the user typed to it since the hand-off', p.stderr)
        self.assertEqual([x for x in self.marks() if x.get('fromId') == 'pred-0001'], [], 'no mark written')
        self.assertNotIn(['stop', 'predjob1'], [s['argv'] for s in self.spawns()])

    def test_a_predecessor_still_holding_the_kit_lead_role_is_closed_only_once_its_successor_takes_it(self):
        self.handed_off()
        self.run_hive('role', *self.kit_lead_role(), self_id='pred-0001')
        self.assert_left_open('it still holds the kit-lead role', wait=3)
        self.assertFalse(os.path.exists(os.path.join(self.home, '.claude', 'session-hive', 'closing', 'pred-0001')),
                         'a passing refusal takes its stamp away, so the next turn end tries again')
        self.run_hive('role', *self.kit_lead_role())   # kit-lead-2 takes it
        self.crew_turn_end()
        self.assertEqual(len(self.closed(wait=15)), 1)

    def test_a_turn_end_starts_no_second_close_within_ten_minutes_or_after_a_close(self):
        self.handed_off()
        stamps = os.path.join(self.home, '.claude', 'session-hive', 'closing')
        os.makedirs(stamps, exist_ok=True)
        open(os.path.join(stamps, 'pred-0001'), 'w').close()   # a try just now
        self.assert_left_open('tried within ten minutes', wait=1)
        os.utime(os.path.join(stamps, 'pred-0001'), (time.time() - 700, time.time() - 700))
        self.add_log({'at': time.time(), 'dir': 'closed', 'from': 'kit-lead-2', 'fromId': 'me-0001', 'workspace': '/work/repo',
                      'to': 'kit-lead-1', 'toId': 'pred-0001', 'as': 'its successor'})
        self.crew_turn_end()
        time.sleep(1)
        self.assertNotIn(['stop', 'predjob1'], [s['argv'] for s in self.spawns()], 'a close was logged already')

    def test_a_crew_leads_errand_started_with_a_state_file_is_no_hand_off(self):
        self.reregister('me-0001', name='kit-lead-1')
        self.mine(*self.MONITOR())
        self.assertEqual(self.spawn('runner-triage-9', '--kind', 'errand', '--state', self.state())['action'], 'started')
        self.assertEqual(self.marks(), [], 'no hand-off: no mark, and a watch is open')
        self.mine()
        self.spawn('runner-triage-10', '--kind', 'errand', '--state', self.state())
        self.assertEqual([m.get('handoff') for m in self.marks()], [None], 'no task open: the ordinary mark, not sticky')

    def test_a_successor_finds_the_session_it_took_over_by_name_only_within_the_crew(self):
        self.handed_off(pred_name='kit-lead-1', me_name='desk-2')
        kids = os.path.join(self.home, '.claude', 'session-hive', 'children.json')
        k = json.load(open(kids))
        k[0]['successorOfId'] = 'an-older-id'   # resumed under a new id since
        json.dump(k, open(kids, 'w'))
        self.add_log({'at': time.time(), 'dir': 'done', 'from': 'kit-lead-1', 'fromId': 'pred-0001', 'workspace': '/work/repo',
                      'how': 'handed off to desk-2', 'handoff': True})
        p = self.run_hive('close', '--name', 'kit-lead-1', ok=False, full=True)
        self.assertIn('is not a sub-session of desk-2', p.stderr, 'a non-crew caller keeps the exact id check')

    def test_close_refuses_a_crew_session_typed_to_since_its_hand_off_mark(self):
        at = self.handed_off()
        self.add_log({'at': at, 'dir': 'done', 'from': 'kit-lead-1', 'fromId': 'pred-0001', 'workspace': '/work/repo',
                      'how': 'handed off to kit-lead-2', 'handoff': True})
        self.transcript('pred-0001', '/work/repo', [{'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': self.iso(at + 60),
                                                     'message': {'content': 'wait'}}])
        p = self.run_hive('close', '--name', 'kit-lead-1', ok=False, full=True)
        self.assertIn('the user typed to it since', p.stderr)

    def test_a_close_refused_because_the_user_typed_to_it_is_never_tried_again(self):
        at = self.handed_off()
        self.transcript('pred-0001', '/work/repo', [{'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': self.iso(at + 60),
                                                     'message': {'content': 'one more thing'}}])
        self.crew_turn_end()
        stamp = os.path.join(self.home, '.claude', 'session-hive', 'closing', 'pred-0001')
        for _ in range(100):
            try:
                if json.load(open(stamp)).get('for good'):
                    break
            except (OSError, ValueError):
                pass
            time.sleep(0.05)
        else:
            self.fail('no stamp for good')
        os.utime(stamp, (time.time() - 3600, time.time() - 3600))
        self.transcript('pred-0001', '/work/repo', [*self.MONITOR(time.time() + 1)])   # even with the turn gone
        self.assert_left_open('typed to once: never closed for the user', wait=2)

    WAKE_ROW = staticmethod(lambda at: {'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': Hive.iso(at),
                                        'message': {'content': '[session hive] Claude Code retired this session '
                                                               '(kit-lead-1) after an hour at its prompt, and a message '
                                                               'from kit-lead-9 woke it: you carry on.'}})

    def test_the_hives_own_prompts_are_not_the_user_typing_and_a_typed_turn_still_is(self):
        at = self.handed_off()
        hive_rows = [self.WAKE_ROW(at + 60)] + [
            {'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': self.iso(at + 70), 'message': {'content': t}}
            for t in ('You are **kit-lead-1**, the successor that kit-lead-0 started to carry on its work.',
                      '[keep going] the lock is free', '[new job] build the poses (e1107-40)',
                      '<cross-session-message from="kit-lead-9">Question: x?</cross-session-message>',
                      '<task-notification>\n<task-id>b1</task-id></task-notification>')]
        self.transcript('pred-0001', '/work/repo', hive_rows)
        p = self.run_hive('close', '--name', 'pred-0001', '--handed-off', ok=False, full=True)
        self.assertNotIn('typed', p.stderr, 'a wake, a brief, a note: none is the user typing')
        self.transcript('pred-0001', '/work/repo', hive_rows + [
            {'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': self.iso(at + 90), 'message': {'content': 'hold on'}}])
        p = self.run_hive('close', '--name', 'pred-0001', '--handed-off', ok=False, full=True)
        self.assertIn('the user typed to it since the hand-off', p.stderr)

    def test_a_session_woken_after_its_hand_off_is_still_closed(self):
        at = self.handed_off()
        self.transcript('pred-0001', '/work/repo', [self.WAKE_ROW(at + 60)])
        self.crew_turn_end()
        self.assertEqual(len(self.closed(wait=15)), 1)

    def test_a_for_good_stamp_from_before_the_wake_fix_is_checked_again_once(self):
        at = self.handed_off()
        self.transcript('pred-0001', '/work/repo', [self.WAKE_ROW(at + 60)])
        stamps = os.path.join(self.home, '.claude', 'session-hive', 'closing')
        os.makedirs(stamps, exist_ok=True)
        stamp = os.path.join(stamps, 'pred-0001')
        with open(stamp, 'w') as f:   # as 0.27.0 wrote it from the wake's prompt
            json.dump({'at': time.time() - 3600, 'for good': True, 'why': 'the user typed to it'}, f)
        os.utime(stamp, (time.time() - 3600, time.time() - 3600))
        self.crew_turn_end()
        self.assertEqual(len(self.closed(wait=15)), 1)

    def test_reread_leaves_out_the_prompt_a_wake_gave(self):
        rows = self.digest_rows() + [self.WAKE_ROW(time.time())]
        out = self.run_hive('reread', '--transcript', self.write_transcript('old-0000', rows))
        self.assertNotIn('Claude Code retired this session', out)
        self.assertIn('1 prompt(s) the hive wrote, such as a wake, left out', out)

    def test_a_crew_hand_off_with_a_real_command_still_running_is_not_marked_at_the_spawn(self):
        self.reregister('me-0001', name='runner-builder-a1')
        self.mine(*self.MONITOR(), *self.BG_BASH())
        self.assertEqual(self.spawn('runner-builder-a1b', '--successor')['action'], 'started')
        self.assertEqual(self.marks(), [], 'the bulk close could otherwise stop the running command')

    def test_a_task_counts_as_dead_only_when_it_began_before_both_the_registry_start_and_the_boot_clock_start(self):
        fake = os.path.join(self.home, 'proc-stat')
        with open('/proc/stat') as f:
            real = f.read()
        btime = int(re.search(r'^btime (\d+)', real, re.M).group(1))
        with open(fake, 'w') as f:   # WSL stepped the clock forward after the host slept: the process reads 2 h later
            f.write(re.sub(r'^btime \d+', f'btime {btime + 7200}', real, flags=re.M))
        self.reregister('me-0001', startedAt=int((time.time() - 120) * 1000))
        call, res = self.BG_BASH()
        self.mine(dict(call, timestamp=self.iso(time.time() - 60)), res)   # after startedAt, before the drifted start
        p = self.run_hive('done', ok=False, full=True, env_extra={'HIVE_PROC_STAT': fake})
        self.assertEqual(p.returncode, 1, 'still open: a live suite must not read as dead')
        self.mine(dict(call, timestamp=self.iso(time.time() - 3600)), res)   # before both
        self.assertIn('ready to close', self.run_hive('done', env_extra={'HIVE_PROC_STAT': fake}))

    def test_the_close_worker_waits_while_the_predecessors_transcript_cannot_be_read(self):
        self.handed_off()
        os.remove(os.path.join(self.home, '.claude', 'projects', '-work-repo', 'pred-0001.jsonl'))
        p = self.run_hive('close', '--name', 'pred-0001', '--handed-off', ok=False, full=True)
        self.assertIn("its transcript can't be read", p.stderr)
        self.assertEqual([x for x in self.marks() if x.get('fromId') == 'pred-0001'], [], 'no mark written')
        self.assertNotIn(['stop', 'predjob1'], [s['argv'] for s in self.spawns()])

    def test_a_crew_errand_started_with_a_state_file_cannot_close_its_lead_by_name(self):
        self.handed_off(pred_name='kit-lead-1', me_name='runner-triage-2')
        kids = os.path.join(self.home, '.claude', 'session-hive', 'children.json')
        k = json.load(open(kids))
        k[0].update(successor=False, successorOfId='an-older-id')   # an errand of the lead's, not its successor
        json.dump(k, open(kids, 'w'))
        self.add_log({'at': time.time(), 'dir': 'done', 'from': 'kit-lead-1', 'fromId': 'pred-0001', 'workspace': '/work/repo',
                      'how': 'handed off to kit-lead-9', 'handoff': True})
        p = self.run_hive('close', '--name', 'kit-lead-1', ok=False, full=True)
        self.assertIn('is not a sub-session of runner-triage-2', p.stderr)

    def test_the_successor_leaves_a_vs_code_session_open(self):
        self.handed_off(kind='interactive')
        self.assert_left_open('a VS Code tab')

    def test_the_successor_leaves_it_open_while_it_is_on_screen(self):
        self.handed_off()
        trail = os.path.join(self.home, '.claude', 'session-trail')
        os.makedirs(trail, exist_ok=True)
        with open(os.path.join(trail, 'pred-0001.json'), 'w') as f:
            json.dump({'sessionId': 'pred-0001', 'shown': True, 'shownAt': int(time.time() * 1000)}, f)
        self.assert_left_open('on screen')


class Asleep(unittest.TestCase):
    """Background sessions Claude Code's daemon retired after an hour at their prompt: listed, and woken by a message.
    Borrows Hive's fixtures, not its tests."""
    register, transcript, fake_claude, spawns, run_hive, log, snapshot, add_log = (
        Hive.register, Hive.transcript, Hive.fake_claude, Hive.spawns, Hive.run_hive, Hive.log, Hive.snapshot, Hive.add_log)
    kit_lead_role, grown_to, crew = Hive.kit_lead_role, Hive.grown_to, Hive.crew

    def setUp(self):
        Hive.setUp(self)
        self.repo = os.path.join(self.home, 'repo')
        os.makedirs(self.repo)

    def iso(self, t):
        return time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(t))

    def job(self, name, short, state='done', needs='', at=None, lines=None, created=None, cwd=None, head=()):
        """A retired background job: its state.json and transcript, as Claude Code's daemon leaves them."""
        at = at or time.time() - 4000
        sid = short + '-1111-2222-3333-444455556666'
        recs = list(head) + [{'type': 'permission-mode', 'permissionMode': 'auto', 'sessionId': sid}] + (lines or [
            {'type': 'assistant', 'timestamp': self.iso(at), 'message': {'content': [{'type': 'text', 'text': 'Waiting on a lock.'}],
                                                                       'usage': {'input_tokens': 1000, 'cache_read_input_tokens': 40000}}}])
        self.transcript(sid, cwd or self.repo, recs)
        d = os.path.join(self.home, '.claude', 'jobs', short)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, 'state.json'), 'w') as f:
            json.dump({'state': state, 'needs': needs, 'sessionId': sid, 'name': name, 'cwd': cwd or self.repo,
                       'updatedAt': self.iso(at), 'createdAt': self.iso(created or at - 600),
                       'respawnFlags': ['-n', name, '--model', 'opus'], 'providerEnv': {'AWS_PROFILE': 'dev', 'CLAUDE_BG_SESSION_CREDENTIAL': 'x'},
                       'linkScanPath': os.path.join(self.home, '.claude', 'projects', '-work-repo', sid + '.jsonl')}, f)
        return sid

    def wake(self, to, text='Debrief from sub-session kid: landed, 12 tests pass', usage=None, env=None):
        extra = ('--usage', str(usage)) if usage is not None else ()
        return json.loads(self.run_hive('wake', '--to', to, *extra, stdin=text, env_extra=env))

    # --- the list ---

    def test_peers_lists_a_session_retired_while_idle_from_the_panels_list(self):
        sid = self.job('desk-34', 'd8dd355a')
        self.job('stopped-one', 'eeee0001', state='stopped')
        self.job('esc-one', 'eeee0002', lines=[{'type': 'user', 'message': {'content': '[Request interrupted by user]'}}])
        self.snapshot([{'id': sid, 'name': 'Desk 34', 'cwd': '/work/repo', 'state': 'asleep', 'retired': 'idle'},
                       {'id': 'eeee0001-1111-2222-3333-444455556666', 'cwd': '/work/repo', 'retired': 'idle'},
                       {'id': 'eeee0002-1111-2222-3333-444455556666', 'cwd': '/work/repo', 'retired': 'idle'}])
        out = self.run_hive('peers')
        self.assertIn('Asleep, idle', out)
        self.assertIn('desk-34', out.split('Asleep, idle')[1])
        self.assertNotIn('stopped-one', out, 'claude stop ended it on purpose')
        self.assertNotIn('esc-one', out, 'the user interrupted it')

    def test_peers_leaves_out_a_retired_sub_session_that_sent_its_final_debrief(self):
        sid = self.job('kid-done', 'cafe0002')
        self.job('kid-busy', 'cafe0003')
        with open(self._mk_children(), 'w') as f:
            json.dump([{'name': n, 'parent': 'work-aa', 'bgId': b, 'at': time.time(), 'cwd': '/work/repo'}
                       for n, b in (('kid-done', 'cafe0002'), ('kid-busy', 'cafe0003'))], f)
        self.add_log({'at': time.time() - 4100, 'dir': 'done', 'from': 'kid-done', 'fromId': sid})
        out = self.run_hive('peers')
        self.assertIn('kid-busy', out)
        self.assertNotIn('kid-done', out, 'finished: it waits to be closed, not for messages')

    def test_peers_leaves_out_a_retired_session_resumed_as_a_new_job(self):
        old = self.job('desk-34', 'd8dd355a')
        self.job('desk-34', '599c535b', state='working', created=time.time(),
                 head=[{'type': 'derived-from', 'v': 1, 'sessions': [{'id': old, 'via': 'fork'}]}])
        self.snapshot([{'id': old, 'cwd': '/work/repo', 'retired': 'idle'}])
        self.assertNotIn('desk-34', self.run_hive('peers'))

    # --- waking ---

    def test_a_message_to_a_retired_idle_session_resumes_it_with_the_message_as_its_prompt(self):
        sid = self.job('desk-34', 'd8dd355a')
        v = self.wake('desk-34', usage=20)
        self.assertEqual(v, {'action': 'woke', 'job': 'abcd1234'})
        (call,) = self.spawns()
        argv = call['argv']
        self.assertEqual(argv[:3], ['--bg', '--resume', sid])
        self.assertEqual(argv[3:9], ['-n', 'desk-34', '--model', 'opus', '--permission-mode', 'auto'])
        self.assertEqual(call['cwd'], self.repo)
        prompt = argv[argv.index('--') + 1]
        self.assertIn('Claude Code retired this session (desk-34) after an hour at its prompt', prompt)
        self.assertIn('a message from work-aa woke it', prompt)
        self.assertIn('[session hive] From another session, not the user', prompt)
        self.assertTrue(prompt.endswith('Debrief from sub-session kid: landed, 12 tests pass'))
        woke = [r for r in self.log() if r.get('dir') == 'woke']
        self.assertEqual((woke[0]['to'], woke[0]['toId'], woke[0]['job']), ('desk-34', sid, 'abcd1234'))

    def test_a_lean_session_is_woken_with_the_flags_it_started_with(self):
        sid = self.job('runner-builder-a240', 'beef0001')
        path = os.path.join(self.home, '.claude', 'jobs', 'beef0001', 'state.json')
        with open(path) as f:
            st = json.load(f)
        lean = ['--disallowedTools', 'Artifact,Workflow', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}']
        st['respawnFlags'] = ['-n', 'runner-builder-a240', *lean, '--model', 'opus']   # as Claude Code records a lean start
        with open(path, 'w') as f:
            json.dump(st, f)
        self.assertEqual(self.wake('runner-builder-a240', usage=20)['action'], 'woke')
        argv = self.spawns()[-1]['argv']
        self.assertEqual(argv[:3], ['--bg', '--resume', sid])
        self.assertEqual(argv[3:14], ['-n', 'runner-builder-a240', *lean, '--model', 'opus', '--permission-mode', 'auto'])
        self.assertEqual(argv[14], '--', 'the prompt is never read as a value of a flag')
        self.assertEqual(len(argv), 16)

    def test_a_woken_session_is_told_to_take_its_role_again_and_reads_the_notes_that_waited(self):
        sid = self.job('desk-34', 'd8dd355a')
        self.add_log({'at': time.time() - 5000, 'dir': 'role', 'from': 'desk-34', 'fromId': sid,
                      'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'})
        held = os.path.join(self.home, '.claude', 'session-hive', 'held', sid + '.ndjson')
        os.makedirs(os.path.dirname(held))
        with open(held, 'w') as f:
            f.write(json.dumps({'at': time.time() - 100, 'from': 'runner-b', 'text': 'B landed.'}) + '\n')
        self.wake('desk-34')
        prompt = self.spawns()[0]['argv'][-1]
        self.assertIn('You held the desk role for hire: take it again now', prompt)
        self.assertIn("role --workspace /work/repo --area hire --role desk", prompt)
        self.assertIn('--- from runner-b ---\nB landed.', prompt)
        self.assertFalse(os.path.exists(held), 'the notes went with the wake')

    # --- a script's wake and note (--script; e1210-17 B) ---

    def as_script(self, *args, stdin='', name='landwake', **kw):
        env = {'HIVE_INBOX_SECONDS': '0.4', **kw.pop('env_extra', {})}
        return self.run_hive('--script', name, *args, self_id=None, stdin=stdin, env_extra=env, **kw)

    def hook_takes(self, sid, took):
        """The live session's inbox hook, once the message is there."""
        box = os.path.join(self.home, '.claude', 'session-hive', 'inbox', sid + '.ndjson')
        until = time.time() + 15
        while not os.path.exists(box) and time.time() < until:
            time.sleep(0.02)
        took.append(self.run_hive('inbox', self_id=sid))

    def test_a_scripts_wake_reaches_a_live_session_once(self):
        took = []
        t = threading.Thread(target=self.hook_takes, args=('peer-0002', took))
        t.start()
        v = json.loads(self.as_script('wake', '--to', 'work-bb', stdin='D598 landed.', env_extra={'HIVE_INBOX_SECONDS': '20'}))
        t.join()
        self.assertEqual(v, {'action': 'woke', 'job': 'peer-000'})
        self.assertEqual(took[0].count('D598 landed.'), 1)
        self.assertIn('<cross-session-message from-name="landwake">', took[0])
        self.assertEqual(self.run_hive('inbox', self_id='peer-0002').strip(), '')
        self.assertEqual(self.run_hive('held', '--take', self_id='peer-0002'), '', 'one copy')
        self.assertEqual(self.spawns(), [], 'nothing is resumed')
        self.assertEqual([(r['from'], r['to'], r['action']) for r in self.log() if r['dir'] == 'in'],
                         [('landwake', 'work-bb', 'deliver')])

    def test_a_scripts_wake_not_picked_up_waits_once(self):
        self.assertEqual(json.loads(self.as_script('wake', '--to', 'work-bb', stdin='D598 landed.'))['action'], 'hold')
        self.assertEqual(self.run_hive('held', '--take', self_id='peer-0002').count('D598 landed.'), 1)
        self.assertEqual(self.run_hive('held', '--take', self_id='peer-0002'), '')

    def test_the_send_hooks_wake_of_a_live_session_still_says_none_and_leaves_nothing(self):
        self.assertEqual(self.wake('work-bb'), {'action': 'none'})
        self.assertEqual(self.run_hive('inbox', self_id='peer-0002').strip(), '')
        self.assertEqual(self.run_hive('held', '--take', self_id='peer-0002'), '')

    def test_a_scripts_wake_meets_the_holds_of_any_message(self):
        self.snapshot([{'id': 'peer-0002', 'parked': True}])
        self.assertIn('parked', json.loads(self.as_script('wake', '--to', 'work-bb', stdin='x'))['reason'])
        self.snapshot([])
        long = [{'type': 'assistant', 'message': {'content': [], 'usage': {'input_tokens': 450000}}}]
        self.transcript('peer-0002', '/work/repo', long)
        self.assertIn('450k', json.loads(self.as_script('wake', '--to', 'work-bb', stdin='x'))['reason'])
        self.transcript('peer-0002', '/work/repo', [])
        usage = os.path.join(self.home, '.claude', 'session-hive', 'usage')
        os.makedirs(usage, exist_ok=True)
        with open(os.path.join(usage, '.claude.json'), 'w') as f:
            json.dump({'fiveHour': 80, 'fiveHourAt': time.time()}, f)
        self.assertIn('80% used', json.loads(self.as_script('wake', '--to', 'work-bb', stdin='x'))['reason'])
        self.assertFalse(os.path.exists(os.path.join(self.home, '.claude', 'session-hive', 'inbox', 'peer-0002.ndjson')))

    def test_a_scripts_wake_still_resumes_a_retired_session_and_names_nobody_as_none(self):
        self.job('desk-34', 'd8dd355a')
        self.assertEqual(json.loads(self.as_script('wake', '--to', 'desk-34', stdin='D598 landed.')), {'action': 'woke', 'job': 'abcd1234'})
        self.assertIn('a message from landwake woke it', self.spawns()[0]['argv'][-1])
        self.assertEqual(json.loads(self.as_script('wake', '--to', 'nobody', stdin='x')), {'action': 'none'})

    def test_a_script_leaves_a_note_under_its_own_name(self):
        self.as_script('note', 'D598 landed; woke work-bb')
        n = self.log()[-1]
        self.assertEqual((n['dir'], n['from'], n['fromId'], n['workspace']), ('note', 'landwake', 'script:landwake', os.getcwd()))
        self.assertIn('note D598 landed; woke work-bb (landwake)', self.run_hive('since', '--cwd', os.getcwd()))
        self.as_script('note', 'Debrief from sub-session kid: done')
        self.assertEqual([r for r in self.log() if r['dir'] == 'done'], [], 'a script marks nobody')

    def test_script_is_refused_where_it_could_pass_for_a_session(self):
        for name, args in (('work-bb', ('note', 'x')), ('landwake', ('done',)), (' ', ('note', 'x'))):
            self.assertEqual(self.as_script(*args, name=name, ok=False, full=True).returncode, 2, (name, args))
        self.assertIn('no live session matches', self.run_hive('note', 'x', self_id='landwake', ok=False, full=True).stderr)

    def test_a_blocked_session_woken_is_told_to_ask_the_user_again(self):
        self.job('ship-day', 'aa11bb22', state='blocked', needs='#1 ship today?')
        self.wake('ship-day', 'Question: is 712 merged?')
        self.assertIn('You were waiting on the user ("#1 ship today?")', self.spawns()[0]['argv'][-1])

    def test_a_woken_sub_session_keeps_its_place(self):
        self.job('kid-x', 'cafe0001')
        os.makedirs(os.path.join(self.home, '.claude', 'session-hive'), exist_ok=True)
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
            json.dump([{'name': 'kid-x', 'parent': 'work-aa', 'bgId': 'cafe0001', 'at': time.time()}], f)
        self.wake('kid-x', 'Question: which branch?')
        kids = json.load(open(os.path.join(self.home, '.claude', 'session-hive', 'children.json')))
        self.assertEqual((kids[0]['bgId'], kids[0]['wokeFrom']), ('abcd1234', ['cafe0001']))

    def test_two_messages_start_it_once(self):
        self.job('desk-34', 'd8dd355a')
        self.assertEqual(self.wake('desk-34')['action'], 'woke')
        v = self.wake('desk-34', 'Question: second?', env={'HIVE_WAKE_LIVE_SECONDS': '1'})
        self.assertEqual(v['action'], 'hold')
        self.assertIn('another message is waking it', v['reason'])
        self.assertEqual(len(self.spawns()), 1)

    def test_a_second_message_goes_through_once_the_woken_session_is_up(self):
        self.job('desk-34', 'd8dd355a')
        self.wake('desk-34')
        p = subprocess.Popen(['sleep', '30'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'abcd1234-new', 'desk-34', self.repo)
        self.assertEqual(self.wake('desk-34', 'Question: second?')['action'], 'none', 'live again: sent as addressed')

    def test_wake_limits_hold_the_message_for_it(self):
        sid = self.job('parked-one', 'aaaa0001')
        self.snapshot([{'id': sid, 'parked': True}])
        self.assertIn('parked in the panel', self.wake('parked-one')['reason'])
        self.job('busy-window', 'aaaa0002')
        self.assertIn('80% used', self.wake('busy-window', 'Question: x?', usage=80)['reason'])
        big = [{'type': 'assistant', 'timestamp': self.iso(time.time() - 4000),
                'message': {'content': [{'type': 'text', 'text': 'x'}], 'usage': {'cache_read_input_tokens': 450000}}}]
        self.job('long-one', 'aaaa0003', lines=big)
        self.assertIn('long (450k tokens)', self.wake('long-one')['reason'])
        self.assertEqual(self.spawns(), [])
        notes = self.run_hive('held', self_id=sid)   # opened later, it reads the message
        self.assertIn('Debrief from sub-session kid', notes)
        self.assertEqual(self.wake('long-one', '[keep going] the lock is free')['action'], 'woke', "can't wait: as receive")

    def test_a_session_is_woken_at_most_twice_a_day(self):
        self.job('desk-34', 'd8dd355a')
        wakes = os.path.join(self.home, '.claude', 'session-hive', 'wakes.ndjson')
        os.makedirs(os.path.dirname(wakes), exist_ok=True)
        with open(wakes, 'w') as f:
            for ago in (5000, 3000):
                f.write(json.dumps({'at': time.time() - ago, 'name': 'desk-34', 'sessionId': 'older', 'by': 'auto-resume'}) + '\n')
        v = self.wake('desk-34')
        self.assertEqual(v['action'], 'hold')
        self.assertIn('woken 2 times in 24 hours', v['reason'])

    # --- past the cap: a debrief or [new job] to a lead role's holder (e1128-03) ---

    def woken_twice(self, name, short, *role):
        """A retired session woken twice in the last day, holding (workspace, area, role) when given."""
        sid = self.job(name, short)
        wakes = os.path.join(self.home, '.claude', 'session-hive', 'wakes.ndjson')
        os.makedirs(os.path.dirname(wakes), exist_ok=True)
        with open(wakes, 'a') as f:
            for ago in (9000, 5000):
                f.write(json.dumps({'at': time.time() - ago, 'name': name, 'sessionId': sid, 'by': 'kid'}) + '\n')
        if role:
            ws, area, what = role
            self.add_log({'at': time.time() - 4900, 'dir': 'role', 'from': name, 'fromId': sid,
                          'workspace': ws, 'area': area, 'role': what})
        return sid

    def kit_lead(self, name='kit-lead-4', short='612bd3f7'):
        return self.woken_twice(name, short, os.path.join(self.home, 'hire'), 'runner', 'kit-lead')

    def test_a_debrief_wakes_a_kit_lead_already_woken_twice_and_an_ordinary_note_does_not(self):
        self.kit_lead()
        for text in ('Question: which branch?', '[keep going] the lock is free', '',
                     'Paused from sub-session kid: waiting on the lock', 'FYI\nDebrief from sub-session kid: landed'):
            v = self.wake('kit-lead-4', text)
            self.assertEqual(v['action'], 'hold', text)
            self.assertIn('woken 2 times in 24 hours', v['reason'])
        self.assertEqual(self.spawns(), [])
        self.assertEqual(self.wake('kit-lead-4')['action'], 'woke')
        prompt = self.spawns()[0]['argv'][-1]
        self.assertIn('You held the kit-lead role for runner: take it again now', prompt)
        self.assertIn('Question: which branch?', prompt, 'the notes the cap held come with the wake')

    def test_a_new_job_note_wakes_a_kit_lead_already_woken_twice(self):
        self.kit_lead()
        self.assertEqual(self.wake('kit-lead-4', '[new job] build the poses (e1107-40)')['action'], 'woke')

    def test_a_retired_lead_wakes_to_its_crew_past_the_ceiling(self):
        self.crew(over=351_000, under=349_000)
        sid = self.job('kit-lead-4', '612bd3f7')
        self.add_log({'at': time.time() + 1, 'dir': 'role', 'from': 'kit-lead-4', 'fromId': sid,
                      'workspace': os.path.join(self.home, 'hire'), 'area': 'runner', 'role': 'kit-lead'})
        self.assertEqual(self.wake('kit-lead-4')['action'], 'woke')
        self.assertIn('Past the 350k hand-off ceiling: over (351k).', self.spawns()[-1]['argv'][-1])

    def test_a_debrief_wakes_a_desk_already_woken_twice(self):
        self.woken_twice('desk-34', 'd8dd355a', '/work/repo', 'hire', 'desk')
        self.assertEqual(self.wake('desk-34')['action'], 'woke')

    def test_the_cap_holds_a_debrief_to_a_session_that_holds_no_lead_role(self):
        self.woken_twice('builder-a', 'aaaa0001', os.path.join(self.home, 'hire'), 'runner', 'builder-a')
        self.woken_twice('other-lead', 'aaaa0002', '/work/repo', 'runner', 'kit-lead')
        self.kit_lead()
        self.add_log({'at': time.time() - 100, 'dir': 'role', 'from': 'kit-lead-5', 'fromId': 'next-0006',
                      'workspace': os.path.join(self.home, 'hire'), 'area': 'runner', 'role': 'kit-lead'})
        for name in ('builder-a', 'other-lead', 'kit-lead-4'):
            self.assertIn('woken 2 times in 24 hours', self.wake(name).get('reason', ''), name)
        self.assertEqual(self.spawns(), [])

    def test_a_burst_of_debriefs_past_the_cap_starts_a_lead_once(self):
        self.kit_lead()
        self.assertEqual(self.wake('kit-lead-4')['action'], 'woke')
        v = self.wake('kit-lead-4', 'Debrief from sub-session kid-2: landed', env={'HIVE_WAKE_LIVE_SECONDS': '1'})
        self.assertEqual(v['action'], 'hold')
        self.assertIn('another message is waking it', v['reason'])
        self.assertEqual(len(self.spawns()), 1)

    def test_the_other_holds_still_hold_a_debrief_to_a_lead(self):
        sid = self.kit_lead()
        self.assertIn('80% used', self.wake('kit-lead-4', usage=80)['reason'])
        self.snapshot([{'id': sid, 'parked': True}])
        self.assertIn('parked in the panel', self.wake('kit-lead-4')['reason'])

    def test_wake_leaves_alone_what_is_not_a_retired_background_session(self):
        self.job('stopped-one', 'eeee0001', state='stopped')
        self.job('esc-one', 'eeee0002', lines=[{'type': 'user', 'message': {'content': '[Request interrupted by user]'}}])
        for to in ('stopped-one', 'esc-one', 'nobody', 'work-bb'):
            self.assertEqual(self.wake(to)['action'], 'none', to)
        self.assertEqual(self.spawns(), [])

    def test_addressed_flags_a_retired_recipient_for_the_send_hook(self):
        self.job('desk-34', 'd8dd355a')
        self.assertEqual(json.loads(self.run_hive('addressed', '--to', 'desk-34', stdin='Question: x?')),
                         {'action': 'keep', 'asleep': True})
        self.assertEqual(json.loads(self.run_hive('addressed', '--to', 'work-bb', stdin='Question: x?')), {'action': 'keep'})

    # --- a crew session the hive closed after its hand-off: its mail goes to its successor (0.27.1) ---

    def closed_crew(self, name='runner-builder-a1', short='aaaa1111', to='runner-builder-a2', closed=True):
        """A crew session that handed its work to `to` and that the hive then closed (the job retired, as 12-08's)."""
        sid = self.job(name, short)
        self.add_log({'at': time.time() - 3900, 'dir': 'done', 'from': name, 'fromId': sid, 'workspace': '/work/repo',
                      'how': f'handed off to {to}', 'handoff': True, 'successorName': to})
        if closed:
            self.add_log({'at': time.time() - 3800, 'dir': 'closed', 'from': to, 'fromId': 'x', 'workspace': '/work/repo',
                          'to': name, 'toId': sid, 'as': 'its successor (handed off)'})
        return sid

    def live(self, sid, name):
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, sid, name, self.repo)

    def redirect(self, to, text='kit-lead-78: lane A gains (12il)', self_id='me-0001'):
        return json.loads(self.run_hive('addressed', '--to', to, stdin=text, self_id=self_id))

    def test_a_message_to_a_crew_session_closed_after_its_hand_off_names_its_live_successor_and_wakes_nothing(self):
        self.closed_crew()
        self.live('succ-0002', 'runner-builder-a2')
        v = self.redirect('runner-builder-a1')
        self.assertEqual((v['action'], v['holder']), ('refuse', 'runner-builder-a2'))
        self.assertIn('Not sent: runner-builder-a1 handed its work to runner-builder-a2 and was closed; runner-builder-a2 '
                      'carries that work now', v['message'])
        self.assertIn('Send this same message to runner-builder-a2.', v['message'])
        last = self.log()[-1]
        self.assertEqual((last['dir'], last['to'], last.get('undelivered'), last.get('holder'), last['first']),
                         ('out', 'runner-builder-a1', True, 'runner-builder-a2', 'kit-lead-78: lane A gains (12il)'))
        self.assertEqual(self.spawns(), [])
        self.assertNotIn('woke', [r.get('dir') for r in self.log()])

    def test_the_refusal_follows_the_hand_offs_to_the_newest_live_session(self):
        self.closed_crew()
        self.closed_crew('runner-builder-a2', 'bbbb2222', to='runner-builder-a3')
        self.live('succ-0003', 'runner-builder-a3')
        self.assertEqual(self.redirect('runner-builder-a1')['holder'], 'runner-builder-a3')

    def test_the_refusal_names_the_holder_when_the_live_successor_has_handed_its_role_on_unmarked(self):
        # 12-11: kit-lead-100 (closed) → kit-lead-101 (live, no hand-off mark yet) → kit-lead-102 holds the role.
        hire = os.path.join(self.home, 'hire')
        self.closed_crew('kit-lead-1', 'aaaa1111', to='kit-lead-2')
        self.live('lead-0002', 'kit-lead-2')
        self.live('lead-0003', 'kit-lead-3')
        self.add_log({'at': time.time() - 3700, 'dir': 'role', 'from': 'kit-lead-2', 'fromId': 'lead-0002', 'workspace': hire,
                      'area': 'runner', 'role': 'kit-lead'})
        self.assertEqual(self.redirect('kit-lead-1')['holder'], 'kit-lead-2')
        self.add_log({'at': time.time() - 60, 'dir': 'role', 'from': 'kit-lead-3', 'fromId': 'lead-0003', 'workspace': hire,
                      'area': 'runner', 'role': 'kit-lead'})
        v = self.redirect('kit-lead-1')
        self.assertEqual(v['holder'], 'kit-lead-3')
        self.assertIn('Send this same message to kit-lead-3.', v['message'])

    def handed(self, name, of, of_id, at=None, **more):
        return {'name': name, 'parent': of, 'parentId': of_id, 'at': at or time.time() - 900, 'successor': True,
                'state': '/x/state.md', 'successorOf': of, 'successorOfId': of_id, **more}

    def test_a_live_session_whose_successor_is_asleep_has_its_mail_sent_to_the_successor_which_it_wakes(self):
        self.live('op-0001', 'ops-1')
        self.job('ops-2', 'bbbb2222')
        with open(self._mk_children(), 'w') as f:
            json.dump([self.handed('ops-2', 'ops-1', 'op-0001', bgId='bbbb2222')], f)
        v = self.redirect('ops-1')
        self.assertEqual((v['action'], v['holder']), ('refuse', 'ops-2'))
        self.assertIn('Send this same message to ops-2 (it is asleep: your message wakes it, or waits for it).', v['message'])
        self.assertEqual(self.redirect('ops-2'), {'action': 'keep', 'asleep': True}, 'sent to it, the hook asks `wake`')

    def test_mail_to_a_session_that_handed_off_twice_over_names_the_newest_live_one_down_the_chain(self):
        # ops-1 is asleep itself; ops-2 took over and handed on to ops-3, which is live.
        one = self.job('ops-1', 'aaaa1111')
        two = self.job('ops-2', 'bbbb2222')
        self.live('op-0003', 'ops-3')
        with open(self._mk_children(), 'w') as f:
            json.dump([self.handed('ops-2', 'ops-1', one, bgId='bbbb2222'), self.handed('ops-3', 'ops-2', two)], f)
        v = self.redirect('ops-1')
        self.assertEqual((v['action'], v['holder']), ('refuse', 'ops-3'))
        self.assertEqual(self.spawns(), [], 'the session that handed off is not woken')
        self.assertEqual(self.redirect('ops-2')['holder'], 'ops-3')
        self.assertEqual(self.redirect('ops-1', self_id='op-0003'), {'action': 'keep', 'asleep': True},
                         'one of its successors may still wake it with a question')

    def test_with_no_live_successor_the_message_waits_for_the_newest_and_wakes_nothing(self):
        self.closed_crew()
        succ = self.job('runner-builder-a2', 'bbbb2222')
        self.assertEqual(self.redirect('runner-builder-a1'), {'action': 'keep', 'asleep': True})
        v = self.wake('runner-builder-a1', 'kit-lead-78: lane A gains (12il)')
        self.assertEqual(v['action'], 'hold')
        self.assertIn('runner-builder-a2, who carries that work now, is not live', v['reason'])
        self.assertEqual(self.spawns(), [], 'neither the closed session nor its successor is woken')
        notes = self.run_hive('held', self_id=succ)
        self.assertIn('lane A gains (12il)', notes)
        self.assertIn('held for runner-builder-a1', notes)

    def test_a_crew_session_never_closed_and_a_closed_non_crew_one_wake_as_before(self):
        self.closed_crew(closed=False)
        self.assertEqual(self.redirect('runner-builder-a1'), {'action': 'keep', 'asleep': True})
        self.assertEqual(self.wake('runner-builder-a1')['action'], 'woke')
        sid = self.job('desk-34', 'd8dd355a')
        self.add_log({'at': time.time() - 3900, 'dir': 'done', 'from': 'desk-34', 'fromId': sid, 'how': 'debrief'})
        self.add_log({'at': time.time() - 3800, 'dir': 'closed', 'from': 'work-aa', 'to': 'desk-34', 'toId': sid})
        self.assertEqual(self.redirect('desk-34'), {'action': 'keep', 'asleep': True})
        self.assertEqual(self.wake('desk-34')['action'], 'woke')

    def test_a_message_to_a_closed_crew_session_is_refused_and_wakes_nothing(self):
        # 12-11: runner-builder-mk2, closed 15:41 after its debrief, was woken at 16:05 by another builder's FYI; it
        # dropped its ready-to-close mark and took a crew place, and the lead's next spawn was refused at the cap.
        hire = os.path.join(self.home, 'hire')
        self.add_log({'at': time.time() - 9000, 'dir': 'role', 'from': 'work-aa', 'fromId': 'me-0001', 'workspace': hire,
                      'area': 'runner', 'role': 'kit-lead'})
        sid = self.job('runner-builder-m2', 'cccc3333')
        with open(self._mk_children(), 'w') as f:
            json.dump([{'name': 'runner-builder-m2', 'parent': 'work-aa', 'parentId': 'me-0001', 'bgId': 'cccc3333',
                        'at': time.time() - 8000, 'kind': 'errand',
                        'route': {'workspace': hire, 'area': 'runner', 'role': 'kit-lead'}}], f)
        self.add_log({'at': time.time() - 3900, 'dir': 'done', 'from': 'runner-builder-m2', 'fromId': sid, 'how': 'final debrief'})
        self.assertEqual(self.redirect('runner-builder-m2', self_id='peer-0002'), {'action': 'keep', 'asleep': True},
                         'ready to close but not closed: a message still wakes it')
        self.add_log({'at': time.time() - 3800, 'dir': 'closed', 'from': 'work-aa', 'to': 'runner-builder-m2', 'toId': sid})
        v = self.redirect('runner-builder-m2', 'runner-builder-nz: my landing runs have ended', self_id='peer-0002')
        self.assertEqual((v['action'], v['holder']), ('refuse', 'work-aa'))
        self.assertIn('Not sent: runner-builder-m2 is a crew session the hive closed at ', v['message'])
        self.assertIn('Nothing reached runner-builder-m2. An FYI needs no one: drop it. If someone has to act on this, '
                      'send it to work-aa, who holds the kit-lead role for runner.', v['message'])
        self.assertIn('start the message with [new job] and the decision id', v['message'])
        last = self.log()[-1]
        self.assertEqual((last['dir'], last['to'], last.get('undelivered'), last.get('closed'), last['first']),
                         ('out', 'runner-builder-m2', True, True, 'runner-builder-nz: my landing runs have ended'))
        self.assertIn('work-bb → runner-builder-m2  NOT sent (runner-builder-m2 is closed and was not woken; work-bb was '
                      'told its lead is work-aa): runner-builder-nz: my landing runs have ended',
                      self.run_hive('log', '--hours', '1'))
        own = self.redirect('runner-builder-m2')   # its lead writing to it
        self.assertEqual(own['action'], 'refuse')
        self.assertNotIn('holder', own)
        self.assertNotIn('send it to work-aa', own['message'])
        self.assertEqual(self.spawns(), [], 'nothing was woken')
        self.assertNotIn('woke', [r.get('dir') for r in self.log()])
        self.assertEqual(self.redirect('runner-builder-m2', '[new job] e1211-36: re-cut the three'),
                         {'action': 'keep', 'asleep': True}, 'a job handed to it on purpose still wakes it')

    def test_debrief_and_who_name_a_retired_parent_as_asleep(self):
        sid = self.job('desk-34', 'd8dd355a')
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'kid-0004', 'kid-cc', '/work/repo')
        with open(self._mk_children(), 'w') as f:
            json.dump([{'name': 'kid-cc', 'parent': 'desk-34', 'parentId': sid, 'at': time.time(),
                        'route': {'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'}}], f)
        self.add_log({'at': time.time() - 5000, 'dir': 'role', 'from': 'desk-34', 'fromId': sid,
                      'workspace': '/work/repo', 'area': 'hire', 'role': 'desk'})
        out = self.run_hive('debrief', self_id='kid-0004')
        self.assertTrue(out.startswith('desk-34  (the last desk for hire; asleep'), out)
        self.assertIn('your debrief wakes it', out)
        self.assertIn('desk-34 (asleep', self.run_hive('who', '--workspace', '/work/repo', '--area', 'hire', '--role', 'desk'))

    def _mk_children(self):
        os.makedirs(os.path.join(self.home, '.claude', 'session-hive'), exist_ok=True)
        return os.path.join(self.home, '.claude', 'session-hive', 'children.json')



class CrewLogin(unittest.TestCase):
    """A crew login (e1205-42): the kit lead's crew starts on the login HIRE's chooser picks, shares the one registry
    ListAgents and SendMessage read, and is stopped, woken and told its job folder in that login's folder.
    Borrows Hive's and Asleep's fixtures, not their tests."""
    (register, transcript, fake_claude, spawns, run_hive, log, spawn, kind_flags, state, make_peer_a_child,
     kit_lead_role, children_file, kid, ready_kid, add_log, snapshot) = (
        Hive.register, Hive.transcript, Hive.fake_claude, Hive.spawns, Hive.run_hive, Hive.log, Hive.spawn,
        Hive.kind_flags, Hive.state, Hive.make_peer_a_child, Hive.kit_lead_role, Hive.children_file, Hive.kid,
        Hive.ready_kid, Hive.add_log, Hive.snapshot)
    job, iso, wake = Asleep.job, Asleep.iso, Asleep.wake
    default_kind = 'errand'

    def setUp(self):
        Hive.setUp(self)
        self.repo = os.path.join(self.home, 'repo')
        os.makedirs(self.repo)
        self.max2 = self.crew_folder()

    def crew_folder(self, name='.claude-crew-max2', linked=True):
        """A crew login folder set up as the kit sets it up: settings.json and plugins linked to ~/.claude's, and
        (`linked`) its sessions too."""
        folder = os.path.join(self.home, name)
        os.makedirs(folder, exist_ok=True)
        for part in ('settings.json', 'plugins'):
            shared = os.path.join(self.home, '.claude', part)
            if not os.path.lexists(shared):
                os.makedirs(shared) if part == 'plugins' else open(shared, 'w').write('{}')
            os.symlink(shared, os.path.join(folder, part))
        if linked:
            os.symlink(self.sessions, os.path.join(folder, 'sessions'))
        return folder

    def chooser(self, body):
        """HIRE's login chooser at its path under the test HOME, running `body`; returns the file of names it was run with."""
        path = os.path.join(self.home, 'hire', 'docs', 'pass-off', 'runner', 'kit', 'crew_login.py')
        os.makedirs(os.path.dirname(path), exist_ok=True)
        ran = os.path.join(self.home, 'chooser-ran.ndjson')
        with open(path, 'w') as f:
            f.write(f'import json, sys, time\nopen({ran!r}, "a").write(json.dumps(sys.argv[1:]) + "\\n")\n{body}\n')
        return ran

    def ran(self, path):
        try:
            with open(path) as f:
                return [json.loads(l) for l in f]
        except OSError:
            return []

    def as_kit_lead(self):
        self.make_peer_a_child()
        self.run_hive('role', *self.kit_lead_role(), self_id='peer-0002')

    # --- spawn ---

    def test_a_crew_session_starts_on_the_login_its_chooser_picks(self):
        ran = self.chooser(f'print({self.max2!r})')
        self.as_kit_lead()
        r = self.spawn('runner-builder-b300', who='peer-0002')
        self.assertEqual(r['action'], 'started', r)
        self.assertEqual(self.ran(ran), [['runner-builder-b300']])
        self.assertEqual(self.spawns()[-1]['config'], self.max2)
        self.assertEqual((r['configDir'], r['jobDir']), (self.max2, os.path.join(self.max2, 'jobs', 'abcd1234')))
        self.assertNotIn('loginNote', r)
        kid = [k for k in self.children_file() if k['name'] == 'runner-builder-b300'][0]
        self.assertEqual(kid['config'], self.max2)
        spawn = [x for x in self.log() if x.get('dir') == 'spawn'][-1]
        self.assertEqual(spawn['config'], self.max2, 'the spawn event names the folder')

    def test_a_kit_lead_successor_picks_its_login_again(self):
        ran = self.chooser(f'print({self.max2!r})')
        self.as_kit_lead()
        r = self.spawn('kit-lead-71', '--successor', who='peer-0002', brief='Carry on from the state file.')
        self.assertEqual((r['action'], r.get('configDir')), ('started', self.max2), r)
        self.assertEqual(self.ran(ran), [['kit-lead-71']])

    def test_a_chooser_that_names_no_usable_folder_leaves_the_crew_session_on_the_default_login(self):
        own = self.crew_folder('.claude-crew-max1', linked=False)
        os.makedirs(os.path.join(own, 'sessions'))
        os.symlink(os.path.join(self.home, '.claude'), os.path.join(self.home, '.claude-alias'))
        bare = os.path.join(self.home, '.claude-bare')
        os.makedirs(bare)
        os.symlink(self.sessions, os.path.join(bare, 'sessions'))
        self.as_kit_lead()
        cases = [('print("")', 'named no folder'),
                 ('print("/tmp")', 'not a ~/.claude-* folder'),
                 (f'print({os.path.join(self.home, ".claude")!r})', 'not a ~/.claude-* folder'),
                 (f'print({os.path.join(self.home, ".claude-gone")!r})', 'is not a folder of its own'),
                 (f'print({os.path.join(self.home, ".claude-alias")!r})', 'is not a folder of its own'),
                 (f'print({self.max2!r}); print({self.max2!r})', 'more than one line'),
                 ('sys.exit(3)', 'exited 3'),
                 ('time.sleep(10)', 'longer than 5 s'),
                 (f'print({bare!r})', 'so the hive would not run there'),
                 (f'print({own!r})', 'so a session there could not list or message the others')]
        for n, (body, why) in enumerate(cases):
            self.chooser(body)
            r = self.spawn(f'runner-builder-c{n}', who='peer-0002', env_extra={'CLAUDE_CONFIG_DIR': self.max2})
            self.assertEqual(r['action'], 'started', (body, r))
            self.assertIn(why, r.get('loginNote', ''), body)
            self.assertNotIn('configDir', r)
            self.assertIsNone(self.spawns()[-1]['config'], f'{body}: an inherited folder is cleared')
            self.assertEqual(r['jobDir'], os.path.join(self.home, '.claude', 'jobs', 'abcd1234'))
        self.assertFalse(os.path.islink(os.path.join(own, 'sessions')), 'a folder with its own registry is left as it is')
        self.assertIn(f'ln -s {self.sessions} {own}/sessions', r['loginNote'])

    def test_a_workspace_without_its_chooser_yet_says_nothing_about_logins(self):
        self.as_kit_lead()
        r = self.spawn('runner-builder-b302', who='peer-0002')
        self.assertEqual(r['action'], 'started')
        self.assertNotIn('loginNote', r)
        self.assertIsNone(self.spawns()[-1]['config'])

    def test_a_crew_session_that_will_not_start_on_its_login_starts_on_the_default(self):
        self.chooser(f'print({self.max2!r})')
        self.as_kit_lead()
        fake = os.path.join(self.home, 'claude-picky')
        with open(fake, 'w') as f:
            f.write(f'#!/bin/sh\nif [ -n "$CLAUDE_CONFIG_DIR" ]; then echo "Not logged in"; exit 1; fi\n'
                    f'exec {self.fake_claude()} "$@"\n')
        os.chmod(fake, 0o755)
        r = self.spawn('runner-builder-b303', who='peer-0002', env_extra={'HIVE_CLAUDE': fake})
        self.assertEqual(r['action'], 'started', r)
        self.assertNotIn('configDir', r)
        self.assertIn('Not logged in', r['loginNote'])
        self.assertIsNone(self.spawns()[-1]['config'])

    def test_a_lead_that_logs_a_debrief_as_a_note_is_not_marked(self):
        self.run_hive('note', 'Debrief from sub-session kid-cc: relayed for the record')
        self.assertFalse([x for x in self.log() if x.get('dir') == 'done'])

    def test_a_crew_folder_with_no_registry_yet_is_linked_to_the_shared_one(self):
        fresh = self.crew_folder('.claude-crew-max3', linked=False)
        self.chooser(f'print({fresh!r})')
        self.as_kit_lead()
        r = self.spawn('runner-triage-1205z', who='peer-0002')
        self.assertEqual(r.get('configDir'), fresh, r)
        link = os.path.join(fresh, 'sessions')
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.path.realpath(link), os.path.realpath(self.sessions))

    def test_a_non_crew_name_never_runs_the_chooser_and_never_inherits_a_crew_folder(self):
        ran = self.chooser(f'print({self.max2!r})')
        self.as_kit_lead()
        r = self.spawn('notes-errand', who='peer-0002', env_extra={'CLAUDE_CONFIG_DIR': self.max2})
        self.assertEqual(r['action'], 'started')
        self.assertNotIn('loginNote', r)
        self.assertIsNone(self.spawns()[-1]['config'])
        r = self.spawn('runner-builder-x1', env_extra={'CLAUDE_CONFIG_DIR': self.max2})   # work-aa holds no kit-lead role
        self.assertEqual(r['action'], 'started')
        self.assertIsNone(self.spawns()[-1]['config'])
        r = self.spawn('runner-builder-x2', '--kind', 'sit-down', who='peer-0002')   # a sit-down never starts lean
        self.assertEqual(r['action'], 'started')
        self.assertIsNone(self.spawns()[-1]['config'])
        self.assertEqual(self.ran(ran), [], 'only a crew name on the route runs it')

    def test_a_crew_session_is_told_the_job_folder_in_its_own_login(self):
        self.chooser(f'print({self.max2!r})')
        self.as_kit_lead()
        self.spawn('runner-builder-b301', who='peer-0002')
        os.makedirs(os.path.join(self.max2, 'jobs', 'abcd1234'))
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'abcd1234-5555', 'runner-builder-b301', '/work/repo')
        told = self.run_hive('peers', self_id='abcd1234-5555')
        folder = os.path.join(self.max2, 'jobs', 'abcd1234')
        self.assertIn(f'Your job folder is `{folder}`: scratch files go in `{folder}/tmp`', told)

    # --- stop, close and the debrief ---

    def crew_transcript(self, sid, folder=None):
        d = os.path.join(folder or self.max2, 'projects', '-work-repo')
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, sid + '.jsonl'), 'w') as f:
            f.write(json.dumps({'type': 'user', 'message': {'content': 'go'}}) + '\n')

    def test_close_stops_a_crew_session_in_its_own_folder(self):
        self.ready_kid(kind='bg')
        self.crew_transcript('kid-0004')
        self.run_hive('done', self_id='kid-0004')
        self.assertIn('Closed kid-cc', self.run_hive('close', '--name', 'kid-cc'))
        self.assertEqual((self.spawns()[-1]['argv'], self.spawns()[-1]['config']), (['stop', 'kidjob01'], self.max2))

    def test_close_finds_a_crew_job_by_its_folder_when_the_transcript_is_missing(self):
        self.ready_kid(kind='bg')
        os.makedirs(os.path.join(self.max2, 'jobs', 'kidjob01'))
        self.run_hive('done', self_id='kid-0004')
        self.run_hive('close', '--name', 'kid-cc')
        self.assertEqual(self.spawns()[-1]['config'], self.max2)

    def test_close_goes_by_the_folder_that_keeps_the_job_over_a_bigger_transcript_elsewhere(self):
        self.ready_kid(kind='bg')
        os.makedirs(os.path.join(self.home, '.claude', 'jobs', 'kidjob01'))
        self.crew_transcript('kid-0004')
        self.run_hive('done', self_id='kid-0004')
        self.run_hive('close', '--name', 'kid-cc')
        self.assertIsNone(self.spawns()[-1]['config'])

    def test_a_crew_lead_stops_a_default_session_in_the_default_folder(self):
        self.ready_kid(kind='bg')
        self.run_hive('done', self_id='kid-0004')
        self.run_hive('close', '--name', 'kid-cc', env_extra={'CLAUDE_CONFIG_DIR': self.max2})
        self.assertIsNone(self.spawns()[-1]['config'])

    def test_a_debrief_left_as_a_note_marks_the_session_ready_to_close(self):
        self.ready_kid(kind='bg')
        self.run_hive('note', 'Debrief from sub-session kid-cc: landed the fix; SendMessage was refused', self_id='kid-0004')
        done = [x for x in self.log() if x.get('dir') == 'done']
        self.assertEqual(done[-1]['how'], 'debrief note')
        self.assertIn('Closed kid-cc', self.run_hive('close', '--name', 'kid-cc'))

    def test_a_paused_note_marks_paused_and_a_plain_note_marks_nothing(self):
        self.ready_kid(kind='bg')
        self.run_hive('note', 'max2 reset moved to 23:59', self_id='kid-0004')
        self.assertFalse([x for x in self.log() if x.get('dir') in ('done', 'paused')])
        self.run_hive('note', 'Paused from sub-session kid-cc: waiting on the landing lock', self_id='kid-0004')
        self.assertEqual([x for x in self.log() if x.get('dir') == 'paused'][-1]['what'], 'the landing lock')
        self.assertIn('is paused, waiting on the landing lock',
                      self.run_hive('close', '--name', 'kid-cc', ok=False, full=True).stderr)

    def test_a_note_whose_first_line_is_not_a_debrief_marks_nothing(self):
        self.ready_kid(kind='bg')
        self.run_hive('note', 'Debrief from\nsub-session kid-cc: draft only', self_id='kid-0004')
        self.assertFalse([x for x in self.log() if x.get('dir') == 'done'])

    def test_a_debrief_note_is_refused_while_a_background_task_is_open(self):
        self.ready_kid(kind='bg')
        self.transcript('kid-0004', '/work/repo', [
            {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 't1', 'name': 'Bash',
                                                           'input': {'command': 'npm test', 'run_in_background': True,
                                                                     'description': 'Run the suite'}}]}},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 't1',
                                                      'content': 'Command running in background with ID: b1'}]}}])
        p = self.run_hive('note', 'Debrief from sub-session kid-cc: done', self_id='kid-0004', ok=False, full=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn('Run the suite', p.stderr)
        log = os.path.join(self.home, '.claude', 'session-hive', 'log.ndjson')
        self.assertFalse(os.path.exists(log) and [x for x in self.log() if x.get('dir') in ('note', 'done')], 'nothing written')

    # --- the usage gate and the weekly line ---

    def crew_job(self, name, short, folder=None, link=True):
        """A retired background job kept in a crew folder: its state.json under that folder's jobs/, its transcript
        under its projects/ (`link=False`: its state names no transcript)."""
        sid = self.job(name, short)
        folder = folder or self.max2
        os.makedirs(os.path.join(folder, 'jobs'), exist_ok=True)
        os.replace(os.path.join(self.home, '.claude', 'jobs', short), os.path.join(folder, 'jobs', short))
        path = os.path.join(folder, 'jobs', short, 'state.json')
        with open(path) as f:
            st = json.load(f)
        old = st['linkScanPath']
        st['linkScanPath'] = os.path.join(folder, 'projects', '-work-repo', sid + '.jsonl')
        os.makedirs(os.path.dirname(st['linkScanPath']), exist_ok=True)
        os.replace(old, st['linkScanPath'])
        if not link:
            st.pop('linkScanPath')
        with open(path, 'w') as f:
            json.dump(st, f)
        return sid

    def test_a_crew_job_is_woken_in_the_folder_that_keeps_it_even_without_a_transcript_path(self):
        self.crew_job('runner-builder-b320', 'beef0020', link=False)
        self.assertEqual(self.wake('runner-builder-b320', usage=10)['action'], 'woke')
        self.assertEqual(self.spawns()[-1]['config'], self.max2)

    def reading(self, folder_name, five, age=0):
        d = os.path.join(self.home, '.claude', 'session-hive', 'usage')
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, folder_name + '.json'), 'w') as f:
            json.dump({'fiveHour': five, 'fiveHourAt': time.time() - age}, f)

    def test_the_senders_five_hour_reading_does_not_hold_a_session_on_another_login(self):
        self.crew_job('runner-builder-b310', 'beef0010')
        self.assertEqual(self.wake('runner-builder-b310', usage=90)['action'], 'woke')
        self.assertEqual(self.spawns()[-1]['config'], self.max2, 'resumed in its own folder')
        self.crew_job('runner-builder-b311', 'beef0011')
        self.reading('.claude-crew-max2', 88)
        v = self.wake('runner-builder-b311', usage=10)
        self.assertEqual(v['action'], 'hold')
        self.assertIn('five-hour usage window of its login (.claude-crew-max2) is 88% used', v['reason'])
        self.crew_job('runner-builder-b312', 'beef0012')
        self.reading('.claude-crew-max2', 88, age=3600)
        self.assertEqual(self.wake('runner-builder-b312', usage=90)['action'], 'woke', 'an old reading says nothing')

    def test_a_crew_sender_wakes_a_default_session_by_the_default_logins_kept_reading(self):
        crew = {'CLAUDE_CONFIG_DIR': self.max2}
        self.job('desk-40', 'dddd0040')
        self.assertEqual(self.wake('desk-40', usage=95, env=crew)['action'], 'woke', 'no reading of the default login')
        self.assertIsNone(self.spawns()[-1]['config'], "the waker's crew folder does not carry over")
        self.job('desk-41', 'dddd0041')
        self.reading('.claude', 80)
        v = self.wake('desk-41', usage=5, env=crew)
        self.assertEqual(v['action'], 'hold')
        self.assertIn('of its login (.claude) is 80% used', v['reason'])
        self.job('desk-42', 'dddd0042')
        self.assertEqual(self.wake('desk-42', usage=80)['action'], 'hold', 'same login: the sender\'s own reading, as before')

    def test_a_reading_is_kept_for_the_login_it_came_from(self):
        self.run_hive('receive', '--from', 'work-bb', '--usage', '42', stdin='hi',
                      env_extra={'CLAUDE_CONFIG_DIR': self.max2})
        with open(os.path.join(self.home, '.claude', 'session-hive', 'usage', '.claude-crew-max2.json')) as f:
            self.assertEqual(json.load(f)['fiveHour'], 42)

    def test_a_crew_session_is_told_whose_weekly_reading_it_sees(self):
        crew = {'CLAUDE_CONFIG_DIR': self.max2}
        told = self.run_hive('peers', '--week', '40', env_extra=crew)
        self.assertIn('This session runs on the login in `~/.claude-crew-max2`: its weekly usage window is 40% used.', told)
        self.assertIn('no weekly usage reading for it yet', self.run_hive('peers', env_extra=crew))
        plain = self.run_hive('peers', '--week', '40')
        self.assertNotIn('weekly usage', plain, 'the default login says nothing under the warning line')
        self.assertIn('The weekly usage window is 80% used', self.run_hive('peers', '--week', '80'))
        self.assertIn('its weekly usage window is 80% used: keep messages to other sessions to what matters.',
                      self.run_hive('peers', '--week', '80', env_extra=crew))

    def test_a_crew_session_found_by_its_transcript_when_its_environment_says_nothing(self):
        self.crew_transcript('me-0001')
        self.assertIn('runs on the login in `~/.claude-crew-max2`', self.run_hive('peers', '--week', '12'))

    def test_the_sessions_environment_names_its_login_over_a_transcript_copy_elsewhere(self):
        self.crew_transcript('me-0001')
        max1 = self.crew_folder('.claude-crew-max1')
        told = self.run_hive('peers', '--week', '12', env_extra={'CLAUDE_CONFIG_DIR': max1})
        self.assertIn('runs on the login in `~/.claude-crew-max1`', told)

    # --- role ---

    def test_role_says_what_it_recorded(self):
        out = self.run_hive('role', *self.kit_lead_role())
        self.assertEqual(out.strip(), f"work-aa holds the kit-lead role for runner in {os.path.join(self.home, 'hire')}.")



class CrewPileup(unittest.TestCase):
    """The crew pile-up release (e1210-16, e1210-17): the kit lead's live crew is capped, its hand-off names every
    crew session nobody closed (A), a pause names the landing it waits for (B), an asleep finished session closes (C),
    and one whose login expired says so (D). Borrows Hive's and Asleep's fixtures."""
    register, transcript, fake_claude, spawns, run_hive, log, add_log, closed = (
        Hive.register, Hive.transcript, Hive.fake_claude, Hive.spawns, Hive.run_hive, Hive.log, Hive.add_log, Hive.closed)
    kit_lead_role, state, spawn, kind_flags, default_kind = (
        Hive.kit_lead_role, Hive.state, Hive.spawn, Hive.kind_flags, Hive.default_kind)
    job, iso = Asleep.job, Asleep.iso

    def setUp(self):
        Hive.setUp(self)
        self.repo = os.path.join(self.home, 'repo')
        os.makedirs(self.repo)
        self.route = {'workspace': os.path.join(self.home, 'hire'), 'area': 'runner', 'role': 'kit-lead'}
        self.kids = []
        self.run_hive('role', *self.kit_lead_role())   # work-aa (me-0001) leads the kit's crew

    def kid(self, name, **fields):
        self.kids.append({'name': name, 'parent': 'work-aa', 'parentId': 'me-0001', 'at': time.time() - 5000,
                          'cwd': '/work/repo', 'route': self.route, 'kind': 'errand', 'successor': False, **fields})
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
            json.dump(self.kids, f)

    def mark(self, name, sid, kind, **more):
        self.add_log({'at': time.time() - 3900, 'dir': kind, 'from': name, 'fromId': sid, **more})

    def live_crew(self, name, mark=None, lines=None):
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.procs = {**getattr(self, 'procs', {}), name: p}
        sid = f'{name}-sid'
        self.register(p.pid, sid, name, '/work/repo')
        if lines:
            self.transcript(sid, '/work/repo', lines)
        self.kid(name, sessionId=sid)
        if mark:
            self.mark(name, sid, mark)
        return sid

    def asleep_crew(self, name, short, mark=None, state='done', lines=None, **more):
        sid = self.job(name, short, state=state, lines=lines)
        self.kid(name, bgId=short)
        if mark:
            self.mark(name, sid, mark, **more)
        return sid

    def logged_out(self):
        return [{'type': 'assistant', 'timestamp': self.iso(time.time() - 4000), 'isApiErrorMessage': True,
                 'apiErrorStatus': 401, 'error': 'authentication_failed', 'message': {'role': 'assistant', 'content': [
                     {'type': 'text', 'text': 'Please run /login · API Error: 401 OAuth access token has expired.'}]}}]

    def names(self, *names):
        return self.state('# State\nWhere things stand: ' + ', '.join(names) + '.\n\n## How we work\n- Plain words.\n\n'
                          'skills in use: none\n', name=f'state-{len(names)}-{time.time()}.md')

    # --- the cap (e1210-16) ---

    def test_the_kit_leads_seventh_live_crew_start_is_refused_naming_the_six_and_a_close_frees_a_place(self):
        for i in range(5):
            self.live_crew(f'runner-builder-c{i}')
        self.live_crew('runner-triage-t1', mark='done')
        self.asleep_crew('runner-builder-zz', 'aaaa0001')
        r = self.spawn('runner-builder-c7')
        self.assertEqual(r['action'], 'refused')
        self.assertIn('runs at most 6 live crew sessions at once (e1210-16', r['reason'])
        self.assertIn('runner-builder-c0, runner-builder-c1, runner-builder-c2, runner-builder-c3, runner-builder-c4, '
                      'runner-triage-t1 (ready to close)', r['reason'])
        self.assertNotIn('runner-builder-zz', r['reason'], 'an asleep one holds no place')
        self.assertEqual(self.spawns(), [], 'nothing launched')
        self.assertIn('Closed runner-triage-t1', self.run_hive('close', '--name', 'runner-triage-t1'))
        self.procs['runner-triage-t1'].wait(10)   # reaped: a stopped session leaves the registry
        self.assertEqual(self.spawn('runner-builder-c7')['action'], 'started', 'the close freed its place')

    def test_with_any_session_free_to_start_its_own_the_kit_leads_seventh_is_still_refused(self):
        """e1217-34 lets any session start a sub-session and keeps the kit lead's cap of 6 live crew."""
        self.kid('work-aa', parent='work-bb', parentId='peer-0002', route=None, sessionId='me-0001')   # a sub-session lead
        for i in range(6):
            self.live_crew(f'runner-builder-c{i}')
        r = self.spawn('runner-builder-c7')
        self.assertEqual(r['action'], 'refused')
        self.assertIn('runs at most 6 live crew sessions at once (e1210-16', r['reason'])
        r = self.spawn('helper', who='runner-builder-c0-sid')
        self.assertEqual(r['action'], 'started', "a crew session's own errand starts")
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json')) as f:
            helper = [k for k in json.load(f) if k['name'] == 'helper'][0]
        self.assertEqual((helper['parent'], helper['route']), ('runner-builder-c0', None), 'it is not the lead\'s crew')
        self.assertEqual(self.spawn('runner-builder-c8')['action'], 'refused', 'still six, the errand not counted')

    def test_the_cap_never_stops_the_leads_successor_and_a_hand_off_keeps_its_place_until_its_successor_runs(self):
        for i in range(6):
            self.live_crew(f'runner-builder-c{i}')
        r = self.spawn('kit-lead-2', '--successor', '--state', self.names(*[f'runner-builder-c{i}' for i in range(6)]))
        self.assertEqual(r['action'], 'started', "the lead's own successor")
        self.mark('runner-builder-c0', 'runner-builder-c0-sid', 'done', handoff=True, successorName='runner-builder-c0-2')
        self.assertEqual(self.spawn('runner-builder-c8')['action'], 'refused', 'handed off, its successor not up yet')
        self.live_crew('runner-builder-c0-2')
        r = self.spawn('runner-builder-c8')
        self.assertEqual(r['action'], 'refused', 'the successor holds the place now')
        self.assertIn('runner-builder-c0-2', r['reason'])
        self.assertNotIn('runner-builder-c0,', r['reason'])

    # --- A: the hand-off names every crew session nobody closed (e1210-17, 12mi) ---

    def test_a_kit_lead_state_file_leaving_out_an_unclosed_crew_session_is_refused_and_naming_it_passes(self):
        self.live_crew('runner-builder-kg')
        self.asleep_crew('runner-builder-lq', 'aaaa0002', mark='paused', what='the (12hx) landing')
        self.asleep_crew('runner-builder-r3', 'aaaa0003', mark='done')
        old = self.asleep_crew('runner-builder-old', 'aaaa0004', mark='done')
        self.add_log({'at': time.time() - 3800, 'dir': 'closed', 'from': 'work-aa', 'to': 'runner-builder-old', 'toId': old})
        self.live_crew('runner-builder-h1', mark=None)
        self.mark('runner-builder-h1', 'runner-builder-h1-sid', 'done', handoff=True, successorName='runner-builder-h2')
        r = self.spawn('kit-lead-2', '--successor', '--state', self.names('runner-builder-kg'))
        self.assertEqual(r['action'], 'refused')
        self.assertIn("the kit-lead role for runner's hand-off check refused it: the state file has no line for 2 crew "
                      'sessions the role answers for that are not closed: runner-builder-lq (asleep, paused), '
                      'runner-builder-r3 (asleep, ready to close)', r['reason'])
        for gone in ('runner-builder-old', 'runner-builder-h1', 'runner-builder-kg'):
            self.assertNotIn(gone, r['reason'])
        self.assertNotIn('kit-lead-2', [s['argv'][2] for s in self.spawns() if len(s['argv']) > 2])
        self.assertEqual(self.spawn('kit-lead-2', '--successor', '--state', self.names(
            'runner-builder-kg', 'runner-builder-lq', 'RUNNER-BUILDER-R3'))['action'], 'started', 'named, any case')

    def test_closing_a_left_out_crew_session_passes_the_hand_off_and_a_longer_name_is_not_its_name(self):
        self.asleep_crew('runner-builder-r3', 'aaaa0003', mark='done')
        r = self.spawn('kit-lead-2', '--successor', '--state', self.names('runner-builder-r3b'))
        self.assertEqual(r['action'], 'refused', 'runner-builder-r3b does not name runner-builder-r3')
        self.assertIn('Closed runner-builder-r3', self.run_hive('close', '--name', 'runner-builder-r3'))
        self.assertEqual(self.spawn('kit-lead-2', '--successor', '--state', self.names('nobody'))['action'], 'started')

    # --- B: a pause names the landing it waits for (e1210-17) ---

    def test_paused_until_a_landing_is_listed_by_waiting_on_until_new_work_clears_it(self):
        p = self.run_hive('paused', '--until', '', ok=False, full=True)
        self.assertEqual(p.returncode, 1, 'an empty --until names no landing')
        out = self.run_hive('paused', '--until', 'd598', '--what', 'the R2 stack landing')
        self.assertIn('work-aa is marked paused, waiting on the R2 stack landing: `waiting-on D598` lists it', out)
        (x,) = json.loads(self.run_hive('waiting-on', 'D598', '--json'))
        self.assertEqual((x['name'], x['sessionId'], x['where'], x['what']), ('work-aa', 'me-0001', 'live',
                                                                             'the R2 stack landing'))
        self.assertEqual(json.loads(self.run_hive('waiting-on', 'D599', '--json')), [])
        self.assertIn('work-aa (live; paused', self.run_hive('waiting-on', 'D598'))
        self.run_hive('work', '--what', 'Edit x.py')
        self.assertEqual(json.loads(self.run_hive('waiting-on', 'D598', '--json')), [], 'new work clears the pause')
        self.assertIn('No session is paused waiting on D598.', self.run_hive('waiting-on', 'D598'))

    def test_a_paused_note_ending_until_a_kit_item_is_read_as_one(self):
        self.run_hive('sent', '--to', 'kit-lead-89',
                      stdin='Paused from sub-session work-aa: waiting on the (12hx) landing, then my rebase (until (12hx))')
        (x,) = json.loads(self.run_hive('waiting-on', '(12HX)', '--json'))
        self.assertEqual((x['name'], x['to']), ('work-aa', 'kit-lead-89'))
        self.run_hive('paused', '--until', '12hy')
        (y,) = json.loads(self.run_hive('waiting-on', '12hy', '--json'))
        self.assertIn('(12hx) landing', y['what'], "a later --until keeps the note's words")
        self.assertEqual(json.loads(self.run_hive('waiting-on', '12hx', '--json')), [], 'the newer pause holds')

    def test_replay_lq_paused_on_12hx_is_named_when_12hx_lands(self):
        """lq (12-10) paused on (12hx), which landed 05:39, and nobody woke it. Paused with --until, the landing's
        `waiting-on` names it, asleep, for the landing step to wake."""
        sid = self.asleep_crew('runner-builder-lq', 'e6dd9eb6', mark='paused', until='12hx',
                               what='(12hx) landing (then my rebase and full run)', to='kit-lead-89')
        (x,) = json.loads(self.run_hive('waiting-on', '(12hx)', '--json'))
        self.assertEqual((x['name'], x['sessionId'], x['where']), ('runner-builder-lq', sid, 'asleep'))
        self.add_log({'at': time.time(), 'dir': 'closed', 'from': 'work-aa', 'to': 'runner-builder-lq', 'toId': sid})
        self.assertEqual(json.loads(self.run_hive('waiting-on', '12hx', '--json')), [], 'closed: nobody to wake')

    def test_a_woken_copy_carries_the_pause_until_it_marks_anything_of_its_own(self):
        self.asleep_crew('runner-builder-lq', 'e6dd9eb6', mark='paused', until='12hx', what='(12hx) landing')
        copy = self.job('runner-builder-lq', 'f7ee0001', created=time.time() - 3000, at=time.time() - 2900)
        (x,) = json.loads(self.run_hive('waiting-on', '12hx', '--json'))
        self.assertEqual((x['name'], x['sessionId'], x['where']), ('runner-builder-lq', copy, 'asleep'))
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, copy, 'runner-builder-lq', '/work/repo')
        self.run_hive('work', '--what', 'Edit x.py', self_id=copy)
        self.assertEqual(json.loads(self.run_hive('waiting-on', '12hx', '--json')), [], 'its new work cleared it')

    # --- C: an asleep finished session closes and leaves the job list (e1210-17) ---

    def test_close_takes_an_asleep_session_with_its_debrief_or_hand_off_and_refuses_one_without(self):
        bare = self.asleep_crew('runner-builder-b1', 'aaaa0011')
        p = self.run_hive('close', '--name', 'runner-builder-b1', ok=False, full=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn('runner-builder-b1 is asleep and not ready to close; it has sent no final debrief', p.stderr)
        done = self.asleep_crew('runner-builder-b2', 'aaaa0012', mark='done')
        handed = self.asleep_crew('runner-builder-b3', 'aaaa0013', mark='done', handoff=True,
                                  successorName='runner-builder-b4')
        self.assertIn('Closed runner-builder-b2 (its parent (asleep); it was ready to close)',
                      self.run_hive('close', '--name', 'runner-builder-b2'))
        self.assertIn('(asleep, handed off)', self.run_hive('close', '--name', 'runner-builder-b3'))
        recs = {c['toId']: c for c in self.closed()}
        self.assertEqual(set(recs), {done, handed})
        self.assertTrue(all(c['asleep'] for c in recs.values()))
        self.assertNotIn(bare, recs)
        p = self.run_hive('close', '--name', 'runner-builder-b2', ok=False, full=True)
        self.assertEqual(p.returncode, 1, 'closed once')

    def removed(self):
        return [s['argv'][1] for s in self.spawns() if s['argv'][:1] == ['rm']]

    def hours_pass(self, hours):
        """Every job, transcript and close on file moves this many hours into the past, and the sweep is due again."""
        def older(o):
            for k in ('updatedAt', 'createdAt', 'timestamp'):
                if isinstance(o.get(k), str):
                    was = datetime.datetime.fromisoformat(o[k].replace('Z', '+00:00')).timestamp()
                    o[k] = self.iso(was - hours * 3600)
            if o.get('dir') and isinstance(o.get('at'), (int, float)):
                o['at'] -= hours * 3600
            return json.dumps(o) + '\n'
        hive = os.path.join(self.home, '.claude', 'session-hive')
        for f in [os.path.join(hive, 'log.ndjson'), *glob.glob(os.path.join(self.home, '.claude', 'jobs', '*', 'state.json')),
                  *glob.glob(os.path.join(self.home, '.claude', 'projects', '*', '*-1111-2222-3333-*.jsonl'))]:
            with open(f) as fh:
                rows = [json.loads(l) for l in fh if l.strip()]
            with open(f, 'w') as fh:
                fh.write(''.join(map(older, rows)))
        for stamp in glob.glob(os.path.join(hive, 'closing', '*')):
            os.utime(stamp, (time.time() - hours * 3600,) * 2)

    def sweep(self, hours=0):
        self.hours_pass(hours)
        self.run_hive('crew-sweep')

    def stays(self):
        return [r['text'].split('its folder stays: ')[1] for r in self.log() if 'its folder stays: ' in (r.get('text') or '')]

    def test_a_closed_crew_sessions_folder_goes_a_day_after_the_close_not_at_it(self):
        self.asleep_crew('runner-builder-b2', 'aaaa0012', mark='done')
        self.asleep_crew('runner-builder-b3', 'aaaa0013', mark='done', handoff=True, successorName='runner-builder-b4')
        self.asleep_crew('runner-builder-b6', 'aaaa0016', mark='paused')   # never closed
        old = self.asleep_crew('runner-builder-b7', 'aaaa0017', mark='done')   # closed before folders went a day later
        self.add_log({'at': time.time(), 'dir': 'closed', 'from': 'work-aa', 'to': 'runner-builder-b7', 'toId': old, 'asleep': True})
        self.assertIn('Its job folder goes in a day.', self.run_hive('close', '--name', 'runner-builder-b2'))
        self.run_hive('close', '--name', 'runner-builder-b3')
        self.assertEqual(self.removed(), [], 'not at the close')
        self.sweep(hours=23)
        self.assertEqual(self.removed(), [], 'nor within a day')
        self.sweep(hours=2)
        self.assertEqual(sorted(self.removed()), ['aaaa0012', 'aaaa0013'])
        self.assertEqual(self.stays(), [])

    def test_a_day_after_the_close_a_folder_in_use_stays(self):
        for n in range(2, 6):
            self.asleep_crew(f'runner-builder-b{n}', f'aaaa001{n}', mark='done')
            self.run_hive('close', '--name', f'runner-builder-b{n}')
        self.hours_pass(25)
        inside = os.path.join(self.home, '.claude', 'jobs', 'aaaa0012', 'tmp', 'x')
        os.makedirs(inside)
        p = subprocess.Popen(['sleep', '60'], cwd=inside)
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.job('runner-builder-b3', 'aaaa0013')   # a message woke it since, and it sleeps again
        self.job('runner-builder-b4', 'aaaa0014', at=time.time() - 25 * 3600 - 4000, lines=[
            {'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': self.iso(time.time() - 90000 + 30),
             'message': {'content': 'one more thing please'}}])
        self.run_hive('crew-sweep')
        self.assertEqual(self.removed(), ['aaaa0015'])
        self.assertTrue(any(f'sleep ({p.pid}) is working inside it' in x for x in self.stays()), self.stays())

    def test_a_folder_another_session_starts_in_or_a_process_has_a_file_open_in_stays(self):
        for n in (2, 3, 4):
            self.asleep_crew(f'runner-builder-b{n}', f'aaaa001{n}', mark='done')
            os.makedirs(os.path.join(self.home, '.claude', 'jobs', f'aaaa001{n}', 'tmp', 'wt'))
            self.run_hive('close', '--name', f'runner-builder-b{n}')
        self.hours_pass(25)
        folder = lambda n: os.path.join(self.home, '.claude', 'jobs', f'aaaa001{n}', 'tmp', 'wt')
        self.job('desk-7', 'aaaa0077', cwd=folder(2))
        held = open(os.path.join(folder(3), 'out.log'), 'w')
        self.addCleanup(held.close)
        self.run_hive('crew-sweep')
        self.assertEqual(self.removed(), ['aaaa0014'])
        self.assertTrue(any('desk-7 starts in it' in x for x in self.stays()), self.stays())
        self.assertTrue(any('is working inside it' in x for x in self.stays()), self.stays())

    def test_a_broken_job_record_and_a_bare_repository_stop_only_themselves(self):
        self.asleep_crew('runner-builder-b2', 'aaaa0012', mark='done')
        self.asleep_crew('runner-builder-b3', 'aaaa0013', mark='done')
        subprocess.run(['git', 'init', '-q', '--bare', os.path.join(self.home, '.claude', 'jobs', 'aaaa0012', 'tmp', 'r.git')],
                       check=True)
        for n in (2, 3):
            self.run_hive('close', '--name', f'runner-builder-b{n}')
        self.hours_pass(25)
        broken = os.path.join(self.home, '.claude', 'jobs', '00000000')
        os.makedirs(broken)
        with open(os.path.join(broken, 'state.json'), 'w') as f:
            json.dump({'state': 'done', 'sessionId': ['x'], 'name': 'runner-builder-zz'}, f)
        self.run_hive('crew-sweep')
        self.assertEqual(self.removed(), ['aaaa0013'])
        self.assertIn('is a bare repository', self.stays()[0])

    def test_a_later_close_that_takes_no_folder_keeps_it(self):
        sid = self.asleep_crew('runner-builder-b2', 'aaaa0012', mark='done')
        self.run_hive('close', '--name', 'runner-builder-b2')
        self.add_log({'at': time.time(), 'dir': 'closed', 'from': 'work-aa', 'to': 'runner-builder-b2', 'toId': sid})
        self.sweep(hours=25)
        self.assertEqual(self.removed(), [])

    def test_a_closed_crew_session_takes_no_work_while_its_folder_stays(self):
        self.asleep_crew('runner-builder-b1', 'aaaa0011', mark='done')
        self.run_hive('close', '--name', 'runner-builder-b1')
        self.asleep_crew('runner-builder-b3', 'aaaa0013', lines=self.logged_out())
        p = self.run_hive('close', '--name', 'runner-builder-b3', '--moved-to', 'runner-builder-b1', ok=False, full=True)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.asleep_crew('runner-builder-b4', 'aaaa0014')
        self.run_hive('close', '--name', 'runner-builder-b3', '--moved-to', 'runner-builder-b4')
        self.assertFalse([l for l in self.run_hive('peers', '--all').splitlines() if 'runner-builder-b3' in l and 'login' in l])

    def test_a_folder_kept_is_said_once_and_looked_at_again_a_day_later(self):
        self.asleep_crew('runner-builder-b2', 'aaaa0012', mark='done')
        wt = os.path.join(self.home, '.claude', 'jobs', 'aaaa0012', 'tmp', 'wt')
        os.makedirs(wt)
        subprocess.run(['git', 'init', '-q', wt], check=True)
        note = os.path.join(wt, 'notes.md')
        with open(note, 'w') as f:
            f.write('not committed\n')
        self.run_hive('close', '--name', 'runner-builder-b2')
        self.sweep(hours=25)
        os.remove(note)
        self.sweep(hours=1)
        self.assertEqual(self.removed(), [], 'its tmp is not walked at every sweep')
        self.sweep(hours=24)
        self.assertEqual(self.removed(), ['aaaa0012'])
        self.assertEqual(len(self.stays()), 1)

    def test_a_day_after_the_close_a_folder_with_work_git_would_lose_stays(self):
        jobs = os.path.join(self.home, '.claude', 'jobs')
        git = ['-c', 'user.name=t', '-c', 'user.email=t@t']
        def tmp(n, *deeper):
            self.asleep_crew(f'runner-builder-b{n}', f'aaaa001{n}', mark='done')
            return os.path.join(jobs, f'aaaa001{n}', 'tmp', *deeper)
        origin = os.path.join(self.home, 'origin')
        subprocess.run(['git', 'init', '-q', origin], check=True)
        with open(os.path.join(origin, 'notes.md'), 'w') as f:
            f.write('committed\n')
        subprocess.run(['git', '-C', origin, 'add', '.'], check=True)
        subprocess.run(['git', '-C', origin, *git, 'commit', '-qm', 'x'], check=True)
        dirty, local, clean, stash = tmp(1, 'clone'), tmp(2, 'clone'), tmp(3, 'clone'), tmp(4, 'clone')
        for clone in (dirty, local, clean, stash):
            subprocess.run(['git', 'clone', '-q', origin, clone], check=True)
        for clone in (dirty, stash):
            with open(os.path.join(clone, 'notes.md'), 'a') as f:
                f.write('more\n')
        subprocess.run(['git', '-C', stash, *git, 'stash', '-q'], check=True)
        subprocess.run(['git', '-C', local, *git, 'commit', '-q', '--allow-empty', '-m', 'local only'], check=True)
        deep = tmp(5, 'a', 'b', 'c', 'd', 'e', 'wt')
        subprocess.run(['git', '-C', origin, 'worktree', 'add', '-q', '--detach', deep], check=True)
        subprocess.run(['git', '-C', deep, *git, 'commit', '-q', '--allow-empty', '-m', 'detached'], check=True)
        for n in range(1, 6):
            self.assertIn('Closed', self.run_hive('close', '--name', f'runner-builder-b{n}'))
        self.sweep(hours=25)
        self.assertEqual(self.removed(), ['aaaa0013'], 'a clean clone its origin holds goes')
        said = '\n'.join(self.stays())
        for why in ('has uncommitted changes', 'has commits no remote holds', 'has a stash',
                    'has commits on a detached HEAD no branch holds'):
            self.assertIn(why, said)

    def test_an_asleep_non_crew_session_closes_but_keeps_its_job_so_a_message_still_wakes_it(self):
        sid = self.job('desk-errand', 'aaaa0021')
        self.kids.append({'name': 'desk-errand', 'parent': 'work-aa', 'parentId': 'me-0001', 'at': time.time() - 5000,
                          'cwd': '/work/repo', 'kind': 'errand', 'bgId': 'aaaa0021', 'sessionId': sid})
        self.kid('runner-builder-x')
        self.mark('desk-errand', sid, 'done')
        out = self.run_hive('close', '--name', 'desk-errand')
        self.assertIn('Closed desk-errand', out)
        self.assertEqual([s for s in self.spawns() if s['argv'][:1] == ['rm']], [])

    def test_the_leads_turn_end_closes_its_finished_asleep_crew_and_leaves_the_rest(self):
        done = self.asleep_crew('runner-builder-b2', 'aaaa0012', mark='done')
        self.asleep_crew('runner-builder-b6', 'aaaa0016', mark='paused')
        self.live_crew('runner-builder-b7', mark='done')
        typed = [{'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': self.iso(time.time() - 3850),
                  'message': {'content': 'keep this one going please'}},
                 {'type': 'assistant', 'timestamp': self.iso(time.time() - 3800),
                  'message': {'content': [{'type': 'text', 'text': 'Will do.'}]}}]
        typed_to = self.job('runner-builder-b8', 'aaaa0018', lines=typed, at=time.time() - 3700)
        self.kid('runner-builder-b8', bgId='aaaa0018')
        self.mark('runner-builder-b8', typed_to, 'done', handoff=True, successorName='runner-builder-b9')
        self.run_hive('turn-end', '--turn', 't1')
        closed = self.closed(wait=15)
        self.assertEqual([(c['toId'], c['asleep']) for c in closed], [(done, True)])
        time.sleep(1)
        self.assertEqual(len(self.closed()), 1, 'the paused one, the live one and the hand-off typed to since stay')

    # --- C: a crew hand-off no mark records (spawn found a task open) still closes as one (e1210-17) ---

    def handed_to(self, name, sid, successor, at=None):
        """The children.json record of `name`'s `spawn --successor` (a crew hand-off), with no hand-off mark."""
        self.kid(successor, successorOf=name, successorOfId=sid, state=f'/tmp/state-{name}.md',
                 at=at or time.time() - 4100)

    def test_the_role_closes_an_asleep_crew_hand_off_that_no_mark_records(self):
        """12-10: kit-lead-93's close refused runner-builder-b214f and 7 more, each handed off with a task still open,
        so no mark was written, and only a live successor's close worker writes it later."""
        sid = self.job('runner-builder-b1', 'aaaa0031')
        self.kid('runner-builder-b1', bgId='aaaa0031', parentId='gone-0009')
        self.add_log({'at': time.time() - 4200, 'dir': 'paused', 'from': 'runner-builder-b1', 'fromId': sid,
                      'what': 'a lock'})
        self.handed_to('runner-builder-b1', sid, 'runner-builder-b1b')
        out = self.run_hive('close', '--name', 'runner-builder-b1')
        self.assertIn('Closed runner-builder-b1 (the kit-lead for runner (asleep, handed off); it was ready to close)', out)
        mark = [x for x in self.log() if x.get('dir') == 'done' and x.get('fromId') == sid]
        self.assertEqual([(m['handoff'], m['successorName'], m['by'], m['how']) for m in mark],
                         [(True, 'runner-builder-b1b', 'work-aa', 'handed off to runner-builder-b1b')])
        self.assertEqual([c['toId'] for c in self.closed()], [sid])

    def test_a_crew_hand_off_with_no_mark_is_refused_after_a_newer_word_of_its_own_or_the_users(self):
        for short, (kind, said) in zip(('aaaa0032', 'aaaa0033'), (('paused', 'is paused, waiting on a lock'),
                                                                   ('cleared', 'started new work after its debrief'))):
            name = f'runner-builder-{kind}'
            sid = self.asleep_crew(name, short)
            self.handed_to(name, sid, name + '2')
            self.add_log({'at': time.time() - 4050, 'dir': kind, 'from': name, 'fromId': sid, 'what': 'a lock'})
            p = self.run_hive('close', '--name', name, ok=False, full=True)
            self.assertEqual(p.returncode, 1, kind)
            self.assertIn(f'{name} is asleep and not ready to close; it {said}', p.stderr)
        typed = [{'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': self.iso(time.time() - 4000),
                  'message': {'content': 'keep this one going please'}}]
        sid = self.asleep_crew('runner-builder-t1', 'aaaa0034', lines=typed)
        self.handed_to('runner-builder-t1', sid, 'runner-builder-t2')
        p = self.run_hive('close', '--name', 'runner-builder-t1', ok=False, full=True)
        self.assertIn('runner-builder-t1 handed off, but the user typed to it since', p.stderr)
        sid = self.asleep_crew('runner-builder-d1', 'aaaa0037', lines=typed)
        self.add_log({'at': time.time() - 4200, 'dir': 'done', 'from': 'runner-builder-d1', 'fromId': sid})
        self.handed_to('runner-builder-d1', sid, 'runner-builder-d2')
        p = self.run_hive('close', '--name', 'runner-builder-d1', ok=False, full=True)
        self.assertIn('runner-builder-d1 handed off, but the user typed to it since', p.stderr,
                      'a debrief from before the hand-off does not skip its typing check')
        # Woken twice: the copy between paused after the hand-off; the newest copy wrote nothing.
        sid = self.asleep_crew('runner-builder-p1', 'aaaa0038')
        self.handed_to('runner-builder-p1', 'aaaa8888-first-copy', 'runner-builder-p2')
        self.add_log({'at': time.time() - 4050, 'dir': 'paused', 'from': 'runner-builder-p1',
                      'fromId': 'aaaa7777-middle-copy', 'what': 'the (12hx) landing'})
        p = self.run_hive('close', '--name', 'runner-builder-p1', ok=False, full=True)
        self.assertIn('runner-builder-p1 is asleep and not ready to close', p.stderr)
        self.assertEqual(self.closed(), [])
        self.assertFalse([x for x in self.log() if x.get('dir') == 'done' and x.get('handoff')],
                         'no mark written for a refused close')

    def test_a_woken_copys_new_work_after_an_unmarked_hand_off_holds_it_open_and_the_originals_does_not(self):
        copy = self.live_crew('runner-builder-n1', lines=[{'type': 'assistant', 'message': {'content': []}}])
        self.handed_to('runner-builder-n1', 'aaaa6666-first-copy', 'runner-builder-n2')
        self.run_hive('work', '--what', 'Edit x.py', self_id=copy)
        p = self.run_hive('close', '--name', 'runner-builder-n1', ok=False, full=True)
        self.assertIn('runner-builder-n1 is not ready to close; it started new work after its debrief', p.stderr)
        same = self.live_crew('runner-builder-o1', lines=[{'type': 'assistant', 'message': {'content': []}}])
        self.handed_to('runner-builder-o1', same, 'runner-builder-o2')
        self.run_hive('work', '--what', 'Edit its own state file', self_id=same)
        self.assertIn('Closed runner-builder-o1', self.run_hive('close', '--name', 'runner-builder-o1'),
                      'an edit after its own hand-off is no new work (e1208-24)')
        older = self.live_crew('runner-builder-q1', lines=[{'type': 'assistant', 'message': {'content': []}}])
        self.add_log({'at': time.time() - 4200, 'dir': 'paused', 'from': 'runner-builder-q1', 'fromId': older,
                      'what': 'a lock'})
        self.handed_to('runner-builder-q1', older, 'runner-builder-q2')
        self.run_hive('work', '--what', 'git commit', self_id=older)
        self.assertIn('Closed runner-builder-q1', self.run_hive('close', '--name', 'runner-builder-q1'),
                      'nor with a pause from before the hand-off')

    def test_a_woken_copy_of_an_unmarked_crew_hand_off_closes_by_its_name(self):
        """runner-builder-a267d: handed off as c1246a67, woken later as 78af6215 by a message, then asleep again."""
        sid = self.asleep_crew('runner-builder-w1', 'aaaa0035')
        self.handed_to('runner-builder-w1', 'aaaa9999-old-copy', 'runner-builder-w2')
        self.assertIn('(asleep, handed off)', self.run_hive('close', '--name', 'runner-builder-w1'))
        self.assertEqual([c['toId'] for c in self.closed()], [sid])

    def test_a_live_unmarked_crew_hand_off_closes_once_its_own_work_is_done(self):
        sid = self.live_crew('runner-builder-l1', lines=[
            {'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'id': 't1', 'name': 'Bash', 'input': {
                    'command': 'npm test', 'run_in_background': True, 'description': 'Run the suite'}}]}},
            {'type': 'user', 'message': {'content': [
                {'type': 'tool_result', 'tool_use_id': 't1', 'content': 'Command running in background with ID: b1'}]}}])
        self.handed_to('runner-builder-l1', sid, 'runner-builder-l2')
        p = self.run_hive('close', '--name', 'runner-builder-l1', ok=False, full=True)
        self.assertIn('runner-builder-l1 still has', p.stderr)
        self.assertIn('Run the suite', p.stderr)
        self.transcript(sid, '/work/repo', [{'type': 'assistant', 'timestamp': self.iso(time.time() - 4300),
                                             'message': {'content': [{'type': 'text', 'text': 'Handed off.'}]}}])
        self.assertIn('Closed runner-builder-l1 (its parent (handed off)', self.run_hive('close', '--name', 'runner-builder-l1'))
        self.procs['runner-builder-l1'].wait(timeout=5)
        unread = self.live_crew('runner-builder-l3')
        self.handed_to('runner-builder-l3', unread, 'runner-builder-l4')
        p = self.run_hive('close', '--name', 'runner-builder-l3', ok=False, full=True)
        self.assertIn("runner-builder-l3 handed off, but its transcript can't be read", p.stderr)
        self.assertEqual([m['successorName'] for m in self.log() if m.get('dir') == 'done' and m.get('fromId') == sid],
                         ['runner-builder-l2'])

    def test_an_auto_resume_restart_is_no_turn_the_user_typed_and_an_older_sweep_stamp_is_tried_again(self):
        """runner-builder-a267d (12-10): command-hq's auto-resume restarted it a day after its hand-off; it answered
        "Nothing is left for this session", and the restart prompt read as the user typing, so it never closed."""
        resumed = [{'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': self.iso(time.time() - 4000),
                    'message': {'content': '[auto-resume] Your last turn was cut off (killed mid-work, 12-07 20:36). '
                                           'Continue from where you stopped.'}}]
        sid = self.asleep_crew('runner-builder-ar', 'aaaa0039', lines=resumed)
        self.handed_to('runner-builder-ar', sid, 'runner-builder-ar2')
        stamps = os.path.join(self.home, '.claude', 'session-hive', 'closing')
        os.makedirs(stamps, exist_ok=True)
        with open(os.path.join(stamps, sid), 'w') as f:   # the sweep's stamp from before 0.32.1: kept for good
            json.dump({'at': time.time() - 4000, 'for good': True, 'why': 'the user typed to it'}, f)
        os.utime(os.path.join(stamps, sid), (time.time() - 4000,) * 2)
        self.run_hive('turn-end', '--turn', 't1')
        self.assertEqual([c['toId'] for c in self.closed(wait=15)], [sid])

    def test_the_leads_turn_end_closes_an_asleep_unmarked_hand_off_and_its_hand_off_check_skips_it(self):
        sid = self.asleep_crew('runner-builder-s1', 'aaaa0036')
        self.handed_to('runner-builder-s1', sid, 'runner-builder-s2')
        self.assertEqual(self.spawn('kit-lead-2', '--successor', '--state', self.names('runner-builder-s2'))['action'],
                         'started', 'its successor carries the work, so the lead need not name it')
        self.run_hive('turn-end', '--turn', 't1')
        self.assertEqual([(c['toId'], c['asleep']) for c in self.closed(wait=15)], [(sid, True)])

    # --- D: a session whose login expired can't run, and its lead hears of it once (e1210-17) ---

    def test_an_expired_login_shows_as_cant_run_and_the_lead_hears_of_it_once(self):
        self.asleep_crew('runner-builder-c1-8', 'aaaa0018', state='blocked', lines=self.logged_out())
        with open(os.path.join(self.home, '.claude', 'jobs', 'aaaa0018', 'state.json')) as f:
            st = json.load(f)
        st['needs'] = 'login required — run /login · API Error: 401 OAuth access token has expired.'
        with open(os.path.join(self.home, '.claude', 'jobs', 'aaaa0018', 'state.json'), 'w') as f:
            json.dump(st, f)
        self.live_crew('runner-builder-c1-7', lines=self.logged_out())
        peers = self.run_hive('peers', self_id='peer-0002')
        self.assertIn("**runner-builder-c1-8** — errand sub-session of work-aa · can't run: login", peers)
        self.assertNotIn('asks: "login required', peers)
        self.assertRegex(peers, r"\*\*runner-builder-c1-7\*\* — .*· can't run: login")
        first = self.run_hive('crew')
        self.assertIn("can't run: login: runner-builder-c1-8 (asleep), runner-builder-c1-7.", first)
        self.assertEqual(self.run_hive('crew'), '', 'said once')
        self.assertEqual(len([r for r in self.log() if r.get('dir') == 'notice']), 2)

    def credentials(self, written, expires):
        path = os.path.join(self.home, '.claude', '.credentials.json')
        with open(path, 'w') as f:
            json.dump({'claudeAiOauth': {'accessToken': 'x', 'expiresAt': int(expires * 1000)}}, f)
        os.utime(path, (written, written))

    def test_a_login_refreshed_after_the_401_runs_again(self):
        # e1211-11: once the login is refreshed, a message runs the session and auto-resume wakes it.
        self.live_crew('runner-builder-c1-7', lines=self.logged_out())
        self.credentials(time.time() - 5000, time.time() + 3600)   # written before its 401 (4000 s ago)
        self.assertRegex(self.run_hive('peers', self_id='peer-0002'), r"runner-builder-c1-7\*\* — .*· can't run: login")
        self.credentials(time.time() - 60, time.time() - 1)          # rewritten since, but that token expired too
        self.assertIn("can't run: login", self.run_hive('peers', self_id='peer-0002'))
        self.credentials(time.time() - 60, time.time() + 8 * 3600)   # refreshed since its 401
        peers = self.run_hive('peers', self_id='peer-0002')
        self.assertIn('**runner-builder-c1-7**', peers)
        self.assertNotIn("can't run: login", peers)
        self.assertEqual(self.run_hive('crew'), '', 'its lead hears nothing')

    def test_the_lead_hears_the_session_is_its_now(self):
        self.live_crew('runner-builder-c1-7', lines=self.logged_out())
        said = self.run_hive('crew')
        self.assertIn('It is yours now: auto-resume leaves a session whose lead heard this', said)
        self.assertIn('send it a `[keep going]` note', said)

    def test_a_dead_login_closes_only_once_its_work_has_a_named_holder(self):
        self.asleep_crew('runner-builder-c1-8', 'aaaa0018', state='blocked', lines=self.logged_out())
        self.live_crew('runner-builder-c1-9')
        p = self.run_hive('close', '--name', 'runner-builder-c1-8', ok=False, full=True)
        self.assertIn("runner-builder-c1-8 can't run: login", p.stderr)
        self.assertIn('--moved-to <that session>', p.stderr)
        p = self.run_hive('close', '--name', 'runner-builder-c1-8', '--moved-to', 'nobody-1', ok=False, full=True)
        self.assertIn('names no live session or sub-session', p.stderr)
        out = self.run_hive('close', '--name', 'runner-builder-c1-8', '--moved-to', 'runner-builder-c1-9')
        self.assertIn("Closed runner-builder-c1-8 (its parent (asleep, can't run: login); its work is with "
                      'runner-builder-c1-9)', out)
        self.assertEqual(self.closed()[0]['movedTo'], 'runner-builder-c1-9')
        self.live_crew('runner-builder-c1-7', lines=self.logged_out())
        self.assertIn('Closed runner-builder-c1-7', self.run_hive('close', '--name', 'runner-builder-c1-7', '--moved-to',
                                                                  'runner-builder-c1-9'), 'live, its login expired')

    def test_what_a_dead_login_still_owes_goes_to_the_holder_of_its_work(self):
        self.asleep_crew('runner-builder-c1-8', 'aaaa0018', state='blocked', lines=self.logged_out())
        self.live_crew('runner-builder-c1-9')
        self.live_crew('runner-builder-c1-7', lines=self.logged_out())
        with open(os.path.join(self.home, '.claude', 'session-hive', 'promises.ndjson'), 'w') as f:
            for n, by in ((1, 'runner-builder-c1-8'), (2, 'runner-builder-c1-7')):
                f.write(json.dumps(signed({'at': time.time() - 99, 'dir': 'promised', 'id': f'p-00000{n}', 'from': by, 'fromId': 'x', 'text': 'a job'})) + '\n')
        for name in ('runner-builder-c1-8', 'runner-builder-c1-7'):
            self.run_hive('close', '--name', name, '--moved-to', 'runner-builder-c1-9')
        self.assertEqual(re.findall(r'^- (p-\w+)', self.run_hive('promises', self_id='runner-builder-c1-9-sid'), re.M), ['p-000001', 'p-000002'])
        p = self.run_hive('promise', 'one more', self_id='runner-builder-c1-7-sid', ok=False, full=True)      # read 9, 9
        if p.returncode != 1 or 'the hive closed this session' not in p.stderr:
            self.assertIn('no live session matches', p.stderr, 'its process is gone already')

    def test_moved_to_refuses_a_holder_the_hive_has_closed_however_new_it_is(self):
        """Read 11, 2: runner-builder-nr2 took over a dead login's work (12-11), ended after 117 s, and was closed 13 s after
        it; closed first, it would have been given what the dead one still owed."""
        dead = self.live_crew('runner-builder-nr', lines=self.logged_out())
        a = self.run_hive('promise', 'job 1', self_id=dead).strip()
        p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, 'bbbb0002-nr2', 'runner-builder-nr2', '/work/repo')
        self.kid('runner-builder-nr2', bgId='bbbb0002', at=time.time() - 117)
        self.mark('runner-builder-nr2', 'bbbb0002-nr2', 'done')
        self.assertIn('Closed runner-builder-nr2', self.run_hive('close', '--name', 'runner-builder-nr2'))
        p.wait(10)
        no = self.run_hive('close', '--name', 'runner-builder-nr', '--moved-to', 'runner-builder-nr2', ok=False, full=True)
        self.assertEqual(no.returncode, 1, no.stdout)
        self.assertIn('names no live session or sub-session', no.stderr)
        self.assertIn(a, self.run_hive('promises', self_id=dead), 'it is still open, and so is the question who has it')

    def test_an_asleep_session_is_closed_under_the_lock_its_promises_pass_under(self):
        """Read 10, 6: what it left running finds it closed, or gets its promise in before."""
        sys.path.insert(0, os.path.dirname(HIVE))
        self.addCleanup(sys.path.remove, os.path.dirname(HIVE))
        sid = self.asleep_crew('runner-builder-c1-8', 'aaaa0018', mark='done')
        script = ('import sys, argparse, contextlib; sys.path.insert(0, %r); import hive, promises\n'
                  'opened, log, held = promises.opened, hive.append, []\n'
                  '@contextlib.contextmanager\n'
                  'def watched(path):\n'
                  '    with opened(path) as ledger:\n'
                  '        held.append(1)\n'
                  '        yield ledger\n'
                  '        held.pop()\n'
                  'promises.opened = watched\n'
                  'hive.append = lambda path, rec: (rec.get("dir") == "closed" and print("closed under the lock:", bool(held)), log(path, rec))\n'
                  'a = argparse.Namespace(name="runner-builder-c1-8", moved_to=None)\n'
                  'setattr(a, "self", "me-0001")\n'
                  'hive.close_one(a, {})' % os.path.dirname(HIVE))
        p = subprocess.run([sys.executable, '-c', script], env=dict(os.environ, HOME=self.home, HIVE_CLAUDE=self.fake_claude()), capture_output=True, text=True, timeout=60)
        self.assertIn('closed under the lock: True', p.stdout, p.stderr)
        self.assertEqual(self.closed()[-1]['toId'], sid)

    def test_moved_to_finds_the_one_session_that_holds_the_work_or_refuses(self):
        """Read 9, 8."""
        dead = lambda n: self.live_crew(f'runner-builder-c1-{n}', lines=self.logged_out())
        close = lambda n, to, **kw: self.run_hive('close', '--name', f'runner-builder-c1-{n}', '--moved-to', to, **kw)
        theirs = lambda sid: re.findall(r': (job \d)$', self.run_hive('promises', self_id=sid), re.M)
        for n in range(1, 5):
            self.run_hive('promise', f'job {n}', self_id=dead(n))
        sid = self.live_crew('runner-builder-c1-9')
        self.register(self.procs['runner-builder-c1-9'].pid, sid, 'renamed-since', '/work/repo')
        close(1, 'runner-builder-c1-9')
        self.assertEqual(theirs(sid), ['job 1'], 'by the name the hive started it under')
        self.assertEqual(self.closed()[-1]['movedTo'], 'renamed-since')
        self.live_crew('twin')
        self.kids.pop()
        self.procs['other'] = self.procs['twin']
        other = subprocess.Popen(['sleep', '60'])
        self.addCleanup(lambda: (other.kill(), other.wait()))
        self.register(other.pid, 'bbbb0002-twin', 'twin', '/work/repo')
        self.assertIn('could be twin (', close(2, 'twin', ok=False, full=True).stderr)
        close(2, 'bbbb0002')
        self.assertEqual(theirs('bbbb0002-twin'), ['job 2'], 'two have the name, so its id says which')
        self.job('half-asleep', 'cccc0003')      # read 10, the first note: one live and one asleep
        self.register(other.pid, 'bbbb0002-twin', 'half-asleep', '/work/repo')
        self.assertIn('could be half-asleep (', close(3, 'half-asleep', ok=False, full=True).stderr)
        self.kid('runner-builder-gone', sessionId='gone-sid-0')
        self.assertIn('names no live session', close(3, 'runner-builder-gone', ok=False, full=True).stderr, 'nobody would be shown them')
        self.add_log({'at': 5, 'dir': 'woke', 'to': 'runner-builder-gone', 'toId': 'gone-sid-0', 'job': 'bbbb0002'})
        close(3, 'runner-builder-gone')
        self.assertEqual(theirs('bbbb0002-twin'), ['job 2', 'job 3'], 'woken since, under another name')


class HandOffChain(unittest.TestCase):
    """A promise recorded with an id reaches each successor until a done line closes it (e1213-43, e1213-72), and the map a
    hand-off names is whole (e1213-42, e1213-45). work-aa (me-0001) is the newest of a chain of leads. The cases of the
    six outside reads (docs/pass-off/sessions/handoff-promises-read-2026-12-13.md in ~/hire) are marked. Borrows Hive's fixtures."""
    register, transcript, fake_claude, spawns, run_hive, log, add_log, children_file = (
        Hive.register, Hive.transcript, Hive.fake_claude, Hive.spawns, Hive.run_hive, Hive.log, Hive.add_log, Hive.children_file)
    state, spawn, kind_flags, default_kind, hire_desk_check = (
        Hive.state, Hive.spawn, Hive.kind_flags, Hive.default_kind, Hive.hire_desk_check)
    HOW = '\n\n## How we work\n- Plain words.\n\nskills in use: none\n'
    # kit-lead-101's own words (12-11), the block its seven successors only pointed at
    DEBTS = ('## Owed (carried)\n- From kit-lead-96..99: cmp12lq measurement (job e6dd9eb6, quiet window); (12nd) Left (c); '
             "CAT-2260 after e1210-95's count; at runner resume regrade CAT-2755/2546, D606 Left (a), D594 Left (a), D581 live check.")
    POINTER = ("## Owed (carried)\nlead-2's state file (`20261211-171844-lead-2.md`) and, through it, 1's Owed blocks stand.")

    def setUp(self):
        Hive.setUp(self)
        self.kept = os.path.join(self.home, '.claude', 'session-hive', 'state-files')
        os.makedirs(self.kept)

    def chain(self, *bodies, days=0, **fields):
        """Kept hand-offs written by lead-1, lead-2, … in turn, the last one's successor being work-aa."""
        kids, self.files = [], []
        for n, body in enumerate(bodies, 1):
            path, at = os.path.join(self.kept, f'20261212-0{n}0000-lead-{n}.md'), time.time() - days * 86400 - 9000 + n * 60
            with open(path, 'w') as f:
                f.write(f'# lead-{n}\n\n{body}{self.HOW}')
            os.utime(path, (at, at))
            self.files.append(path)
            last = n == len(bodies)
            kids.append({'name': 'work-aa' if last else f'lead-{n + 1}', 'at': at, 'state': path, 'successorOf': f'lead-{n}',
                         'successorOfId': f'lead-{n}-sid', 'sessionId': 'me-0001' if last else f'lead-{n + 1}-sid',
                         'successor': True, 'handoff': True, **(fields if last else {})})
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
            json.dump(kids, f)

    def hand_off(self, body='Where things stand.', ok=True):
        """work-aa hands off with this state file: the brief its successor gets, or why it was refused."""
        self.answer = self.spawn('next', '--successor', '--state', self.state(f'# work-aa\n\n{body}{self.HOW}'), brief='Carry on.')
        self.assertEqual(self.answer['action'], 'started' if ok else 'refused', self.answer)
        return self.spawns()[-1]['argv'][4].split('## Brief')[1] if ok else self.answer['reason']

    # --- what is owed ---

    @property
    def ledger(self):
        return os.path.join(self.home, '.claude', 'session-hive', 'promises.ndjson')

    def write(self, *records):
        with open(self.ledger, 'a') as f:
            f.writelines(json.dumps(signed({'at': time.time() - 9000, **r})) + '\n' for r in records)

    def lines(self):
        with open(self.ledger) as f:
            return f.readlines()

    def records(self):
        with open(self.ledger) as f:
            return [{k: v for k, v in json.loads(ln).items() if k != 'sum'} for ln in f]

    def rewrite(self, rows):
        with open(self.ledger, 'w') as f:
            f.writelines(json.dumps(signed(r)) + '\n' for r in rows)

    def owe(self, text, by='lead-1', ago=9000, **fields):
        """A promise an earlier session recorded, as `hive.py promise` writes it, and (a lead's) as the hand-offs since
        passed it to work-aa; its id."""
        self.ids = getattr(self, 'ids', 0) + 1
        pid = f'p-{0xabc000 + self.ids:06x}'
        self.write({'at': time.time() - ago, 'dir': 'promised', 'id': pid, 'from': by, 'fromId': f'{by}-sid', 'workspace': '/work/repo',
                    'text': text, **fields})
        if by.startswith('lead-'):
            self.write({'dir': 'passed', 'id': pid, 'from': by, 'to': 'work-aa'})
        return pid

    def promise(self, *args, **kw):
        return self.run_hive('promise', *args, **kw)

    def owed(self, body='Where things stand.'):
        """The ids the successor's brief lists after a hand-off with this state file."""
        return re.findall(r'^- (p-[0-9a-f]{6}) \(', self.hand_off(body), re.M)

    def left(self):
        return re.findall(r'^- (p-[0-9a-f]{6}) \(', self.run_hive('promises'), re.M)

    def a_file(self, name='proof.md', ago=0):
        path = os.path.join(self.home, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            f.write('what was found\n')
        os.utime(path, (time.time() - ago,) * 2)
        return path

    def repo(self, name='repo'):
        path = os.path.join(self.home, name)
        os.makedirs(path)
        subprocess.run(['git', 'init', '-q', path], check=True)
        return path

    def commit(self, repo, ago=0, word='work'):
        at = f'{int(time.time() - ago)} +0000'
        subprocess.run(['git', '-C', repo, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', word],
                       check=True, env=dict(os.environ, GIT_COMMITTER_DATE=at, GIT_AUTHOR_DATE=at))
        return subprocess.run(['git', '-C', repo, 'rev-parse', 'HEAD'], check=True, capture_output=True, text=True).stdout.strip()

    def hhmm(self, ago=0):
        """`checked`'s time, with its day, so that a run at midnight reads the same."""
        return time.strftime('%m-%d %H:%M', time.localtime(time.time() - ago))

    def test_a_successors_brief_lists_every_promise_of_its_chain_with_its_id_and_source(self):
        self.chain('Where things stand.', self.POINTER.replace('lead-2', 'lead-1'), self.POINTER, 'Where things stand.')
        jobs = ['regrade CAT-2755 at runner resume', 'regrade CAT-2546 at runner resume', 'D606 Left (a) at runner resume',
                'D594 Left (a) at runner resume']
        four = [self.owe(j) for j in jobs]
        late = self.owe('tell desk-1 the final number', by='lead-4')
        self.owe("somebody else's job", by='other-1')
        own = self.promise('D581 live check').strip()
        brief = self.hand_off()
        self.assertIn('## Still owed (6 promises this chain of hand-offs recorded)', brief)
        day = time.strftime('%m-%d %H:%M', time.localtime(time.time() - 9000))[:5]
        for pid, job in zip(four, jobs):
            self.assertRegex(brief, rf'(?m)^- {pid} \(lead-1, {day} \d\d:\d\d\): {re.escape(job)}$', 'the jobs due at the resume, six pointers deep')
        self.assertRegex(brief, rf'- {late} \(lead-4, ')
        self.assertRegex(brief, rf'- {own} \(work-aa, .*\): D581 live check')
        self.assertNotIn("somebody else's", brief)
        self.assertEqual(self.left(), [*four, late, own], '`promises` says the same')
        self.assertIn("somebody else's", self.run_hive('promises', '--all'))

    def test_nothing_is_read_out_of_what_a_session_writes(self):
        """The old reader's cases, as written. Prose owes nothing and closes nothing, whatever its words."""
        self.chain(self.DEBTS, self.POINTER)
        self.assertNotIn('Still owed', self.hand_off(self.DEBTS))
        self.assertIn('the hive lists only what', self.answer['promiseNote'])
        pids = [self.owe(x) for x in ('regrade CAT-2755', 'regrade CAT-2546', 'D606 Left (a)', 'D594 Left (a)', 'D581 live check', 'regrade CAT-5',
                                      'tell Aaron to call Jake', 'D587 Left (b)', 'D587 Left (d)')]
        proof = self.a_file('notes.md')
        for body in ('Done: CAT-2755/2546, D606 Left (a), D594 Left (a), D581, checked 14:05 by its ticket.',           # read 5, 1
                     '## Done\n- When CAT-5 lands, update notes.md for the team.\n- When D606 lands, set CAT-7 ready',   # read 5, 2
                     'The queue is unchanged since lead-1 checked at 14:05.', "lead-1's Owed block stands.",             # read 5, 3
                     '## Owed\n- tell Jake to call Aaron',                                                              # read 5, 5
                     '## Dropped\n- CAT-5 (notes/regrade.md)', 'Dropped: #9, e1213-34; CAT-5',                           # read 5, 6
                     '## Owed\n- No one has called Jake yet — call him.', f'Done: CAT-5 regraded ({proof})',             # read 6
                     f'Done: D587 Left (b)(d) ({proof})'):                                                               # read 6
            self.assertEqual(self.owed(body), pids, body)

    def test_a_promise_is_closed_only_by_its_own_id_with_its_own_proof(self):
        repo, other = self.repo(), self.repo('My Repo')
        self.me = self.register(os.getpid(), 'me-0001', 'work-aa', repo)
        self.chain('Where things stand.')
        commit, elsewhere = self.commit(repo), self.commit(other, word='elsewhere')
        a, b, c, d, e, f = (self.owe(f'job {n}') for n in range(6))
        self.assertEqual(self.owed(f'Done: {a} commit {commit[:9]}\n- Done: `{b}`, commit `{elsewhere}` in `{other}`.\n\n'
                                   f'Done: {c} file {self.a_file()}\nDone: {d} checked {self.hhmm()} by CAT-5\n'
                                   f'* Done: {e} checked {self.hhmm()} by `gh pr view 47`'), [f])
        self.assertEqual(self.answer['promisesClosed'], [a, b, c, d, e])
        self.assertEqual(self.left(), [f], 'closed for good')
        with open(self.ledger) as got:
            kept = [r for r in map(json.loads, got) if r['dir'] == 'kept']
        self.assertEqual([r['id'] for r in kept], [a, b, c, d, e])
        self.assertRegex(kept[0]['proof'], rf'^commit {commit} [0-9a-f]{{16}}$')      # an empty one has no change to be known by
        self.assertEqual(self.owed(f'Done: {a} commit {commit[:9]}'), [f], 'said again, it says nothing new')

    def test_a_done_line_that_does_not_hold_refuses_the_hand_off_and_closes_nothing(self):
        repo = self.repo()
        self.me = self.register(os.getpid(), 'me-0001', 'work-aa', repo)
        self.chain('Where things stand.')
        old, new = self.commit(repo, ago=20000), self.commit(repo, word='new')
        subprocess.run(['git', '-C', repo, 'branch', 'abcdef1'], check=True)
        proof, stale = self.a_file(), self.a_file('stale.md', ago=20000)
        a, b = self.owe('regrade it'), self.owe('tell Jake')
        theirs = self.owe('not ours', by='other-1')
        checked = f'checked {self.hhmm()} by CAT-5'
        shape, cases = 'of the shapes the hive reads', [
            (f'Done: {a}', 'shapes'), (f'Done: {a} regraded, {checked}', 'is no proof the hive reads'), (f'Done: {a} {checked}, still failing', 'is no proof'),
            (f'Done: {a} {checked} once it lands', 'is no proof'), (f'Done: {a} not yet, file {proof}', 'is no proof'),
            (f'Done: {a}, {b} {checked}', 'shapes'), (f'Done: {a} {checked} and {b}', 'shapes'), (f'Done: {a} {b} {checked}', 'shapes'),
            (f'Done: {a} {checked}; Done: {b} {checked}', 'shapes'), (f'**Done:** {a} {checked}', 'shapes'), (f'> Done: {a} {checked}', 'shapes'),
            (f'Done (mostly): {a} {checked}', 'shapes'), (f'done: {a} {checked}', 'shapes'), (f'Landed: {a} {checked}', 'shapes'),
            (f'Done {a} {checked}', 'shapes'), (f'    Done: {a} {checked}', 'shapes'), (f'| Done: {a} {checked} |', 'shapes'),
            (f'Done: {a.upper()} {checked}', 'shapes'), (f'Done: {a}0 {checked}', 'shapes'), ('Done: p-ffffff ' + checked, 'no promise has this id'),
            (f'Done: {theirs} {checked}', 'owed by other-1'), (f'Done: {a} {checked}\nor so the ticket says', 'runs on'),
            (f'- Done: {a} {checked}\n  - the second half is still missing', 'runs on'), (f'Done: {a} {checked}\n\n    but not yet', 'runs on'),
            (f'Done: {a} {checked}\nDone: {a} file {proof}', 'two done lines'), (f'Done: {a} commit {old[:9]}', 'older than the promise'),
            (f'Done: {a} commit abcdef1', 'there is no commit'), (f'Done: {a} commit 1234567', 'there is no commit'),
            (f'Done: {a} commit HEAD', 'is no proof'), (f'Done: {a} file {stale}', 'before the promise'),
            (f'Done: {a} file {proof}.gone', 'there is no file'), (f'Done: {a} file proof.md', 'is no proof'), (f'Done: {a} file {self.home}', 'there is no file'),
            (f'Done: {a} file {self.home}/state.md', 'proves nothing'), (f'Done: {a} file {self.ledger}', 'proves nothing'),
            (f'Done: {a} checked {self.hhmm(9600)} by CAT-5', 'before the promise was made'), (f'Done: {a} checked {self.hhmm(-3600)} by CAT-5', 'not come yet'),
            (f'Done: {a} checked 02-31 10:00 by CAT-5', 'is no time'), (f'Done: {a} checked {self.hhmm()} by its ticket', 'is no proof'),
            (f'Done: {a} by e1213-34', 'is no proof'), (f'Dropped: {a} {checked}', 'names the decision'), (f'Dropped: {a} by e1213-34', 'is no recorded decision')]
        for body, why in cases:
            if why == 'not come yet' and self.hhmm(-3600)[:5] < self.hhmm()[:5]:
                continue      # an hour from now is January: last year's, and before the promise
            said = self.hand_off(body, ok=False)
            self.assertIn('done lines that close no promise', said, body)
            self.assertIn(shape if why == 'shapes' else why, said, body)
            self.assertEqual(self.left(), [a, b], body)
        self.assertEqual(self.spawns(), [])
        self.assertEqual(self.owed(f'Waiting on {a}.\nClosed the review; {b} is next.\n```\nDone: {theirs} {checked}\n```'), [a, b],
                         "a mention, and an example with another chain's id, close nothing and stop nothing")

    def test_a_done_line_counts_only_at_the_top_so_no_example_can_close_one(self):
        """Read 7, 5 to 8, and read 8, 10 to 15: what is an example need not be judged. Anywhere but under the title a done line
        for a promise of this chain refuses the hand-off; where it is no line of its own, it says nothing."""
        self.chain('Where things stand.')
        a, checked = self.owe('regrade it'), f'checked {self.hhmm()} by CAT-5'
        line = f'Done: {a} {checked}'
        for body in (f'<!-- first\n--> <!-- example\n{line}\n-->', f'~~~text `abc`\n{line}\n~~~', f'````\n```\n{line}\n```\n{line}\n````', f'```\n{line}',
                     f'<pre>\n{line}\n</pre>', f'> ```\n> {line}\n> ```', f'- ```\n  {line}\n  ```', f'Where things stand.\n\n{line}', f'## Kept\n{line}',
                     f'## How we work\n<!--\n## Example\n-->\n{line}', f'## How we work\n### How we work today\n### Examples\n\n{line}',
                     f'- Example:\n\n      ```text\n    - {line}\n    ```', f'  ```text\n    ```\n\n  {line}\n\n  ```', f'<!-- \u0130 --><!--\n- {line}\n-->',
                     f'> a header\n{line}', f'map: none\n{line}', f'---\n{line}\n---', f'\u2028{line}', f'\x0b{line}', f'\xa0{line}'):
            self.assertRegex(self.hand_off(body, ok=False), r'count only at the top|of the shapes|runs on from', body)
            self.assertEqual(self.left(), [a], body)
        for body in (f'Example only:\u2028{line}', f'Example only:\x85{line}', f'Example:\x0b{line}', f'Example:\x1c{line}',
                     f'Do<!-- desk.py handoff: computed --><!-- desk.py handoff: end -->{line[2:]}'):
            self.assertEqual(self.owed(body), [a], body)
        self.assertEqual(self.owed(f'> Written 12-13.\n> Read first.\n\n- {line}\n\n## Next\n```\nnever closed'), [])

    def test_a_proof_is_one_thing_whatever_it_is_called(self):
        """Read 7, 17 to 22."""
        repo = self.repo()
        self.me = self.register(os.getpid(), 'me-0001', 'work-aa', repo)
        self.chain('Where things stand.')
        commit, real, link, hard, spaced = self.commit(repo), self.a_file('real.md'), *(os.path.join(self.home, x) for x in ('link.md', 'hard.md', 'My Notes.md'))
        os.symlink(real, link)
        os.link(real, hard)
        self.a_file('My Notes.md')
        for text, proof, why in (
                ('a job', f'file {self.home}/missing/../real.md', 'there is no file'), ('a job', f'file {real}/', 'there is no file'),
                (f'check {link}', f'file {real}', 'cites that file'), (f'check `{spaced}`.', f'file `{spaced}`', 'cites that file'),
                (f'check {spaced}', f'file `{spaced}`', 'cites that file'), ('check "My Notes.md"', f'file `{spaced}`', 'cites that file'),
                (f'check {commit.upper()}', f'commit {commit}', 'cites that commit'), (f'check {commit[:6]}', f'commit {commit}', 'cites that commit'),
                (f'look at `checked {self.hhmm()[6:]} by CAT-5`', f'checked {self.hhmm()} by CAT-5', 'cites that check'),
                ('a job', f'checked {self.hhmm()} by ` `', 'no proof the hive reads'), ('a job', f'checked {self.hhmm()} by https://?', 'no proof the hive reads')):
            self.assertIn(why, self.hand_off(f'Done: {self.owe(text)} {proof}', ok=False), (text, proof))
        a, b = self.owe('one job'), self.owe('another')
        for one, two in ((f'file {real}', f'file {hard}'), (f'checked {self.hhmm()} by `pwd`', f'checked {self.hhmm()} by `  pwd `'),
                         (f'checked {self.hhmm()} by CAT-5', f'checked {self.hhmm()[6:]} by `CAT-5`')):
            self.assertIn('that proof closed another promise', self.hand_off(f'Done: {a} {one}\nDone: {b} {two}', ok=False))
        for one, two in (('https://EXAMPLE.org/5', 'https://example.org:443/5'), ('http://example.org', 'http://example.org/')):      # read 8, 19
            self.assertIn('that proof closed another promise', self.hand_off(
                f'Done: {a} checked {self.hhmm()} by {one}\nDone: {b} checked {self.hhmm()} by {two}', ok=False))
        self.assertIn('is no web address', self.hand_off(f'Done: {a} checked {self.hhmm()} by https://example.org:badPort', ok=False))
        for text, proof, why in ((f'check v0.3-2-g{commit[:7]}', f'commit {commit}', 'cites that commit'), ('Review ./link.md', f'file {real}', 'cites that file')):
            self.assertIn(why, self.hand_off(f'Done: {self.owe(text, workspace=self.home)} {proof}', ok=False), 'read 8, 17 and 18')
        now = int(time.time())
        c, early = self.owe('a third', ago=time.time() - now - 0.9), self.a_file('early.md')
        os.utime(early, (now + 0.1,) * 2)
        self.assertIn('last changed before the promise', self.hand_off(f'Done: {c} file {early}', ok=False), 'in the same second, but before')
        self.assertIn('older than the promise', self.hand_off(f'Done: {c} commit {self.commit(repo, ago=time.time() - now - 0.5, word="early")}', ok=False))

    def test_two_at_once_cannot_spend_one_proof(self):
        """Read 7, 2."""
        self.chain('Where things stand.')
        pids, proof = [self.owe(f'job {n}') for n in range(8)], self.a_file()
        runs = [subprocess.Popen([sys.executable, '-I', HIVE, '--self', 'me-0001', 'promise', '--done', f'Done: {pid} file {proof}'],
                                 env=dict(os.environ, HOME=self.home), stdout=subprocess.PIPE, stderr=subprocess.PIPE) for pid in pids]
        for r in runs:
            r.communicate(timeout=60)
        self.assertEqual(sorted(r.returncode for r in runs), [0] + [1] * 7)
        self.assertEqual(len(self.left()), 7)

    def test_one_proof_closes_one_promise(self):
        """Read 5, 1, and the closing read: one proof over a list is how four jobs went at once."""
        self.chain('Where things stand.')
        a, b, c = self.owe('D587 Left (b)'), self.owe('D587 Left (d)'), self.owe('Deploy')
        proof, checked = self.a_file(), f'checked {self.hhmm()} by D587'
        for one in (f'file {proof}', checked):
            self.assertIn('that proof closed another promise', self.hand_off(f'Done: {a} {one}\nDone: {b} {one}', ok=False))
        self.assertEqual(self.owed(f'Done: {a} file {proof}'), [b, c], 'proving (b) leaves (d)')
        self.assertIn('that proof closed another promise', self.hand_off(f'Done: {b} file {proof}', ok=False), 'nor in a later hand-off')
        os.utime(proof, (time.time() + 1,) * 2)
        self.assertEqual(self.owed(f'Done: {b} file {proof}'), [c], 'written again since, it shows something new')

    def test_what_a_promise_cites_is_no_proof_of_it(self):
        repo = self.repo()
        self.me = self.register(os.getpid(), 'me-0001', 'work-aa', repo)
        self.chain('Where things stand.')
        commit, notes, other = self.commit(repo), self.a_file('work/notes.md'), self.a_file('other/notes.md')
        link = os.path.join(self.home, 'link.md')
        os.symlink(notes, link)
        for text, proof in (('regrade CAT-5 (see notes.md)', f'file {notes}'), ('regrade from work/notes.md.', f'file {notes}'), (f'read `{notes}`', f'file {notes}'),
                            ('read ~/work/notes.md', f'file {link}'), ('read link.md', f'file {link}'), (f'check {commit[:8]}', f'commit {commit}')):
            pid = self.owe(text)
            self.assertIn('the promise cites that', self.hand_off(f'Done: {pid} {proof}', ok=False), text)
        for text, proof in (('regrade CAT-5 (see old-notes.md)', f'file {notes}'), ('regrade from work/notes.md', f'file {other}')):      # read 6
            pid = self.owe(text)
            self.assertNotIn(pid, self.owed(f'Done: {pid} {proof}'), text)

    def test_a_dropped_promise_names_the_decision_that_drops_it(self):
        self.chain('Where things stand.')
        a, b, c = self.owe('regrade CAT-5'), self.owe('regrade CAT-6'), self.owe('regrade CAT-7')
        decide = lambda text, *more: self.run_hive('decide', '--workspace', '/work/repo', '--area', 'runner', '--words', 'drop the CAT-5 regrade', *more, text).strip()
        about, keeps = decide(f'the regrades stay, {a} too'), decide(f'keep {a}; drop: {a} was wrong')
        for rec in (about, keeps):
            self.assertIn('is no recorded decision that opens with', self.hand_off(f'Dropped: {a} by {rec}', ok=False))
        drops = decide(f'drop: {a}, {b} with the old grader')
        self.assertIn('is no recorded decision', self.hand_off(f'Dropped: {c} by {drops}', ok=False), 'it names two others')
        self.assertEqual(self.owed(f'Dropped: {a} by {drops}\nDropped: {b} by {drops}'), [c], 'one decision may drop several, each named')
        decide(f'drop: {c} goes with it', '--restates', drops)
        self.assertEqual(self.owed(f'Dropped: {c} by {drops}'), [])

    def test_a_promise_is_whole_and_one_job_and_its_words_are_never_cut(self):
        self.chain('Where things stand.')
        pid = self.promise('  tell Jake\n to call   Aaron \x07 — "now" ').strip()
        self.assertRegex(pid, r'\Ap-[0-9a-f]{6}\Z')
        self.assertIn('): tell Jake to call Aaron — "now"\n', self.run_hive('promises'))
        again = self.promise('tell Jake to call Aaron — "now"').strip()
        self.assertEqual(self.left(), [pid, again], 'the same words twice are two promises: nothing replaces another')
        for bad in (('x' * 601,), (' ',), ('regrade', 'CAT-5'), (), ('a job', '--done', 'x')):
            p = self.promise(*bad, ok=False, full=True)
            self.assertNotEqual((p.returncode, p.stdout), (0, ''), bad)
        self.assertEqual(len(self.left()), 2)
        self.promise('x' * 600)

    def test_a_promise_can_be_closed_without_a_hand_off_under_the_same_rules(self):
        self.chain('Where things stand.')
        a, b = self.owe('regrade CAT-5'), self.owe('regrade CAT-6')
        for line in (f'Done: {a}', f'{a} file {self.a_file()}', f'Done: {a} commit 1234567', f'Done: {a} checked {self.hhmm()} by CAT-5\nnot yet', 'all done'):
            p = self.promise('--done', line, ok=False, full=True)
            self.assertEqual((p.returncode, p.stdout), (1, ''), line)
            self.assertIn('not closed', p.stderr)
        self.assertEqual(self.left(), [a, b])
        self.assertIn(f'{a} closed: checked ', self.promise('--done', f'Done: {a} checked {self.hhmm()} by CAT-5'))
        self.assertEqual(self.owed(), [b])

    def test_a_hand_off_writes_before_it_launches_so_no_failure_after_it_loses_a_promise(self):
        """Read 7, 1, 3 and 4: the successor holds its list before it exists, and by the ledger alone."""
        a, b, proof = self.owe('regrade CAT-5'), self.owe('regrade CAT-6'), self.a_file()
        self.assertIn('could not be read', self.hand_off(f'Done: {a} file {proof}\n\nmap: ~/none.md', ok=False))
        self.assertEqual(self.left(), [a, b], 'a hand-off refused for another reason closes nothing')
        state = self.state(f'# work-aa\n\nDone: {a} file {proof}{self.HOW}')
        self.answer = self.spawn('next', '--successor', '--state', state, env_extra={'HIVE_CLAUDE': '/bin/false'})
        self.assertEqual(self.answer['action'], 'refused')
        self.assertEqual(self.left(), [b], 'the proof held, whoever started; the rest stays here')
        self.assertEqual(self.owed(f'Done: {a} file {proof}'), [b], 'and the same file goes through again')
        os.remove(os.path.join(self.home, '.claude', 'session-hive', 'children.json'))      # a crash before it was saved
        self.register(os.getppid(), 'abcd1234-and-more', 'next', '/work/repo')
        self.answer = self.spawn('third', '--successor', '--state', self.state(), who='abcd1234-and-more')
        self.assertIn(f'- {b} (lead-1, ', self.spawns()[-1]['argv'][4])
        os.rename(self.ledger, self.ledger + '.was')
        os.mkdir(self.ledger)
        n = len(self.spawns())
        self.assertIn('could not be read or written', self.hand_off(ok=False))
        self.assertEqual(len(self.spawns()), n, 'a ledger nobody can write refuses before anything starts')

    def test_a_promise_recorded_after_the_hand_off_reaches_the_successor_and_the_ones_after_it(self):
        """Read 7, 3 and 13."""
        old = self.owe('an older one', by='killed-1')
        self.hand_off()
        self.register(os.getppid(), 'abcd1234-and-more', 'next', '/work/repo')
        self.spawn('third', '--successor', '--state', self.state(), who='abcd1234-and-more')
        p = self.promise('and one more', full=True)
        pid = p.stdout.strip()
        self.assertIn('next, third holds it too now, and was not told', p.stderr)
        self.promise('--take', old)
        self.run_hive('done')
        self.register(os.getppid(), 'third-sid', 'third', '/work/repo')
        self.assertEqual(sorted(re.findall(r'^- (p-\w+)', self.run_hive('promises', self_id='third-sid'), re.M)), sorted([pid, old]))

    def test_a_proof_of_the_very_moment_of_the_promise_is_not_newer(self):
        """Read 8, 20 and 21: equal times, and a time the clocks went past."""
        repo, zone = self.repo(), os.environ.get('TZ')
        sys.path.insert(0, os.path.dirname(HIVE))
        self.addCleanup(sys.path.remove, os.path.dirname(HIVE))
        import promises
        commit, path = self.commit(repo), self.a_file()
        made = int(subprocess.run(['git', '-C', repo, 'show', '-s', '--format=%ct', 'HEAD'], capture_output=True, text=True).stdout)
        minute = time.mktime(time.strptime(time.strftime('%Y-%m-%d %H:%M', time.localtime(time.time() - 120)), '%Y-%m-%d %H:%M'))
        for at, proof in ((made, f'commit {commit}'), (os.stat(path).st_mtime, f'file {path}'),
                          (minute, time.strftime('checked %m-%d %H:%M by CAT-5', time.localtime(minute)))):
            for before, held in ((0, False), (1, True)):
                got = promises._proof('Done', proof, promises.Promise('p-abcdef', 'a job', at - before, 'x'), repo, [], [])
                self.assertEqual(bool(got[0]), held, (proof, before, got))

        def back():
            os.environ.pop('TZ') if zone is None else os.environ.update(TZ=zone)
            time.tzset()
        self.addCleanup(back)
        os.environ['TZ'] = 'America/New_York'
        time.tzset()
        p = promises.Promise('p-abcdef', 'a job', 1, 'x')
        with unittest.mock.patch('time.time', return_value=time.mktime((2026, 3, 8, 12, 0, 0, 0, 0, -1))):
            self.assertIn('is no time', promises._proof('Done', 'checked 03-08 02:30 by CAT-5', p, repo, [], [])[1])
            self.assertTrue(promises._proof('Done', 'checked 03-08 03:30 by CAT-5', p, repo, [], [])[0])

    def theirs(self, sid, name=None):
        """What a live session is shown as its own."""
        if name:
            self.register(os.getppid(), sid, name, '/work/repo')
        return re.findall(r'^- (p-\w+)', self.run_hive('promises', self_id=sid), re.M)

    def event(self, **fields):
        with open(os.path.join(self.home, '.claude', 'session-hive', 'log.ndjson'), 'a') as f:
            f.write(json.dumps({'at': 5, **fields}) + '\n')

    def test_the_chain_holds_through_a_wake_a_rename_a_clock_set_back_and_a_lost_record(self):
        """Read 7, 10, 11, 14 and 23, and read 8, 4: a wake is in the log, with the two ids."""
        a = self.owe('regrade CAT-5', by='first')
        self.write({'dir': 'passed', 'id': a, 'to': 'B', 'token': 'tok'}, {'dir': 'handed', 'from': 'first', 'fromId': 'first-sid', 'to': 'B', 'toId': 'aaaa0001', 'token': 'tok'})
        self.event(dir='woke', toId='aaaa0001-first', job='bbbb0002', to='B')
        self.event(at=4, dir='woke', toId='bbbb0002-second', job='cccc0003', to='B')
        self.assertEqual(self.theirs('cccc0003-third', 'renamed'), [a], 'woken twice, under another name')
        self.spawn('C', '--successor', '--state', self.state(), who='cccc0003-third')
        self.assertIn(a, self.spawns()[-1]['argv'][4])
        self.assertEqual(self.theirs('dddd0004', 'nobody'), [])

    def test_a_name_used_again_is_another_session(self):
        """Read 8, 1 and 5."""
        a = self.promise('regrade CAT-5').strip()
        self.hand_off()      # work-aa → next, which is abcd1234
        self.me = self.register(os.getpid(), 'me-0001', 'renamed', '/work/repo')
        self.assertEqual(self.theirs('abcd1234-and-more', 'next'), [a])
        self.spawn('work-aa', '--successor', '--state', self.state(), who='abcd1234-and-more')
        self.assertEqual(len([r for r in self.records() if r['dir'] == 'handed']), 2)
        rows = self.records()
        rows[-1]['toId'] = 'dddd0004'      # the stand-in for `claude --bg` gives every session one id
        self.rewrite(rows)
        self.assertEqual(self.theirs('dddd0004-new', 'work-aa'), [a], 'it holds its own, whoever had its name before')
        self.assertEqual(self.theirs('dddd0005-other', 'work-aa'), [a], 'and a doubt lists one too many')

    def test_an_errand_under_an_old_name_still_leaves_its_promises_with_its_own_parent(self):
        """Read 8, 5: the old session of its name handed on; it did not."""
        self.write({'dir': 'handed', 'from': 'work-aa', 'fromId': 'old-sid-0', 'to': 'B', 'toId': 'bbbb0002', 'token': 'tok'})
        self.chain('Where things stand.', successor=False, kind='errand', parent='work-bb', parentId='peer-0002')
        a = self.promise('regrade CAT-5').strip()
        self.run_hive('done')
        self.assertEqual(self.theirs('peer-0002', 'work-bb'), [a])

    def test_a_launch_cut_short_leaves_the_successor_its_promises(self):
        """Read 8, 3 and 6: between the launch and the record of who started."""
        a = self.promise('regrade CAT-5').strip()
        self.hand_off()
        lines = self.lines()
        self.assertIn('"dir": "handed"', lines[-1])
        with open(self.ledger, 'w') as f:
            f.writelines(lines[:-1])
        self.assertEqual(self.theirs('abcd1234-and-more', 'renamed'), [a], "its own record has the token, whatever it is called")
        self.spawn('third', '--successor', '--state', self.state(), who='abcd1234-and-more')
        self.assertIn(a, self.spawns()[-1]['argv'][4])
        b = self.promise('recorded while it started').strip()
        with open(self.ledger, 'a') as f:
            f.write(lines[-1])
        self.assertIn(b, self.left())

    def test_a_promise_and_its_passing_are_one_write(self):
        """Read 8, 2: a reader who went away before the id was printed."""
        self.hand_off()
        gone = os.open(os.devnull, os.O_RDONLY)
        self.addCleanup(os.close, gone)
        subprocess.run([sys.executable, '-I', HIVE, '--self', 'me-0001', 'promise', 'regrade CAT-5'], env=dict(os.environ, HOME=self.home),
                       stdout=gone, stderr=subprocess.DEVNULL, timeout=60)
        self.assertEqual(len(self.left()), 1)
        self.assertEqual(self.theirs('abcd1234-and-more', 'next'), self.left())

    def test_a_close_that_names_where_the_work_went_passes_it_there(self):
        """Read 8, 8: however it handed on before."""
        sys.path.insert(0, os.path.dirname(HIVE))
        self.addCleanup(sys.path.remove, os.path.dirname(HIVE))
        a = self.promise('regrade CAT-5').strip()
        self.hand_off()
        script = ('import sys; sys.path.insert(0, %r); import hive; '
                  'hive.pass_on({"sessionId": "me-0001", "name": "work-aa", "cwd": "/work/repo"}, None, '
                  'rec={"name": "lead", "sessionId": "lead-1"}, moved=("work-bb", "peer-0002"))' % os.path.dirname(HIVE))
        subprocess.run([sys.executable, '-c', script], env=dict(os.environ, HOME=self.home), check=True, timeout=60)
        self.assertEqual(self.theirs('peer-0002'), [a])

    def test_a_promise_made_while_its_session_is_being_marked_finished_is_passed_on_or_takes_the_mark_off(self):
        """Read 8, 7."""
        self.chain('Where things stand.', successor=False, kind='errand', parent='work-bb', parentId='peer-0002')
        run = lambda *args: subprocess.Popen([sys.executable, '-I', HIVE, '--self', 'me-0001', *args], env=dict(os.environ, HOME=self.home),
                                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        for n in range(6):
            runs = [run('done'), run('promise', f'job {n}')]
            pid = runs[1].communicate(timeout=60)[0].strip()
            runs[0].communicate(timeout=60)
            last = [r['dir'] for r in self.log() if r['dir'] in ('done', 'cleared')][-1]
            self.assertTrue(last == 'cleared' or pid in self.theirs('peer-0002'), (n, last))

    def test_the_last_to_take_a_role_holds_it_whatever_the_clock_said(self):
        """Read 8, 9."""
        role = {'workspace': '/work/repo', 'area': 'runner', 'role': 'reviewer'}
        self.event(at=time.time() + 3600, dir='role', **role, **{'from': 'old', 'fromId': 'old-sid-0'})
        a = self.owe('regrade CAT-5', by='old', roles=[role])
        self.run_hive('role', '--workspace', '/work/repo', '--area', 'runner', '--role', 'reviewer')
        self.assertEqual(self.left(), [a])

    def test_the_chain_is_found_by_role_with_no_hand_off_between(self):
        role = {'workspace': '/work/repo', 'area': 'runner', 'role': 'kit-lead'}
        b = self.owe('D606 Left (a)', by='kit-lead-9', roles=[role])
        take = ('role', '--workspace', '/work/repo', '--area', 'runner', '--role', 'kit-lead')
        self.assertEqual(self.left(), [])
        with open(os.path.join(self.home, '.claude', 'session-hive', 'log.ndjson'), 'a') as f:
            f.write('{"at": 1, "dir": "role", "area": "ru')      # read 7, 15: a crash, mid-line
        self.assertNotIn(b, self.run_hive('promises', ok=False, full=True).stdout)
        self.run_hive(*take)
        brief = self.hand_off()
        self.assertIn(f'- {b} (kit-lead-9, ', brief)
        self.assertRegex(brief, r'line 1 of \S+log\.ndjson, which says who took a role')
        c = self.promise('tell desk-1').strip()
        self.run_hive(*take, self_id='peer-0002')
        self.assertEqual(re.findall(r'^- (p-\w+)', self.run_hive('promises', self_id='peer-0002', ok=False, full=True).stdout, re.M), [b, c])

    def test_a_debrief_passes_on_what_was_promised_before_and_after_a_role_was_taken(self):
        """Read 7, 9, 10 and 12."""
        self.chain('Where things stand.', successor=False, kind='errand', parent='work-bb', parentId='peer-0002')
        theirs = lambda: re.findall(r'^- (p-\w+)', self.run_hive('promises', self_id='peer-0002'), re.M)
        a = self.promise('regrade CAT-5').strip()
        self.run_hive('role', '--workspace', '/work/repo', '--area', 'runner', '--role', 'reviewer')
        b = self.promise('regrade CAT-6').strip()
        self.register(os.getppid(), 'peer-0002', 'work-bb-renamed', '/work/repo')
        self.run_hive('done')
        self.assertEqual(theirs(), [a, b], 'its parent goes by another name now')
        c = self.promise('and one after the debrief').strip()
        self.assertEqual(self.log()[-1]['dir'], 'cleared', 'new work: it is not ready to close')
        self.run_hive('done')
        self.assertEqual(theirs(), [a, b, c])

    def test_a_crew_session_that_hands_on_as_an_errand_hands_its_promises_on(self):
        self.me = self.register(os.getpid(), 'me-0001', 'runner-builder-a1', '/work/repo')
        pid = self.promise('rerun the two narrow suites').strip()
        self.answer = self.spawn('runner-builder-a2', '--kind', 'errand', '--state', self.state())
        self.assertIn(f'- {pid} (runner-builder-a1, ', self.spawns()[-1]['argv'][4])
        self.answer = self.spawn('runner builder-a3', '--kind', 'errand', '--state', self.state())
        self.assertIn(f'- {pid} (runner-builder-a1, ', self.spawns()[-1]['argv'][4], 'read 7, 24: the name as it ends up')
        self.answer = self.spawn('some-errand', '--kind', 'errand')
        self.assertNotIn(pid, self.spawns()[-1]['argv'][4], 'an errand is no hand-off')

    def test_what_a_finished_sub_session_still_owes_goes_to_its_parent_too(self):
        self.chain('Where things stand.', successor=False, kind='errand', parent='work-bb', parentId='peer-0002')
        a = self.owe('regrade CAT-5')
        theirs = lambda: re.findall(r'^- (p-\w+)', self.run_hive('promises', self_id='peer-0002'), re.M)
        self.run_hive('sent', '--to', 'work-bb', stdin='Paused from sub-session work-aa: waiting on a merge')
        self.assertEqual(theirs(), [])
        for _ in range(2):
            self.run_hive('sent', '--to', 'work-bb', stdin='Debrief from sub-session work-aa: done but for the regrade')
        self.assertEqual((theirs(), self.left()), ([a], [a]), 'nothing is taken from the one that passes it on')
        self.assertEqual(len([r for r in self.log() if r['dir'] == 'passed']), 1)
        self.assertIn(f'work-aa passed on to work-bb what it still owes: 1: {a}', self.run_hive('log'))
        b = self.promise('and the follow-up').strip()
        self.run_hive('done')
        self.assertEqual(theirs(), [a, b], '`done` after more work passes the rest on')
        self.answer = self.spawn('peers-next', '--successor', '--state', self.state(), who='peer-0002')
        self.assertIn(f'- {b} (work-aa, ', self.spawns()[-1]['argv'][4])
        self.run_hive('promise', '--done', f'Done: {a} file {self.a_file()}', self_id='peer-0002')
        self.assertEqual(self.left(), [b], 'closed by the one, it is closed for both')

    def test_a_debrief_passes_promises_to_the_role_it_is_for(self):
        """Read 5, 7: a stand-in that reports to HIRE's Desk is not the Desk, and its promises don't end there."""
        desk = self.hire_desk_check('print("passes")\n')
        self.run_hive('role', *desk, self_id='peer-0002')
        route = dict(zip(('workspace', 'area', 'role'), desk[1::2]))
        self.chain('Where things stand.', successor=False, kind='errand', parent='desk-8', parentId='gone', route=route)
        a = self.owe('regrade CAT-5', ago=40 * 86400)
        self.assertEqual(self.owed(), [a], 'its own successor still has it, however old')
        self.run_hive('sent', '--to', 'work-bb', stdin='Debrief from sub-session work-aa: done but for the regrade')
        self.assertIn(a, self.run_hive('promises', self_id='peer-0002'))
        self.run_hive('promises')
        self.run_hive('role', *desk)      # a later Desk
        self.assertEqual(self.left(), [a])
        p = self.promise('a job of the Desk', ok=False, full=True)
        self.assertEqual((p.returncode, p.stdout), (1, ''))
        self.assertIn("HIRE's Desk keeps what it owes in its hand-off", p.stderr)
        self.assertEqual(self.owed('## Owed\n- CAT-5 regraded'), [a])

    def test_done_is_refused_while_promises_have_nobody_to_go_to(self):
        pid = self.promise('regrade CAT-5').strip()
        p = self.run_hive('done', ok=False, full=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn(f'- {pid} (work-aa, ', p.stderr)
        self.assertFalse([r for r in self.log() if r['dir'] == 'done'] if os.path.exists(os.path.join(os.path.dirname(self.ledger), 'log.ndjson')) else [])
        self.hand_off()
        self.run_hive('done')
        self.promise('and one more, after the hand-off')
        self.run_hive('done')

    def test_a_promise_nobody_answers_for_any_more_can_be_taken_on(self):
        pid = self.owe('regrade CAT-5', by='killed-1')
        self.assertEqual(self.left(), [])
        self.assertIn(pid, self.run_hive('promises', '--all'))
        self.promise('--take', pid)
        self.assertEqual(self.owed(), [pid])
        self.assertEqual(self.promise('--take', 'p-ffffff', ok=False, full=True).returncode, 1)

    def test_a_damaged_ledger_is_said_and_loses_nothing_else(self):
        self.chain('Where things stand.')
        a = self.owe('regrade CAT-5')
        with open(self.ledger, 'a') as f:
            f.write('{"at": 1, "dir": "promised", "id": "p-123')      # a crash, mid-line
        b = self.promise('regrade CAT-6').strip()
        brief = self.hand_off()
        self.assertIn(f'- {a} ', brief)
        self.assertIn(f'- {b} ', brief)
        self.assertRegex(brief, r'Could not be read, so look before you rely on this list: line 3 of \S+promises\.ndjson')
        self.assertIn('Could not be read: lines 3 of', self.run_hive('promises', ok=False, full=True).stderr)
        n = len(self.lines())
        for r in ({'dir': 'promised', 'id': 'p-000001', 'text': 'nobody said it'}, {'dir': 'passed', 'id': a}, {'dir': 'kept', 'id': a},
                  {'dir': 'kept', 'id': a, 'proof': []}, {'dir': 'passed', 'id': 'p-ffffff', 'to': 'x'}, {'dir': 'gone', 'id': a}, {'dir': 'handed', 'from': 'x'},
                  {'dir': 'kept', 'id': a, 'proof': '?'}, {'at': 10 ** 400, 'dir': 'kept', 'id': a, 'proof': 'e1-1'}, {'at': 1e100, 'dir': 'kept', 'id': a, 'proof': 'e1-1'}):
            self.write(r)      # read 7, 16, and read 8, 22
        p = self.run_hive('promises', ok=False, full=True)
        self.assertIn(f"Could not be read: lines 3, {', '.join(str(n + i) for i in range(1, 11))} of", p.stderr)
        self.assertEqual(re.findall(r'^- (p-\w+)', p.stdout, re.M), [a, b])

    def test_every_id_is_listed_however_long_the_list(self):
        self.chain('Where things stand.')
        pids = [self.owe(f'job {n} ' + 'w' * 580) for n in range(2000)]
        brief = self.hand_off()
        self.assertEqual([p for p in pids if p not in brief], [])
        self.assertRegex(brief, r'more, whole in `hive.py promises`: from lead-1, \d\d-\d\d: p-')
        self.assertLess(len(brief), 60_000)

    # --- read 9 (read-3.md, 12-13): a test each, by its number ---

    def up(self, sid, name=None, cwd='/work/repo'):
        """One more live session."""
        p = subprocess.Popen(['sleep', '120'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.register(p.pid, sid, name, cwd)
        return p.pid

    def errand(self, parent, parent_id, **fields):
        """work-aa is an errand of this parent."""
        self.chain('Where things stand.', successor=False, kind='errand', parent=parent, parentId=parent_id, **fields)

    def test_9_1_who_started_and_what_it_gets_is_one_write(self):
        sys.path.insert(0, os.path.dirname(HIVE))
        self.addCleanup(sys.path.remove, os.path.dirname(HIVE))
        import promises
        giver, adds = promises.Session('A', 'aaaa0001'), []
        os.makedirs(os.path.dirname(self.ledger), exist_ok=True)
        with promises.opened(self.ledger) as ledger:
            ledger.add([{'at': 5, 'dir': 'handing', 'from': 'A', 'fromId': 'aaaa0001', 'to': 'B', 'token': 'tok'}])
            p, _ = ledger.record('recorded while B was starting', giver, {'from': 'A', 'fromId': 'aaaa0001'}, [])
            add = ledger.add
            ledger.add = lambda rows: (adds.append(rows), add(rows))
            ledger.started(giver, {'from': 'A', 'fromId': 'aaaa0001'}, 'B', 'bbbb0002', 'tok')
            self.assertEqual([[r['dir'] for r in rows] for rows in adds], [['passed', 'handed']])
            self.assertEqual(ledger.owed(promises.Session('renamed', 'bbbb0002')), [ledger.found[p.id]])

    def test_9_2_a_line_with_any_other_space_in_it_is_no_blank_line(self):
        self.chain('Where things stand.')
        a = self.owe('regrade it')
        line = f'Done: {a} checked {self.hhmm()} by CAT-5'
        for c in '\xa0\u2028\x0b\x0c\x1c\x85\u3000':
            for body in (f'> Example only:\n{c}\n{line}', f'> Example only:\n \t{c}\n\n{line}', f'{line}\n{c}\nbut not yet'):
                self.assertIn('close no promise', self.hand_off(body, ok=False), (hex(ord(c)), body))
        self.assertEqual(self.owed(f'> A header.\n \t \n{line}'), [], 'spaces and tabs are')

    def test_9_3_and_12_one_web_address_is_one_proof_however_it_is_spelled(self):
        self.chain('Where things stand.')
        a, b, at = self.owe('one job'), self.owe('another'), self.hhmm()
        for one in ('https://example.org/a/../5', 'HTTPS://EXAMPLE.ORG/5'.replace('HTTPS', 'https'), 'http://example.org/5', 'https://example.org./%35', 'https://example.org:/5/',
                    'https://example.org//5', 'https://example.org/5?', 'https://example.org/5#', 'https://example.org/&#53;', 'https://example.org:0443/5;',
                    '`https://example.org/5`'):
            self.assertIn('that proof closed another promise', self.hand_off(
                f'Done: {a} checked {at} by https://example.org/5\nDone: {b} checked {at} by {one}', ok=False), one)
            self.assertIn('cites that check', self.hand_off(
                f'Done: {self.owe(f"see (check {at[6:]} by {one}).")} checked {at} by https://example.org/5', ok=False), one)
        for one in ('https://example.org/5<!--example-only-->', 'https://me@example.org/5', 'https://example.org/5\u200b', 'https://ex\xe4mple.org/5', 'https://example.org\\5'):
            self.assertIn('is no web address the hive reads', self.hand_off(f'Done: {a} checked {at} by {one}', ok=False), one)
        for one, two in (('CAT-5', 'CAT-05'), ('#47', '#047'), ('D598', 'D0598')):
            self.assertIn('that proof closed another promise', self.hand_off(f'Done: {a} checked {at} by {one}\nDone: {b} checked {at} by {two}', ok=False))
        self.owed(f'Done: {a} checked {at} by https://example.org/5?run=1#a\nDone: {b} checked {at} by https://example.org/5?run=1#b')
        self.assertEqual(sorted(self.answer['promisesClosed']), [a, b], 'two places on a page are two')
        for command in ('http --version', 'httpstat'):      # it crashed on these
            self.assertNotIn(self.owe(command[:4] + ' works'), self.owed(f'Done: p-{0xabc000 + self.ids:06x} checked {at} by `{command}`'))

    def test_9_4_a_parent_with_no_name_gets_what_its_errand_owes(self):
        self.up('bbbbbbbb-full')
        self.errand('?', 'bbbbbbbb-full')
        a = self.promise('regrade CAT-5').strip()
        self.assertIn('bbbbbbbb', self.run_hive('debrief'))
        self.run_hive('done')
        b = self.promise('regrade CAT-6').strip()
        self.run_hive('sent', '--to', 'bbbbbbbb', stdin='Debrief from sub-session work-aa: done')
        self.assertEqual(self.theirs('bbbbbbbb-full'), [a, b])
        self.spawn('after', '--successor', '--state', self.state(), who='bbbbbbbb-full')
        self.assertIn(a, self.spawns()[-1]['argv'][4])

    def test_9_5_what_an_errand_owes_goes_by_its_parents_id_never_by_a_name_used_again(self):
        self.write({'dir': 'handed', 'from': 'B', 'fromId': 'bbbb0002-B', 'to': 'C', 'toId': 'cccc0003', 'token': 'tok'})
        self.errand('B', 'bbbb0002-B')
        self.up('dddd0004-D', 'B')
        self.up('cccc0003-C', 'C')
        a = self.promise('regrade CAT-5').strip()
        self.run_hive('done')
        self.assertEqual(self.theirs('cccc0003-C'), [a])
        self.assertEqual([r.get('toId') for r in self.records() if r['dir'] == 'passed'], ['bbbb0002-B', 'cccc0003'])
        b = self.promise('regrade CAT-6').strip()
        self.run_hive('sent', '--to', 'B', stdin='Debrief from sub-session work-aa: done')
        self.assertEqual((self.theirs('cccc0003-C'), self.theirs('dddd0004-D')), ([a, b], [a, b]), 'D got the debrief; C is who it was for')

    def test_9_5_a_parent_woken_since_and_the_one_it_handed_on_to_both_get_it(self):
        self.write({'dir': 'handed', 'from': 'B', 'fromId': 'eeee0005-B', 'to': 'C', 'toId': 'cccc0003', 'token': 'tok'})
        self.event(dir='woke', toId='bbbb0002-B', job='eeee0005', to='B')
        self.errand('B', 'bbbb0002-B')
        a = self.promise('regrade CAT-5').strip()
        self.run_hive('done')
        self.assertEqual((self.theirs('eeee0005-B', 'x'), self.theirs('cccc0003-C', 'y')), ([a], [a]))

    def test_9_5_what_goes_to_a_session_reopened_since_reaches_the_one_it_handed_on_to(self):
        """The user opened the asleep parent in a tab (a new id, no wake written), and that one handed its work on."""
        self.up('eeee0005-B', 'B')
        self.transcript('eeee0005-B', '/work/repo', [{'type': 'derived-from', 'sessions': [{'id': 'bbbb0002-B', 'via': 'fork'}]}])
        self.spawn('C', '--successor', '--state', self.state(), who='eeee0005-B')
        self.errand('B', 'bbbb0002-B')
        a = self.promise('regrade CAT-5').strip()
        self.run_hive('done')
        self.assertEqual(self.theirs('abcd1234-C', 'C'), [a])

    def test_9_5_an_errand_whose_parent_is_gone_for_good_says_so(self):
        self.errand('B', 'bbbb0002-B')
        a = self.promise('regrade CAT-5').strip()
        p = self.run_hive('done', full=True)
        self.assertIn('B, which what work-aa still owes goes to, is gone', p.stderr)
        self.assertIn(a, self.run_hive('promises', '--all'))

    def test_9_5_of_two_live_sessions_with_one_name_the_parent_gets_it(self):
        self.up('bbbb0002-B', 'twin')
        self.up('dddd0004-D', 'twin')
        self.errand('twin', 'bbbb0002-B')
        a = self.promise('regrade CAT-5').strip()
        self.run_hive('sent', '--to', 'twin', stdin='Debrief from sub-session work-aa: done')
        self.assertIn(a, self.theirs('bbbb0002-B'))

    def test_9_6_a_successor_nobody_wrote_down_says_itself_who_it_is(self):
        """The spawner died between the launch and its records; the successor was renamed since."""
        a = self.promise('regrade CAT-5').strip()
        self.hand_off()
        opening = self.spawns()[-1]['argv'][4]
        os.remove(os.path.join(self.home, '.claude', 'session-hive', 'children.json'))
        lines = self.lines()
        self.assertIn('"dir": "handed"', lines[-1])
        with open(self.ledger, 'w') as f:
            f.writelines(lines[:-1])
        b = self.promise('recorded after the crash').strip()
        self.transcript('abcd1234-and-more', '/work/repo', [{'type': 'mode'}, {'type': 'user', 'origin': {'kind': 'human'}, 'message': {'content': opening}}])
        self.assertEqual(self.theirs('abcd1234-and-more', 'renamed'), [a, b])
        self.assertEqual([r['toId'] for r in self.records() if r['dir'] == 'handed'], ['abcd1234-and-more'], 'written down now, once')
        c = self.promise('and one more').strip()
        self.assertEqual(self.theirs('abcd1234-and-more'), [a, b, c])
        self.spawn('third', '--successor', '--state', self.state(), who='abcd1234-and-more')
        self.assertIn(c, self.spawns()[-1]['argv'][4])
        self.transcript('ffff0006-x', '/work/repo', [{'type': 'user', 'message': {'content': f'Why does this brief say so?\n\n{opening}'}}])
        self.assertEqual(self.theirs('ffff0006-x', 'reader'), [], 'one that only quotes it is nobody')

    def test_9_7_a_session_woken_by_anyone_is_the_one_it_was(self):
        """auto-resume writes a wake only to its own file, in a sentence (37 of the 146 real ones, 12-13)."""
        a = self.promise('regrade CAT-5').strip()
        for n, (was, said, now) in enumerate((('me-0001', 'bbbb0002', 'bbbb0002-x'), ('bbbb0002-x', 'continued in the background as job cccc0003', 'cccc0003-x'),
                                              ('cccc0003-x', 'continued in the background as job dddd0004 (from /work/repo: not trusted)', 'dddd0004-x'))):
            with open(os.path.join(self.home, '.claude', 'session-hive', 'wakes.ndjson'), 'a') as f:
                f.write(json.dumps({'at': 5 + n, 'name': 'x', 'sessionId': was, 'by': 'auto-resume', 'said': said}) + '\n')
            self.assertEqual(self.theirs(now, f'renamed-{n}'), [a], said)
        self.transcript('eeee0005-x', '/work/repo', [{'type': 'derived-from', 'sessions': [{'id': 'dddd0004-x', 'via': 'fork'}]}])
        self.assertEqual(self.theirs('eeee0005-x', 'opened-in-a-tab'), [a], 'and one the user resumed, with no wake at all')

    def test_9_7_an_errand_auto_resume_woke_still_leaves_its_promises_with_its_parent(self):
        self.errand('work-bb', 'peer-0002', bgId='aaaa0001', sessionId=None)
        with open(os.path.join(self.home, '.claude', 'session-hive', 'wakes.ndjson'), 'w') as f:
            f.write(json.dumps({'at': 5, 'name': 'x', 'sessionId': 'aaaa0001-x', 'by': 'auto-resume', 'said': 'continued in the background as job bbbb0002'}) + '\n')
        self.up('bbbb0002-x', 'work-aa-2')
        a = self.promise('regrade CAT-5', self_id='bbbb0002-x').strip()
        self.run_hive('done', self_id='bbbb0002-x')
        self.assertEqual(self.theirs('peer-0002'), [a])

    def test_9_9_a_command_left_running_by_a_closed_session_records_nothing(self):
        old = self.owe('an older one', by='killed-1')
        me = self.me
        self.event(dir='closed', to='work-aa', toId='me-0001', proc=[me['pid'], me['procStart']], **{'from': 'work-bb', 'fromId': 'peer-0002'})
        for args in (('regrade CAT-5',), ('--take', old)):
            p = self.promise(*args, ok=False, full=True)
            self.assertEqual((p.returncode, p.stdout), (1, ''))
            self.assertIn('the hive closed this session', p.stderr)
        self.assertEqual(len(self.records()), 1)
        self.event(dir='closed', to='work-aa', toId='me-0001', proc=[1, 'another'], **{'from': 'work-bb', 'fromId': 'peer-0002'})
        self.promise('opened again since, it records')

    def test_9_10_a_proof_stays_spent_whatever_became_of_the_line_of_its_promise(self):
        self.chain('Where things stand.')
        a, b, checked = self.owe('one job'), self.owe('another'), f'checked {self.hhmm()} by CAT-5'
        self.promise('--done', f'Done: {a} {checked}')
        lines = self.lines()
        with open(self.ledger, 'w') as f:
            f.writelines('{"at": \n' if '"promised"' in ln and a in ln else ln for ln in lines)
        self.assertIn('that proof closed another promise', self.promise('--done', f'Done: {b} {checked}', ok=False, full=True).stderr)

    def test_9_11_a_time_that_came_twice_is_one_time(self):
        zone = os.environ.get('TZ')
        sys.path.insert(0, os.path.dirname(HIVE))
        self.addCleanup(sys.path.remove, os.path.dirname(HIVE))
        import promises

        def back():
            os.environ.pop('TZ') if zone is None else os.environ.update(TZ=zone)
            time.tzset()
        self.addCleanup(back)
        os.environ['TZ'] = 'America/New_York'
        time.tzset()
        p = promises.Promise('p-abcdef', 'a job', time.mktime((2026, 10, 31, 12, 0, 0, 0, 0, -1)), 'x')
        prove = lambda at: promises._proof('Done', f'checked 11-01 {at} by CAT-5', p, '/', [], [])[0]
        with unittest.mock.patch('time.time', return_value=time.mktime((2026, 11, 1, 6, 0, 0, 0, 0, -1))):
            got = [(prove(other), prove('01:30'))[1] for other in ('00:30', '02:30', '03:30', '01:10')]
        self.assertEqual(len(set(got)), 1, got)
        self.assertTrue(got[0])

    def test_9_13_the_hand_off_itself_is_no_proof_by_any_name(self):
        self.chain('Where things stand.')
        a, state = self.owe('regrade it'), os.path.join(self.home, 'state.md')
        for n, held in enumerate((state, self.ledger, self.files[0])):
            with open(state, 'a'):
                pass
            os.link(held, os.path.join(self.home, f'other-{n}.md'))
            os.utime(held)
            self.assertIn('proves nothing', self.hand_off(f'Done: {a} file ~/other-{n}.md', ok=False), held)

    def test_9_14_a_line_changed_in_any_field_is_said(self):
        role = {'workspace': '/work/repo', 'area': 'runner', 'role': 'reviewer'}
        self.run_hive('role', '--workspace', '/work/repo', '--area', 'runner', '--role', 'reviewer')
        a = self.owe('regrade CAT-5', by='old', roles=[role])
        self.assertEqual(self.left(), [a])
        whole = self.lines()[0]
        for was, now in (('"role": "reviewer"', '"role": null'), ('"roles": [', '"rolls": ['), ('CAT-5', 'CAT-6'), ('"from": "old"', '"from": "odd"'), ('"promised"', '"passed"')):
            self.assertIn(was, whole)
            with open(self.ledger, 'w') as f:
                f.write(whole.replace(was, now))
            p = self.run_hive('promises', ok=False, full=True)
            self.assertIn('Could not be read: lines 1 of', p.stderr, now)

    # --- read 10 (read-4.md, 12-13): a test each, by its number ---

    def wakes(self, text):
        with open(os.path.join(self.home, '.claude', 'session-hive', 'wakes.ndjson'), 'a') as f:
            f.write(text)

    def fork(self, sid, *was, rows=()):
        self.transcript(sid, '/work/repo', [{'type': 'derived-from', 'sessions': [{'id': i, 'via': 'fork'} for i in was]}, *rows])

    def module(self):
        sys.path.insert(0, os.path.dirname(HIVE))
        self.addCleanup(sys.path.remove, os.path.dirname(HIVE))
        import promises
        return promises

    def test_10_1_everyone_down_the_parents_line_gets_what_an_errand_owes(self):
        """A started the errand, then handed on to B, and B to C; all are live."""
        self.write({'dir': 'handed', 'from': 'A', 'fromId': 'aaaa0001-A', 'to': 'B', 'toId': 'bbbb0002', 'token': 't1'},
                   {'dir': 'handed', 'from': 'B', 'fromId': 'bbbb0002-B', 'to': 'C', 'toId': 'cccc0003', 'token': 't2'})
        self.chain('Where things stand.', successor=False, kind='errand', parent='A', parentId='aaaa0001-A')
        kids = [{'name': n, 'at': time.time() - 99, 'state': '/x', 'successorOf': p, 'successorOfId': i, 'successor': True, 'handoff': True, 'bgId': b}
                for n, p, i, b in (('B', 'A', 'aaaa0001-A', 'bbbb0002'), ('C', 'B', 'bbbb0002-B', 'cccc0003'))] + self.children_file()
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
            json.dump(kids, f)
        for sid in ('aaaa0001-A', 'bbbb0002-B', 'cccc0003-C'):
            self.up(sid, sid[-1])
        a = self.promise('regrade CAT-5').strip()
        self.assertIn('C ', self.run_hive('debrief'))
        self.run_hive('done')
        self.assertEqual([self.theirs(i) for i in ('aaaa0001-A', 'bbbb0002-B', 'cccc0003-C')], [[a]] * 3)

    def test_10_2_a_session_reopened_twice_is_followed_all_the_way_back(self):
        a = self.promise('regrade CAT-5').strip()
        self.fork('bbbb0002-B', 'me-0001')
        self.fork('cccc0003-C', 'bbbb0002-B')
        self.assertEqual(self.theirs('cccc0003-C', 'elsewhere'), [a])

    def test_10_3_a_successor_that_asks_before_its_start_is_written_down_loses_no_earlier_id(self):
        """B, which was A, starts C; C runs `promises` before B's record of who started."""
        self.fork('bbbb0002-B', 'me-0001')
        self.up('bbbb0002-B', 'B')
        self.spawn('C', '--successor', '--state', self.state(), who='bbbb0002-B')
        lines = self.lines()
        self.assertIn('"dir": "handed"', lines[-1])
        with open(self.ledger, 'w') as f:
            f.writelines(lines[:-1])
        self.assertEqual(self.theirs('abcd1234-C', 'C'), [])
        a = self.promise('recorded by the old id').strip()
        self.assertEqual(self.theirs('abcd1234-C'), [a])

    def test_10_note_3_what_was_recorded_while_a_successor_started_is_said_though_it_asked_first(self):
        promises = self.module()
        os.makedirs(os.path.dirname(self.ledger), exist_ok=True)
        giver, stamp = promises.Session('A', 'aaaa0001'), {'from': 'A', 'fromId': 'aaaa0001'}
        with promises.opened(self.ledger) as ledger:
            ledger.add([{'at': time.time() - 5, 'dir': 'handing', **stamp, 'to': 'B', 'token': 'tok'}])
            p, _ = ledger.record('recorded while B was starting', giver, stamp, [])
            me = promises.Session('B', 'bbbb0002', token='tok')
            ledger.settle(me)
            own, _ = ledger.record("B's own", me, {'from': 'B', 'fromId': 'bbbb0002'}, [])
            self.assertEqual([x.id for x in ledger.started(giver, stamp, 'B', 'bbbb0002', 'tok')], [p.id])
            self.assertEqual(len(ledger.handed), 1)

    def test_10_4_a_start_token_of_its_own_beats_the_record_of_one_who_had_its_name(self):
        a = self.promise('regrade CAT-5').strip()
        self.hand_off()
        opening = self.spawns()[-1]['argv'][4]
        with open(self.ledger, 'r+') as f:
            lines = f.readlines()
            f.seek(0)
            f.writelines(lines[:-1])
            f.truncate()
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
            json.dump([{'name': 'used-again', 'bgId': 'eeee0005', 'token2': 'f' * 16, 'at': 5}], f)
        self.transcript('abcd1234-and-more', '/work/repo', [{'type': 'user', 'message': {'content': opening}}])
        self.assertEqual(self.theirs('abcd1234-and-more', 'used-again'), [a])

    def test_10_5_the_stand_in_of_an_errand_auto_resume_woke_has_its_parent_too(self):
        self.errand('work-bb', 'peer-0002', bgId='aaaa0001', sessionId=None)
        self.wakes(json.dumps({'at': 5, 'name': 'x', 'sessionId': 'aaaa0001-x', 'by': 'auto-resume', 'said': 'continued in the background as job bbbb0002'}) + '\n')
        self.up('bbbb0002-x', 'renamed')
        a = self.promise('regrade CAT-5', self_id='bbbb0002-x').strip()
        self.assertIn('work-bb', self.run_hive('debrief', self_id='bbbb0002-x'))
        self.spawn('stand-in', '--successor', '--state', self.state(), who='bbbb0002-x')
        kid = self.children_file()[-1]
        self.assertEqual((kid['parent'], kid['parentId'], kid['successor']), ('work-bb', 'peer-0002', False))
        self.up('abcd1234-S', 'stand-in')
        self.assertEqual(self.theirs('peer-0002'), [])
        self.run_hive('note', 'Debrief from sub-session stand-in: done', self_id='abcd1234-S')
        self.assertEqual(self.theirs('peer-0002'), [a])

    def test_10_7_a_done_line_in_a_code_block_after_a_list_mark_is_an_example(self):
        self.chain('Where things stand.')
        a = self.owe('regrade it')
        line = f'Done: {a} checked {self.hhmm()} by CAT-5'
        for mark in '-*+':
            self.assertIn('of the shapes', self.hand_off(f'{mark}     {line}', ok=False))
        self.assertEqual(self.owed(f'-    {line}'), [])

    def test_10_9_what_can_still_be_read_of_a_changed_closing_line_stays_spent_and_closing_says_so(self):
        self.chain('Where things stand.')
        a, b, checked = self.owe('one job'), self.owe('another'), f'checked {self.hhmm()} by CAT-5'
        self.promise('--done', f'Done: {a} {checked}')
        lines = self.lines()
        for was, now, held in (('promise --done', 'promise --dome', False), ('cat-5', 'cat-6', True)):
            with open(self.ledger, 'w') as f:
                f.writelines([*lines[:-1], lines[-1].replace(was, now)])
            p = self.promise('--done', f'Done: {b} {checked}', ok=False, full=True)
            self.assertEqual(p.returncode == 0, held)
            self.assertRegex(p.stderr, rf'Could not be read: lines {len(lines)} of .* its proof may look unused')

    def test_10_10_to_14_odd_spellings_of_a_proof(self):
        self.chain('Where things stand.')
        at, proof = self.hhmm(), self.a_file('result.md')
        for text, one in ((f'repeat checked {at[6:]} by CAT-5', 'CAT-05'), (f'repeat checked {at[6:]} by CAT-05', 'CAT-5'), (f'after {at[6:]} by #047', '#47')):
            self.assertIn('cites that check', self.hand_off(f'Done: {self.owe(text)} checked {at} by {one}', ok=False), text)
        a, b = self.owe('one job'), self.owe('another')
        for one in ('https://example.org/5?a=2#', 'https://example.org/5?a=2&', 'https://example.org/5?a=2&#'):
            self.assertIn('that proof closed another', self.hand_off(
                f'Done: {a} checked {at} by https://example.org/5?a=2\nDone: {b} checked {at} by {one}', ok=False), one)
        for text in (f'review --file={proof}', f'OUT={proof} make it', f'see file:{proof}', f'a|{proof}|b'):
            self.assertIn('cites that file', self.hand_off(f'Done: {self.owe(text)} file {proof}', ok=False), text)
        link = os.path.join(self.home, 'link.md')
        os.symlink(proof, link)
        self.assertIn('cites that file', self.hand_off(f"Done: {self.owe(f'OUT={link} make it')} file {proof}", ok=False))
        self.assertIn('is a comment', self.hand_off(f'Done: {a} checked {at} by `# example only`', ok=False))
        for port in ('99999', '0', '65536'):
            self.assertIn('is no web address', self.hand_off(f'Done: {a} checked {at} by https://example.org:{port}/5', ok=False))
        self.assertNotIn(a, self.owed(f'Done: {a} checked {at} by `#47`'))

    def test_10_15_a_wake_line_without_its_line_feed_counts(self):
        a = self.promise('regrade CAT-5').strip()
        self.wakes(json.dumps({'at': 5, 'name': 'x', 'sessionId': 'me-0001', 'by': 'auto-resume', 'said': 'continued in the background as job bbbb0002'}))
        self.assertEqual(self.theirs('bbbb0002-x', 'renamed'), [a])

    def test_10_note_2_a_leap_day_is_a_time_the_year_after(self):
        promises = self.module()
        p = promises.Promise('p-abcdef', 'a job', time.mktime((2028, 2, 1, 12, 0, 0, 0, 0, -1)), 'x')
        with unittest.mock.patch('time.time', return_value=time.mktime((2029, 1, 5, 12, 0, 0, 0, 0, -1))), \
                unittest.mock.patch('time.localtime', side_effect=lambda *x, real=time.localtime: real(*(x or (time.time(),)))):
            self.assertTrue(promises._proof('Done', 'checked 02-29 12:00 by CAT-5', p, '/', [], [])[0])
            self.assertIn('is no time', promises._proof('Done', 'checked 02-30 12:00 by CAT-5', p, '/', [], [])[1])

    # --- read 11 (read-5.md, 12-13): a test each, by its number ---

    def test_11_1_an_errand_of_a_reopened_session_reaches_the_one_it_had_handed_on_to(self):
        """A handed on to B; the user reopened A as C (a new id, no wake written), and C started the errand."""
        self.write({'dir': 'handed', 'from': 'A', 'fromId': 'aaaa0001-A', 'to': 'B', 'toId': 'bbbb0002', 'token': 'tok'})
        self.fork('cccc0003-C', 'aaaa0001-A')
        self.errand('A', 'cccc0003-C')
        self.up('cccc0003-C', 'A-again')
        self.up('bbbb0002-B', 'B')
        a = self.promise('regrade CAT-5').strip()
        self.run_hive('done')
        self.assertEqual([self.theirs(i) for i in ('cccc0003-C', 'bbbb0002-B')], [[a]] * 2)

    def test_11_3_a_parent_woken_and_reopened_beside_it_both_have_what_its_errand_owes(self):
        """A was woken as C, which got the debrief; the user then reopened A itself as D, with C still live."""
        self.event(dir='woke', toId='aaaa0001-A', job='cccc0003', to='A')
        self.errand('A', 'aaaa0001-A')
        self.up('cccc0003-C', 'A')
        a = self.promise('regrade CAT-5').strip()
        self.run_hive('sent', '--to', 'A', stdin='Debrief from sub-session work-aa: done')
        self.fork('dddd0004-D', 'aaaa0001-A')
        self.up('dddd0004-D', 'A-again')
        self.assertEqual([self.theirs(i) for i in ('cccc0003-C', 'dddd0004-D')], [[a]] * 2)

    def test_one_commit_rewritten_is_one_proof(self):
        """A rebase, a cherry-pick or an amend gives a commit another hash and a new time, not new work."""
        repo = self.repo()
        self.me = self.register(os.getpid(), 'me-0001', 'work-aa', repo)
        self.chain('Where things stand.')
        git = lambda *a: subprocess.run(['git', '-C', repo, '-c', 'user.name=t', '-c', 'user.email=t@t', *a], check=True, capture_output=True, text=True).stdout.strip()
        self.commit(repo, ago=20000, word='old')
        git('commit', '-q', '--amend', '--allow-empty', '--no-edit')
        a, b = self.owe('one job'), self.owe('another')
        self.assertIn('is older than the promise', self.hand_off(f"Done: {a} commit {git('rev-parse', 'HEAD')[:9]}", ok=False), 'the old work, moved')
        first = self.commit(repo, ago=60, word='new')
        git('commit', '-q', '--amend', '--allow-empty', '--no-edit')
        second = git('rev-parse', 'HEAD')
        self.assertNotEqual(first, second)
        self.assertIn('that proof closed another', self.hand_off(f'Done: {a} commit {first}\nDone: {b} commit {second}', ok=False))
        self.assertIn('cites that commit', self.hand_off(f"Done: {self.owe(f'look at {first[:9]}')} commit {second}", ok=False))
        self.assertIn(b, self.owed(f'Done: {a} commit {first}'))
        self.assertIn('that proof closed another', self.hand_off(f'Done: {b} commit {second}', ok=False))
        with open(os.path.join(repo, 'work.txt'), 'w') as f:      # read 10, 8
            f.write('some work\n')
        git('add', 'work.txt')
        git('commit', '-q', '-m', 'one wording')
        c = self.owe('a third', ago=60)
        self.assertNotIn(c, self.owed(f"Done: {c} commit {git('rev-parse', 'HEAD')}"))
        git('commit', '-q', '--amend', '-m', 'reworded')
        self.assertIn('that proof closed another', self.hand_off(f"Done: {b} commit {git('rev-parse', 'HEAD')}", ok=False))

    def test_a_list_is_measured_in_bytes(self):
        self.chain('Where things stand.')
        for _ in range(60):
            self.owe('a' + '\U0001f600' * 599)
        self.assertLess(len(self.hand_off().encode()), 40_000)

    def test_promises_recorded_at_once_all_stay(self):
        env = dict(os.environ, HOME=self.home)
        runs = [subprocess.Popen([sys.executable, '-I', HIVE, '--self', 'me-0001', 'promise', f'job {n}'], env=env, stdout=subprocess.PIPE, text=True)
                for n in range(12)]
        said = [r.communicate(timeout=60)[0].strip() for r in runs]
        self.assertEqual(sorted(self.left()), sorted(said))
        self.assertEqual(len(set(said)), 12)

    # --- the map ---

    def a_map(self, body='', name='goal/map.md'):
        path = os.path.join(self.home, name)
        os.makedirs(os.path.join(os.path.dirname(path), 'notes'), exist_ok=True)
        with open(os.path.join(os.path.dirname(path), 'notes', 'design.md'), 'w') as f:
            f.write('# Design\n> How the page is laid out | and why.\n> Status: settled.\n\nText.\n')
        with open(path, 'w') as f:
            f.write(f'# The goal\n> Where everything is.\n> Read first.\n\n{body}')
        return path

    def test_a_map_naming_a_missing_file_is_refused_and_templates_pass(self):
        path = self.a_map('- `notes/`: `design.md` (how), `gone.md`, `desk-<n>.md`, branch `goal-1`, `/fleet`, `build 2/x.md`\n'
                          '- `python3 ~/no/such.py --all` and ~/goal/notes/<day>.md, https://example.com/a/b.md\n')
        why = self.hand_off(f'map: `{path}`', ok=False)
        self.assertIn('names files that are not there (e1213-42)', why)
        self.assertEqual(re.findall(r'^- line (\d+): `(.*)`$', why, re.M), [('5', 'gone.md'), ('6', '~/no/such.py')])
        self.assertIn('could not be read', self.hand_off('map: ~/goal/none.md', ok=False))
        self.assertIn('give its whole path', self.hand_off('map: goal/map.md', ok=False))
        self.assertEqual(self.spawns(), [])
        path = self.a_map('- `notes/`: `design.md`\n')
        self.hand_off('Where things stand.\n- **map:** ~/goal/map.md')
        self.assertEqual(self.answer.get('mapNote'), None)
        self.assertEqual(self.children_file()[-1]['map'], path)

    def test_a_tables_what_it_holds_column_is_filled_from_each_file_and_the_rest_kept(self):
        path = self.a_map('| File | What it holds | Open when |\n|---|---|---|\n| `notes/design.md` | old words | changing it |\n'
                          '| `run.py` | typed by hand | running it |\n| `notes/<day>.md` | a day | looking back |\n\nAfter `run.py`.\n')
        with open(os.path.join(self.home, 'goal', 'run.py'), 'w') as f:
            f.write('print(1)\n')
        self.hand_off(f'map: {path}')
        with open(path) as f:
            text = f.read()
        self.assertIn('| `notes/design.md` | How the page is laid out \\| and why. | changing it |\n'
                      '| `run.py` | typed by hand | running it |\n| `notes/<day>.md` | a day | looking back |\n\nAfter', text)
        self.assertIn('1 "What it holds" cells of', self.answer['mapNote'])
        self.assertIn('stays as typed: run.py', self.answer['mapNote'])
        was = os.stat(path).st_mtime_ns
        self.hand_off(f'map: {path}')
        self.assertEqual(os.stat(path).st_mtime_ns, was, 'nothing changed: not written again')

    def test_what_is_no_path_is_not_checked_and_odd_paths_are_read_whole(self):
        path = self.a_map('')
        os.makedirs(os.path.join(self.home, 'goal', 'My Folder'))
        for name in ('My Folder/a.md', 'b.md'):
            open(os.path.join(self.home, 'goal', name), 'w').close()
        with open(path, 'a') as f:
            f.write('`aaron/fleet-help` `origin/main` `yznaig/headquarters` `@catalyst/bi` `d2dcatalyst.com` `Node.js` `json.dump`\n'
                    '`~/goal/My Folder/a.md`, “~/goal/b.md”, [~/goal/b.md], ~/goal/b.md! ~/goal/b.md— `b.md:12-20` `notes/{design,x}.md`\n')
        self.hand_off(f'map: {path}')
        link = os.path.join(self.home, 'map-link.md')
        os.symlink(path, link)
        self.hand_off(f'map: {link}')

    def test_a_map_line_that_names_none_and_a_closed_line_of_the_maps_own(self):
        for line in ('map: none', 'map: n/a', 'map: (none)', 'Map: no map, this is a role', 'map:\n\nNext words.'):
            self.hand_off(line)
            self.assertNotIn('map', self.children_file()[-1], line)
        self.hand_off(f"map: {self.a_map('- Closed: rounds 1 and 2')}")

    def test_a_row_the_hive_cannot_read_for_sure_keeps_its_typed_words(self):
        rows = ('| `notes/design.md` `a|b` | typed | w |\n', '| `notes/design.md`, `notes/` | both: typed | w |\n')
        for body in [f'| File | What it holds | Open when |\n|---|---|---|\n{x}' for x in rows] + [
                '```\n| File | What it holds | Open when |\n|---|---|---|\n| `notes/design.md` | typed | w |\n```\n']:
            path = self.a_map(body)
            self.hand_off(f'map: {path}')
            with open(path) as f:
                self.assertTrue(f.read().endswith(body), body)

    def test_the_map_line_is_read_whole_outside_pastes_and_names_one_map(self):
        path, spaced, odd = self.a_map(), self.a_map(name='goal/my map.md'), self.a_map(name='goal/[archived](notes)/map.md')
        open(os.path.join(self.home, 'goal', 'my'), 'w').close()
        example = os.path.join(self.home, 'example.md')
        with open(example, 'w') as f:
            f.write('# Example\n')
        for body, want in ((f'```\nmap: {example}\n```\nmap: {path}', path), (f'map: {spaced}', spaced), (f'map: {spaced} (read first)', spaced),
                           (f'**map:** `{spaced}`', spaced), (f'map: {path}, closed rows first', path), (f'map: [the map]({path})', path),
                           (f'map: {path}\n\nAgain:\nmap: `{path}`', path), (f'map: `{odd}`', odd)):
            self.hand_off(body)
            self.assertEqual(self.children_file()[-1].get('map'), want, body)
        self.assertIn('names more than one map', self.hand_off(f'map: {path}, {example}#work', ok=False))
        for body in (f'```\nmap: {example}\n```', f'- > ```\n  > map: {example}\n  > ```', f'> ```\n> map: {example}\n> ```', f'- ```\n  map: {example}\n  ```',
                     f'````\n```\na\n```\nmap: {example}\n````'):
            self.hand_off(body)
            self.assertNotIn('map', self.children_file()[-1], body)
        for body in (f'map: {path}\nmap: {spaced}', f'map: {path} {example}', f'map: {path} (not `{example}`)', f'map: {path}, {example}',
                     f'map: {path} (v2).md'):
            self.assertIn('names more than one map', self.hand_off(body, ok=False), body)
        with open(spaced, 'a') as f:
            f.write('\n')
        with open(spaced) as f:
            text = f.read()
        with open(spaced, 'w') as f:
            f.write(text.replace('> Read first.', '> Closed: 2026-12-13 by x'))
        self.assertIn('which is closed', self.hand_off(f'map: {spaced}', ok=False))

    def test_what_the_hive_fills_in_is_not_checked_and_a_plain_file_cell_is(self):
        head = '| File | What it holds | Open when |\n|---|---|---|\n'
        path = self.a_map(head + '| `work.md` | x | y |\n')
        with open(os.path.join(self.home, 'goal', 'work.md'), 'w') as f:
            f.write('# Work\n> Run `check.py` after installing, see ~/no/such.md and `the rest' + ' of it' * 60 + '`.\n')
        for _ in range(3):
            self.hand_off(f'map: {path}')
        with open(path) as f:
            self.assertIn('| `work.md` | Run `check.py` after installing', f.read())
        path = self.a_map(head + '| gone.md | x | y |\n| [the plan](lost.md) | x | y |\n| notes/design.md | old | y |\n| Node.js notes | x | y |\n')
        self.assertEqual(re.findall(r'^- line (\d+): `(.*)`$', self.hand_off(f'map: {path}', ok=False), re.M), [('7', 'gone.md'), ('8', 'lost.md')])
        path = self.a_map(head + '| notes/design.md | old | y |\n| `notes/` | see `gone.md` | y |\n')
        self.assertIn('line 8: `gone.md`', self.hand_off(f'map: {path}', ok=False), 'words typed by hand are still checked')
        # work.md is there; "old work.md" isn't, and must never get its words
        for cell in ('`old work.md`', 'old work.md'):
            path = self.a_map(head + f'| {cell} | x | y |\n')
            self.assertIn('line 7: `old work.md`', self.hand_off(f'map: {path}', ok=False), cell)
            with open(path) as f:
                self.assertIn(f'| {cell} | x | y |', f.read())
        path = self.a_map(head + '| [work](work.md "docs") | x | y |\n| `python3 work.md` | typed | y |\n| work.md (the old one) | x | y |\n')
        self.hand_off(f'map: {path}')
        with open(path) as f:
            self.assertRegex(f.read(), r'"docs"\) \| Run .*\n\| `python3 work\.md` \| typed \| y \|\n.*one\) \| Run ')
        os.makedirs(os.path.join(self.home, 'goal', 'work'))
        with open(os.path.join(self.home, 'goal', 'work', 'index.md'), 'w') as f:
            f.write('# Work\n> Wrong directory.\n')
        for body in (head + '| `~/goal/work notes.md` | x | y |\n', '- `~/goal/work notes.md`\n'):
            path = self.a_map(body)
            self.assertIn('`~/goal/work notes.md`', self.hand_off(f'map: {path}', ok=False), body)
            with open(path) as f:
                self.assertNotIn('Wrong directory', f.read())
        path = self.a_map(head + '| work.md (and gone.md) | x | y |\n')
        self.assertIn('line 7: `gone.md`', self.hand_off(f'map: {path}', ok=False))
        os.makedirs(os.path.join(self.home, 'goal', 'old notes'))
        with open(os.path.join(self.home, 'goal', 'old notes', 'work.md'), 'w') as f:
            f.write('# Old\n> Archived.\n')
        path = self.a_map(head + '| [`work.md`](<old notes/work.md>) | x | y |\n')
        self.hand_off(f'map: {path}')
        with open(path) as f:
            self.assertIn(') | Archived. | y |', f.read())
        path = self.a_map('| What it holds | File | Open when |\n|---|---|---|\n| x | gone.md | y |\n| x | work.md | y |\n')
        self.assertEqual(re.findall(r'^- line (\d+): `(.*)`$', self.hand_off(f'map: {path}', ok=False), re.M), [('7', 'gone.md')])
        path = self.a_map('| Topic | File | What it holds |\n|---|---|---|\n| About gone.md | `work.md` | x |\n')
        self.hand_off(f'map: {path}')
        path = self.a_map(head + '| notes/design.md | old | y |\n')
        self.hand_off(f'map: {path}')
        with open(path) as f:
            self.assertIn('| notes/design.md | How the page is laid out', f.read())

    def test_a_tables_bare_name_must_be_where_the_row_says(self):
        path = self.a_map('In `notes/`.\n\n| File | What it holds | Open when |\n|---|---|---|\n| `design.md` | x | y |\n')
        self.assertIn('- line 9: `design.md`', self.hand_off(f'map: {path}', ok=False))

    def test_the_goals_final_debrief_closes_its_map_and_no_hand_off_may_point_there(self):
        path = self.a_map('- `notes/design.md`\n')
        self.chain('Where things stand.', 'More.', map=path)
        self.run_hive('sent', '--to', 'work-bb', stdin='Paused from sub-session work-aa: waiting on a merge')
        with open(path) as f:
            self.assertNotIn('Closed', f.read())
        self.run_hive('sent', '--to', 'work-bb', stdin='Debrief from sub-session work-aa: all done')
        with open(path) as f:
            self.assertRegex(f.read(), r"\A# The goal\n> Where everything is\.\n> Read first\.\n> Closed: [\d-]+ [\d:]+ by work-aa's final "
                                       r'debrief\. .*\n\n- `notes/design\.md`\n\Z')
        self.assertIn(f'work-aa finished with the map {path}: closed', self.run_hive('log'))
        self.assertIn('which is closed ("Closed: ', self.hand_off(f'map: {path}', ok=False))

    def test_a_helpers_debrief_leaves_the_map_open_while_the_goals_own_session_uses_it(self):
        path = self.a_map()
        self.chain('Where things stand.', map=path, successor=False)
        self.run_hive('sent', '--to', 'work-bb', stdin='Debrief from sub-session work-aa: my part is done')
        self.assertIn("left open, it is the goal's own session's to close", self.run_hive('log'))
        self.chain('Where things stand.', map=path)
        self.add_log({'at': time.time() - 50, 'dir': 'done', 'from': 'goal-desk-7'})
        self.add_log({'at': time.time() - 40, 'dir': 'cleared', 'from': 'goal-desk-7'})
        kids = [{'name': 'goal-desk-7', 'at': time.time() - 99, 'state': '/x', 'successorOf': 'goal-desk-6', 'successor': True,
                 'sessionId': 'goal-7', 'map': path}] + self.children_file()
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
            json.dump(kids, f)
        self.run_hive('sent', '--to', 'work-bb', stdin='Debrief from sub-session work-aa: my part is done')
        with open(path) as f:
            self.assertNotIn('Closed', f.read())
        self.assertIn('left open, goal-desk-7 still use it', self.run_hive('log'))

    def test_a_map_under_two_names_is_one_map(self):
        path = self.a_map()
        link = os.path.join(self.home, 'map-link.md')
        os.symlink(path, link)
        self.chain('Where things stand.', map=link)
        kids = [{'name': 'goal-desk-7', 'at': time.time() - 99, 'state': '/x', 'successorOf': 'goal-desk-6', 'successor': True,
                 'sessionId': 'goal-7', 'map': path}] + self.children_file()
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
            json.dump(kids, f)
        self.run_hive('done')
        with open(path) as f:
            self.assertNotIn('Closed', f.read())
        self.assertIn('left open, goal-desk-7 still use it', self.run_hive('log'))

    def test_a_goal_run_as_a_sub_session_closes_its_map_on_the_debrief_it_owes(self):
        """Through what a real one does: `debrief` names who gets it, then the send hook reads what was sent."""
        os.makedirs(os.path.join(self.home, 'My Project'))
        os.symlink(self.a_map(), os.path.join(self.home, 'My Project', 'alias.md'))
        self.a_map(name='other/map.md')
        for given, shut in (('Carry on the goal.', True), ('Do part 2 of the goal; its map is ~/goal/map.md.', False),
                            ('Its map is "~/My Project/alias.md".', False), ('Its map: goal/map.md', False), ('Its map is `~/goal/map.md`.', False),
                            ('Its map is `~/My Project/alias.md`.', False), ('Read [the goal map](<~/goal/map.md>).', False), ('See map.md.', False), ('Do part 2.\nmap:~/goal/map.md', False), ('Read **goal/map.md** first.', False),
                            ('Read ~/other/map.md for background. Build a new map for this goal.', True)):
            path = self.a_map()
            self.transcript('lead-1-sid', '/work/repo', [{'type': 'user', 'origin': {'kind': 'human'}, 'message': {'content':
                      f'You are **lead-1**, an errand sub-session that work-bb started.\n\n## Brief\n\n{given}'}}])
            self.chain('Where things stand.', 'More.', map=path, successor=False, kind='errand', parent='work-bb', parentId='peer-0002')
            kids = self.children_file()
            kids[0]['transcript'] = os.path.join(self.home, '.claude', 'projects', '-work-repo', 'lead-1-sid.jsonl')
            with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json'), 'w') as f:
                json.dump(kids, f)
            self.assertIn('work-bb', self.run_hive('debrief'))
            self.run_hive('sent', '--to', 'work-bb', stdin='Debrief from sub-session work-aa: all done')
            with open(path) as f:
                self.assertEqual('> Closed: ' in f.read(), shut, given)

    def test_done_closes_the_map_of_a_session_that_owes_no_debrief(self):
        path = self.a_map()
        self.chain('Where things stand.', map=path)
        self.run_hive('done')
        with open(path) as f:
            self.assertIn('> Closed: ', f.read())

    def a_json_map(self, name='goal/walk-map.json'):
        """A file a program reads, with a line that would be a map's table row; (its path, its bytes)."""
        path = self.a_map(name=name)
        with open(path, 'wb') as f:
            f.write(b'{"rows": [\r\n"one",\n"two"]}')
        with open(path, 'rb') as f:
            return path, f.read()

    def test_the_closed_line_goes_only_into_a_markdown_map(self):
        """12-26: 3x-walk-4's debrief put it at the top of progress/walk-map.json, and nothing could read that until 12-28."""
        path, was = self.a_json_map()
        link = os.path.join(self.home, 'goal', 'looks-like.md')
        os.symlink(path, link)
        for named in (path, link):
            for how in (['done'], ['sent', '--to', 'work-bb']):
                self.chain('Where things stand.', map=named)       # recorded by a hand-off before the spawn refused it
                said = self.run_hive(*how, stdin='Debrief from sub-session work-aa: all done')
                with open(path, 'rb') as f:
                    self.assertEqual(f.read(), was, (named, how))
                self.assertIn(f'No `> Closed:` line was written into {named}: ', said, how)
                self.assertIn('is not a Markdown file', said, how)
                self.assertIn(f'finished with the map {named}: not closed (', self.run_hive('log'))

    def test_a_hand_off_may_not_name_a_map_that_is_not_markdown(self):
        path, was = self.a_json_map()
        link = os.path.join(self.home, 'goal', 'looks-like.md')
        os.symlink(path, link)
        for named in (path, link):
            self.assertIn('is not a Markdown file', self.hand_off(f'map: `{named}`', ok=False))
        self.assertEqual(self.spawns(), [])
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), was)
        self.chain('Where things stand.', map=path)
        self.hand_off()
        self.assertNotIn('mapNote', self.answer, 'never told to name again what would be refused')

    def test_a_hand_off_that_drops_the_map_it_started_from_is_told(self):
        path = self.a_map()
        self.chain('Where things stand.', map=path)
        self.hand_off()
        self.assertIn(f'named the map {path} and this one names none', self.answer['mapNote'])


class Step(unittest.TestCase):
    """A spawn in HIRE names the step of the build order it serves (e1230-47). Borrows Hive's fixtures, not its tests."""
    (register, transcript, fake_claude, spawns, run_hive, log, spawn, kind_flags, state) = (
        Hive.register, Hive.transcript, Hive.fake_claude, Hive.spawns, Hive.run_hive, Hive.log, Hive.spawn,
        Hive.kind_flags, Hive.state)
    default_kind = 'errand'
    STEPS = ('TEST walk', 'Jake 1: phones')

    def setUp(self):
        Hive.setUp(self)
        self.hire = os.path.join(self.home, 'hire')
        os.makedirs(os.path.join(self.hire, 'docs', 'pass-off', 'priorities'))
        self.register(os.getpid(), 'me-0001', 'work-aa', self.hire)
        self.order()

    def order(self, text=None):
        path = os.path.join(self.hire, 'docs', 'pass-off', 'priorities', 'order.json')
        if text is None:
            text = json.dumps({'steps': [{'name': n} for n in self.STEPS]})
        with open(path, 'wb') as f:
            f.write(text if isinstance(text, bytes) else text.encode())

    def kids(self):
        with open(os.path.join(self.home, '.claude', 'session-hive', 'children.json')) as f:
            return {k['name']: k for k in json.load(f)}

    def test_no_step_or_one_not_listed_is_refused_and_the_refusal_is_enough_to_retry(self):
        for flags in ((), ('--step', 'Jake 9'), ('--step', 'none'), ('--step', 'none ()'), ('--step', '')):
            r = self.spawn('a', *flags)
            self.assertEqual(r['action'], 'refused', flags)
            for words in ('--step "<name>"', '"TEST walk"', '"Jake 1: phones"', '--step "none (why)"'):
                self.assertIn(words, r['reason'], flags)
        self.assertEqual(self.spawns(), [])

    def test_a_listed_step_or_none_with_a_reason_starts_and_is_kept_on_the_record(self):
        for name, step in (('a', 'Jake 1: phones'), ('b', 'none (hive upkeep)')):
            self.assertEqual(self.spawn(name, '--step', step)['action'], 'started')
            self.assertEqual(self.kids()[name]['step'], step)

    def test_an_order_that_does_not_read_or_holds_no_step_stops_no_spawn(self):
        path = os.path.join(self.hire, 'docs', 'pass-off', 'priorities', 'order.json')
        bad = ('', '{', '[]', '{"steps": []}', '{"steps": {}}', '{"steps": [1]}', '{"steps": [{"name": 7}]}',
               '{"steps": null}', b'\xff\xfe\x00', '[' * 100000)
        for n, text in enumerate(bad):
            self.order(text)
            self.assertEqual(self.spawn(f's{n}')['action'], 'started', text[:20])
        os.remove(path)
        self.assertEqual(self.spawn('gone')['action'], 'started')
        os.mkdir(path)
        self.assertEqual(self.spawn('a-folder')['action'], 'started')

    def test_a_folder_outside_hire_is_never_refused(self):
        self.register(os.getpid(), 'me-0001', 'work-aa', '/work/repo')
        self.assertEqual(self.spawn('a')['action'], 'started')

    def test_the_switch_in_config_json_turns_the_check_off(self):
        hive = os.path.join(self.home, '.claude', 'session-hive')
        os.makedirs(hive, exist_ok=True)
        with open(os.path.join(hive, 'config.json'), 'w') as f:
            json.dump({'stepCheck': False}, f)
        self.assertEqual(self.spawn('a')['action'], 'started')
        self.assertEqual(json.loads(self.run_hive('steps')), {'off': True})

    def as_child(self, step):
        hive = os.path.join(self.home, '.claude', 'session-hive')
        os.makedirs(hive, exist_ok=True)
        with open(os.path.join(hive, 'children.json'), 'w') as f:
            json.dump([{'name': 'work-aa', 'sessionId': 'me-0001', 'parent': 'work-bb', 'parentId': 'peer-0002',
                        'kind': 'errand', **({'step': step} if step else {})}], f)

    def test_a_successor_keeps_the_step_with_nothing_typed(self):
        for was in ('Jake 1: phones', 'a step since renamed'):
            self.as_child(was)
            self.assertEqual(self.spawn('next', '--successor')['action'], 'started', was)
            self.assertEqual(self.kids()['next']['step'], was)

    def test_a_successor_of_a_session_with_no_step_starts_too(self):
        self.assertEqual(self.spawn('next', '--successor')['action'], 'started')
        self.assertNotIn('step', self.kids()['next'])

    def test_steps_names_the_live_sessions_on_each(self):
        self.as_child('Jake 1: phones')
        self.assertEqual(json.loads(self.run_hive('steps', self_id=None)),
                         {'steps': {'Jake 1: phones': ['work-aa']}})

    def test_a_successors_mistyped_step_is_said_and_the_one_it_takes_over_is_kept(self):
        self.as_child('TEST walk')
        r = self.spawn('next', '--successor', '--step', 'phones')
        self.assertIn('"phones" is no step', r['stepNote'])
        self.assertEqual(self.kids()['next']['step'], 'TEST walk')

    def test_a_session_that_sent_its_final_debrief_is_on_no_step(self):
        self.as_child('TEST walk')
        for n, (mark, left) in enumerate((('done', {}), ('paused', {'TEST walk': ['work-aa']}))):
            with open(os.path.join(self.home, '.claude', 'session-hive', 'log.ndjson'), 'a') as f:
                f.write(json.dumps({'at': time.time() + n, 'dir': mark, 'fromId': 'me-0001'}) + '\n')
            self.assertEqual(json.loads(self.run_hive('steps', self_id=None)), {'steps': left}, mark)

    def test_steps_follows_a_session_auto_resume_woke_under_a_new_id(self):
        self.as_child('TEST walk')
        self.register(os.getpid(), 'woken-0009', 'work-zz', self.hire)
        with open(os.path.join(self.home, '.claude', 'session-hive', 'log.ndjson'), 'a') as f:
            f.write(json.dumps({'at': time.time(), 'dir': 'woke', 'toId': 'me-0001', 'job': 'woken-0009'}) + '\n')
        self.assertEqual(json.loads(self.run_hive('steps', self_id=None)), {'steps': {'TEST walk': ['work-zz']}})


if __name__ == '__main__':
    unittest.main()
