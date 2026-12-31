// The conversation away mode wants back on screen after it closed VS Code and started it again
// (command-hq scripts/awaymode/apps.py writes ~/.claude/sessions-panel/reopen.json: sessionId, cwd, at).
// The chat sidebar forgets its conversation after ten minutes, and only code inside VS Code can open one there.
'use strict';
const fs = require('fs');
const path = require('path');

const FRESH_MS = 5 * 60e3; // older than this, it was for a start that already happened or never did

function file(home) { return path.join(home, '.claude', 'sessions-panel', 'reopen.json'); }

// The session this window should open now, or null. `owns(cwd)`: whether that folder is this window's.
function asked(home, owns, now) {
  let req;
  try { req = JSON.parse(fs.readFileSync(file(home), 'utf8')); } catch { return null; }
  if (!req || !/^[\w-]+$/.test(req.sessionId || '') || !(now - req.at < FRESH_MS) || !owns(req.cwd)) return null;
  return req.sessionId;
}

function done(home) {
  try { fs.unlinkSync(file(home)); } catch { /* another window took it */ }
}

module.exports = { asked, done, file, FRESH_MS };
