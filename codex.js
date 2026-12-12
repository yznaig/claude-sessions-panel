// Codex sessions, in the shapes the panel already reads for Claude Code's: registry records and
// transcripts. Their register is ~/.claude/codex-sessions/<id>.json, written by codex/codex-shared
// next to the one Codex server they run on; no register (codex-shared not set up) means no rows.
//
//   const codex = new CodexSessions()
//   codex.regs() -> registry records ({ sessionId, cwd, name, status, waitingFor, …, codex: true }), read fresh
//   codex.has(id)
//   codex.over(transcripts) -> the same reader, answering for Codex sessions too
//   codex.stop(id) -> interrupts the turn it is on; resolves to whether that worked
//
// A Codex session has no process of its own: the server loads it when someone writes in it and lets go
// of it later, which changes nothing for you, so it is idle either way and never asleep. That is also
// why the panel has no process to stop: the X interrupts a turn, and auto-close leaves it alone.
'use strict';
const fs = require('fs');
const path = require('path');
const os = require('os');
const cp = require('child_process');
const { procStartOf } = require('./procs');
const { FRESH, keepAsk, readOn } = require('./transcript');

const registerDir = () => path.join(os.homedir(), '.claude', 'codex-sessions');
// A message another session sent, as the hive hands it over.
const PEER = /<cross-session-message([^>]*)>([\s\S]*?)(?:<\/cross-session-message>|$)/;

// A line of a Codex session file: a turn began, what was asked, how the turn ended. The rest (tool
// calls, instructions, usage) is skipped unparsed.
const KEPT = /"type":"(task_started|task_complete|UserMessage)"/;
function scanLine(entry, line) {
  if (!KEPT.test(line.slice(0, 400))) return;
  let r;
  try { r = JSON.parse(line); } catch { return; }
  const p = (r.type === 'event_msg' && r.payload) || {};
  if (p.type === 'task_started') {
    entry.turnAt = Date.parse(r.timestamp) || entry.turnAt;
    entry.turnByPeer = false;
    entry.reply = '';
  } else if (p.type === 'task_complete') {
    entry.reply = p.last_agent_message || '';
  } else if (p.type === 'item_completed' && p.item && p.item.type === 'UserMessage') {
    const text = (p.item.content || []).map(c => (c && c.text) || '').join(' ');
    const peer = PEER.exec(text);
    entry.turnByPeer = !!peer;
    const from = peer && (/from-name="([^"]+)"/.exec(peer[1]) || [])[1];
    keepAsk(entry, peer ? peer[2] : text, peer ? from || 'another session' : undefined);
  }
}

class CodexSessions {
  constructor() { this.recs = new Map(); this.read = new Map(); this.regs(); }

  regs() {
    const dir = registerDir();
    let files = [];
    try { files = fs.readdirSync(dir).filter(f => f.endsWith('.json')); } catch { /* not set up */ }
    this.recs = new Map();
    for (const f of files) {
      let r;
      try { r = JSON.parse(fs.readFileSync(path.join(dir, f), 'utf8')); } catch { continue; }
      if (!r || !r.sessionId || !r.status) continue;
      // Its writer gone, nobody can say it still runs.
      if (r.status !== 'idle' && String(procStartOf(r.pid)) !== String(r.procStart)) Object.assign(r, { status: 'idle', waitingFor: '' });
      this.recs.set(r.sessionId, r);
    }
    return [...this.recs.values()].map(r => ({
      sessionId: r.sessionId, cwd: r.cwd, name: r.name, status: r.status, waitingFor: r.waitingFor,
      statusUpdatedAt: r.statusUpdatedAt, startedAt: r.startedAt, kind: 'codex', entrypoint: 'codex', codex: true,
    }));
  }
  has(id) { return this.recs.has(id); }

  transcript(id) {
    const file = this.recs.get(id).path;
    let entry = this.read.get(id);
    if (!entry || !entry.file) this.read.set(id, entry = { ...FRESH, file });
    return readOn(entry, scanLine);
  }

  over(claude) {
    const mine = {
      readTranscript: r => this.transcript(r.sessionId),
      displayName: r => this.recs.get(r.sessionId).name || r.name || String(r.sessionId).slice(0, 8),
      transcriptFor: r => this.recs.get(r.sessionId).path,
      lastWrite: r => { try { return fs.statSync(this.recs.get(r.sessionId).path).mtimeMs; } catch { return 0; } },
      watchingFor: () => '',
      dialogOpen: () => null, // the server's word: it says so itself when one is open
    };
    const both = { ...claude };
    for (const [k, f] of Object.entries(mine)) both[k] = rec => (this.has(rec.sessionId) ? f(rec) : claude[k](rec));
    return both;
  }

  stop(id) {
    const r = this.recs.get(id);
    return new Promise(resolve => {
      try { cp.execFile(r.tool, ['--stop', id], { timeout: 20e3 }, err => resolve(!err)); } catch { resolve(false); }
    });
  }
}

module.exports = { CodexSessions, registerDir };
