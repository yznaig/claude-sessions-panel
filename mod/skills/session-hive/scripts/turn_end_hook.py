#!/usr/bin/env python3
"""turn_end_hook.py: the hive's end-of-turn check as a settings Stop hook, for the sessions the mod can't run it in.

On a Team or Enterprise account Claude Code keeps `classic.Stop` from every installed mod, so the check in
mod/hooks/register.ts never runs there; a hook in settings.json does. `hive.py turn-end` decides and words it either
way. This only says whose turn it is to ask: each turn the mod leaves a stamp (session-hive/turn/<session>.json) with
the turn's id and whether it heard the turn's Stop, which it marks before the settings hooks run. Heard, or no stamp
(no mod, a session on its older code, Codex): silence. Should that mark ever be lost, both ask with one turn id, and
hive.py answers a turn once.

It always exits 0, and says nothing unless hive.py did: a failed check lets the turn end. In ~/.claude/settings.json
(python3 answers a missing file with exit 2, which would send every turn back, hence the guards):
  [ -f F ] && python3 -I F || true      with F this file, "timeout": 10
"""
import json
import os
import re
import subprocess
import sys

TURNS = os.path.join(os.path.expanduser('~'), '.claude', 'session-hive', 'turn')
HIVE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'hive.py')
SECONDS = 8   # for hive.py, inside the ten settings.json gives this hook


def main():
    e = json.load(sys.stdin)
    # `agent_id`: a subagent's. Headless runs are left out of the hive, though one may resume a session with a stamp.
    if e.get('stop_hook_active') or e.get('agent_id') or os.environ.get('CLAUDE_CODE_ENTRYPOINT', '').startswith('sdk'):
        return
    sid = e['session_id']
    if not re.fullmatch(r'[\w-]+', sid):
        return
    with open(os.path.join(TURNS, sid + '.json')) as f:
        stamp = json.load(f)
    if stamp['heard'] is not False or not stamp['turn']:
        return
    p = subprocess.run([sys.executable, '-I', HIVE, '--self', sid, 'turn-end', '--turn', stamp['turn']],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=SECONDS)
    text = p.stdout.strip()
    if p.returncode == 0 and text.startswith('[session hive]'):
        print(json.dumps({'decision': 'block', 'reason': text}))


if __name__ == '__main__':
    try:
        main()
    except Exception:
        pass
