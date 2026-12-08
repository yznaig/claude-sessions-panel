// Which session carries on which: a session resumed after a restart (VS Code's resume, `claude --resume`,
// `claude --bg --resume`) starts under a new id, with the old conversation copied into its transcript
// under the same message uuids (their sessionId fields rewritten, so those are no link). The old id's
// row would otherwise stay on the panel as "not running" beside the live copy.
//
//   continues(next, prev) -> true when the live session `next` ({ sessionId, cwd, startedAt }) carries
//   on the stopped session `prev` ({ id, cwd })
//
// Two links, either one enough:
//  - uuid: both transcripts begin with the same message, and the old one's last message is in the new
//    one. The last message makes it one-way: the same first message is also true of a sibling fork,
//    and of an original you went back to after forking it, whose later turns the fork doesn't hold.
//  - derived-from: the new transcript's derived-from record names the old session as one it forked
//    (`via: 'fork'`) or as the session a launch started (`started`). Not a launch's `id`: that is the
//    session that launched it (the Desk that started a sub-session), not one it carries on. Not when the
//    old transcript was written after the new session started: you went back to the original.
//
// Cheap: each transcript's head (first message, derived-from) and tail (last message) is read once and
// kept by file size; a new transcript's message uuids are read only when its first message matches a
// stopped session's, and then only the bytes added since.
'use strict';
const fs = require('fs');

const HEAD_BYTES = 64 * 1024;
const TAIL_BYTES = 256 * 1024;
// The old transcript written this long after the new session started means it went on by itself.
const WENT_ON_MS = 60e3;
const UUID = /"uuid":"([0-9a-f-]{36})"/;

const heads = new Map(); // file -> { size, first, from: Set, done }
const tails = new Map(); // file -> { size, mtimeMs, last }
const scans = new Map(); // file -> { offset, rest, uuids: Set }, the most recently used last
// Held at most: heads and tails are a few strings each; a uuid set is a few thousand.
const HEADS_CAP = 5000, SCANS_CAP = 12;

const parse = line => { try { return JSON.parse(line); } catch { return null; } };
const isMessage = r => r && typeof r.uuid === 'string' && r.message != null;

function readAt(file, start, n) {
  let fd;
  try {
    fd = fs.openSync(file, 'r');
    const buf = Buffer.alloc(n);
    const got = fs.readSync(fd, buf, 0, n, start);
    return buf.slice(0, got).toString('utf8');
  } catch { return ''; } finally { if (fd !== undefined) fs.closeSync(fd); }
}
const sizeOf = file => { try { return fs.statSync(file); } catch { return null; } };

// The first message's uuid and the sessions a derived-from record names. Settled once the first
// message is written (the record comes before it); until then read again when the file grows.
function head(file) {
  const st = sizeOf(file);
  if (!st) return null;
  const hit = heads.get(file);
  if (hit && (hit.done || hit.size === st.size)) return hit;
  const text = readAt(file, 0, Math.min(st.size, HEAD_BYTES));
  const lines = text.split('\n');
  if (st.size > HEAD_BYTES) lines.pop(); // cut mid-line
  const h = { size: st.size, first: '', from: new Set(), done: st.size > HEAD_BYTES };
  for (const line of lines) {
    if (line.includes('"derived-from"')) {
      const r = parse(line);
      if (r && r.type === 'derived-from' && Array.isArray(r.sessions)) {
        for (const s of r.sessions) {
          if (!s) continue;
          if (s.via === 'fork' && typeof s.id === 'string') h.from.add(s.id);
          if (typeof s.started === 'string') h.from.add(s.started);
        }
      }
    }
    if (!line.includes('"uuid"')) continue;
    const r = parse(line);
    if (isMessage(r)) { h.first = r.uuid; h.done = true; break; }
  }
  if (heads.size >= HEADS_CAP) { heads.clear(); tails.clear(); }
  heads.set(file, h);
  return h;
}

// The last message's uuid, read from the end; kept until the file changes.
function tail(file) {
  const st = sizeOf(file);
  if (!st) return '';
  const hit = tails.get(file);
  if (hit && hit.size === st.size && hit.mtimeMs === st.mtimeMs) return hit.last;
  let last = '';
  for (let n = Math.min(st.size, TAIL_BYTES); !last; n = Math.min(st.size, n * 4)) {
    const lines = readAt(file, st.size - n, n).split('\n');
    if (n < st.size) lines.shift(); // cut mid-line
    for (let i = lines.length - 1; i >= 0 && !last; i--) {
      if (!lines[i].includes('"uuid"')) continue;
      const r = parse(lines[i]);
      if (isMessage(r)) last = r.uuid;
    }
    if (n >= st.size) break;
  }
  tails.set(file, { size: st.size, mtimeMs: st.mtimeMs, last });
  return last;
}

// Every message uuid in the file, read on from where the last look stopped.
function uuids(file) {
  const st = sizeOf(file);
  if (!st) return new Set();
  let s = scans.get(file);
  if (!s || st.size < s.offset) s = { offset: 0, rest: '', uuids: new Set() };
  scans.delete(file); scans.set(file, s);
  if (scans.size > SCANS_CAP) scans.delete(scans.keys().next().value);
  while (s.offset < st.size) {
    const n = Math.min(st.size - s.offset, 4 * 1024 * 1024);
    const text = s.rest + readAt(file, s.offset, n);
    s.offset += n;
    const lines = text.split('\n');
    s.rest = lines.pop();
    for (const line of lines) {
      const m = UUID.exec(line);
      if (!m) continue;
      const r = parse(line);
      if (isMessage(r)) s.uuids.add(r.uuid);
    }
  }
  return s.uuids;
}

function makeLineage(transcriptFor) {
  return {
    continues(next, prev) {
      if (!next || !prev || next.sessionId === prev.id) return false;
      const nf = transcriptFor({ sessionId: next.sessionId, cwd: next.cwd });
      const pf = nf && transcriptFor({ sessionId: prev.id, cwd: prev.cwd });
      if (!nf || !pf) return false;
      const nh = head(nf), ph = head(pf);
      if (!nh || !ph) return false;
      if (nh.from.has(prev.id)) {
        const st = sizeOf(pf);
        if (!next.startedAt || !st || st.mtimeMs <= next.startedAt + WENT_ON_MS) return true;
      }
      if (!ph.first || ph.first !== nh.first) return false;
      const last = tail(pf);
      return !!last && uuids(nf).has(last);
    },
  };
}

module.exports = { makeLineage };
