// Codex sessions, in the shapes the panel already reads for Claude Code's: registry records and
// transcripts. Their register is ~/.claude/codex-sessions/<id>.json, written by codex/codex-shared
// next to the one Codex server they run on; no register (codex-shared not set up) means no rows.
//
//   const codex = new CodexSessions()
//   codex.regs() -> registry records ({ sessionId, cwd, name, status, waitingFor, …, codex: true }), read fresh
//   codex.has(id)
//   codex.over(transcripts) -> the same reader, answering for Codex sessions too
//   codex.stop(id) -> interrupts its turn and its subagents'; resolves to whether that worked, once the
//   register says so too
//   codex.sleep(id) -> has VS Code let go of it, so the server frees it; resolves to '' once it has, else why not
//
//   seen(id, where) -> notes that this Codex session was just on screen in this window, for Alt+Q's history;
//   where is 'tab' or 'sidebar'
//   hidden(id) -> notes that it left the screen (its tab closed)
//   readSeen() -> Map id -> { sessionId, shownAt, where, host, hiddenAt } of the Codex sessions VS Code has shown
//
//   windowServer() -> which Codex server this VS Code window talks to: 'shared', 'private' (its own, which
//   can't open these sessions) or null (none started yet)
//
// A Codex session has no process of its own: the server holds it while someone has it open and frees it a
// minute after the last one lets go. A VS Code window keeps every chat it has open, so the server never frees
// those by itself. Put to sleep (by hand, or by auto-close like a Claude session), each window's bridge lets go of
// it, and the panel shows it asleep once the server has freed it (`loaded` false); it wakes when VS Code opens it
// or anyone writes in it. A session the server freed on its own, never put to sleep, reads idle. The X interrupts a
// working one's turn and puts none to sleep: there is no process to stop.
//
// Whether a turn finished is the session file's word (`unfinished` on its transcript), never guessed from
// "no longer running": a stopped turn, or a server that went away, leaves no reply.
// While the register's writer is away (it restarts by itself) its last word stands. After AWAY_MS without
// one the server is gone too, and the session is idle.
'use strict';
const fs = require('fs');
const path = require('path');
const os = require('os');
const cp = require('child_process');
const { procStartOf, childCommands } = require('./procs');
const { FRESH, keepAsk, readOn } = require('./transcript');

const AWAY_MS = 2 * 60e3;
const registerDir = () => path.join(os.homedir(), '.claude', 'codex-sessions');
// When each Codex session was last on screen: <id>.json, written by the panel (a tab shown or closed, a row or Alt+Q
// opening one) and by codex/codex-shared (VS Code opening one or sending it a turn, which is how a chat in Codex's
// own sidebar shows itself, and letting go of one). `host` is the window's extension host, the bridge's parent:
// a look in one window is not on screen in another. Claude sessions' are the session-trail mod's, in
// ~/.claude/session-trail.
const seenDir = () => path.join(os.homedir(), '.claude', 'codex-trail');
const SEEN_KEEP_MS = 7 * 24 * 3600e3;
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
    entry.unfinished = true;
  } else if (p.type === 'task_complete') {
    entry.reply = p.last_agent_message || '';
    entry.unfinished = false;
  } else if (p.type === 'item_completed' && p.item && p.item.type === 'UserMessage') {
    const text = (p.item.content || []).map(c => (c && c.text) || '').join(' ');
    const peer = PEER.exec(text);
    entry.turnByPeer = !!peer;
    const from = peer && (/from-name="([^"]+)"/.exec(peer[1]) || [])[1];
    keepAsk(entry, peer ? peer[2] : text, peer ? from || 'another session' : undefined);
  }
}

function writeSeen(id, rec) {
  const file = path.join(seenDir(), id + '.json');
  try {
    fs.mkdirSync(seenDir(), { recursive: true });
    fs.writeFileSync(file + '.tmp', JSON.stringify(rec));
    fs.renameSync(file + '.tmp', file);
  } catch { /* history goes without it */ }
}

class CodexSessions {
  constructor() {
    this.recs = new Map();
    this.read = new Map();
    this.goneAt = new Map(); // a writer's "pid start" -> when it was first found gone
    this.regs();
    for (const k of this.goneAt.keys()) this.goneAt.set(k, 0); // gone before this panel started
  }

  // How long the process that wrote this record has been away, in ms.
  writerGone(r) {
    if (String(procStartOf(r.pid)) === String(r.procStart)) return 0;
    const k = `${r.pid} ${r.procStart}`;
    if (!this.goneAt.has(k)) this.goneAt.set(k, Date.now());
    return Date.now() - this.goneAt.get(k);
  }

  regs() {
    const dir = registerDir();
    let files = [];
    // Only a file that is gone takes its session off the list; one that can't be read now keeps its last word.
    let held = this.recs;
    try { files = fs.readdirSync(dir).filter(f => f.endsWith('.json')); held = new Map(); } catch (e) { if (e.code === 'ENOENT') held = new Map(); }
    for (const f of files) {
      let r;
      try { r = JSON.parse(fs.readFileSync(path.join(dir, f), 'utf8')); }
      catch (e) { r = e.code === 'ENOENT' ? null : this.recs.get(f.slice(0, -5)); }
      if (!r || !r.sessionId || !r.status) continue;
      const gone = r.status === 'idle' ? 0 : this.writerGone(r);
      if (gone > AWAY_MS) Object.assign(r, { status: 'idle', waitingFor: '' });
      held.set(r.sessionId, r);
    }
    this.recs = held;
    return [...this.recs.values()].map(r => ({
      sessionId: r.sessionId, cwd: r.cwd, name: r.name, status: r.status, waitingFor: r.waitingFor,
      statusUpdatedAt: r.statusUpdatedAt, startedAt: r.startedAt, kind: 'codex', entrypoint: 'codex', codex: true, unnamed: !r.named,
      loaded: r.loaded !== false, ran: !!r.ran,
    }));
  }
  has(id) { return this.recs.has(id); }

  seen(id, where) { writeSeen(id, { sessionId: id, shownAt: Date.now(), where, host: process.pid }); }

  hidden(id) {
    const t = this.readSeen().get(id);
    if (t) writeSeen(id, { ...t, hiddenAt: Date.now() });
  }

  // A session gone from the register a week ago is dropped here, so the folder doesn't keep every one.
  readSeen() {
    const out = new Map();
    let files = [];
    try { files = fs.readdirSync(seenDir()).filter(f => f.endsWith('.json')); } catch { return out; }
    for (const f of files) {
      const file = path.join(seenDir(), f);
      let t;
      try { t = JSON.parse(fs.readFileSync(file, 'utf8')); } catch { continue; } // half-written: skip this pass
      if (!t || !t.sessionId || !t.shownAt) continue;
      if (!this.has(t.sessionId) && Date.now() - t.shownAt > SEEN_KEEP_MS) { try { fs.unlinkSync(file); } catch { /* next pass */ } continue; }
      out.set(t.sessionId, t);
    }
    return out;
  }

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
      connectorsLost: () => 0, // claude.ai connectors are Claude Code's
      dialogOpen: () => null, // the server's word: it says so itself when one is open
    };
    const both = { ...claude };
    for (const [k, f] of Object.entries(mine)) both[k] = rec => (this.has(rec.sessionId) ? f(rec) : claude[k](rec));
    return both;
  }

  async stop(id) {
    const r = this.recs.get(id);
    const done = await new Promise(resolve => {
      try { cp.execFile(r.tool, ['--stop', id], { timeout: 20e3 }, err => resolve(!err)); } catch { resolve(false); }
    });
    const idle = () => { this.regs(); return !this.has(id) || this.recs.get(id).status === 'idle'; };
    for (let i = 0; done && i < 30 && !idle(); i++) await new Promise(res => setTimeout(res, 100));
    return done;
  }

  async sleep(id) {
    const r = this.recs.get(id);
    if (!r) return 'it is no longer in Codex\'s list';
    return new Promise(resolve => {
      try {
        cp.execFile(r.tool, ['--sleep', id], { timeout: 200e3 }, (err, _out, errOut) =>
          resolve(!err ? '' : String(errOut || '').replace(/^codex-shared: /, '').trim() || 'Codex did not let go of it'));
      } catch (e) { resolve(String(e.message || e)); }
    });
  }
}

// The Codex extension starts its server when the window starts and keeps it, so a window older than the
// chatgpt.cliExecutable setting, or one whose bridge gave up, stays on a private server until it reloads.
// Both extensions run in this window's extension host, so that server is a child of this process.
function windowServer() {
  const servers = childCommands(process.pid).filter(c => / app-server( |$)/.test(c));
  if (!servers.length) return null;
  return servers.some(c => c.includes('codex-shared')) ? 'shared' : 'private';
}

module.exports = { CodexSessions, registerDir, seenDir, windowServer };
