"""python3 codex/test_claude_hooks.py — Claude's guards and rules as Codex gets them, in a throwaway home."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

TOOL = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'claude-hooks')

# One guard that answers every way a guard can, by a word in the command.
GUARD = r'''
import json, os, sys, time
d = json.load(sys.stdin)
said = d["tool_input"].get("command") or d["tool_input"].get("file_path", "")
with open(os.environ["HOME"] + "/seen", "a") as f:
    f.write(json.dumps([d["tool_name"], d["tool_input"], os.environ["CLAUDE_PROJECT_DIR"]]) + "\n")
def out(**k):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": d["hook_event_name"], **k}}))
if "DENY" in said: out(permissionDecision="deny", permissionDecisionReason="no to that")
elif "ASKS" in said: out(permissionDecision="ask", permissionDecisionReason="is it meant?")
elif "EXIT2" in said: sys.exit("") if print("stderr no", file=sys.stderr) else sys.exit(2)
elif "CRASH" in said: raise RuntimeError("boom")
elif "GARBLE" in said: print("Welcome! {")
elif "SLOW" in said: time.sleep(5)
elif "HINT" in said: out(additionalContext="a hint")
'''


class Hooks(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.home = os.path.realpath(d.name)
        self.write('guard.py', GUARD)
        self.repo = self.home + '/repo'
        self.settings('.claude/settings.json', block=True)
        self.git('init', '-q', '-b', 'main', self.repo)
        self.trust(self.repo)

    def write(self, path, text):
        path = os.path.join(self.home, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            f.write(text)

    def settings(self, path, block=False, matcher='Bash|Edit|Write', event='PreToolUse', **permissions):
        hook = {'type': 'command', 'command': 'python3 "$HOME/guard.py"', 'timeout': 1}
        if block:
            hook['onFailure'] = 'block'
        self.write(path, json.dumps({'hooks': {event: [{'matcher': matcher, 'hooks': [hook]}]},
                                     'permissions': permissions}))

    def trust(self, *folders):
        self.write('.claude.json', json.dumps({'projects': {d: {'hasTrustDialogAccepted': True} for d in folders}}))

    def git(self, *args):
        subprocess.run(['git', '-c', 'user.email=t@t', '-c', 'user.name=t', *args], check=True, capture_output=True)

    def call(self, data, *args):
        p = subprocess.run([sys.executable, '-I', TOOL, *args], input=data if isinstance(data, str) else json.dumps(data),
                           capture_output=True, text=True, env={'HOME': self.home, 'PATH': os.environ['PATH']})
        return p.returncode, p.stdout, p.stderr

    def tool(self, command, tool='Bash', cwd=None, event='PreToolUse'):
        return self.call({'hook_event_name': event, 'tool_name': tool, 'tool_input': {'command': command},
                          'cwd': cwd or self.repo, 'session_id': 's'})

    def seen(self):
        with open(self.home + '/seen') as f:
            return [json.loads(line) for line in f]

    def test_each_answer(self):
        for command, code, says in (('fine', 0, ''), ('DENY', 2, 'no to that'), ('ASKS', 2, 'is it meant?'),
                                    ('EXIT2', 2, 'stderr no'), ('CRASH', 2, 'guard.py is broken'),
                                    ('GARBLE', 2, 'guard.py is broken'), ('SLOW', 2, 'guard.py is broken')):
            got, out, err = self.tool('echo ' + command)
            self.assertEqual((got, out), (code, ''), command)
            self.assertIn(says, err)
        self.assertIn("needs the user's okay", self.tool('echo ASKS')[2])
        code, out, _ = self.tool('echo HINT')
        self.assertEqual((code, json.loads(out)['hookSpecificOutput']['additionalContext']), (0, 'a hint'))

    def test_a_hook_that_may_fail_open_does(self):
        self.settings('.claude/settings.json')
        for command in ('CRASH', 'GARBLE', 'SLOW'):
            self.assertEqual(self.tool('echo ' + command), (0, '', ''), command)

    def test_own_failure_blocks(self):
        for data in ('{"hook', '{}', json.dumps({'hook_event_name': 'PreToolUse'})):
            code, _, err = self.call(data)
            self.assertEqual(code, 2)
            self.assertIn('claude-hooks is broken', err)
        self.write('.claude/settings.json', '{"hooks":')
        self.assertEqual(self.tool('echo fine')[0], 2)

    def test_patch_is_one_call_per_file(self):
        patch = ('*** Begin Patch\n*** Add File: new.md\n+one\n+two\n*** Update File: /abs/old.md\n@@\n same\n-was\n+is\n'
                 '*** Move to: moved.md\n*** Delete File: gone it.md\n*** End Patch')
        self.assertEqual(self.tool(patch, 'apply_patch')[0], 0)
        self.assertCountEqual([s[:2] for s in self.seen()], [
            ['Write', {'file_path': self.repo + '/new.md', 'content': 'one\ntwo\n'}],
            ['Edit', {'file_path': '/abs/old.md', 'old_string': 'same\nwas\n', 'new_string': 'same\nis\n'}],
            ['Edit', {'file_path': self.repo + '/moved.md', 'old_string': '', 'new_string': ''}],
            ['Bash', {'command': f"rm '{self.repo}/gone it.md'"}]])
        self.assertEqual(self.tool('*** Begin Patch\n*** Add File: ok\n+x\n*** Add File: DENY\n+x\n*** End Patch',
                                   'apply_patch')[0], 2)
        self.assertEqual(self.tool('*** Begin Patch\n*** End Patch', 'apply_patch')[0], 2)

    def test_a_file_another_session_is_editing_is_refused_once(self):
        os.makedirs(self.home + '/.claude/codex-sessions')
        for name in ('one', 'two'):
            self.write(f'.claude/codex-sessions/id-{name}.json', json.dumps({
                'sessionId': 'id-' + name, 'cwd': self.repo, 'name': name, 'named': True, 'status': 'idle',
                'statusUpdatedAt': 4e12}))

        def edit(session, path):
            return self.call({'hook_event_name': 'PreToolUse', 'tool_name': 'apply_patch', 'cwd': self.repo,
                              'session_id': 'id-' + session, 'tool_input': {
                                  'command': f'*** Begin Patch\n*** Update File: {path}\n@@\n-a\n+b\n*** End Patch'}})
        self.assertEqual(edit('one', '/work/DENY')[0], 2)  # refused by a guard: no claim
        self.assertEqual(edit('one', '/work/a.py')[0], 0)
        code, _, err = edit('two', '/work/a.py')
        self.assertEqual(code, 2)
        self.assertIn('one has been editing /work/a.py', err)
        self.assertEqual(edit('two', '/work/a.py')[0], 0)  # it looked, and goes on
        self.assertNotIn('has been editing', edit('two', '/work/DENY')[2])

    def test_command_rules(self):
        self.settings('.claude/settings.json', deny=['Bash(sudo *)', 'Bash(rsync *--delete*)', 'mcp__x__y'],
                      ask=['Bash(gh pr merge:*)', 'Bash(exact words)'])
        for command, code in (
                ('sudo', 2), ('sudo ls', 2), ('cd /tmp && sudo ls', 2), ('A=1 sudo ls', 2), ('env sudo ls', 2),
                ('true\nsudo ls', 2), ('(sudo ls)', 2), ('if true; then sudo ls; fi', 2), ("echo 'it; sudo ls", 2),
                ('sudoku', 0), ('echo "x; sudo ls"', 0), ('grep sudo f', 0), ('# sudo ls\necho ok', 0),
                ("cat > f <<'E'\nsudo ls\nE\necho ok", 0), ('cat <<E\nx\nE\nsudo ls', 2),
                ('rsync -a --delete a b', 2), ('rsync -a a b', 0), ('gh pr merge 3', 2), ('gh pr "merge" 3', 2),
                ('gh pr view 3', 0), ('exact words', 2), ('exact words more', 0)):
            self.assertEqual(self.tool(command)[0], code, command)
        self.assertIn("needs the user's okay", self.tool('gh pr merge 3')[2])

    def test_path_rules(self):
        self.settings('.claude/settings.json', ask=['Edit(//abs/kept/**)', 'Write(/inside/*.py)', 'Edit(~/note.md)',
                                                    'Edit(*.lock)'])
        for path, code in (('/abs/kept/a/b', 2), ('/abs/other', 0), ('inside/x.py', 2), ('inside/a/x.py', 0),
                           (self.home + '/note.md', 2), ('a/b.lock', 2), ('a/b.lo', 0)):
            patch = f'*** Begin Patch\n*** Update File: {path}\n@@\n-a\n+b\n*** End Patch'
            # /inside is the project's, which is where its settings are: this home has only the user's
            self.assertEqual(self.tool(patch, 'apply_patch')[0], code, path)

    def test_bare_shell(self):
        for command, code in (('bash', 2), ('/bin/bash -il', 2), ('cd /tmp && exec zsh', 2), ('env A=1 sh', 2),
                              ('bash -c true', 0), ('bash run.sh', 0), ('curl x | bash', 0), ('bash < f', 0),
                              ('bash <<E\necho\nE', 0), ('echo bash', 0)):
            self.assertEqual(self.tool(command)[0], code, command)

    def test_project(self):
        self.settings('repo/.claude/settings.local.json')
        self.write('repo/inner/a', 'x')
        self.git('init', '-q', '-b', 'main', self.repo + '/inner')
        self.git('-C', self.repo + '/inner', 'add', '.')
        self.git('-C', self.repo + '/inner', 'commit', '-qm', 'x')
        self.git('-C', self.repo + '/inner', 'worktree', 'add', '-q', self.home + '/elsewhere')
        for cwd in (self.repo, self.repo + '/inner', self.home + '/elsewhere'):
            self.tool('echo ok', cwd=cwd)
            self.assertEqual(self.seen()[-1][2], self.repo, cwd)
        self.tool('echo ok', cwd=self.home + '/not/there')
        self.assertEqual(self.seen()[-1][2], self.home + '/not/there')

    def test_a_repo_nobody_trusted_gives_nothing(self):
        self.settings('.claude/settings.json', matcher='Nothing')
        self.settings('repo/.claude/settings.json')
        self.write('repo/CLAUDE.md', 'REPO TEXT')
        self.tool('echo ok')
        self.assertIn('REPO TEXT', self.start())
        self.assertEqual(len(self.seen()), 1)
        for folders in ([], [self.home + '/rep']):
            self.trust(*folders)
            self.tool('echo ok')
            self.assertEqual((self.start(), len(self.seen())), ('', 1))

    def test_permission_request(self):
        self.settings('.claude/settings.json', event='PermissionRequest', matcher='*', deny=['Bash(sudo:*)'])
        self.write('guard.py', 'import json\nprint(json.dumps({"hookSpecificOutput": {"hookEventName": '
                               '"PermissionRequest", "decision": {"behavior": "deny", "message": "away"}}}))')
        code, out, _ = self.tool('sudo ls', event='PermissionRequest')
        self.assertEqual((code, json.loads(out)['hookSpecificOutput']),
                         (0, {'hookEventName': 'PermissionRequest', 'decision': {'behavior': 'deny', 'message': 'away'}}))
        self.write('guard.py', '')
        self.assertEqual(self.tool('sudo ls', event='PermissionRequest'), (0, '', ''))

    def start(self, source='startup', event='SessionStart', cwd=None, transcript=None):
        code, out, err = self.call({'hook_event_name': event, 'cwd': cwd or self.repo, 'source': source,
                                    'transcript_path': transcript})
        self.assertEqual((code, err), (0, ''))
        return json.loads(out)['hookSpecificOutput']['additionalContext'] if out else ''

    def test_rules(self):
        self.assertEqual(self.start(), '')
        self.write('kernel.md', 'KERNEL TEXT @repo/deep.md')
        self.write('repo/deep.md', 'DEEP TEXT, not `@repo/code.md`, and mail a@repo/mail.md')
        self.write('repo/code.md', 'CODE TEXT')
        self.write('repo/CLAUDE.md', f'@{self.home}/kernel.md\n@~/kernel.md\n@missing.md\nREPO TEXT')
        self.write('repo/.claude/rules/always.md', 'ALWAYS TEXT')
        self.write('repo/.claude/rules/some.md', '---\npaths:\n  - "apps/**"\n---\nSOME TEXT')
        os.makedirs(self.repo + '/sub')
        text = self.start(cwd=self.repo + '/sub')
        for part, times in (('KERNEL TEXT', 1), ('DEEP TEXT', 1), ('REPO TEXT', 1), ('ALWAYS TEXT', 1), ('CODE TEXT', 0),
                            ('SOME TEXT', 0), ('some.md: apps/**', 1)):
            self.assertEqual(text.count(part), times, part)

        self.write('log', json.dumps({'text': text}))
        log = self.home + '/log'
        self.assertEqual(self.start('resume', transcript=log), '')
        self.assertEqual(self.start(None, 'SubagentStart', transcript=log), '')
        self.assertIn('KERNEL', self.start('compact', transcript=log))
        self.write('kernel.md', 'NEW KERNEL TEXT')
        self.assertIn('NEW KERNEL', self.start('resume', transcript=log))


if __name__ == '__main__':
    unittest.main()
