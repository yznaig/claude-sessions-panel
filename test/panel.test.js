// What the Sessions panel shows, driven through the real code. Run: npm test
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const path = require('path');
const { Harness, lines: L, words } = require('./harness');

const eq = assert.equal, same = assert.deepEqual;
const OPEN_KEY = 'claudeSessions.open';
const DISMISSED_KEY = 'claudeSessions.dismissed';
const H = 3600e3;

// Each test gets its own harness; `step` moves the clock past the sound throttle and refreshes.
function withHarness(name, opts, fn) {
  if (typeof opts === 'function') { fn = opts; opts = {}; }
  test(name, async () => {
    const h = new Harness(opts);
    h.step = (ms = 2000) => { h.advance(ms); return h.refresh(); };
    try { await fn(h); } finally { await h.cleanup(); }
  });
}

// ---- live sessions: running, ready, needs you --------------------------------

withHarness('first load: no ready for idle sessions and no sound for one already waiting', h => {
  h.session('b', { status: 'busy' }); h.session('w', { status: 'waiting' }); h.session('i');
  h.start();
  eq(h.row('b').status, 'busy'); eq(h.row('b').attention, null);
  eq(h.row('w').attention, 'waiting');
  eq(h.row('i').attention, null);
  same(h.takeSounds(), []);
});

withHarness('a turn ending turns a session green with a sound; a click clears it', async h => {
  const a = h.session('a', { status: 'busy' });
  h.start();
  a.set('idle'); h.step();
  eq(h.row('a').attention, 'ready'); same(h.takeSounds(), ['ready']);
  await h.send({ type: 'focus', id: a.id });
  eq(h.row('a').attention, null);
  eq(h.executed.at(-1)[0], 'claude-vscode.editor.open'); eq(h.executed.at(-1)[1], a.id);
});

// ---- ready sound tiers (e1215-16) ---------------------------------------------

withHarness('by default only a Desk and a sit-down ring when a reply is ready; needing you rings for every session', async h => {
  delete h.config['sound.readyFrom'];
  const desk = h.session('desk', { status: 'busy' }), sit = h.session('sit', { status: 'busy' });
  const builder = h.session('builder', { status: 'busy' }), mine = h.session('mine', { status: 'busy' });
  h.hive({ dir: 'role', from: 'desk-1', fromId: desk.id, workspace: h.proj, area: 'hire', role: 'desk' });
  h.hiveChild('sit-1', 'desk-1', { kind: 'sit-down', sessionId: sit.id });
  h.hiveChild('builder-1', 'desk-1', { kind: 'errand', sessionId: builder.id });
  h.start();
  builder.set('idle'); mine.set('idle'); h.step();
  same(h.takeSounds(), [], 'an errand and a session of your own go green quietly');
  eq(h.row('builder').attention, 'ready'); eq(h.row('mine').attention, 'ready');
  eq(h.row('builder').readySound, false);
  desk.set('idle'); h.step(); same(h.takeSounds(), ['ready'], 'the Desk');
  h.step(2000); sit.set('idle'); h.step(); same(h.takeSounds(), ['ready'], 'the sit-down');
  eq(h.row('sit').readySound, true);
  builder.set('waiting'); h.step(); same(h.takeSounds(), ['waiting'], 'a question for you rings whoever asks it');
});

withHarness('a row tagged from its menu rings the other way, kept until untagged', async h => {
  delete h.config['sound.readyFrom'];
  const mine = h.session('mine', { status: 'busy' }), desk = h.session('desk', { status: 'busy' });
  h.hive({ dir: 'role', from: 'desk-1', fromId: desk.id, workspace: h.proj, area: 'hire', role: 'desk' });
  h.start();
  await h.send({ type: 'readySound', id: mine.id }); await h.send({ type: 'readySound', id: desk.id });
  eq(h.row('mine').readySound, true); eq(h.row('mine').readySoundTagged, true);
  eq(h.row('desk').readySound, false); eq(h.row('desk').readySoundTagged, true);
  mine.set('idle'); h.step(); same(h.takeSounds(), ['ready']);
  h.step(2000); desk.set('idle'); h.step(); same(h.takeSounds(), [], 'the Desk tagged quiet');
  await h.send({ type: 'readySound', id: desk.id });
  eq(h.row('desk').readySound, true); eq(h.row('desk').readySoundTagged, false, 'back to its tier: no tag kept');
});

withHarness('a Desk or sit-down rings in a folder too; another filed session stays quiet', async h => {
  delete h.config['sound.readyFrom'];
  const desk = h.session('desk', { status: 'busy' }), other = h.session('other', { status: 'busy' });
  h.hive({ dir: 'role', from: 'desk-1', fromId: desk.id, workspace: h.proj, area: 'hire', role: 'desk' });
  h.start();
  h.answers.push('F'); await h.send({ type: 'newFolder', id: desk.id });
  await h.send({ type: 'move', id: other.id, folder: 'F' });
  eq(h.row('desk').folder, 'F'); eq(h.row('other').folder, 'F');
  await h.send({ type: 'readySound', id: other.id }); await h.send({ type: 'readySound', id: other.id }); // on, then back to its tier
  other.set('idle'); h.step(); same(h.takeSounds(), []);
  h.step(2000); desk.set('idle'); h.step(); same(h.takeSounds(), ['ready']);
});

withHarness('a sound that does not play says why, once, and the test command says what happened', async h => {
  h.start();
  h.soundExit = 1; h.soundErr = '#< CLIXML\r\n<Objs><S S="Error">Exception calling "PlaySync": Sound API only supports playing PCM wave files._x000D__x000A_</S></Objs>';
  await h.commands.get('claudeSessions.testSounds')();
  assert.ok(/a sound didn't play \(Exception calling "PlaySync": Sound API only supports playing PCM wave files\.\)/.test(h.warned[0]), h.warned[0]);
  assert.ok(/test sounds failed\. Ready: Exception/.test(h.warned.at(-1)));
  eq(h.warned.filter(w => /a sound didn't play/.test(w)).length, 1, 'said once');
  h.soundExit = 0; h.soundErr = '';
  await h.commands.get('claudeSessions.testSounds')();
  assert.ok(/Windows says it played both/.test(h.told.at(-1)));
});

withHarness('readyFrom "all" rings for every session', h => {
  const a = h.session('a', { status: 'busy' });
  h.start();
  a.set('idle'); h.step(); same(h.takeSounds(), ['ready']); eq(h.row('a').readySound, true);
});

withHarness("another window's session: its turn ending or needing you makes no sound here", h => {
  // Its own window sounds for it; a headless run in a temp folder (claude -p) is in no window and stays silent.
  const far = h.session('far', { status: 'busy', cwd: h.other });
  const tmp = h.session('tmp', { status: 'busy', cwd: '/tmp/filter-agent-x1' });
  const a = h.session('a', { status: 'busy' });
  h.start();
  far.set('idle'); tmp.set('idle'); h.step();
  same(h.takeSounds(), []); eq(h.row('far'), undefined); eq(h.row('tmp'), undefined);
  far.set('waiting'); h.step();
  same(h.takeSounds(), []);
  a.set('idle'); h.step();
  same(h.takeSounds(), ['ready'], 'this window\'s own session still sounds');
});

withHarness('needing you turns a session blue with a sound; running again clears it', h => {
  const a = h.session('a', { status: 'idle' });
  h.start();
  a.set('waiting', { waitingFor: 'Bash permission' }); h.step();
  eq(h.row('a').attention, 'waiting'); eq(h.row('a').waitingFor, 'Bash permission'); same(h.takeSounds(), ['waiting']);
  a.set('busy'); h.step();
  eq(h.row('a').attention, null); eq(h.row('a').status, 'busy');
});

withHarness('a session that appears already waiting after the first load sounds', h => {
  h.start();
  h.session('late', { status: 'waiting' }); h.step();
  same(h.takeSounds(), ['waiting']);
});

withHarness('titles: your title, else the generated one, else the registry name, else the id', h => {
  h.session('c', { transcript: [L.aiTitle('Generated'), L.customTitle('Mine')] });
  h.session('g', { transcript: [L.aiTitle('Generated')] });
  h.session('r', { regName: 'from-registry' });
  h.session('n', { regName: '' });
  h.start();
  eq(h.row('c').name, 'Mine'); eq(h.row('g').name, 'Generated'); eq(h.row('r').name, 'from-registry');
  eq(h.row('n').name, h.id('n').slice(0, 8));
  eq(h.row('c').repo, 'proj');
});

withHarness('this window shows its own sessions; All windows shows every one', h => {
  h.session('here'); h.session('there', { cwd: h.other });
  h.start();
  same(h.order(), ['here']);
  return h.send({ type: 'toggleAll' }).then(() => {
    same(h.order().sort(), ['here', 'there']); eq(h.state.showAll, true);
    h.restart(); eq(h.state.showAll, true);
  });
});

withHarness('a window with no folder shows every session', { noFolder: true }, h => {
  h.session('a'); h.session('b', { cwd: h.other });
  h.start();
  same(h.order().sort(), ['a', 'b']);
});

withHarness('order: needs you, ready (first ready on top), running, idle, closed', h => {
  const long = h.session('long', { status: 'busy', transcript: [L.user('go'), L.text(words(900))] });
  const quick = h.session('quick', { status: 'busy', transcript: [L.user('go'), L.text(words(20))] });
  h.session('wait', { status: 'waiting' }); h.session('run', { status: 'busy' }); h.session('idle');
  h.session('done', { transcript: [L.user('wrap'), L.skill('anything-left'), L.stamped('Good to close.', h.now)] });
  h.start();
  long.set('idle'); h.step();
  quick.set('idle'); h.step();
  same(h.order(), ['wait', 'long', 'quick', 'run', 'idle', 'done'], 'the longer reply was ready first, so it stays on top');
});

withHarness('order: a starred row joins the ready queue at the bottom, and the queue survives Reload Panel', async h => {
  const a = h.session('a', { status: 'busy' }); const s = h.session('s');
  h.start(); h.step();
  a.set('idle'); h.step();
  await h.send({ type: 'mark', id: s.id }); h.step();
  same(h.order(), ['a', 's'], 'starred after a turned green, though s went idle earlier');
  h.reload();
  same(h.order(), ['a', 's']);
});

withHarness('badge counts sessions that need you and unfiled ready ones', async h => {
  const a = h.session('a', { status: 'busy' }); h.session('w', { status: 'waiting' }); h.session('i');
  h.start();
  eq(h.badge, 1);
  a.set('idle'); h.step();
  eq(h.badge, 2);
  await h.send({ type: 'ack', id: a.id });
  eq(h.badge, 1);
});

// ---- the star ----------------------------------------------------------------

withHarness('star: marks an idle session green, clears on a second click or a row click', async h => {
  const a = h.session('a');
  h.start();
  await h.send({ type: 'mark', id: a.id });
  eq(h.row('a').attention, 'ready'); assert.ok(h.row('a').cost); eq(h.badge, 1); same(h.takeSounds(), []);
  h.step(); eq(h.row('a').attention, 'ready');
  await h.send({ type: 'mark', id: a.id }); eq(h.row('a').attention, null);
  await h.send({ type: 'mark', id: a.id }); await h.send({ type: 'focus', id: a.id }); eq(h.row('a').attention, null);
});

withHarness('star: ignored on sessions that need you, are running, or are not running', async h => {
  const w = h.session('w', { status: 'waiting' }); const b = h.session('b', { status: 'busy' }); const s = h.session('s');
  h.start();
  h.stop(); await s.end(); h.start();
  await h.send({ type: 'mark', id: w.id }); eq(h.row('w').attention, 'waiting');
  await h.send({ type: 'mark', id: b.id }); eq(h.row('b').attention, null);
  await h.send({ type: 'mark', id: s.id }); eq(h.row('s').attention, null); eq(h.row('s').status, 'offline');
});

// ---- watching a background command -------------------------------------------

withHarness('watching: done with its turn but a background command running; sorted with running, says what it watches', async h => {
  const a = h.session('a', { status: 'busy', background: true, transcript: [L.user('merge it'), L.background('t1', 'Poll deploy for d98af1fd'), L.started('t1')] });
  h.session('run', { status: 'busy' }); h.session('idle');
  await h.pause(100); // the background shell has started
  h.start();
  a.set('idle'); h.step();
  eq(h.row('a').status, 'watching'); eq(h.row('a').watchingFor, 'Poll deploy for d98af1fd');
  eq(h.row('a').attention, null, 'no green: it carries on by itself'); same(h.takeSounds(), []);
  same(h.order(), ['a', 'run', 'idle']);
  eq(h.snapshot().rows.find(r => r.id === a.id).state, 'watching');
});

withHarness('watching: Claude Code\'s own "shell" status counts, and a finished watch turns it green', h => {
  const s = h.session('s', { bg: true, status: 'busy' });
  h.start();
  s.set('shell'); h.step();
  eq(h.row('s').status, 'watching'); eq(h.row('s').watchingFor, ''); same(h.takeSounds(), []);
  s.set('idle'); h.step();
  eq(h.row('s').status, 'idle'); eq(h.row('s').attention, 'ready'); same(h.takeSounds(), ['ready']);
});

withHarness('watching: a reply to your prompt that starts a watch turns green; the turns it starts itself to check on it stay gray', async h => {
  const a = h.session('a', { status: 'busy', background: true, transcript: [L.said('why did it build up?', { at: h.now }), L.background('t1', 'Watch the extension host'), L.started('t1'), L.text('It built up because… Restart the host when you can; I am watching for it.')] });
  await h.pause(100); // the background shell has started
  h.start();
  a.set('idle'); h.step();
  eq(h.row('a').status, 'watching'); eq(h.row('a').attention, 'ready', 'green: it answered you'); same(h.takeSounds(), ['ready']);
  eq(h.row('a').watchingFor, 'Watch the extension host');
  // You read it; then its command finishes and wakes it: a turn of its own, which starts another watch.
  await h.send({ type: 'ack', id: a.id }); eq(h.row('a').attention, null);
  a.set('busy'); h.step();
  h.transcript('a', [L.notified('t1'), L.background('t2', 'Watch again'), L.started('t2'), L.text('Still not restarted; watching again.')]);
  a.set('idle'); h.step();
  eq(h.row('a').status, 'watching'); eq(h.row('a').attention, null, 'its own check-in: gray'); same(h.takeSounds(), []);
});

withHarness('rocks-push: an unread green reply shows running while the session works on its own, and ends green, watching', async h => {
  // rocks-push-1122, 11-22: it answered you and kept a command running (green), then the command
  // ended and woke it; that turn of its own cleared the unread green and it went back to watching gray
  // (fixed in 0.32.1). Since 0.39.0 (e1207-17) no row is green while it runs: it shows running, and
  // the unread reply is green again, quietly and in its old place in the queue, when the turn ends.
  const a = h.session('a', { status: 'busy', background: true, transcript: [L.said('yes 1-4', { at: h.now }), L.background('t1', 'Land the ticket edits'), L.started('t1'), L.text('Recorded all four; landing the edits.')] });
  const b = h.session('b', { status: 'busy', transcript: [L.said('and this', { at: h.now }), L.text('Done.')] });
  await h.pause(100);
  h.start();
  a.set('idle'); h.step();
  eq(h.row('a').attention, 'ready'); same(h.takeSounds(), ['ready']);
  b.set('idle'); h.step(); h.takeSounds();
  same(h.order(), ['a', 'b'], 'a turned green first');
  h.transcript('a', [L.notified('t1'), L.background('t2', 'Land again'), L.started('t2')]);
  a.set('busy'); h.step();
  eq(h.row('a').status, 'busy'); eq(h.row('a').attention, null, 'running, not green, while it works'); eq(h.row('a').unread, true);
  eq(h.badge, 1, 'only b counts while a runs');
  same(h.order(), ['b', 'a']);
  h.transcript('a', [L.text('Not landed yet; trying again.')]);
  a.set('idle'); h.step();
  eq(h.row('a').status, 'watching'); eq(h.row('a').attention, 'ready', 'green again, unread'); same(h.takeSounds(), [], 'no second sound');
  same(h.order(), ['a', 'b'], 'back in its place in the queue'); eq(h.badge, 2);
  // Your own next prompt is a new turn: that clears it as before.
  h.transcript('a', [L.said('thanks', { at: h.now + 60_000 })]);
  a.set('busy'); h.step();
  eq(h.row('a').attention, null, 'your new prompt clears it'); eq(h.row('a').unread, false);
  a.set('shell'); h.step();
  eq(h.row('a').attention, null, 'and it does not come back');
});

withHarness('an unread green reply shows running through a turn the session starts itself, and is green again when it goes idle', async h => {
  const a = h.session('a', { status: 'busy', transcript: [L.said('check it', { at: h.now }), L.text('Done; here is what I found.')] });
  h.start();
  a.set('idle'); h.step();
  eq(h.row('a').attention, 'ready'); same(h.takeSounds(), ['ready']);
  h.transcript('a', [L.notified('t9')]);
  a.set('busy'); h.step();
  eq(h.row('a').attention, null, 'running, not green'); eq(h.row('a').status, 'busy'); eq(h.badge, 0);
  eq(h.snapshot().rows.find(r => r.id === a.id).state, 'busy');
  a.set('idle'); h.step();
  eq(h.row('a').attention, 'ready'); same(h.takeSounds(), [], 'no second sound'); eq(h.badge, 1);
  // Opened while it runs: the unread mark goes; the turn's end is then a new reply, as for any row.
  h.transcript('a', [L.peer('one more thing', h.now)]);
  a.set('busy'); h.step();
  eq(h.row('a').unread, true);
  await h.send({ type: 'ack', id: a.id });
  eq(h.row('a').unread, false, 'opening it cleared it');
  a.set('idle'); h.step();
  eq(h.row('a').attention, 'ready'); same(h.takeSounds(), ['ready'], 'a new reply sounds');
});

withHarness('the kit crew never turns green: a peer turn, a wake, a watch; no sound, no badge; needs you still blue', async h => {
  const k = h.session('k', { regName: 'kit-lead-76', status: 'busy', transcript: [L.peer('Debrief from sub-session runner-builder-hv1207: landed', h.now)] });
  const b = h.session('b', { regName: 'runner-builder-ci1207', status: 'busy', transcript: [L.said('Wake: carry on the brief', { at: h.now }), L.text('Carrying on.')] });
  const t = h.session('t', { regName: 'runner-triage-1205d', status: 'busy' });
  const m = h.session('m', { regName: 'merges-deploys-1207', status: 'busy', transcript: [L.peer('merge it', h.now), L.text('Merged.')] });
  h.start();
  k.set('idle'); b.set('idle'); t.set('idle'); m.set('idle'); h.step();
  eq(h.row('k').attention, null); eq(h.row('b').attention, null); eq(h.row('t').attention, null);
  eq(h.row('m').attention, 'ready', 'not crew: green as before');
  same(h.takeSounds(), ['ready'], 'only the ordinary session sounds'); eq(h.badge, 1);
  t.set('waiting'); h.step();
  eq(h.row('t').attention, 'waiting', 'needs you: blue'); same(h.takeSounds(), ['waiting']); eq(h.badge, 2);
  t.set('busy'); h.step(); t.set('idle'); h.step();
  eq(h.row('t').attention, null); same(h.takeSounds(), []);
  // The star still marks one, which stays off the badge.
  await h.send({ type: 'mark', id: k.id });
  eq(h.row('k').attention, 'ready'); eq(h.badge, 1);
  h.step(); eq(h.row('k').attention, 'ready', 'a star stays');
  // Red, paused and ready to close stay as they are.
  h.hiveMark('b', 'done', { how: 'final debrief' }); h.step();
  eq(h.row('b').attention, 'closable');
});

withHarness('a session matching the crew list later loses its automatic green; title starts count too', async h => {
  const x = h.session('x', { regName: 'foo-1', status: 'busy', transcript: [L.said('go', { at: h.now }), L.text('Done.')] });
  h.start();
  x.set('idle'); h.step();
  eq(h.row('x').attention, 'ready');
  h.config.noRemovedList = ['foo-']; h.step();
  eq(h.row('x').attention, null); eq(h.row('x').crew, true); eq(h.badge, 0);
});

withHarness('crew rows carry their short name and whether they are a kit lead', h => {
  h.session('b', { regName: 'runner-builder-hv1207' }); h.session('t', { regName: 'runner-triage-1205d' });
  h.session('k', { regName: 'kit-lead-76' }); h.session('m', { regName: 'merges-deploys-1207' });
  h.start();
  eq(h.row('b').short, 'hv1207'); eq(h.row('b').crewLead, false);
  eq(h.row('t').short, 'triage-1205d');
  eq(h.row('k').short, 'kit-lead-76'); eq(h.row('k').crewLead, true);
  eq(h.row('m').crew, false); eq(h.row('m').short, h.row('m').name);
});

// ---- the Crew line (media/crew.js, layout C, e1207-18) ------------------------------------

test('crew fold: yours first, a crew row that needs you lifts among them, kit leads first under the line', () => {
  const { split, summary } = require('../media/crew');
  const R = (id, o = {}) => ({ id, crew: false, status: 'idle', attention: null, ...o });
  const rows = [
    R('tw', { crew: true, status: 'waiting', attention: 'waiting' }),
    R('mine-ready', { attention: 'ready' }),
    R('hv', { crew: true, status: 'busy' }),
    R('ci', { crew: true, status: 'watching' }),
    R('kl', { crew: true, crewLead: true }),
    R('a7d', { crew: true, attention: 'closable' }),
    R('b4g', { crew: true, status: 'asleep', attention: 'closable' }),
    R('a65', { crew: true, status: 'asleep', attention: 'paused' }),
    R('mine-idle'),
  ];
  const { mine, crew } = split(rows);
  same(mine.map(r => r.id), ['tw', 'mine-ready', 'mine-idle']);
  same(crew.map(r => r.id), ['kl', 'hv', 'ci', 'a7d', 'b4g', 'a65']);
  same(summary(crew), [[2, 'running', 'busy'], [2, 'ready to close', 'closable'], [1, 'paused', 'paused'], [1, 'idle', '']]);
  same(summary([R('a', { crew: true, attention: 'waiting' })]), [[1, 'needs you', 'waiting']]);
  same(summary([R('a', { attention: 'waiting' }), R('b', { attention: 'waiting' })])[0], [2, 'need you', 'waiting']);
  same(split([R('x')]).crew, [], 'no crew, no line');
});

withHarness("a session working in a git worktree of this window's repo is listed here", h => {
  // spec-face-1122, 11-22: its folder was a ticket worktree under ~/.claude/jobs, outside ~/hire,
  // so the HIRE window left it out. A worktree's .git file names the repo it belongs to.
  const wt = path.join(h.home, 'jobs/95f182d5/tmp/po');
  fs.mkdirSync(wt, { recursive: true });
  fs.writeFileSync(path.join(wt, '.git'), 'gitdir: ' + path.join(h.proj, 'docs/pass-off/.git/worktrees/po37') + '\n');
  const sub = path.join(wt, 'tickets'); fs.mkdirSync(sub);
  const far = path.join(h.home, 'jobs/other/tmp/po');
  fs.mkdirSync(far, { recursive: true });
  fs.writeFileSync(path.join(far, '.git'), 'gitdir: ' + path.join(h.other, '.git/worktrees/x') + '\n');
  h.session('wt', { cwd: wt }); h.session('deep', { cwd: sub }); h.session('far', { cwd: far });
  h.start();
  assert.ok(h.row('wt'), 'the worktree session is listed');
  assert.ok(h.row('deep'), 'a folder inside the worktree too');
  eq(h.row('far'), undefined, "another repo's worktree is not");
});

withHarness('watching: no green when the turn only launched the command, or another session started it', async h => {
  const p = h.session('p', { status: 'busy', background: true, transcript: [L.peer('Re-queue the runner jobs', h.now), L.background('t1', 'Poll the queue'), L.started('t1'), L.text('Re-queued; polling.')] });
  const q = h.session('q', { status: 'busy', background: true, transcript: [L.said('merge it', { at: h.now }), L.text('Merging.'), L.background('t1', 'Poll deploy'), L.started('t1')] });
  await h.pause(100);
  h.start();
  p.set('idle'); q.set('idle'); h.step();
  eq(h.row('p').status, 'watching'); eq(h.row('p').attention, null, 'a message from another session');
  eq(h.row('q').status, 'watching'); eq(h.row('q').attention, null, 'its words came before the command, which it carries on with');
  same(h.takeSounds(), []);
});

withHarness('watching: the label is the latest command still running; finished or refused ones drop out', h => {
  h.session('s', { status: 'shell', transcript: [
    L.background('t1', 'Wait for checks'), L.started('t1'),
    L.background('t2', 'Tail the log', 'Monitor'), L.started('t2', 'Monitor started (task b2, expires in 30m).'),
    L.background('t3', 'Refused one'), L.started('t3', 'Permission denied'),
  ] });
  h.start();
  eq(h.row('s').watchingFor, 'Tail the log');
  h.transcript('s', [L.notified('t2')]); h.step();
  eq(h.row('s').watchingFor, 'Wait for checks');
  h.transcript('s', [L.notified('t1', 'killed')]); h.step();
  eq(h.row('s').watchingFor, '');
});

withHarness('watching: the star is ignored, and the X asks first', async h => {
  const s = h.session('s', { status: 'shell' });
  h.start();
  await h.send({ type: 'mark', id: s.id }); eq(h.row('s').attention, null);
  h.confirm = undefined; await h.send({ type: 'dismiss', id: s.id });
  eq(h.asked.length, 1); assert.match(h.asked[0], /watching a background command/); eq(h.row('s').dismissed, false);
});

// ---- Removed -----------------------------------------------------------------

withHarness('remove and bring back', async h => {
  const a = h.session('a', { status: 'busy' });
  h.start(); a.set('idle'); h.step();
  await h.send({ type: 'dismiss', id: a.id });
  eq(h.row('a').dismissed, true); eq(h.row('a').attention, null); same(h.order(), []);
  await h.send({ type: 'restore', id: a.id });
  eq(h.row('a').dismissed, false); same(h.order(), ['a']);
});

withHarness('a removed session comes back on new activity, even after it left the Removed list', async h => {
  // Terminal sessions and a working one kept running: the X leaves them running.
  const a = h.session('a', { entrypoint: 'cli' }); const b = h.session('b', { entrypoint: 'cli' }); const c = h.session('c', { status: 'busy' });
  h.start();
  h.confirm = 'Remove, keep it running';
  for (const s of [a, b, c]) await h.send({ type: 'dismiss', id: s.id });
  h.step(13 * H);
  eq(h.row('a'), undefined, 'cleared from Removed after 12 hours');
  a.set('busy'); b.set('waiting'); c.set('idle'); h.step();
  same(h.order().sort(), ['a', 'b', 'c']);
});

withHarness('a kit crew session (builder, triage, kit lead) leaves no row in Removed; others do; the list is a setting', async h => {
  const b = h.session('b', { regName: 'runner-builder-a245' }); const t = h.session('t', { regName: 'Runner-Triage-1201q' });
  const k = h.session('k', { regName: 'kit-lead-36' }); const m = h.session('m', { regName: 'merges-deploys-1201' });
  h.start();
  for (const s of [b, t, k, m]) await h.send({ type: 'dismiss', id: s.id });
  same(h.state.rows.map(r => r.id), [m.id], 'only the ordinary session is in Removed');
  b.set('busy'); h.step();
  same(h.order(), ['b'], 'new activity still brings one back');
  h.config.noRemovedList = []; h.step();
  same(h.state.rows.filter(r => r.dismissed).map(r => r.id).sort(), [t.id, k.id, m.id].sort(), 'an empty list cuts none');
});

withHarness('right-click X: remove every ready-to-close crew session at once; one that took up work again, or not crew, stays', async h => {
  const names = { b: 'runner-builder-a1', t: 'runner-triage-1202a', k: 'kit-lead-40', w: 'runner-builder-a2', m: 'merges-deploys-1202' };
  const s = Object.fromEntries(Object.entries(names).map(([n, regName]) => [n, h.session(n, { regName })]));
  h.start();
  for (const n of ['b', 't', 'k', 'w', 'm']) h.hiveMark(n, 'done', { how: 'final debrief' });
  h.step();
  for (const n of ['b', 't', 'k', 'w', 'm']) eq(h.row(n).attention, 'closable', n);
  eq(h.row('b').crew, true); eq(h.row('m').crew, false);
  s.w.set('busy'); // picked up new work since the panel drew its menu
  await h.send({ type: 'dismissCrew', ids: ['b', 't', 'k', 'w', 'm'].map(n => s[n].id) });
  same(h.order().sort(), ['m', 'w'], 'the three cut, the busy builder and the ordinary session stay');
  eq(h.row('b'), undefined, 'not in Removed either');
});

withHarness('Removed clears after the configured hours', async h => {
  h.config.removedClearHours = 1;
  const a = h.session('a');
  h.start(); await h.send({ type: 'dismiss', id: a.id });
  h.step(0.5 * H); eq(h.row('a').dismissed, true);
  h.step(0.6 * H); eq(h.row('a'), undefined);
});

// ---- restart, reload, ending -------------------------------------------------

withHarness('restart: listed sessions come back, stopped ones as not running; Removed keeps only running ones', async h => {
  h.session('a'); const s = h.session('s'); const d = h.session('d', { entrypoint: 'cli' }); const x = h.session('x');
  h.start();
  await h.send({ type: 'dismiss', id: d.id }); await h.send({ type: 'dismiss', id: x.id });
  h.stop(); await s.end(); await x.end(); h.start();
  eq(h.row('a').status, 'idle');
  eq(h.row('s').status, 'offline'); eq(h.row('s').pid, null);
  eq(h.row('d').dismissed, true);
  eq(h.row('x'), undefined);
  await h.send({ type: 'focus', id: s.id });
  eq(h.executed.at(-1)[1], s.id);
  h.session('x'); h.step(); // resumed later: back on the list, not still removed
  eq(h.row('x').dismissed, false);
});

withHarness('a stopped session coming back to life turns into a live row', async h => {
  const s = h.session('s');
  h.start(); h.stop(); await s.end(); h.start();
  eq(h.row('s').status, 'offline');
  const again = h.session('s', { status: 'busy' }); h.step();
  eq(h.row('s').status, 'busy'); eq(h.rows.filter(r => r.id === again.id).length, 1);
});

withHarness('reload keeps green and blue marks and the Removed list', async h => {
  const a = h.session('a', { status: 'busy' }); const m = h.session('m'); const d = h.session('d');
  h.start(); a.set('idle'); h.step();
  await h.send({ type: 'mark', id: m.id }); await h.send({ type: 'dismiss', id: d.id }); await h.send({ type: 'toggleDismissed' });
  h.reload();
  eq(h.row('a').attention, 'ready'); eq(h.row('m').attention, 'ready'); eq(h.row('d').dismissed, true);
  eq(h.state.showDismissed, true);
  same(h.takeSounds(), ['ready'], 'no sound replayed by the reload');
});

withHarness('a session ended while VS Code runs leaves at once and is not saved', async h => {
  const e = h.session('e'); h.session('keep');
  h.start();
  await e.end(); h.step();
  eq(h.row('e'), undefined);
  h.step(31e3); h.restart();
  eq(h.row('e'), undefined); eq(h.row('keep').status, 'idle');
});

withHarness('a session ended just before VS Code closes still comes back after the restart', async h => {
  const e = h.session('e');
  h.start(); await e.end(); h.step(); h.restart();
  eq(h.row('e').status, 'offline');
});

// A background job's record as Claude Code's daemon keeps it (~/.claude/jobs/<first 8>/state.json).
function bgJob(h, name, { state = 'blocked', needs = 'ship it today?', at = h.now } = {}) {
  const id = h.id(name);
  const dir = path.join(h.home, '.claude/jobs', id.slice(0, 8));
  fs.mkdirSync(dir, { recursive: true });
  const transcript = path.join(h.home, '.claude/projects', h.proj.replace(/[^a-zA-Z0-9]/g, '-'), id + '.jsonl');
  fs.writeFileSync(path.join(dir, 'state.json'), JSON.stringify({ state, needs, sessionId: id, updatedAt: new Date(at).toISOString(), linkScanPath: transcript }));
  return transcript;
}

// `claude --bg --resume <id>` carries a session on under a new id: a new job whose transcript opens with
// a derived-from record naming the session it forked.
function resumedAs(h, name, from) {
  const transcript = bgJob(h, name, { state: 'working' });
  fs.mkdirSync(path.dirname(transcript), { recursive: true });
  fs.writeFileSync(transcript, [
    JSON.stringify({ type: 'custom-title', customTitle: from, sessionId: h.id(name) }),
    JSON.stringify({ type: 'derived-from', v: 1, sessionId: h.id(name), sessions: [{ type: 'claude_code_session', id: h.id('desk'), via: 'launch', started: h.id(from) }, { type: 'claude_code_session', id: h.id(from), via: 'fork' }] }),
    L.stamped('Carrying on.', h.now),
  ].join('\n') + '\n');
}

withHarness('a background session Claude Code retires while it waits on you stays listed, asleep and blue', async h => {
  const s = h.session('parkbg', { bg: true, transcript: [L.stamped('Two questions for you.', h.now), L.call('ask1', 'AskUserQuestion', { questions: [] })] });
  h.start();
  bgJob(h, 'parkbg', { needs: '#1 ship today? #2 replace #908?' });
  await s.end(); h.step(); h.step(31e3);
  const r = h.row('parkbg');
  eq(r.status, 'asleep'); eq(r.attention, 'waiting'); eq(r.waitingFor, '#1 ship today? #2 replace #908?');
  eq(r.canStop, false);
  eq(h.badge, 1, 'counts as needing you');
  h.restart();
  eq(h.row('parkbg').status, 'asleep', 'still there after VS Code restarts');
  eq(h.row('parkbg').attention, 'waiting');
});

withHarness('a retired background session that was carried on elsewhere leaves when it ends, like any session', async h => {
  const s = h.session('movedbg', { bg: true, transcript: [L.stamped('A question for you.', h.now)] });
  h.start();
  bgJob(h, 'movedbg');
  h.transcript('movedbg', [L.stamped('Done, thanks.', h.now + 5 * 60e3)]); // answered after the job blocked
  await s.end(); h.step(); h.step(31e3);
  eq(h.row('movedbg'), undefined);
});

withHarness('a background session Claude Code retires while idle stays listed, plain asleep', async h => {
  const s = h.session('donebg', { bg: true, transcript: [L.stamped('Waiting on the landing lock; will retry.', h.now)] });
  h.start();
  bgJob(h, 'donebg', { state: 'done', needs: '' });
  await s.end(); h.step(); h.step(31e3);
  const r = h.row('donebg');
  eq(r.status, 'asleep'); eq(r.attention, null, 'not blue: it asked you nothing'); eq(r.waitingFor, '');
  eq(r.retired, 'idle'); eq(h.badge, 0, 'not on the badge');
  eq(h.snapshot().rows.find(x => x.id === s.id).state, 'asleep');
  eq(h.snapshot().rows.find(x => x.id === s.id).retired, 'idle');
  h.restart();
  eq(h.row('donebg').status, 'asleep', 'still there after VS Code restarts');
  await h.send({ type: 'focus', id: s.id });
  eq(h.executed.at(-1)[0], 'claude-vscode.editor.open'); eq(h.executed.at(-1)[1], s.id, 'a click reopens it');
});

withHarness('a retired idle session that sent its final debrief shows ready to close, asleep', async h => {
  const s = h.session('kidsession', { bg: true, transcript: [L.stamped('Debrief sent.', h.now)] });
  h.start();
  bgJob(h, 'kidsession', { state: 'done', needs: '' });
  h.hiveMark('kidsession', 'done', { how: 'final debrief' });
  await s.end(); h.step(); h.step(31e3);
  eq(h.row('kidsession').status, 'asleep'); eq(h.row('kidsession').attention, 'closable');
});

withHarness('a background session stopped on purpose (claude stop, the hive\'s close) leaves when it ends', async h => {
  const s = h.session('stoppedbg', { bg: true, transcript: [L.stamped('All done.', h.now)] });
  h.start();
  bgJob(h, 'stoppedbg', { state: 'stopped', needs: '' });
  await s.end(); h.step(); h.step(31e3);
  eq(h.row('stoppedbg'), undefined);
});

withHarness('a retired background session whose last turn you interrupted (Esc) leaves when it ends', async h => {
  const s = h.session('escbg', { bg: true, transcript: [L.stamped('Working on it', h.now), L.user('[Request interrupted by user]')] });
  h.start();
  bgJob(h, 'escbg', { state: 'done', needs: '' });
  await s.end(); h.step(); h.step(31e3);
  eq(h.row('escbg'), undefined);
});

withHarness('a retired background session carried on as a new background job leaves; the new one is listed', async h => {
  const s = h.session('olddesk', { bg: true, transcript: [L.stamped('Waiting on a lock.', h.now)] });
  const q = h.session('parkq', { bg: true, transcript: [L.stamped('Ship today?', h.now), L.call('ask2', 'AskUserQuestion', { questions: [] })] });
  h.start();
  bgJob(h, 'olddesk', { state: 'done', needs: '' }); bgJob(h, 'parkq');
  await s.end(); await q.end(); h.step(); h.step(31e3);
  eq(h.row('olddesk').status, 'asleep'); eq(h.row('parkq').attention, 'waiting');
  resumedAs(h, 'newdesk', 'olddesk'); resumedAs(h, 'newq', 'parkq');
  const n = h.session('newdesk', { bg: true }); h.step(); h.step(31e3);
  eq(h.row('olddesk'), undefined, 'the resumed copy carries it on'); eq(h.row('newdesk').status, 'idle');
  eq(h.row('parkq'), undefined, 'a blue one resumed elsewhere goes too');
  h.restart(); eq(h.row('olddesk'), undefined); eq(n.id, h.id('newdesk'));
});

withHarness('old idle background jobs the panel was not listing do not come back', async h => {
  h.session('here');
  bgJob(h, 'olddone', { state: 'done', needs: '', at: h.now - 30 * 24 * H });
  h.start(); h.step(); h.restart();
  eq(h.row('olddone'), undefined);
});

withHarness('old blocked background jobs the panel was not listing do not come back', async h => {
  h.session('here');
  bgJob(h, 'oldbg', { at: h.now - 30 * 24 * H });
  h.start(); h.step();
  eq(h.row('oldbg'), undefined);
});

withHarness("another window's stopped sessions follow that window's saved list", h => {
  const id = h.id('far');
  h.globalState.update(OPEN_KEY, [{ id, cwd: h.other, name: 'far', since: h.now, startedAt: h.now }]);
  h.start();
  return h.send({ type: 'toggleAll' }).then(() => {
    eq(h.row('far').status, 'offline');
    h.globalState.update(OPEN_KEY, []); h.step();
    eq(h.row('far'), undefined);
  });
});

withHarness('first start after upgrading: recent stopped sessions rebuilt from the registry', h => {
  h.deadRecord('recent', { at: h.now - H });
  h.deadRecord('ancient', { at: h.now - 13 * H });
  h.deadRecord('gone', { at: h.now - H });
  h.globalState.update(DISMISSED_KEY, [h.id('gone')]); // before 0.7.0: bare ids
  h.start();
  eq(h.row('recent').status, 'offline'); eq(h.row('ancient'), undefined); eq(h.row('gone'), undefined);
});

// ---- Good to close -----------------------------------------------------------

const closing = h => [L.user('wrap up'), L.skill('anything-left'), L.stamped('**Good to close.** Nothing left.', h.now)];

withHarness('Good to close: shown as closed, no green, no sound', h => {
  const c = h.session('c', { status: 'busy', transcript: closing(h) });
  h.start(); c.set('idle'); h.step();
  eq(h.row('c').closed, true); eq(h.row('c').attention, null); same(h.takeSounds(), []);
});

withHarness('Good to close without the trail mod: moves to Removed two minutes later, and is not stopped', async h => {
  const c = h.session('c', { transcript: closing(h) });
  h.start();
  h.step(60e3); eq(h.row('c').dismissed, false);
  h.step(70e3); eq(h.row('c').dismissed, true);
  await h.pause(); assert.ok(c.alive(), 'auto-close stops it later, with all its checks');
});

withHarness('Good to close: moves to Removed once VS Code hides it', h => {
  const t = h.now;
  h.session('c', { transcript: closing(h) });
  h.trail('c', { shown: true, shownAt: t - 5000 });
  h.start(); eq(h.row('c').dismissed, false);
  h.trail('c', { shown: false, shownAt: t - 5000, hiddenAt: t + 1000 }); h.step();
  eq(h.row('c').dismissed, true);
});

withHarness('Good to close: moves to Removed once another session in the window is shown', h => {
  const t = h.now;
  h.session('c', { transcript: closing(h) }); h.session('o');
  h.trail('c', { shown: true, shownAt: t - 5000 });
  h.start(); eq(h.row('c').dismissed, false);
  h.trail('o', { shown: true, shownAt: t + 1000 }); h.step();
  eq(h.row('c').dismissed, true);
});

withHarness('Good to close: brought back by hand, it is not moved again', async h => {
  const c = h.session('c', { transcript: closing(h) });
  h.start(); h.step(3 * 60e3); eq(h.row('c').dismissed, true);
  await h.send({ type: 'restore', id: c.id }); h.step(3 * 60e3);
  eq(h.row('c').dismissed, false);
});

withHarness('Good to close: a new prompt reopens it', h => {
  h.session('c', { transcript: closing(h) });
  h.start(); eq(h.row('c').closed, true);
  h.transcript('c', [L.user('one more thing')]); h.step();
  eq(h.row('c').closed, false);
});

withHarness('a closed session that stopped is not saved for the restart', async h => {
  const c = h.session('c', { transcript: closing(h) });
  h.start(); h.stop(); await c.end(); h.start();
  eq(h.row('c'), undefined);
});

// ---- time estimates ----------------------------------------------------------

withHarness('time chip: final reply only, numbered items as decisions', h => {
  const big = h.session('big', { status: 'busy', transcript: [L.user('go'), L.text('Checking first. ' + words(400)), L.tool(), L.result(),
    L.text(words(920) + '\n\nDecisions for you:\n1. **One**\n2. **Two**\n   1. nested\n3. Three\n```\n4. in code\n```')] });
  const small = h.session('small', { status: 'busy', transcript: [L.user('fix'), L.tool(), L.result(), L.text(words(40)), L.side(words(5000))] });
  h.start(); eq(h.row('big').cost, null);
  big.set('idle'); small.set('idle'); h.step();
  const c = h.row('big').cost;
  eq(c.decisions, 3); eq(c.words, 936);
  assert.ok(Math.abs(c.readMinutes - 936 / 230) < 1e-9); eq(c.decideMinutes, 2.25); eq(c.minutes, c.readMinutes + c.decideMinutes);
  eq(h.row('small').cost.words, 40); eq(h.row('small').cost.decisions, 0);
});

withHarness('time chip: a new prompt starts a new reply', h => {
  const a = h.session('a', { status: 'busy', transcript: [L.user('one'), L.text(words(300))] });
  h.start(); a.set('idle'); h.step(); eq(h.row('a').cost.words, 300);
  h.transcript('a', [L.user('two'), L.text(words(10))]); a.set('busy'); h.step(); a.set('idle'); h.step();
  eq(h.row('a').cost.words, 10);
});

// ---- folders -----------------------------------------------------------------

withHarness('folders: create from a row, names checked, tab chosen per window', async h => {
  const a = h.session('a'); h.session('b');
  h.start();
  h.answers.push('Later'); await h.send({ type: 'newFolder', id: a.id });
  same(h.state.folders, ['Later']); eq(h.row('a').folder, 'Later'); eq(h.row('b').folder, '');
  h.answers.push('main'); await h.send({ type: 'newFolder' });
  h.answers.push('later'); await h.send({ type: 'newFolder' });
  same(h.state.folders, ['Later']); eq(h.refused.length, 2);
  h.answers.push('Work'); await h.send({ type: 'newFolder' });
  same(h.state.folders, ['Later', 'Work']); eq(h.state.viewFolder, 'Work');
  await h.send({ type: 'showFolder', folder: 'Later' }); h.restart();
  eq(h.state.viewFolder, 'Later');
});

withHarness('folders: a filed ready session is quiet and off the badge; needing you still counts', h => {
  const a = h.session('a', { status: 'busy' });
  h.start();
  h.answers.push('Later');
  return h.send({ type: 'newFolder', id: a.id }).then(() => {
    a.set('idle'); h.step();
    eq(h.row('a').attention, 'ready'); same(h.takeSounds(), []); eq(h.badge, 0);
    a.set('waiting'); h.step();
    same(h.takeSounds(), ['waiting']); eq(h.badge, 1);
  });
});

withHarness('folders: a filed session that ends stays, and moving it to Main keeps it there', async h => {
  const a = h.session('a');
  h.start();
  h.answers.push('Later'); await h.send({ type: 'newFolder', id: a.id });
  await a.end(); h.step(); h.step(31e3);
  eq(h.row('a').status, 'offline'); eq(h.row('a').folder, 'Later');
  await h.send({ type: 'move', id: a.id, folder: '' }); h.step(31e3);
  eq(h.row('a').folder, ''); eq(h.row('a').status, 'offline');
  h.restart(); eq(h.row('a').status, 'offline');
});

withHarness('folders: rename and delete', async h => {
  const a = h.session('a'); const b = h.session('b');
  h.start();
  h.answers.push('Later'); await h.send({ type: 'newFolder', id: a.id });
  await h.send({ type: 'move', id: b.id, folder: 'Later' });
  await h.send({ type: 'showFolder', folder: 'Later' });
  h.answers.push('Someday'); await h.send({ type: 'renameFolder', folder: 'Later' });
  same(h.state.folders, ['Someday']); eq(h.row('a').folder, 'Someday'); eq(h.state.viewFolder, 'Someday');
  h.confirm = undefined; await h.send({ type: 'deleteFolder', folder: 'Someday' });
  same(h.state.folders, ['Someday'], 'cancelled delete keeps it');
  h.confirm = 'Delete'; await h.send({ type: 'deleteFolder', folder: 'Someday' });
  same(h.state.folders, []); eq(h.row('a').folder, ''); eq(h.row('b').folder, ''); eq(h.state.viewFolder, '');
});

// ---- area folders (e1205-14..16): a folder files hive areas --------------------

// Ticks the areas named in `want` (and only those) in the Hive areas… pick.
const tick = want => items => items.filter(i => want.includes(i.label));

withHarness('area folders: a role in a ticked area, or a starter in one, files a session; others stay; your move wins', async h => {
  const b = h.session('local-stack-1', { status: 'busy' }); const kid = h.session('ls-helper'); h.session('plain'); const other = h.session('runner-x');
  h.start();
  h.hive({ dir: 'role', from: 'local-stack-1', fromId: b.id, workspace: h.proj, area: 'local-stack', role: 'builder' });
  h.hive({ dir: 'role', from: 'runner-x', fromId: other.id, workspace: h.proj, area: 'runner', role: 'builder' });
  h.hiveChild('ls-helper', 'local-stack-1');
  h.answers.push('Catalyst'); await h.send({ type: 'newFolder' });
  h.quickPick = tick(['local-stack']); await h.send({ type: 'folderAreas', folder: 'Catalyst' });
  const pick = h.quickPicks.at(-1);
  same(pick.items.map(i => i.label).sort(), ['local-stack', 'runner']); eq(pick.o.canPickMany, true);
  h.step();
  eq(h.row('local-stack-1').folder, 'Catalyst', 'its own role');
  eq(h.row('ls-helper').folder, 'Catalyst', 'started by a session working there');
  eq(h.row('plain').folder, ''); eq(h.row('runner-x').folder, '', 'an area the folder does not file');
  same(h.state.folderAreas, { Catalyst: ['local-stack (proj)'] });
  // Quiet like any folder: its ready is a dot on the tab, not a sound or the badge.
  b.set('idle'); h.step();
  eq(h.row('local-stack-1').attention, 'ready'); same(h.takeSounds(), []); eq(h.badge, 0);
  // Moved out by hand: it stays out.
  await h.send({ type: 'move', id: b.id, folder: '' }); h.step(); h.step();
  eq(h.row('local-stack-1').folder, '', 'your move wins');
  // A new session taking a role there later comes in by itself.
  const late = h.session('local-stack-2'); h.step();
  h.hive({ dir: 'role', from: 'local-stack-2', fromId: late.id, workspace: h.proj, area: 'Local-Stack', role: 'builder' });
  h.step();
  eq(h.row('local-stack-2').folder, 'Catalyst', 'the case of the area name does not count');
  h.restart();
  eq(h.row('local-stack-2').folder, 'Catalyst'); eq(h.row('local-stack-1').folder, '', 'kept through a restart');
});

withHarness('area folders: an area files into one folder; rename keeps it, delete drops it; same name in another workspace is another area', async h => {
  const a = h.session('a'); const c = h.session('c');
  h.start();
  h.hive({ dir: 'role', from: 'a', fromId: a.id, workspace: h.proj, area: 'docs', role: 'builder' });
  h.hive({ dir: 'role', from: 'c', fromId: c.id, workspace: h.other, area: 'docs', role: 'builder' });
  h.answers.push('One'); await h.send({ type: 'newFolder' });
  h.answers.push('Two'); await h.send({ type: 'newFolder' });
  h.quickPick = items => items.filter(i => i.a.workspace === h.proj); await h.send({ type: 'folderAreas', folder: 'One' });
  h.quickPick = items => items.filter(i => i.a.workspace === h.proj); await h.send({ type: 'folderAreas', folder: 'Two' });
  same(h.state.folderAreas, { One: [], Two: ['docs (proj)'] }, 'given to Two, taken from One');
  h.step(); eq(h.row('a').folder, 'Two'); eq(h.row('c').folder, '', 'docs in another workspace');
  h.answers.push('Docs'); await h.send({ type: 'renameFolder', folder: 'Two' });
  same(h.state.folderAreas.Docs, ['docs (proj)']);
  h.confirm = 'Delete'; await h.send({ type: 'deleteFolder', folder: 'Docs' });
  h.step(); eq(h.row('a').folder, ''); eq(h.state.folderAreas.Docs, undefined);
  h.quickPick = () => undefined; await h.send({ type: 'folderAreas', folder: 'One' });
  same(h.state.folderAreas, { One: [] }, 'a cancelled pick changes nothing');
});

withHarness('area folders: New folder from hive area names it after the area and files its sessions', async h => {
  h.start();
  await h.send({ type: 'newFolderFromArea' });
  assert.match(h.told.at(-1), /no hive areas yet/);
  const a = h.session('a');
  h.hive({ dir: 'role', from: 'a', fromId: a.id, workspace: h.proj, area: 'local-stack', role: 'builder' });
  h.step();
  h.quickPick = items => items[0]; h.answers.push('local-stack');
  await h.send({ type: 'newFolderFromArea' });
  same(h.state.folders, ['local-stack']); eq(h.state.viewFolder, 'local-stack');
  h.step(); eq(h.row('a').folder, 'local-stack');
});

withHarness('area folders: a new area is offered once; one there before the panel looked is not', async h => {
  const old = h.session('old'); const b = h.session('b');
  h.hive({ dir: 'role', from: 'old', fromId: old.id, workspace: h.proj, area: 'runner', role: 'kit-lead' });
  h.start(); h.step(); await h.pause(20);
  eq(h.told.filter(t => /new hive area/.test(t)).length, 0, 'areas from before are not offered');
  h.advance(60e3);
  h.hive({ dir: 'role', from: 'b', fromId: b.id, workspace: h.proj, area: 'local-stack', role: 'builder' });
  h.pick = 'Make folder'; h.answers.push('local-stack');
  h.step(); await h.until(() => h.state.folders.includes('local-stack'), 'the offered folder');
  assert.match(h.told.at(-1), /new hive area "local-stack" \(proj, b \(builder\)\)/);
  h.step(); eq(h.row('b').folder, 'local-stack'); eq(h.state.viewFolder, '', 'the view stays where you are');
  h.step(); await h.pause(20);
  eq(h.told.filter(t => /new hive area/.test(t)).length, 1, 'asked once');
  // Not this one: never asked again; the setting turns the offer off.
  h.advance(60e3); h.pick = 'Not this one';
  h.hive({ dir: 'role', from: 'b', fromId: b.id, workspace: h.proj, area: 'other', role: 'builder' });
  h.step(); await h.pause(20); h.step(); await h.pause(20);
  eq(h.told.filter(t => /new hive area/.test(t)).length, 2);
  h.config.offerAreaFolders = false; h.advance(60e3);
  h.hive({ dir: 'role', from: 'old', fromId: old.id, workspace: h.proj, area: 'third', role: 'builder' });
  h.step(); await h.pause(20);
  eq(h.told.filter(t => /new hive area/.test(t)).length, 2, 'off by the setting');
});

withHarness('folders: removing takes a session out; bringing it back puts it on Main', async h => {
  const a = h.session('a');
  h.start();
  h.answers.push('X'); await h.send({ type: 'newFolder', id: a.id });
  await h.send({ type: 'dismiss', id: a.id }); eq(h.row('a').folder, '');
  await h.send({ type: 'restore', id: a.id }); eq(h.row('a').folder, ''); eq(h.row('a').dismissed, false);
});

withHarness('folders: survive reload and restart, and stay through new activity', async h => {
  const a = h.session('a');
  h.start();
  h.answers.push('X'); await h.send({ type: 'newFolder', id: a.id });
  h.reload(); eq(h.row('a').folder, 'X');
  a.set('busy'); h.step(); a.set('idle'); h.step(); eq(h.row('a').folder, 'X');
  h.restart(); eq(h.row('a').folder, 'X');
});

withHarness("folders: a filed session's copy follows its title, and a closed one leaves", async h => {
  const a = h.session('a', { transcript: [L.aiTitle('Old')] }); const c = h.session('c', { transcript: closing(h) });
  h.start();
  h.answers.push('X'); await h.send({ type: 'newFolder', id: a.id }); await h.send({ type: 'move', id: c.id, folder: 'X' });
  h.transcript('a', [L.customTitle('New')]); h.step();
  h.stop(); await a.end(); await c.end(); h.start();
  eq(h.row('a').name, 'New'); eq(h.row('a').folder, 'X');
  eq(h.row('c'), undefined);
});

// ---- the snapshot read-sessions uses -----------------------------------------

withHarness('snapshot: the rows shown, with state and folder, never removed ones', async h => {
  const a = h.session('a', { status: 'busy' }); h.session('i'); const d = h.session('d'); const f = h.session('f');
  h.start(); a.set('idle'); h.step();
  await h.send({ type: 'dismiss', id: d.id });
  h.answers.push('Later'); await h.send({ type: 'newFolder', id: f.id });
  const snap = h.snapshot();
  const by = Object.fromEntries(snap.rows.map(r => [r.id.slice(h.prefix.length), r]));
  eq(by.a.state, 'ready'); eq(by.i.state, 'idle'); eq(by.d, undefined); eq(by.f.folder, 'Later'); eq(by.i.folder, undefined);
  same(snap.folders, [h.proj]);
});

// ---- Alt+Q history -----------------------------------------------------------

withHarness("Alt+Q: back to the session shown before this one, this window's only", async h => {
  const t = h.now;
  const a = h.session('a'); const b = h.session('b'); h.session('far', { cwd: h.other });
  h.trail('a', { shown: false, shownAt: t - 9000, hiddenAt: t - 5000 });
  h.trail('far', { shown: false, shownAt: t - 3000, hiddenAt: t - 2000 });
  h.trail('b', { shown: true, shownAt: t - 1000 });
  h.start();
  await h.commands.get('claudeSessions.goBack')();
  eq(h.executed.at(-1)[1], a.id);
  assert.notEqual(h.executed.at(-1)[1], b.id);
});

withHarness('Alt+Q walks Codex sessions too, in the order they were last on screen, each opened its own way', async h => {
  const t = h.now;
  const a = h.session('a'); const b = h.session('b');
  const c = h.codex('cx'); h.codex('far', { cwd: h.other });
  h.trail('a', { shown: false, shownAt: t - 9000, hiddenAt: t - 8000 });
  h.trail('b', { shown: true, shownAt: t - 1000 });
  h.codexSeen('cx', t - 5000); h.codexSeen('far', t - 2000);
  h.start();
  await h.commands.get('claudeSessions.goBack')();
  const [cmd, uri, editor] = h.executed.at(-1);
  same([cmd, String(uri), editor], ['vscode.openWith', `openai-codex://route/local/${c.id}`, 'chatgpt.conversationEditor'], 'the Codex one, not the other folder\'s');
  eq(h.codexSeenAt('cx'), t, 'what Alt+Q opens is the one on screen now');
  const tab = h.codexTab(c.id);
  h.tabGroups = [{ viewColumn: 1, isActive: true, activeTab: tab, tabs: [tab] }]; // VS Code shows its tab
  await h.commands.get('claudeSessions.goBack')();
  eq(h.executed.at(-1)[1], a.id, 'on to the Claude one before it');
  h.trail('a', { shown: true, shownAt: h.now + 500 }); h.now += 1000; // the session-trail mod hears it shown
  await h.commands.get('claudeSessions.goForward')();
  eq(String(h.executed.at(-1)[1]), `openai-codex://route/local/${c.id}`, 'and forward again');
  await h.commands.get('claudeSessions.goForward')();
  eq(h.executed.at(-1)[1], b.id);
});

withHarness('a Codex chat in the sidebar walks the same way', async h => {
  const t = h.now;
  h.session('a'); const b = h.session('b'); const c = h.codex('cx');
  h.config.preferredLocation = 'sidebar'; h.linkTaken = true;
  h.trail('a', { shown: true, shownAt: t - 1000 }); h.codexSeen('cx', t - 5000);
  h.trail('b', { shown: false, shownAt: t - 9000, hiddenAt: t - 8000 });
  h.start();
  await h.commands.get('claudeSessions.goBack')();
  same(h.links, [`vscode://openai.chatgpt/local/${c.id}`]);
  eq(h.codexSeenRec('cx').where, 'sidebar');
  await h.commands.get('claudeSessions.goBack')();
  eq(h.executed.at(-1)[1], b.id, 'the walk goes on from the sidebar chat: it is the one on screen');
});

withHarness('a Codex chat brought to the front, or opened from its row, is the one Alt+Q goes back from', async h => {
  const t = h.now;
  const a = h.session('a'); const c = h.codex('cx');
  h.trail('a', { shown: true, shownAt: t - 1000 });
  h.start();
  const tab = h.codexTab(c.id);
  h.tabGroups = [{ viewColumn: 1, isActive: true, activeTab: tab, tabs: [tab] }];
  h.tabsChanged();
  eq(h.codexSeenAt('cx'), t, 'its tab came to the front');
  h.now += 1000; h.tabsChanged();
  eq(h.codexSeenAt('cx'), t, 'a change to the tabs that brings nothing new to the front is no look');
  await h.commands.get('claudeSessions.goBack')();
  eq(h.executed.at(-1)[1], a.id, 'back from the Codex chat to the Claude one');
  tab.isActive = false; h.tabGroups[0].activeTab = null; h.tabsChanged(); h.trail('a', { shown: true, shownAt: h.now });
  h.now += 1000;
  await h.send({ type: 'focus', id: c.id });
  eq(h.codexSeenAt('cx'), h.now, 'opened from its row');
  tab.isActive = true; h.tabGroups[0].activeTab = tab; h.tabsChanged();
  await h.commands.get('claudeSessions.goBack')();
  eq(h.executed.at(-1)[1], a.id, 'and Alt+Q goes back from it');
});

withHarness('a Codex chat whose tab closed is history, not the one on screen', async h => {
  const t = h.now;
  const a = h.session('a'); const c = h.codex('cx');
  h.trail('a', { shown: true, shownAt: t - 3000 });
  h.start();
  const tab = h.codexTab(c.id);
  h.tabGroups = [{ viewColumn: 1, isActive: true, activeTab: tab, tabs: [tab] }]; h.tabsChanged();
  h.now += 1000; h.tabGroups = []; h.tabListeners.forEach(f => f({ closed: [tab] }));
  eq(h.codexSeenRec('cx').hiddenAt, h.now, 'closing its tab is noted');
  await h.commands.get('claudeSessions.goBack')();
  eq(String(h.executed.at(-1)[1]), `openai-codex://route/local/${c.id}`, 'back from the Claude one still on screen, to the closed chat');
});

withHarness('a Codex chat seen in another window is history here, not the one on screen', async h => {
  const t = h.now;
  const a = h.session('a'); const c = h.codex('there');
  h.trail('a', { shown: true, shownAt: t - 3000 });
  h.codexSeen('there', t - 500, { where: 'vscode', host: 1 });
  h.start();
  await h.commands.get('claudeSessions.goBack')();
  eq(String(h.executed.at(-1)[1]), `openai-codex://route/local/${c.id}`);
  h.codexSeen('there', h.now, { where: 'vscode', host: process.pid, hiddenAt: h.now }); // let go of, in this window
  h.trail('a', { shown: true, shownAt: h.now - 100 });
  const before = h.executed.length;
  await h.commands.get('claudeSessions.goBack')();
  eq(String(h.executed.at(-1)[1]), `openai-codex://route/local/${c.id}`, 'one VS Code let go of is not on screen either');
  assert.ok(h.executed.length > before);
});

withHarness('a window on its own Codex server walks past Codex chats it cannot open', async h => {
  const t = h.now;
  const a = h.session('a'); h.session('b'); h.codex('cx');
  h.trail('a', { shown: false, shownAt: t - 9000, hiddenAt: t - 8000 }); h.trail('b', { shown: true, shownAt: t - 1000 });
  h.codexSeen('cx', t - 5000);
  h.start();
  const old = h.windowCodex('/ext/openai.chatgpt/bin/codex');
  await h.commands.get('claudeSessions.goBack')();
  eq(h.executed.at(-1)[1], a.id);
  same(h.executed.filter(x => x[0] === 'vscode.openWith'), []);
  await old.end();
});

withHarness('Alt+A still asks the Claude session on screen when a Codex chat was looked at since', async h => {
  const a = h.session('a'); h.codex('cx');
  h.trail('a', { shown: true, shownAt: h.now - 1000 }); h.codexSeen('cx', h.now, { where: 'vscode', host: process.pid });
  h.start();
  h.selection = 'this line';
  await h.commands.get('claudeSessions.askAside')();
  eq(JSON.parse(fs.readFileSync(path.join(h.home, '.claude/side-fork/inbox', a.id + '.json'), 'utf8')).text, 'this line');
});

withHarness('folders changed by another window: tabs and filing agree in the very next update', async h => {
  const a = h.session('a');
  h.start();
  const entry = { id: a.id, cwd: h.proj, name: 'a', since: h.now, startedAt: h.now };
  h.globalState.update('claudeSessions.folders', { names: ['F'], filed: [[a.id, { folder: 'F', entry }]] });
  await h.send({ type: 'toggleDismissed' }); // any update, no refresh in between
  same(h.state.folders, ['F']); eq(h.row('a').folder, 'F');
  h.answers.push('f'); await h.send({ type: 'newFolder' });
  same(h.state.folders, ['F'], 'same name in another case refused');
});

// ---- the moon: away ----------------------------------------------------------

const awayFile = h => require('path').join(h.home, '.claude/sessions-panel/away.json');
const readJson = f => JSON.parse(require('fs').readFileSync(f, 'utf8'));

withHarness('moon: off by default; on writes away.json with when it went on', async h => {
  h.start();
  same(h.state.away, { away: false, since: null });
  await h.send({ type: 'toggleAway' });
  const a = readJson(awayFile(h));
  eq(a.away, true); eq(a.since, h.now); eq(a.sinceIso, new Date(h.now).toISOString()); eq(a.how, 'moon');
  same(h.state.away, { away: true, since: h.now });
  await h.send({ type: 'toggleAway' });
  eq(readJson(awayFile(h)).away, false); eq(h.state.away.away, false);
});

withHarness('moon: clicking a session or its star means you are back', async h => {
  const a = h.session('a');
  h.start();
  await h.send({ type: 'toggleAway' }); h.advance(8 * H);
  await h.send({ type: 'focus', id: a.id });
  const f = readJson(awayFile(h));
  eq(f.away, false); eq(f.how, 'clicked a session'); eq(f.changedAt, h.now);
  await h.send({ type: 'toggleAway' });
  await h.send({ type: 'mark', id: a.id });
  eq(readJson(awayFile(h)).away, false);
});

withHarness('moon: removing or folder moves do not count as coming back', async h => {
  const a = h.session('a');
  h.start();
  await h.send({ type: 'toggleAway' });
  await h.send({ type: 'dismiss', id: a.id }); await h.send({ type: 'restore', id: a.id });
  eq(readJson(awayFile(h)).away, true);
});

withHarness("moon: set in another window, it shows here on the next update", async h => {
  h.start();
  require('fs').mkdirSync(require('path').dirname(awayFile(h)), { recursive: true });
  require('fs').writeFileSync(awayFile(h), JSON.stringify({ away: true, since: 123 }));
  h.step();
  same(h.state.away, { away: true, since: 123 });
});

withHarness('moon: with an away mode of your own, it is that command\'s button and a click never ends it', async h => {
  const fs = require('fs'), path = require('path');
  const a = h.session('a');
  const log = path.join(h.home, 'calls'), cmd = path.join(h.home, 'away-cmd');
  fs.writeFileSync(cmd, `#!/bin/sh\necho "$@" >> '${log}'\n[ ! -e '${log}.fail' ] || { echo broken >&2; exit 1; }\n`, { mode: 0o755 });
  fs.mkdirSync(path.dirname(awayFile(h)), { recursive: true });
  const put = away => fs.writeFileSync(awayFile(h), JSON.stringify({ away, since: away ? 123 : null, command: [cmd, 'x'] }));
  const calls = async n => {
    for (let i = 0; i < 100 && (!fs.existsSync(log) || fs.readFileSync(log, 'utf8').trim().split('\n').length < n); i++) await new Promise(r => setTimeout(r, 20));
    return fs.readFileSync(log, 'utf8').trim().split('\n');
  };
  put(false); h.start();
  eq(h.state.away.onlyMoon, true, 'the tooltip says only the moon ends it');
  await h.send({ type: 'toggleAway' });
  same(await calls(1), ['x on --how moon']);
  eq(readJson(awayFile(h)).away, false, 'the panel leaves the file to the command');
  put(true);
  await h.send({ type: 'focus', id: a.id });
  same((await calls(2)).slice(1), ['x here --how click']);
  eq(readJson(awayFile(h)).away, true, 'still away');
  await h.send({ type: 'toggleAway' });
  same((await calls(3)).slice(2), ['x back --how moon']);
});

// ---- stopping sessions: the X and auto-close ---------------------------------

withHarness('X: removes an idle session and stops it, without asking; it comes back asleep', async h => {
  const a = h.session('a');
  h.start();
  await h.send({ type: 'dismiss', id: a.id });
  same(h.asked, []);
  await a.gone(); h.step();
  eq(h.row('a').dismissed, true); eq(h.row('a').status, 'asleep');
  await h.send({ type: 'restore', id: a.id });
  eq(h.row('a').dismissed, false); eq(h.row('a').status, 'asleep'); same(h.order(), ['a']);
  h.step(31e3); eq(h.row('a').status, 'asleep', 'stays listed, unlike a session that ended by itself');
});

withHarness('X: a working or waiting session asks first; cancel, keep running, or stop', async h => {
  const b = h.session('b', { status: 'busy' }); const w = h.session('w', { status: 'waiting' }); const k = h.session('k', { status: 'busy' });
  h.start();
  h.confirm = undefined; await h.send({ type: 'dismiss', id: b.id });
  eq(h.asked.length, 1); eq(h.row('b').dismissed, false);
  h.confirm = 'Remove, keep it running'; await h.send({ type: 'dismiss', id: k.id });
  eq(h.row('k').dismissed, true);
  h.confirm = 'Stop and remove'; await h.send({ type: 'dismiss', id: w.id });
  await w.gone(); h.step(); await h.pause();
  eq(h.row('w').dismissed, true); eq(h.row('w').status, 'asleep');
  assert.ok(b.alive()); assert.ok(k.alive());
});

withHarness('X: a terminal session is removed but left running', async h => {
  const t = h.session('t', { entrypoint: 'cli' });
  h.start(); await h.send({ type: 'dismiss', id: t.id }); h.step(); await h.pause();
  assert.ok(t.alive()); eq(h.row('t').dismissed, true); eq(h.row('t').status, 'idle');
});

withHarness('auto-close: a session quiet for 4 hours is stopped and stays where it is', async h => {
  const a = h.session('a'); const b = h.session('b'); const f = h.session('f'); h.session('w', { status: 'waiting' });
  h.start();
  h.answers.push('Later'); await h.send({ type: 'newFolder', id: f.id });
  h.step(3.9 * H); await h.pause(); assert.ok(a.alive());
  h.transcript('b', [L.user('still here')]);
  h.step(0.2 * H);
  await a.gone(); await f.gone(); h.step();
  eq(h.row('a').status, 'asleep'); eq(h.row('a').dismissed, false);
  eq(h.row('f').status, 'asleep'); eq(h.row('f').folder, 'Later');
  assert.ok(b.alive()); eq(h.row('b').status, 'idle');
  h.step(31e3); h.restart();
  eq(h.row('a').status, 'asleep'); eq(h.row('f').status, 'asleep'); eq(h.row('f').folder, 'Later');
});

withHarness('auto-close never stops a session working, needing you, kept running, with a background command or subagent, or in a terminal', async h => {
  const b = h.session('b', { status: 'busy' }); const w = h.session('w', { status: 'waiting' }); const k = h.session('k');
  const bg = h.session('bg', { background: true }); const sub = h.session('sub', { transcript: [L.user('start a background agent')] }); const t = h.session('t', { entrypoint: 'cli' });
  h.start();
  await h.send({ type: 'keep', id: k.id });
  eq(h.row('k').keep, true); eq(h.row('b').keep, false);
  for (let i = 0; i < 6; i++) { h.subagentWrite('sub'); h.step(H); }
  await h.pause();
  for (const s of [b, w, k, bg, sub, t]) assert.ok(s.alive(), s.id);
  h.restart(); eq(h.row('k').keep, true, 'the mark is saved');
  await h.send({ type: 'keep', id: k.id }); eq(h.row('k').keep, false);
  h.step(); await k.gone(); h.step();
  eq(h.row('k').status, 'asleep');
});

withHarness("auto-close keeps a sit-down's row until its final debrief", async h => {
  const sd = h.session('sd'); const er = h.session('er');
  h.hiveChild('sd', 'boss', { kind: 'sit-down', sessionId: h.id('sd') });
  h.hiveChild('er', 'boss', { kind: 'errand', sessionId: h.id('er') });
  h.start(); h.step(5 * H); await er.gone(); h.step();
  assert.ok(sd.alive(), 'a sit-down waiting for the user is not stopped'); eq(h.row('er').status, 'asleep');
  h.hiveMark('sd', 'done', { how: 'final debrief' });
  h.step(1.1 * H); await sd.gone(); h.step();
  eq(h.row('sd').status, 'asleep');
});

withHarness('auto-close never stops the holder of a lead role (desk, kit lead, operator); a builder role or a handed-on one does not count', async h => {
  const desk = h.session('desk'); const op = h.session('op'); const kl = h.session('kl');
  const old = h.session('old'); const bld = h.session('bld');
  h.hive({ dir: 'role', from: 'old', fromId: old.id, workspace: h.proj, area: 'hire', role: 'desk' });
  h.hive({ dir: 'role', from: 'desk', fromId: desk.id, workspace: h.proj, area: 'Hire', role: 'desk' });
  h.hive({ dir: 'role', from: 'op', fromId: op.id, workspace: h.proj, area: 'aws-move', role: 'operator' });
  h.hive({ dir: 'role', from: 'kl', fromId: kl.id, workspace: h.proj, area: 'runner', role: 'kit-lead' });
  h.hive({ dir: 'role', from: 'bld', fromId: bld.id, workspace: h.proj, area: 'runner-kit', role: 'builder-a' });
  h.start(); h.step(5 * H);
  await old.gone(); await bld.gone(); h.step();
  eq(h.row('old').status, 'asleep', 'the desk it handed on no longer keeps it up');
  eq(h.row('bld').status, 'asleep', 'a builder role is not a lead role');
  for (const s of [desk, op, kl]) assert.ok(s.alive(), s.id);
  h.step(10 * H); await h.pause();
  for (const s of [desk, op, kl]) assert.ok(s.alive(), s.id);
});

withHarness('auto-close: 0 hours turns it off', async h => {
  h.config.autoCloseHours = 0;
  const a = h.session('a');
  h.start(); h.step(10 * H); await h.pause();
  assert.ok(a.alive()); eq(h.row('a').status, 'idle');
});

withHarness("only this machine's sessions are stopped", async h => {
  const far = h.session('far', { pidDomain: 'linux:0000:pid:[1]' }); const near = h.session('near', { pidDomain: h.pidDomain });
  h.start(); h.step(5 * H);
  await near.gone(); h.step();
  eq(h.row('near').status, 'asleep'); assert.ok(far.alive());
  await h.send({ type: 'dismiss', id: far.id }); h.step(); await h.pause();
  assert.ok(far.alive()); eq(h.row('far').dismissed, true);
});

withHarness('X on a not-running session leaves alone whatever process now has its old pid', async h => {
  const other = h.session('other', { entrypoint: 'cli' });
  const id = h.id('old');
  require('fs').writeFileSync(require('path').join(h.config.sessionsDir, 'old.json'),
    JSON.stringify({ pid: other.pid, sessionId: id, cwd: h.proj, name: 'old', status: 'idle', startedAt: h.now, procStart: '1', entrypoint: 'claude-vscode' }));
  h.globalState.update(OPEN_KEY, [{ id, cwd: h.proj, name: 'old', since: h.now, startedAt: h.now }]);
  h.start(); eq(h.row('old').status, 'offline');
  await h.send({ type: 'dismiss', id }); h.step(5 * H); await h.pause();
  assert.ok(other.alive());
});

withHarness('an unread reply keeps its green mark and time while asleep; waking clears it', async h => {
  const a = h.session('a', { status: 'busy', transcript: [L.user('go'), L.text(words(460))] });
  h.start(); a.set('idle'); h.step(); h.takeSounds();
  h.step(4.1 * H); await a.gone(); h.step();
  eq(h.row('a').status, 'asleep'); eq(h.row('a').attention, 'ready'); eq(h.row('a').cost.words, 460); eq(h.badge, 1);
  same(h.takeSounds(), []);
  h.restart(); eq(h.row('a').attention, 'ready');
  await h.send({ type: 'focus', id: a.id });
  eq(h.executed.at(-1)[1], a.id); eq(h.row('a').attention, null);
});

withHarness('waking: clicking an asleep session reopens it, and its new process makes it live again', async h => {
  const a = h.session('a');
  h.start(); h.step(4.1 * H); await a.gone(); h.step();
  await h.send({ type: 'focus', id: a.id });
  eq(h.executed.at(-1)[0], 'claude-vscode.editor.open'); eq(h.executed.at(-1)[1], a.id);
  const again = h.session('a'); h.step();
  eq(h.row('a').status, 'idle'); eq(h.row('a').stopping, false); eq(h.rows.filter(r => r.id === a.id).length, 1);
  h.step(31e3); eq(h.row('a').status, 'idle', 'not stopped again straight away');
  await again.end(); h.step(); h.step(31e3);
  eq(h.row('a'), undefined, 'awake, it is an ordinary session again: ended on purpose, it leaves');
});

withHarness('snapshot: asleep sessions say so', async h => {
  const a = h.session('a');
  h.start(); h.step(4.1 * H); await a.gone(); h.step();
  eq(h.snapshot().rows.find(r => r.id === a.id).state, 'asleep');
});

withHarness('stop checks the pid is still the session: a reused pid is left alone', async h => {
  const other = h.session('other');
  const procs = require('../procs');
  eq(procs.stop({ ...other.rec, procStart: '1' }), false);
  eq(procs.stop({ ...other.rec, pidDomain: 'linux:0000:pid:[1]' }), false);
  assert.ok(other.alive());
  eq(procs.stop(other.rec), true);
  await other.gone();
});

withHarness('auto-close skips a session on screen; once hidden, it counts from then', async h => {
  const t = h.now;
  const a = h.session('a');
  h.trail('a', { shown: true, shownAt: t });
  h.start(); h.step(5 * H); await h.pause();
  assert.ok(a.alive(), 'on screen: stopping it would put an error banner in front of you');
  h.trail('a', { shown: false, shownAt: t, hiddenAt: h.now }); h.step(3 * H); await h.pause();
  assert.ok(a.alive());
  h.step(1.1 * H); await a.gone(); h.step();
  eq(h.row('a').status, 'asleep');
});

withHarness('auto-close needs the session-trail mod: without it the panel cannot tell what is on screen', { noTrail: true }, async h => {
  const a = h.session('a');
  h.start(); h.step(5 * H); await h.pause();
  assert.ok(a.alive()); eq(h.row('a').status, 'idle');
});

withHarness('X: asks if the session started working since the last look', async h => {
  const a = h.session('a');
  h.start();
  a.set('busy'); // no refresh in between
  h.confirm = undefined; await h.send({ type: 'dismiss', id: a.id });
  eq(h.asked.length, 1); eq(h.row('a').dismissed, false);
  await h.pause(); assert.ok(a.alive());
});

withHarness('a reply unread here stays green even when another window did the stopping', async h => {
  const a = h.session('a', { status: 'busy', transcript: [L.user('go'), L.text(words(50))] });
  h.start(); a.set('idle'); h.step();
  eq(h.row('a').attention, 'ready');
  // Another window, which never saw the turn end, stops it and records no unread reply.
  h.globalState.update('claudeSessions.asleep', [[a.id, { pid: a.pid, at: h.now, ready: false }]]);
  h.step(); await a.end(); h.step();
  eq(h.row('a').status, 'asleep'); eq(h.row('a').attention, 'ready');
});

withHarness('a process that ignores the stop is not signalled again for an hour', async h => {
  const a = h.session('a', { ignoresStop: true });
  h.start(); h.step(4.1 * H); await h.pause();
  eq(h.row('a').stopping, true); assert.ok(a.alive());
  h.step(61e3); h.step();
  eq(h.row('a').stopping, false, 'given up on for now');
  h.step(30 * 60e3); eq(h.row('a').stopping, false);
  h.step(31 * 60e3); eq(h.row('a').stopping, true, 'tried again after the hour');
});

withHarness("an asleep record outlasts a window that doesn't list the session yet", h => {
  const id = h.id('far');
  h.globalState.update('claudeSessions.asleep', [[id, { pid: 2 ** 22 - 9, at: h.now, ready: false }]]);
  h.start(); h.step();
  // The window that lists it saves its list a while later.
  h.globalState.update(OPEN_KEY, [{ id, cwd: h.other, name: 'far', since: h.now, startedAt: h.now }]);
  return h.send({ type: 'toggleAll' }).then(() => { h.step(); eq(h.row('far').status, 'asleep'); });
});

// ---- search ------------------------------------------------------------------

const DAY = 24 * H;
// A finished session on disk: a title, what you said, what Claude replied, files it touched.
function past(h, name, { title = name, you = [], claude = [], files = [], cwd, at, entry, uuid } = {}) {
  cwd = cwd || h.proj; at = at || h.now - DAY;
  const ls = [L.customTitle(title)];
  you.forEach((t, i) => {
    ls.push(L.said(t, { cwd, at, entry, uuid: i === 0 ? uuid : undefined }));
    if (claude[i]) ls.push(L.replied(claude[i], { cwd, at }));
  });
  for (const f of files) ls.push(L.edited(f));
  h.transcript(name, ls, cwd);
}

withHarness('search: a worktree session linked into the window\'s folder (e1210-30) is found once, at its real file', async h => {
  const wt = path.join(h.home, 'wt-linked');
  past(h, 'lnk', { title: 'Linked one', you: ['the walrus plan'], cwd: wt });
  const real = path.join(h.home, '.claude/projects', wt.replace(/[^a-zA-Z0-9]/g, '-'), h.id('lnk') + '.jsonl');
  fs.mkdirSync(projDir(h), { recursive: true });
  fs.symlinkSync(real, path.join(projDir(h), h.id('lnk') + '.jsonl'));
  h.start();
  same(await h.search('walrus'), ['Linked one']);
  eq(h.results.results.length, 1); eq(h.results.results[0].file, real);
});

withHarness('search: finds a session by its title, your words, Claude\'s reply, or a file it touched', async h => {
  past(h, 'a', { title: 'Moon placement', you: ['hello'] });
  past(h, 'b', { title: 'B', you: ['where should the ladder go'] });
  past(h, 'c', { title: 'C', you: ['go'], claude: ['the gizmo lives in the drawer'] });
  past(h, 'd', { title: 'D', you: ['go'], files: ['/repo/src/widget-frame.ts'] });
  h.start();
  same(await h.search('moon'), ['Moon placement']);
  same(await h.search('ladder'), ['B']);
  same(await h.search('gizmo'), ['C']);
  same(await h.search('widget-frame'), ['D']);
  const r = h.results.results[0];
  eq(r.id, h.id('d')); eq(r.where, 'file');
});

withHarness('search: title beats your words beats Claude\'s reply; every word beats one word repeated', async h => {
  past(h, 'reply', { title: 'R', you: ['go'], claude: ['zebra'] });
  past(h, 'said', { title: 'S', you: ['zebra'] });
  past(h, 'titled', { title: 'Zebra notes', you: ['go'] });
  past(h, 'one', { title: 'One', you: ['crane crane crane crane crane'] });
  past(h, 'both', { title: 'Both', you: ['crane and heron'] });
  h.start();
  same(await h.search('zebra'), ['Zebra notes', 'S', 'R']);
  same((await h.search('crane heron'))[0], 'Both');
});

withHarness('search: "quoted phrases" match as a whole; newer sessions first when equal', async h => {
  past(h, 'old', { title: 'Old', you: ['the red door'], at: h.now - 30 * DAY });
  past(h, 'new', { title: 'New', you: ['the red door'], at: h.now - DAY });
  past(h, 'apart', { title: 'Apart', you: ['red paint on the door'] });
  h.start();
  same(await h.search('"red door"'), ['New', 'Old']);
});

withHarness('search: the snippet shows the matching words, and who said them', async h => {
  past(h, 'a', { title: 'A', you: ['first a long preamble about nothing in particular, then: rotate the signing keys every quarter please'] });
  h.start();
  await h.search('signing keys');
  const r = h.results.results[0];
  eq(r.where, 'you');
  assert.ok(r.snippet.includes('rotate the signing keys'), r.snippet);
  same(r.marks.map(([s, e]) => r.snippet.slice(s, e).toLowerCase()).sort(), ['keys', 'signing']);
});

withHarness('search: leaves out throwaway runs, headless runs and subagents', async h => {
  past(h, 'real', { title: 'Real', you: ['find the walrus'] });
  past(h, 'tmp', { title: 'Tmp', you: ['find the walrus'], cwd: '/tmp/claude-1001/-home-x/abc/scratchpad/probe' });
  past(h, 'headless', { title: 'Headless', you: ['find the walrus'], entry: 'sdk-cli' });
  const sub = require('path').join(h.home, '.claude/projects', h.proj.replace(/[^a-zA-Z0-9]/g, '-'), h.id('real'), 'subagents');
  require('fs').mkdirSync(sub, { recursive: true });
  require('fs').writeFileSync(require('path').join(sub, 'agent-1.jsonl'), L.said('find the walrus', { cwd: h.proj }) + '\n');
  h.start();
  same(await h.search('walrus'), ['Real']);
});

withHarness('search: a fork and the session it came from show once for what they share, each for its own part', async h => {
  past(h, 'parent', { title: 'Parent', you: ['plan the otter migration', 'then the badger'] });
  past(h, 'fork', { title: 'Parent (fork)', you: ['plan the otter migration', 'and the mole'] });
  past(h, 'again', { title: 'Same words, another day', you: ['plan the otter migration'], at: h.now - 3 * DAY });
  h.start();
  eq((await h.search('otter')).length, 2, 'the fork pair once, the separate session too');
  same(await h.search('mole'), ['Parent (fork)']);
  same(await h.search('badger'), ['Parent']);
});

withHarness('search: new words in a session are found on the next search; the index is kept for the next start', async h => {
  past(h, 'a', { title: 'A', you: ['nothing yet'] });
  h.start();
  same(await h.search('pelican'), []);
  h.transcript('a', [L.said('now the pelican', { cwd: h.proj, at: h.now })]);
  same(await h.search('pelican'), ['A']);
  assert.ok(require('fs').existsSync(require('path').join(h.home, '.claude/sessions-panel/search-index.json')));
  h.restart();
  same(await h.search('pelican'), ['A']);
});

withHarness('search: this window only, or every session; results say which are running', async h => {
  past(h, 'here', { title: 'Here', you: ['the beacon'] });
  past(h, 'there', { title: 'There', you: ['the beacon'], cwd: h.other, at: h.now - 2 * DAY });
  h.session('here');
  h.start();
  same((await h.search('beacon', true)).sort(), ['Here', 'There']);
  same(await h.search('beacon', false), ['Here']);
  eq(h.results.results[0].status, 'idle');
  await h.send({ type: 'focus', id: h.id('there') });
  eq(h.executed.at(-1)[1], h.id('there'));
});

// ---- who started it (origins.js; the mod's origin.py decides) ----

// What origin.py keeps: { name: [who, mine, label] }, and a stand-in script that says how it was run.
function origins(h, map, body = 'import sys\nopen(sys.argv[0] + ".ran", "a").write(" ".join(sys.argv[1:]) + "\\n")\n') {
  const fs = require('fs'), path = require('path');
  const dir = path.join(h.home, '.claude/session-hive');
  fs.mkdirSync(dir, { recursive: true });
  const script = path.join(dir, 'origin.py');
  fs.writeFileSync(script, body);
  const sessions = Object.fromEntries(Object.entries(map).map(([n, [who, mine, label]]) => [h.id(n), { who, mine, label }]));
  fs.writeFileSync(path.join(dir, 'origins.json'), JSON.stringify({ format: 1, script, sessions }));
  return { dir, script };
}

withHarness('search: yours, sit-downs and Desks come before what a session started, each says who started it; the filter leaves the rest out', async h => {
  past(h, 'errand', { title: 'beacon-fix', you: ['beacon beacon beacon beacon'] });
  past(h, 'desk', { title: 'desk-9', you: ['the beacon'] });
  past(h, 'his', { title: 'Lamps', you: ['a word on the beacon'], at: h.now - 9 * DAY });
  past(h, 'new', { title: 'Unseen yet', you: ['beacon beacon'] });
  h.start();
  same((await h.search('beacon'))[0], 'beacon-fix', 'nothing known: by words alone');
  same(h.results.results.map(r => r.by), ['', '', '', '']);
  origins(h, { errand: ['errand', false, 'errand of desk-9'], desk: ['desk', true, 'Desk'], his: ['user', true, 'yours'] });
  const got = await h.search('beacon');
  same(got.slice(0, 2).sort(), ['Lamps', 'desk-9']); same(got.slice(2).sort(), ['Unseen yet', 'beacon-fix']);
  eq(h.results.results.find(r => r.title === 'beacon-fix').by, 'errand of desk-9');
  await h.send({ type: 'search', q: 'beacon', all: true, yours: true });
  same(h.results.results.map(r => r.title).sort(), ['Lamps', 'desk-9']); eq(h.results.yours, true);
});

withHarness('search: a session named by its exact title comes first whoever started it', async h => {
  past(h, 'errand', { title: 'runner-builder-12', you: ['go'] });
  past(h, 'plain', { title: 'beacon check', you: ['go'] });
  past(h, 'his', { title: 'Mine', you: ['what did runner-builder-12 do about the beacon check'] });
  h.start();
  origins(h, { errand: ['errand', false, 'errand'], plain: ['errand', false, 'errand'], his: ['user', true, 'yours'] });
  same((await h.search('runner-builder-12'))[0], 'runner-builder-12');
  same((await h.search('what did runner-builder-12 say'))[0], 'runner-builder-12');
  same((await h.search('beacon check'))[0], 'beacon check');
  same((await h.search('the beacon check please'))[0], 'Mine', 'a title of plain words inside a longer search is not a name');
});

withHarness('ask: Claude reads the best matches whoever started them', async h => {
  past(h, 'errand', { title: 'E', you: ['beacon beacon beacon'] });
  past(h, 'his', { title: 'H', you: ['a beacon'] });
  h.start();
  origins(h, { errand: ['errand', false, 'errand'], his: ['user', true, 'yours'] });
  h.askReply = { answer: 'x', sources: [{ session: 1, quote: 'beacon beacon' }] };
  same((await h.ask('beacon')).sources.map(s => s.title), ['E']);
});

withHarness('a session moved out of the history opens: put back first, by the script beside origin.py', async h => {
  const fs = require('fs'), path = require('path');
  past(h, 'gone', { title: 'Moved one', you: ['the walrus'] });
  const { dir } = origins(h, { gone: ['errand', false, 'errand'] });
  const own = path.join(projDir(h), h.id('gone') + '.jsonl');
  const moved = own.replace('/.claude/', '/.claude-moved/');
  fs.mkdirSync(path.dirname(moved), { recursive: true }); fs.renameSync(own, moved);
  h.config.searchFolders = [];                             // every ~/.claude*/projects, as installed
  fs.writeFileSync(path.join(dir, 'history.py'), `import os, sys\nassert sys.argv[1:] == ['back', '--to-open', '${h.id('gone')}']\nos.rename('${moved}', '${own}')\n`);
  h.start();
  await h.search('walrus');
  const r = h.results.results[0];
  eq(r.file, moved); eq(r.here, true);
  await h.send({ type: 'openResult', id: r.id, file: r.file });
  assert.ok(fs.existsSync(own)); eq(h.executed.at(-1)[1], h.id('gone')); eq(h.told.length, 0);
});

withHarness('a moved session that can\'t be put back is not opened: it says why and offers the transcript', async h => {
  const fs = require('fs'), path = require('path');
  past(h, 'gone', { title: 'Moved one', you: ['the walrus'] });
  const { dir } = origins(h, { gone: ['errand', false, 'errand'] });
  const own = path.join(projDir(h), h.id('gone') + '.jsonl');
  const moved = own.replace('/.claude/', '/.claude-moved/');
  fs.mkdirSync(path.dirname(moved), { recursive: true }); fs.renameSync(own, moved);
  fs.writeFileSync(path.join(dir, 'history.py'), 'import sys\nprint("0 put back")\nprint("FAILED a file is there already")\nsys.exit(1)\n');
  h.start();
  await h.search('walrus');
  const before = h.executed.length;
  h.pick = 'Open transcript';
  await h.send({ type: 'openResult', id: h.id('gone'), file: moved });
  eq(h.executed.length, before, 'no blank session opened');
  assert.ok(h.told[0].includes('a file is there already'), h.told[0]);
  eq(h.opened[0].uri.fsPath, moved);
});

// ---- ask Claude --------------------------------------------------------------

withHarness('ask: Claude gets the question and the best matches, and its answer links the sessions', async h => {
  past(h, 'moon', { title: 'Sessions panel folders', you: ['where should the moon go'], claude: ['One moon, top of panel'] });
  past(h, 'other', { title: 'Unrelated', you: ['lunch plans'] });
  h.start();
  h.askReply = { answer: 'One moon at the top of the panel.', sources: [{ session: 1, quote: 'One moon, top of panel' }] };
  const a = await h.ask('where did we put the moon');
  eq(a.state, 'done'); eq(a.text, 'One moon at the top of the panel.');
  same(a.sources.map(s => [s.id, s.title, s.quote]), [[h.id('moon'), 'Sessions panel folders', 'One moon, top of panel']]);
  assert.ok(h.askInput.includes('where did we put the moon'));
  assert.ok(h.askInput.includes('One moon, top of panel'));
  for (const flag of ['-p', '--no-session-persistence', '--output-format']) assert.ok(h.askArgs.includes(flag), flag);
});

withHarness('ask: nothing found, or claude failing, says so', async h => {
  past(h, 'a', { title: 'A', you: ['something'] });
  h.start();
  h.askReply = { answer: null, sources: [] };
  eq((await h.ask('something')).state, 'none');
  h.askExit = 1;
  const a = await h.ask('something');
  eq(a.state, 'error'); assert.ok(a.text);
});

withHarness('ask: a source number Claude made up is dropped', async h => {
  past(h, 'a', { title: 'A', you: ['the harbor'] });
  h.start();
  h.askReply = { answer: 'It was in A.', sources: [{ session: 1, quote: 'the harbor' }, { session: 9, quote: 'invented' }] };
  same((await h.ask('harbor')).sources.map(s => s.title), ['A']);
});

withHarness('search: a recent session edges out an older one that matches a little more', async h => {
  past(h, 'old', { title: 'Old', you: ['the kestrel'], claude: ['a kestrel'], at: h.now - 60 * DAY });
  past(h, 'new', { title: 'New', you: ['the kestrel'], at: h.now - DAY });
  h.start();
  same(await h.search('kestrel'), ['New', 'Old']);
});

withHarness("search: Claude's working notes before a tool call and subagent lines are not searched", async h => {
  h.transcript('a', [L.customTitle('A'), L.said('go', { cwd: h.proj }), L.replied('checking the flamingo first', { cwd: h.proj }), L.tool(), L.result(), L.replied('done', { cwd: h.proj })]);
  h.transcript('b', [L.customTitle('B'), L.said('go', { cwd: h.proj }), L.side('the flamingo is here')]);
  h.start();
  same(await h.search('flamingo'), []);
  same(await h.search('done'), ['A']);
});

withHarness('ask: a question in plain words sends Claude the passages about it, not the first "where"', async h => {
  past(h, 'moon', { title: 'Panel work', you: ['where should we start? and how long will it take', 'fine'],
    claude: ['Where to begin: the folders. And how: tabs. ' + words(300), 'Decided: one moon button at the top of the panel; clicking a session turns it off.'] });
  h.start();
  h.askReply = { answer: 'x', sources: [] };
  await h.ask('where did we decide to put the moon button and how does it turn off');
  assert.ok(h.askInput.includes('one moon button at the top of the panel'), 'the passage about the moon');
  same(require('../search').termsOf('where did we put the moon'), ['put', 'moon']);
  same(require('../search').termsOf('where and how'), ['where', 'and', 'how'], 'only common words: keep them');
});

withHarness('ask: two quotes from one session show it once', async h => {
  past(h, 'a', { title: 'A', you: ['the harbor'] });
  h.start();
  h.askReply = { answer: 'In A.', sources: [{ session: 1, quote: 'one' }, { session: 1, quote: 'two' }] };
  same((await h.ask('harbor')).sources.map(s => [s.title, s.quote]), [['A', 'one … two']]);
});

withHarness('search: a session run through slash commands is found by what you asked', async h => {
  h.transcript('slash', [L.customTitle('New pass'),
    L.said('<command-message>pass is running…</command-message>\n<command-name>/pass</command-name>\n<command-args>just got another message about the lighthouse</command-args>', { cwd: h.proj }),
    L.replied('On it.', { cwd: h.proj })]);
  h.start();
  same(await h.search('lighthouse'), ['New pass']);
  eq(h.results.results[0].where, 'you');
});

withHarness('search: a character split across a read boundary, or written in two halves, stays whole', async h => {
  const fs = require('fs'), path = require('path');
  h.transcript('a', [L.customTitle('A')]);
  const file = path.join(h.home, '.claude/projects', h.proj.replace(/[^a-zA-Z0-9]/g, '-'), h.id('a') + '.jsonl');
  // Tool output (not indexed) long enough that the next line's "é" sits across the 4 MB read boundary.
  const said = Buffer.from(L.said('my résumé draft', { cwd: h.proj }) + '\n');
  const e = said.indexOf(Buffer.from('é'));
  const shell = n => Buffer.from(JSON.stringify({ type: 'user', message: { content: [{ type: 'tool_result', content: 'x'.repeat(n) }] } }) + '\n');
  const n = (4 << 20) - fs.statSync(file).size - shell(0).length - e - 1;
  fs.appendFileSync(file, Buffer.concat([shell(n), said]));
  // And a line arriving in two writes, cut inside "ü".
  const bytes = Buffer.from(L.said('the müesli plan', { cwd: h.proj }) + '\n');
  const cut = bytes.indexOf(Buffer.from('ü')) + 1;
  fs.appendFileSync(file, bytes.subarray(0, cut));
  h.start();
  same(await h.search('résumé'), ['A']);
  fs.appendFileSync(file, bytes.subarray(cut));
  same(await h.search('müesli'), ['A']);
});

withHarness('search: a transcript rewritten in place is read again from the start', async h => {
  const fs = require('fs'), path = require('path');
  h.transcript('a', [L.customTitle('A'), L.said('the old words here', { cwd: h.proj })]);
  h.start();
  same(await h.search('old'), ['A']);
  const file = path.join(h.home, '.claude/projects', h.proj.replace(/[^a-zA-Z0-9]/g, '-'), h.id('a') + '.jsonl');
  fs.writeFileSync(file, [L.customTitle('B'), L.said('brand new words, longer than before', { cwd: h.proj })].join('\n') + '\n');
  same(await h.search('old'), []);
  same(await h.search('brand'), ['B']);
});

withHarness("search: a session from another Claude login or the Windows side offers its transcript instead", async h => {
  const fs = require('fs'), path = require('path');
  const other = path.join(h.home, '.claude-work/projects');
  h.config.searchFolders = [path.join(h.home, '.claude/projects'), other];
  const dir = path.join(other, 'p'); fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, 'far-away.jsonl'), [L.customTitle('Far'), L.said('the lighthouse', { cwd: h.other })].join('\n') + '\n');
  past(h, 'near', { title: 'Near', you: ['the lighthouse'] });
  h.start();
  await h.search('lighthouse');
  const far = h.results.results.find(r => r.title === 'Far'), near = h.results.results.find(r => r.title === 'Near');
  eq(far.here, false); eq(near.here, true);
  const before = h.executed.length;
  h.pick = 'Open transcript';
  await h.send({ type: 'openResult', id: far.id, file: far.file });
  eq(h.executed.length, before, 'not opened as a session'); eq(h.told.length, 1);
  eq(h.opened[0].uri.fsPath, far.file);
  await h.send({ type: 'openResult', id: near.id, file: near.file });
  eq(h.executed.at(-1)[1], near.id);
});

withHarness('ask: says it is working at once, and a second click while it works is ignored', async h => {
  past(h, 'a', { title: 'A', you: ['the harbor'] });
  h.start();
  h.askReply = { answer: 'In A.', sources: [{ session: 1, quote: 'the harbor' }] };
  require('fs').writeFileSync(require('path').join(h.home, 'ask-reply.json'), JSON.stringify({ body: h.askReply, exit: 0 }));
  const first = h.send({ type: 'ask', q: 'harbor', all: true });
  const second = h.send({ type: 'ask', q: 'harbor', all: true });
  await Promise.all([first, second]);
  const answers = h.posted.filter(m => m.type === 'answer');
  same(answers.map(a => a.state), ['working', 'done']);
  eq(answers[0].all, true);
});

withHarness('search: a title holding every word beats a long session full of them', async h => {
  past(h, 'long', { title: 'Runner work', you: Array.from({ length: 30 }, () => 'the lane cost check again, per lane'), claude: Array.from({ length: 30 }, () => 'cost per lane check done') });
  past(h, 'exact', { title: 'Cost per check by lane', you: ['go'] });
  h.start();
  same((await h.search('cost per check lane'))[0], 'Cost per check by lane');
});

withHarness('search: a rare word counts for more than a word most sessions use', async h => {
  for (const n of ['f1', 'f2', 'f3']) past(h, n, { title: n, you: ['an apple a day'] });
  past(h, 'common', { title: 'Common', you: ['apple apple apple'] });
  past(h, 'rare', { title: 'Rare', you: ['one quince'] });
  h.start();
  same((await h.search('apple quince'))[0], 'Rare');
});

withHarness('search: every word once beats one word everywhere', async h => {
  past(h, 'one', { title: 'Crane', you: ['crane crane crane crane'], claude: ['crane crane'] });
  past(h, 'both', { title: 'Birds', you: ['go'], claude: ['a crane and a heron'] });
  h.start();
  same((await h.search('crane heron'))[0], 'Birds');
});

withHarness('a row carries the name other sessions know it by, and keeps it once it stops', async h => {
  const a = h.session('a', { regName: 'proj-17', transcript: [L.aiTitle('Overnight ticket prep')] });
  h.start();
  eq(h.row('a').name, 'Overnight ticket prep'); eq(h.row('a').handle, 'proj-17');
  h.stop(); await a.end(); h.start();
  eq(h.row('a').status, 'offline'); eq(h.row('a').handle, 'proj-17');
});

// ---- background sessions (claude --bg): handed over on a click -------------

withHarness('a background session that is done: a click stops it there and opens it here', async h => {
  const a = h.session('a', { bg: true, slowStop: true, transcript: [L.user('go'), L.text('Done.')] });
  h.start();
  await h.send({ type: 'focus', id: a.id });
  same(h.bgCalls(), [], 'its folder is the window\'s: not moved');
  same(JSON.parse(require('fs').readFileSync(require('path').join(h.home, 'stop-args.json'), 'utf8')), ['stop', 'job-a']);
  assert.ok(!a.alive(), 'its background process is gone before the open');
  eq(h.executed.at(-1)[0], 'claude-vscode.editor.open'); eq(h.executed.at(-1)[1], a.id);
});

withHarness('a background session still working or waiting is left alone; you can watch it in a terminal', async h => {
  const b = h.session('b', { bg: true, status: 'busy' }); const w = h.session('w', { bg: true, status: 'waiting' });
  h.start();
  const before = h.executed.length;
  h.pick = undefined; await h.send({ type: 'focus', id: b.id });
  h.pick = 'Watch in terminal'; await h.send({ type: 'focus', id: w.id });
  await h.pause();
  assert.ok(b.alive()); assert.ok(w.alive());
  eq(h.executed.length, before, 'not opened'); eq(h.told.length, 2);
  eq(h.terminals.length, 1); same(h.terminals[0].sent, ['claude attach job-w']);
});

withHarness('a background session that will not stop is not opened twice', async h => {
  h.bgStopWorks = false;
  const a = h.session('a', { bg: true, transcript: [L.text('Done.')] });
  h.start();
  const before = h.executed.length;
  await h.send({ type: 'focus', id: a.id });
  assert.ok(a.alive()); eq(h.executed.length, before); eq(h.told.length, 1);
  assert.match(h.told[0], /couldn't stop/);
});

withHarness('a session started in VS Code opens as before, with no stop', async h => {
  const a = h.session('a');
  h.start();
  await h.send({ type: 'focus', id: a.id });
  assert.ok(!require('fs').existsSync(require('path').join(h.home, 'stop-args.json')));
  eq(h.executed.at(-1)[1], a.id);
});

// ---- a background session working in a git worktree: moved into the window's folder, then opened ----
// (decision e1123-25) Claude Code's VS Code panel opens only conversations saved under the window's folder.

// A git worktree of the window's folder, and a background session working in it, with the daemon's record.
function worktreeSession(h, name, opts = {}) {
  const wt = path.join(h.home, 'wt-' + name);
  fs.mkdirSync(wt, { recursive: true });
  fs.writeFileSync(path.join(wt, '.git'), `gitdir: ${opts.repo || h.proj}/.git/worktrees/${name}\n`);
  const s = h.session(name, { bg: true, cwd: wt, transcript: [L.said('go', { cwd: wt }), L.text('Over to you.'), J({ type: 'permission-mode', permissionMode: 'auto' })], ...opts });
  const dir = path.join(h.home, '.claude/jobs', s.id.slice(0, 8));
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, 'state.json'), J({ state: 'working', sessionId: s.id, name, respawnFlags: ['-n', name, '--model', 'opus'], providerEnv: { AWS_PROFILE: 'hire-dev', CLAUDE_BG_SESSION_CREDENTIAL: 'x' } }));
  return { s, wt };
}
const J = o => JSON.stringify(o);
// The window folder's project folder, where the direct open links a worktree session's conversation.
const projDir = h => path.join(h.home, '.claude/projects', h.proj.replace(/[^a-zA-Z0-9]/g, '-'));
// A link the filesystem refuses (in this test's home only): the copy (moveIn) is the fallback.
const blocked = new Set();
const realSymlink = fs.symlinkSync;
fs.symlinkSync = (target, link, ...rest) => {
  if ([...blocked].some(home => String(link).startsWith(home + path.sep))) { const e = new Error('EPERM: operation not permitted, symlink'); e.code = 'EPERM'; throw e; }
  return realSymlink(target, link, ...rest);
};
function blockLink(h) { blocked.add(h.home); }
const resumeNote = (h, id) => { try { return JSON.parse(fs.readFileSync(path.join(h.home, '.claude', 'session-hive', 'resume', id + '.json'), 'utf8')); } catch { return null; } };
const entered = wt => J({ type: 'worktree-state', worktreeSession: { originalCwd: '/x', worktreePath: wt, worktreeName: 'w' }, sessionId: 'x' });

// ---- the direct open (decision e1210-30): its conversation linked into the window's folder, opened under the same id ----

withHarness('a background session in a git worktree: a click links its conversation into the window\'s folder and opens it under the same id, with no copy and no wait', async h => {
  const { s: a, wt } = worktreeSession(h, 'wtdirect');
  h.transcript('wtdirect', [entered(wt)], wt);
  h.start();
  await h.send({ type: 'focus', id: a.id });
  same(h.bgCalls(), [], 'no copy started'); same(h.stopCalls(), ['job-wtdirect']); assert.ok(!a.alive());
  eq(h.executed.at(-1)[0], 'claude-vscode.editor.open'); eq(h.executed.at(-1)[1], a.id, 'the same id');
  const link = path.join(projDir(h), a.id + '.jsonl');
  assert.ok(fs.lstatSync(link).isSymbolicLink(), 'a link, not a copy');
  eq(fs.readlinkSync(link), path.join(h.home, '.claude/projects', wt.replace(/[^a-zA-Z0-9]/g, '-'), a.id + '.jsonl'));
  eq(resumeNote(h, a.id), null, 'idle and it re-enters its worktree on resume: no message at all');
  eq(h.told.length, 0);
});

withHarness('direct open: a session that was watching a command gets one note, which also says where its files are when it won\'t re-enter its worktree', async h => {
  const { s: a, wt } = worktreeSession(h, 'wtwatch', { status: 'shell' });
  h.start();
  await h.send({ type: 'focus', id: a.id });
  same(h.bgCalls(), []); eq(h.executed.at(-1)[1], a.id);
  const note = resumeNote(h, a.id);
  eq(note.watching, '', 'watching (the hive says "a background command")'); eq(note.movedFrom, wt, 'no worktree-state record: told where its files are');
});

withHarness('direct open: a watching session that re-enters its worktree gets only the watch note', async h => {
  const { s: a, wt } = worktreeSession(h, 'wtwatch2', { status: 'shell' });
  h.transcript('wtwatch2', [entered(wt)], wt);
  h.start();
  await h.send({ type: 'focus', id: a.id });
  const note = resumeNote(h, a.id);
  eq(note.watching, ''); eq(note.movedFrom, undefined);
});

withHarness('direct open: an asleep worktree session waiting on you opens under the same id with nothing to stop, and is told to ask again', async h => {
  const { s: a, wt } = worktreeSession(h, 'wtnap');
  h.transcript('wtnap', [entered(wt), L.call('ask5', 'AskUserQuestion', { questions: [] })], wt);
  h.start();
  fs.writeFileSync(path.join(h.home, '.claude/jobs', a.id.slice(0, 8), 'state.json'), J({ state: 'blocked', needs: 'ship today?', sessionId: a.id, name: 'wtnap',
    updatedAt: new Date(h.now).toISOString(), linkScanPath: path.join(h.home, '.claude/projects', wt.replace(/[^a-zA-Z0-9]/g, '-'), a.id + '.jsonl') }));
  await a.end(); h.step(); h.step(31e3);
  eq(h.row('wtnap').status, 'asleep');
  await h.send({ type: 'focus', id: a.id });
  same(h.bgCalls(), []); same(h.stopCalls(), []); eq(h.executed.at(-1)[1], a.id);
  const note = resumeNote(h, a.id);
  eq(note.waiting, 'ship today?'); eq(note.movedFrom, undefined); eq(note.watching, undefined);
});

// ---- a worktree of a repo nested in the window's folder: VS Code ignores the link ----
// (12-11: such a session was stopped and a blank session opened in its place) so it is moved in as a copy.

withHarness('a background session in a worktree of a repo nested in the window\'s folder is moved in as a copy, not linked and opened under its id', async h => {
  const nested = path.join(h.proj, 'docs', 'po');
  const { s: a, wt } = worktreeSession(h, 'wtnested', { repo: nested });
  h.transcript('wtnested', [entered(wt)], wt);
  h.bgReplies([{ out: 'backgrounded · job-wtncopy\n', exit: 0 }]);
  h.start();
  assert.ok(h.row('wtnested'), 'listed in the window that holds the nested repo');
  const clicked = h.send({ type: 'focus', id: a.id });
  await h.until(() => h.bgCalls().length === 1, 'the resume');
  const call = h.bgCalls()[0];
  eq(call.cwd, h.proj, 'resumed from the window\'s folder');
  same(call.args.slice(0, 3), ['--bg', '--resume', a.id]);
  assert.ok(!fs.existsSync(path.join(projDir(h), a.id + '.jsonl')), 'no link made');
  const b = h.session('wtncopy', { bg: true, status: 'busy', transcript: [
    J({ type: 'derived-from', v: 1, sessionId: h.id('wtncopy'), sessions: [{ type: 'claude_code_session', id: a.id, via: 'fork' }] }), L.user(call.args[10])] });
  const jd = path.join(h.home, '.claude/jobs', b.id.slice(0, 8));
  fs.mkdirSync(jd, { recursive: true });
  fs.writeFileSync(path.join(jd, 'state.json'), J({ state: 'working', sessionId: b.id, linkScanPath: path.join(projDir(h), b.id + '.jsonl') }));
  h.transcript('wtncopy', [L.text('Back again; over to you.')]); b.set('idle');
  await clicked;
  assert.ok(!h.executed.some(e => e[0] === 'claude-vscode.editor.open' && e[1] === a.id), 'the original id is never opened');
  eq(h.executed.at(-1)[0], 'claude-vscode.editor.open'); eq(h.executed.at(-1)[1], b.id, 'the copy opens');
  h.session('wtncopy');
  h.step(); h.step(31e3);
});

const move = require('../move');
withHarness('opensInPlace: a worktree of a window folder\'s own repo opens in place; one of a nested repo doesn\'t; a plain folder does', async h => {
  const own = worktreeSession(h, 'wtown').wt;
  const nested = worktreeSession(h, 'wtnest2', { repo: path.join(h.proj, 'docs', 'po') }).wt;
  eq(move.opensInPlace([h.proj], own), true);
  eq(move.opensInPlace([h.proj + '/'], own), true, 'a trailing slash on the folder');
  eq(move.opensInPlace([h.proj], nested), false);
  eq(move.opensInPlace([h.proj], h.proj), true);
  eq(move.opensInPlace([h.proj], ''), true);
});

// ---- the fallback: the link can't be made, so it is moved in as a copy (e1123-25) ----

withHarness('fallback: a worktree session whose conversation can\'t be linked is moved into the window\'s folder, then its copy opens', async h => {
  const { s: a, wt } = worktreeSession(h, 'wtmove');
  h.bgReplies([{ out: 'backgrounded · job-wtcopy\n', exit: 0 }]);
  blockLink(h);
  h.start();
  assert.ok(h.row('wtmove'), 'listed in its repo\'s window');
  const clicked = h.send({ type: 'focus', id: a.id });
  await h.until(() => h.bgCalls().length === 1, 'the resume');
  const call = h.bgCalls()[0];
  eq(call.cwd, h.proj, 'resumed from the window\'s folder');
  same(call.args.slice(0, 9), ['--bg', '--resume', a.id, '-n', 'wtmove', '--model', 'opus', '--permission-mode', 'auto']);
  eq(call.args[9], '--');
  assert.match(call.args[10], /moved this session \(wtmove\)/); assert.ok(call.args[10].includes(wt), 'told where its files are');
  eq(call.awsProfile, 'hire-dev');
  assert.ok(!a.alive(), 'the original was stopped before the copy started');
  // The copy starts, reads the note, and replies.
  const b = h.session('wtcopy', { bg: true, status: 'busy', transcript: [
    J({ type: 'derived-from', v: 1, sessionId: h.id('wtcopy'), sessions: [{ type: 'claude_code_session', id: a.id, via: 'fork' }] }), L.user(call.args[10])] });
  const jd = path.join(h.home, '.claude/jobs', b.id.slice(0, 8));
  fs.mkdirSync(jd, { recursive: true });
  fs.writeFileSync(path.join(jd, 'state.json'), J({ state: 'working', sessionId: b.id, linkScanPath: path.join(h.home, '.claude/projects', h.proj.replace(/[^a-zA-Z0-9]/g, '-'), b.id + '.jsonl') }));
  await h.pause(700);
  eq(h.executed.filter(x => x[0] === 'claude-vscode.editor.open').length, 0, 'not opened before the copy replies');
  h.transcript('wtcopy', [L.text('Hi again: I was on the glossary prep; over to you.')]); b.set('idle');
  await clicked;
  same(h.stopCalls(), ['job-wtmove', 'job-wtcopy']);
  assert.ok(!b.alive(), 'the copy was handed over too');
  eq(h.executed.at(-1)[0], 'claude-vscode.editor.open'); eq(h.executed.at(-1)[1], b.id);
  eq(h.told.length, 0);
  h.session('wtcopy'); // VS Code opened the copy: it runs here now, under the copy's id
  h.step(); h.step(31e3);
  eq(h.row('wtmove'), undefined, 'the original does not stay beside its copy');
  eq(h.row('wtcopy').status, 'idle', 'the copy is listed, open here');
});

withHarness('a moved session that was watching a command or waiting on you: its copy opens with the note to start again', async h => {
  const { s: a, wt } = worktreeSession(h, 'wtwait', { status: 'waiting' });
  h.transcript('wtwait', [L.call('ask3', 'AskUserQuestion', { questions: [] })], wt);
  fs.writeFileSync(path.join(h.home, '.claude/jobs', a.id.slice(0, 8), 'state.json'),
    J({ state: 'working', sessionId: a.id, needs: 'answer: ship today?', inFlight: { tasks: 0, queued: 0 }, respawnFlags: ['-n', 'wtwait'] }));
  h.bgReplies([{ out: 'backgrounded · job-wtcopy2', exit: 0 }]);
  blockLink(h);
  h.start();
  const clicked = h.send({ type: 'focus', id: a.id });
  await h.until(() => h.bgCalls().length === 1, 'the resume');
  assert.match(h.bgCalls()[0].args.at(-1), /waiting on the user \(answer: ship today\?\)/);
  const b = h.session('wtcopy2', { bg: true, transcript: [L.user(h.bgCalls()[0].args.at(-1)), L.text('Hi again; I asked whether to ship today.')] });
  await clicked;
  eq(h.executed.at(-1)[1], b.id);
  const note = JSON.parse(fs.readFileSync(path.join(h.home, '.claude', 'session-hive', 'resume', b.id + '.json'), 'utf8'));
  eq(note.waiting, 'answer: ship today?');
});

withHarness('a failed move leaves the session running where it was, and says so', async h => {
  const { s: a, wt } = worktreeSession(h, 'wtfail');
  h.bgReplies([{ out: 'Error: resume failed', exit: 1 }, { out: 'backgrounded · job-wtback', exit: 0 }]);
  blockLink(h);
  h.start();
  const before = h.executed.length;
  await h.send({ type: 'focus', id: a.id });
  const calls = h.bgCalls();
  eq(calls.length, 2); eq(calls[0].cwd, h.proj); eq(calls[1].cwd, wt, 'resumed back where it was');
  same(calls[1].args.slice(0, 3), ['--bg', '--resume', a.id]); assert.match(calls[1].args.at(-1), /that failed/);
  eq(h.executed.length, before, 'nothing opened');
  eq(h.told.length, 1); assert.match(h.told[0], /couldn't move "wtfail".*resumed where it was/);
});

withHarness('a worktree session that will not stop is left running and not moved', async h => {
  h.bgStopWorks = false;
  const { s: a } = worktreeSession(h, 'wtstuck');
  blockLink(h);
  h.start();
  const before = h.executed.length;
  await h.send({ type: 'focus', id: a.id });
  assert.ok(a.alive()); same(h.bgCalls(), []); eq(h.executed.length, before);
  eq(h.told.length, 1); assert.match(h.told[0], /couldn't be stopped to move it\. It is still running/);
});

withHarness('a moved copy that does not reply in time is left running, and you are told to click again', async h => {
  h.config.moveWaitSeconds = 1;
  const { s: a } = worktreeSession(h, 'wtslow');
  h.bgReplies([{ out: 'backgrounded · job-wtslow2', exit: 0 }]);
  blockLink(h);
  h.start();
  const before = h.executed.length;
  const clicked = h.send({ type: 'focus', id: a.id });
  await h.until(() => h.bgCalls().length === 1, 'the resume');
  await h.send({ type: 'focus', id: a.id }); // clicked again while it moves
  await clicked;
  eq(h.executed.length, before, 'neither click opened anything'); same(h.stopCalls(), ['job-wtslow']); eq(h.bgCalls().length, 1);
  eq(h.told.length, 1); assert.match(h.told[0], /hasn't replied yet\. Click it again/);
});

withHarness('an asleep background session in a git worktree (retired by Claude Code) is moved in with nothing to stop, then opened', async h => {
  const { s: a, wt } = worktreeSession(h, 'wtsleep');
  h.transcript('wtsleep', [L.call('ask4', 'AskUserQuestion', { questions: [] })], wt);
  blockLink(h);
  h.start();
  fs.writeFileSync(path.join(h.home, '.claude/jobs', a.id.slice(0, 8), 'state.json'), J({ state: 'blocked', needs: 'ship today?', sessionId: a.id, name: 'wtsleep',
    updatedAt: new Date(h.now).toISOString(), linkScanPath: path.join(h.home, '.claude/projects', wt.replace(/[^a-zA-Z0-9]/g, '-'), a.id + '.jsonl') }));
  await a.end(); h.step(); h.step(31e3);
  eq(h.row('wtsleep').status, 'asleep');
  h.bgReplies([{ out: 'backgrounded · job-wtwoke', exit: 0 }]);
  const clicked = h.send({ type: 'focus', id: a.id });
  await h.until(() => h.bgCalls().length === 1, 'the resume');
  eq(h.bgCalls()[0].cwd, h.proj); assert.match(h.bgCalls()[0].args.at(-1), /waiting on the user \(ship today\?\)/);
  const b = h.session('wtwoke', { bg: true, transcript: [L.user(h.bgCalls()[0].args.at(-1)), L.text('Hi again; I asked whether to ship today.')] });
  await clicked;
  same(h.stopCalls(), ['job-wtwoke'], 'only the copy is stopped, to hand it over');
  eq(h.executed.at(-1)[1], b.id);
});

withHarness('a background session whose conversation this window can\'t find is never stopped', async h => {
  const a = h.session('nofile', { bg: true }); // no transcript anywhere
  h.start();
  const before = h.executed.length;
  await h.send({ type: 'focus', id: a.id });
  await h.pause();
  assert.ok(a.alive()); same(h.stopCalls(), []); same(h.bgCalls(), []); eq(h.executed.length, before);
  assert.match(h.told[0], /can't be opened in this window/);
});

// ---- dot colors ----------------------------------------------------------------

withHarness('color: a dot colored by right-click stays through reload, restart, sleep and Removed; No color clears it', async h => {
  const a = h.session('a'); const b = h.session('b');
  h.start();
  eq(h.row('a').color, null);
  await h.send({ type: 'color', id: a.id, color: '#a8e6cf' });
  eq(h.row('a').color, '#a8e6cf'); eq(h.row('b').color, null);
  h.reload(); eq(h.row('a').color, '#a8e6cf');
  await h.send({ type: 'dismiss', id: a.id }); await a.gone(); h.step();
  eq(h.row('a').status, 'asleep'); eq(h.row('a').dismissed, true); eq(h.row('a').color, '#a8e6cf');
  await h.send({ type: 'restore', id: a.id }); eq(h.row('a').color, '#a8e6cf');
  h.step(31e3); h.restart(); eq(h.row('a').color, '#a8e6cf');
  await h.send({ type: 'color', id: a.id, color: null });
  eq(h.row('a').color, null);
});

withHarness('color: every window sees it, search results carry it, and anything not a color is refused', async h => {
  past(h, 'p', { title: 'Painted moon', you: ['hello'] });
  const a = h.session('a');
  h.start();
  h.globalState.update('claudeSessions.colors', [[a.id, '#b5d6a7'], [h.id('p'), '#c7b8f5']]);
  await h.send({ type: 'toggleDismissed' }); // another window's change, seen in the next update
  eq(h.row('a').color, '#b5d6a7');
  await h.search('painted');
  eq(h.results.results[0].color, '#c7b8f5');
  for (const bad of ['red', 'url(x)', '#12345', '#a8e6cf; background:red', 42, {}]) {
    await h.send({ type: 'color', id: a.id, color: bad });
    eq(h.row('a').color, '#b5d6a7', 'refused: ' + JSON.stringify(bad));
  }
  await h.send({ type: 'color', id: a.id, color: '#A1EDC7' });
  eq(h.row('a').color, '#a1edc7', 'saved the way the palette writes it, so the menu ticks it');
});

// ---- notes under a session ------------------------------------------------------

withHarness('note: typed under the row, it stays through reload, restart, sleep and Removed; empty removes it', async h => {
  const a = h.session('a'); h.session('b');
  h.start();
  eq(h.row('a').note, '');
  await h.send({ type: 'note', id: a.id, text: '  waiting on\nreview  ' });
  eq(h.row('a').note, 'waiting on review', 'one line, trimmed'); eq(h.row('b').note, '');
  eq(h.snapshot().rows.find(r => r.id === a.id).note, 'waiting on review', 'read-sessions sees it');
  eq('note' in h.snapshot().rows.find(r => r.id === h.id('b')), false);
  h.reload(); eq(h.row('a').note, 'waiting on review');
  await h.send({ type: 'dismiss', id: a.id }); await a.gone(); h.step();
  eq(h.row('a').status, 'asleep'); eq(h.row('a').dismissed, true); eq(h.row('a').note, 'waiting on review');
  await h.send({ type: 'restore', id: a.id }); eq(h.row('a').note, 'waiting on review');
  h.step(31e3); h.restart(); eq(h.row('a').note, 'waiting on review');
  await h.send({ type: 'note', id: a.id, text: 'pricing answered' });
  eq(h.row('a').note, 'pricing answered');
  await h.send({ type: 'note', id: a.id, text: '' });
  eq(h.row('a').note, '', 'Remove note, or an empty box');
});

withHarness('note: every window sees it, it is capped at 200 characters, and anything not text is refused', async h => {
  const a = h.session('a');
  h.start();
  h.globalState.update('claudeSessions.notes', [[a.id, 'from another window']]);
  await h.send({ type: 'toggleDismissed' }); // another window's change, seen in the next update
  eq(h.row('a').note, 'from another window');
  for (const bad of [42, {}, null, ['x']]) {
    await h.send({ type: 'note', id: a.id, text: bad });
    eq(h.row('a').note, 'from another window', 'refused: ' + JSON.stringify(bad));
  }
  await h.send({ type: 'note', id: a.id, text: 'x'.repeat(250) });
  eq(h.row('a').note.length, 200);
});

// ---- the one-line recap: ASKED / NOW, by a small model after each turn ---------------

const { readRecap } = require('../recap');
const RECAP = JSON.stringify({ asked: 'Fix the walk recorder dropping the last screenshot', now: 'Merged into the Desk\'s branch; good to close' });

withHarness('recap: written after a turn ends from what it was asked and its reply, kept, and not rewritten until a new turn', async h => {
  h.config.recaps = true; h.recapReply(RECAP);
  const a = h.session('a', { transcript: [L.said('Fix the walk recorder: it drops the last screenshot'), L.text('Fixed it and merged into the Desk branch.')] });
  h.session('quiet'); // no transcript: nothing to recap
  h.start(); await h.recapsDone();
  same(h.row('a').recap, { asked: 'Fix the walk recorder dropping the last screenshot', now: 'Merged into the Desk\'s branch; good to close' });
  eq(h.row('quiet').recap, null);
  const calls = h.recapCalls();
  eq(calls.length, 1, 'one call');
  assert.match(calls[0], /Fix the walk recorder: it drops the last screenshot/);
  assert.match(calls[0], /Fixed it and merged into the Desk branch\./);
  assert.match(calls[0], /Session name: a/);
  const args = JSON.parse(fs.readFileSync(path.join(h.home, 'recap-args.json'), 'utf8'));
  eq(args[args.indexOf('--model') + 1], 'haiku', 'Haiku by default'); eq(args[args.indexOf('--tools') + 1], '', 'no tools');
  eq(h.snapshot().rows.find(r => r.id === a.id).asked, 'Fix the walk recorder dropping the last screenshot', 'read-sessions sees it');
  h.step(); h.step(60e3); await h.recapsDone();
  eq(h.recapCalls().length, 1, 'nothing new: no new call');
  // A new turn: running, it waits; once it ends, a fresh recap.
  h.transcript('a', [L.said('now open the PR', { at: h.now })]); a.set('busy'); h.step(); await h.recapsDone();
  eq(h.recapCalls().length, 1, 'not while it is running');
  h.recapReply(JSON.stringify({ asked: 'Fix the walk recorder and open its PR', now: 'PR open; waiting on checks' }));
  h.transcript('a', [L.text('PR #12 is open.')]); a.set('idle'); h.step(); await h.recapsDone();
  eq(h.recapCalls().length, 2);
  assert.match(h.recapCalls()[1], /now open the PR/, 'the latest request goes in');
  eq(h.row('a').recap.now, 'PR open; waiting on checks');
  h.restart(); eq(h.row('a').recap.now, 'PR open; waiting on checks', 'kept through a restart');
});

withHarness('recap: a message from another session counts as a request; one model call at a time', async h => {
  h.config.recaps = true; h.recapReply(RECAP);
  h.session('s', { transcript: [L.peer('Please re-queue the flaky runner jobs', h.now, 'desk-24'), L.text('Re-queued 3.')] });
  h.session('t', { transcript: [L.said('Sort the failures'), L.text('Sorted.')] });
  h.session('u', { transcript: [L.said('Check the deploy'), L.text('Deployed.')] });
  h.start(); await h.recapsDone();
  eq(h.recapCalls().length, 3);
  assert.match(h.recapCalls().find(c => /Session name: s/.test(c)), /\(message from session desk-24\) Please re-queue the flaky runner jobs/);
  for (const n of ['s', 't', 'u']) assert.ok(h.row(n).recap, n + ' has its line');
});

withHarness('recap: a failed or unreadable answer leaves no line and is not retried on every look; off in settings, no calls', async h => {
  h.config.recaps = true; h.recapReply('', 1);
  h.session('a', { transcript: [L.said('Do the thing'), L.text('Done.')] });
  h.start(); await h.recapsDone();
  eq(h.row('a').recap, null); eq(h.recapCalls().length, 1);
  h.recapReply('Sure! Here is a summary of the session.');
  h.step(); h.step(); await h.recapsDone();
  eq(h.recapCalls().length, 1, 'not again within ten minutes');
  h.step(11 * 60e3); await h.recapsDone();
  eq(h.recapCalls().length, 2, 'tried again later'); eq(h.row('a').recap, null, 'prose without JSON: no line');
  h.config.recaps = false; h.recapReply(RECAP);
  h.step(11 * 60e3); await h.recapsDone();
  eq(h.recapCalls().length, 2, 'off: no calls');
});

test('recap: the answer is read leniently and cut to one short line', () => {
  same(readRecap('Here you go:\n{"asked": "Ship it", "now": "Shipped"}\nThanks'), { asked: 'Ship it', now: 'Shipped' });
  same(readRecap(JSON.stringify({ asked: '  two\nlines ', now: '"quoted"' })), { asked: 'two lines', now: 'quoted' });
  eq(readRecap('{"asked": "x".repeat(3)}'), null);
  eq(readRecap('{"asked": 1, "now": "y"}'), null);
  eq(readRecap('no json'), null);
  eq(readRecap(JSON.stringify({ asked: 'a'.repeat(300), now: 'b' })).asked.length, 120);
});

// ---- claude.ai connectors that failed to load (0.58.0, e1220-47) -----------------
// Real transcripts, cut to their mcp_instructions_delta lines and one turn time a minute
// (test/fixtures/connectors): desk-169 (d6b1f1dc, lost all at its VS Code move 22:26:21, back after a
// restart 23:01:26), a fresh VS Code session (60a5842f), a moved session that lost only claude-artifacts
// (866f35b5), one that lost all and got them back 12 s later (fee9b85e), and one that lost two for 7 s (caadc7fb).
const CONNECTORS = path.join(__dirname, 'fixtures', 'connectors');
const fixture = name => fs.readFileSync(path.join(CONNECTORS, name + '.jsonl'), 'utf8').trim().split('\n');
const stampOf = l => Date.parse(JSON.parse(l).timestamp);
const LOST_TOLD = /^Claude Sessions: "desk": connectors failed to load; reopen to retry\./;
const DESK169_LOST = Date.parse('2026-12-20T22:26:21.135Z'), DESK169_BACK = Date.parse('2026-12-20T23:01:26.956Z');

withHarness('desk-169: its connectors failed to load, so its row says so and one warning tells how to reopen it, until they load again', { now: DESK169_LOST - 40e3 }, async h => {
  const ls = fixture('desk-169-lost');
  const desk = h.session('desk', { transcript: ls.filter(l => stampOf(l) < DESK169_LOST) });
  h.start();
  eq(h.row('desk').connectorsLost, 0, 'loaded at first');
  h.transcript('desk', ls.filter(l => stampOf(l) >= DESK169_LOST && stampOf(l) <= DESK169_LOST + 10e3));
  h.advance(10e3 + 40e3); h.refresh();
  eq(h.row('desk').connectorsLost, 0, 'not within 30 s of the removal: one that reconnects comes back by then');
  h.advance(25e3); h.refresh();
  eq(h.row('desk').connectorsLost, DESK169_LOST);
  eq(h.warned.filter(w => LOST_TOLD.test(w)).length, 1);
  assert.ok(/Put it to sleep, then click it to wake it\./.test(h.warned.find(w => LOST_TOLD.test(w))));
  h.transcript('desk', ls.filter(l => stampOf(l) > DESK169_LOST + 10e3 && stampOf(l) < DESK169_BACK));
  h.advance(DESK169_BACK - 1e3 - h.now); h.refresh();
  eq(h.row('desk').connectorsLost, DESK169_LOST, 'still lost through 35 minutes of work');
  eq(h.warned.filter(w => LOST_TOLD.test(w)).length, 1, 'told once');
  h.restart(); h.refresh();
  eq(h.warned.filter(w => LOST_TOLD.test(w)).length, 1, 'not told again after a restart');
  desk.set('idle', { startedAt: DESK169_BACK - 30e3 }); // put to sleep and opened again: a new process
  h.transcript('desk', ls.filter(l => stampOf(l) >= DESK169_BACK));
  h.advance(60e3); h.refresh();
  eq(h.row('desk').connectorsLost, 0, 'loaded again');
});

withHarness('a reopened session whose new process also has no connectors is marked once it has worked 30 s without them', { now: DESK169_LOST - 40e3 }, h => {
  const ls = fixture('desk-169-lost');
  const desk = h.session('desk', { transcript: ls.filter(l => stampOf(l) <= DESK169_LOST) });
  h.advance(5 * 60e3); h.start();
  eq(h.row('desk').connectorsLost, DESK169_LOST);
  desk.set('idle', { startedAt: h.now }); h.step();
  eq(h.row('desk').connectorsLost, 0, 'a new process fetched them again: not yet known');
  h.transcript('desk', [L.stamped('first turn', h.now + 10e3)]); h.step(15e3);
  eq(h.row('desk').connectorsLost, 0, 'its first turns are still in time to load them');
  h.transcript('desk', [L.stamped('working', h.now + 30e3)]); h.step(35e3);
  eq(h.row('desk').connectorsLost, DESK169_LOST, 'worked 30 s and none came back');
});

withHarness('connectors that loaded, a move that lost only claude-artifacts, and ones back within seconds are never marked', { now: Date.parse('2026-12-13T00:00:00Z') }, h => {
  const names = ['fresh-healthy', 'moved-artifacts-only', 'lost-and-back-in-12s', 'some-lost-and-back'];
  for (const n of names) h.session(n, { transcript: fixture(n) }); // each process started before its transcript's lines
  h.advance(Date.parse('2026-12-21T00:00:00Z') - h.now); h.start(); h.step(60e3);
  for (const n of names) eq(h.row(n).connectorsLost, 0, n);
  same(h.warned, []);
});

withHarness('a session that lost them all is not marked during the 12 s before they came back', { now: Date.parse('2026-12-19T17:57:00Z') }, h => {
  const ls = fixture('lost-and-back-in-12s'), lost = Date.parse('2026-12-19T19:13:59.007Z');
  h.session('s', { transcript: ls.filter(l => stampOf(l) <= lost) }); // its process started 17:57
  h.advance(lost + 1e3 - h.now); h.start(); h.step(10e3);
  eq(h.row('s').connectorsLost, 0);
  h.transcript('s', ls.filter(l => stampOf(l) > lost)); h.step(60e3);
  eq(h.row('s').connectorsLost, 0);
  same(h.warned, []);
});

// ---- usage view ---------------------------------------------------------------

test('usage: a 429 reads as rate limited, not failed, for Claude and Codex logins', async () => {
  const fs = require('fs'), os = require('os'), path = require('path'), https = require('https');
  const { EventEmitter } = require('events');
  const usage = require('../usage');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'usage-'));
  fs.writeFileSync(path.join(dir, '.credentials.json'), JSON.stringify({ claudeAiOauth: { accessToken: 't', expiresAt: Date.now() + H } }));
  fs.writeFileSync(path.join(dir, 'auth.json'), JSON.stringify({ tokens: { access_token: 't' } }));
  const get = https.get;
  let status = 429;
  https.get = (url, opts, cb) => {
    const res = new EventEmitter(); res.statusCode = status; res.setEncoding = () => {};
    const req = new EventEmitter();
    setImmediate(() => { cb(res); res.emit('data', '{"error":{"type":"rate_limit_error"}}'); res.emit('end'); });
    return req;
  };
  try {
    eq((await usage.readOne({ kind: 'claude', dir, isDefault: false })).state, 'throttled');
    eq((await usage.readOne({ kind: 'codex', dir, isDefault: false })).state, 'throttled');
    status = 500;
    const r = await usage.readOne({ kind: 'claude', dir, isDefault: false });
    eq(r.state, 'error'); eq(r.error, 'Usage read failed (HTTP 500)');
  } finally { https.get = get; fs.rmSync(dir, { recursive: true, force: true }); }
});

test('usage: two folders on one Claude account make one card, read through the folder whose token is live', async () => {
  const fs = require('fs'), os = require('os'), path = require('path'), https = require('https');
  const { EventEmitter } = require('events');
  const usage = require('../usage');
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'usage-home-'));
  const login = (name, token, expiresAt, uuid) => {
    const dir = path.join(home, name); fs.mkdirSync(dir);
    fs.writeFileSync(path.join(dir, '.credentials.json'), JSON.stringify({ claudeAiOauth: { accessToken: token, expiresAt } }));
    const profileFile = name === '.claude' ? path.join(home, '.claude.json') : path.join(dir, '.claude.json');
    if (uuid) fs.writeFileSync(profileFile, JSON.stringify({ oauthAccount: { accountUuid: uuid, emailAddress: `${uuid}@example.com` } }));
  };
  login('.claude', 'old', Date.now() - H, 'acct-a');
  login('.claude-lane', 'live', Date.now() + H, 'acct-a');
  login('.claude-other', 'x', Date.now() + H, 'acct-b');
  login('.claude-bare', 'y', Date.now() + H, null);
  fs.mkdirSync(path.join(home, '.codex'));
  fs.writeFileSync(path.join(home, '.codex', 'auth.json'), JSON.stringify({ tokens: { access_token: 't' } }));
  const get = https.get;
  const sent = [];
  https.get = (url, opts, cb) => {
    sent.push(opts.headers.Authorization);
    const res = new EventEmitter(); res.statusCode = 200; res.setEncoding = () => {};
    setImmediate(() => { cb(res); res.emit('data', '{"five_hour":{"utilization":12}}'); res.emit('end'); });
    return new EventEmitter();
  };
  try {
    const cards = usage.accounts(home);
    eq(cards.map(c => `${c.kind}:${c.label}`).join(','), 'claude:default + lane,claude:bare,claude:other,codex:default');
    const merged = cards[0];
    eq(merged.id, '.claude');
    eq(merged.members.map(m => m.id).join(','), '.claude,.claude-lane');
    const r = await usage.readOne(merged);
    eq(r.state, 'ok'); eq(sent[0], 'Bearer live'); eq(r.email, 'acct-a@example.com');
    // Every folder expired: the card is asleep, and Wake goes to the first folder.
    login('.claude-lane2', 'old2', Date.now() - H, 'acct-c');
    login('.claude-lane3', 'old3', Date.now() - H, 'acct-c');
    const sleepy = usage.accounts(home).find(c => c.label === 'lane2 + lane3');
    eq((await usage.readOne(sleepy)).state, 'asleep');
    eq(sleepy.dir, path.join(home, '.claude-lane2'));
  } finally { https.get = get; fs.rmSync(home, { recursive: true, force: true }); }
});

test('usage: a last reading follows the account, so a folder that leaves a merged card keeps it', () => {
  const usage = require('../usage');
  // Before: ~/.claude and ~/.claude-personal were both on acct-p, one card read through ~/.claude.
  const merged = usage.mergeSameAccount([
    { id: '.claude', kind: 'claude', label: 'default' },
    { id: '.claude-personal', kind: 'claude', label: 'personal' },
  ], () => 'acct-p')[0];
  eq(merged.uuid, 'acct-p');
  const last = { [usage.cacheKey(merged)]: { windows: [{ label: 'Weekly', percent: 100 }], readAt: 5, uuid: 'acct-p' } };
  // After ~/.claude switches account, ~/.claude-personal is a card of its own and still finds it.
  const [mine, personal] = usage.mergeSameAccount([
    { id: '.claude', kind: 'claude', label: 'default' },
    { id: '.claude-personal', kind: 'claude', label: 'personal' },
  ], a => (a.id === '.claude' ? 'acct-w' : 'acct-p'));
  eq(usage.lastReading(last, personal).windows[0].percent, 100);
  eq(usage.lastReading(last, mine), null);
  // A cache kept by folder (before 0.45.0) still serves, unless it is marked as another account's.
  eq(usage.lastReading({ '.claude-personal': { readAt: 1 } }, personal).readAt, 1);
  eq(usage.lastReading({ '.claude': { readAt: 1, uuid: 'acct-p' } }, mine), null);
  // Codex and profile-less logins stay kept by folder.
  eq(usage.cacheKey({ id: '.codex', kind: 'codex' }), '.codex');
});

test('usage: Wake counts a renewed token as woken, even when the prompt is refused for usage', () => {
  const fs = require('fs'), os = require('os'), path = require('path');
  const usage = require('../usage');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'usage-wake-'));
  try {
    fs.writeFileSync(path.join(dir, '.credentials.json'), JSON.stringify({ claudeAiOauth: { accessToken: 't', expiresAt: Date.now() - H } }));
    eq(usage.tokenLive(dir), false);
    fs.writeFileSync(path.join(dir, '.credentials.json'), JSON.stringify({ claudeAiOauth: { accessToken: 't', expiresAt: Date.now() + H } }));
    eq(usage.tokenLive(dir), true);
  } finally { fs.rmSync(dir, { recursive: true, force: true }); }
});

test('usage: the plan tier follows the profile in .claude.json, not the stale sign-in copy', () => {
  const usage = require('../usage');
  const creds = { claudeAiOauth: { subscriptionType: 'max', rateLimitTier: 'default_claude_max_5x' } };
  eq(usage.claudePlan(creds), 'Max 5x');
  eq(usage.claudePlan(creds, {}), 'Max 5x');
  eq(usage.claudePlan(creds, { organizationRateLimitTier: 'default_claude_max_20x', userRateLimitTier: null }), 'Max 20x');
  eq(usage.claudePlan({ claudeAiOauth: { subscriptionType: 'pro' } }, { organizationRateLimitTier: 'default_claude_pro' }), 'Pro');
});

// ---- the panel's own headless runs ------------------------------------------------

withHarness('headless runs: Ask Claude, a recap and Wake start in the panel\'s own empty folder, never the temp folder', async h => {
  const os = require('os');
  const usage = require('../usage');
  const { headlessDir } = require('../headless');
  const own = path.join(h.home, '.claude', 'sessions-panel', 'headless');
  eq(headlessDir(), own);
  assert.ok(!fs.existsSync(own), 'not there before the first run');
  // Ask Claude
  past(h, 'moon', { title: 'Sessions panel folders', you: ['where should the moon go'], claude: ['One moon, top of panel'] });
  h.config.recaps = true; h.recapReply(RECAP);
  h.session('a', { transcript: [L.said('Fix the walk recorder'), L.text('Fixed it.')] });
  h.start();
  h.askReply = { answer: 'One moon at the top of the panel.', sources: [] };
  eq((await h.ask('where did we put the moon')).state, 'done');
  eq(h.askCwd, own);
  // a recap
  await h.recapsDone();
  eq(h.recapCalls().length, 1); eq(h.recapCwd, own);
  // Wake: `claude` is found on the PATH, ~/.local/bin first
  const bin = path.join(h.home, '.local', 'bin'); fs.mkdirSync(bin, { recursive: true });
  fs.writeFileSync(path.join(bin, 'claude'), `#!/usr/bin/env node\nrequire('fs').writeFileSync(${JSON.stringify(path.join(h.home, 'wake-cwd.txt'))}, process.cwd());\n`, { mode: 0o755 });
  fs.rmSync(own, { recursive: true }); // made again when missing
  eq(await usage.wakeClaude({ isDefault: false, dir: path.join(h.home, '.claude-other') }), null);
  eq(fs.readFileSync(path.join(h.home, 'wake-cwd.txt'), 'utf8'), own);
  for (const at of [h.askCwd, h.recapCwd, own]) assert.notEqual(at, fs.realpathSync(os.tmpdir()));
  same(fs.readdirSync(own), [], 'nothing is left in it');
});

withHarness('headless runs: a session in the panel\'s folder is in no window, even one opened on the home folder', h => {
  const { windowScope } = require('../window');
  const own = path.join(h.home, '.claude', 'sessions-panel', 'headless');
  fs.mkdirSync(own, { recursive: true });
  const scope = windowScope(() => [h.home]);
  eq(scope.owns(own), false); eq(scope.shows(own), false);
  eq(scope.shows(path.join(h.home, '.claude', 'sessions-panel')), true, 'its other folders are the window\'s like any');
  eq(windowScope(() => []).shows(own), true, 'a window with no folder lists every session, as before');
  // Through the list: no row and no sound when its run ends.
  h.folders = [h.home];
  const run = h.session('run', { status: 'busy', cwd: own });
  const a = h.session('a', { status: 'busy' });
  h.start();
  eq(h.row('run'), undefined); assert.ok(h.row('a'));
  run.set('idle'); h.step();
  same(h.takeSounds(), []); eq(h.row('run'), undefined);
  a.set('idle'); h.step();
  same(h.takeSounds(), ['ready']);
});

withHarness('headless runs: never kept on the saved list, and one left there by an older version is cleared (12-17)', h => {
  const own = path.join(h.home, '.claude', 'sessions-panel', 'headless');
  fs.mkdirSync(own, { recursive: true });
  const saved = () => h.globalState.get(OPEN_KEY, []).map(e => e.name);
  h.globalState.update(OPEN_KEY, [{ id: 'f0000000-0000-4000-8000-000000000000', cwd: own, name: 'old-run', since: h.now, startedAt: h.now }]);
  const run = h.session('run', { status: 'busy', cwd: own });
  const a = h.session('a', { status: 'busy' });
  h.start();
  same(saved(), ['a'], 'a running headless run is not saved, and the older one is gone');
  run.set('idle'); h.step();
  same(saved(), ['a']);
  h.restart();
  same(saved(), ['a']); assert.ok(h.row('a'));
});

// ---- put to sleep from the menu --------------------------------------------------

withHarness('put to sleep: stops an idle session at once; it stays where it is, asleep, through a restart', async h => {
  const a = h.session('a'); const b = h.session('b');
  h.start();
  h.answers.push('Later'); await h.send({ type: 'newFolder', id: b.id });
  await h.send({ type: 'sleep', id: a.id }); await h.send({ type: 'sleep', id: b.id });
  same(h.asked, []);
  await a.gone(); await b.gone(); h.step();
  eq(h.row('a').status, 'asleep'); eq(h.row('a').dismissed, false); eq(h.row('a').folder, '');
  eq(h.row('b').status, 'asleep'); eq(h.row('b').folder, 'Later');
  h.step(31e3); h.restart();
  eq(h.row('a').status, 'asleep'); eq(h.row('a').dismissed, false); eq(h.row('b').folder, 'Later');
});

withHarness('put to sleep: another window\'s late write of the asleep list does not lose it (12-13)', async h => {
  const a = h.session('a'); const b = h.session('b');
  h.start();
  const before = h.globalState.get('claudeSessions.asleep', []);   // what the other window last saw
  await h.send({ type: 'sleep', id: a.id });
  await a.gone(); h.step();
  eq(h.row('a').status, 'asleep');
  await h.globalState.update('claudeSessions.asleep', before);   // its write, made before ours, lands after it
  h.step(); h.step(31e3); h.step(60e3);
  eq(h.row('a').status, 'asleep', 'still listed, asleep');
  assert.ok(h.globalState.get('claudeSessions.asleep', []).some(x => x[0] === a.id), 'and put back for every window');
  h.restart();
  eq(h.row('a').status, 'asleep', 'through a restart');
  eq(h.row('b').status, 'idle');
});

withHarness('put to sleep: a working or waiting session asks first; a terminal session is left running', async h => {
  const b = h.session('b', { status: 'busy' }); const w = h.session('w', { status: 'waiting' }); const t = h.session('t', { entrypoint: 'cli' });
  h.start();
  h.confirm = undefined; await h.send({ type: 'sleep', id: b.id });
  eq(h.asked.length, 1); await h.pause(); assert.ok(b.alive()); eq(h.row('b').status, 'busy');
  h.confirm = 'Put to sleep'; await h.send({ type: 'sleep', id: w.id });
  await w.gone(); h.step(); eq(h.row('w').status, 'asleep'); eq(h.row('w').dismissed, false);
  await h.send({ type: 'sleep', id: t.id }); h.step(); await h.pause();
  assert.ok(t.alive()); eq(h.row('t').status, 'idle');
});

// ---- parked: other sessions don't message it ------------------------------------

withHarness('parked: its own mark from the menu, not a folder; shared, kept through restarts, and written for the hive', async h => {
  const a = h.session('a'); const f = h.session('f');
  h.start();
  h.answers.push('Workflow'); await h.send({ type: 'newFolder', id: f.id });
  eq(h.row('a').parked, false); eq(h.row('f').parked, false, 'a folder is only grouping');
  let by = Object.fromEntries(h.snapshot().rows.map(r => [r.id.slice(h.prefix.length), r]));
  eq(by.f.folder, 'Workflow'); eq(by.f.parked, undefined);
  await h.send({ type: 'park', id: a.id });
  eq(h.row('a').parked, true);
  by = Object.fromEntries(h.snapshot().rows.map(r => [r.id.slice(h.prefix.length), r]));
  eq(by.a.parked, true);
  h.restart(); eq(h.row('a').parked, true);
  await h.send({ type: 'dismiss', id: a.id }); await a.gone(); h.step();
  eq(h.row('a').parked, true, 'still parked asleep and in Removed');
  await h.send({ type: 'park', id: a.id }); eq(h.row('a').parked, false);
});

// ---- recap at the Desk: a ready session that reported to the Desk -----------------

// A turn: your prompt (or another session's message) at the clock's time, then the session works.
async function turn(h, s, name, prompt = L.said('go', { at: h.now })) {
  h.transcript(name, [prompt]); s.set('busy'); h.step();
}

withHarness('recap at Desk: a session that reported to the Desk this turn is quiet, off the badge, and after the ready ones', async h => {
  const s = h.session('s'); const r = h.session('r'); const i = h.session('i');
  h.start();
  await turn(h, s, 's'); await turn(h, r, 'r');
  h.advance(60e3); h.hiveSent('s', 'Desk');
  s.set('idle'); h.step();
  eq(h.row('s').attention, 'relayed'); eq(h.row('s').relayedTo, 'Desk'); eq(h.row('s').cost, null);
  same(h.takeSounds(), [], 'no ready sound: the Desk already heard');
  eq(h.panel.badge, undefined);
  r.set('idle'); h.step();
  eq(h.row('r').attention, 'ready'); same(h.takeSounds(), ['ready']);
  eq(h.panel.badge.value, 1, 'only the reply waiting for you counts');
  h.advance(5000); i.set('idle'); h.step(); // idle, and more recent than both
  same(h.order(), ['r', 's', 'i'], 'ready first, then the recaps, then the rest');
  const by = Object.fromEntries(h.snapshot().rows.map(x => [x.id.slice(h.prefix.length), x]));
  eq(by.s.state, 'relayed');
});

withHarness('recap at Desk: your next prompt starts fresh; a report before the turn, or to anyone else, does not count', async h => {
  const s = h.session('s'); const o = h.session('o'); const n = h.session('n', { status: 'busy' });
  h.start();
  h.hiveSent('s', 'Desk');            // an old report, before this turn
  h.hiveSent('n', 'Desk');            // n has no transcript: when its turn began is unknown
  n.set('idle'); h.step();
  eq(h.row('n').attention, 'ready', 'unknown turn start: shown as ready, never guessed');
  h.advance(60e3);
  await turn(h, s, 's'); await turn(h, o, 'o');
  h.advance(60e3); h.hiveSent('o', 'command-hq-af'); // a note to a peer, not a report
  s.set('idle'); o.set('idle'); h.step();
  eq(h.row('s').attention, 'ready'); eq(h.row('o').attention, 'ready');
  // It reports this time; then you answer it in the session itself, and its next reply is yours.
  await turn(h, s, 's'); h.advance(60e3); h.hiveSent('s', 'Desk'); s.set('idle'); h.step();
  eq(h.row('s').attention, 'relayed');
  h.advance(60e3); await turn(h, s, 's'); h.advance(60e3); s.set('idle'); h.step();
  eq(h.row('s').attention, 'ready');
});

withHarness('recap at Desk: the Desk by role, a sub-session\'s parent, and a turn started by another session\'s message', async h => {
  const a = h.session('a'); const b = h.session('b'); const c = h.session('c');
  h.start();
  h.hive({ dir: 'role', from: 'myapp-22', fromId: 'x', workspace: h.proj, area: 'myapp', role: 'desk' });
  h.hiveChild('b', 'boss');
  await turn(h, a, 'a'); await turn(h, b, 'b'); await turn(h, c, 'c', L.peer('please check X', h.now));
  h.advance(60e3);
  h.hiveSent('a', 'myapp-22'); h.hiveSent('b', 'boss'); h.hiveSent('c', 'Desk');
  a.set('idle'); b.set('idle'); c.set('idle'); h.step();
  eq(h.row('a').relayedTo, 'myapp-22'); eq(h.row('b').relayedTo, 'boss'); eq(h.row('c').relayedTo, 'Desk');
  // The Desk messages c again; c answers in its transcript only: that reply is for you.
  await turn(h, c, 'c', L.peer('and Y?', h.now)); h.advance(60e3); c.set('idle'); h.step();
  eq(h.row('c').attention, 'ready');
});

// ---- ready to close: a sub-session's checked final debrief, until new work -----------------

withHarness('ready to close: a checked debrief turns the row red, quiet and off the badge, after the green ones', async h => {
  const s = h.session('s'); const r = h.session('r'); const i = h.session('i');
  h.start();
  await turn(h, s, 's'); await turn(h, r, 'r');
  h.advance(60e3); h.hiveSent('s', 'Desk'); h.hiveMark('s', 'done', { how: 'final debrief', to: 'Desk' });
  s.set('idle'); r.set('idle'); h.step();
  eq(h.row('s').attention, 'closable', 'red, not the purple recap at Desk'); eq(h.row('s').cost, null);
  same(h.takeSounds(), ['ready'], 'only r sounds');
  eq(h.panel.badge.value, 1, 'only the reply waiting for you counts');
  h.advance(5000); i.set('idle'); h.step();
  same(h.order(), ['r', 's', 'i'], 'green first, then red, then the rest');
  const by = Object.fromEntries(h.snapshot().rows.map(x => [x.id.slice(h.prefix.length), x]));
  eq(by.s.state, 'closable');
});

withHarness('ready to close: survives your prompt and a hive message; new work clears it; `done` sets it again', async h => {
  const s = h.session('s');
  h.start();
  await turn(h, s, 's'); h.advance(60e3); h.hiveSent('s', 'Desk'); h.hiveMark('s', 'done'); s.set('idle'); h.step();
  eq(h.row('s').attention, 'closable');
  same(h.takeSounds(), [], 'the turn that sent the debrief is quiet'); eq(h.panel.badge, undefined);
  // You ask it something: running while it answers, red again after; its answer sounds and counts like green.
  h.advance(60e3); await turn(h, s, 's'); eq(h.row('s').status, 'busy'); eq(h.row('s').attention, null);
  h.advance(60e3); s.set('idle'); h.step();
  eq(h.row('s').attention, 'closable', 'conversation does not clear it'); eq(h.row('s').answered, true);
  same(h.takeSounds(), ['ready'], 'answering your prompt plays the ready sound');
  eq(h.panel.badge.value, 1, 'and counts on the badge, the row still red');
  // Another session's message wakes it; it answers: red, quiet, off the badge.
  h.advance(60e3); await turn(h, s, 's', L.peer('one more thing?', h.now)); h.advance(60e3); s.set('idle'); h.step();
  eq(h.row('s').attention, 'closable'); eq(h.row('s').answered, false);
  same(h.takeSounds(), []); eq(h.panel.badge, undefined);
  // It edits a file (or commits, or starts a background task): the mark is cleared, its reply is yours.
  h.advance(60e3); await turn(h, s, 's'); h.hiveMark('s', 'cleared', { by: 'an edit of /w/a.md', was: 'done' });
  h.advance(60e3); s.set('idle'); h.step();
  eq(h.row('s').attention, 'ready'); same(h.takeSounds(), ['ready']);
  h.advance(60e3); h.hiveMark('s', 'done', { how: 'hive.py done' }); h.step();
  eq(h.row('s').attention, 'closable', 'hive.py done sets it again');
});

withHarness('ready to close: never while a background command runs; a question to the Desk stays purple', async h => {
  const w = h.session('w', { status: 'busy', background: true, transcript: [L.user('merge it'), L.background('t1', 'Poll deploy'), L.started('t1')] });
  const q = h.session('q');
  await h.pause(100); // the background shell has started
  h.start();
  h.hiveMark('w', 'done'); // a mark that got past the check: the panel still looks for the command itself
  await turn(h, q, 'q'); h.advance(60e3); h.hiveSent('q', 'Desk', 'Question: merge 712 before 713?');
  w.set('idle'); q.set('idle'); h.step();
  eq(h.row('w').status, 'watching'); eq(h.row('w').attention, null, 'watching, not red');
  eq(h.row('q').attention, 'relayed'); eq(h.row('q').relayedTo, 'Desk');
});

withHarness('paused: the paused form shows its own label and color, not red, and new work clears it', async h => {
  const s = h.session('s');
  h.start();
  await turn(h, s, 's'); h.advance(60e3);
  h.hiveSent('s', 'Desk', 'Paused from sub-session s: waiting on the merge word for 712');
  h.hiveMark('s', 'paused', { what: 'the merge word for 712' });
  s.set('idle'); h.step();
  eq(h.row('s').attention, 'paused'); eq(h.row('s').pausedFor, 'the merge word for 712');
  same(h.takeSounds(), []);
  h.hiveMark('s', 'cleared', { by: 'a background Monitor', was: 'paused' }); h.step();
  eq(h.row('s').attention, 'relayed', 'back to what this turn was: a note to the Desk');
  eq(h.row('s').pausedFor, '');
});

// ---- automatic dot colors: by the job in a session's name, title or hive role ---------

const RED = '#ce4646', GREEN = '#46ce51', PURPLE = '#9546ce', ORANGE = '#ce8546', YELLOW = '#e0cf7b';

withHarness('auto colors: builders red, ship and merge green, database purple, triage orange, from name, title or role', async h => {
  h.session('runner-builder-a3'); h.session('runner-triage-2'); h.session('ship-lane-2'); h.session('merge-pace');
  h.session('schema-healing-3'); h.session('db-access'); const r = h.session('helper-7'); h.session('plain'); h.session('shipping-notes');
  h.session('t', { transcript: [L.aiTitle('Database cleanup for the intake form')] });
  h.start();
  h.hive({ dir: 'role', from: 'helper-7', fromId: r.id, workspace: h.proj, area: 'runner', role: 'triage' });
  h.hive({ dir: 'role', from: 'db-access', fromId: h.id('db-access'), workspace: h.proj, area: 'db-access', role: 'builder' });
  h.step();
  eq(h.row('runner-builder-a3').color, RED); eq(h.row('runner-triage-2').color, ORANGE);
  eq(h.row('ship-lane-2').color, GREEN); eq(h.row('merge-pace').color, GREEN);
  eq(h.row('schema-healing-3').color, PURPLE, 'the topic beats builder');
  eq(h.row('db-access').color, PURPLE, 'a database builder by role is still purple');
  eq(h.row('helper-7').color, ORANGE, 'from its hive role alone');
  eq(h.row('t').color, PURPLE, 'from its title');
  eq(h.row('plain').color, null);
  eq(h.row('shipping-notes').color, GREEN, 'a keyword matches the start of a word');
  eq(h.row('runner-builder-a3').autoColor, RED); eq(h.row('runner-builder-a3').manualColor, null);
});

withHarness('auto colors: a Desk is yellow, by name, title or hive role, over any topic; desktop is not a Desk', async h => {
  h.session('desk-31'); h.session('desk-ship-day'); h.session('desktop-app'); const c = h.session('command-hq-12');
  h.session('t', { transcript: [L.aiTitle('Desk 32 everything that is yours')] });
  h.start();
  h.hive({ dir: 'role', from: 'command-hq-12', fromId: c.id, workspace: h.proj, area: 'hire', role: 'desk' });
  h.step();
  eq(h.row('desk-31').color, YELLOW);
  eq(h.row('desk-ship-day').color, YELLOW, 'a Desk on a ship day is still a Desk');
  eq(h.row('command-hq-12').color, YELLOW, 'from its hive role alone');
  eq(h.row('t').color, YELLOW, 'from its title');
  eq(h.row('desktop-app').color, null, 'desk$ matches only the whole word');
});

withHarness('auto colors: your pick wins; Automatic hands it back; No color stays off; the rules come from settings', async h => {
  const b = h.session('runner-builder-a3'); h.session('runner-triage-2');
  h.start();
  await h.send({ type: 'color', id: b.id, color: '#a1edc7' });
  eq(h.row('runner-builder-a3').color, '#a1edc7'); eq(h.row('runner-builder-a3').autoColor, RED);
  await h.send({ type: 'color', id: b.id, color: 'none' });
  eq(h.row('runner-builder-a3').color, null, 'No color, even though a rule matches'); eq(h.row('runner-builder-a3').manualColor, 'none');
  await h.send({ type: 'color', id: b.id, color: null });
  eq(h.row('runner-builder-a3').color, RED, 'Automatic: back to its rule');
  h.config.autoColors = [{ match: 'triage', color: 'red' }, { match: 'triage', color: '#80a8e5' }, { color: '#000000' }];
  h.step();
  eq(h.row('runner-triage-2').color, '#80a8e5', 'a rule with a bad color is skipped'); eq(h.row('runner-builder-a3').color, null, 'only the rules in settings');
});

test('auto colors: the settings default is the same as the built-in rules', () => {
  const pkg = require('../package.json');
  const { DEFAULT_RULES } = require('../autocolor');
  same(pkg.contributes.configuration.properties['claudeSessions.autoColors'].default, DEFAULT_RULES);
  same(DEFAULT_RULES.map(r => r.color), [YELLOW, PURPLE, GREEN, ORANGE, RED]);
});

// ---- hive sub-sessions open as Claude Code tabs ------------------------------------

function spawnRequest(h, token, fields) {
  const dir = path.join(h.home, '.claude', 'session-hive', 'spawn');
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, token + '.json'), JSON.stringify({ token, name: 'notice-drafts', cwd: h.proj, at: h.now / 1000, prompt: 'the brief', ...fields }));
  return dir;
}

withHarness('spawn: a request for this window\'s folder opens a tab with its tag, once', async h => {
  const dir = spawnRequest(h, 'aaaa1111bbbb2222');
  spawnRequest(h, 'cccc3333dddd4444', { cwd: '/some/other/repo' });
  spawnRequest(h, 'eeee5555ffff6666', { at: h.now / 1000 - 120 });
  h.config.subSessionTabs = true;
  h.start();
  const opened = h.executed.filter(a => a[0] === 'claude-vscode.editor.open');
  eq(opened.length, 1, 'only the fresh request for this folder');
  eq(opened[0][1], undefined, 'a new session');
  eq(opened[0][2], 'Starting sub-session notice-drafts… [hive:aaaa1111bbbb2222]');
  same(opened[0][6], { programmatic: 'pin-to-panel' }, 'a tab, whatever the preferred location');
  same(fs.readdirSync(dir).sort(), ['aaaa1111bbbb2222.opening', 'cccc3333dddd4444.json', 'eeee5555ffff6666.json']);
});

withHarness('spawn: the panel says which folders its window has open while it runs', async h => {
  const file = path.join(h.home, '.claude', 'session-hive', 'panels', `${process.pid}.json`);
  h.config.subSessionTabs = true;
  h.start();
  const rec = JSON.parse(fs.readFileSync(file, 'utf8'));
  same(rec.folders, [h.proj]); eq(rec.pid, process.pid); assert.ok(rec.procStart);
  h.stop();
  assert.ok(!fs.existsSync(file), 'gone when the panel stops');
});

withHarness('spawn: with tabs off (the default) the panel neither announces itself nor opens requests', async h => {
  const dir = spawnRequest(h, 'aaaa1111bbbb2222');
  h.start();
  eq(h.executed.filter(a => a[0] === 'claude-vscode.editor.open').length, 0);
  same(fs.readdirSync(dir), ['aaaa1111bbbb2222.json'], 'left for spawn to withdraw');
  assert.ok(!fs.existsSync(path.join(h.home, '.claude', 'session-hive', 'panels', `${process.pid}.json`)));
});

// ---- a background session watching a command: handed over too, and told what was cut off ----

withHarness('a background session watching a command: a click stops it, opens it here, and leaves it a note', async h => {
  const a = h.session('a', { bg: true, status: 'busy', transcript: [L.user('merge it'), L.background('t1', 'Poll deploy for d98af1fd'), L.started('t1')] });
  h.start();
  a.set('shell'); h.step();
  eq(h.row('a').status, 'watching');
  await h.send({ type: 'focus', id: a.id });
  assert.ok(!a.alive(), 'stopped in the background');
  eq(h.executed.at(-1)[0], 'claude-vscode.editor.open'); eq(h.executed.at(-1)[1], a.id);
  const note = JSON.parse(fs.readFileSync(path.join(h.home, '.claude', 'session-hive', 'resume', a.id + '.json'), 'utf8'));
  eq(note.watching, 'Poll deploy for d98af1fd');
});

withHarness('a watching background session that will not stop is not opened, and no note is left', async h => {
  h.bgStopWorks = false;
  const a = h.session('a', { bg: true, status: 'shell', transcript: [L.text('Watching.')] });
  h.start();
  const before = h.executed.length;
  await h.send({ type: 'focus', id: a.id });
  assert.ok(a.alive()); eq(h.executed.length, before);
  assert.ok(!fs.existsSync(path.join(h.home, '.claude', 'session-hive', 'resume', a.id + '.json')));
});

withHarness('a background session that is done opens with no note', async h => {
  const a = h.session('a', { bg: true, transcript: [L.text('Done.')] });
  h.start();
  await h.send({ type: 'focus', id: a.id });
  assert.ok(!fs.existsSync(path.join(h.home, '.claude', 'session-hive', 'resume', a.id + '.json')));
});

// ---- a background session waiting on you: handed over, and told to ask again ----

// The daemon's record for a running job mid-turn (~/.claude/jobs/<first 8>/state.json).
function liveJob(h, name, { needs, inFlight }) {
  const id = h.id(name);
  const dir = path.join(h.home, '.claude/jobs', id.slice(0, 8));
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, 'state.json'), JSON.stringify({ state: 'working', tempo: 'blocked', needs, sessionId: id, ...(inFlight ? { inFlight } : {}) }));
}

withHarness('a background session waiting on a permission prompt: a click stops it, opens it here, and tells it to ask again', async h => {
  const a = h.session('waitperm', { bg: true, status: 'waiting', transcript: [L.text('May I curl?'), L.call('perm1', 'Bash', { command: 'curl -sI https://example.org' })] });
  a.set('waiting', { waitingFor: 'permission prompt' });
  liveJob(h, 'waitperm', { needs: 'approve Bash: curl -sI https://example.org', inFlight: { tasks: 0, queued: 0, kinds: [] } });
  h.start();
  await h.send({ type: 'focus', id: a.id });
  assert.ok(!a.alive(), 'stopped in the background');
  eq(h.executed.at(-1)[0], 'claude-vscode.editor.open'); eq(h.executed.at(-1)[1], a.id);
  const note = JSON.parse(fs.readFileSync(path.join(h.home, '.claude', 'session-hive', 'resume', a.id + '.json'), 'utf8'));
  eq(note.waiting, 'approve Bash: curl -sI https://example.org'); eq(note.watching, undefined, 'not watching anything');
  eq(h.terminals.length, 0);
});

withHarness('a background session waiting on you inside a helper agent is left alone, with the terminal offer', async h => {
  const a = h.session('agentwait', { bg: true, status: 'waiting' });
  liveJob(h, 'agentwait', { needs: 'approve Bash: curl -sI https://example.net', inFlight: { tasks: 1, queued: 0, kinds: ['local_agent'] } });
  const b = h.session('unknownwait', { bg: true, status: 'waiting' });
  liveJob(h, 'unknownwait', { needs: 'answer: Pick a color (Red · Blue)' }); // nothing said about what is in flight
  h.start();
  const before = h.executed.length;
  h.pick = 'Watch in terminal'; await h.send({ type: 'focus', id: a.id });
  h.pick = undefined; await h.send({ type: 'focus', id: b.id });
  await h.pause();
  assert.ok(a.alive()); assert.ok(b.alive());
  eq(h.executed.length, before, 'not opened');
  same(h.terminals[0].sent, ['claude attach job-agentwait']);
  assert.match(h.told[0], /inside a helper agent/);
  assert.ok(!fs.existsSync(path.join(h.home, '.claude', 'session-hive', 'resume', a.id + '.json')));
});

// ---- transcripts that are missing --------------------------------------------

// A saved list can hold thousands of sessions whose transcript is gone (scripted `claude -p`
// runs, filter agents in /tmp). Looking each one up again across every projects folder on every
// refresh pinned the extension host at 100% CPU (11-21).
withHarness('a missing transcript is not searched for again across every projects folder on each refresh', h => {
  for (let i = 0; i < 30; i++) fs.mkdirSync(path.join(h.home, '.claude/projects', 'folder-' + i), { recursive: true });
  const gone = Array.from({ length: 50 }, (_, i) => ({ id: h.id('gone-' + i), cwd: '/tmp/run-' + i, name: 'gone-' + i, since: h.now, startedAt: h.now }));
  h.globalState.update(OPEN_KEY, gone);
  h.start(); h.step();
  const projects = path.join(h.home, '.claude/projects');
  let scans = 0, probes = 0;
  const { readdirSync, existsSync } = fs;
  fs.readdirSync = function (p, ...a) { if (path.resolve(String(p)) === projects) scans++; return readdirSync.call(this, p, ...a); };
  fs.existsSync = function (p) { if (String(p).startsWith(projects + path.sep)) probes++; return existsSync.call(this, p); };
  try { for (let i = 0; i < 5; i++) h.step(); } finally { fs.readdirSync = readdirSync; fs.existsSync = existsSync; }
  assert.ok(scans <= 1, `projects folder listed ${scans} times in 5 refreshes`);
  assert.ok(probes <= 50 * 2, `${probes} transcript probes in 5 refreshes for 50 missing transcripts`);
});

withHarness('a transcript that turns up later, in another folder, is still found', h => {
  h.session('moved', { status: 'idle' });
  h.start();
  assert.notEqual(h.row('moved').name, 'Found it');
  h.transcript('moved', [L.customTitle('Found it')], h.other);
  h.step(31e3);
  eq(h.row('moved').name, 'Found it');
});

withHarness('a stopped session with no transcript leaves the saved list once it is a day old (e1121-59)', h => {
  const entry = (name, cwd, age) => ({ id: h.id(name), cwd, name, since: h.now - age, startedAt: h.now - age });
  h.transcript('kept', [L.customTitle('Kept')], h.other);
  h.globalState.update(OPEN_KEY, [
    entry('ghost', '/tmp/run-1', 25 * H), entry('young', '/tmp/run-2', 2 * H), entry('kept', h.other, 25 * H),
    entry('ghost-here', h.proj, 25 * H),
  ]);
  h.start(); h.step();
  const ids = (h.globalState.get(OPEN_KEY) || []).map(e => e.id).sort();
  same(ids, [h.id('kept'), h.id('young')].sort());
  h.step(23 * H);
  same((h.globalState.get(OPEN_KEY) || []).map(e => e.id), [h.id('kept')]);
});

// A session started with CLAUDE_CONFIG_DIR (a crew session on another login, e1205-42) keeps its transcript
// under that folder's projects: the panel finds it there, so its turns and token count show.
withHarness("a session on another login has its transcript found in that login's folder", h => {
  const { transcriptFor } = require('../transcript');
  const id = h.id('crew');
  const folder = h.proj.replace(/[^a-zA-Z0-9]/g, '-');
  const file = path.join(h.home, '.claude-crew-max2/projects', folder, id + '.jsonl');
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, L.stamped('Working.', h.now) + '\n');
  eq(transcriptFor({ sessionId: id, cwd: h.proj }), file);
  const mine = path.join(h.home, '.claude/projects', folder, id + '.jsonl');
  fs.mkdirSync(path.dirname(mine), { recursive: true });
  fs.writeFileSync(mine, L.stamped('Working.', h.now) + '\n');
  eq(transcriptFor({ sessionId: id, cwd: h.proj }), mine, "~/.claude's own copy comes first");
});

// Crew folders are for background sessions only: a click never stops a crew session or opens it in VS Code
// (it would carry on under the window's login); it offers a terminal on the session's own login.
withHarness('a background session on another login is never handed over; its terminal runs on that login', async h => {
  const c = h.session('c', { bg: true, transcript: [L.user('go'), L.text('Done.')] });
  const jobDir = path.join(h.home, '.claude-crew-max2/jobs', c.id.slice(0, 8));
  fs.mkdirSync(jobDir, { recursive: true });
  fs.writeFileSync(path.join(jobDir, 'state.json'), JSON.stringify({ sessionId: c.id, state: 'working' }));
  h.start();
  const before = h.executed.length;
  h.pick = 'Watch in terminal'; await h.send({ type: 'focus', id: c.id });
  await h.pause();
  assert.ok(c.alive(), 'not stopped');
  eq(h.executed.length, before, 'not opened');
  assert.match(h.told.at(-1), /another Claude login \(~\/\.claude-crew-max2\)/);
  eq(h.terminals.length, 1);
  same(h.terminals[0].sent, ['claude attach job-c']);
  same(h.terminals[0].env, { CLAUDE_CONFIG_DIR: path.join(h.home, '.claude-crew-max2') });
});

// ---- needs you is only a dialog open for you (e1207-21) ------------------------------------
// Claude Code also calls a background session waiting (its job blocked) when its turn just ended on a
// question in words. Only a tool call still waiting on your answer (a permission prompt, a question
// box) turns a row blue.

withHarness('a turn that ended on a question in words is not blue: green, no waiting sound, its question in the tooltip', async h => {
  const s = h.session('ask', { bg: true, status: 'busy', transcript: [L.said('tidy up the branch', { at: h.now }), L.text('Done. Shall I close this session?')] });
  h.start();
  s.set('waiting', { waitingFor: 'Shall I close this session?' }); h.step();
  const r = h.row('ask');
  eq(r.attention, 'ready', 'reads like any ended turn that answered you'); eq(r.status, 'idle');
  eq(r.endedAsking, 'Shall I close this session?');
  same(h.takeSounds(), ['ready'], 'the ready sound, not the waiting one'); eq(h.badge, 1);
});

withHarness('a pending permission prompt is blue and sounds; answered, the blue goes', async h => {
  const s = h.session('perm', { bg: true, status: 'busy', transcript: [L.said('check the site', { at: h.now }), L.text('Checking.'), L.call('p1', 'Bash', { command: 'curl -sI https://example.org' })] });
  h.start();
  s.set('waiting', { waitingFor: 'approve Bash' }); h.step();
  eq(h.row('perm').attention, 'waiting'); eq(h.row('perm').waitingFor, 'approve Bash'); eq(h.row('perm').endedAsking, '');
  same(h.takeSounds(), ['waiting']); eq(h.badge, 1);
  h.transcript('perm', [L.answer('p1', 'HTTP/2 200')]); s.set('busy'); h.step();
  eq(h.row('perm').attention, null); same(h.takeSounds(), []);
});

withHarness('a pending question box (AskUserQuestion) is blue; a waiting mark left after it closed is not', async h => {
  const s = h.session('q', { status: 'busy', transcript: [L.said('plan it', { at: h.now }), L.call('q1', 'AskUserQuestion', { questions: [] })] });
  h.start();
  s.set('waiting', { waitingFor: 'answer: which layout' }); h.step();
  eq(h.row('q').attention, 'waiting'); same(h.takeSounds(), ['waiting']);
  // Answered, and the turn ended in words while the registry still says waiting: not blue, no sound.
  h.transcript('q', [L.answer('q1', 'Layout C'), L.text('Going with layout C.')]); h.step();
  eq(h.row('q').attention, null); same(h.takeSounds(), []);
  // A subagent's call is not a dialog of the session's own.
  h.transcript('q', [J({ type: 'assistant', isSidechain: true, message: { content: [{ type: 'tool_use', id: 's1', name: 'Bash', input: {} }] } })]);
  s.set('busy'); h.step(); s.set('waiting'); h.step();
  eq(h.row('q').attention, 'ready'); same(h.takeSounds(), ['ready']);
});

withHarness('a ready-to-close question reads red when marked, plain for the crew', async h => {
  const m = h.session('marked', { bg: true, status: 'busy', transcript: [L.peer('carry on', h.now), L.text('Debrief sent. Good to close this session?')] });
  const c = h.session('c', { bg: true, regName: 'runner-builder-a130', status: 'busy', transcript: [L.peer('build it', h.now), L.text('Good to close this session?')] });
  h.start();
  h.hiveMark('marked', 'done', { how: 'final debrief' });
  m.set('waiting', { waitingFor: 'Good to close this session?' }); c.set('waiting', { waitingFor: 'Good to close this session?' }); h.step();
  eq(h.row('marked').attention, 'closable', 'red: its mark says ready to close');
  eq(h.row('c').attention, null, 'crew: plain idle'); eq(h.row('c').endedAsking, 'Good to close this session?');
  same(h.takeSounds(), [], 'no waiting sound for either'); eq(h.badge, 0);
});

withHarness('asleep: a job blocked on a question in words reads like its ended turn, not needs you', async h => {
  const a = h.session('mine', { bg: true, transcript: [L.said('ship the fix', { at: h.now }), L.stamped('Shipped. Shall I close this session?', h.now)] });
  const c = h.session('crewq', { bg: true, regName: 'runner-triage-1207d', transcript: [L.said('Wake: triage', { at: h.now }), L.stamped('Shall I close this session?', h.now)] });
  const k = h.session('kid', { bg: true, transcript: [L.peer('go', h.now), L.stamped('Debrief sent; can I close?', h.now)] });
  const p = h.session('peerq', { bg: true, transcript: [L.peer('wait for the hold', h.now), L.stamped('Send "resumed" once the hold lifts.', h.now)] });
  h.start();
  for (const n of ['mine', 'crewq', 'kid', 'peerq']) bgJob(h, n, { needs: 'Shall I close this session?' });
  h.hiveMark('kid', 'done', { how: 'final debrief' });
  await a.end(); await c.end(); await k.end(); await p.end(); h.step(); h.step(31e3);
  const r = h.row('mine');
  eq(r.status, 'asleep'); eq(r.attention, 'ready', 'green: it answered your prompt'); eq(r.retired, 'idle');
  eq(r.waitingFor, ''); eq(r.endedAsking, 'Shall I close this session?');
  eq(h.row('crewq').attention, null, 'crew: never green');
  eq(h.row('kid').attention, 'closable', 'red by its mark');
  eq(h.row('peerq').attention, null, 'a turn another session started: plain asleep');
  eq(h.badge, 1, 'only the reply to you counts');
  same(h.takeSounds(), []);
});

withHarness('asleep: a job retired with a question box still open stays blue', async h => {
  const s = h.session('boxq', { bg: true, transcript: [L.said('pick one', { at: h.now }), L.call('b1', 'AskUserQuestion', { questions: [] })] });
  h.start();
  bgJob(h, 'boxq', { needs: 'answer: which one' });
  await s.end(); h.step(); h.step(31e3);
  eq(h.row('boxq').attention, 'waiting'); eq(h.row('boxq').waitingFor, 'answer: which one'); eq(h.row('boxq').retired, 'waiting');
  eq(h.badge, 1);
});

// ---- resumed under a new id (lineage.js) -------------------------------------------------------
// Resuming a session after a restart starts it under a new id, with the old conversation copied into
// the new transcript under the same message uuids.
const UU = n => `00000000-0000-4000-8000-${String(n).padStart(12, '0')}`;
const conv = (...ns) => ns.map((n, i) => JSON.stringify(i % 2
  ? { type: 'assistant', isSidechain: false, uuid: UU(n), message: { content: [{ type: 'text', text: 'reply ' + n }] } }
  : { type: 'user', isSidechain: false, uuid: UU(n), message: { role: 'user', content: 'ask ' + n } }));
const derived = (h, name, sessions) => JSON.stringify({ type: 'derived-from', v: 1, sessionId: h.id(name), sessions: sessions.map(s => ({ type: 'claude_code_session', ...s })) });
const named = (h, handle) => h.rows.filter(r => r.handle === handle);
// A session that was running when the machine went down: not running after the restart.
async function downWithTheMachine(h, ...ss) {
  for (const s of ss) await s.end();
  h.step(); h.restart();
}

withHarness('resumed under a new id: the old row gives way to the live copy, which takes its folder, color, note and keep', async h => {
  const old = h.session('desk-a', { regName: 'desk-86', transcript: conv(1, 2, 3, 4) });
  h.start();
  h.answers.push('Desk'); await h.send({ type: 'newFolder', id: old.id });
  await h.send({ type: 'color', id: old.id, color: '#a8e6cf' });
  await h.send({ type: 'note', id: old.id, text: 'runs the desk' });
  await h.send({ type: 'keep', id: old.id });
  await downWithTheMachine(h, old);
  eq(h.row('desk-a').status, 'offline'); eq(h.row('desk-a').folder, 'Desk');
  h.advance(60e3);
  h.session('desk-b', { regName: 'desk-86', transcript: [...conv(1, 2, 3, 4), ...conv(5, 6)] }); h.step();
  eq(h.row('desk-a'), undefined, 'the old row leaves, not into Removed');
  eq(named(h, 'desk-86').length, 1);
  const r = h.row('desk-b');
  eq(r.status, 'idle'); eq(r.folder, 'Desk'); eq(r.color, '#a8e6cf'); eq(r.note, 'runs the desk'); eq(r.keep, true);
  eq(h.snapshot().rows.filter(x => x.name === 'desk-86').length, 1);
  h.restart(); eq(h.row('desk-a'), undefined, 'still gone after a restart');
});

withHarness('resumed under a new id: a derived-from record naming the old session is link enough, and it leaves Removed too', async h => {
  const old = h.session('aws-a', { regName: 'aws-move-op7', transcript: conv(1, 2) });
  const gone = h.session('rm-a', { regName: 'catchup', transcript: conv(11, 12) });
  h.start();
  await h.send({ type: 'color', id: old.id, color: '#ffd3b6' });
  await downWithTheMachine(h, old, gone);
  await h.send({ type: 'dismiss', id: gone.id });
  eq(h.row('rm-a').dismissed, true);
  h.advance(60e3);
  h.session('aws-b', { regName: 'aws-move-op7', transcript: [derived(h, 'aws-b', [{ id: h.id('desk'), via: 'launch', started: old.id }, { id: old.id, via: 'fork' }]), ...conv(21, 22)] });
  h.session('rm-b', { regName: 'catchup', transcript: [derived(h, 'rm-b', [{ id: gone.id, via: 'fork' }]), ...conv(31, 32)] });
  h.step();
  eq(h.row('aws-a'), undefined); eq(h.row('aws-b').color, '#ffd3b6');
  eq(h.row('rm-a'), undefined, 'gone from Removed: the live copy stands for it');
});

withHarness('resumed again and again: a chain shows once, as its newest; ended, it shows not running once', async h => {
  const a = h.session('chain-a', { regName: 'kit-lead-76', transcript: conv(1, 2) });
  h.start();
  await h.send({ type: 'note', id: a.id, text: 'the kit lead' });
  await downWithTheMachine(h, a);
  h.advance(60e3);
  const b = h.session('chain-b', { regName: 'kit-lead-76', transcript: [...conv(1, 2), ...conv(3, 4)] }); h.step();
  eq(h.row('chain-a'), undefined); eq(h.row('chain-b').note, 'the kit lead');
  await downWithTheMachine(h, b);
  eq(h.row('chain-b').status, 'offline', 'the newest copy ended: not running');
  eq(named(h, 'kit-lead-76').length, 1, 'once: the oldest stays gone');
  h.advance(60e3);
  h.session('chain-c', { regName: 'kit-lead-76', transcript: [...conv(1, 2, 3, 4), ...conv(5, 6)] }); h.step();
  same(named(h, 'kit-lead-76').map(r => r.id), [h.id('chain-c')]);
  eq(h.row('chain-c').note, 'the kit lead');
});

withHarness('resumed under a new id: two stopped links of one chain hand on to the live end, the newer one winning', async h => {
  // Both saved from before the panel learned to merge them, side by side.
  h.transcript('two-a', conv(1, 2)); h.transcript('two-b', conv(1, 2, 3, 4));
  const entry = (name, since) => ({ id: h.id(name), cwd: h.proj, name: 'op', handle: 'op', since, startedAt: since });
  h.globalState.update(OPEN_KEY, [entry('two-a', h.now - 2 * H), entry('two-b', h.now - H)]);
  h.globalState.update('claudeSessions.colors', [[h.id('two-a'), '#ff8b94'], [h.id('two-b'), '#dcedc1']]);
  h.globalState.update('claudeSessions.notes', [[h.id('two-a'), 'from the first']]);
  h.start();
  eq(named(h, 'op').length, 2);
  h.session('two-c', { regName: 'op', transcript: conv(1, 2, 3, 4, 5, 6) }); h.step();
  same(named(h, 'op').map(r => r.id), [h.id('two-c')]);
  eq(h.row('two-c').color, '#dcedc1', 'the newer link\'s color'); eq(h.row('two-c').note, 'from the first');
});

withHarness('not a resume: a same-name session, a sibling fork, a launched sub-session, and a live old id all stay', async h => {
  const same1 = h.session('same-a', { regName: 'desk-86', transcript: conv(1, 2) });
  const sib = h.session('sib-a', { regName: 'sib', transcript: conv(11, 12, 13, 14) });
  const parent = h.session('par-a', { regName: 'desk-90', transcript: conv(21, 22) });
  const live = h.session('live-a', { regName: 'twin', transcript: conv(31, 32) });
  h.start();
  await downWithTheMachine(h, same1, sib, parent);
  h.advance(60e3);
  h.session('same-b', { regName: 'desk-86', transcript: conv(5, 6) });
  h.session('sib-b', { regName: 'sib', transcript: [...conv(11, 12), ...conv(15, 16)] });
  h.session('par-b', { regName: 'desk-91', transcript: [derived(h, 'par-b', [{ id: parent.id, via: 'launch', started: h.id('par-b') }]), ...conv(25, 26)] });
  h.session('live-b', { regName: 'twin', transcript: [derived(h, 'live-b', [{ id: live.id, via: 'fork' }]), ...conv(31, 32, 33, 34)] });
  h.step();
  eq(h.row('same-a').status, 'offline', 'same name, nothing shared');
  eq(h.row('sib-a').status, 'offline', 'same start, but its own later turns are not in the other');
  eq(h.row('par-a').status, 'offline', 'it launched the new one; the new one does not carry it on');
  eq(h.row('live-a').status, 'idle', 'running itself: never hidden');
  eq(h.row('live-b').status, 'idle');
});

withHarness('a fork you went back to: the original, written after the fork started, is not carried on', async h => {
  const a = h.session('orig', { regName: 'orig', transcript: conv(1, 2) });
  h.start();
  h.advance(60e3);
  const f = h.session('fork', { regName: 'orig-fork', transcript: [derived(h, 'fork', [{ id: a.id, via: 'fork' }]), ...conv(1, 2, 3, 4)] }); h.step();
  h.advance(5 * 60e3); h.transcript('orig', conv(7, 8)); // you went on in the original
  await a.end(); h.step(); h.restart();
  eq(h.row('orig').status, 'offline'); eq(h.row('fork').status, 'idle'); eq(f.id, h.id('fork'));
});

withHarness('auto-close: a lead resumed under a new id keeps its role\'s protection until it takes the role again', async h => {
  const old = h.session('desk-a', { regName: 'desk-87', transcript: conv(1, 2, 3, 4) });
  h.hive({ dir: 'role', from: 'desk-87', fromId: old.id, workspace: h.proj, area: 'hire', role: 'desk' });
  h.start();
  await downWithTheMachine(h, old);
  h.advance(60e3);
  const b = h.session('desk-b', { regName: 'desk-87', transcript: [...conv(1, 2, 3, 4), ...conv(5, 6)] });
  const other = h.session('other', { transcript: conv(21, 22) });
  h.step(); eq(h.row('desk-a'), undefined, 'carried on');
  h.step(5 * H); await other.gone(); h.step();
  assert.ok(b.alive(), 'the resumed desk is not stopped'); eq(h.row('other').status, 'asleep');
});

// ---- crash leftovers leave (e1210-17 E) ------------------------------------------------------------

// The daemon's record for a job whose process died under it (12-10 05:24): `failed`.
function failedJob(h, name, regName, created) {
  const id = h.id(name);
  const dir = path.join(h.home, '.claude/jobs', id.slice(0, 8));
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, 'state.json'), JSON.stringify({ state: 'failed', sessionId: id, name: regName,
    createdAt: new Date(created).toISOString(), updatedAt: new Date(h.now).toISOString() }));
}
// A later job by the same name: `claude --bg --resume` carried the session on under a new id.
function laterJob(h, name, regName, created, state = 'stopped') {
  const id = h.id(name);
  const dir = path.join(h.home, '.claude/jobs', id.slice(0, 8));
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, 'state.json'), JSON.stringify({ state, sessionId: id, name: regName,
    createdAt: new Date(created).toISOString(), updatedAt: new Date(h.now).toISOString() }));
}

withHarness('a failed job whose session went on as a newer job, or that the hive closed by name, leaves; another stays', async h => {
  const sessions = [['dsk', 'desk-96'], ['ops', 'aws-move-op13'], ['stg', 'staging-move-now'], ['crw', 'runner-builder-mc']]
    .map(([n, reg]) => [n, reg, h.session(n, { bg: true, regName: reg, transcript: [L.stamped('Working.', h.now)] })]);
  h.start(); h.step();
  h.stop();   // the crash: VS Code and every session go down together
  for (const [n, reg, s] of sessions) { await s.end(); failedJob(h, n, reg, h.now - 2 * H); }
  h.advance(60e3); h.start(); h.step();
  for (const [n] of sessions) eq(h.row(n).status, 'offline', `${n}: not running, before anything carries it on`);
  laterJob(h, 'cpd', 'desk-96', h.now);                 // resumed under a new id, then stopped
  laterJob(h, 'cpc', 'runner-builder-mc', h.now);       // a crew copy, which the hive then closed
  h.hive({ dir: 'closed', from: 'kit-lead-90', fromId: h.id('kit-lead-90'), workspace: h.proj, to: 'aws-move-op13', toId: h.id('cpo'), as: 'its parent' });
  h.step();
  eq(h.row('dsk'), undefined, 'a newer job carries the same session');
  eq(h.row('ops'), undefined, 'the hive closed that name since the job began');
  eq(h.row('crw'), undefined);
  eq(h.row('stg').status, 'offline', 'nothing carried it on: its work may be lost, so it stays');
  eq(h.rows.filter(r => r.dismissed).length, 0, 'gone, not into Removed');
  h.restart();
  eq(h.row('dsk'), undefined); eq(h.row('ops'), undefined); eq(h.row('stg').status, 'offline');
});

withHarness('a closed name from before the failed job began does not hide it', async h => {
  const s = h.session('old', { bg: true, regName: 'desk-95', transcript: [L.stamped('Working.', h.now)] });
  h.hive({ dir: 'closed', from: 'desk-94', fromId: h.id('desk-94'), workspace: h.proj, to: 'desk-95', toId: h.id('od95'), as: 'its parent' });
  h.advance(H);
  h.start(); h.step(); h.stop();
  await s.end(); failedJob(h, 'old', 'desk-95', h.now - 30 * 60e3);
  h.advance(60e3); h.start(); h.step();
  eq(h.row('old').status, 'offline');
});

// ---- finished crew sessions leave; closed sessions keep their rows until you remove them (e1208-24, e1213-110) ----

// `hive.py close` as it logs it: `by` closed `name`.
function hiveClosed(h, name, regName, by = 'kit-lead-9', as = 'its parent') {
  h.hive({ dir: 'closed', from: by, fromId: h.id(by), workspace: h.proj, to: regName, toId: h.id(name), as });
}
// A successor's sub-session record (children.json) naming the session it carries on.
function successorOf(h, next, name, regName) {
  h.hiveChild(next, 'kit-lead-9', { state: '/work/state.md', successorOf: regName, successorOfId: h.id(name) });
}

withHarness('a crew session the hive closed keeps its row, red and saying who closed it, until you remove it (e1213-110)', async h => {
  const s = h.session('b1close', { bg: true, regName: 'runner-builder-b1', transcript: [L.stamped('Debrief sent.', h.now)] });
  h.start();
  bgJob(h, 'b1close', { state: 'done', needs: '' });
  h.hiveMark('b1close', 'done', { how: 'final debrief' });
  await s.end(); h.step(); h.step(31e3);
  eq(h.row('b1close').attention, 'closable', 'before the close: ready to close, asleep');
  eq(h.row('b1close').closedBy, '', 'not closed yet');
  hiveClosed(h, 'b1close', 'runner-builder-b1');
  h.step(); h.step(31e3);
  eq(h.row('b1close').attention, 'closable', 'closed: still on the list, red');
  eq(h.row('b1close').closedBy, 'kit-lead-9');
  eq(h.row('b1close').dismissed, false);
  h.restart();
  eq(h.row('b1close').closedBy, 'kit-lead-9', 'still there after a restart');
  await h.send({ type: 'dismiss', id: s.id }); h.step();
  eq(h.row('b1close'), undefined, 'your X: gone (the crew leaves no row in Removed)');
});

withHarness('a closed session opened again since its close is no longer read as closed', async h => {
  const s = h.session('b2again', { bg: true, regName: 'runner-builder-b2', transcript: [L.stamped('Debrief sent.', h.now)] });
  h.start();
  hiveClosed(h, 'b2again', 'runner-builder-b2');
  h.advance(5 * 60e3);
  h.transcript('b2again', [L.stamped('One more thing, done.', h.now)]);   // written well after the close
  bgJob(h, 'b2again', { state: 'done', needs: '' });   // and retired again since
  await s.end(); h.step(); h.step(31e3);
  eq(h.row('b2again').status, 'asleep');
});

withHarness('any other session the hive closed keeps its row until your X puts it into Removed (e1213-110)', async h => {
  const s = h.session('kidclose', { bg: true, transcript: [L.stamped('Debrief sent.', h.now)] });
  h.start();
  bgJob(h, 'kidclose', { state: 'done', needs: '' });
  h.hiveMark('kidclose', 'done', { how: 'final debrief' });
  hiveClosed(h, 'kidclose', 'kidclose', 'desk-88');
  await s.end(); h.step(); h.step(31e3); h.step(H);
  eq(h.row('kidclose').dismissed, false, 'still listed');
  eq(h.row('kidclose').closedBy, 'desk-88'); eq(h.row('kidclose').attention, 'closable');
  await h.send({ type: 'dismiss', id: s.id }); h.step(31e3);
  eq(h.row('kidclose').dismissed, true, 'in Removed once you remove it');
  await h.send({ type: 'restore', id: s.id }); h.step(); h.step(31e3);
  eq(h.row('kidclose').dismissed, false, 'brought back, it stays');
});

withHarness('a session the hive closed while VS Code ran keeps its row though it ended here (e1213-110)', async h => {
  const s = h.session('vskid', { transcript: [L.stamped('Debrief sent.', h.now)] });
  const t = h.session('vsother', { transcript: [L.stamped('Done.', h.now)] });
  h.start();
  h.hiveMark('vskid', 'done', { how: 'final debrief' });
  hiveClosed(h, 'vskid', 'vskid', 'desk-112');
  await s.end(); await t.end(); h.step(); h.step(31e3); h.step(60e3);
  eq(h.row('vskid').status, 'offline'); eq(h.row('vskid').closedBy, 'desk-112'); eq(h.row('vskid').attention, 'closable');
  eq(h.row('vsother'), undefined, 'one nobody closed that you ended here still leaves, as before');
});

withHarness('a crew session that handed its work to a successor leaves once it stops, asleep or not running', async h => {
  const a = h.session('a1hand', { bg: true, regName: 'runner-builder-a1', transcript: [L.stamped('Handed off.', h.now)] });
  const k = h.session('k6hand', { bg: true, regName: 'kit-lead-6', transcript: [L.stamped('Handed off.', h.now)] });
  h.start();
  bgJob(h, 'a1hand', { state: 'done', needs: '' });
  h.hiveMark('a1hand', 'paused', { what: 'your landing word' });   // its last line before the hand-off
  successorOf(h, 'runner-builder-a1b', 'a1hand', 'runner-builder-a1');
  await a.end(); h.step(); h.step(31e3);
  eq(h.row('a1hand'), undefined, 'asleep and handed off: gone');
  await k.end(); h.step(); h.restart();   // ended in a crash: not running
  eq(h.row('k6hand').status, 'offline', 'no successor yet: it keeps its row');
  successorOf(h, 'kit-lead-7', 'k6hand', 'kit-lead-6');
  h.step();
  eq(h.row('k6hand'), undefined, 'not running and handed off: gone');
});

withHarness('a crew session handed off under another id is found by its name', async h => {
  const k = h.session('k6bname', { bg: true, regName: 'kit-lead-6', transcript: [L.stamped('Handed off.', h.now)] });
  h.start();
  bgJob(h, 'k6bname', { state: 'done', needs: '' });
  h.hiveChild('kit-lead-7', 'kit-lead-5', { state: '/work/state.md', successorOf: 'kit-lead-6', successorOfId: 'some-older-id' });
  await k.end(); h.step(); h.step(31e3);
  eq(h.row('k6bname'), undefined);
});

withHarness('a crew session that died with nobody carrying its work keeps its row', async h => {
  const b = h.session('b3dead', { bg: true, regName: 'runner-builder-b3', transcript: [L.stamped('Running the suites.', h.now)] });
  h.start();
  await b.end(); h.step(); h.restart();
  eq(h.row('b3dead').status, 'offline');
});

withHarness('a running crew session that handed off stays, ready to close, whatever it wrote after the hand-off', h => {
  h.session('k77live', { regName: 'kit-lead-77', transcript: [L.stamped('Handed to kit-lead-78.', h.now)] });
  h.start();
  h.hiveMark('k77live', 'done', { how: 'handed off to kit-lead-78', handoff: true, successorName: 'kit-lead-78' });
  successorOf(h, 'kit-lead-78', 'k77live', 'kit-lead-77');
  h.step();
  h.hiveMark('k77live', 'paused', { what: 'the suites' });
  h.hiveMark('k77live', 'cleared', { by: 'an edit of state.md', was: 'paused' });
  h.step();
  eq(h.row('k77live').status, 'idle'); eq(h.row('k77live').attention, 'closable');
});

withHarness('a Desk that handed off is left as it was: asleep, never hidden', async h => {
  const d = h.session('d1desk', { bg: true, regName: 'desk-87', transcript: [L.stamped('Handed to desk-88.', h.now)] });
  h.start();
  bgJob(h, 'd1desk', { state: 'done', needs: '' });
  h.hiveMark('d1desk', 'done', { how: 'handed off to desk-88' });
  successorOf(h, 'desk-88', 'd1desk', 'desk-87');
  await d.end(); h.step(); h.step(31e3);
  eq(h.row('d1desk').status, 'asleep'); eq(h.row('d1desk').dismissed, false);
});

withHarness('a filed session the hive closed stays in its folder (e1213-110)', async h => {
  const f = h.session('filedkid', { transcript: [L.stamped('Debrief sent.', h.now)] });
  h.start();
  h.answers.push('Later'); await h.send({ type: 'newFolder', id: f.id });
  await f.end(); h.step(); h.step(31e3);
  h.restart();   // the saved list no longer holds it: only the folder does
  eq(h.row('filedkid').folder, 'Later');
  hiveClosed(h, 'filedkid', 'filedkid', 'desk-88');
  h.step();
  eq(h.row('filedkid').dismissed, false); eq(h.row('filedkid').folder, 'Later'); eq(h.row('filedkid').closedBy, 'desk-88');
});

withHarness('a crew session the hive closed after it handed off keeps its row too (e1213-110)', async h => {
  const k = h.session('k6closed', { bg: true, regName: 'kit-lead-6', transcript: [L.stamped('Handed off.', h.now)] });
  h.start();
  bgJob(h, 'k6closed', { state: 'done', needs: '' });
  h.hiveMark('k6closed', 'done', { how: 'handed off to kit-lead-7', handoff: true, successorName: 'kit-lead-7' });
  successorOf(h, 'kit-lead-7', 'k6closed', 'kit-lead-6');
  hiveClosed(h, 'k6closed', 'kit-lead-6', 'kit-lead-7', 'the kit-lead for runner (handed off)');
  await k.end(); h.step(); h.step(31e3);
  eq(h.row('k6closed').closedBy, 'kit-lead-7'); eq(h.row('k6closed').attention, 'closable');
});

withHarness('a running crew session that handed off reads ready to close while it still watches', h => {
  h.session('k78watch', { regName: 'kit-lead-78', status: 'shell', transcript: [L.stamped('Handed to kit-lead-79.', h.now)] });
  h.session('b5watch', { regName: 'runner-builder-b5', status: 'shell', transcript: [L.stamped('Debrief sent.', h.now)] });
  h.start();
  h.hiveMark('k78watch', 'done', { how: 'handed off to kit-lead-79', handoff: true });
  h.hiveMark('b5watch', 'done', { how: 'final debrief' });
  h.step();
  eq(h.row('k78watch').status, 'watching'); eq(h.row('k78watch').attention, 'closable');
  eq(h.row('b5watch').attention, null, 'an ordinary mark still waits for idle');
});

withHarness('a kit lead\'s errand started with a state file under another crew name is no hand-off: the lead keeps its row', async h => {
  const k = h.session('k9lead', { bg: true, regName: 'kit-lead-9', transcript: [L.stamped('Started triage.', h.now)] });
  h.start();
  bgJob(h, 'k9lead', { state: 'done', needs: '' });
  h.hiveChild('runner-triage-9', 'kit-lead-9', { state: '/work/state.md', successorOf: 'kit-lead-9', successorOfId: h.id('k9lead'), successor: false });
  await k.end(); h.step(); h.step(31e3);
  eq(h.row('k9lead').status, 'asleep');
});

// ---- Codex sessions (codex.js; the register codex-shared keeps) ----

withHarness('a Codex session runs, needs you, replies, with the sounds and badge of any other', h => {
  h.session('claude', { transcript: [L.text('hi')] });
  const c = h.codex('cx', { status: 'busy', title: 'Audit the retry path' });
  h.start();
  eq(h.row('cx').name, 'Audit the retry path'); eq(h.row('cx').codex, true); eq(h.row('claude').codex, false);
  eq(h.row('cx').status, 'busy');
  c.asked('Audit the retry path');
  h.takeSounds();
  c.set('waiting', { waitingFor: 'your permission' }); h.step();
  eq(h.row('cx').attention, 'waiting'); eq(h.row('cx').waitingFor, 'your permission');
  same(h.takeSounds(), ['waiting']); eq(h.badge, 1);
  c.set('busy'); h.step();
  eq(h.row('cx').attention, null);
  c.replied(words(230) + '\n\n1. Keep it?'); c.set('idle'); h.step();
  eq(h.row('cx').attention, 'ready'); eq(h.row('cx').cost.decisions, 1);
  same(h.takeSounds(), ['ready']); eq(h.badge, 1);
  eq(h.snapshot().rows.find(r => r.id === c.id).codex, true);
});

withHarness('a click opens a Codex session in the Codex editor, in the tab it already has', async h => {
  const c = h.codex('cx', { status: 'busy' });
  h.start(); c.set('idle'); h.step();
  await h.send({ type: 'focus', id: c.id });
  const [cmd, uri, editor, how] = h.executed.at(-1);
  same([cmd, String(uri), editor, how.viewColumn], ['vscode.openWith', `openai-codex://route/local/${c.id}`, 'chatgpt.conversationEditor', -1]);
  eq(h.row('cx').attention, null, 'read');
  h.tabGroups = [{ viewColumn: 1, tabs: [{ input: {} }] }, { viewColumn: 2, tabs: [{ input: { uri } }] }];
  await h.send({ type: 'focus', id: c.id });
  eq(h.executed.at(-1)[3].viewColumn, 2);
});

withHarness('a click opens a Codex session in the sidebar where Claude sessions open there', async h => {
  const c = h.codex('cx', { status: 'idle' });
  h.config.preferredLocation = 'sidebar';
  h.start(); h.step();
  await h.send({ type: 'focus', id: c.id });
  same(h.links, [`vscode://openai.chatgpt/local/${c.id}`]);
  same(h.executed.filter(x => x[0] === 'vscode.openWith'), []);
  h.linkTaken = false;
  await h.send({ type: 'focus', id: c.id });
  eq(h.executed.at(-1)[0], 'vscode.openWith', 'a tab when the link is not taken');
  const uri = h.executed.at(-1)[1]; h.linkTaken = true;
  h.tabGroups = [{ viewColumn: 2, tabs: [{ input: { uri } }] }];
  await h.send({ type: 'focus', id: c.id });
  eq(h.links.length, 2, 'its own tab is shown instead'); eq(h.executed.at(-1)[3].viewColumn, 2);
});

withHarness('a window on its own Codex server offers a reload instead of a session it cannot open', async h => {
  const c = h.codex('cx', { status: 'busy' }); c.asked('Look at it');
  Object.assign(h.config, { preferredLocation: 'sidebar', cliExecutable: '/x/codex/codex-shared' });
  h.start(); c.replied('Done.'); c.set('idle'); h.step();
  const old = h.windowCodex('/ext/openai.chatgpt/bin/codex');
  await h.send({ type: 'focus', id: c.id });
  same(h.links, []); same(h.executed.filter(x => x[0] === 'vscode.openWith'), []);
  assert.ok(/Reload the window/.test(h.warned.at(-1)));
  eq(h.row('cx').attention, 'ready', 'still unread: nothing opened');
  h.warnPick = 'Reload Window'; await h.send({ type: 'focus', id: c.id });
  same(h.executed.at(-1), ['workbench.action.reloadWindow']);
  h.config.cliExecutable = undefined; await h.send({ type: 'focus', id: c.id });
  assert.ok(/chatgpt\.cliExecutable/.test(h.warned.at(-1)), 'a reload alone would not help'); eq(h.executed.filter(x => x[0] === 'workbench.action.reloadWindow').length, 1);
  await old.end();
  const joined = h.windowCodex('python3 -I /x/codex/codex-shared');
  await h.send({ type: 'focus', id: c.id });
  eq(h.links.length, 1);
  await joined.end();
});

withHarness('the X on a working Codex session asks, then interrupts its turn, which is no reply', async h => {
  const c = h.codex('cx', { status: 'busy' }); c.asked('Audit the retry path');
  h.start(); h.step();
  h.confirm = undefined; await h.send({ type: 'dismiss', id: c.id });
  eq(h.row('cx').dismissed, false); same(c.calls(), []);
  h.confirm = 'Stop and remove'; h.takeSounds(); await h.send({ type: 'dismiss', id: c.id });
  same(c.calls(), ['--stop ' + c.id]); h.step(); h.step();
  eq(h.row('cx').dismissed, true); same(h.takeSounds(), []); eq(h.badge, 0);
  c.set('busy'); c.asked('Go on after all'); h.step();
  eq(h.row('cx').dismissed, false, 'a new turn brings it back');
  c.set('waiting', { waitingFor: 'your permission' }); h.step();
  same(h.takeSounds(), ['waiting']); eq(h.badge, 1);
});

withHarness('a Codex turn that stops without finishing reads cut off; one whose file says so late is ready', h => {
  const c = h.codex('cx', { status: 'busy' }); c.asked('Audit the retry path');
  h.start(); h.step(); h.takeSounds();
  c.set('idle'); h.step();
  eq(h.row('cx').attention, null); eq(h.row('cx').cutOff, true); same(h.takeSounds(), []);
  c.replied('Two gaps.'); h.step();
  eq(h.row('cx').attention, 'ready'); eq(h.row('cx').cutOff, false); same(h.takeSounds(), ['ready']);
});

withHarness('a Codex session that could not be stopped stays listed', async h => {
  const c = h.codex('cx', { status: 'busy', stopWorks: false });
  h.start();
  h.confirm = 'Stop and remove'; await h.send({ type: 'dismiss', id: c.id });
  eq(h.row('cx').dismissed, false);
});

withHarness('a Codex reply stays green until you open it, through a restart and hours at its prompt', h => {
  const c = h.codex('cx', { status: 'busy' });
  h.start(); c.set('idle', { loaded: false }); h.step();
  eq(h.row('cx').status, 'idle', 'freed by its server alone: idle, not asleep');
  h.step(6 * 3600e3); h.step();
  eq(h.row('cx').attention, 'ready'); eq(h.row('cx').status, 'asleep', 'auto-close: asleep, like a Claude session');
  same(c.calls(), [], 'already freed: nothing to ask of Codex');
  h.restart();
  eq(h.row('cx').status, 'asleep'); eq(h.row('cx').attention, 'ready'); eq(h.row('cx').canStop, false);
});

withHarness('a Codex session put to sleep falls asleep once its server frees it, and wakes when it is held again', async h => {
  const c = h.codex('cx', { status: 'busy' }); c.asked('Audit the retry path');
  h.start(); c.replied('Two gaps.'); c.set('idle'); h.step();
  eq(h.row('cx').attention, 'ready');
  await h.send({ type: 'sleep', id: c.id });
  same(c.calls(), ['--sleep ' + c.id]);
  h.step();
  eq(h.row('cx').status, 'asleep'); eq(h.row('cx').stopping, false); eq(h.row('cx').attention, 'ready', 'still unread');
  same(h.warned, []);
  h.restart(); eq(h.row('cx').status, 'asleep', 'every window, and after a restart');
  c.set('idle', { loaded: true }); h.step(); h.step();
  eq(h.row('cx').status, 'idle'); eq(h.row('cx').stopping, false);
  c.set('busy'); h.step(); eq(h.row('cx').status, 'busy');
  c.set('idle'); h.step();
  await h.send({ type: 'sleep', id: c.id }); h.step();
  eq(h.row('cx').status, 'asleep', 'it sleeps again');
});

withHarness('a Codex session reads falling asleep until its server frees it, and stays awake if it never does', async h => {
  const c = h.codex('cx', { sleepWorks: false });
  h.start(); h.step();
  const asked = h.send({ type: 'sleep', id: c.id });
  h.step(); eq(h.row('cx').stopping, true);
  await asked; h.step();
  eq(h.row('cx').stopping, false); eq(h.row('cx').status, 'idle');
  assert.match(h.warned.at(-1), /couldn't put "cx" to sleep: Codex still holds it/);
  c.set('idle', { loaded: false }); h.step(); eq(h.row('cx').status, 'idle', 'freed later by itself: not slept');
});

withHarness('a Codex session at work or waiting on you is not put to sleep, by hand or by auto-close', async h => {
  const b = h.codex('b', { status: 'busy' }); const w = h.codex('w', { status: 'waiting' }); const k = h.codex('k');
  h.start(); h.step();
  await h.send({ type: 'sleep', id: b.id }); await h.send({ type: 'sleep', id: w.id });
  same(b.calls(), []); assert.match(h.told.at(-1), /at work or waiting on you/);
  await h.send({ type: 'keep', id: k.id }); eq(h.row('k').keep, true);
  for (let i = 0; i < 6; i++) h.step(H);
  await h.pause();
  same(b.calls(), []); eq(h.row('b').status, 'busy'); eq(h.row('w').status, 'waiting'); eq(h.row('k').status, 'idle');
});

withHarness('auto-close tries a Codex session it could not put to sleep again only an hour later, and leaves an unused chat', async h => {
  const u = h.codex('u'); u.set('idle', { ran: false }); const c = h.codex('cx', { sleepWorks: false }); // one fake tool for both: the last one's
  h.start();
  h.step(4.1 * H); await h.pause(400);
  for (let i = 0; i < 5; i++) { h.step(60e3); await h.pause(100); }
  same(c.calls(), ['--sleep ' + c.id], 'once, not on every look'); eq(h.row('cx').stopping, false); eq(h.row('cx').status, 'idle');
  h.step(H); await h.pause(400);
  eq(c.calls().length, 2);
  eq(h.row('u').status, 'idle');
  await h.send({ type: 'sleep', id: u.id });
  assert.match(h.warned.at(-1), /nothing has been written in it yet/);
});

withHarness('the X on an idle Codex session removes it and puts nothing to sleep', async h => {
  const c = h.codex('cx');
  h.start(); h.step();
  await h.send({ type: 'dismiss', id: c.id });
  eq(h.row('cx').dismissed, true); same(c.calls(), []);
});

withHarness('auto-close puts a Codex session quiet for 4 hours to sleep', async h => {
  const c = h.codex('cx'); const d = h.codex('d');
  h.start();
  h.step(3.9 * H); await h.pause(); same(c.calls(), []);
  d.set('idle'); h.step(0.2 * H); await h.pause(400); h.step();
  same(c.calls(), ['--sleep ' + c.id]); eq(h.row('cx').status, 'asleep'); eq(h.row('d').status, 'idle');
});

withHarness('a Codex session whose register has no writer left does not read as running', h => {
  const c = h.codex('cx', { status: 'busy' });
  c.set('busy', { procStart: '1' });
  h.start();
  eq(h.row('cx').status, 'idle');
});

withHarness('a Codex session keeps a folder, a color and a note, and another folder\'s stays out of this window', async h => {
  const c = h.codex('cx'); h.codex('far', { cwd: h.other });
  h.start();
  h.answers.push('Audits'); await h.send({ type: 'newFolder', id: c.id });
  await h.send({ type: 'color', id: c.id, color: '#7bbee0' }); await h.send({ type: 'note', id: c.id, text: 'compare with Opus' });
  h.restart();
  same([h.row('cx').folder, h.row('cx').color, h.row('cx').note], ['Audits', '#7bbee0', 'compare with Opus']);
  eq(h.row('far'), undefined);
});

withHarness('a Codex session gets its ASKED / NOW line from its own file', async h => {
  h.config.recaps = true; h.recapReply('{"asked":"Audit the retry path","now":"Two gaps found"}');
  const c = h.codex('cx', { status: 'busy' });
  c.asked('Audit the retry path'); c.asked('<cross-session-message from-name="desk-9">\nalso the queue\n</cross-session-message>'); c.replied('Two gaps.'); c.set('idle');
  h.start(); await h.recapsDone(); h.refresh();
  same(h.row('cx').recap, { asked: 'Audit the retry path', now: 'Two gaps found' });
  assert.match(h.recapCalls()[0], /\(message from session desk-9\) also the queue/);
});

withHarness('while the register\'s writer restarts, a running Codex session stays running and its real end is the one that counts', h => {
  const c = h.codex('cx', { status: 'busy' }); c.asked('Audit');
  const alive = c.rec.procStart;
  h.start(); h.takeSounds();
  c.set('busy', { procStart: '1' }); h.step();
  eq(h.row('cx').status, 'busy'); same(h.takeSounds(), []);
  c.set('busy', { procStart: alive }); h.step(); same(h.takeSounds(), []);
  c.replied('Done.'); c.set('idle'); h.step();
  eq(h.row('cx').attention, 'ready'); same(h.takeSounds(), ['ready']);
});

withHarness('a Codex session whose register stays without a writer ends up idle, with no ready', h => {
  const c = h.codex('cx', { status: 'waiting' }); c.asked('Audit');
  h.start(); h.takeSounds();
  c.set('waiting', { procStart: '1' }); h.step();
  eq(h.row('cx').attention, 'waiting');
  h.step(3 * 60e3);
  eq(h.row('cx').status, 'idle'); eq(h.row('cx').attention, null); same(h.takeSounds(), []);
});

withHarness('a Codex session out of the register leaves the panel, filed in a folder or not', async h => {
  const a = h.codex('a'), b = h.codex('b');
  h.start();
  h.answers.push('Audits'); await h.send({ type: 'newFolder', id: b.id });
  a.gone(); b.gone(); h.step();
  eq(h.row('a'), undefined); eq(h.row('b'), undefined);
  h.restart();
  eq(h.row('a'), undefined); eq(h.row('b'), undefined);
});

withHarness('an unnamed Codex session is not crew because its prompt starts like a crew name', h => {
  const c = h.codex('cx', { status: 'busy', title: 'kit-lead-104 asked: check the gate' });
  c.set('busy', { named: false });
  h.start(); c.set('idle', { named: false }); h.step();
  eq(h.row('cx').crew, false); eq(h.row('cx').attention, 'ready');
});

// ---- the conversation away mode asks to have back (reopen.js) -----------------

const reopen = require('../reopen');
const wait = ms => new Promise(r => setTimeout(r, ms));

function ask(home, sessionId, cwd, at) {
  fs.mkdirSync(path.dirname(reopen.file(home)), { recursive: true });
  fs.writeFileSync(reopen.file(home), JSON.stringify({ sessionId, cwd, at }));
}

withHarness('the conversation asked for after away mode reopened VS Code is opened once', async h => {
  h.start();
  ask(h.home, 'abc-1', h.proj, Date.now());
  h.advance(Date.now() - h.now);
  await wait(1500);
  same(h.executed.filter(a => a[0] === 'claude-vscode.editor.open').map(a => a[1]), ['abc-1']);
  eq(fs.existsSync(reopen.file(h.home)), false);
});

test('a request that is old, for another window or not a session id is left alone', () => {
  const home = fs.mkdtempSync(path.join(require('os').tmpdir(), 'csp-reopen-'));
  const owns = cwd => cwd === '/mine';
  eq(reopen.asked(home, owns, 10e6), null);
  for (const [id, cwd, at] of [['a', '/mine', 10e6 - reopen.FRESH_MS], ['a', '/theirs', 10e6], ['a; rm', '/mine', 10e6]]) {
    ask(home, id, cwd, at);
    eq(reopen.asked(home, owns, 10e6), null);
  }
  ask(home, 'a', '/mine', 10e6);
  eq(reopen.asked(home, owns, 10e6), 'a');
  reopen.done(home);
  eq(reopen.asked(home, owns, 10e6), null);
  fs.rmSync(home, { recursive: true, force: true });
});
