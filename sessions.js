// The session list: which Claude sessions the panel lists, and how each one stands (running,
// ready, needs you, closed, removed, filed in a folder, asleep, not running since a restart).
//
//   const list = new SessionList({ store, transcripts, procs, hive, autoColors, scope, now, removedClearMs, autoCloseMs, live, ended }, carried)
//   list.observe(registry, trail) -> sounds to play ('ready' | 'waiting'), for this window's sessions only;
//   also stops sessions quiet for autoCloseMs
//   list.act({ type, id, folder, name, to, stop, areas })   ack | mark | keep | dismiss | restore | move | addFolder | renameFolder | deleteFolder | setAreas
//   list.knownAreas() -> the hive's areas, newest first, each with the folder it files into ('' = none)
//   list.areasOf(folder) -> the hive areas a folder files ([{ workspace, area }])
//   list.newAreaOffer() -> a hive area first taken since the panel started offering, with no folder and
//     not offered before (marked offered as it is returned), or null
//   list.stopRisk(id) -> 'working' | 'waiting' | null: what removing it with stop would cut off
//   list.rows(showAll) -> the rows to show, in order
//   list.handOver() -> what a Reload Panel passes to the next copy as `carried`
//
// A session resumed under a new id (after a restart) carries on the old one: `lineage` (lineage.js)
// says which, and the old id's row gives way to the live one, which takes its marks (carryOn).
//
// It touches no VS Code and no files itself. `store` is VS Code's globalState (get/update, shared by
// every window); `transcripts` reads Claude Code's transcripts (transcript.js); `procs` checks and
// stops session processes (procs.js); `hive` reads the session-hive log: whom a session reported to, the role it took (hivelog.js, optional);
// `autoColors` gives the rules for automatic dot colors (autocolor.js; undefined = the built-in ones); `noRemovedList` the
// name starts of sessions that leave no row in Removed when you remove them (undefined = the built-in ones); `scope` says which sessions are this window's (window.js); `now`
// is the clock. Each saved concern has one owner below: Removed, Saved (the list that survives a
// restart), Folders, Asleep (sessions the panel stopped), Kept (never auto-close), and the
// auto-closed record.
//
// Stopping only ends a session's process, never its place: the panel controls what is listed,
// stopping controls what is running. An asleep session wakes when clicked (Claude Code resumes it).
'use strict';
const path = require('path');
const { autoColor } = require('./autocolor');
const { areaKey } = require('./hivelog');
const { headlessDir } = require('./headless');

const KEYS = {
  removed: 'claudeSessions.dismissed',
  autoClosed: 'claudeSessions.autoClosed',
  saved: 'claudeSessions.open',
  folders: 'claudeSessions.folders',
  asleep: 'claudeSessions.asleep',
  kept: 'claudeSessions.keepRunning',
  parked: 'claudeSessions.parked',
  colors: 'claudeSessions.colors',
  notes: 'claudeSessions.notes',
  carriedOn: 'claudeSessions.carriedOn',
  readySound: 'claudeSessions.readySound',
};
// A session of this window's folder that stops while VS Code keeps running was ended on purpose and
// leaves the saved list after this long; when VS Code itself closes, the panel is gone well before.
const ENDED_GRACE_MS = 30e3;
// Without the session-trail mod nothing says when you left a closed session: move it after this.
const NO_TRAIL_CLOSE_MS = 2 * 60e3;
// A stopped session with no transcript (a scripted run, a filter agent) can't be opened again: it
// leaves the saved list once it is this old, so the list doesn't grow with every scripted run (e1121-59).
const GHOST_MS = 24 * 3600e3;
// The one-time rebuild after upgrading to 0.6.0 takes stopped sessions active within this window.
const UPGRADE_WINDOW_MS = 12 * 3600e3;
// A filed session's saved copy is rewritten when its title or folder changes, or it is this stale.
const FILED_COPY_STALE_MS = 10 * 60e3;
// A stopped session's process normally goes within seconds; one still there after this is taken as
// not stopped, and left alone for STUCK_RETRY_MS before it is tried again.
const STOP_GRACE_MS = 60e3;
// A Codex session put to sleep is freed by its server a minute after VS Code lets go (codex.js); one still held
// after this is taken as not put to sleep.
const CODEX_SLEEP_MS = 3 * 60e3;
const STUCK_RETRY_MS = 3600e3;
// A session the hive closed counts as closed while its transcript was written no later than this after the close
// (a stop can flush the last lines); a later write means it was opened again.
const CLOSED_MOVED_ON_MS = 60e3;
// An asleep record no list holds is let go after this: another window may not have seen the list yet.
const UNHELD_ASLEEP_MS = 24 * 3600e3;
// A window puts back an asleep record of its own that went missing within this long of writing it. VS Code passes
// a window's globalState writes to the others late (up to a minute), so another window's write of the whole list,
// made before this one's, can land after it and drop it; with no record, the stopped session read as ended on
// purpose and left the panel 30 s later (12-13: sleeps made in two windows within a minute were lost).
const OWN_ASLEEP_MS = 10 * 60e3;
// Only sessions of Claude Code's VS Code extension are stopped: they wake by a click. A terminal
// session would not come back where it was.
const STOPPABLE_ENTRYPOINT = 'claude-vscode';

const byId = (a, b) => (a.id < b.id ? -1 : 1);

// ---- Removed: sessions you took off the list, and when -------------------------------------
// It does not outlive VS Code: on a restart only removals of sessions still running are kept.
// Saved as [id, removedAt]; versions before 0.7.0 saved bare ids, counted as removed now.
// Same list as the claudeSessions.noRemovedList default.
const NO_REMOVED_LIST = ['runner-builder-', 'runner-triage-', 'kit-lead-'];
// The crew start a name matches ('' = none), and the name the crew fold shows for it: a builder by
// what follows its start (hv1207), triage as triage-1205d, a kit lead (or any other start) whole.
function crewStart(starts, names) {
  for (const n of names) {
    const low = String(n || '').toLowerCase();
    const s = low && starts.find(x => low.startsWith(x));
    if (s) return s;
  }
  return '';
}
function crewShort(name, start) {
  const n = String(name || '');
  if (!start || !n.toLowerCase().startsWith(start) || n.length === start.length) return n;
  if (start === 'runner-builder-') return n.slice(start.length);
  if (start === 'runner-triage-') return 'triage-' + n.slice(start.length);
  return n;
}

class Removed {
  constructor(store, { liveIds, carried, now }) {
    this.store = store;
    const saved = store.get(KEYS.removed, []);
    this.at = new Map();
    for (const x of saved) {
      const [id, at] = Array.isArray(x) ? x : [x, now];
      if (carried || liveIds.has(id)) this.at.set(id, at || now);
    }
    if (this.at.size !== saved.length || saved.some(x => !Array.isArray(x))) this.save();
  }
  has(id) { return this.at.has(id); }
  add(id, now) { this.at.set(id, now); this.save(); }
  delete(id) { if (!this.at.delete(id)) return false; this.save(); return true; }
  // Gone from the Removed list; still hidden until new activity brings it back.
  expired(id, now, clearMs) { return now - (this.at.get(id) || now) > clearMs; }
  save() { void this.store.update(KEYS.removed, [...this.at]); }
}

// ---- Saved: the list that comes back after a restart, as "not running" rows -----------------
// `known` is every session's last-seen copy; `listed` is what the saved list holds. A stopped session
// of this window stays listed until removed, closed, or ended while VS Code ran; another window's
// stopped sessions follow that window's saved copy.
class Saved {
  constructor(store, scope, carried, upgrade, isAsleep) {
    this.store = store;
    this.scope = scope;
    this.isAsleep = isAsleep;
    this.known = new Map(carried ? carried.known : []);   // id -> { id, cwd, name, since, startedAt }
    this.ranHere = new Set(carried ? carried.liveThisRun : []); // seen running since VS Code started
    this.goneAt = new Map(carried ? carried.goneAt : []);  // id -> when this window's session was first seen stopped
    this.listed = new Map();
    let saved = store.get(KEYS.saved);
    if (!Array.isArray(saved)) saved = upgrade();
    for (const e of saved) if (e && e.id) { this.known.set(e.id, e); this.listed.set(e.id, e); }
  }
  entry(id) { return this.known.get(id); }
  // Stopped while this window kept running: ended on purpose, so not shown as "not running".
  // Not when the panel put it to sleep, Claude Code retired a background session after an hour at its
  // prompt (waiting on you, or idle), or the hive closed it (e1213-110): those keep their place.
  endedHere(id, cwd, liveIds) { return this.ranHere.has(id) && !liveIds.has(id) && this.scope.owns(cwd) && !this.isAsleep(id, cwd); }

  // Rebuild after a look at the registry. `live`: [{ entry, keep }] for each running session.
  // The panel's own headless runs (headless.js) are never rows, so they are never saved: up to 0.55.0
  // they were, and made up 1,682 of the 2,047 entries (12-17), rewritten in full on every save.
  rebuild({ live, liveIds, isRemoved, isClosed, isGhost = () => false, now }) {
    const headless = headlessDir();
    const stored = new Map((this.store.get(KEYS.saved) || []).filter(e => e && e.id).map(e => [e.id, e]));
    const next = new Map();
    for (const { entry, keep } of live) {
      this.known.set(entry.id, entry);
      this.ranHere.add(entry.id);
      this.goneAt.delete(entry.id);
      if (keep && entry.cwd !== headless) next.set(entry.id, entry);
    }
    const carry = (id, e) => {
      if (liveIds.has(id) || isRemoved(id) || e.cwd === headless) return;
      if (this.endedHere(id, e.cwd, liveIds)) {
        if (!this.goneAt.has(id)) this.goneAt.set(id, now);
        if (now - this.goneAt.get(id) > ENDED_GRACE_MS) return;
      }
      if (isClosed(id, e.cwd) || isGhost(id, e)) return;
      if (!this.ranHere.has(id)) this.known.set(id, e);
      next.set(id, e);
    };
    for (const [id, e] of this.listed) if (this.scope.owns(e.cwd)) carry(id, e);
    for (const [id, e] of stored) if (!this.scope.owns(e.cwd)) carry(id, e);
    this.listed = next;
    const text = m => JSON.stringify([...m.values()].sort(byId));
    if (text(next) !== text(stored)) this.save();
  }
  // Put a stopped session (back) on the saved list.
  list(id, liveIds) {
    const e = this.known.get(id);
    if (e && !liveIds.has(id)) { this.listed.set(id, e); this.save(); }
  }
  // A stopped session coming out of a folder: listed even if it ended while VS Code ran, which
  // would otherwise drop it.
  adopt(id, entry) {
    const e = this.known.get(id) || entry;
    this.known.set(id, e);
    this.ranHere.delete(id);
    this.goneAt.delete(id);
    this.listed.set(id, e);
    this.save();
  }
  drop(id) { if (this.listed.delete(id)) this.save(); }
  save() { void this.store.update(KEYS.saved, [...this.listed.values()].sort(byId)); }
  handOver() { return { known: [...this.known], liveThisRun: [...this.ranHere], goneAt: [...this.goneAt] }; }
}

// ---- Folders: your folders and the sessions filed in them ------------------------------------
// Shared by every window, so read fresh before each use. Each filed session keeps a copy of its row,
// so it shows even when no window lists it.
// A folder may file hive areas (e1205-14): a session working in one of them (hivelog.areaOf) files
// itself there from Main, unless you moved it yourself (`moved`: then it stays where you put it).
// `offered`: areas the new-area offer has asked about; `offerSince`: areas first taken before it are
// never offered (set on the first look, so installing doesn't ask about every area there is).
const MOVED_CAP = 2000, OFFERED_CAP = 500;
class Folders {
  constructor(store) { this.store = store; this.load(); }
  load() {
    const f = this.store.get(KEYS.folders) || {};
    this.names = (Array.isArray(f.names) ? f.names : []).filter(n => typeof n === 'string' && n);
    const filed = (Array.isArray(f.filed) ? f.filed : []).filter(x => Array.isArray(x) && x[1] && x[1].entry && this.names.includes(x[1].folder));
    this.filed = new Map(filed); // id -> { folder, entry }
    this.areas = new Map(); // folder -> [{ workspace, area }]
    for (const [name, list] of Object.entries(f.areas && typeof f.areas === 'object' ? f.areas : {})) {
      if (this.names.includes(name) && Array.isArray(list)) this.areas.set(name, list.filter(a => a && a.area));
    }
    this.moved = new Set(Array.isArray(f.moved) ? f.moved : []);
    this.offered = new Set(Array.isArray(f.offered) ? f.offered : []);
    this.offerSince = typeof f.offerSince === 'number' ? f.offerSince : null;
  }
  save() {
    void this.store.update(KEYS.folders, {
      names: this.names, filed: [...this.filed], areas: Object.fromEntries(this.areas),
      moved: [...this.moved].slice(-MOVED_CAP), offered: [...this.offered].slice(-OFFERED_CAP), offerSince: this.offerSince,
    });
  }
  // The folder that files this area, or ''.
  folderFor(a) {
    if (!a || !a.area) return '';
    const k = areaKey(a.workspace, a.area);
    for (const [name, list] of this.areas) if (list.some(x => areaKey(x.workspace, x.area) === k)) return name;
    return '';
  }
  // An area files into one folder: giving it to this one takes it from any other.
  setAreas(name, list) {
    this.load();
    if (!this.names.includes(name)) return;
    const mine = (Array.isArray(list) ? list : []).filter(a => a && a.area).map(a => ({ workspace: String(a.workspace || ''), area: String(a.area) }));
    const keys = new Set(mine.map(a => areaKey(a.workspace, a.area)));
    for (const [n, l] of [...this.areas]) {
      const rest = l.filter(a => !keys.has(areaKey(a.workspace, a.area)));
      if (rest.length) this.areas.set(n, rest); else this.areas.delete(n);
    }
    if (mine.length) this.areas.set(name, mine); else this.areas.delete(name);
    for (const k of keys) this.offered.add(k);
    this.save();
  }
  markMoved(id) { this.load(); this.moved.delete(id); this.moved.add(id); this.save(); }
  of(id) { const f = this.filed.get(id); return f ? f.folder : ''; }
  count(name) { this.load(); return [...this.filed.values()].filter(f => f.folder === name).length; }
  add(name) { this.load(); if (this.names.includes(name)) return; this.names.push(name); this.save(); }
  rename(from, to) {
    this.load();
    const i = this.names.indexOf(from);
    if (i < 0 || this.names.includes(to)) return;
    this.names[i] = to;
    for (const f of this.filed.values()) if (f.folder === from) f.folder = to;
    if (this.areas.has(from)) { this.areas.set(to, this.areas.get(from)); this.areas.delete(from); }
    this.save();
  }
  // Returns the sessions it held, as [id, entry].
  remove(name) {
    this.load();
    this.names = this.names.filter(n => n !== name);
    this.areas.delete(name);
    const out = [];
    for (const [id, f] of [...this.filed]) if (f.folder === name) { this.filed.delete(id); out.push([id, f.entry]); }
    this.save();
    return out;
  }
  file(id, folder, entry) {
    this.load();
    if (!entry || !this.names.includes(folder)) return;
    this.filed.set(id, { folder, entry });
    this.save();
  }
  // Returns the session's copy if it was filed.
  unfile(id) {
    this.load();
    const f = this.filed.get(id);
    if (!f) return null;
    this.filed.delete(id);
    this.save();
    return f.entry;
  }
  // Keep running filed sessions' copies current, and let go of filed sessions that closed.
  track(live, liveIds, isClosed) {
    let changed = false;
    for (const e of live) {
      const f = this.filed.get(e.id);
      if (!f) continue;
      if (e.name !== f.entry.name || e.cwd !== f.entry.cwd || e.since - f.entry.since > FILED_COPY_STALE_MS) { f.entry = e; changed = true; }
    }
    for (const [id, f] of [...this.filed]) {
      if (liveIds.has(id) || !(f.entry.codex || isClosed(id, f.entry.cwd))) continue;
      this.filed.delete(id); changed = true;
    }
    if (changed) this.save();
  }
}

// ---- Asleep: sessions whose process the panel stopped ----------------------------------------
// Saved as [id, { pid, at, ready }]: the process it stopped, when, and whether a reply was waiting
// to be read (it stays green while asleep). Shared by every window, so read fresh before each use.
// A Codex session's is [id, { pid: 'codex', codex: true, at, down }]: it stays in the register while asleep, so
// `down` (its server has freed it) says asleep, and its being held again says awake.
class Asleep {
  // `mine`: the records this window wrote in the last OWN_ASLEEP_MS, put back if another window's late write
  // dropped them (carried through Reload Panel).
  constructor(store, now, carried) {
    this.store = store;
    this.now = now;
    this.mine = new Map(carried && Array.isArray(carried.asleepMine) ? carried.asleepMine : []);
    this.load();
  }
  load() {
    const s = this.store.get(KEYS.asleep, []);
    this.map = new Map((Array.isArray(s) ? s : []).filter(x => Array.isArray(x) && x[1] && x[1].pid));
    let back = false;
    for (const [id, rec] of [...this.mine]) {
      if (this.now() - (rec.at || 0) > OWN_ASLEEP_MS) { this.mine.delete(id); continue; }
      if (!this.map.has(id)) { this.map.set(id, rec); back = true; }
    }
    if (back) this.save();
  }
  get(id) { return this.map.get(id); }
  has(id) { return this.map.has(id); }
  add(id, rec) { this.load(); this.map.set(id, rec); this.mine.set(id, rec); this.save(); }
  drop(id) { this.load(); this.map.delete(id); this.mine.delete(id); this.save(); }
  clearReady(id) { this.load(); const a = this.map.get(id); if (a && a.ready) { a.ready = false; this.save(); } }
  // A window that saw the reply arrive marks it unread, whichever window did the stopping.
  markReady(id, pid) {
    if (!this.has(id)) return;
    this.load();
    const a = this.map.get(id);
    if (a && (a.pid === pid || a.codex) && !a.ready) { a.ready = true; this.save(); }
  }
  // Let go of sessions running again (a new process), stops that did not take, and sessions no
  // list holds any more (`held`). Returns the pids that did not stop.
  tidy(regs, now, held) {
    this.load();
    const live = new Map(regs.map(r => [r.sessionId, r]));
    const stuck = [];
    let changed = false;
    for (const [id, a] of [...this.map]) {
      const r = live.get(id);
      let drop;
      if (!r) drop = !held(id) && now - a.at > UNHELD_ASLEEP_MS;
      else if (a.codex) {
        if (!r.loaded && !a.down) { a.down = true; changed = true; if (this.mine.has(id)) this.mine.set(id, a); } else drop = r.loaded && (a.down || now - a.at > CODEX_SLEEP_MS);
      } else if (r.pid !== a.pid) drop = true;
      else if (now - a.at > STOP_GRACE_MS) { drop = true; stuck.push(r.pid); }
      if (drop) { this.map.delete(id); this.mine.delete(id); changed = true; }
    }
    if (changed) this.save();
    return stuck;
  }
  save() { void this.store.update(KEYS.asleep, [...this.map].slice(-500)); }
  handOver() { return { asleepMine: [...this.mine] }; }
}

// ---- Marks: a set of session ids shared by every window, toggled from a row's menu ---------------
// Kept: "keep running", never auto-closed. Parked: other sessions don't message it (the hive reads
// it from the snapshot).
class Marks {
  constructor(store, key) { this.store = store; this.key = key; }
  ids() { const s = this.store.get(this.key, []); return new Set(Array.isArray(s) ? s : []); }
  toggle(id) {
    const s = this.ids();
    if (!s.delete(id)) s.add(id);
    void this.store.update(this.key, [...s].slice(-300));
  }
}

// ---- Ready sound: which sessions ring when a reply is ready (Aaron, e1215-16) ---------------------
// By default a Desk (the role it last took) and a sit-down sub-session ring, and no other: builders, errands,
// crew and the rest go green quietly. Setting claudeSessions.sound.readyFrom "all" rings for every one. A row's
// menu tags one the other way; saved as [id, true | false], shared by every window. The waiting sound (a
// permission or a question for you) is not this: it rings for every session.
class ReadySound {
  constructor(store) { this.store = store; }
  map() { const s = this.store.get(KEYS.readySound, []); return new Map(Array.isArray(s) ? s.filter(x => Array.isArray(x) && typeof x[1] === 'boolean') : []); }
  set(id, on, byDefault) {
    const m = this.map();
    if (on === byDefault) m.delete(id); else m.set(id, on);
    void this.store.update(KEYS.readySound, [...m].slice(-300));
  }
}

// ---- Colors: a dot color you chose per session, to tell sessions apart at a glance -------------
// Saved as [id, '#rrggbb' | 'none'], shared by every window and kept through sleep, Removed and
// restarts. 'none' is "No color", which also turns the automatic color off; no entry means automatic.
// The palette lives in the webview; only a plain hex color (or 'none') is accepted here.
const COLOR = /^#[0-9a-f]{6}$/i;
const isChoice = c => typeof c === 'string' && (COLOR.test(c) || c === 'none');
class Colors {
  constructor(store) { this.store = store; }
  map() {
    const s = this.store.get(KEYS.colors, []);
    return new Map((Array.isArray(s) ? s : []).filter(x => Array.isArray(x) && isChoice(x[1])));
  }
  set(id, color) {
    if (color !== null && !isChoice(color)) return;
    const m = this.map();
    m.delete(id); // re-added last, so the cap below lets go of the oldest choices first
    if (color) m.set(id, color.toLowerCase());
    void this.store.update(KEYS.colors, [...m].slice(-500));
  }
}

// ---- Notes: a line of your own under a session's row, to remember what it is for --------------
// Saved as [id, text], shared by every window and kept through sleep, Removed and restarts, like
// colors. One line of plain text (newlines become spaces), NOTE_MAX characters at most; an empty
// note removes it.
const NOTE_MAX = 200;
const cleanNote = t => (typeof t === 'string' ? t.replace(/\s+/g, ' ').trim().slice(0, NOTE_MAX) : null);
class Notes {
  constructor(store) { this.store = store; }
  map() {
    const s = this.store.get(KEYS.notes, []);
    return new Map((Array.isArray(s) ? s : []).filter(x => Array.isArray(x) && typeof x[0] === 'string' && cleanNote(x[1])));
  }
  get(id) { return this.map().get(id) || ''; }
  set(id, text) {
    const t = cleanNote(text);
    if (t === null) return;
    const m = this.map();
    m.delete(id); // re-added last, so the cap below lets go of the oldest notes first
    if (t) m.set(id, t);
    void this.store.update(KEYS.notes, [...m].slice(-500));
  }
}

// ---- Carried on: stopped sessions a live one resumed under a new id (lineage.js) ----------------
// Saved as [old id, new id], shared by every window. The old id's row leaves the panel (not into
// Removed) and its marks go to the new one; it stays gone after the new one stops too, so a chain of
// resumes shows once, as its newest. Let go when the old id runs again.
class CarriedOn {
  constructor(store) { this.store = store; }
  map() {
    const s = this.store.get(KEYS.carriedOn, []);
    return new Map((Array.isArray(s) ? s : []).filter(x => Array.isArray(x) && typeof x[0] === 'string' && typeof x[1] === 'string'));
  }
  set(from, to) { const m = this.map(); m.delete(from); m.set(from, to); this.save(m); }
  forget(ids) {
    const m = this.map();
    let changed = false;
    for (const id of ids) if (m.delete(id)) changed = true;
    if (changed) this.save(m);
  }
  save(m) { void this.store.update(KEYS.carriedOn, [...m].slice(-500)); }
}

// ---- the list ---------------------------------------------------------------------------------

class SessionList {
  constructor({ store, transcripts, procs, hive, autoColors, noRemovedList, readyFrom, scope, now, removedClearMs, autoCloseMs, live, ended, parkedJob, failedSpent, lineage, codexSleep }, carried) {
    this.hive = hive || null;
    // Has VS Code let go of a Codex session (codex.js sleep); resolves to '' once its server freed it, else why not.
    this.codexSleep = codexSleep || (() => Promise.resolve('no Codex here'));
    // A crash leftover (jobs.js, e1210-17 E): a failed job whose session went on as a newer job or was closed.
    this.failedSpent = failedSpent || (() => false);
    // Which live session carries on which stopped one (lineage.js); none: no rows are merged.
    this.lineage = lineage || null;
    // A background session Claude Code retired after an hour at its prompt (jobs.js): kept, as asleep.
    this.parkedJob = parkedJob || (() => null);
    this.autoColors = autoColors || (() => undefined);
    // claudeSessions.sound.readyFrom: 'deskAndSitDowns' (default) or 'all' (ReadySound).
    this.readyFrom = readyFrom || (() => undefined);
    this.noRemovedList = noRemovedList || (() => undefined);
    this.store = store;
    this.transcripts = transcripts;
    this.procs = procs;
    this.scope = scope;
    this.now = now;
    this.removedClearMs = removedClearMs;
    this.autoCloseMs = autoCloseMs;
    this.firstLoad = !carried;
    this.prevStatus = new Map(carried ? carried.prevStatus : []); // id -> last seen status
    this.attention = new Map(carried ? carried.attention : []);   // id -> 'ready' | 'waiting'
    // id -> the prompt (its time) whose reply already turned a watching session green, so the turns
    // it starts by itself to check on its command don't turn it green again.
    this.greenTurn = new Map(carried ? carried.greenTurn || [] : []);
    // id -> the turn (its start time) whose reply turned the row green. Until you open it, a turn the
    // session starts itself (its command finishing, another session's message) keeps it green.
    this.readyTurn = new Map(carried ? carried.readyTurn || [] : []);
    // id -> when the row last turned green, so ready rows queue in the order they became ready.
    this.readyAt = new Map(carried ? carried.readyAt || [] : []);
    this.autoClosed = new Set(store.get(KEYS.autoClosed, []));      // "<id>:<closedAt>" already moved once
    this.regs = [];
    this.liveIds = new Set(live.map(r => r.sessionId));
    const at = now();
    // Every removal on record, before Removed trims the ones a restart lets go.
    const everRemoved = new Set(store.get(KEYS.removed, []).map(x => (Array.isArray(x) ? x[0] : x)));
    this.removed = new Removed(store, { liveIds: this.liveIds, carried, now: at });
    // First run after an upgrade: rebuild the saved list from the records stopped sessions leave in
    // the registry, the ones the panel was showing (recent, not removed, not closed).
    const upgrade = () => {
      const old = everRemoved;
      return ended().map(r => this.entryOf(r, at))
        .filter(e => !old.has(e.id) && at - e.since <= UPGRADE_WINDOW_MS && !this.closedAt(e.id, e.cwd));
    };
    this.asleep = new Asleep(store, this.now, carried);
    this.kept = new Marks(store, KEYS.kept);
    this.readySound = new ReadySound(store);
    this.parked = new Marks(store, KEYS.parked);
    this.colors = new Colors(store);
    this.notes = new Notes(store);
    this.carriedOn = new CarriedOn(store);
    this.stuck = new Map(); // pid (a Codex session's id) -> when a stop (a sleep) of it did not take
    this.saved = new Saved(store, scope, carried, upgrade, (id, cwd) => this.asleep.has(id) || !!this.parkedJob(id) || this.closedOff(id, cwd));
    this.folders = new Folders(store);
  }

  get folderNames() { this.folders.load(); return this.folders.names; }
  filedIn(name) { return this.folders.count(name); }
  running() { return this.regs; }
  // The name starts of the kit's crew (setting claudeSessions.noRemovedList), lower case.
  crewStarts() {
    const starts = this.noRemovedList();
    return (Array.isArray(starts) ? starts : NO_REMOVED_LIST).map(s => String(s).toLowerCase()).filter(Boolean);
  }
  // An unnamed Codex session shows its first prompt as its name, which says nothing about its job.
  isCrew(r) { return !r.unnamed && !!crewStart(this.crewStarts(), [r.name, this.transcripts.displayName(r)]); }

  handOver() {
    return { prevStatus: [...this.prevStatus], attention: [...this.attention], greenTurn: [...this.greenTurn], readyTurn: [...this.readyTurn], readyAt: [...this.readyAt], ...this.saved.handOver(), ...this.asleep.handOver() };
  }

  entryOf(r, now) {
    const since = r.statusUpdatedAt || r.updatedAt || r.startedAt || now;
    // handle: the registry's name for it (myapp-17), which other sessions use to message it.
    return { id: r.sessionId, cwd: r.cwd || '', name: this.transcripts.displayName(r), handle: r.name || '', since, startedAt: r.startedAt || since, ...(r.codex ? { codex: true } : {}) };
  }
  closedAt(id, cwd) { return this.transcripts.readTranscript({ sessionId: id, cwd }).closed; }

  // Done with its turn but a background command (run_in_background, Monitor) still running, which
  // will wake it: "watching". Claude Code says so itself for `claude --bg` sessions ("shell"); for the
  // rest, the command's shell is a child of the session's process.
  //
  // Needs you only while a dialog is open for you (decision e1207-21): Claude Code also says "waiting"
  // when a background session's turn ended on a question in words ("Shall I close this session?"),
  // with nothing on screen when you open it. That turn reads like any ended turn: idle, its question
  // kept as `endedAsking` for the row's tooltip.
  watching(regs) {
    const shells = this.procs.withBackgroundCommand(new Set(regs.filter(r => this.procs.isHere(r)).map(r => r.pid)));
    return regs.map(r => {
      if (r.status === 'waiting' && this.transcripts.dialogOpen && this.transcripts.dialogOpen(r) === '') {
        return { ...r, status: shells.has(r.pid) ? 'watching' : 'idle', endedAsking: r.waitingFor || 'a question in words' };
      }
      return r.status === 'shell' || ((r.status || 'idle') === 'idle' && shells.has(r.pid)) ? { ...r, status: 'watching' } : r;
    });
  }

  // A look at the registry (running sessions) and the trail (what VS Code shows).
  observe(regs, trail) {
    const now = this.now();
    const sounds = [];
    regs = this.watching(regs);
    this.folders.load();
    this.asleep.load();
    // The most recent time each window's folder showed some session: a switch made by the panel's
    // own click does not always record the old session as hidden, but it always records the new one.
    const lastShownIn = cwd => {
      let latest = 0;
      for (const s of regs) {
        const tr = trail.get(s.sessionId);
        if (tr && this.scope.sameWindow(s.cwd, cwd) && tr.shownAt > latest) latest = tr.shownAt;
      }
      return latest;
    };
    const seen = new Set();
    for (const r of regs) {
      const id = r.sessionId;
      seen.add(id);
      const status = r.status || 'idle';
      const prev = this.prevStatus.get(id);
      const t = this.transcripts.readTranscript(r);
      const crew = this.isCrew(r);
      // Its turn stopped without finishing (you stopped it, or its server went; codex.js): no reply to
      // read, nothing to bring a removed row back for. Looked at again each time, as its file may say a
      // moment later that the turn did finish.
      if (status === 'idle' && t.unfinished && prev !== undefined) {
        if (this.attention.get(id) === 'waiting') this.attention.delete(id);
        this.prevStatus.set(id, prev === 'idle' ? 'idle' : 'stopped');
        continue;
      }
      // Blue lasts as long as the dialog: answered, cancelled or gone, it goes.
      if (status !== 'waiting' && this.attention.get(id) === 'waiting') this.attention.delete(id);
      if (status === 'idle' && t.closed) {
        // anything-left said "Good to close": done, not waiting on you.
        this.attention.delete(id);
        this.prevStatus.set(id, status);
        const key = `${id}:${t.closedAt}`;
        if (!this.autoClosed.has(key)) {
          const shown = trail.get(id);
          // Left it: VS Code hid it after the close, or another session in its window has been
          // shown since both the close and its own last showing.
          const leftIt = shown
            ? (!shown.shown && shown.hiddenAt >= t.closedAt) || lastShownIn(r.cwd) > Math.max(t.closedAt, shown.shownAt)
            : now - t.closedAt > NO_TRAIL_CLOSE_MS;
          if (leftIt) { this.dismiss(id); this.markAutoClosed(key); }
        }
        continue;
      }
      if (status === 'busy') {
        // Working again clears green, unless the reply is still unread and this turn isn't a new
        // prompt of yours: then it is kept as unread (the row shows running meanwhile, e1207-17) and
        // is green again when this turn ends, until you open it.
        const unread = this.attention.get(id) === 'ready' && this.readyTurn.has(id) && (t.turnByPeer || t.turnAt === this.readyTurn.get(id));
        if (!unread) this.attention.delete(id);
        if (prev !== undefined && prev !== 'busy') this.restore(id);
      } else if (status === 'waiting') {
        if (this.attention.get(id) !== 'waiting') {
          this.attention.set(id, 'waiting');
          this.restore(id);
          if (!this.firstLoad && this.scope.shows(r.cwd)) sounds.push('waiting');
        }
      } else if (crew) {
        // The kit's crew never turns green (e1207-17): its turns are other sessions' messages, its
        // lead's timer and wakes, not replies for you. An automatic green left from before goes; the star stays.
        if (this.attention.get(id) === 'ready' && this.readyTurn.has(id)) { this.attention.delete(id); this.readyTurn.delete(id); this.readyAt.delete(id); }
        if (status === 'idle' && (prev === 'busy' || prev === 'watching')) this.restore(id);
      } else if ((status === 'idle' && (prev === 'busy' || prev === 'watching' || prev === 'stopped')) || (status === 'watching' && prev === 'busy' && this.repliedToYou(id, t))) {
        // Green: its turn ended. A watching one only when that turn answered your own prompt in
        // words (it replied and started a watch, maybe on you); a turn it began itself to check on
        // its command, or one that only launched the command, stays gray.
        const was = this.attention.get(id);
        this.attention.set(id, 'ready');
        if (was !== 'ready') { this.readyTurn.set(id, t.turnAt); this.readyAt.set(id, this.now()); }
        if (status === 'watching') this.greenTurn.set(id, t.turnAt);
        this.restore(id);
        // A filed session's ready is a quiet dot on its tab; one that reported to the Desk, or is
        // ready to close or paused, is quiet too, unless it is answering your own prompt. One already
        // green from its watch doesn't sound again when the watch ends.
        const mark = this.markOf(r);
        // A Desk's or sit-down's (or one you tagged) rings in a folder too (e1215-18).
        const tags = this.readySound.map();
        const filedRings = !this.folders.of(id) || tags.get(id) === true || (!tags.has(id) && this.tier(id));
        if (was !== 'ready' && filedRings && this.scope.shows(r.cwd) && !this.relayOf(r) && (!mark || this.answersYou(r, mark)) && this.rings(id, tags)) sounds.push('ready');
      }
      this.prevStatus.set(id, status);
    }
    for (const r of regs) if (this.attention.get(r.sessionId) === 'ready') this.asleep.markReady(r.sessionId, r.pid);
    for (const id of [...this.prevStatus.keys()]) {
      if (!seen.has(id)) { this.prevStatus.delete(id); this.attention.delete(id); this.greenTurn.delete(id); this.readyTurn.delete(id); this.readyAt.delete(id); }
    }
    this.firstLoad = false;
    this.regs = regs;
    this.liveIds = new Set(regs.map(r => r.sessionId));
    const isClosed = (id, cwd) => this.closedAt(id, cwd);
    const live = regs.map(r => ({
      entry: this.entryOf(r, now),
      keep: !this.removed.has(r.sessionId) && !((r.status || 'idle') === 'idle' && this.transcripts.readTranscript(r).closed),
    }));
    const isGhost = (id, e) => e.codex || (now - (e.since || e.startedAt || 0) > GHOST_MS && !this.transcripts.readTranscript({ sessionId: id, cwd: e.cwd }).file);
    const gone = this.carryOn(regs, now);
    this.saved.rebuild({ live, liveIds: this.liveIds, isRemoved: id => this.removed.has(id) || gone.has(id), isClosed, isGhost, now });
    this.folders.track(live.map(x => x.entry), this.liveIds, isClosed);
    this.fileByArea(regs, now);
    for (const pid of this.asleep.tidy(regs, now, id => this.saved.listed.has(id) || !!this.folders.of(id) || this.removed.has(id))) this.stuck.set(pid, now);
    this.autoClose(trail, now);
    return sounds;
  }

  // ---- closed by the hive, handed off (e1208-24) ----
  // `hive.py close` stops a session with `claude stop`, and a job that had already settled keeps a record saying
  // done, which jobs.js reads as retired by Claude Code: the closed session came back as asleep (190 of 300 closes
  // 12-01..12-08). Read from the hive's own closed record instead, unless its transcript moved on since.
  closedOff(id, cwd) {
    const at = this.hive && this.hive.closedAt ? this.hive.closedAt(id) : 0;
    return !!at && this.transcripts.lastWrite({ sessionId: id, cwd }) <= at + CLOSED_MOVED_ON_MS;
  }
  // A crash leftover leaves the panel, not into Removed (e1210-17 E): Claude Code marked its job failed, and its
  // session went on as a newer job by the same name or the hive closed that name since.
  spent(e) {
    const closedNameAt = n => (this.hive && this.hive.closedNameAt ? this.hive.closedNameAt(n) : 0);
    return !!e && this.failedSpent(e.id, [e.handle], closedNameAt);
  }
  // A stopped crew session that handed its work to a successor leaves the panel, not into Removed (its hand-off
  // mark, or a successor's record naming it). One the hive closed keeps its row until you remove it (e1213-110),
  // and one that died with nobody carrying its work keeps its row too.
  crewFinished(e) {
    if (!crewStart(this.crewStarts(), [e.handle, e.name])) return false;
    if (this.closedOff(e.id, e.cwd)) return false;
    const cut = this.crewStarts();
    return !!(this.hive && this.hive.handedOff && this.hive.handedOff(e.id, [e.handle, e.name], n => crewStart(cut, [n])));
  }
  // Who closed a stopped session through the hive (its parent, a desk, a kit lead), or '' (e1213-110).
  closedByOf(id, cwd) {
    return this.closedOff(id, cwd) && this.hive.closedBy ? this.hive.closedBy(id) || 'the hive' : '';
  }

  // ---- resumed under a new id (lineage.js) ----
  // A stopped session that a live one carries on leaves the panel, not into Removed, and the live one
  // takes its marks. Looked for only among stopped sessions that would show a row, and only against
  // live ones in the same folder or with the same name. Returns every id carried on.
  carryOn(regs, now) {
    let gone = this.carriedOn.map();
    const back = [...gone.keys()].filter(id => this.liveIds.has(id));
    if (back.length) { this.carriedOn.forget(back); gone = this.carriedOn.map(); }
    if (!this.lineage || !regs.length) return new Set(gone.keys());
    const offline = new Map();
    const add = (id, e) => { if (e && !this.liveIds.has(id) && !gone.has(id) && !offline.has(id)) offline.set(id, e); };
    for (const [id, e] of this.saved.listed) add(id, e);
    for (const [id, f] of this.folders.filed) add(id, f.entry);
    for (const id of this.removed.at.keys()) add(id, this.saved.known.get(id));
    const live = regs.filter(r => !r.codex).map(r => ({ r, names: new Set([r.name, this.transcripts.displayName(r)].filter(Boolean)) }));
    const found = [];
    for (const [id, e] of offline) {
      const names = [e.handle, e.name].filter(Boolean);
      for (const x of live) {
        if (x.r.cwd !== e.cwd && !names.some(n => x.names.has(n))) continue;
        if (this.lineage.continues(x.r, { id, cwd: e.cwd })) { found.push([id, e, x.r]); break; }
      }
    }
    // A chain (A resumed as B resumed as C) hands both on to C; the newer one's marks win.
    found.sort((a, b) => (b[1].since || 0) - (a[1].since || 0));
    for (const [id, , r] of found) { this.handOn(id, r, now); gone.set(id, r.sessionId); }
    return new Set(gone.keys());
  }

  // The live copy takes what it doesn't have of its own: folder (and whether you moved it there), dot
  // color, note, keep running, parked, and an unread reply (green, in the order it became ready).
  handOn(from, r, now) {
    const to = r.sessionId;
    const colors = this.colors.map();
    if (colors.has(from) && !colors.has(to)) this.colors.set(to, colors.get(from));
    const note = this.notes.get(from);
    if (note && !this.notes.get(to)) this.notes.set(to, note);
    for (const m of [this.kept, this.parked]) { const s = m.ids(); if (s.has(from) && !s.has(to)) m.toggle(to); }
    const tags = this.readySound.map();
    if (tags.has(from) && !tags.has(to)) this.readySound.set(to, tags.get(from), this.ringsByDefault(to));
    this.folders.load();
    const folder = this.folders.of(from);
    if (folder && !this.folders.of(to)) this.folders.file(to, folder, this.saved.entry(to) || this.entryOf(r, now));
    if (this.folders.moved.has(from) && !this.folders.moved.has(to)) this.folders.markMoved(to);
    const a = this.asleep.get(from);
    const status = r.status || 'idle';
    if (((a && a.ready) || this.attention.get(from) === 'ready') && !this.attention.has(to) && (status === 'idle' || status === 'watching')) {
      this.attention.set(to, 'ready');
      this.readyAt.set(to, this.readyAt.get(from) || (a && a.at) || now);
      this.readyTurn.delete(to);
    }
    this.carriedOn.set(from, to);
    this.saved.drop(from);
    this.saved.known.delete(from);
    this.folders.unfile(from);
    this.removed.delete(from);
  }

  // ---- area folders (e1205-14) ----
  // A session in Main working in an area some folder files goes there: a running one, or a stopped
  // one still listed. Never one you moved yourself, a removed one, or one closed ("Good to close").
  fileByArea(regs, now) {
    if (!this.hive || !this.hive.areaOf) return;
    if (!this.folders.areas.size) return;
    const tryFile = (id, name, entry, cwd) => {
      if (!entry || this.folders.of(id) || this.folders.moved.has(id) || this.removed.has(id)) return;
      const folder = this.folders.folderFor(this.hive.areaOf(id, name));
      if (!folder || this.closedAt(id, cwd)) return;
      this.folders.file(id, folder, entry);
    };
    for (const r of regs) tryFile(r.sessionId, r.name || '', this.saved.entry(r.sessionId) || this.entryOf(r, now), r.cwd);
    for (const [id, e] of [...this.saved.listed]) if (!this.liveIds.has(id)) tryFile(id, e.handle || '', e, e.cwd);
  }
  knownAreas() {
    if (!this.hive || !this.hive.areas) return [];
    this.folders.load();
    return this.hive.areas().map(a => ({ ...a, folder: this.folders.folderFor(a) }));
  }
  areasOf(folder) { this.folders.load(); return this.folders.areas.get(folder) || []; }
  newAreaOffer() {
    if (!this.hive || !this.hive.areas) return null;
    this.folders.load();
    if (this.folders.offerSince === null) { this.folders.offerSince = this.now(); this.folders.save(); return null; }
    const a = this.hive.areas().find(x => x.first > this.folders.offerSince && !this.folders.offered.has(areaKey(x.workspace, x.area)) && !this.folders.folderFor(x));
    if (!a) return null;
    this.folders.offered.add(areaKey(a.workspace, a.area));
    this.folders.save();
    return a;
  }

  // ---- stopping ----
  stoppable(r) { return r.entrypoint === STOPPABLE_ENTRYPOINT && this.procs.isHere(r); }
  reg(id) { return this.regs.find(r => r.sessionId === id); }

  // Ends a session's process (procs.stop checks the pid is still that session's). It stays wherever
  // it is listed, as asleep.
  stop(r) {
    if (r && r.codex) return this.sleepCodex(r);
    if (!r || !this.stoppable(r)) return false;
    const a = this.asleep.get(r.sessionId);
    if (a && a.pid === r.pid) return true; // already on its way out
    if (!this.procs.stop(r)) return false;
    this.asleep.add(r.sessionId, { pid: r.pid, at: this.now(), ready: this.attention.get(r.sessionId) === 'ready' });
    return true;
  }

  // A Codex session has no process: VS Code lets go of it and its server frees it a minute later, when the row
  // turns asleep. Resolves to '' once it has, else why not. One working or waiting on you is left as it is.
  sleepCodex(r) {
    const id = r.sessionId;
    if ((r.status || 'idle') !== 'idle' || this.attention.get(id) === 'waiting') return Promise.resolve('it is at work');
    if (!r.ran) return Promise.resolve('nothing has been written in it yet, so Codex lets go of it by itself when its chat closes');
    const a = this.asleep.get(id);
    if (a && a.codex) return Promise.resolve('');
    this.asleep.add(id, { pid: 'codex', codex: true, at: this.now(), down: !r.loaded, ready: this.attention.get(id) === 'ready' });
    if (!r.loaded) return Promise.resolve('');
    return this.codexSleep(id).then(why => {
      if (why) {
        this.stuck.set(id, this.now()); // auto-close tries it again only after STUCK_RETRY_MS
        this.asleep.load(); const b = this.asleep.get(id); if (b && b.codex && !b.down) this.asleep.drop(id);
      }
      return why;
    });
  }

  // A ready session that reported to the Desk (or the session that started it) during its latest
  // turn: its reply is answered there, so it is shown as 'relayed', apart from replies for you.
  relayOf(r) {
    if (!this.hive) return null;
    return this.hive.reportedTo(r.sessionId, this.transcripts.readTranscript(r).turnAt);
  }

  // Whether its ready reply rings: the row's own tag, else its tier (ReadySound).
  ringsByDefault(id) { return this.readyFrom() === 'all' || this.tier(id); }
  tier(id) { return !!this.hive && !!((this.hive.isDesk && this.hive.isDesk(id)) || (this.hive.isSitDown && this.hive.isSitDown(id))); }
  rings(id, tags = this.readySound.map()) { return tags.has(id) ? tags.get(id) : this.ringsByDefault(id); }

  // A sub-session's ready-to-close or paused mark (hivelog.js markOf), while one holds: set by a final
  // debrief that passed the hive's open-task check, `hive.py done` or the paused form; cleared by new
  // work, never by conversation.
  markOf(r) {
    return this.hive && this.hive.markOf ? this.hive.markOf(r.sessionId) : null;
  }

  // How a row's attention reads with its mark: red 'closable' or 'paused' in place of ready, recap at
  // the Desk or idle, only while the session is idle (a running or watching session shows that, and one
  // that needs you stays blue).
  // A marked session whose latest turn was your prompt, given after the mark was set: its reply is for
  // you, so it sounds and counts on the badge like green, while the row stays red (or paused). The turn
  // that sent the debrief, and turns another session's message started, stay quiet.
  // The turn that just ended began with your own prompt (not another session's message, not its
  // command finishing), ended with words, and hasn't turned the row green before.
  repliedToYou(id, t) {
    return !!t.turnAt && !t.turnByPeer && !!String(t.reply || '').trim() && this.greenTurn.get(id) !== t.turnAt;
  }

  answersYou(r, mark) {
    const t = this.transcripts.readTranscript(r);
    return !!mark && !!t.turnAt && !t.turnByPeer && t.turnAt > mark.at;
  }

  marked(attention, status, mark) {
    // A crew hand-off's mark reads ready to close while the session still watches too: its watch goes with it.
    const watchingHandedOff = !!(mark && mark.handoff) && status === 'watching';
    if (!mark || attention === 'waiting' || (status !== 'idle' && status !== 'asleep' && !watchingHandedOff)) return null;
    return mark.kind === 'done' ? 'closable' : 'paused';
  }

  // A session's state for search results: its live status, asleep, or null when not running.
  statusOf(id) {
    const r = this.reg(id);
    if (r && r.codex && !r.loaded && (this.asleep.get(id) || {}).down) return 'asleep';
    if (r) return r.status || 'idle';
    return this.asleep.has(id) || this.parkedJob(id) ? 'asleep' : null;
  }

  stopRisk(id) {
    const r = this.reg(id);
    if (!r || !(this.stoppable(r) || r.codex)) return null;
    if ((r.status || 'idle') === 'busy') return 'working';
    if (r.status === 'waiting' || this.attention.get(id) === 'waiting') return 'waiting';
    if (r.status === 'watching') return 'watching';
    return null;
  }

  // Stops sessions with nothing going on for autoCloseMs: not working, not waiting on you, not kept
  // running, not holding a lead role in the hive (desk, kit lead, operator), not on screen, not watching a
  // background command, nothing written by them or a subagent, not shown or hidden. Needs the session-trail mod, and leaves a process that ignored a stop for an hour.
  autoClose(trail, now) {
    const ms = this.autoCloseMs();
    // Without the session-trail mod nothing says which sessions are on screen.
    if (!(ms > 0) || !trail.size) return;
    const kept = this.kept.ids();
    // A lead resumed under a new id holds its role under the old one until it takes it again.
    const was = new Map();
    for (const [from, to] of this.carriedOn.map()) was.set(to, [...(was.get(to) || []), from]);
    const holds = this.hive && this.hive.holdsLead ? x => this.hive.holdsLead(x) : () => false;
    const leads = id => holds(id) || (was.get(id) || []).some(holds);
    for (const r of this.regs) {
      const id = r.sessionId;
      if ((r.status || 'idle') !== 'idle' || this.attention.get(id) === 'waiting') continue;
      if (kept.has(id) || this.asleep.has(id) || !(this.stoppable(r) || r.codex)) continue;
      if (this.hive && this.hive.keepsRow && this.hive.keepsRow(id)) continue;   // a sit-down waits for the user until its debrief
      if (leads(id)) continue; // others report to it (desk, kit lead, operator)
      if (now - (this.stuck.get(r.codex ? id : r.pid) || -Infinity) < STUCK_RETRY_MS) continue;
      if (r.codex && !r.ran) continue; // an unused chat: Codex lets go of it when VS Code closes it
      const t = trail.get(id);
      // On screen in some window: Claude Code would show an error banner in its place.
      if (t && t.shown) continue;
      const last = Math.max(r.statusUpdatedAt || 0, r.updatedAt || 0, r.startedAt || 0,
        this.transcripts.lastWrite(r), t ? Math.max(t.shownAt || 0, t.hiddenAt || 0) : 0);
      if (now - last < ms) continue;
      this.stop(r);
    }
  }

  markAutoClosed(key) {
    this.autoClosed.add(key);
    const keep = [...this.autoClosed].slice(-300);
    this.autoClosed = new Set(keep);
    void this.store.update(KEYS.autoClosed, keep);
  }

  // Removing a session also takes it out of its folder; brought back, it returns to Main.
  dismiss(id) {
    this.removed.add(id, this.now());
    this.attention.delete(id);
    this.saved.drop(id);
    this.folders.unfile(id);
  }
  restore(id) { if (this.removed.delete(id)) this.saved.list(id, this.liveIds); }

  // A stopped session coming out of a folder joins the saved list (see Saved.adopt).
  toMain(id, entry) {
    if (this.liveIds.has(id) || this.removed.has(id)) return;
    this.saved.adopt(id, entry);
  }

  act(a) {
    switch (a.type) {
      case 'ack': this.attention.delete(a.id); this.asleep.clearReady(a.id); break;
      case 'keep': this.kept.toggle(a.id); break;
      case 'readySound': this.readySound.set(a.id, !this.rings(a.id), this.ringsByDefault(a.id)); break;
      case 'park': this.parked.toggle(a.id); break;
      case 'sleep': this.stop(this.reg(a.id)); break;
      case 'color': this.colors.set(a.id, a.color); break;
      case 'note': this.notes.set(a.id, a.text); break;
      // The star: mark an idle running session green to come back to it, or clear that mark.
      case 'mark': {
        if (!this.liveIds.has(a.id)) break;
        const reg = this.regs.find(r => r.sessionId === a.id);
        if (reg && (reg.status === 'busy' || reg.status === 'watching')) break; // it turns green by itself when done
        const now = this.attention.get(a.id);
        if (now === 'ready') this.attention.delete(a.id);
        else if (!now) { this.attention.set(a.id, 'ready'); this.readyAt.set(a.id, this.now()); this.readyTurn.delete(a.id); }
        break;
      }
      // The X: off the list, and with `stop` its process ended too.
      case 'dismiss': { this.dismiss(a.id); const r = this.reg(a.id); if (a.stop && r && !r.codex) this.stop(r); break; } // a Codex one's turn is stopped by core.js
      case 'restore': this.restore(a.id); break;
      case 'move': {
        this.folders.markMoved(a.id); // yours now: area folders leave it where you put it
        if (a.folder) {
          this.folders.load();
          const was = this.folders.filed.get(a.id);
          this.folders.file(a.id, a.folder, this.saved.entry(a.id) || (was && was.entry));
        } else {
          const entry = this.folders.unfile(a.id);
          if (entry) this.toMain(a.id, entry);
        }
        break;
      }
      case 'addFolder': this.folders.add(a.name); break;
      case 'renameFolder': this.folders.rename(a.name, a.to); break;
      case 'deleteFolder': for (const [id, entry] of this.folders.remove(a.name)) this.toMain(id, entry); break;
      case 'setAreas': this.folders.setAreas(a.name, a.areas); break;
    }
  }

  // A stopped session: asleep if the panel stopped it (green still if its reply is unread), else
  // not running.
  // A session's dot color: the one you picked, else the automatic one for its job ('none' = off).
  // `texts` are its name and title; the role it took in the hive is added here.
  dotColor(id, manual, texts) {
    const role = this.hive ? this.hive.roleOf(id) : null;
    const auto = autoColor(this.autoColors(), role ? [...texts, role.area, role.role] : texts);
    return { manualColor: manual || null, autoColor: auto, color: manual === 'none' ? null : manual || auto };
  }
  colorOf(id) {
    const r = this.reg(id);
    return this.dotColor(id, this.colors.map().get(id), r ? [r.name, this.transcripts.displayName(r)] : []).color;
  }

  offlineRow(e, dismissed, { kept, parked, colors, notes }) {
    const a = this.asleep.get(e.id);
    // Retired by Claude Code after an hour at its prompt: asleep, blue with its question if it asked one.
    const job = a ? null : this.parkedJob(e.id);
    if (job) return this.parkedRow(e, dismissed, job, { kept, parked, colors, notes });
    // Closed by the hive: its row stays (e1213-110), red by its ready-to-close mark, saying who closed it.
    const closedBy = this.closedByOf(e.id, e.cwd);
    let attention = a && a.ready && !dismissed ? 'ready' : null;
    const mark = (a || closedBy) && !dismissed ? this.markOf({ sessionId: e.id }) : null;
    const relayedTo = attention && !mark ? this.relayOf({ sessionId: e.id, cwd: e.cwd }) : null;
    if (relayedTo) attention = 'relayed';
    attention = ((a || closedBy) && this.marked(attention, 'asleep', mark)) || attention;
    return {
      id: e.id, pid: null, name: this.transcripts.displayName({ sessionId: e.id, cwd: e.cwd, name: e.name }), cwd: e.cwd,
      repo: path.basename(e.cwd) || '?', status: a ? 'asleep' : 'offline', attention, dismissed, handle: e.handle || '',
      waitingFor: '', since: e.since, startedAt: e.startedAt || e.since, closed: false, folder: this.folders.of(e.id),
      keep: kept.has(e.id), stopping: false, canStop: !!a, parked: parked.has(e.id),
      ...this.dotColor(e.id, colors.get(e.id), [e.handle, this.transcripts.displayName({ sessionId: e.id, cwd: e.cwd, name: e.name })]),
      cost: attention === 'ready' ? this.transcripts.replyCost(this.transcripts.readTranscript({ sessionId: e.id, cwd: e.cwd }).reply) : null,
      relayedTo: relayedTo || '', pausedFor: attention === 'paused' ? mark.what : '', note: notes.get(e.id) || '', closedBy,
    };
  }

  // Retired by Claude Code after an hour at its prompt (jobs.js): one retired with a dialog open for you
  // stays blue with its question; one that was idle is plain asleep, or red when its hive mark says
  // ready to close or paused. One the daemon calls blocked because its turn ended on a question in
  // words has no dialog (e1207-21): it reads like that ended turn, asleep: green when the turn answered
  // your own prompt (never for the crew), purple when it recapped to the Desk, red or paused by its
  // mark, else plain; its question is kept for the tooltip.
  parkedRow(e, dismissed, job, { kept, parked, colors, notes }) {
    const name = this.transcripts.displayName({ sessionId: e.id, cwd: e.cwd, name: e.name });
    const rec = { sessionId: e.id, cwd: e.cwd };
    const blocked = job.state !== 'done';
    const waiting = blocked && !(this.transcripts.dialogOpen && this.transcripts.dialogOpen(rec) === '');
    const mark = !waiting && !dismissed ? this.markOf(rec) : null;
    let ended = null;
    if (blocked && !waiting && !dismissed) {
      const t = this.transcripts.readTranscript(rec);
      const crew = !!crewStart(this.crewStarts(), [e.handle, name]);
      ended = this.relayOf(rec) ? 'relayed' : !crew && t.turnAt && !t.turnByPeer && String(t.reply || '').trim() ? 'ready' : null;
    }
    const attention = dismissed ? null : waiting ? 'waiting' : this.marked(ended, 'asleep', mark) || ended;
    const relayedTo = attention === 'relayed' ? this.relayOf(rec) : null;
    return {
      id: e.id, pid: null, name, cwd: e.cwd, repo: path.basename(e.cwd) || '?', status: 'asleep',
      attention, dismissed, handle: e.handle || '', waitingFor: waiting ? job.needs : '',
      endedAsking: blocked && !waiting ? job.needs || 'a question in words' : '',
      since: e.since, startedAt: e.startedAt || e.since, closed: false, folder: this.folders.of(e.id),
      keep: kept.has(e.id), stopping: false, canStop: false, parked: parked.has(e.id), retired: waiting ? 'waiting' : 'idle',
      ...this.dotColor(e.id, colors.get(e.id), [e.handle, name]),
      cost: attention === 'ready' ? this.transcripts.replyCost(this.transcripts.readTranscript(rec).reply) : null,
      relayedTo: relayedTo || '', pausedFor: attention === 'paused' ? mark.what : '', note: notes.get(e.id) || '',
      closedBy: this.closedByOf(e.id, e.cwd),
    };
  }

  rows(showAll) {
    const now = this.now();
    const clearMs = this.removedClearMs();
    const shown = cwd => showAll || this.scope.shows(cwd);
    const kept = this.kept.ids();
    const colors = this.colors.map();
    const marks = { kept, parked: this.parked.ids(), colors, notes: this.notes.map(), readySound: this.readySound.map() };
    this.asleep.load();
    const rows = [];
    // Carried on by a session resumed under a new id: that one's row stands for it.
    const gone = this.carriedOn.map();
    // Stopped sessions: on the saved list or in Removed.
    for (const e of this.saved.known.values()) {
      if (this.liveIds.has(e.id) || gone.has(e.id) || this.saved.endedHere(e.id, e.cwd, this.liveIds)) continue;
      const dismissed = this.removed.has(e.id);
      if (!dismissed && !this.saved.listed.has(e.id)) continue;
      if (e.codex) continue; // out of Codex's register: archived, deleted, or only opened to read
      if (dismissed && this.removed.expired(e.id, now, clearMs)) continue;
      if (!shown(e.cwd)) continue;
      if (this.crewFinished(e) || this.spent(e)) continue;
      rows.push(this.offlineRow(e, dismissed, marks));
    }
    // Running sessions.
    for (const r of this.regs) {
      const id = r.sessionId;
      const status = r.status || 'idle';
      const slept = r.codex ? this.asleep.get(id) : null; // a Codex session put to sleep: asleep once its server freed it
      let attention = this.attention.get(id) || null;
      if (!attention && slept && slept.down && !r.loaded && slept.ready) attention = 'ready'; // unread through a restart
      // No row is green while it runs (e1207-17): an unread reply shows running and is green again
      // when the turn ends.
      const unread = status === 'busy' && attention === 'ready';
      if (unread) attention = null;
      const t0 = this.transcripts.readTranscript(r);
      const m0 = (status === 'idle' || status === 'watching') && !t0.closed ? this.markOf(r) : null;
      const mark = m0 && (status === 'idle' || m0.handoff) ? m0 : null;
      const relayedTo = attention === 'ready' && !mark ? this.relayOf(r) : null;
      if (relayedTo) attention = 'relayed';
      // Red answering your prompt: counts on the badge like green, though the row stays red.
      const answered = attention === 'ready' && !!mark && this.answersYou(r, mark) && !this.relayOf(r);
      attention = this.marked(attention, status, mark) || attention;
      const dismissed = this.removed.has(id);
      if (!shown(r.cwd)) continue;
      const since = r.statusUpdatedAt || r.updatedAt || r.startedAt || now;
      if (dismissed && this.removed.expired(id, now, clearMs)) continue;
      const t = this.transcripts.readTranscript(r);
      rows.push({
        id, pid: r.pid, codex: !!r.codex, unnamed: !!r.unnamed, name: this.transcripts.displayName(r), cwd: r.cwd || '',
        repo: path.basename(r.cwd || '') || '?', status: slept && slept.down && !r.loaded ? 'asleep' : status, attention, dismissed, handle: r.name || '',
        cutOff: status === 'idle' && !!t.unfinished, waitingFor: r.waitingFor || '', endedAsking: r.endedAsking || '', since, startedAt: r.startedAt || since,
        closed: status === 'idle' && t.closed, folder: this.folders.of(id),
        watchingFor: status === 'watching' ? this.transcripts.watchingFor(r) : '',
        connectorsLost: r.codex || !this.transcripts.connectorsLost ? 0 : this.transcripts.connectorsLost(r),
        cost: attention === 'ready' ? this.transcripts.replyCost(t.reply) : null,
        relayedTo: relayedTo || '', pausedFor: attention === 'paused' ? mark.what : '',
        answered: answered && (attention === 'closable' || attention === 'paused'),
        keep: kept.has(id), stopping: slept ? !slept.down : !!(this.asleep.get(id) && this.asleep.get(id).pid === r.pid), canStop: this.stoppable(r),
        readySound: this.rings(id, marks.readySound), readySoundTagged: marks.readySound.has(id),
        parked: marks.parked.has(id), ...this.dotColor(id, colors.get(id), [r.name, this.transcripts.displayName(r)]),
        note: marks.notes.get(id) || '', unread,
      });
    }
    // Filed sessions no list above holds (ended here, or another window's): shown from the folder's copy.
    const listed = new Set(rows.map(x => x.id));
    for (const [id, f] of this.folders.filed) {
      if (listed.has(id) || this.liveIds.has(id) || this.removed.has(id) || gone.has(id)) continue;
      if (!shown(f.entry.cwd) || this.crewFinished(f.entry) || this.spent(f.entry)) continue;
      rows.push(this.offlineRow(f.entry, false, marks));
    }
    // Sessions started many times a day (a kit's builders, triage, kit leads: the crew) leave no row in
    // Removed: removing one cuts it from the panel. New activity still brings it back.
    // In the panel they fold into one Crew line under your own sessions (e1207-18): `short` is the name
    // shown there, `crewLead` puts kit leads first.
    const cut = this.crewStarts();
    for (const x of rows) {
      const start = x.unnamed ? '' : crewStart(cut, [x.handle, x.name]);
      x.crew = !!start;
      x.crewLead = !!start && start.startsWith('kit-lead');
      x.short = start ? crewShort(x.name, crewStart(cut, [x.name]) || start) : x.name;
    }
    for (let i = rows.length - 1; i >= 0; i--) if (rows[i].dismissed && rows[i].crew) rows.splice(i, 1);
    const rank = x => (x.attention === 'waiting' ? 0 : x.attention === 'ready' ? 1 : x.attention === 'relayed' ? 1.5 : x.attention === 'closable' ? 1.75 : x.status === 'busy' || x.status === 'watching' ? 2 : x.closed ? 4 : 3);
    // Ready sessions queue in the order they became ready, the first one on top.
    const readyAt = x => (x.attention === 'ready' ? this.readyAt.get(x.id) || x.since : 0);
    rows.sort((a, b) => rank(a) - rank(b) || readyAt(a) - readyAt(b) || b.since - a.since);
    return rows;
  }
}

module.exports = { SessionList, NOTE_MAX, NO_REMOVED_LIST };
