// The session-hive mod's log (~/.claude/session-hive/log.ndjson), as the panel needs it:
// - whom a session reported to since a given time, counting only the Desk (by name, or the session
//   holding the desk role) and the session that started it (children.json). A ready session that
//   reported there is answered there, so the panel shows it apart from replies waiting for you.
// - the role a session took (area and role, like runner/builder), for its automatic dot color, and
//   the area it works in (its own role, or the one of the session that started it), for area folders.
// - a session's ready-to-close mark: its latest `done`, `paused` or `cleared` record. A sub-session's
//   final debrief (refused while a background task it started is open) or `hive.py done` writes `done`;
//   the paused form writes `paused`; new work writes `cleared`.
// The log is read once, then only what was added.
//
//   const hive = new HiveLog(hiveDir)
//   hive.reportedTo(sessionId, sinceMs) -> the Desk or parent it reported to at or after sinceMs, or null
//   hive.keepsRow(sessionId) -> true for a sit-down sub-session that has not sent its final debrief
//   hive.isSitDown(sessionId) -> true for a sit-down sub-session, debriefed or not
//   hive.isDesk(sessionId) -> true when the role it last took is a desk
//   hive.roleOf(sessionId) -> { area, role } it last took, or null
//   hive.holdsLead(sessionId) -> true while it is the newest to take a lead role (LEAD_ROLES) in some area
//   hive.areaOf(sessionId, name) -> { workspace, area } the session works in, or null: the area of the role
//     it last took, else the area its sub-session record routes to, else its starter's, up the chain
//   hive.areas() -> every area some session took a role in: { workspace, area, first, last, holders }, newest first
//   hive.markOf(sessionId) -> { kind: 'done' | 'paused', what, at, handoff? } while one holds, or null; a crew
//     hand-off's done mark (`handoff`, e1208-24) holds whatever that session writes after it
//   hive.closedAt(sessionId) -> when (ms) `hive.py close` last closed it, or 0
//   hive.closedBy(sessionId) -> the name of the session whose `hive.py close` last closed it, or ''
//   hive.closedNameAt(name) -> when (ms) `hive.py close` last closed a session by that name, or 0
//   hive.handedOff(sessionId, names, prefixOf) -> true once it handed its work to a crew successor: its hand-off
//     mark, or a successor's record (children.json) naming it, by id or one of its names; a record counts when it is
//     a `--successor` or the child's crew name opens as the session's does (prefixOf(name) -> its crew start or '')
'use strict';
const fs = require('fs');
const path = require('path');

const KEEP = 20; // messages remembered per session: only the latest turn's matter
const MARKS = new Set(['done', 'paused', 'cleared']);
const MARK_HINT = /"dir": ?"(?:done|paused|cleared|closed)"/;
const CHAIN = 6; // starters followed up from a sub-session with no role of its own
// Roles other sessions report to while you are away: their holder is never auto-closed, since a stopped VS Code
// session takes no message until you click it (the hive wakes only Claude Code's retired background jobs).
const LEAD_ROLES = new Set(['desk', 'kit-lead', 'operator']);
// One key per area: the same name in two workspaces is two areas; the case of the name doesn't count.
const areaKey = (workspace, area) => (workspace || '') + '\0' + String(area || '').toLowerCase();

class HiveLog {
  constructor(dir) {
    this.dir = dir;
    this.reset();
    this.parents = new Map(); // sub-session name -> the session that started it
    this.routes = new Map();  // sub-session name -> the area its debrief goes to: { workspace, area }
    this.sitDowns = [];       // sit-down sub-sessions: { sessionId, bgId }
    this.successors = []; // successor records (children.json): { of, ofId, child, successor }
    this.kidsStamp = null;
  }
  reset() {
    this.offset = 0;
    this.tail = '';
    this.sent = new Map();  // session id -> [{ at, to, from }], oldest first
    this.desks = new Map(); // workspace + area -> who holds the desk role there
    this.roles = new Map(); // session id -> { workspace, area, role } it last took
    this.named = new Map(); // session name -> { workspace, area } of the role it last took
    this.areaList = new Map(); // areaKey -> { workspace, area, first, last, holders: Map role -> name }
    this.marks = new Map(); // session id -> its latest done, paused or cleared record
    this.handoffs = new Map(); // session id -> its latest crew hand-off mark (sticky, e1208-24)
    this.closed = new Map(); // session id -> when (ms) `hive.py close` last closed it
    this.closers = new Map(); // session id -> name of the session that last closed it
    this.closedNames = new Map(); // session name -> when (ms) `hive.py close` last closed a session by that name
    this.leads = new Map(); // areaKey + role -> session id of the newest to take that lead role
  }

  refresh() {
    const file = path.join(this.dir, 'log.ndjson');
    let size = 0;
    try { size = fs.statSync(file).size; } catch { /* no hive yet */ }
    if (size < this.offset) this.reset(); // rewritten
    if (size > this.offset) {
      let fd;
      try {
        fd = fs.openSync(file, 'r');
        const buf = Buffer.alloc(size - this.offset);
        fs.readSync(fd, buf, 0, buf.length, this.offset);
        const text = this.tail + buf.toString('utf8');
        const cut = text.lastIndexOf('\n');
        if (cut >= 0) for (const line of text.slice(0, cut).split('\n')) this.take(line);
        this.tail = cut < 0 ? text : text.slice(cut + 1); // a line still being written
        this.offset = size;
      } catch { /* try again next look */ } finally { if (fd !== undefined) fs.closeSync(fd); }
    }
    const kids = path.join(this.dir, 'children.json');
    let stamp = null;
    try { const st = fs.statSync(kids); stamp = st.mtimeMs + ':' + st.size; } catch { /* none */ }
    if (stamp !== this.kidsStamp) {
      this.kidsStamp = stamp;
      this.parents = new Map();
      this.routes = new Map();
      this.sitDowns = [];
      this.successors = [];
      try {
        for (const k of JSON.parse(fs.readFileSync(kids, 'utf8'))) {
          if (!k || !k.name || !k.parent) continue;
          this.parents.set(k.name, k.parent);
          if (k.route && k.route.area) this.routes.set(k.name, { workspace: String(k.route.workspace || ''), area: String(k.route.area) });
          if (k.kind === 'sit-down') this.sitDowns.push({ sessionId: k.sessionId || '', bgId: k.bgId || '' });
          if (k.state && k.successorOf) this.successors.push({ of: String(k.successorOf), ofId: String(k.successorOfId || ''), child: String(k.name), successor: !!k.successor });
        }
      } catch { /* none */ }
    }
  }

  take(line) {
    if (line.indexOf('"out"') < 0 && line.indexOf('"role"') < 0 && !MARK_HINT.test(line)) return;
    let r;
    try { r = JSON.parse(line); } catch { return; }
    if (r.dir === 'out' && r.fromId && r.to) {
      const list = this.sent.get(r.fromId) || [];
      list.push({ at: (r.at || 0) * 1000, to: String(r.to), from: String(r.from || '') });
      if (list.length > KEEP) list.shift();
      this.sent.set(r.fromId, list);
    } else if (MARKS.has(r.dir) && r.fromId) {
      const at = (r.at || 0) * 1000;
      const was = this.marks.get(r.fromId);
      if (!was || at >= was.at) this.marks.set(r.fromId, { kind: r.dir, what: String(r.what || ''), at });
      const handed = this.handoffs.get(r.fromId);
      if (r.dir === 'done' && r.handoff && (!handed || at >= handed.at)) this.handoffs.set(r.fromId, { kind: 'done', what: '', at, handoff: true });
    } else if (r.dir === 'closed' && r.toId) {
      const at = (r.at || 0) * 1000;
      if (at >= (this.closed.get(r.toId) || 0)) { this.closed.set(r.toId, at); this.closers.set(r.toId, String(r.from || '')); }
      if (r.to && at >= (this.closedNames.get(String(r.to)) || 0)) this.closedNames.set(String(r.to), at);
    } else if (r.dir === 'role' && r.from) {
      const ws = String(r.workspace || ''), area = String(r.area || ''), role = String(r.role || '');
      if (r.fromId) this.roles.set(r.fromId, { workspace: ws, area, role });
      if (r.fromId && LEAD_ROLES.has(role)) this.leads.set(areaKey(ws, area) + '\0' + role, String(r.fromId));
      if (area) {
        const at = (r.at || 0) * 1000;
        this.named.set(String(r.from), { workspace: ws, area });
        const k = areaKey(ws, area);
        const a = this.areaList.get(k) || { workspace: ws, area, first: at, last: at, holders: new Map() };
        a.last = Math.max(a.last, at);
        a.holders.set(role, String(r.from));
        this.areaList.set(k, a);
      }
      const key = (r.workspace || '') + '\0' + (r.area || '');
      if (r.role === 'desk') this.desks.set(key, String(r.from));
      else if (this.desks.get(key) === r.from) this.desks.delete(key);
    }
  }

  reportedTo(sessionId, since) {
    if (!since) return null; // no turn start known: can't tell which reports are this turn's
    this.refresh();
    const list = this.sent.get(sessionId);
    if (!list) return null;
    const desks = new Set(this.desks.values());
    for (let i = list.length - 1; i >= 0 && list[i].at >= since; i--) {
      const m = list[i];
      if (/^desk$/i.test(m.to) || desks.has(m.to) || this.parents.get(m.from) === m.to) return m.to;
    }
    return null;
  }

  markOf(sessionId) {
    this.refresh();
    const m = this.handoffs.get(sessionId) || this.marks.get(sessionId);
    return m && m.kind !== 'cleared' ? m : null;
  }

  closedAt(sessionId) {
    this.refresh();
    return this.closed.get(sessionId) || 0;
  }

  closedBy(sessionId) {
    this.refresh();
    return this.closers.get(sessionId) || '';
  }

  closedNameAt(name) {
    this.refresh();
    return this.closedNames.get(String(name)) || 0;
  }

  handedOff(sessionId, names = [], prefixOf = () => '') {
    this.refresh();
    if (this.handoffs.has(sessionId)) return true;
    return this.successors.some(k => (k.ofId === sessionId || names.some(n => n && String(n) === k.of))
      && !!prefixOf(k.of) && (k.successor || prefixOf(k.child) === prefixOf(k.of)));
  }

  // A sit-down sub-session waits for the user, so quiet is not finished: its row stays until its final debrief.
  keepsRow(sessionId) {
    this.refresh();
    const m = this.marks.get(sessionId);
    if (m && m.kind === 'done') return false;
    return this.sitDowns.some(k => (k.sessionId && k.sessionId === sessionId) || (k.bgId && sessionId.startsWith(k.bgId)));
  }

  isSitDown(sessionId) {
    this.refresh();
    return this.sitDowns.some(k => (k.sessionId && k.sessionId === sessionId) || (k.bgId && sessionId.startsWith(k.bgId)));
  }

  isDesk(sessionId) {
    this.refresh();
    const r = this.roles.get(sessionId);
    return !!r && r.role === 'desk';
  }

  holdsLead(sessionId) {
    this.refresh();
    for (const id of this.leads.values()) if (id === sessionId) return true;
    return false;
  }

  roleOf(sessionId) {
    this.refresh();
    const r = this.roles.get(sessionId);
    return r ? { area: r.area, role: r.role } : null;
  }

  areaOf(sessionId, name) {
    this.refresh();
    const own = this.roles.get(sessionId);
    if (own && own.area) return { workspace: own.workspace, area: own.area };
    if (!name) return null;
    if (this.named.has(name)) return this.named.get(name);
    if (this.routes.has(name)) return this.routes.get(name);
    let n = name;
    for (let i = 0; i < CHAIN; i++) {
      n = this.parents.get(n);
      if (!n) return null;
      if (this.named.has(n)) return this.named.get(n);
    }
    return null;
  }

  areas() {
    this.refresh();
    return [...this.areaList.values()].sort((a, b) => b.last - a.last)
      .map(a => ({ workspace: a.workspace, area: a.area, first: a.first, last: a.last, holders: [...a.holders].map(([role, from]) => ({ role, from })) }));
  }
}

module.exports = { HiveLog, areaKey };
