// Test harness: runs the panel's real code (core.js and what it loads) against a fake VS Code,
// a temporary home folder, real stand-in session processes, and a clock the test moves by hand.
// Tests drive it the way VS Code and the webview do (messages in, refresh command) and read what
// the panel shows (posted rows, the badge, sounds, the snapshot file), so they don't depend on how
// the panel is built inside.
'use strict';
// The machine's own AWS profile wins over a job's (resumeEnv), so a test that checks the job's must not inherit one.
delete process.env.AWS_PROFILE;
const Module = require('module');
const fs = require('fs');
const os = require('os');
const path = require('path');
const cp = require('child_process');

const ROOT = path.resolve(__dirname, '..');

// ---- one fake vscode, re-pointed at each harness ----
let current = null;
const vscodeStub = {
  workspace: {
    get workspaceFolders() { return current.folders.length ? current.folders.map(f => ({ uri: { fsPath: f } })) : undefined; },
    getConfiguration: () => ({ get: k => current.config[k], update: async (k, v) => { current.config[k] = v; } }),
    openTextDocument: async uri => ({ uri }),
    onDidChangeConfiguration: () => ({ dispose() {} }),
    onDidChangeWorkspaceFolders: () => ({ dispose() {} }),
  },
  window: {
    showInputBox: async o => {
      const answer = current.answers.shift();
      if (answer === undefined) return undefined;
      const err = o.validateInput && o.validateInput(answer);
      if (err) { current.refused.push(err); return undefined; }
      return answer;
    },
    showWarningMessage: async (msg, ...rest) => {
      if (!rest.some(x => x && x.modal)) { current.warned.push(msg); return rest.includes(current.warnPick) ? current.warnPick : undefined; }
      current.asked.push(msg);
      return current.confirm;
    },
    showErrorMessage: () => {},
    setStatusBarMessage() {},
    showInformationMessage: async (msg, ...rest) => { current.told.push(msg); return current.pick; },
    // `quickPick(items, options)` answers; every call is kept in quickPicks.
    showQuickPick: async (items, o) => { current.quickPicks.push({ items, o }); return current.quickPick ? current.quickPick(items, o) : undefined; },
    showTextDocument: async doc => { current.opened.push(doc); },
    createTerminal: o => { const t = { ...o, sent: [], show() {}, sendText(x) { t.sent.push(x); } }; current.terminals.push(t); return t; },
    get tabGroups() {
      const on = f => { current.tabListeners.push(f); return { dispose() {} }; };
      return { all: current.tabGroups, activeTabGroup: current.tabGroups.find(g => g.isActive) || current.tabGroups[0], onDidChangeTabs: on, onDidChangeTabGroups: on };
    },
    createQuickPick() { throw new Error('not in tests'); },
  },
  commands: {
    registerCommand: (name, fn) => { current.commands.set(name, fn); return { dispose() {} }; },
    executeCommand: async (...args) => {
      current.executed.push(args);
      if (args[0] === 'editor.action.clipboardCopyAction' && current.selection) current.clip = current.selection; // what's selected in a webview
    },
  },
  Uri: { from: u => ({ ...u, toString: () => `${u.scheme}://${u.authority}${u.path}` }), file: p => ({ fsPath: p }), joinPath: (u, ...a) => ({ fsPath: path.join(u.fsPath, ...a) }) },
  ConfigurationTarget: { Global: 1 },
  ViewColumn: { Active: -1 },
  env: { clipboard: { readText: async () => current.clip || '', writeText: async x => { current.clip = x; } }, uriScheme: 'vscode', openExternal: async uri => { current.links.push(String(uri)); return current.linkTaken; } },
};
const load = Module._load;
Module._load = function (req, ...rest) { return req === 'vscode' ? vscodeStub : load.call(this, req, ...rest); };

// ---- clock, home folder, sounds: patched once, re-pointed per harness ----
const realNow = Date.now;
Date.now = () => (current ? current.now : realNow());
const realHome = os.homedir;
os.homedir = () => (current ? current.home : realHome());
const realSpawn = cp.spawn;
cp.spawn = (cmd, args, opts) => {
  if (!current) return realSpawn(cmd, args, opts);
  // A sound: on WSL a cmd.exe call with a base64 PowerShell script, elsewhere a player with the file.
  let text = [cmd, ...(args || [])].join(' ');
  const enc = /-EncodedCommand (\S+)/.exec(text);
  if (enc) text += Buffer.from(enc[1], 'base64').toString('utf16le');
  current.sounds.push(/ready\.wav/.test(text) ? 'ready' : /waiting\.wav/.test(text) ? 'waiting' : text);
  // The player: ends with current.soundExit (0 by default) and says current.soundErr on its error stream.
  const h = current, on = {};
  const child = { stderr: { on: (e, f) => { if (e === 'data') on.data = f; } }, on: (e, f) => { on[e] = f; return child; }, unref() {} };
  setTimeout(() => { if (on.data && h.soundErr) on.data(Buffer.from(h.soundErr)); if (on.close) on.close(h.soundExit || 0); }, 5);
  return child;
};
const realExecFileSync = cp.execFileSync;
cp.execFileSync = (cmd, args, opts) => (cmd === 'wslpath' ? args[args.length - 1] : realExecFileSync(cmd, args, opts));

function memento() {
  const m = new Map();
  return {
    get: (k, d) => (m.has(k) ? JSON.parse(JSON.stringify(m.get(k))) : d),
    update: (k, v) => { if (v === undefined) m.delete(k); else m.set(k, JSON.parse(JSON.stringify(v))); return Promise.resolve(); },
    keys: () => [...m.keys()],
  };
}

const procStart = pid => {
  const s = fs.readFileSync(`/proc/${pid}/stat`, 'utf8');
  return s.slice(s.lastIndexOf(')') + 2).split(' ')[19];
};

// Transcript lines, as Claude Code writes them.
const J = o => JSON.stringify(o);
const lines = {
  user: t => J({ type: 'user', isSidechain: false, message: { role: 'user', content: t } }),
  text: t => J({ type: 'assistant', isSidechain: false, message: { content: [{ type: 'text', text: t }] } }),
  tool: (name = 'Bash', input = { command: 'ls' }) => J({ type: 'assistant', isSidechain: false, message: { content: [{ type: 'tool_use', name, input }] } }),
  result: () => J({ type: 'user', isSidechain: false, message: { content: [{ type: 'tool_result', content: 'ok' }] } }),
  // A tool call with its id, and its answer: a call with no answer yet is a dialog open for you while
  // Claude Code says the session waits (a permission prompt, AskUserQuestion).
  call: (id, name = 'Bash', input = { command: 'ls' }) => J({ type: 'assistant', isSidechain: false, message: { content: [{ type: 'tool_use', id, name, input }] } }),
  answer: (id, content = 'ok') => J({ type: 'user', isSidechain: false, message: { content: [{ type: 'tool_result', tool_use_id: id, content }] } }),
  side: t => J({ type: 'assistant', isSidechain: true, message: { content: [{ type: 'text', text: t }] } }),
  aiTitle: t => J({ type: 'ai-title', aiTitle: t }),
  customTitle: t => J({ type: 'custom-title', customTitle: t }),
  skill: name => J({ type: 'assistant', isSidechain: false, message: { content: [{ type: 'tool_use', name: 'Skill', input: { skill: name } }] } }),
  stamped: (t, at) => J({ type: 'assistant', isSidechain: false, timestamp: new Date(at).toISOString(), message: { content: [{ type: 'text', text: t }] } }),
  // Lines as Claude Code writes them in full, for search: where, when, and how the session was started.
  said: (t, { cwd, at, entry = 'claude-vscode', uuid } = {}) => J({ type: 'user', isSidechain: false, cwd, entrypoint: entry, uuid, timestamp: at && new Date(at).toISOString(), message: { role: 'user', content: t } }),
  replied: (t, { cwd, at } = {}) => J({ type: 'assistant', isSidechain: false, cwd, timestamp: at && new Date(at).toISOString(), message: { content: [{ type: 'text', text: t }] } }),
  edited: file => J({ type: 'assistant', isSidechain: false, message: { content: [{ type: 'tool_use', name: 'Edit', input: { file_path: file } }] } }),
  // A background command (Bash run_in_background, or Monitor), what its call returned, and the
  // task notification that it ended.
  background: (id, description, name = 'Bash') => J({ type: 'assistant', isSidechain: false, message: { content: [{ type: 'tool_use', id, name, input: name === 'Bash' ? { command: 'sleep 60', description, run_in_background: true } : { command: 'tail -f x', description } }] } }),
  started: (id, text = 'Command running in background with ID: b1. Output is being written to: /tmp/b1.output.') => J({ type: 'user', isSidechain: false, message: { content: [{ type: 'tool_result', tool_use_id: id, content: text }] } }),
  // A message from another session, as Claude Code records it (a meta line with a peer origin).
  peer: (t, at, from = 'Desk') => J({ type: 'user', isSidechain: false, isMeta: true, origin: { kind: 'peer', name: from }, timestamp: new Date(at).toISOString(), message: { role: 'user', content: 'Another Claude session sent a message:\n<cross-session-message from-name="' + from + '">\n' + t + '\n</cross-session-message>' } }),
  notified: (id, status = 'completed') => J({ type: 'user', isSidechain: false, message: { role: 'user', content: `<task-notification>\n<task-id>b1</task-id>\n<tool-use-id>${id}</tool-use-id>\n<status>${status}</status>\n<summary>Background command done</summary>\n</task-notification>` } }),
};
const words = n => Array.from({ length: n }, (_, i) => 'w' + i).join(' ');

let counter = 0;
const kids = new Set();
// A background-command session is its own process group, so its shell child goes with it.
const kill = k => { try { if (k.group) process.kill(-k.pid, 'SIGKILL'); else k.kill(); } catch { /* gone */ } };
process.on('exit', () => { for (const k of kids) kill(k); });

class Harness {
  constructor(opts = {}) {
    this.home = fs.mkdtempSync(path.join(os.tmpdir(), 'csp-test-'));
    this.proj = path.join(this.home, 'proj');
    this.other = path.join(this.home, 'elsewhere');
    for (const d of ['.claude/sessions', '.claude/projects', 'proj', 'elsewhere']) fs.mkdirSync(path.join(this.home, d), { recursive: true });
    // The session-trail mod at work (some session was shown once), unless the test says it isn't installed.
    if (!opts.noTrail) {
      fs.mkdirSync(path.join(this.home, '.claude/session-trail'), { recursive: true });
      fs.writeFileSync(path.join(this.home, '.claude/session-trail/long-gone.json'), J({ sessionId: 'long-gone', cwd: this.proj, shown: false, shownAt: 1, hiddenAt: 2 }));
    }
    this.folders = opts.noFolder ? [] : [this.proj];
    this.now = opts.now || 1_800_000_000_000;
    this.config = {
      sessionsDir: path.join(this.home, '.claude/sessions'), removedClearHours: 12, autoCloseHours: 4,
      'sound.enabled': true, 'sound.ready': path.join(this.home, 'ready.wav'), 'sound.waiting': path.join(this.home, 'waiting.wav'),
      'sound.readyFrom': 'all', // every session rings, as before tiers; the tier tests unset it to get the default
      focusCommand: 'claude-vscode.editor.open',
      searchFolders: [path.join(this.home, '.claude/projects')],
      askCommand: path.join(this.home, 'fake-claude'),
      recaps: false, // on in the recap tests only, so other tests start no model calls
    };
    // A stand-in for `claude -p`: records its arguments and what it was sent, prints this.askReply.
    this.askReply = { answer: null, sources: [] };
    this.askExit = 0;
    fs.writeFileSync(this.config.askCommand, `#!/usr/bin/env node
const fs = require('fs'); const dir = ${J(this.home)};
if (process.argv[2] === 'stop') {
  fs.writeFileSync(dir + '/stop-args.json', JSON.stringify(process.argv.slice(2)));
  fs.appendFileSync(dir + '/stop-calls.ndjson', JSON.stringify(process.argv[3]) + '\\n');
  const jobs = JSON.parse(fs.readFileSync(dir + '/bg-jobs.json', 'utf8'));
  const job = jobs[process.argv[3]];
  if (!job || !job.works) { process.stdout.write('no such session'); process.exit(1); }
  try { process.kill(job.pid, 'SIGTERM'); } catch {}
  process.stdout.write('stopped ' + process.argv[3]); process.exit(0);
}
if (process.argv[2] === '--bg') { // claude --bg --resume: recorded, answered from bg-replies.json in turn
  const log = dir + '/bg-calls.ndjson';
  fs.appendFileSync(log, JSON.stringify({ args: process.argv.slice(2), cwd: process.cwd(), awsProfile: process.env.AWS_PROFILE || null }) + '\\n');
  const n = fs.readFileSync(log, 'utf8').trim().split('\\n').length;
  let replies = []; try { replies = JSON.parse(fs.readFileSync(dir + '/bg-replies.json', 'utf8')); } catch {}
  const r = replies[n - 1] || { out: 'Error: could not resume', exit: 1 };
  process.stdout.write(r.out); process.exit(r.exit);
}
let input = ''; process.stdin.on('data', d => input += d).on('end', () => {
  if (process.argv.includes('haiku')) { // a recap: recorded, answered from recap-reply.json
    fs.appendFileSync(dir + '/recap-calls.ndjson', JSON.stringify(input) + '\\n');
    fs.writeFileSync(dir + '/recap-args.json', JSON.stringify(process.argv.slice(2)));
    fs.writeFileSync(dir + '/recap-cwd.txt', process.cwd());
    let reply = { text: '', exit: 1 };
    try { reply = JSON.parse(fs.readFileSync(dir + '/recap-reply.json', 'utf8')); } catch {}
    process.stdout.write(JSON.stringify({ type: 'result', is_error: reply.exit !== 0, result: reply.text }));
    process.exit(reply.exit);
  }
  fs.writeFileSync(dir + '/ask-input.txt', input); fs.writeFileSync(dir + '/ask-args.json', JSON.stringify(process.argv.slice(2)));
  fs.writeFileSync(dir + '/ask-cwd.txt', process.cwd());
  const reply = JSON.parse(fs.readFileSync(dir + '/ask-reply.json', 'utf8'));
  process.stdout.write(JSON.stringify({ type: 'result', is_error: reply.exit !== 0, result: JSON.stringify(reply.body) }));
  process.exit(reply.exit);
});
`, { mode: 0o755 });
    this.globalState = memento();
    this.workspaceState = memento();
    this.answers = [];
    this.refused = [];
    this.asked = [];
    this.told = [];
    this.warned = [];
    this.warnPick = undefined;
    this.links = [];
    this.linkTaken = true;
    this.opened = [];
    this.pick = undefined;
    this.quickPick = null;
    this.quickPicks = [];
    this.terminals = [];
    this.tabGroups = []; // open editor tabs: [{ viewColumn, isActive, activeTab, tabs: [{ input: { uri }, isActive }] }]
    this.tabListeners = []; // tabGroups.onDidChangeTabs / onDidChangeTabGroups; tabsChanged() calls them
    this.bgStopWorks = true;
    this.confirm = 'Delete';
    this.sounds = [];
    this.executed = [];
    this.commands = new Map();
    this.posted = [];
    this.app = null;
    this.kids = [];
    this.prefix = 's' + (++counter) + '-';
    current = this;
  }

  id(name) { return this.prefix + name; }
  // Long enough for a signal the panel sent to land.
  pause(ms = 300) { return new Promise(r => setTimeout(r, ms)); }
  advance(ms) { this.now += ms; }

  // A running session: a real process (so the panel's liveness check passes) and its registry file.
  // `background`: the session has a background command running (a shell child, as Claude Code starts
  // one). `entrypoint`, `pidDomain`, `procStart` override what the registry record says.
  // `ignoresStop`: the process ignores SIGTERM.
  // `bg`: started with `claude --bg` (kind "bg", a job id `claude stop` takes).
  // `slowStop`: takes half a second to exit after SIGTERM, as a session closing its helpers does.
  session(name, { status = 'idle', cwd = this.proj, regName, transcript, background, ignoresStop, slowStop, bg, entrypoint = 'claude-vscode', pidDomain, procStart: ps } = {}) {
    const id = this.id(name);
    if (transcript) this.transcript(name, transcript, cwd);
    const k = background
      ? realSpawn('sh', ['-c', 'sh -c "sleep 600; : .claude/shell-snapshots/snapshot-bash.sh" & wait'], { stdio: 'ignore', detached: true })
      : ignoresStop ? realSpawn('sh', ['-c', 'trap "" TERM; sleep 600 & wait; wait'], { stdio: 'ignore', detached: true })
        : slowStop ? realSpawn('sh', ['-c', 'trap "sleep 0.5; exit 0" TERM; sleep 600 & wait'], { stdio: 'ignore', detached: true })
        : realSpawn('sleep', ['600'], { stdio: 'ignore' });
    k.group = !!(background || ignoresStop || slowStop);
    kids.add(k);
    this.kids.push(k);
    const exited = new Promise(res => k.once('exit', () => { kids.delete(k); res(); }));
    const file = path.join(this.config.sessionsDir, k.pid + '.json');
    const rec = {
      pid: k.pid, sessionId: id, cwd, name: regName !== undefined ? regName : name, status, startedAt: this.now, statusUpdatedAt: this.now,
      procStart: ps !== undefined ? ps : procStart(k.pid), entrypoint, kind: 'interactive', ...(pidDomain ? { pidDomain } : {}),
      ...(bg ? { kind: 'bg', entrypoint: 'cli', jobId: 'job-' + name } : {}),
    };
    if (bg) {
      const jf = path.join(this.home, 'bg-jobs.json');
      const jobs = fs.existsSync(jf) ? JSON.parse(fs.readFileSync(jf, 'utf8')) : {};
      jobs['job-' + name] = { pid: k.pid, works: this.bgStopWorks };
      fs.writeFileSync(jf, J(jobs));
    }
    const write = () => fs.writeFileSync(file, J(rec));
    write();
    const h = this;
    return {
      id, rec, pid: k.pid,
      set(st, extra = {}) { Object.assign(rec, { status: st, statusUpdatedAt: h.now }, extra); write(); },
      // Ends the process and waits until it is gone, as when the session is closed.
      end() { kill(k); return exited; },
      // Resolves once the process has gone, whoever stopped it; fails if it is still running after 3 s.
      gone: () => Promise.race([exited, new Promise((_, no) => setTimeout(() => no(new Error(`${id} still running`)), 3000).unref())]),
      // Read from the process table: a process the panel just stopped is gone (or a zombie) at once.
      alive() {
        try { return fs.readFileSync(`/proc/${k.pid}/stat`, 'utf8').slice(fs.readFileSync(`/proc/${k.pid}/stat`, 'utf8').lastIndexOf(')') + 2)[0] !== 'Z'; }
        catch { return false; }
      },
    };
  }

  // A Codex session: its register file, as codex-shared writes it (its writer is this test), and its
  // session file. `stopWorks`, `sleepWorks`: whether `codex-shared --stop` and `--sleep` do.
  // `--stop` leaves the register saying idle, and no word in the session file that the turn finished; `--sleep`
  // leaves it not loaded.
  codex(name, { status = 'idle', cwd = this.proj, title = name, stopWorks = true, sleepWorks = true } = {}) {
    const h = this, id = this.id(name), dir = path.join(this.home, '.claude/codex-sessions');
    const tool = path.join(this.home, 'fake-codex-shared');
    fs.mkdirSync(dir, { recursive: true });
    const stop = stopWorks ? `sed -i -E 's/"status":"[a-z]+"/"status":"idle"/' ${dir}/$2.json` : 'exit 1';
    const sleep = sleepWorks ? `sed -i -E 's/"loaded":true/"loaded":false/' ${dir}/$2.json` : 'echo "codex-shared: Codex still holds it: it was written in meanwhile, or something besides VS Code has it open" >&2; exit 1';
    fs.writeFileSync(tool, `#!/bin/sh\necho "$*" >> ${this.home}/codex-calls\nif [ "$1" = --sleep ]; then ${sleep}; else ${stop}; fi\n`, { mode: 0o755 });
    const rec = { sessionId: id, cwd, name: title, status, waitingFor: '', statusUpdatedAt: this.now, startedAt: this.now, loaded: true, ran: true, named: true,
      path: path.join(this.home, id + '.codex.jsonl'), pid: process.pid, procStart: procStart(process.pid), tool };
    const write = () => fs.writeFileSync(path.join(dir, id + '.json'), J(rec));
    const event = payload => fs.appendFileSync(rec.path, J({ timestamp: new Date(this.now).toISOString(), ordinal: 1, type: 'event_msg', payload }) + '\n');
    write();
    return {
      id, rec,
      set(st, extra = {}) { Object.assign(rec, { status: st, waitingFor: '', statusUpdatedAt: h.now }, extra); write(); },
      gone() { fs.unlinkSync(path.join(dir, id + '.json')); },
      asked(text) { event({ type: 'task_started', turn_id: 't' }); event({ type: 'item_completed', item: { type: 'UserMessage', content: [{ type: 'text', text }] } }); },
      replied(text) { event({ type: 'task_complete', turn_id: 't', last_agent_message: text }); },
      calls() { try { return fs.readFileSync(path.join(h.home, 'codex-calls'), 'utf8').trim().split('\n'); } catch { return []; } },
    };
  }

  // A Codex server this window's Codex extension started: a child of the extension host (this process).
  windowCodex(command) {
    const k = realSpawn('bash', ['-c', `exec -a '${command} -c x=true app-server' sleep 60`], { stdio: 'ignore' });
    kids.add(k);
    for (let i = 0; i < 200 && !fs.readFileSync(`/proc/${k.pid}/cmdline`, 'utf8').startsWith(command); i++) Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 10);
    return { end: () => new Promise(r => { k.on('exit', r); kill(k); kids.delete(k); }) };
  }

  // This machine's process domain, as Claude Code writes it in the registry.
  get pidDomain() {
    return `linux:${fs.readFileSync('/etc/machine-id', 'utf8').trim()}:${fs.readlinkSync('/proc/self/ns/pid')}`;
  }

  // A registry record left by a process that has stopped (what Claude Code leaves behind).
  deadRecord(name, { cwd = this.proj, status = 'idle', at = this.now } = {}) {
    const id = this.id(name);
    fs.writeFileSync(path.join(this.config.sessionsDir, `dead-${id}.json`),
      J({ pid: 2 ** 22 - 7, sessionId: id, cwd, name, status, startedAt: at, statusUpdatedAt: at, procStart: '1' }));
    return id;
  }

  // Appends to a session's transcript, stamped with the test clock.
  transcript(name, ls, cwd = this.proj) {
    const dir = path.join(this.home, '.claude/projects', cwd.replace(/[^a-zA-Z0-9]/g, '-'));
    fs.mkdirSync(dir, { recursive: true });
    const file = path.join(dir, this.id(name) + '.jsonl');
    fs.appendFileSync(file, ls.join('\n') + '\n');
    fs.utimesSync(file, this.now / 1000, this.now / 1000);
  }

  // A subagent of the session writing its own transcript, stamped with the test clock.
  subagentWrite(name, cwd = this.proj) {
    const dir = path.join(this.home, '.claude/projects', cwd.replace(/[^a-zA-Z0-9]/g, '-'), this.id(name), 'subagents');
    fs.mkdirSync(dir, { recursive: true });
    const file = path.join(dir, 'agent-x.jsonl');
    fs.appendFileSync(file, lines.text('working') + '\n');
    fs.utimesSync(file, this.now / 1000, this.now / 1000);
  }

  // The session-hive mod's log (~/.claude/session-hive): a message a session sent, a role taken,
  // a sub-session started.
  hive(rec) {
    const dir = path.join(this.home, '.claude/session-hive');
    fs.mkdirSync(dir, { recursive: true });
    fs.appendFileSync(path.join(dir, 'log.ndjson'), J({ at: this.now / 1000, ...rec }) + '\n');
  }
  hiveSent(name, to, first = 'Debrief from sub-session ' + name + ': done') {
    this.hive({ dir: 'out', from: name, fromId: this.id(name), workspace: this.proj, to, first });
    this.hive({ dir: 'in', from: name, to, action: 'deliver', first });
  }
  // A ready-to-close mark as hive.py writes it: 'done' (a checked final debrief, or `hive.py done`),
  // 'paused' (the paused form, with what it waits on) or 'cleared' (new work).
  hiveMark(name, kind, fields = {}) {
    this.hive({ dir: kind, from: name, fromId: this.id(name), workspace: this.proj, ...fields });
  }
  // What `claude --bg --resume` prints, call by call ({ out, exit }), and the calls it got.
  bgReplies(rs) { fs.writeFileSync(path.join(this.home, 'bg-replies.json'), J(rs)); }
  bgCalls() { try { return fs.readFileSync(path.join(this.home, 'bg-calls.ndjson'), 'utf8').trim().split('\n').filter(Boolean).map(l => JSON.parse(l)); } catch { return []; } }
  stopCalls() { try { return fs.readFileSync(path.join(this.home, 'stop-calls.ndjson'), 'utf8').trim().split('\n').filter(Boolean).map(l => JSON.parse(l)); } catch { return []; } }
  // Resolves once `ok()` holds; fails after 5 s.
  async until(ok, what = 'condition') {
    for (let i = 0; i < 100; i++) { if (ok()) return; await this.pause(50); }
    throw new Error('timed out waiting for ' + what);
  }

  // The recap model's next answers, what it has been sent, and waiting for it to finish.
  recapReply(text, exit = 0) { fs.writeFileSync(path.join(this.home, 'recap-reply.json'), J({ text, exit })); }
  recapCalls() {
    try { return fs.readFileSync(path.join(this.home, 'recap-calls.ndjson'), 'utf8').trim().split('\n').filter(Boolean).map(l => JSON.parse(l)); } catch { return []; }
  }
  recapsDone() { return this.app.recapsIdle(); }

  hiveChild(name, parent, extra = {}) {
    const file = path.join(this.home, '.claude/session-hive/children.json');
    let kids = [];
    try { kids = JSON.parse(fs.readFileSync(file, 'utf8')); } catch { /* first */ }
    kids.push({ name, bgId: 'b' + name, parent, parentId: 'p', unattended: false, at: this.now / 1000, cwd: this.proj, ...extra });
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, J(kids));
  }

  // VS Code says the tabs changed (after a test sets tabGroups).
  tabsChanged() { for (const f of this.tabListeners) f({}); }

  // The Codex side of the trail: when VS Code last showed a Codex session.
  // By default a look in another window (no host): not on screen here, only in the order.
  codexSeen(name, shownAt, extra = {}) {
    const dir = path.join(this.home, '.claude/codex-trail');
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, this.id(name) + '.json'), J({ sessionId: this.id(name), shownAt, ...extra }));
  }
  codexSeenRec(name) {
    try { return JSON.parse(fs.readFileSync(path.join(this.home, '.claude/codex-trail', this.id(name) + '.json'), 'utf8')); } catch { return null; }
  }
  codexSeenAt(name) { const r = this.codexSeenRec(name); return r && r.shownAt; }

  // A Codex chat's tab, as VS Code lists it; put it in tabGroups to have it open.
  codexTab(id, isActive = true) {
    return { input: { uri: { scheme: 'openai-codex', authority: 'route', path: `/local/${id}`, toString: () => `openai-codex://route/local/${id}` } }, isActive };
  }

  trail(name, t) {
    const dir = path.join(this.home, '.claude/session-trail');
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, this.id(name) + '.json'), J({ sessionId: this.id(name), cwd: this.proj, shown: false, shownAt: 0, hiddenAt: 0, ...t }));
  }

  // Load a fresh copy of the panel's code, as VS Code does on start and Reload Panel does.
  freshCore() {
    for (const k of Object.keys(require.cache)) if (k.startsWith(ROOT + path.sep) && !k.startsWith(path.join(ROOT, 'test') + path.sep)) delete require.cache[k];
    return require(path.join(ROOT, 'core.js'));
  }

  view() {
    const h = this;
    return {
      badge: undefined,
      webview: {
        options: {}, html: '', cspSource: '', asWebviewUri: u => u,
        onDidReceiveMessage: f => { h.onMessage = f; return { dispose() {} }; },
        postMessage: m => { h.posted.push(m); return Promise.resolve(); },
      },
      onDidChangeVisibility: () => ({ dispose() {} }),
    };
  }

  start(carried = null) {
    current = this;
    this.commands.clear();
    this.panel = this.view();
    this.app = this.freshCore().start({
      context: { globalState: this.globalState, workspaceState: this.workspaceState, extensionPath: ROOT },
      root: ROOT, view: this.panel, carried,
    });
    return this;
  }
  stop() { const c = this.app.stop(); this.app = null; return c; }
  // VS Code restarting: in-memory state is gone, saved state and running sessions stay.
  restart() { this.stop(); return this.start(null); }
  // Reload Panel: the new copy gets the old one's hand-over.
  reload() { return this.start(this.stop()); }

  refresh() { this.commands.get('claudeSessions.refresh')(); return this; }
  async send(m) { await this.onMessage(m); return this; }

  get state() { return this.posted.filter(m => m.type === 'state').at(-1); }
  get results() { return this.posted.filter(m => m.type === 'results').at(-1); }
  get answer() { return this.posted.filter(m => m.type === 'answer').at(-1); }
  // Search as the panel's box does; returns the result titles in order.
  async search(q, all = true) {
    await this.send({ type: 'search', q, all });
    return this.results.results.map(r => r.title);
  }
  async ask(q) {
    fs.writeFileSync(path.join(this.home, 'ask-reply.json'), J({ body: this.askReply, exit: this.askExit }));
    await this.send({ type: 'ask', q, all: true });
    return this.answer;
  }
  get askInput() { return fs.readFileSync(path.join(this.home, 'ask-input.txt'), 'utf8'); }
  get askArgs() { return JSON.parse(fs.readFileSync(path.join(this.home, 'ask-args.json'), 'utf8')); }
  // Where the stand-in was started for the last Ask Claude call, and for the last recap.
  get askCwd() { return fs.readFileSync(path.join(this.home, 'ask-cwd.txt'), 'utf8'); }
  get recapCwd() { return fs.readFileSync(path.join(this.home, 'recap-cwd.txt'), 'utf8'); }
  get rows() { return this.state.rows; }
  get badge() { return this.panel.badge ? this.panel.badge.value : 0; }
  row(name) { return this.rows.find(r => r.id === this.id(name)); }
  order() { return this.rows.filter(r => !r.dismissed).map(r => r.id.slice(this.prefix.length)); }
  takeSounds() { const s = this.sounds; this.sounds = []; return s; }
  snapshot() {
    const dir = path.join(this.home, '.claude/sessions-panel');
    const f = fs.readdirSync(dir).filter(x => x.endsWith('.json'))[0];
    return JSON.parse(fs.readFileSync(path.join(dir, f), 'utf8'));
  }

  async cleanup() {
    if (this.app) this.stop();
    for (const k of this.kids) { kill(k); kids.delete(k); }
    current = null;
  }
}

module.exports = { Harness, lines, words };
