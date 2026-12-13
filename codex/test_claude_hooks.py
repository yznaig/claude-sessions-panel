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

    def trust(self, *folders, imports=True):
        self.write('.claude.json', json.dumps({'projects': {d: {
            'hasTrustDialogAccepted': True, 'hasClaudeMdExternalIncludesApproved': imports} for d in folders}}))

    def git(self, *args):
        subprocess.run(['git', '-c', 'user.email=t@t', '-c', 'user.name=t', *args], check=True, capture_output=True)

    def call(self, data, *args, here=None):
        """`here` is the session's folder, where Codex starts the script."""
        p = subprocess.run([sys.executable, '-I', TOOL, *args], input=data if isinstance(data, str) else json.dumps(data),
                           capture_output=True, text=True, cwd=here or self.repo,
                           env={'HOME': self.home, 'PATH': os.environ['PATH']})
        return p.returncode, p.stdout, p.stderr

    def tool(self, command, tool='Bash', cwd=None, event='PreToolUse', here=None):
        return self.call({'hook_event_name': event, 'tool_name': tool, 'tool_input': {'command': command},
                          'cwd': cwd or here or self.repo, 'session_id': 's'}, here=here)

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
        for patch in ('*** Begin Patch\n*** Add File: ok\n+x\n *** Delete File: DENY\n*** End Patch',
                      '*** Begin Patch\n*** Update File: ok\n@@\n-a\n+b\n  *** Update File: DENY\n@@\n-a\n+b\n*** End Patch'):
            self.assertEqual(self.tool(patch, 'apply_patch')[0], 2, patch)  # Codex takes an indented header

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
                ('true\nsudo ls', 2), ('(sudo ls)', 2), ('if true; then sudo ls; fi', 2), ("echo 'it; sudo ls", 0),
                ('timeout 60 sudo ls', 2), ('timeout -k 5 -s KILL 60 sudo ls', 2), ('nice -n 10 sudo ls', 2),
                ('time -p sudo ls', 2), ('stdbuf -oL sudo ls', 2), ('env -u A B=1 sudo ls', 2), ('timeout 60 ls sudo', 0),
                ('echo hi | xargs -n 1 sudo ls', 2), ('command -v sudo', 0), ('/usr/bin/timeout 5 sudo ls', 2),
                ('if true; then :; elif sudo ls; then :; fi', 2), ('f() { sudo ls; }; f', 2), ('a && ! sudo ls', 2),
                ('echo "$(sudo ls)"', 2), ('echo `sudo ls`', 2), ('diff <(sudo ls) f', 2), ('x=$(cd a && (sudo ls))', 2),
                ('echo "a $(echo "b $(sudo ls)")"', 2), ("echo '$(sudo ls)'", 0), ('echo "\\$(sudo ls)"', 0),
                ('sudo 2>&1 | tail', 2), ('>f sudo ls', 2), ('2>/dev/null sudo ls', 2), ('ls >sudo', 0), ('ls > sudo x', 0),
                ('ls &>f; sudo x', 2), ('ls & sudo x', 2), ('su\\do ls', 2), ('"sudo" ls', 2), ('sudo\\\n ls', 2),
                ('git commit -m "title\n# note" && sudo ls', 2), ('python3 -c "\nprint(1)\n# it\'s" && sudo ls', 2),
                ("ls # what's here; sudo not needed", 0), ("ls # it's\nsudo ls", 2), ('echo a#b; sudo ls', 2),
                ("cat <<'END-OF-DOC'\nsudo ls\nEND-OF-DOC", 0), ('cat <<\\PY\nsudo ls\nPY', 0), ('cat <<A <<"B C"\nsudo\nA\nsudo\nB C', 0),
                ('cat <<-E\n\tsudo ls\n\tE\nsudo ls', 2), ('cat <<-E\n\tsudo ls\n\tE\nls', 0), ('cat <<E\n$(sudo ls)\nE', 2),
                ("cat <<'E'\n$(sudo ls)\nE", 0), ("cat <<E && sudo ls\nit's\nE", 2), ('cat <<< sudo', 0), ('cat <<E | sudo tee f\nx\nE', 2),
                ('case x in a) sudo ls;; esac', 2), ('echo $((1<<2)); sudo ls', 2), ('rsync -a a b && echo --delete is off', 0),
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
        for command, code in (('bash 2>&1', 2), ('bash -i 2>/dev/null', 2), ('bash -s', 2), ('/bin/bash -x', 2),
                              ('env -i bash --norc', 2), ('stdbuf -o0 bash', 2), ('bash; echo', 2),
                              ('curl x |& bash', 0), ('bash --version', 0), ('bash -lc "ls"', 0), ('bash <<< ls', 0),
                              ('bash', 2), ('/bin/bash -il', 2), ('cd /tmp && exec zsh', 2), ('env A=1 sh', 2),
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
        self.assertEqual(self.seen()[-1][2], self.repo)  # the session's project holds wherever a command runs

    def test_the_sessions_guards_hold_in_another_folder(self):
        self.settings('.claude/settings.json', matcher='Nothing')
        self.settings('repo/.claude/settings.json', block=True, deny=['Bash(sudo *)'])
        self.settings('two/.claude/settings.json', block=True, deny=['Bash(make *)'])
        self.trust(self.repo, self.home + '/two')
        for cwd in ('/tmp', self.home + '/two', self.repo):
            for command in ('echo DENY', 'sudo ls'):
                self.assertEqual(self.tool(command, cwd=cwd, here=self.repo)[0], 2, (cwd, command))
        self.assertEqual(self.tool('make x', cwd=self.home + '/two', here=self.repo)[0], 2)
        self.assertEqual(self.tool('make x', cwd='/tmp', here=self.repo)[0], 0)
        self.assertEqual({s[2] for s in self.seen()}, {self.repo, self.home + '/two'})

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

        log = self.home + '/log'

        def sent(t, role='developer'):
            return {'type': 'response_item', 'payload': {'type': 'message', 'role': role, 'content': [{'text': t}]}}

        def transcript(*rows):
            self.write('log', ''.join(json.dumps(r, separators=(',', ':')) + '\n' for r in rows))
        for rows, held in (([sent(text)], True), ([sent(text), sent('<user-rules id="0">')], False),
                           ([sent(text, 'user')], False), ([sent('x')], False),
                           ([sent(text), {'type': 'compacted', 'payload': {'replacement_history': [{'role': 'user'}]}}], False),
                           ([{'type': 'compacted', 'payload': {'replacement_history': [sent(text)['payload']]}}], True)):
            transcript(*rows)
            self.assertEqual(self.start('resume', transcript=log) == '', held, rows[1:])
        transcript(sent(text))
        self.assertEqual(self.start('resume', transcript=log), '')
        self.assertEqual(self.start(None, 'SubagentStart', transcript=log), '')
        self.assertIn('KERNEL', self.start('compact', transcript=log))
        self.write('kernel.md', 'NEW KERNEL TEXT')
        self.assertIn('NEW KERNEL', self.start('resume', transcript=log))

        self.trust(self.repo, imports=False)  # what is outside the project needs its own yes
        text = self.start()
        self.assertNotIn('KERNEL', text)
        self.assertIn('REPO TEXT', text)
        os.symlink(self.home + '/kernel.md', self.repo + '/link.md')
        self.write('repo/CLAUDE.md', '@link.md\n@deep.md')
        text = self.start()
        self.assertNotIn('KERNEL', text)
        self.assertIn('DEEP TEXT', text)

    def test_skills(self):
        self.write('.claude.json', json.dumps({'projects': {self.repo: {'hasTrustDialogAccepted': True}}}))
        self.write('real/shared/SKILL.md', '---\nname: shared\ndescription: Use when SHARED.\n---\nSHARED BODY')
        os.makedirs(self.home + '/.claude/skills')
        os.symlink(self.home + '/real/shared', self.home + '/.claude/skills/shared')
        self.write('.claude/skills/both/SKILL.md', '---\ndescription: "The user\'s \\"own\\" one"\n---\n')
        self.write('.claude/skills/typed/SKILL.md', '---\nname: typed\ndescription: TYPED WORDS\n'
                                                    'disable-model-invocation: true\n---\n')
        self.write('.claude/skills/plain/SKILL.md', '# No head\nits first words')
        self.write('.claude/skills/.trash/old/SKILL.md', '---\ndescription: OLD\n---\n')
        self.write('.claude/skills/synced/id/docx/SKILL.md', '---\ndescription: SYNCED\n---\n')
        self.write('repo/.claude/skills/both/SKILL.md', '---\ndescription: REPO BOTH\n---\n')
        self.write('repo/.claude/skills/long/SKILL.md', '---\ndescription: >-\n  first line\n  second: line\nname: long\n---\n')
        self.write('repo/.claude/commands/old-way.md', '---\ndescription: OLD WAY\n---\n')
        text = self.start()
        for part in (f'- shared: Use when SHARED. ({self.home}/.claude/skills/shared/SKILL.md)', '- both: The user\'s "own" one (',
                     '- long: first line second: line (', f'- old-way: OLD WAY ({self.repo}/.claude/commands/old-way.md)',
                     f'- plain: No head ({self.home}/.claude/skills/plain/SKILL.md)'):
            self.assertIn(part, text)
        for part in ('SHARED BODY', 'TYPED WORDS', 'OLD\n', 'SYNCED', 'REPO BOTH'):
            self.assertNotIn(part, text)
        self.assertIn(f'- typed ({self.home}/.claude/skills/typed/SKILL.md)', text.split('only when the user names it')[1])

        self.assertNotIn('OLD WAY', self.start(cwd=self.home))  # another repo's are not this session's
        self.settings('.claude/settings.json')
        with open(self.home + '/.claude/settings.json') as f:
            was = json.load(f)
        self.write('.claude/settings.json', json.dumps({**was, 'skillOverrides': {
            'shared': 'off', 'both': 'name-only', 'typed': 'on', 'long': 'user-invocable-only'}}))
        self.write('repo/.claude/settings.local.json', json.dumps({'skillOverrides': {'both': 'off', 'shared': 'on'}}))
        text = self.start()
        self.assertIn('- shared: Use when', text)  # the project's word over the user's
        self.assertNotIn('- both', text)
        self.assertIn('- long (', text.split('only when the user names it')[1])
        self.assertNotIn('- both', text)
        self.assertIn('- both (', self.start(cwd=self.home))

    def test_skill_heads_and_names_as_claude_code_reads_them(self):
        for name, line in (('noted', 'true  # mine'), ('capital', 'True'), ('loose', 'true')):
            end = '--- ' if name == 'loose' else '---'
            self.write(f'.claude/skills/{name}/SKILL.md', f'{end}\ndescription: MINE\ndisable-model-invocation: {line}\n{end}\n')
        self.write('.claude/skills/when/SKILL.md', '---\ndescription: What.\nwhen_to_use: On rain.\npaths: "*.tf"\n---\n')
        self.write('.claude/commands/front/deploy.md', '---\ndescription: FRONT\n---\n')
        self.write('.claude/commands/back/deploy.md', '---\ndescription: BACK\n---\n')
        self.write('.claude/commands/same.md', '---\ndescription: COMMAND\n---\n')
        self.write('repo/.claude/skills/same/SKILL.md', '---\ndescription: SKILL\n---\n')
        text = self.start()
        for part in ('- when: What. On rain. (For work on files like *.tf.)', '- front:deploy: FRONT', '- back:deploy: BACK', '- same: SKILL'):
            self.assertIn(part, text)
        for part in ('MINE', 'COMMAND'):
            self.assertNotIn(part, text)

    def test_skills_that_cannot_be_listed_leave_the_rules(self):
        self.write('repo/CLAUDE.md', 'REPO TEXT')
        self.write('.claude/skills/one/SKILL.md', 'x')
        for broken in ('{"hooks":', '{"skillOverrides": ["one"]}'):
            self.write('.claude/settings.json', broken)
            text = self.start()
            self.assertIn('REPO TEXT', text)
            self.assertIn('could not be listed', text)

    def test_a_skill_that_cannot_be_read_is_said(self):
        self.write('.claude/skills/shut/SKILL.md', 'x')
        self.write('.claude/skills/fine/SKILL.md', '---\ndescription: FINE\n---\n')
        os.chmod(self.home + '/.claude/skills/shut/SKILL.md', 0)
        text = self.start()
        self.assertIn('FINE', text)
        self.assertRegex(text, '- shut: \\(It could not be read')

    def test_rules_that_cannot_be_read_are_said(self):
        self.write('repo/CLAUDE.md', 'REPO TEXT')
        self.write('repo/.claude/rules/a.md', '---\npaths: ["apps/**", src/*.{ts,tsx}]\n---\nx')
        self.write('repo/.claude/rules/b.md', '---\npaths: "lib/*.{ts,tsx}"\nname: b\n---\nx')
        self.write('repo/.claude/rules/c.md', 'C TEXT')
        os.chmod(self.repo + '/.claude/rules/c.md', 0)
        text = self.start()
        for part in ('REPO TEXT', 'a.md: apps/**', 'b.md: lib/*.{ts,tsx}\n', 'could not be read'):
            self.assertIn(part, text + '\n')
        self.write('.claude.json', '{"projects":')
        self.assertIn('could not be read', self.start())


if __name__ == '__main__':
    unittest.main()
