// Claude Sessions — a bottom-panel view over Claude Code's live session registry.
// Reads ~/.claude/sessions/<pid>.json (written by Claude Code itself), derives
// running / ready / waiting per session, plays a sound on transitions, and
// focuses a session through the Claude Code extension's open command.
// extension.js loads this file and can swap in a newer installed copy without a window
// reload (Reload Panel): start() takes what the old copy handed over in `carried`.
'use strict';
const vscode = require('vscode');
const fs = require('fs');
const path = require('path');
const os = require('os');
const crypto = require('crypto');
const { spawn } = require('child_process');

const SHOW_ALL_KEY = 'claudeSessions.showAllWindows';
const STOP_AND_REMOVE = 'Stop and remove';
const REMOVE_ONLY = 'Remove, keep it running';
const PUT_TO_SLEEP = 'Put to sleep';
// Why stopping a session needs a yes: what it is, and what a stop cuts off.
const RISK = {
  working: ['still working', 'doing'],
  waiting: ['waiting for your answer', 'waiting for'],
  watching: ['watching a background command', 'watching'],
};
// The tab each window shows: a folder's name, or '' for Main (the unfiled sessions).
const VIEW_FOLDER_KEY = 'claudeSessions.viewFolder';

const NO_AREAS = 'Claude Sessions: no hive areas yet. An area shows up here once a session takes a role in it (hive.py role).';
// A quick-pick row for a hive area: its name, workspace, who holds roles there, and the folder it files into.
function areaItem(a, folder) {
  const ago = Math.max(0, Math.round((Date.now() - a.last) / 60e3));
  const when = ago < 60 ? `${ago} min ago` : ago < 48 * 60 ? `${Math.round(ago / 60)} h ago` : `${Math.round(ago / 1440)} days ago`;
  const elsewhere = a.folder && a.folder !== folder ? ` · now in folder "${a.folder}"` : '';
  return {
    label: a.area, description: path.basename(a.workspace) + elsewhere,
    detail: `${a.holders.map(h => `${h.role}: ${h.from}`).join(' · ')} · last role taken ${when}`,
    picked: !!folder && a.folder === folder, a,
  };
}
function cfg() { return vscode.workspace.getConfiguration('claudeSessions'); }
function sessionsDir() { return cfg().get('sessionsDir') || path.join(os.homedir(), '.claude', 'sessions'); }

// ---- registry ---------------------------------------------------------------

const procs = require('./procs');
const { HiveLog } = require('./hivelog');
const { CodexSessions, registerDir, windowServer } = require('./codex');
const { procStartOf } = procs;

function pidAlive(rec) {
  try { process.kill(rec.pid, 0); } catch (e) { if (e.code !== 'EPERM') return false; }
  if (rec.procStart && process.platform === 'linux') {
    const start = procStartOf(rec.pid);
    if (start !== null && String(start) !== String(rec.procStart)) return false;
  }
  return true;
}

// Live sessions only, or with `ended` the records left behind by processes that have stopped.
function readRegistry(ended) {
  const dir = sessionsDir();
  let files = [];
  try { files = fs.readdirSync(dir).filter(f => f.endsWith('.json')); } catch { return []; }
  const byId = new Map();
  for (const f of files) {
    let rec;
    try { rec = JSON.parse(fs.readFileSync(path.join(dir, f), 'utf8')); } catch { continue; }
    if (!rec || !rec.sessionId || !rec.pid) continue;
    if (pidAlive(rec) === !!ended) continue;
    const prev = byId.get(rec.sessionId);
    if (!prev || (rec.startedAt || 0) > (prev.startedAt || 0)) byId.set(rec.sessionId, rec);
  }
  return [...byId.values()];
}

const transcripts = require('./transcript');
const { displayName } = transcripts;
const { SessionList } = require('./sessions');
const jobs = require('./jobs');
const { makeLineage } = require('./lineage');
const { Recaps } = require('./recap');
const { windowScope } = require('./window');
const { readAway, writeAway, awayCommand, runAway } = require('./away');
const { SearchIndex, askPrompt, readAnswer } = require('./search');
const { Origins } = require('./origins');
const spawns = require('./spawns');
const reopen = require('./reopen');
const move = require('./move');
const { headlessCwd } = require('./headless');
const windowFolders = () => (vscode.workspace.workspaceFolders || []).map(f => f.uri.fsPath);

// ---- sound ------------------------------------------------------------------

let extensionRoot = __dirname;
const BUNDLED = ['chatUserActionRequired', 'success', 'taskCompleted', 'requestSent', 'responseReceived1', 'quickFixes', 'warning', 'terminalBell'];
const BUNDLED_HINT = {
  chatUserActionRequired: "VS Code: chat needs your action", success: 'VS Code: success',
  taskCompleted: 'VS Code: task completed', requestSent: 'VS Code: request sent', responseReceived1: 'VS Code: response received',
  quickFixes: 'VS Code: quick fixes available', warning: 'VS Code: warning', terminalBell: 'VS Code: terminal bell',
};

function isWsl() { return process.platform === 'linux' && fs.existsSync('/mnt/c/Windows/System32/cmd.exe'); }

// A setting value is either a bundled name or a file path. Returns an absolute path on this side.
function resolveSound(value) {
  if (!value) return null;
  const v = String(value).trim();
  if (/^[A-Za-z0-9_-]+$/.test(v)) {
    const p = path.join(extensionRoot, 'media', 'sounds', v + '.wav');
    return fs.existsSync(p) ? p : null;
  }
  return v;
}

const wslPathCache = new Map();
function toWindowsPath(p) {
  // Windows-style paths (C:\..., \\server\...) pass through; WSL paths go through wslpath -w once.
  if (/^[A-Za-z]:\\|^\\\\/.test(p)) return p;
  if (wslPathCache.has(p)) return wslPathCache.get(p);
  let w = p;
  try { w = require('child_process').execFileSync('wslpath', ['-w', p], { encoding: 'utf8' }).trim(); } catch { /* keep */ }
  wslPathCache.set(p, w);
  return w;
}

// Resolves to '' once the player says it played the file, else why not. A sound that fails says so (once until
// one plays again), so a broken player is never silent about being broken.
let soundFailed = false;
function playFile(file) {
  return new Promise(resolve => {
    const done = why => {
      if (why && !soundFailed) vscode.window.showWarningMessage(`Claude Sessions: a sound didn't play (${why}). Run "Claude Sessions: Play Test Sounds" to try again.`);
      soundFailed = !!why;
      resolve(why);
    };
    try {
      const opts = { detached: true, stdio: ['ignore', 'ignore', 'pipe'] };
      let child;
      if (isWsl()) {
        // WSL: route through cmd.exe with the script base64-encoded, cwd on the Windows side.
        const win = toWindowsPath(file);
        const ps = `$ErrorActionPreference = 'Stop'; (New-Object Media.SoundPlayer '${win.replace(/'/g, "''")}').PlaySync()`;
        const enc = Buffer.from(ps, 'utf16le').toString('base64');
        child = spawn('/mnt/c/Windows/System32/cmd.exe', ['/c', `powershell.exe -NoProfile -NonInteractive -EncodedCommand ${enc}`], { ...opts, cwd: '/mnt/c' });
      } else if (process.platform === 'win32') {
        child = spawn('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', `$ErrorActionPreference = 'Stop'; (New-Object Media.SoundPlayer '${file.replace(/'/g, "''")}').PlaySync()`], opts);
      } else if (process.platform === 'darwin') {
        child = spawn('afplay', [file], opts);
      } else {
        child = spawn('paplay', [file], opts);
      }
      let err = '';
      if (child.stderr) child.stderr.on('data', d => { err += d; });
      child.on('error', e => done(e.message || String(e)));
      child.on('close', code => // after its error stream is read
         done(code === 0 ? '' : (cleanErr(err) || `the player ended with code ${code}`)));
      child.unref();
    } catch (e) { done(e.message || String(e)); }
  });
}
// PowerShell's error stream from a non-interactive run comes as CLIXML: keep the words.
function cleanErr(s) {
  const words = [...String(s).matchAll(/<S S="Error">([^<]*)<\/S>/g)].map(m => m[1].replace(/_x000D__x000A_/g, ' ')).join(' ');
  return (words || String(s).replace(/#< CLIXML|<[^>]+>/g, ' ')).replace(/\s+/g, ' ').trim().slice(0, 300);
}

let lastSoundAt = 0;
function playSound(kind, force) {
  if (!force && !cfg().get('sound.enabled')) return Promise.resolve('sounds are off');
  const value = cfg().get(kind === 'ready' ? 'sound.ready' : 'sound.waiting');
  const file = resolveSound(value);
  if (!file) return Promise.resolve(`no sound file for "${value}"`);
  const now = Date.now();
  if (!force && now - lastSoundAt < 1500) return Promise.resolve(''); // several sessions flipping at once = one sound
  lastSoundAt = now;
  return playFile(file);
}

async function pickSound(kind) {
  const key = kind === 'ready' ? 'sound.ready' : 'sound.waiting';
  const current = cfg().get(key);
  const items = BUNDLED.map(n => ({ label: n, description: BUNDLED_HINT[n] || '', detail: n === current ? 'current' : undefined, value: n }));
  items.push({ label: '$(folder) Browse for a .wav file…', value: '__browse__' });
  const qp = vscode.window.createQuickPick();
  qp.title = `Claude Sessions: ${kind === 'ready' ? 'response ready' : 'needs an answer'} sound — arrow keys preview`;
  qp.items = items;
  qp.activeItems = items.filter(i => i.value === current);
  let previewTimer = null;
  qp.onDidChangeActive(active => {
    const it = active[0];
    if (!it || it.value === '__browse__') return;
    if (previewTimer) clearTimeout(previewTimer);
    previewTimer = setTimeout(() => { const f = resolveSound(it.value); if (f) playFile(f); }, 120);
  });
  const chosen = await new Promise(resolve => {
    qp.onDidAccept(() => { resolve(qp.selectedItems[0]); qp.hide(); });
    qp.onDidHide(() => { resolve(undefined); qp.dispose(); });
    qp.show();
  });
  if (!chosen) return;
  let value = chosen.value;
  if (value === '__browse__') {
    const picked = await vscode.window.showOpenDialog({ canSelectMany: false, filters: { 'Wave audio': ['wav'] }, title: 'Pick a .wav' });
    if (!picked || !picked[0]) return;
    value = picked[0].fsPath;
    playFile(value);
  }
  await cfg().update(key, value, vscode.ConfigurationTarget.Global);
  vscode.window.setStatusBarMessage(`Claude Sessions: ${kind} sound set to ${chosen.value === '__browse__' ? path.basename(value) : value}`, 3000);
}

// ---- webview ----------------------------------------------------------------

class Provider {
  constructor(context, list, rootUri, carried) {
    this.context = context;
    this.list = list;
    this.rootUri = rootUri;
    this.view = null;
    this.listeners = [];
    this.showAll = context.globalState.get(SHOW_ALL_KEY, false);
    this.showDismissed = !!(carried && carried.showDismissed);
    this.viewFolder = context.workspaceState.get(VIEW_FOLDER_KEY, '');
  }

  showFolder(name) {
    this.viewFolder = name || '';
    void this.context.workspaceState.update(VIEW_FOLDER_KEY, this.viewFolder);
  }

  // VS Code's input box: webviews cannot open prompts of their own.
  askFolderName(title, value, renaming) {
    const list = this.list;
    return vscode.window.showInputBox({
      title, value, prompt: 'Folder name',
      validateInput: v => {
        const n = v.trim();
        if (!n) return 'Give the folder a name';
        if (n.length > 40) return 'Keep it under 40 characters';
        if (/^main$/i.test(n)) return 'Main is the list of sessions not in any folder';
        // Read on each keystroke: another window may add a folder while the box is open.
        if ((!renaming || n !== value) && list.folderNames.some(f => f.toLowerCase() === n.toLowerCase())) return 'There is already a folder by that name';
        return null;
      },
    }).then(v => (v === undefined ? undefined : v.trim()));
  }

  async onFolderMessage(m) {
    const list = this.list;
    switch (m.type) {
      case 'showFolder': this.showFolder(m.folder); break;
      case 'move': list.act({ type: 'move', id: m.id, folder: m.folder || '' }); break;
      case 'newFolder': {
        const name = await this.askFolderName(m.id ? 'New folder for this session' : 'New folder');
        if (!name) return;
        list.act({ type: 'addFolder', name });
        if (m.id) list.act({ type: 'move', id: m.id, folder: name }); else this.showFolder(name);
        break;
      }
      case 'renameFolder': {
        const name = await this.askFolderName(`Rename folder "${m.folder}"`, m.folder, true);
        if (!name || name === m.folder) return;
        list.act({ type: 'renameFolder', name: m.folder, to: name });
        if (this.viewFolder === m.folder) this.showFolder(name);
        break;
      }
      case 'deleteFolder': {
        const n = list.filedIn(m.folder);
        const ok = await vscode.window.showWarningMessage(
          `Delete the folder "${m.folder}"?`,
          { modal: true, detail: n ? `Its ${n} session${n === 1 ? '' : 's'} go${n === 1 ? 'es' : ''} back to Main.` : 'It is empty.' },
          'Delete');
        if (ok !== 'Delete') return;
        list.act({ type: 'deleteFolder', name: m.folder });
        if (this.viewFolder === m.folder) this.showFolder('');
        break;
      }
      // Area folders (e1205-14): which hive areas a folder files.
      case 'folderAreas': {
        const known = list.knownAreas();
        if (!known.length) { vscode.window.showInformationMessage(NO_AREAS); return; }
        const picked = await vscode.window.showQuickPick(known.map(a => areaItem(a, m.folder)), {
          canPickMany: true, title: `Hive areas for folder "${m.folder}"`,
          placeHolder: 'Sessions that take a role in a ticked area, or are started by one, file themselves here',
        });
        if (!picked) return;
        list.act({ type: 'setAreas', name: m.folder, areas: picked.map(i => ({ workspace: i.a.workspace, area: i.a.area })) });
        break;
      }
      case 'newFolderFromArea': {
        const known = list.knownAreas();
        if (!known.length) { vscode.window.showInformationMessage(NO_AREAS); return; }
        const pick = await vscode.window.showQuickPick(known.map(a => areaItem(a, '')), { title: 'New folder from a hive area', placeHolder: 'Pick the area; its sessions file themselves in the new folder' });
        if (!pick) return;
        await this.folderForArea(pick.a, true);
        break;
      }
    }
  }

  // A new folder that files hive area `a`, named in an input box (the area's name to start).
  async folderForArea(a, show) {
    const list = this.list;
    const taken = n => list.folderNames.some(f => f.toLowerCase() === n.toLowerCase());
    let start = a.area;
    for (let i = 2; taken(start) && i < 10; i++) start = `${a.area}-${i}`;
    const name = await this.askFolderName(`Folder for hive area "${a.area}"`, start);
    if (!name) return false;
    list.act({ type: 'addFolder', name });
    list.act({ type: 'setAreas', name, areas: [...list.areasOf(name), { workspace: a.workspace, area: a.area }] });
    if (show) this.showFolder(name);
    return true;
  }

  // A hive area first taken since the panel began offering (e1205-15): asked once, in one window.
  async offerArea() {
    if (this.offering || cfg().get('offerAreaFolders') === false) return;
    const a = this.list.newAreaOffer();
    if (!a) return;
    this.offering = true;
    try {
      const who = a.holders.map(h => `${h.from} (${h.role})`).join(', ');
      const pick = await vscode.window.showInformationMessage(
        `Claude Sessions: new hive area "${a.area}" (${path.basename(a.workspace) || 'no workspace'}${who ? ', ' + who : ''}). Give it a folder? Its sessions would file themselves there.`,
        'Make folder', 'Not this one');
      if (pick === 'Make folder' && await this.folderForArea(a, false)) this.push();
    } finally { this.offering = false; }
  }

  // The moon (away.js): you're away for a long stretch. Clicking a session, or its star, means you're back, unless an
  // away mode of your own has the moon: then a click is only told to it.
  async setAway(on, how) {
    const command = awayCommand();
    try {
      if (command) await runAway(command, [on ? 'on' : 'back', '--how', how]);
      else writeAway(on, how);
    } catch (e) { vscode.window.showWarningMessage(`Claude Sessions: could not save the away state (${e.message}).`); }
  }
  // One press after another: each reads the moon the one before it left.
  toggleAway() {
    this.lastPress = (this.lastPress || Promise.resolve()).then(() => this.setAway(!readAway().away, 'moon'));
    return this.lastPress;
  }
  back() {
    if (!readAway().away) return;
    const command = awayCommand();
    if (command) runAway(command, ['here', '--how', 'click']).catch(() => {});
    else this.setAway(false, 'clicked a session');
  }

  // Called by extension.js with the panel's view, when VS Code first shows it or after a reload.
  resolveWebviewView(view) {
    this.detach();
    this.view = view;
    view.webview.options = { enableScripts: true, localResourceRoots: [vscode.Uri.joinPath(this.rootUri, 'media')] };
    view.webview.html = html(view.webview, this.rootUri);
    this.listeners.push(
      view.webview.onDidReceiveMessage(m => this.onMessage(m)),
      view.onDidChangeVisibility(() => this.push()),
    );
    this.push();
  }

  detach() {
    for (const l of this.listeners) l.dispose();
    this.listeners = [];
  }

  async onMessage(m) {
    const list = this.list;
    switch (m.type) {
      case 'focus': {
        this.back();
        const reg = list.reg(m.id);
        // Refused before it counts as read: nothing opened, so its green stays for after the reload.
        if (reg && reg.codex && windowServer() === 'private') { await offerReload(); break; }
        list.act({ type: 'ack', id: m.id });
        if (!(await this.bringBack(m.id))) break;
        const open = await this.handOver(m.id);
        if (!open) break;
        try { await openSession(open); }
        catch (e) { vscode.window.showWarningMessage(`Claude Sessions: could not focus session (${e.message}).`); }
        break;
      }
      case 'mark': this.back(); list.act({ type: m.type, id: m.id }); break;
      case 'ack': case 'restore': case 'keep': case 'park': case 'readySound': list.act({ type: m.type, id: m.id }); break;
      case 'color': list.act({ type: 'color', id: m.id, color: m.color }); break;
      case 'note': list.act({ type: 'note', id: m.id, text: m.text }); break;
      case 'dismiss': await this.remove(m.id); break;
      case 'dismissCrew': this.removeCrew(m.ids); break;
      case 'sleep': await this.sleep(m.id); break;
      case 'toggleAway': await this.toggleAway(); break;
      case 'toggleAll': this.toggleAll(); return;
      case 'toggleDismissed': this.showDismissed = !this.showDismissed; break;
      case 'ready': break;
      case 'showFolder': case 'move': case 'newFolder': case 'renameFolder': case 'deleteFolder': case 'folderAreas': case 'newFolderFromArea':
        await this.onFolderMessage(m); break;
      case 'search': await this.find(m.q, m.all, !!m.yours); return;
      case 'ask': await this.ask(m.q, m.all, !!m.yours); return;
      case 'openResult': await this.openResult(m.id, m.file); return;
    }
    this.push();
  }

  // ---- search (search.js) ----
  post(m) { if (this.view) void this.view.webview.postMessage(m); }
  shows(all) { return all ? undefined : cwd => this.scope.shows(cwd); }

  // A session history.py moved out of Claude Code's own list (another session or a timer started it) goes back
  // there first: Claude Code opens one only from its own folder. False, with the reason shown, when it can't.
  async bringBack(id) {
    const moved = this.origins && this.origins.movedFile(id);
    if (!moved) return true;
    const why = await this.origins.back(id);
    if (!why) return true;
    const pick = await vscode.window.showInformationMessage(
      `Claude Sessions: that session was moved out of your history, and it could not be put back to open it (${why}).`, 'Open transcript');
    if (pick === 'Open transcript') await this.showTranscript(moved);
    return false;
  }

  async showTranscript(file) {
    await vscode.window.showTextDocument(await vscode.workspace.openTextDocument(vscode.Uri.file(file)), { preview: true });
  }

  // Whether Claude Code here can open a result: its transcript is in this login's folder, or was moved out of it.
  opensHere(file) {
    return file.startsWith(path.join(path.dirname(sessionsDir()), 'projects') + path.sep) || !!(this.origins && this.origins.moved(file));
  }

  // Results with each session's state now: running, asleep, or ended. `yours`: only what you started or typed in,
  // sit-downs and Desks.
  results(q, all, yours, more) {
    if (this.origins) this.origins.read();
    yours = yours && !!(this.origins && this.origins.known); // nothing known: every match, and the panel says so
    return this.index.search(q, { shows: this.shows(all), yours, ...more, origin: id => (this.origins ? this.origins.get(id) : null) })
      .map(r => ({ ...r, status: this.list.statusOf(r.id) || 'ended', here: this.opensHere(r.file), color: this.list.colorOf(r.id) }));
  }

  // A result opens as a session when Claude Code here keeps it; one from another Claude login or the
  // Windows side can only be read, so its transcript is offered instead.
  async openResult(id, file) {
    if (!file || this.opensHere(file)) { await this.onMessage({ type: 'focus', id }); return; }
    const pick = await vscode.window.showInformationMessage(
      `That session was saved by another Claude login or the Windows side (${path.dirname(path.dirname(file))}), so Claude Code here can't open it.`,
      'Open transcript');
    if (pick === 'Open transcript') await this.showTranscript(file);
  }

  async find(q, all, yours) {
    const query = this.lastQuery = { q, all, yours };
    const show = progress => this.post({ type: 'results', ...query, results: this.results(q, all, yours), progress, unknown: yours && !(this.origins && this.origins.known) });
    const asked = this.origins ? this.origins.refresh() : null; // null: who started each is known as of just now
    const building = this.index.update();
    const p = this.index.progress;
    // The first build takes a while: show what is indexed so far, and again when it is done.
    const early = p.total > 20 && p.done < p.total;
    if (early) show({ ...p });
    await building;
    if (!early || this.lastQuery === query) show(null);
    if (!asked) return;
    await asked; // a session started since may have moved in the order
    if (this.lastQuery === query) show(null);
  }

  // Ask Claude: one headless call over the best matches (or the most recent sessions when few match).
  // The best matches by their words, whoever started them: an errand's report often holds the answer. "Only yours"
  // holds here too.
  async ask(q, all, yours) {
    if (this.asking) return; // one at a time
    this.asking = true;
    try { await this.askNow(q, all, yours); } finally { this.asking = false; }
  }
  async askNow(q, all, yours) {
    this.post({ type: 'answer', q, all, yours, state: 'working', text: '', sources: [] });
    await this.index.update();
    let results = this.results(q, all, yours, { limit: 15, byWords: true });
    if (results.length < 5 && !yours) {
      const have = new Set(results.map(r => r.id));
      results = results.concat(this.index.recent(10, this.shows(all)).filter(r => !have.has(r.id))).slice(0, 15);
    }
    const answer = results.length
      ? await runAsk(askPrompt(q, results, this.index)).then(out => (out.error ? { state: 'error', text: out.error, sources: [] } : readAnswer(out.text, results)))
      : { state: 'none', text: '', sources: [] };
    this.post({ type: 'answer', q, all, yours, ...answer });
  }

  // A session started with `claude --bg` (a hive sub-session) is held by its background process, so
  // VS Code would say it is "still open somewhere else". Done with its turn, it is stopped there with
  // `claude stop` (the conversation is kept; a plain kill gets it restarted) and opens here. Watching
  // a background command (Claude Code's "shell"), it is handed over too: the stop ends the command, so
  // a note left for the session (spawns.js leaveResumeNote) tells it, as it opens here, what was cut
  // off. Waiting on you (a permission prompt or a question) with nothing else in flight, it is handed
  // over too: the stop comes before anything you were asked about ran, and the note tells it to ask
  // again, so the prompt shows up here. Still working, or waiting inside a helper agent it started, it
  // is left alone, with a terminal offer. It is stopped only if this window can open its transcript
  // (move.js): one working in another folder (a git worktree) is moved into the window's folder first
  // and its copy opened. Returns the id to open, or null.
  async handOver(id, moved) {
    const moving = this.moving || (this.moving = new Set());
    if (moving.has(id)) {
      vscode.window.setStatusBarMessage('Claude Sessions: that session is still being moved into this window; it opens once its copy has replied…', 6000);
      return null;
    }
    const reg = this.list.reg(id);
    if (reg && reg.codex) { await openCodex(id, this.codex); return null; }
    if (!reg) return this.wakeIn(id);
    if (reg.kind !== 'bg') return id;
    const job = reg.jobId || String(reg.sessionId).slice(0, 8);
    const name = displayName(reg);
    const login = move.configOf(reg.sessionId);
    if (login) return this.onOtherLogin(reg, login, name, job);
    const status = reg.status || 'idle';
    const watching = status === 'shell' || status === 'watching'; // the list calls Claude Code's "shell" watching
    const waiting = status === 'waiting' ? jobs.waitingOn(reg.sessionId) : null;
    const askAgain = !!(waiting && waiting.alone);
    if (status !== 'idle' && !watching && !askAgain) {
      const doing = status === 'busy' ? 'still working'
        : status === 'watching' ? 'watching a background command'
          : waiting ? 'waiting for an answer inside a helper agent it started (opening it here would cut that off)'
            : 'waiting for an answer';
      const pick = await vscode.window.showInformationMessage(
        `"${name}" is ${doing} in the background. Watch it in a terminal, or click it again once it's done.`,
        'Watch in terminal');
      if (pick === 'Watch in terminal') {
        const t = vscode.window.createTerminal({ name, cwd: reg.cwd || undefined });
        t.sendText(`claude attach ${job}`);
        t.show();
      }
      return null;
    }
    // What the stop cuts off: a moved copy carries what its original was doing.
    const what = moved ? moved.what : watching ? transcripts.watchingFor(reg) : '';
    const needs = moved ? moved.needs : askAgain ? (waiting.needs || reg.waitingFor || 'your answer') : '';
    const folders = windowFolders();
    let placed = null; // { link, movedFrom }: its transcript linked into this window's folder (e1210-30)
    if (folders.length && !move.openFrom(folders, reg.sessionId)) {
      const transcript = !moved && transcripts.transcriptFor(reg);
      placed = transcript && this.placeIn(reg, folders, transcript);
      if (!placed) {
        if (transcript) return this.moveIn(reg, folders, { name, what: what || (watching ? 'a background command' : ''), needs });
        vscode.window.showInformationMessage(`Claude Sessions: "${name}" can't be opened in this window: its conversation isn't saved under this window's folder (${folders.join(', ')}), so it was left running in the background. Watch it with "claude attach ${job}" in a terminal.`);
        return null;
      }
    }
    const movedFrom = placed ? placed.movedFrom : '';
    let dropNote = () => {};
    if (what || needs || watching || movedFrom) {
      dropNote = spawns.leaveResumeNote(os.homedir(), reg.sessionId, what || (watching ? '' : null), needs, movedFrom);
    }
    if (what) {
      vscode.window.setStatusBarMessage(`Claude Sessions: bringing "${name}" in; its watch (${what}) stops, and it will be told so it can start it again…`, 6000);
    } else if (needs) {
      vscode.window.setStatusBarMessage(`Claude Sessions: bringing "${name}" in; it will ask again here (${needs})…`, 6000);
    } else if (watching) {
      vscode.window.setStatusBarMessage(`Claude Sessions: bringing "${name}" in; its watch stops, and it will be told so it can start it again…`, 6000);
    } else {
      vscode.window.setStatusBarMessage(`Claude Sessions: bringing "${name}" in from the background…`, 4000);
    }
    if (!(await this.stopJob(reg))) {
      dropNote();
      vscode.window.showInformationMessage(`Claude Sessions: couldn't stop "${name}" in the background, so it wasn't opened here (it would say it is open somewhere else). Try "claude stop ${job}" in a terminal.`);
      return null;
    }
    this.look();
    return id;
  }

  // A session working in a git worktree opens directly (e1210-30): its transcript is linked into this
  // window folder's project folder, where Claude Code's VS Code panel looks, and it opens under the same
  // id, with no copy to start and no reply to wait for. `movedFrom` is its folder when resuming won't
  // bring it back there (no worktree-state record), so the note tells it where its files are.
  // { link, movedFrom }, or null when the link can't be made or wouldn't be read (a worktree of a repo nested
  // in the window's folder; move.opensInPlace): moveIn, the copy, is the fallback.
  placeIn(reg, folders, transcript) {
    if (!move.opensInPlace(folders, reg.cwd)) return null;
    const link = move.place(folders, reg.cwd, reg.sessionId, transcript);
    if (!link) return null;
    return { link, movedFrom: reg.cwd && !move.restoresCwd(transcript, reg.cwd) ? reg.cwd : '' };
  }

  // A background session Claude Code retired (asleep, no process) whose conversation this window can't
  // open: moved in the same way, with nothing to stop. Any other row opens as before.
  wakeIn(id) {
    const row = this.list.rows(true).find(r => r.id === id);
    const login = row && row.retired && move.configOf(id);
    if (login) {
      vscode.window.showInformationMessage(`Claude Sessions: "${row.name || id.slice(0, 8)}" ran in the background on another Claude login (${login.replace(os.homedir(), '~')}), so it isn't opened in VS Code, which would carry it on under this window's login. A message from another session wakes it there.`);
      return null;
    }
    const folders = windowFolders();
    if (!row || !row.retired || !folders.length || move.openFrom(folders, id)) return id;
    const rec = { sessionId: id, cwd: row.cwd, name: row.name };
    const transcript = transcripts.transcriptFor(rec);
    if (!transcript) return id;
    const needs = row.retired === 'waiting' ? row.waitingFor : '';
    const placed = this.placeIn(rec, folders, transcript);
    if (placed) {
      if (needs || placed.movedFrom) spawns.leaveResumeNote(os.homedir(), id, null, needs, placed.movedFrom);
      return id;
    }
    return this.moveIn(rec, folders, { name: row.name, what: '', needs, asleep: true });
  }

  // A background session on another Claude login (a crew session started with CLAUDE_CONFIG_DIR, e1205-42):
  // crew folders are for background sessions only, so it is never stopped or opened here, where it would carry
  // on under this window's login. Watching it in a terminal runs `claude attach` on its own login.
  async onOtherLogin(reg, login, name, job) {
    const where = login.replace(os.homedir(), '~');
    const pick = await vscode.window.showInformationMessage(
      `"${name}" runs in the background on another Claude login (${where}), so it isn't opened in VS Code. Watch it in a terminal on that login instead.`,
      'Watch in terminal');
    if (pick === 'Watch in terminal') {
      const t = vscode.window.createTerminal({ name, cwd: reg.cwd || undefined, env: { CLAUDE_CONFIG_DIR: login } });
      t.sendText(`claude attach ${job}`);
      t.show();
    }
    return null;
  }

  // `claude stop`, then wait for its process to go. Whether it went.
  async stopJob(reg) {
    const job = reg.jobId || String(reg.sessionId).slice(0, 8);
    const stopped = await new Promise(resolve => {
      try {
        const child = require('child_process').execFile(claudeCommand(), ['stop', job], { cwd: reg.cwd || os.homedir(), timeout: 30e3 },
          err => resolve(!err));
        child.stdin.end();
      } catch { resolve(false); }
    });
    for (let i = 0; stopped && i < 40 && pidAlive(reg); i++) await new Promise(r => setTimeout(r, 200));
    return stopped && !pidAlive(reg);
  }

  // `claude --bg --resume` from `cwd`: the new job's id, or null.
  resumeBg(reg, cwd, prompt) {
    const job = move.jobState(reg.sessionId);
    const args = move.resumeArgs(reg.sessionId, job, transcripts.transcriptFor(reg), prompt);
    return new Promise(resolve => {
      try {
        const child = require('child_process').execFile(claudeCommand(), args, { cwd, env: move.resumeEnv(job), timeout: 90e3 },
          (err, stdout, stderr) => resolve(err ? null : move.backgrounded(String(stdout) + String(stderr))));
        child.stdin.end();
      } catch { resolve(null); }
    });
  }

  // A session working outside this window's folders (a git worktree): stopped, resumed in the background
  // from the window's folder, and, once that copy has replied, handed over and opened in its place
  // (decision e1123-25). A step that fails leaves it running, and says so.
  async moveIn(reg, folders, how) {
    this.moving.add(reg.sessionId);
    try { return await this.moveInNow(reg, folders, how); } finally { this.moving.delete(reg.sessionId); }
  }
  async moveInNow(reg, folders, { name, what, needs, asleep }) {
    const to = move.homeFolder(folders, reg.cwd);
    vscode.window.setStatusBarMessage(`Claude Sessions: moving "${name}" into ${to} so it can open here…`, 10000);
    if (!asleep && !(await this.stopJob(reg))) {
      vscode.window.showInformationMessage(`Claude Sessions: "${name}" works in ${reg.cwd}, outside this window's folder, so it has to be moved before it can open here, and it couldn't be stopped to move it. It is still running in the background.`);
      return null;
    }
    this.look();
    const short = await this.resumeBg(reg, to, move.movedNote({ name, from: reg.cwd, to, watching: what, waiting: needs }));
    if (!short && asleep) {
      vscode.window.showInformationMessage(`Claude Sessions: couldn't move "${name}" into ${to} so it could open here. It stays asleep as it was, and a message still wakes it.`);
      return null;
    }
    if (!short) {
      const back = await this.resumeBg(reg, reg.cwd, move.backNote({ name, to }));
      this.look();
      vscode.window.showInformationMessage(back
        ? `Claude Sessions: couldn't move "${name}" into ${to} so it could open here, so it was resumed where it was (${reg.cwd}) and runs in the background. Watch it with "claude attach ${back}" in a terminal.`
        : `Claude Sessions: couldn't move "${name}" into ${to}, and resuming it where it was failed too. It is stopped; its conversation is kept. To carry it on: cd ${reg.cwd} && claude --resume ${reg.sessionId}`);
      return null;
    }
    const copy = await this.settle(short, to);
    if (!copy) {
      vscode.window.showInformationMessage(`Claude Sessions: "${name}" was moved into ${to} and runs there in the background, but its copy hasn't replied yet. Click it again once it has.`);
      return null;
    }
    return this.handOver(copy, { what, needs });
  }

  // Waits for the new job's session to reply to the move note: its session id, or null.
  async settle(short, folder) {
    const tries = Math.round((cfg().get('moveWaitSeconds') || 180) * 2);
    for (let i = 0; i < tries; i++) {
      const rec = readRegistry().find(r => r.jobId === short || String(r.sessionId).startsWith(short));
      if (rec && move.settled(rec, move.transcriptIn(folder, rec.sessionId))) { this.look(); this.push(); return rec.sessionId; }
      await new Promise(r => setTimeout(r, 500));
    }
    return null;
  }

  // The X: off the list and its process stopped. A session working, watching or waiting on you asks first.
  async remove(id) {
    if (this.look) this.look(); // what it is doing now, not at the last look
    const risk = this.list.stopRisk(id);
    let stop = true;
    if (risk) {
      const row = this.list.rows(true).find(r => r.id === id);
      const codex = !!(row && row.codex);
      const pick = await vscode.window.showWarningMessage(
        `"${row ? row.name : id}" is ${RISK[risk][0]}. Stop it too?`,
        { modal: true, detail: `Stopping ${codex ? '' : 'ends its process and '}cuts off what it is ${RISK[risk][1]}. The conversation is saved: ↩ in Removed brings it back until VS Code restarts, and ${codex ? "Codex's" : "Claude Code's"} own session list always has it.` },
        STOP_AND_REMOVE, REMOVE_ONLY);
      if (!pick) return;
      stop = pick === STOP_AND_REMOVE;
      if (stop && codex && !(await this.codex.stop(id))) {
        vscode.window.showWarningMessage(`Claude Sessions: couldn't stop "${row.name}", so it stays listed. Open it to stop it there.`);
        return;
      }
    }
    this.list.act({ type: 'dismiss', id, stop });
  }

  // Right-click the X → remove every ready-to-close crew session you see (builders, triage, kit
  // leads) at once. Each is checked again here: one that took up new work since stays.
  removeCrew(ids) {
    if (this.look) this.look();
    const rows = new Map(this.list.rows(true).map(r => [r.id, r]));
    for (const id of Array.isArray(ids) ? ids : []) {
      const r = rows.get(id);
      if (r && r.crew && r.attention === 'closable' && !r.dismissed && !this.list.stopRisk(id)) this.list.act({ type: 'dismiss', id, stop: true });
    }
  }

  // Put to sleep (right-click): stops the process to free its memory and leaves the row where it is,
  // asleep, as auto-close does. Asks first if it is working or waiting for you.
  async sleep(id) {
    if (this.look) this.look();
    const reg = this.list.reg(id);
    if (reg && reg.codex) return this.sleepCodex(reg);
    const risk = this.list.stopRisk(id);
    if (risk) {
      const row = this.list.rows(true).find(r => r.id === id);
      const pick = await vscode.window.showWarningMessage(
        `"${row ? row.name : id}" is ${RISK[risk][0]}. Put it to sleep anyway?`,
        { modal: true, detail: `Its process ends, which cuts off what it is ${RISK[risk][1]}. It stays on the list; click it to wake it and the conversation carries on.` },
        PUT_TO_SLEEP);
      if (pick !== PUT_TO_SLEEP) return;
    }
    this.list.act({ type: 'sleep', id });
  }

  // A Codex session sleeps once VS Code let go of it and its server freed it, about a minute later; until then its
  // row reads as falling asleep. One at work is left alone: it can sleep once it is idle.
  async sleepCodex(reg) {
    const row = this.list.rows(true).find(r => r.id === reg.sessionId);
    const name = row ? row.name : reg.sessionId;
    if (this.list.stopRisk(reg.sessionId)) {
      vscode.window.showInformationMessage(`Claude Sessions: "${name}" is at work or waiting on you. Put it to sleep once it is idle.`);
      return;
    }
    const done = this.list.sleepCodex(reg);
    this.push();
    const why = await done;
    if (why) vscode.window.showWarningMessage(`Claude Sessions: couldn't put "${name}" to sleep: ${why}. It stays awake.`);
    if (this.look) this.look();
    this.push();
  }

  // A session whose claude.ai connectors failed to load (0.58.0) is marked on its row; it also gets one
  // warning, in the one window that first writes its mark under connectors-told, with how to reopen it.
  // Crew are marked on their row only.
  tellConnectors(rows) {
    const told = this.toldConnectors || (this.toldConnectors = new Set());
    for (const r of rows) {
      if (!r.connectorsLost || r.crew || r.closed) continue;
      const key = `${r.id}.${r.connectorsLost}`;
      if (told.has(key)) continue;
      told.add(key);
      if (!claimConnectorsTold(key)) continue;
      const how = r.canStop ? 'Put it to sleep, then click it to wake it.' : 'Close its tab and open it again from the panel.';
      void Promise.resolve(vscode.window.showWarningMessage(
        `Claude Sessions: "${r.name}": connectors failed to load; reopen to retry. Its claude.ai connectors (Slack, Gmail, Google Drive, ...) didn't load when its process started, and Claude Code doesn't try again. ${how}`,
        ...(r.canStop ? [PUT_TO_SLEEP] : []))).then(pick => (pick === PUT_TO_SLEEP ? this.sleep(r.id) : undefined));
    }
  }

  toggleAll() {
    this.showAll = !this.showAll;
    void this.context.globalState.update(SHOW_ALL_KEY, this.showAll);
    this.push();
  }

  push() {
    // Folders first: reading them loads the latest copy, so the tabs and the rows' filing agree.
    const folders = this.list.folderNames;
    const recapped = this.recaps ? this.recaps.map() : new Map();
    const rows = this.list.rows(this.showAll).map(r => {
      const rc = recapped.get(r.id);
      return { ...r, recap: rc ? { asked: rc.asked, now: rc.now } : null };
    });
    const live = rows.filter(r => !r.dismissed);
    writeSnapshot(live, this.showAll);
    this.tellConnectors(live);
    // A filed session counts only when it needs you; its ready shows as a dot on its folder's tab.
    // One that reported to the Desk is answered there, so it doesn't count either. A red (ready to
    // close) or paused one answering your own prompt counts like green. The kit's crew counts only
    // when it needs you (e1207-17).
    const needing = live.filter(r => r.attention === 'waiting' || ((r.attention === 'ready' || r.answered) && !r.folder && !r.crew)).length;
    if (this.viewFolder && !folders.includes(this.viewFolder)) this.showFolder('');
    if (this.view) {
      this.view.badge = needing ? { value: needing, tooltip: `${needing} session${needing === 1 ? '' : 's'} need${needing === 1 ? 's' : ''} you` } : undefined;
      void this.view.webview.postMessage({
        type: 'state', rows, showAll: this.showAll, showDismissed: this.showDismissed,
        folders, viewFolder: this.viewFolder,
        folderAreas: Object.fromEntries(folders.map(f => [f, this.list.areasOf(f).map(a => `${a.area} (${path.basename(a.workspace)})`)])),
        soundOn: !!cfg().get('sound.enabled'), now: Date.now(), away: readAway(),
        window: (vscode.workspace.workspaceFolders || []).map(f => path.basename(f.uri.fsPath)).join(', ') || 'no folder',
      });
    }
    // This window's sessions whose turn ended since their recap was written get a new one (recap.js).
    if (this.recaps && cfg().get('recaps') !== false) this.recaps.want(live.filter(r => this.scope.shows(r.cwd)));
  }
}

// `claude -p` with no tools, MCP servers or settings files, and nothing saved to the session list,
// started in the panel's own empty folder (headless.js).
function claudeCommand() {
  const set = cfg().get('askCommand');
  if (set) return set;
  for (const p of [path.join(os.homedir(), '.local', 'bin', 'claude'), path.join(os.homedir(), '.claude', 'local', 'claude')]) if (fs.existsSync(p)) return p;
  return 'claude';
}
function runAsk(prompt, model) {
  return new Promise(resolve => {
    const args = ['-p', '--no-session-persistence', '--model', model || cfg().get('askModel') || 'sonnet', '--tools', '',
      '--strict-mcp-config', '--setting-sources', '', '--output-format', 'json'];
    let child;
    try {
      child = require('child_process').execFile(claudeCommand(), args, { cwd: headlessCwd(), timeout: 120e3, maxBuffer: 8 << 20 }, (err, stdout, stderr) => {
        let out = null;
        try { out = JSON.parse(stdout); } catch { /* not JSON */ }
        if (out && !out.is_error && !err) return resolve({ text: out.result });
        const why = (out && out.result) || String(stderr || '').trim() || (err && err.message) || 'no answer';
        resolve({ error: `Claude could not answer: ${String(why).slice(0, 200)}` });
      });
    } catch (e) { resolve({ error: `Could not start claude (${e.message}).` }); return; }
    child.stdin.on('error', () => {});
    child.stdin.end(prompt);
  });
}

function searchRoots() {
  const set = cfg().get('searchFolders');
  if (Array.isArray(set) && set.length) return set;
  const home = os.homedir();
  const out = [];
  try { for (const d of fs.readdirSync(home)) if (d.startsWith('.claude')) out.push(path.join(home, d, 'projects')); } catch { /* none */ }
  if (isWsl()) {
    try { for (const u of fs.readdirSync('/mnt/c/Users')) out.push(path.join('/mnt/c/Users', u, '.claude', 'projects')); } catch { /* none */ }
  }
  return out.filter(p => { try { return fs.statSync(p).isDirectory(); } catch { return false; } });
}

// Opens a session where Claude Code's "Preferred Location" setting says: the chat sidebar when it
// is "sidebar", unless the session already has its own tab, which is then revealed. Without the
// programmatic flag, editor.open always opens a tab for a session not on screen (every restored
// "not running" row) and switches that setting to tabs as a side effect.
const OPEN_COMMAND = 'claude-vscode.editor.open';
function openSession(id) {
  const cmd = cfg().get('focusCommand') || OPEN_COMMAND;
  if (cmd !== OPEN_COMMAND) return vscode.commands.executeCommand(cmd, id);
  return vscode.commands.executeCommand(cmd, id, undefined, undefined, undefined, undefined, { programmatic: 'honor-preferred-location' });
}

// Opens a Codex session where a Claude one would open: in the Codex sidebar when Claude Code's "Preferred
// Location" is "sidebar", unless it already has its own tab, which is then shown. The sidebar is reached
// through the Codex extension's own link handler, its only way in from outside; VS Code asks once whether
// to allow that, and a no there opens nothing. A tab is the fallback when the link can't be handed over.
const CODEX = 'openai.chatgpt';
const RELOAD_WINDOW = 'Reload Window';
// What it opens counts as seen, for Alt+Q.
async function openCodex(id, codex) {
  const uri = vscode.Uri.from({ scheme: 'openai-codex', authority: 'route', path: `/local/${id}` });
  const open = vscode.window.tabGroups.all.find(g => g.tabs.some(t => t.input && t.input.uri && t.input.uri.toString() === uri.toString()));
  if (!open && vscode.workspace.getConfiguration('claudeCode').get('preferredLocation') === 'sidebar') {
    const link = vscode.Uri.from({ scheme: vscode.env.uriScheme, authority: CODEX, path: `/local/${id}` });
    let taken = false;
    try { taken = await vscode.env.openExternal(link); } catch { /* a tab, then */ }
    if (taken) { codex.seen(id, 'sidebar'); return; }
  }
  await vscode.commands.executeCommand('vscode.openWith', uri, 'chatgpt.conversationEditor',
    { viewColumn: open ? open.viewColumn : vscode.ViewColumn.Active, preserveFocus: false, preview: false });
  codex.seen(id, 'tab');
}

// This window's Codex is on a private server: on another login it answers "no rollout found" for every
// session here, and two servers must not write in one session. A reload joins it to the shared one, if the setting that does so is there.
async function offerReload() {
  if (!/codex-shared$/.test(vscode.workspace.getConfiguration('chatgpt').get('cliExecutable') || '')) {
    vscode.window.showWarningMessage('This window\'s Codex runs on its own server, so it can\'t open this session. Set "chatgpt.cliExecutable" to codex/codex-shared in a checkout of claude-sessions-panel (README, "Codex on one server"), then reload the window.');
    return;
  }
  const pick = await vscode.window.showWarningMessage('This window\'s Codex isn\'t on the shared server this session runs on. Reload the window to join it. A Claude reply in progress in this window is cut off by the reload.', RELOAD_WINDOW);
  if (pick === RELOAD_WINDOW) await vscode.commands.executeCommand('workbench.action.reloadWindow');
}

// ---- snapshot for the sessions skill -------------------------------------------
//
// The rows this window's panel shows, written to ~/.claude/sessions-panel/<window>.json each
// time they change, so a Claude session can read "the sessions in my panel" (the companion
// plugin's sessions skill). One file per window, keyed by its folders.

function snapshotDir() { return path.join(os.homedir(), '.claude', 'sessions-panel'); }

// One mark per lost-connectors warning, shared by every window: the first to write it shows the warning.
// Marks older than CONNECTORS_TOLD_KEEP_MS are cleared on the first look.
const CONNECTORS_TOLD_KEEP_MS = 14 * 86400e3;
let connectorsToldPruned = false;
function claimConnectorsTold(key) {
  const dir = path.join(snapshotDir(), 'connectors-told');
  try {
    fs.mkdirSync(dir, { recursive: true });
    if (!connectorsToldPruned) {
      connectorsToldPruned = true;
      for (const f of fs.readdirSync(dir)) {
        try { if (Date.now() - fs.statSync(path.join(dir, f)).mtimeMs > CONNECTORS_TOLD_KEEP_MS) fs.unlinkSync(path.join(dir, f)); } catch { /* gone */ }
      }
    }
    fs.writeFileSync(path.join(dir, key), '', { flag: 'wx' });
    try { fs.utimesSync(path.join(dir, key), Date.now() / 1000, Date.now() / 1000); } catch { /* kept at the file's own time */ }
    return true;
  } catch (e) { return e.code !== 'EEXIST'; }
}
let lastSnapshot = '';
function writeSnapshot(rows, showAll) {
  const folders = (vscode.workspace.workspaceFolders || []).map(f => f.uri.fsPath);
  const body = {
    folders, showAll,
    rows: rows.map(r => ({
      id: r.id, name: r.name, cwd: r.cwd,
      state: r.attention || (r.closed ? 'closed' : r.status === 'offline' ? 'not running' : r.status),
      ...(r.codex ? { codex: true } : {}),
      ...(r.folder ? { folder: r.folder } : {}),
      ...(r.parked ? { parked: true } : {}),
      ...(r.retired ? { retired: r.retired } : {}),
      ...(r.note ? { note: r.note } : {}),
      ...(r.recap ? { asked: r.recap.asked, now: r.recap.now } : {}),
    })),
  };
  const text = JSON.stringify(body);
  if (text === lastSnapshot) return;
  lastSnapshot = text;
  const key = crypto.createHash('sha1').update(folders.join('\n') || 'no-folder').digest('hex').slice(0, 12);
  const file = path.join(snapshotDir(), key + '.json');
  try {
    fs.mkdirSync(snapshotDir(), { recursive: true });
    fs.writeFileSync(file + '.tmp', JSON.stringify({ ...body, updatedAt: Date.now() }, null, 1));
    fs.renameSync(file + '.tmp', file);
  } catch { /* the skill falls back to the live registry */ }
}

function html(webview, rootUri) {
  const nonce = Math.random().toString(36).slice(2) + Math.random().toString(36).slice(2);
  const script = webview.asWebviewUri(vscode.Uri.joinPath(rootUri, 'media', 'panel.js'));
  const crew = webview.asWebviewUri(vscode.Uri.joinPath(rootUri, 'media', 'crew.js'));
  const style = webview.asWebviewUri(vscode.Uri.joinPath(rootUri, 'media', 'panel.css'));
  return `<!DOCTYPE html><html><head><meta charset="UTF-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src ${webview.cspSource}; script-src 'nonce-${nonce}';">
<link rel="stylesheet" href="${style}"><title>Claude Sessions</title></head>
<body><div id="bar"></div><div id="search" hidden></div><div id="list"></div><div id="dismissed"></div>
<script nonce="${nonce}" src="${crew}"></script>
<script nonce="${nonce}" src="${script}"></script></body></html>`;
}

// ---- session history (Alt+Q / Alt+Shift+Q) ------------------------------------
//
// The session-trail mod writes ~/.claude/session-trail/<id>.json each time VS Code
// shows or hides a Claude session; a Codex session's last time on screen is in
// ~/.claude/codex-trail (codex.js, seen). Going back walks a snapshot of this window's
// live sessions of both kinds, most recently shown first. The walk continues while you are still on
// the session it last took you to; look at any other session and the next press
// starts a fresh walk from there, so one press always means "the one before this".

function trailDir() { return path.join(os.homedir(), '.claude', 'session-trail'); }

function readTrail() {
  const out = new Map();
  let files = [];
  try { files = fs.readdirSync(trailDir()).filter(f => f.endsWith('.json')); } catch { return out; }
  for (const f of files) {
    try {
      const t = JSON.parse(fs.readFileSync(path.join(trailDir(), f), 'utf8'));
      if (t && t.sessionId && t.shownAt) out.set(t.sessionId, t);
    } catch { /* half-written: skip this pass */ }
  }
  return out;
}

// A Codex chat's editor tab, and the session it shows; null for any other tab.
function codexTabId(tab) {
  const uri = tab && tab.input && tab.input.uri;
  const m = uri && uri.scheme === 'openai-codex' && /^\/local\/([^/]+)$/.exec(uri.path || '');
  return m ? m[1] : null;
}

// Whether a Codex session is on screen in this window. Its tab says so. A chat in Codex's own sidebar has no
// word for it: one with no tab is on screen if its last look was in this window, not in a tab since closed,
// and nothing let go of it after; among those, the newest look decides.
function codexShown(id, t) {
  let tabbed = false;
  for (const g of vscode.window.tabGroups.all) {
    for (const tab of g.tabs) if (codexTabId(tab) === id) { if (tab.isActive) return true; tabbed = true; }
  }
  return !tabbed && t.host === process.pid && t.where !== 'tab' && !(t.hiddenAt >= t.shownAt);
}

class History {
  constructor(look, list, scope, codex) { this.look = look; this.list = list; this.scope = scope; this.codex = codex; this.walk = null; }

  // This window's live sessions that VS Code has shown, most recently shown first.
  ordered() {
    this.look();
    const live = new Map(this.list.running().map(s => [s.sessionId, s]));
    const rows = [];
    for (const [id, t] of readTrail()) {
      const s = live.get(id);
      if (!s || s.codex || !this.scope.shows(s.cwd || t.cwd)) continue;
      rows.push({ id, name: displayName(s), shown: !!t.shown, shownAt: t.shownAt });
    }
    // A window on its own Codex server can't open them: they are left out of its walk.
    const codexHere = windowServer() !== 'private';
    for (const [id, t] of codexHere ? this.codex.readSeen() : []) {
      const s = live.get(id);
      if (!s || !s.codex || !this.scope.shows(s.cwd)) continue;
      rows.push({ id, name: s.name || String(id).slice(0, 8), codex: true, shown: codexShown(id, t), shownAt: t.shownAt });
    }
    rows.sort((a, b) => b.shownAt - a.shownAt);
    return rows;
  }

  current(rows) {
    const shown = rows.filter(r => r.shown);
    return shown.length ? shown[0].id : null;
  }

  async step(dir) {
    const rows = this.ordered();
    const cur = this.current(rows);
    const walking = this.walk && cur !== null && this.walk.list[this.walk.at]?.id === cur;
    if (!walking) {
      if (dir > 0) { vscode.window.setStatusBarMessage('Claude Sessions: no later session in this walk', 2500); return; }
      const list = cur ? [rows.find(r => r.id === cur), ...rows.filter(r => r.id !== cur)] : rows;
      this.walk = { list, at: cur ? 0 : -1 };
    }
    const next = this.walk.at + (dir < 0 ? 1 : -1);
    if (next < 0 || next >= this.walk.list.length) {
      vscode.window.setStatusBarMessage(`Claude Sessions: no ${dir < 0 ? 'earlier' : 'later'} session`, 2500);
      return;
    }
    this.walk.at = next;
    const target = this.walk.list[next];
    try {
      if (target.codex) await openCodex(target.id, this.codex);
      else await openSession(target.id);
      vscode.window.setStatusBarMessage(`${target.codex ? 'Codex' : 'Claude'}: ${target.name}  (${next + 1}/${this.walk.list.length})`, 2500);
    } catch (e) {
      vscode.window.showWarningMessage(`Claude Sessions: could not open that session (${e.message}).`);
    }
  }
}

// ---- aside on a highlight (Alt+A) ----------------------------------------------
//
// Select text in a Claude reply and press Alt+A. VS Code's copy command copies a
// focused webview's selection, so the panel copies it (putting your clipboard back
// afterwards) and drops it in the inbox of the session this window shows. The
// side-fork mod in that session picks it up and opens an aside on it.

function sideForkInbox(sessionId) {
  return path.join(os.homedir(), '.claude', 'side-fork', 'inbox', sessionId + '.json');
}

async function askAside(history) {
  const rows = history.ordered().filter(r => !r.codex); // what's selected is taken to be in a Claude session, as before Codex rows
  const cur = history.current(rows);
  if (!cur) {
    vscode.window.showWarningMessage('Claude Sessions: no Claude session is on screen in this window yet. Show one (sessions need the session-trail and side-fork mods loaded), then try again.');
    return;
  }
  const clip = vscode.env.clipboard;
  const before = await clip.readText();
  const sentinel = `⁣claude-sessions-${Date.now()}`;
  let selected = '';
  try {
    await clip.writeText(sentinel);
    await vscode.commands.executeCommand('editor.action.clipboardCopyAction');
    await new Promise(r => setTimeout(r, 150));
    selected = await clip.readText();
  } finally {
    await clip.writeText(before);
  }
  if (!selected || selected === sentinel || !selected.trim()) {
    vscode.window.setStatusBarMessage('Claude Sessions: select some text in a Claude reply first', 3000);
    return;
  }
  const file = sideForkInbox(cur);
  const req = { id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`, text: selected.slice(0, 4000), at: Date.now() };
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file + '.tmp', JSON.stringify(req));
    fs.renameSync(file + '.tmp', file);
  } catch (e) {
    vscode.window.showWarningMessage(`Claude Sessions: could not hand the highlight to the session (${e.message}).`);
    return;
  }
  const shown = selected.replace(/\s+/g, ' ').trim();
  vscode.window.setStatusBarMessage(`Aside: "${shown.length > 50 ? shown.slice(0, 49) + '…' : shown}"`, 3000);
}

// ---- start ------------------------------------------------------------------

// host: { context, root (this copy's folder), view (the panel's view, if VS Code has shown it), carried }.
// Returns { attach(view), stop() }; stop() undoes everything start did and returns the state to carry.
function start(host) {
  const { context } = host;
  extensionRoot = host.root;
  const subs = [];
  const scope = windowScope(() => (vscode.workspace.workspaceFolders || []).map(f => f.uri.fsPath));
  const codex = new CodexSessions();
  const readers = codex.over(transcripts);
  const running = () => [...readRegistry(), ...codex.regs()];
  const list = new SessionList({
    store: context.globalState, transcripts: readers, procs, scope, now: () => Date.now(),
    hive: new HiveLog(path.join(os.homedir(), '.claude', 'session-hive')),
    autoColors: () => cfg().get('autoColors'),
    readyFrom: () => cfg().get('sound.readyFrom'),
    noRemovedList: () => cfg().get('noRemovedList'),
    removedClearMs: () => (cfg().get('removedClearHours') || 12) * 3600e3,
    autoCloseMs: () => { const h = cfg().get('autoCloseHours'); return (typeof h === 'number' && h >= 0 ? h : 4) * 3600e3; },
    live: running(), ended: () => readRegistry(true), parkedJob: jobs.parkedJob, failedSpent: jobs.failedSpent,
    lineage: makeLineage(transcripts.transcriptFor), codexSleep: id => codex.sleep(id),
  }, host.carried);
  // A look at the registry and the trail; plays the sounds the changes call for.
  const look = () => { for (const kind of list.observe(running(), readTrail())) playSound(kind); };
  const provider = new Provider(context, list, vscode.Uri.file(host.root), host.carried);
  provider.look = look;
  provider.scope = scope;
  provider.codex = codex;
  // The one-line recaps: a small model's ASKED / NOW for each session, after its turn ends.
  const recaps = new Recaps({
    store: context.globalState, transcripts: readers, now: () => Date.now(),
    run: prompt => runAsk(prompt, cfg().get('recapModel') || 'haiku'),
    onChange: () => provider.push(),
  });
  provider.recaps = recaps;
  provider.index = new SearchIndex({ roots: searchRoots, cacheFile: path.join(snapshotDir(), 'search-index.json'), now: () => Date.now() });
  provider.origins = new Origins({ home: os.homedir() });
  void provider.index.update(); // build in the background, so the first search is quick
  const history = new History(look, list, scope, codex);
  // A Codex tab coming to the front, however it got there, is a Codex session seen; one closed has left the
  // screen. Other tab changes (a title, a move) are no look.
  let frontCodex = null;
  const codexTabSeen = e => {
    for (const tab of (e && e.closed) || []) { const id = codexTabId(tab); if (id && codex.has(id)) codex.hidden(id); }
    const id = codexTabId(vscode.window.tabGroups.activeTabGroup && vscode.window.tabGroups.activeTabGroup.activeTab);
    if (id !== frontCodex && id && codex.has(id)) codex.seen(id, 'tab');
    frontCodex = id;
  };
  if (vscode.window.tabGroups.onDidChangeTabs) {
    subs.push(vscode.window.tabGroups.onDidChangeTabs(codexTabSeen), vscode.window.tabGroups.onDidChangeTabGroups(codexTabSeen));
  }
  subs.push({ dispose: () => provider.detach() });

  let timer = null;
  const tick = () => { look(); provider.push(); void provider.offerArea(); };
  const schedule = () => { if (timer) clearTimeout(timer); timer = setTimeout(tick, 150); };

  tick();
  let watcher = null;
  try { watcher = fs.watch(sessionsDir(), { persistent: false }, schedule); } catch { /* dir may not exist yet */ }
  let trailWatcher = null; // a session shown or hidden: closed sessions leave at once
  try { fs.mkdirSync(trailDir(), { recursive: true }); trailWatcher = fs.watch(trailDir(), { persistent: false }, schedule); } catch { /* no watch: the poll covers it */ }
  let codexWatcher = null; // Codex sessions' register
  try { fs.mkdirSync(registerDir(), { recursive: true }); codexWatcher = fs.watch(registerDir(), { persistent: false }, schedule); } catch { /* the poll covers it */ }
  const poll = setInterval(tick, 5000); // fallback: pid deaths and missed events
  subs.push({ dispose: () => { if (watcher) watcher.close(); if (trailWatcher) trailWatcher.close(); if (codexWatcher) codexWatcher.close(); clearInterval(poll); if (timer) clearTimeout(timer); } });

  // Hive sub-sessions open here as Claude Code tabs (spawns.js). The window announces its folders,
  // and opens each request for its first folder, the folder a new tab's session starts in.
  const folders = () => (vscode.workspace.workspaceFolders || []).map(f => f.uri.fsPath);
  let unannounce = () => {};
  const tabsOn = () => cfg().get('subSessionTabs') === true;
  const announce = () => {
    unannounce(); unannounce = () => {};
    if (tabsOn()) unannounce = spawns.announcePanel(os.homedir(), process.pid, procs.procStartOf(process.pid), folders());
  };
  const openRequested = () => {
    if (!tabsOn()) return;
    for (const req of spawns.takeRequests(os.homedir(), folders(), Date.now())) {
      Promise.resolve(vscode.commands.executeCommand(OPEN_COMMAND, undefined, spawns.tagText(req), undefined, undefined, undefined, { programmatic: 'pin-to-panel' }))
        .catch(err => vscode.window.showWarningMessage(`Claude Sessions: couldn't open a tab for sub-session "${req.name}": ${err && err.message || err}. It will start in the background instead.`));
    }
  };
  announce();
  // Away mode closed VS Code and opened it again: the conversation that was on screen is asked for in a file.
  let reopening = false;
  const reopenAsked = () => {
    const id = !reopening && reopen.asked(os.homedir(), scope.owns, Date.now());
    if (!id) return;
    reopening = true;
    Promise.resolve(openSession(id)).then(() => reopen.done(os.homedir()), () => { /* Claude Code isn't up yet: next second */ })
      .finally(() => { reopening = false; });
  };
  const spawnDir = path.join(spawns.hiveDir(os.homedir()), 'spawn');
  let spawnWatcher = null;
  try { fs.mkdirSync(spawnDir, { recursive: true }); spawnWatcher = fs.watch(spawnDir, { persistent: false }, openRequested); } catch { /* the poll covers it */ }
  const spawnPoll = setInterval(() => { openRequested(); reopenAsked(); }, 1000); // a missed watch event costs a second, not the tab
  openRequested();
  subs.push(vscode.workspace.onDidChangeWorkspaceFolders(announce));
  subs.push(vscode.workspace.onDidChangeConfiguration(e => { if (e.affectsConfiguration('claudeSessions.subSessionTabs')) announce(); }));
  subs.push({ dispose: () => { if (spawnWatcher) spawnWatcher.close(); clearInterval(spawnPoll); unannounce(); } });
  subs.push(vscode.workspace.onDidChangeConfiguration(e => { if (e.affectsConfiguration('claudeSessions')) tick(); }));

  subs.push(
    vscode.commands.registerCommand('claudeSessions.refresh', tick),
    vscode.commands.registerCommand('claudeSessions.toggleAllWindows', () => provider.toggleAll()),
    vscode.commands.registerCommand('claudeSessions.toggleSound', async () => {
      const on = !cfg().get('sound.enabled');
      await cfg().update('sound.enabled', on, vscode.ConfigurationTarget.Global);
      vscode.window.setStatusBarMessage(`Claude Sessions: sounds ${on ? 'on' : 'off'}`, 2500);
      provider.push();
    }),
    vscode.commands.registerCommand('claudeSessions.testSounds', async () => {
      const ready = await playSound('ready', true);
      const waiting = await playSound('waiting', true);
      if (!ready && !waiting) vscode.window.showInformationMessage('Claude Sessions: Windows says it played both test sounds. Heard nothing? Check the Volume Mixer (Windows PowerShell may be muted there) and the output device.');
      else vscode.window.showWarningMessage(`Claude Sessions: test sounds failed. Ready: ${ready || 'played'}. Waiting: ${waiting || 'played'}.`);
    }),
    vscode.commands.registerCommand('claudeSessions.pickReadySound', () => pickSound('ready')),
    vscode.commands.registerCommand('claudeSessions.pickWaitingSound', () => pickSound('waiting')),
    vscode.commands.registerCommand('claudeSessions.goBack', () => history.step(-1)),
    vscode.commands.registerCommand('claudeSessions.goForward', () => history.step(1)),
    vscode.commands.registerCommand('claudeSessions.askAside', () => askAside(history)),
    vscode.commands.registerCommand('claudeSessions.search', async () => {
      await vscode.commands.executeCommand('claudeSessions.view.focus');
      provider.post({ type: 'openSearch' });
    }),
  );

  if (host.view) provider.resolveWebviewView(host.view);
  return {
    attach: view => provider.resolveWebviewView(view),
    recapsIdle: () => recaps.idle(),
    stop() {
      recaps.queue = []; recaps.onChange = () => {}; // a recap still running lands in the store only
      for (const s of subs.splice(0)) { try { s.dispose(); } catch { /* keep going */ } }
      if (provider.index) provider.index.flush();
      return { ...list.handOver(), showDismissed: provider.showDismissed };
    },
  };
}

module.exports = { start };
