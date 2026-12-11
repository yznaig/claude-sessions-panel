// A background session can be opened here only if its transcript sits in the project folder of one of
// this window's folders: Claude Code's extension looks for a conversation only there, and starts a
// blank new one otherwise. A session that moved into a git worktree keeps its transcript in the
// worktree's project folder, so a plain hand-over (stop, then open) would stop it and open nothing
// (focus-next-1123 and runner-glossary-1123, 11-23). Such a session is moved in first: stopped,
// resumed in the background from the window's folder (`claude --bg --resume` forks it under a new id
// whose transcript sits in that folder's project folder), and opened once that copy has replied
// (decision e1123-25). That is the fallback now: first its transcript is linked into the window
// folder's project folder and it opens directly, under the same id (decision e1210-30). Claude Code
// finds the conversation through the link; a transcript that records entering the worktree (a
// `worktree-state` record, 99 of 107 on 12-10) brings the session back into it, writing through to the
// one real file; one that doesn't resumes in the window's folder, and the note tells it where its files
// are. Checked by hand 12-10 on throwaway sessions (copy and link; the link keeps one file).
// The pieces core.js's handOver puts together:
//
//   openFrom(folders, sessionId)  -> the window folder whose project folder holds its transcript, or null
//   place(folders, cwd, sessionId, transcript) -> links the transcript into the home folder's project folder; the link, or null
//   restoresCwd(transcript, cwd)  -> whether resuming it brings the session back into `cwd` (its last worktree-state record)
//   homeFolder(folders, cwd)      -> the window folder to move a session working in `cwd` into
//   opensInPlace(folders, cwd)    -> whether VS Code opens it under its own id (not a nested repo's worktree)
//   resumeArgs(sessionId, job, transcript, prompt) -> `claude` arguments that resume it as it was started
//   resumeEnv(job)                -> the environment for that call
//   movedNote(...) / backNote(...) -> the prompt the copy is started with
//   backgrounded(output)          -> the new job id `claude --bg` printed, or null
//   settled(rec, transcript)      -> whether the copy has answered the note (idle after a reply, or waiting on you)
'use strict';
const fs = require('fs');
const os = require('os');
const path = require('path');
const { worktreeRepo } = require('./window');

const MARK = '[claude sessions panel] moved';
// Claude Code names a project folder after the path, cut at 200 characters plus a hash when longer.
const LONG = 200;
const projects = () => path.join(os.homedir(), '.claude', 'projects');
const folderName = f => f.replace(/\/$/, '').replace(/[^a-zA-Z0-9]/g, '-');

function projectDirs(folder) {
  const name = folderName(folder);
  if (name.length <= LONG) return [path.join(projects(), name)];
  try { return fs.readdirSync(projects()).filter(d => d.startsWith(name.slice(0, LONG))).map(d => path.join(projects(), d)); } catch { return []; }
}

function openFrom(folders, sessionId) {
  return folders.find(f => projectDirs(f).some(d => fs.existsSync(path.join(d, sessionId + '.jsonl')))) || null;
}

function transcriptIn(folder, sessionId) {
  return projectDirs(folder).map(d => path.join(d, sessionId + '.jsonl')).find(p => fs.existsSync(p)) || null;
}

function homeFolder(folders, cwd) {
  const fs_ = folders.map(f => f.replace(/\/$/, ''));
  const under = p => fs_.find(f => p === f || p.startsWith(f + '/'));
  return (cwd && (under(cwd) || (worktreeRepo(cwd) && under(worktreeRepo(cwd))))) || fs_[0];
}

// Whether a session working in `cwd` can be opened in this window under its own id. Claude Code's
// extension finds a conversation saved in a git worktree of a window folder's own repo by itself (its log
// says "Resolved session <id> by id under <worktree>"), which is what the 12-10 hand test opened. It
// doesn't look in a worktree of another repo nested inside a window folder, and ignores the link there
// too: on 12-11 such a session was stopped and a blank session opened in its place. Such a session is moved in as a copy (moveIn) instead.
function opensInPlace(folders, cwd) {
  const repo = cwd ? worktreeRepo(cwd) : null;
  if (!repo) return true;
  const strip = f => String(f).replace(/\/$/, '');
  return folders.some(f => strip(f) === strip(repo));
}

// Link the transcript into the project folder of the window folder the session belongs to, so Claude
// Code's VS Code panel finds it there. A link, not a copy: the resumed session writes through it to the
// one real file, so nothing reads a stale twin. The link, or null when it can't be made (that folder
// already holds a file of that name, or the filesystem refuses).
function place(folders, cwd, sessionId, transcript) {
  if (!transcript || !/^[0-9A-Za-z-]{1,64}$/.test(String(sessionId))) return null;
  const to = homeFolder(folders, cwd);
  if (!to) return null;
  const dir = projectDirs(to)[0] || path.join(projects(), folderName(to));
  const link = path.join(dir, sessionId + '.jsonl');
  try {
    fs.mkdirSync(dir, { recursive: true });
    if (fs.existsSync(link)) return null;
    try { fs.unlinkSync(link); } catch { /* no dangling link there */ }
    fs.symlinkSync(transcript, link);
    return fs.existsSync(link) ? link : null;
  } catch { return null; }
}

// Whether resuming this transcript puts the session back in `cwd`: its last worktree-state record names
// `cwd` as the worktree it is in (Claude Code re-enters it on resume; ExitWorktree writes one naming none).
function restoresCwd(transcript, cwd) {
  if (!transcript || !cwd) return false;
  let text;
  try { text = fs.readFileSync(transcript, 'utf8'); } catch { return false; }
  let last = null;
  for (const m of text.matchAll(/^.*"type":\s*"worktree-state".*$/gm)) last = m[0];
  if (!last) return false;
  try {
    const w = JSON.parse(last).worktreeSession;
    return !!(w && w.worktreePath && w.worktreePath.replace(/\/$/, '') === String(cwd).replace(/\/$/, ''));
  } catch { return false; }
}

// The daemon's record of a job: `respawnFlags` (its name, model), `providerEnv`.
function jobState(sessionId) {
  let dirs = [];
  try { dirs = fs.readdirSync(os.homedir()).filter(d => d.startsWith('.claude')); } catch { /* none */ }
  for (const d of dirs) {
    try {
      const s = JSON.parse(fs.readFileSync(path.join(os.homedir(), d, 'jobs', sessionId.slice(0, 8), 'state.json'), 'utf8'));
      if (s && s.sessionId === sessionId) return s;
    } catch { /* not this config */ }
  }
  return {};
}

// The config folder a background job runs in when it isn't ~/.claude (a crew session on another login,
// started with CLAUDE_CONFIG_DIR), else null: the ~/.claude* folder whose jobs/ keeps its state.
function configOf(sessionId) {
  const home = os.homedir();
  let dirs = [];
  try { dirs = fs.readdirSync(home).filter(d => d.startsWith('.claude')); } catch { /* none */ }
  if (dirs.includes('.claude')) dirs = ['.claude', ...dirs.filter(d => d !== '.claude')];
  for (const d of dirs) {
    try {
      const s = JSON.parse(fs.readFileSync(path.join(home, d, 'jobs', String(sessionId).slice(0, 8), 'state.json'), 'utf8'));
      if (s && s.sessionId === sessionId) return d === '.claude' ? null : path.join(home, d);
    } catch { /* not this config */ }
  }
  return null;
}

// The flags it was started with, its name, and the permission mode its transcript last recorded.
function resumeArgs(sessionId, job, transcript, prompt) {
  const flags = (Array.isArray(job.respawnFlags) ? job.respawnFlags : []).map(String);
  if (!flags.includes('-n') && !flags.includes('--name') && typeof job.name === 'string' && job.name) flags.push('-n', job.name);
  if (!flags.includes('--permission-mode') && transcript) {
    let mode = null;
    try {
      for (const m of fs.readFileSync(transcript, 'utf8').matchAll(/"permissionMode":\s*"([^"]+)"/g)) mode = m[1];
    } catch { /* none recorded */ }
    if (mode) flags.push('--permission-mode', mode);
  }
  return ['--bg', '--resume', sessionId, ...flags, '--', prompt];
}

function resumeEnv(job) {
  const env = { ...process.env };
  for (const [k, v] of Object.entries(job.providerEnv || {})) if (typeof v === 'string' && !k.startsWith('CLAUDE_') && !(k in env)) env[k] = v;
  return env;
}

function movedNote({ name, from, to, watching, waiting }) {
  return [
    `${MARK} The Claude Sessions panel moved this session (${name}) so the user can open it in VS Code: it was working in ${from}, and Claude Code's VS Code panel can only open a session whose folder is the window's (${to}). You carry on as a resumed copy under a new session id, started from ${to}.`,
    `Your files are still in ${from}: keep working there (cd into it for every command).`,
    watching ? `Moving stopped the background command you were watching (${watching}). Don't start it again now; you'll be told to once the user opens you.` : '',
    waiting ? `You were waiting on the user (${waiting}). Don't ask now; you'll be told to ask again once the user opens you.` : '',
    'If you held a session-hive role, take it again under your new id.',
    'Now reply in two lines: greet the user again and say what you were doing or waiting on. Start nothing else; the user is opening you.',
  ].filter(Boolean).join('\n\n');
}

function backNote({ name, to }) {
  return `${MARK} back: The Claude Sessions panel tried to move this session (${name}) into ${to} so the user could open it in VS Code, and that failed, so it was resumed where it was, under a new session id. Nothing else changed: carry on with what you were doing.`;
}

function backgrounded(out) {
  const m = /backgrounded\s*·\s*([A-Za-z0-9-]+)/.exec(String(out || ''));
  return m ? m[1] : null;
}

// The copy has answered the note: its last turn after the note ended (idle, with a reply after it), or
// it is waiting on you. Read from the transcript's tail.
function settled(rec, transcript) {
  if (!rec || !transcript || (rec.status !== 'idle' && rec.status !== 'waiting')) return false;
  let text = '';
  try {
    const fd = fs.openSync(transcript, 'r');
    try {
      const size = fs.fstatSync(fd).size, n = Math.min(size, 256 * 1024);
      const buf = Buffer.alloc(n);
      fs.readSync(fd, buf, 0, n, size - n);
      text = buf.toString('utf8');
    } finally { fs.closeSync(fd); }
  } catch { return false; }
  const at = text.lastIndexOf(MARK);
  if (at < 0) return false;
  return rec.status === 'waiting' || /"type":\s*"assistant"/.test(text.slice(text.indexOf('\n', at)));
}

module.exports = { MARK, openFrom, transcriptIn, homeFolder, opensInPlace, place, restoresCwd, jobState, configOf, resumeArgs, resumeEnv, movedNote, backNote, backgrounded, settled };
