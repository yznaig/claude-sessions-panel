"""Checks for origin.py (who started a session), history.py (the closed ones moved out of the user's list) and the
finder's order, each run against a throwaway HOME: python3 -m unittest test_history, in this folder."""
import glob, json, os, re, subprocess, sys, tempfile, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
FINDER = os.path.join(HERE, '..', '..', 'read-sessions', 'scripts', 'find_sessions.py')
OLD = 5 * 86400
BRIEF = {
    'errand': "You are **{n}**, an errand sub-session that {p} started with the user's yes. When the brief below is done, debrief.",
    'sit-down': "You are **{n}**, a sit-down sub-session that {p} started with the user's yes: the user works in this session.",
    'successor': 'You are **{n}**, the successor that {p} started to carry on its work, with the work already approved.',
    'sub-session': "You are **{n}**, a sub-session that {p} started with the user's yes. When the brief below is done, debrief.",
    'timer': "You are **{n}**, a session the 10:00 timer `x-report.timer` started on the Desk's behalf: no report was saved.",
}


def iso(at):
    return time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(at))


class Home(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.hive = os.path.join(self.home, '.claude', 'session-hive')
        os.makedirs(self.hive)
        os.makedirs(os.path.join(self.home, '.claude', 'sessions'))
        self.kids, self.n = [], 0

    def sid(self):
        self.n += 1
        return f'{self.n:08x}-1111-2222-3333-444455556666'

    def put(self, sid, rows, project='-work-repo', login='.claude', age=OLD):
        d = os.path.join(self.home, login, 'projects', project)
        os.makedirs(os.path.join(d, sid, 'subagents'), exist_ok=True)
        path = os.path.join(d, sid + '.jsonl')
        with open(path, 'w') as f:
            f.writelines(json.dumps(r, separators=(',', ':')) + '\n' for r in rows)
        with open(os.path.join(d, sid, 'subagents', 'agent-1.jsonl'), 'w') as f:
            f.write('{"type":"user"}\n')
        os.utime(path, (time.time() - age,) * 2)
        return path

    def said(self, text, entry='cli', kind='human', age=OLD, **kw):
        return {'type': 'user', 'entrypoint': entry, 'uuid': f'u{text[:20]}', 'timestamp': iso(time.time() - age), 'cwd': '/work/repo',
                'message': {'role': 'user', 'content': text}, **({'origin': {'kind': kind}} if kind else {}), **kw}

    def his(self, *texts, name='his talk', **kw):
        sid = self.sid()
        self.put(sid, [{'type': 'custom-title', 'customTitle': name}, *(self.said(t, entry='claude-vscode') for t in texts)], **kw)
        return sid

    def started(self, kind, name, parent='work-desk', typed=(), record=True, **kw):
        """A session another one started, its opening brief, and what was submitted in it later."""
        sid = self.sid()
        self.put(sid, [
            {'type': 'custom-title', 'customTitle': name},
            {'type': 'derived-from', 'sessions': [{'id': 'feedbeef-0000', 'via': 'launch', 'started': sid}]},
            self.said(BRIEF[kind].format(n=name, p=parent) + kw.pop('brief', '')),
            *(t if isinstance(t, dict) else self.said(t) for t in typed)], **kw)
        if record and kind != 'timer':
            self.kid(sid, name, kind, parent)
        return sid

    def kid(self, sid, name, kind, parent='work-desk', **kw):
        self.kids.append({'name': name, 'bgId': sid[:8], 'parent': parent, 'parentId': 'feedbeef-0000', 'at': time.time() - OLD,
                          'cwd': '/work/repo', 'successor': kind == 'successor',
                          **({'kind': kind} if kind in ('errand', 'sit-down') else {}), **kw})

    def job(self, sid, name, state='stopped', age=OLD):
        d = os.path.join(self.home, '.claude', 'jobs', sid[:8])
        os.makedirs(d)
        p = os.path.join(d, 'state.json')
        with open(p, 'w') as f:
            json.dump({'state': state, 'sessionId': sid, 'name': name, 'cwd': '/work/repo', 'updatedAt': iso(time.time() - age),
                       'linkScanPath': self.at(sid)}, f)
        os.utime(p, (time.time() - age,) * 2)
        return p

    def live(self, sid, name):
        """This test process stands in for the session's."""
        with open(f'/proc/{os.getpid()}/stat') as f:
            started = f.read().rsplit(')', 1)[1].split()[19]
        with open(os.path.join(self.home, '.claude', 'sessions', f'{os.getpid()}.json'), 'w') as f:
            json.dump({'pid': os.getpid(), 'sessionId': sid, 'name': name, 'procStart': started, 'cwd': '/work/repo'}, f)

    def write(self, name, body):
        with open(os.path.join(self.hive, name), 'w') as f:
            f.write(body)

    def run_py(self, script, *args, code=0):
        self.write('children.json', json.dumps(self.kids))
        p = subprocess.run([sys.executable, '-I', os.path.join(HERE, script), *args], capture_output=True, text=True, timeout=60,
                           env={**{k: v for k, v in os.environ.items() if k != 'CLAUDE_CONFIG_DIR'}, 'HOME': self.home})
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        self.kids = json.load(open(os.path.join(self.hive, 'children.json')))
        return p.stdout

    def who(self, sid):
        return json.loads(self.run_py('origin.py', 'who', '--json', sid))

    def at(self, sid):
        hits = [p for p in glob.glob(os.path.join(self.home, '.claude*', 'projects', '*', sid + '.jsonl')) if not os.path.islink(p)]
        self.assertEqual(len(hits), 1, hits)
        return hits[0]

    def is_moved(self, sid):
        p = self.at(sid)
        self.assertTrue(os.path.isfile(os.path.join(p[:-6], 'subagents', 'agent-1.jsonl')), 'its folder goes with it')
        return '/.claude-moved/' in p


class Origin(Home):
    def test_each_kind(self):
        for kind in ('errand', 'sit-down', 'sub-session', 'successor'):
            with_record, without = self.started(kind, f'x-{kind}'), self.started(kind, f'y-{kind}', record=False)
            self.assertEqual((self.who(with_record)['who'], self.who(without)['who']), (kind, kind))
        self.assertEqual(self.who(self.started('timer', 'report-1225'))['who'], 'timer')
        self.assertEqual(self.who(self.his('fix the lamp'))['who'], 'user')

    def test_a_brief_he_pasted_into_his_own_tab_is_his(self):
        self.assertEqual(self.who(self.his(BRIEF['errand'].format(n='lamp-fix', p='desk-1')))['who'], 'user')

    def test_a_script_run_and_an_unknown_start(self):
        s, u = self.sid(), self.sid()
        self.put(s, [self.said('grade this', entry='sdk-cli', kind=None)])
        self.put(u, [self.said('do the thing')])
        self.assertEqual((self.who(s)['who'], self.who(u)['who']), ('script', 'unknown'))
        self.assertFalse(self.who(u)['mine'])

    def test_a_desk_by_its_role_or_its_name(self):
        named, held = self.started('successor', 'work-desk-7'), self.started('successor', 'week-planner')
        self.write('log.ndjson', json.dumps({'dir': 'role', 'role': 'desk', 'from': 'week-planner', 'fromId': held}) + '\n')
        self.assertEqual((self.who(named)['who'], self.who(held)['who']), ('desk', 'desk'))
        self.assertEqual(self.who(self.started('errand', 'desk-tools-fix'))['who'], 'errand', 'about the Desk, not one')

    def test_only_the_users_own_turns_count_as_typed(self):
        machine = ['[session hive] Claude Code retired this session', '[keep going] on', '[claude sessions panel] moved', '[auto-resume] back',
                   self.said('Debrief from sub-session x: done', kind='peer'), self.said('<task-notification>x</task-notification>', kind='task-notification'),
                   self.said('[Request interrupted by user]'), {**self.said('a timer said'), 'isMeta': True}]
        self.assertEqual(self.who(self.started('errand', 'a', typed=machine))['typed'], 0)
        queued = {'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': 'and this', 'origin': {'kind': 'human'}}}
        slash = '<command-message>catch-up</command-message> <command-name>/catch-up</command-name>'
        got = self.who(self.started('errand', 'b', typed=[*machine, 'go ahead', queued, slash]))
        self.assertEqual((got['who'], got['typed'], got['mine']), ('errand', 3, True))
        picture = self.said('')
        picture['message']['content'] = [{'type': 'image', 'source': {}}]
        self.assertEqual(self.who(self.started('errand', 'c', typed=[picture]))['typed'], 1)

    def test_a_turn_added_later_is_counted_and_the_rest_not_twice(self):
        sid = self.started('errand', 'a', typed=['one'])
        self.assertEqual(self.who(sid)['typed'], 1)
        with open(self.at(sid), 'a') as f:
            f.write(json.dumps(self.said('two'), separators=(',', ':')) + '\n' + json.dumps(self.said('cut off'), separators=(',', ':'))[:-9])
        self.assertEqual(self.who(sid)['typed'], 2)

    def test_a_resumed_copy_is_what_its_original_was(self):
        for original, kind in ((self.his('mine', name='a'), 'user'), (self.started('sit-down', 'b'), 'sit-down')):
            sid = self.sid()
            self.put(sid, [{'type': 'derived-from', 'sessions': [{'id': original, 'via': 'fork'}, {'id': 'feedbeef-0000', 'via': 'launch', 'started': sid}]},
                           self.said('This session is being continued from a previous conversation', kind=None)])
            self.assertEqual(self.who(sid)['who'], kind)
        lost = self.sid()
        self.put(lost, [{'type': 'derived-from', 'sessions': [{'id': 'gone', 'via': 'fork'}, {'id': 'x', 'via': 'launch'}]}, self.said('go')])
        self.assertEqual(self.who(lost)['who'], 'unknown', 'its original is gone: it may have been the user\'s')

        errand, copy = self.started('errand', 'c'), self.sid()
        self.put(copy, [{'type': 'derived-from', 'sessions': [{'id': errand, 'via': 'fork'}]}, self.said('go ahead')])
        self.assertEqual(self.who(copy)['typed'], 1, 'a copy can open on his own words')


class Finder(Home):
    def find(self, topic):
        self.write('children.json', json.dumps(self.kids))
        p = subprocess.run([sys.executable, '-I', FINDER, 'all', '--topic', topic, '--json'], capture_output=True, text=True, timeout=60,
                           env={**os.environ, 'HOME': self.home})
        self.assertEqual(p.stderr, '')
        return json.loads(p.stdout)

    def test_his_come_first_and_each_says_who_started_it(self):
        self.started('errand', 'lamp-fix', brief=' lamp lamp lamp lamp lamp')
        self.his('a word on the lamp')
        self.started('sit-down', 'lamp-talk')
        self.started('errand', 'driven', brief=' lamp lamp', typed=['go'])
        self.started('successor', 'work-desk-4', brief=' lamp')
        rows = self.find('lamp')
        self.assertEqual(rows[-1]['title'], 'lamp-fix')
        self.assertEqual({r['title']: r['by'] for r in rows}, {
            'lamp-fix': 'errand of work-desk', 'his talk': 'yours', 'lamp-talk': 'sit-down of work-desk',
            'driven': 'errand of work-desk, you typed 1×', 'work-desk-4': 'Desk'})

    def test_an_exact_title_finds_an_errand_first(self):
        self.started('errand', 'runner-lamp-12')
        self.his('what became of runner-lamp-12 and runner-lamp-12', name='runner-lamp-12 talk')
        for topic in ('runner-lamp-12', '"runner-lamp-12"', 'what did runner-lamp-12 do'):
            self.assertEqual(self.find(topic)[0]['title'], 'runner-lamp-12', topic)


class History(Home):
    def nightly(self, code=0):
        return self.run_py('history.py', 'nightly', code=code)

    def test_only_what_others_started_and_he_never_typed_in_moves(self):
        go = [self.started('errand', 'a'), self.started('sub-session', 'b'), self.started('timer', 'report-1225'), self.started('errand', 'far', project='-other')]
        lead = self.started('successor', 'lead-2')
        self.kids[-1]['successorOfId'] = go[0]
        stay = [self.his('hello'), self.started('sit-down', 'c'), self.started('successor', 'work-desk-2'), self.started('errand', 'd', typed=['go']),
                self.started('successor', 'e'), self.started('errand', 'crew', login='.claude-work'), self.started('errand', 'fresh', age=60)]
        own = self.his('my own thread')
        on_his = self.started('successor', 'f')
        self.kids[-1]['successorOfId'] = own
        unknown = self.sid()
        self.put(unknown, [self.said('x')])
        unstamped = self.sid()                               # from before Claude Code said who submitted a prompt
        self.put(unstamped, [self.said(BRIEF['sub-session'].format(n='old', p='desk-1'), kind=None), self.said('and mine', kind=None)])
        self.assertIn('5 moved', self.nightly())
        self.assertEqual([self.is_moved(s) for s in (*go, lead)], [True] * 5)
        self.assertEqual([self.is_moved(s) for s in (*stay, own, on_his, unknown, unstamped)], [False] * 11)
        self.assertIn(' 0 moved', self.nightly())

    def test_a_session_in_use_and_what_it_came_from_stay(self):
        asleep, listed, waits = self.started('errand', 'asleep'), self.started('errand', 'listed'), self.started('errand', 'waits')
        self.job(asleep, 'asleep', state='blocked')
        parent, before, old_copy = self.started('errand', 'parent'), self.started('errand', 'before'), self.started('errand', 'copy')
        now = self.sid()
        self.put(now, [{'type': 'derived-from', 'sessions': [{'id': old_copy, 'via': 'fork'}]}, self.said(BRIEF['errand'].format(n='now', p='parent'))])
        self.kid(now, 'now', 'errand', 'parent', parentId=parent, successorOfId=before)
        self.live(now, 'now')
        os.makedirs(os.path.join(self.home, '.claude', 'sessions-panel'))
        with open(os.path.join(self.home, '.claude', 'sessions-panel', 'w.json'), 'w') as f:
            json.dump({'updatedAt': time.time() * 1000, 'rows': [{'id': listed, 'name': 'listed', 'state': 'closable'}]}, f)
        os.makedirs(os.path.join(self.hive, 'held'))
        open(os.path.join(self.hive, 'held', waits + '.ndjson'), 'w').close()
        self.assertIn(' 0 moved', self.nightly())
        self.assertEqual([self.is_moved(s) for s in (asleep, listed, waits, parent, before, old_copy, now)], [False] * 7)

    def test_saved_paths_follow_and_everything_comes_back_whole(self):
        a, b = self.started('errand', 'a'), self.started('errand', 'b')
        state = self.job(a, 'a')
        was, times = self.at(a), os.stat(state).st_mtime_ns
        whole, stamp = open(was).read(), os.stat(was).st_mtime_ns
        self.kid(self.sid(), 'after', 'successor', transcript=was)
        link = os.path.join(self.home, '.claude', 'projects', '-window', a + '.jsonl')
        os.makedirs(os.path.dirname(link))
        os.symlink(was, link)
        self.nightly()
        new = self.at(a)
        self.assertEqual((open(new).read(), os.stat(new).st_mtime_ns), (whole, stamp))
        self.assertEqual(json.load(open(state))['linkScanPath'], new)
        self.assertEqual(os.stat(state).st_mtime_ns, times)
        self.assertEqual(self.kids[-1]['transcript'], new)
        self.assertFalse(os.path.lexists(link), 'a link to nothing would still be listed')
        self.assertIn('1 put back', self.run_py('history.py', 'back', a[:8]))
        self.assertEqual((self.at(a), self.is_moved(b)), (was, True))
        self.assertEqual((open(was).read(), os.path.realpath(link)), (whole, os.path.realpath(was)))
        self.assertEqual(json.load(open(state))['linkScanPath'], was)
        self.assertEqual(self.kids[-1]['transcript'], was)
        self.nightly()
        self.assertFalse(self.is_moved(a), 'put back by hand: it stays')
        self.assertIn('1 moved', self.run_py('history.py', 'move', a))
        self.assertIn('1 put back', self.run_py('history.py', 'back', '--to-open', a))
        self.assertIn('2 put back', self.run_py('history.py', 'back', '--all'))     # the one opened stays now too
        self.nightly()
        self.assertEqual((self.is_moved(a), self.is_moved(b)), (False, False))

    def cut_off(self, half):
        """A run that died in the middle of a session's move: `half` of the two renames done, and a torn line after it."""
        sid = self.started('errand', f'cut {half}')
        src = self.at(sid)
        dst = src.replace('/.claude/', '/.claude-moved/')
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        for a, b in ((src[:-6], dst[:-6]), (src, dst))[:half]:
            os.rename(a, b)
        with open(os.path.join(self.home, '.claude-moved', 'manifest.ndjson'), 'a') as f:
            f.write('\n' + json.dumps({'op': 'moving', 'id': sid, 'name': 'a', 'who': 'errand', 'from': src, 'to': dst, 'links': []}) + '\n{"op": "mov')
        return sid, src

    def test_a_run_cut_off_is_settled_by_the_next(self):
        (early, _), (typed_in, src), (late, gone) = self.cut_off(0), self.cut_off(1), self.cut_off(2)
        self.kid(self.sid(), 'after', 'successor', transcript=gone)
        os.makedirs(os.path.join(src[:-6], 'subagents'))     # he opened it since: Claude Code made its folder again
        with open(os.path.join(src[:-6], 'subagents', 'agent-2.jsonl'), 'w') as f:
            f.write('{}\n')
        with open(src, 'a') as f:
            f.write(json.dumps(self.said('are you there?'), separators=(',', ':')) + '\n')
        os.utime(src, (time.time() - OLD,) * 2)
        self.nightly()
        self.assertEqual([self.is_moved(s) for s in (early, typed_in, late)], [False, False, True])
        self.assertTrue(os.path.isfile(os.path.join(src[:-6], 'subagents', 'agent-2.jsonl')))
        self.assertEqual(self.kids[-1]['transcript'], self.at(late))
        self.assertIn(' 0 moved', self.nightly())

    def test_records_that_cannot_be_read_stop_the_move(self):
        sid = self.started('errand', 'a')
        torn = os.path.join(self.home, '.claude', 'sessions', '1.json')
        with open(torn, 'w') as f:
            f.write('{"pid": 1, "sess')
        self.assertIn('nothing was moved', self.nightly(code=1))
        self.assertFalse(self.is_moved(sid))
        os.rename(torn, torn.replace('1.json', '999999999.json'))      # its process is gone
        self.nightly()
        self.assertTrue(self.is_moved(sid))

    def test_nothing_is_written_over_and_a_fault_is_said(self):
        sid = self.started('errand', 'a')
        src = self.at(sid)
        self.nightly()
        with open(src, 'w') as f:
            f.write('something new\n')
        self.assertIn('is there already', self.run_py('history.py', 'back', sid, code=1))
        self.assertEqual(open(src).read(), 'something new\n')
        self.assertRegex(self.nightly(code=1), r'(?m)^FAILED .*' + sid[:8])

    def test_a_moved_session_is_the_users_own_login_and_reread_finds_it(self):
        sid = self.started('errand', 'a', typed=[])
        src = self.at(sid)
        self.nightly()
        p = subprocess.run([sys.executable, '-I', os.path.join(HERE, 'hive.py'), 'reread', '--transcript', src], capture_output=True, text=True,
                           env={**os.environ, 'HOME': self.home})
        self.assertEqual(p.returncode, 0, p.stderr)
        code = f'import sys; sys.path.insert(0, {HERE!r}); import hive; print(hive.config_of({self.at(sid)!r}))'
        out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env={**os.environ, 'HOME': self.home}).stdout
        self.assertEqual(out.strip(), 'None', 'no login lives in the moved folder')

    def test_a_wake_puts_it_back_first(self):
        sid = self.started('errand', 'a')
        state = self.job(sid, 'a', state='done', age=20 * 86400)
        self.nightly()
        self.assertTrue(self.is_moved(sid))
        fake = os.path.join(self.home, 'claude')
        with open(fake, 'w') as f:
            f.write(f'#!/bin/sh\ntest -f "{self.home}/.claude/projects/-work-repo/{sid}.jsonl" && test -z "$CLAUDE_CONFIG_DIR" && echo "backgrounded · abcd1234 · a"\n')
        os.chmod(fake, 0o755)
        code = (f'import sys, json; sys.path.insert(0, {HERE!r}); import hive; st = json.load(open({state!r})); st["_stateFile"] = {state!r}; '
                f'st["cwd"] = {self.home!r}; print(hive.resume_bg(st, "hi"))')
        p = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env={**os.environ, 'HOME': self.home, 'HIVE_CLAUDE': fake})
        self.assertIn("(True, 'abcd1234')", p.stdout, p.stderr)


if __name__ == '__main__':
    unittest.main()
