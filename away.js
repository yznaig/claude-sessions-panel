// The moon: whether you are away (a long stretch, or overnight), kept in one file every session on
// the machine can read without the panel open:
//
//   ~/.claude/sessions-panel/away.json
//   { "away": true, "since": 1793000000000, "sinceIso": "2026-10-26T23:40:00.000Z",
//     "changedAt": 1793000000000, "how": "moon" }
//
// The file can also name a `command`, written there by an away mode of your own (a list: program, then arguments).
// Then the moon is that command's button: a press runs it with `on` or `back`, a click on a session with
// `here --how click`, and the panel no longer writes the file. The command does, and decides what a click means.
//
// `since` is when it went on (null when off). `how` says what last changed it: "moon" (the button)
// or "clicked a session" (you came back and opened one, which turns it off). No file means not away.
'use strict';
const fs = require('fs');
const path = require('path');
const { execFile } = require('child_process');
const os = require('os');

function awayFile() { return path.join(os.homedir(), '.claude', 'sessions-panel', 'away.json'); }

function readAway() {
  try {
    const a = JSON.parse(fs.readFileSync(awayFile(), 'utf8'));
    return { away: !!a.away, since: a.away ? a.since || null : null, ...(isCommand(a.command) ? { onlyMoon: true } : {}) };
  } catch { return { away: false, since: null }; }
}

function writeAway(away, how) {
  const now = Date.now();
  const body = { away, since: away ? now : null, sinceIso: away ? new Date(now).toISOString() : null, changedAt: now, how };
  const file = awayFile();
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file + '.tmp', JSON.stringify(body, null, 1) + '\n');
  fs.renameSync(file + '.tmp', file);
}

const isCommand = c => Array.isArray(c) && !!c.length && c.every(x => typeof x === 'string' && x) && path.isAbsolute(c[0]);

// The away mode command, or null: the panel then keeps the file itself.
function awayCommand() {
  try {
    const c = JSON.parse(fs.readFileSync(awayFile(), 'utf8')).command;
    return isCommand(c) ? c : null;
  } catch { return null; }
}

// Resolves when the command has answered; rejects with its own words when it failed.
function runAway(command, args) {
  return new Promise((resolve, reject) => execFile(command[0], [...command.slice(1), ...args], { timeout: 20000 },
    (e, out, err) => (e ? reject(new Error(String(err || e.message).trim().slice(0, 200))) : resolve())));
}

module.exports = { awayFile, readAway, writeAway, awayCommand, runAway };
