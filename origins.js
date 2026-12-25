// Who started each session, for the search: the answers of the companion mod's origin.py, which decides (no rule of it
// is repeated here). It keeps them in ~/.claude/session-hive/origins.json with the path of the script that wrote them.
//
//   const origins = new Origins({ home, run, now })
//   origins.refresh()      asks origin.py to bring the file up to date (at most every FRESH_MS): a promise, or null
//   origins.get(id)        -> { mine, label, … } or null when nothing is known (no mod, a session it hasn't seen)
//   origins.known          whether there is any answer at all (false without the mod)
//   origins.moved(file)    -> whether a transcript sits where history.py put it, out of Claude Code's own list
//   origins.movedFile(id)  -> that transcript, or null
//   await origins.back(id) -> '' once the session is back where Claude Code can open it, else why not
//
// Without the mod every get() is null and the search ranks by words alone. No VS Code here.
'use strict';
const fs = require('fs');
const path = require('path');
const { execFile } = require('child_process');

const FRESH_MS = 20e3;
const REFRESH_LIMIT_MS = 30e3;   // the first run reads every transcript once (about 10 s for 4,500)
const BACK_LIMIT_MS = 60e3;

const python = (args, timeout) => new Promise(resolve => {
  execFile('python3', ['-I', ...args], { timeout, maxBuffer: 4 << 20 }, (err, out, errOut) => resolve({ err, out: String(out || ''), errOut: String(errOut || '') }));
});

class Origins {
  constructor({ home, run = python, now = Date.now }) {
    this.file = path.join(home, '.claude', 'session-hive', 'origins.json');
    this.movedRoot = path.join(home, '.claude-moved', 'projects') + path.sep;
    this.run = run;
    this.now = now;
    this.mtimeMs = 0;
    this.sessions = {};
    this.script = '';
    this.at = 0;
    this.running = null;
  }

  read() {
    try {
      const { mtimeMs } = fs.statSync(this.file);
      if (mtimeMs === this.mtimeMs) return;
      const body = JSON.parse(fs.readFileSync(this.file, 'utf8'));
      this.sessions = body.sessions || {};
      this.script = typeof body.script === 'string' && fs.existsSync(body.script) ? body.script : '';
      this.mtimeMs = mtimeMs;
    } catch { /* none, or half-written: what was read before stands */ }
  }

  // The run under way, or null when there is nothing to wait for.
  refresh() {
    this.read();
    if (this.running) return this.running;
    if (!this.script || this.now() - this.at < FRESH_MS) return null;
    this.at = this.now();
    this.running = this.run([this.script, 'refresh'], REFRESH_LIMIT_MS).then(() => { this.running = null; this.read(); });
    return this.running;
  }

  get known() { return Object.keys(this.sessions).length > 0; }

  get(id) { return Object.prototype.hasOwnProperty.call(this.sessions, id) ? this.sessions[id] : null; }

  moved(file) { return !!file && String(file).startsWith(this.movedRoot); }

  // Where a moved session's transcript is, or null when it isn't one.
  movedFile(id) {
    if (!/^[0-9A-Za-z-]{8,64}$/.test(String(id))) return null;
    let dirs = [];
    try { dirs = fs.readdirSync(this.movedRoot); } catch { return null; }
    return dirs.map(d => path.join(this.movedRoot, d, `${id}.jsonl`)).find(f => fs.existsSync(f)) || null;
  }

  async back(id) {
    this.read();
    if (!this.script) return 'the session-trail mod that moved it is not here to put it back';
    const { err, out, errOut } = await this.run([path.join(path.dirname(this.script), 'history.py'), 'back', '--to-open', id], BACK_LIMIT_MS);
    if (!err) return '';
    const failed = out.split('\n').find(l => l.startsWith('FAILED '));
    return failed ? failed.slice(7) : (errOut.trim().split('\n').pop() || err.message);
  }
}

module.exports = { Origins };
