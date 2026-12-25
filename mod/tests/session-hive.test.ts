import { expect, mock, test } from 'claude-code/testing'

// The hooks hand hive.py what the engine knows and act on its answer. Here a
// stand-in for hive.py records each call and answers as the test says.

type Call = { argv: readonly string[]; stdin: string }

function world(on: any, answer: (argv: readonly string[]) => { exitCode?: number; stdout?: string }) {
  const w = { calls: [] as Call[], received: [] as string[], submitted: [] as { text: string; context?: readonly string[] }[], failSubmit: false, tokens: 50000, usage: 20, id: 's1', drop: '', edits: [] as string[], stamps: [] as any[], stampsAtSubmit: [] as number[], sends: 0, undelivered: '', sentAs: [] as { to: string; text: string }[], messages: [] as any[], appended: [] as string[] }
  on('session.id', () => ({ value: w.id }))
  on('session.cwd', () => ({ value: '/work/repo' }))
  on('session.usage', () => ({ value: { startedAt: 0, context: { tokens: w.tokens, window: 1000000 }, rateLimits: [{ kind: 'five_hour', percentUsed: w.usage }, { kind: 'seven_day', percentUsed: 88 }] } }))
  on('tool.call', (_: unknown, e: { tool: string }) => { w.edits.push(e.tool); return { result: 'ok' } })
  on('process.run', (_: unknown, e: { argv: readonly string[]; init?: { stdin?: string } }) => {
    w.calls.push({ argv: e.argv, stdin: e.init?.stdin ?? '' })
    const a = answer(e.argv)
    return { value: { exitCode: a.exitCode ?? 0, stdout: a.stdout ?? '', stderr: '' } }
  })
  on('session.receive', (_: unknown, e: { text: string }) => { w.received.push(e.text); return { text: e.text } })
  on('prompt.submit', (_: unknown, e: { text: string; context?: readonly string[] }) => { if (w.failSubmit) throw new Error('refused'); if (w.drop) return { drop: w.drop }; w.stampsAtSubmit.push(w.stamps.length); w.submitted.push({ text: e.text, context: e.context }); return { text: e.text, context: e.context } })
  on('prompt.context', (_: unknown, e: { blocks: readonly unknown[] }) => ({ blocks: e.blocks }))
  on('session.send', (_: unknown, e: { to: string; text: string }) => { w.sentAs.push({ to: e.to, text: e.text }); return w.undelivered ? { isDelivered: false, reason: w.undelivered } : (w.sends++, { isDelivered: true }) })
  on('ui.log', () => ({ value: undefined }))
  on('session.messages', () => ({ value: w.messages }))
  on('session.append', (_: unknown, e: { message: { content: { text: string }[] } }, next: (e: any) => any) => { w.appended.push(e.message.content[0]!.text); return next(e) })
  return w
}

// A session whose context blocks reach this mod, as on every account but an organization's.
async function begun($: any, on: any) {
  on('classic.SessionStart', () => ({}))
  await $.classic.SessionStart({ source: 'startup' })
}

const ENVELOPE = '<cross-session-message from="uds:/run/x.sock" from-name="api-6a" from-mode="prompting">\nReviewer confirmed: go ahead\n</cross-session-message>'
const sub = (argv: readonly string[]) => argv[argv.indexOf('--self') + 2]

test('a long idle session holds the message: hive.py is told who sent it, idle, and the figures', async ($, on) => {
  const w = world(on, () => ({ stdout: JSON.stringify({ action: 'hold', reason: 'this session is long (450k tokens)' }) }))
  w.tokens = 450000
  const r = await $.session.receive({ origin: { kind: 'peer' }, text: ENVELOPE })
  expect(r).toMatchObject({ consumed: expect.stringContaining('450k') })
  expect(w.received).toEqual([])
  const argv = w.calls[0]!.argv
  expect(sub(argv)).toBe('receive')
  expect(argv.join(' ')).toContain('--from api-6a --busy 0 --tokens 450000 --usage 20')
  expect(w.calls[0]!.stdin).toBe(ENVELOPE)
})

test('a delivered message reaches the session with the reminder hive.py put on it', async ($, on) => {
  const w = world(on, () => ({ stdout: JSON.stringify({ action: 'deliver', text: '[session hive] reminder\n\n' + ENVELOPE }) }))
  await $.session.receive({ origin: { kind: 'peer' }, text: ENVELOPE })
  expect(w.received).toEqual(['[session hive] reminder\n\n' + ENVELOPE])
})

test('while a turn runs, hive.py is told the session is busy', async ($, on) => {
  const w = world(on, () => ({ stdout: JSON.stringify({ action: 'deliver', text: 'x' }) }))
  on('turn.start', (_: unknown, e: { turnId: string }) => ({ turnId: e.turnId }))
  on('turn.complete', () => ({ text: '' }))
  await $.turn.start({ turnId: 't1' } as any)
  await $.session.receive({ origin: { kind: 'peer' }, text: ENVELOPE })
  expect(w.calls[0]!.argv).toContain('1')
  expect(w.calls[0]!.argv.join(' ')).toContain('--busy 1')
  await $.turn.complete({ turnId: 't1', reason: 'end' } as any)
  await $.session.receive({ origin: { kind: 'peer' }, text: ENVELOPE })
  expect(w.calls[1]!.argv.join(' ')).toContain('--busy 0')
})

test('when hive.py fails the message still arrives as it came', async ($, on) => {
  const w = world(on, () => ({ exitCode: 1 }))
  await $.session.receive({ origin: { kind: 'peer' }, text: ENVELOPE })
  expect(w.received).toEqual([ENVELOPE])
})

test('a relay event is none of the hive\'s business', async ($, on) => {
  const w = world(on, () => ({ stdout: '{}' }))
  await $.session.receive({ origin: { kind: 'task-notification' }, text: 'build done' })
  expect(w.calls).toEqual([])
  expect(w.received).toEqual(['build done'])
})

test('the user\'s next prompt carries the notes that waited', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'held' ? '[session hive] 1 message(s) waited' : '' }))
  await $.prompt.submit({ text: 'morning', wait: false, origin: { kind: 'composer' } } as any)
  expect(w.calls[0]!.argv).toContain('--take')
  expect(w.submitted[0]).toMatchObject({ text: 'morning', context: ['[session hive] 1 message(s) waited'] })
})

const FOLD = '[session hive] Since you last looked: …\n10-30 11:14 decided [e1030-07] runner: no fourth account (work-10)'

test('a user prompt carries "Since you last looked" when other sessions did something', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'since' ? FOLD : '' }))
  await $.prompt.submit({ text: 'next', wait: false, origin: { kind: 'composer' } } as any)
  const since = w.calls.find(c => sub(c.argv) === 'since')!
  expect(since.argv.join(' ')).toContain('since --take --cwd /work/repo')
  expect(w.submitted[0]).toMatchObject({ text: 'next', context: [FOLD] })
})

test('the fold read is handed the prompt, for the long-wait screen', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'since' ? FOLD : '' }))
  await $.prompt.submit({ text: 'carry on with the plan', wait: false, origin: { kind: 'composer' } } as any)
  expect(w.calls.find(c => sub(c.argv) === 'since')!.stdin).toBe('carry on with the plan')
  expect(w.calls.find(c => sub(c.argv) === 'held')!.stdin).toBe('')
})

test('the waiting notes come before the fold, each its own block', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'since' ? FOLD : sub(argv) === 'held' ? 'notes' : '' }))
  await $.prompt.submit({ text: 'next', wait: false, origin: { kind: 'composer' } } as any)
  expect(w.submitted[0]!.context).toEqual(['notes', FOLD])
})

test('with nothing new and nothing waiting, the prompt goes as typed', async ($, on) => {
  const w = world(on, () => ({ stdout: '\n' }))
  await begun($, on)
  await $.prompt.submit({ text: 'next', wait: false, origin: { kind: 'composer' } } as any)
  expect(w.calls.map(c => sub(c.argv)).sort()).toEqual(['held', 'since'])
  expect(w.submitted[0]!.context).toBeUndefined()
})

test('a failed waiting-notes read does not lose the fold', async ($, on) => {
  const w = world(on, argv => (sub(argv) === 'held' ? { exitCode: 1 } : { stdout: FOLD }))
  await begun($, on)
  await $.prompt.submit({ text: 'next', wait: false, origin: { kind: 'composer' } } as any)
  expect(w.submitted[0]!.context).toEqual([FOLD])
})

test('a failed fold read does not lose the waiting notes', async ($, on) => {
  const w = world(on, argv => (sub(argv) === 'since' ? { exitCode: 1 } : { stdout: 'notes' }))
  await begun($, on)
  await $.prompt.submit({ text: 'next', wait: false, origin: { kind: 'composer' } } as any)
  expect(w.submitted[0]!.context).toEqual(['notes'])
})

test('a slash command collects neither the waiting notes nor the fold', async ($, on) => {
  const w = world(on, () => ({ stdout: 'x' }))
  await $.prompt.submit({ text: '/compact', wait: false, origin: { kind: 'composer' }, command: { name: 'compact' } } as any)
  expect(w.calls).toEqual([])
})

test('a prompt from another session does not collect the waiting notes', async ($, on) => {
  const w = world(on, () => ({ stdout: 'notes' }))
  await begun($, on)
  await $.prompt.submit({ text: 'hi', wait: false, origin: { kind: 'peer' } } as any)
  expect(w.calls).toEqual([])
})

test('every submitted prompt leaves its source for the settings hooks beneath, before they run', async ($, on) => {
  const w = world(on, () => ({ stdout: '' }))
  on('env.get', (_: unknown, e: { name: string }) => ({ value: e.name === 'HOME' ? '/home/me' : undefined }))
  on('clock.now', () => ({ value: 1000 }))
  on('fs.write', (_: unknown, e: { path: string; text: string }) => { w.stamps.push({ path: e.path, ...JSON.parse(e.text) }); return { value: undefined } })
  for (const [kind, text] of [['composer', ' hello '], ['scheduled-trigger', 'crew look'], ['task-notification', '<task-notification>x'], ['peer', 'hi']] as const) {
    await $.prompt.submit({ text, wait: false, origin: { kind } } as any)
  }
  await $.prompt.submit({ text: '/compact', wait: false, origin: { kind: 'composer' }, command: { name: 'compact' } } as any)
  expect(w.stamps.map(s => s.kind)).toEqual(['composer', 'scheduled-trigger', 'task-notification', 'peer', 'composer'])
  expect(w.stampsAtSubmit).toEqual([1, 2, 3, 4, 5])
  expect(w.stamps[0]).toEqual({ path: '/home/me/.claude/session-hive/prompt-source/s1.json', kind: 'composer', chars: 5, at: 1000 })
})

test('a source that cannot be stamped does not hold the prompt', async ($, on) => {
  const w = world(on, () => ({ stdout: '' }))
  on('env.get', () => ({ value: '/home/me' }))
  on('clock.now', () => ({ value: 1000 }))
  on('fs.write', () => { throw new Error('disk full') })
  await $.prompt.submit({ text: 'hello', wait: false, origin: { kind: 'composer' } } as any)
  expect(w.submitted[0]!.text).toBe('hello')
})

test('a timer\'s turn carries the crew past the ceiling, and collects neither notes nor fold', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'crew' ? '[session hive] Past the 350k hand-off ceiling: kid-cc (351k).' : 'x' }))
  await begun($, on)
  await $.prompt.submit({ text: 'crew look', wait: false, origin: { kind: 'scheduled-trigger' } } as any)
  expect(w.calls.map(c => sub(c.argv))).toEqual(['crew'])
  await $.prompt.submit({ text: '/crew-look', wait: false, origin: { kind: 'scheduled-trigger' }, command: { name: 'crew-look' } } as any)
  expect(w.calls.map(c => sub(c.argv))).toEqual(['crew', 'crew'])
  expect(w.submitted[0]).toMatchObject({ text: 'crew look', context: ['[session hive] Past the 350k hand-off ceiling: kid-cc (351k).'] })
})

test('a timer\'s turn with no crew past the ceiling, or a failed read, goes as it came', async ($, on) => {
  let code = 0
  const w = world(on, () => ({ exitCode: code, stdout: '' }))
  await $.prompt.submit({ text: 'look', wait: false, origin: { kind: 'scheduled-trigger' } } as any)
  code = 1
  await $.prompt.submit({ text: 'look', wait: false, origin: { kind: 'scheduled-trigger' } } as any)
  expect(w.submitted.map(s => s.context)).toEqual([undefined, undefined])
})

test('the first message carries the house rules and the peer list', async ($, on) => {
  world(on, argv => ({ stdout: sub(argv) === 'peers' ? '## Other sessions (session hive)\n- **work-bb** …' : '' }))
  const r = await $.prompt.context({ blocks: [{ name: 'currentDate', text: 'today' }] })
  expect(r.blocks.map(b => b.name)).toEqual(['currentDate', 'sessionHive'])
  expect(r.blocks[1]!.text).toContain('work-bb')
})

// An account of a Team or Enterprise organization: Claude Code seats its sec-default module outermost, and that one
// continues `prompt.context` and `classic.*` past every mod a person installed, so neither reaches these hooks. The
// rules then ride with a prompt, the way sec-default leaves open to a person's mods.
const RULES = '## Other sessions (session hive)'
const typed = (text: string, more = {}) => ({ text, wait: false, origin: { kind: 'composer' }, ...more }) as any
const asks = (w: { calls: Call[] }) => w.calls.filter(c => sub(c.argv) === 'peers').length
const reminder = (text: string) => ({ role: 'user', content: [{ type: 'text', text: `<system-reminder>\n${text}\n</system-reminder>` }] })
// One request of the main loop to the model, carrying `messageCount` messages.
async function step($: any, on: any, messageCount: number, more = {}) {
  const s = $.turn.step({ turnId: 't1', index: 0, model: 'opus', messageCount, ...more })
  for await (const _ of s) { /* the response streams */ }
}
const answers = (on: any) => on('turn.step', async function* (_: unknown, e: { turnId: string; index: number }) { return { turnId: e.turnId, index: e.index, answer: 'ok', toolUses: [] } as any })
const contexts = (w: { submitted: { context?: readonly string[] }[] }) => w.submitted.map(s => (s.context ?? []).filter(c => c.startsWith(RULES)).length)

test('with no early sign that context blocks arrive, the first prompt carries the house rules', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'peers' ? `${RULES}\n…` : sub(argv) === 'since' ? '[session hive] Since you last looked: x' : '' }))
  await $.prompt.submit(typed('go'))
  expect(w.submitted[0]!.context).toEqual([`${RULES}\n…`, '[session hive] Since you last looked: x'])
  const argv = w.calls.find(c => sub(c.argv) === 'peers')!.argv.join(' ')
  expect(argv).toContain('--cwd /work/repo --week 88')
})

test("where the session's start reached this mod, the context block carries the rules and the prompt none", async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'peers' ? RULES : '' }))
  on('classic.SessionStart', () => ({}))
  on('turn.complete', () => ({ text: '' }))
  await $.classic.SessionStart({ source: 'startup' } as any)
  await $.prompt.submit(typed('go'))
  const ctx = await $.prompt.context({ blocks: [] })
  expect(ctx.blocks.map(b => b.name)).toEqual(['sessionHive'])
  await $.turn.complete({ turnId: 't1', reason: 'answer' } as any)
  await $.prompt.submit(typed('next'))
  expect(contexts(w)).toEqual([0, 0])
  expect(asks(w)).toBe(1)
})

test('a context block that arrives after the prompt carried the rules adds no second copy, but one after a summary does', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'peers' ? RULES : '' }))
  answers(on)
  await $.prompt.submit(typed('go'))
  expect((await $.prompt.context({ blocks: [] })).blocks).toEqual([])
  expect(contexts(w)).toEqual([1])
  await step($, on, 4)
  expect((await $.prompt.context({ blocks: [] })).blocks.map(b => b.name)).toEqual(['sessionHive'])
})

test('later prompts carry the rules only when the conversation no longer holds them', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'peers' ? RULES : '' }))
  answers(on)
  await $.prompt.submit(typed('go'))
  await $.prompt.submit(typed('and this, right behind it'))
  w.messages = [{ role: 'user', content: 'go' }, reminder(`prompt.submit hook additional context: ${RULES}\n…`)]
  await step($, on, 4)
  await $.prompt.submit(typed('next'))
  w.messages = [{ role: 'user', content: 'a summary' }]
  await $.prompt.submit(typed('after the summary'))
  expect(contexts(w)).toEqual([1, 0, 0, 1])
  expect(asks(w)).toBe(2)
})

test('two prompts at the same moment carry the rules once', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'peers' ? RULES : '' }))
  await Promise.all([$.prompt.submit(typed('go')), $.prompt.submit(typed('and this'))])
  expect(contexts(w).sort()).toEqual([0, 1])
})

test('a summary in the middle of a turn: the rules go back as a note, once, and a prompt that joins the turn has none', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'peers' ? RULES : '' }))
  answers(on)
  await $.prompt.submit(typed('go'))
  w.messages = [reminder(RULES)]
  await step($, on, 40)
  await step($, on, 42)
  expect(w.appended).toEqual([])
  w.messages = [{ role: 'user', content: 'a summary' }]
  await step($, on, 5)
  expect(w.appended).toEqual([RULES])
  await $.prompt.submit({ text: 'hi', wait: false, origin: { kind: 'peer' }, turnId: 't1' } as any)
  await $.prompt.submit(typed('the turn ended before another request took the note'))
  expect(contexts(w)).toEqual([1, 0, 0])
  w.messages = [reminder(RULES)]
  await step($, on, 7)
  expect(w.appended.length).toBe(1)
})

test("a subagent's requests, a rewind that keeps the rules, and an account whose blocks arrive add no note", async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'peers' ? RULES : '' }))
  answers(on)
  await step($, on, 40)
  await step($, on, 2, { agentId: 'a1' })
  w.messages = [reminder(RULES)]
  await step($, on, 30)
  w.messages = []
  await $.prompt.context({ blocks: [] })
  await step($, on, 5)
  expect(w.appended).toEqual([])
})

test('a resumed conversation that holds the rules, by a prompt or a context block, gets no second copy', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'peers' ? RULES : '' }))
  for (const held of [`prompt.submit hook additional context: notes of another mod\n${RULES}\n…`, `As you answer:\n# sessionHive\n${RULES}\n…`]) {
    w.messages = [reminder(held), { role: 'assistant', content: [{ type: 'text', text: 'ok' }] }]
    await $.prompt.submit(typed('again'))
  }
  const note = `Note from the session-trail plugin, not from the user:\n${RULES}\n…`
  for (const held of [{ role: 'system', content: [{ type: 'text', text: `Server instructions: …\n\n${note}` }] }, reminder(note),
    { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'x', content: `two\n\n<system-reminder>\n${note}` }] },
    { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'x', content: [{ type: 'text', text: 'two' }, { type: 'text', text: note }] }] }]) {
    w.messages = [held]
    await $.prompt.submit(typed('again'))
  }
  expect(contexts(w)).toEqual([0, 0, 0, 0, 0, 0])
})

test('a quote of the rules is not the rules', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'peers' ? RULES : '' }))
  w.messages = [
    { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'x', content: `<system-reminder>\n${RULES}\n` }] },
    { role: 'user', content: `Summary: the brief says to look for\n${RULES}\n` },
    reminder(`Since you last looked: if you hold no "${RULES}" block, run peers`),
  ]
  await $.prompt.submit(typed('go'))
  expect(contexts(w)).toEqual([1])
})

test("a promised context block that never came, or that hive.py failed on, leaves the rules to the next prompt", async ($, on) => {
  let fail = true
  const w = world(on, argv => (sub(argv) === 'peers' ? (fail ? { exitCode: 1 } : { stdout: RULES }) : {}))
  on('classic.SessionStart', () => ({}))
  on('turn.complete', () => ({ text: '' }))
  await $.classic.SessionStart({ source: 'startup' } as any)
  await $.prompt.submit(typed('go'))
  expect((await $.prompt.context({ blocks: [] })).blocks).toEqual([])
  await $.turn.complete({ turnId: 't1', reason: 'answer' } as any)
  fail = false
  await $.prompt.submit(typed('next'))
  expect(contexts(w)).toEqual([0, 1])
})

test('a prompt that was dropped gave nothing: the next one carries the rules', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'peers' ? RULES : '' }))
  w.drop = 'a secret in the prompt'
  await $.prompt.submit(typed('go'))
  w.drop = ''
  await $.prompt.submit(typed('go again'))
  expect(contexts(w)).toEqual([1])
})

test('another session\'s message, a timer and a skill carry the rules when they come first; /compact and /clear do not', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'peers' ? RULES : '' }))
  answers(on)
  const first = async (e: any) => { await $.prompt.submit(e); await step($, on, 9) }
  await first({ text: 'hi', wait: false, origin: { kind: 'peer' } })
  await first({ text: 'look', wait: false, origin: { kind: 'scheduled-trigger' } })
  await first(typed('/walk', { command: { name: 'walk', args: '' } }))
  await first(typed('/compact', { command: { name: 'compact', args: '' } }))
  await first(typed('/clear', { command: { name: 'clear', args: '' } }))
  expect(contexts(w)).toEqual([1, 1, 1, 0, 0])
})

test('a message this session sends is logged', async ($, on) => {
  const w = world(on, () => ({ stdout: '' }))
  await $.session.send({ to: 'api-b8', text: 'FYI: TICKET-11 queued', origin: { kind: 'model' } })
  expect(w.calls.map(c => sub(c.argv))).toEqual(['addressed', 'sent'])
  expect(w.calls[1]!.argv).toContain('api-b8')
  expect(w.calls[1]!.stdin).toBe('FYI: TICKET-11 queued')
})

test('only the five-hour window is handed over for holding; the weekly one goes to the list', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'receive' ? JSON.stringify({ action: 'deliver', text: 'x' }) : 'list' }))
  await $.session.receive({ origin: { kind: 'peer' }, text: ENVELOPE })
  expect(w.calls[0]!.argv.join(' ')).toContain('--usage 20')
  expect(w.calls[0]!.argv.join(' ')).not.toContain('88')
  await $.prompt.context({ blocks: [] })
  expect(w.calls[1]!.argv.join(' ')).toContain('--week 88')
})

test('an edit of a file another session holds is refused with hive.py\'s message', async ($, on) => {
  const w = world(on, () => ({ stdout: JSON.stringify({ action: 'refuse', message: '[session hive] api-b8 has been editing /work/repo/a.md' }) }))
  const r = await $.tool.call({ tool: 'Edit', file_path: '/work/repo/a.md', old_string: 'a', new_string: 'b' })
  expect(JSON.stringify(r)).toContain('api-b8 has been editing')
  expect(w.edits).toEqual([])
  expect(w.calls[0]!.argv.join(' ')).toContain('claim --path /work/repo/a.md')
})

test('an unclaimed edit, a notebook edit, and an edit whose check failed all go through', async ($, on) => {
  let fail = false
  const w = world(on, () => (fail ? { exitCode: 1 } : { stdout: JSON.stringify({ action: 'allow' }) }))
  await $.tool.call({ tool: 'Write', file_path: '/work/repo/b.md', content: 'x' })
  await $.tool.call({ tool: 'NotebookEdit', notebook_path: '/work/repo/n.ipynb', new_source: 'x' } as any)
  fail = true
  await $.tool.call({ tool: 'Edit', file_path: '/work/repo/c.md', old_string: 'a', new_string: 'b' })
  expect(w.edits).toEqual(['Write', 'NotebookEdit', 'Edit'])
  expect(w.calls.map(c => c.argv[c.argv.length - 1])).toEqual(['/work/repo/b.md', '/work/repo/n.ipynb', '/work/repo/c.md'])
})

test('a headless run (an overnight runner worker) gets no hive at all', async ($, on) => {
  const w = world(on, () => ({ stdout: JSON.stringify({ action: 'refuse', message: 'held by someone' }) }))
  on('env.get', (_: unknown, e: { name?: string; key?: string }) => ({ value: (e.name ?? e.key) === 'CLAUDE_CODE_ENTRYPOINT' ? 'sdk-cli' : '/home/me' }))
  on('session.surfaces', () => ({ value: [] }))
  on('session.start', (_: unknown, e: { cwd: string }) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/work/repo', surface: null, isInteractive: false })
  const ctx = await $.prompt.context({ blocks: [{ name: 'currentDate', text: 'today' }] })
  expect(ctx.blocks.map(b => b.name)).toEqual(['currentDate'])
  await $.session.receive({ origin: { kind: 'peer' }, text: ENVELOPE })
  expect(w.received).toEqual([ENVELOPE])
  await $.tool.call({ tool: 'Edit', file_path: '/work/repo/a.md', old_string: 'a', new_string: 'b' })
  expect(w.edits).toEqual(['Edit'])
  await $.prompt.submit({ text: 'next', wait: false, origin: { kind: 'composer' } } as any)
  expect(w.submitted[0]!.context).toBeUndefined()
  await $.session.send({ to: 'api-b8', text: 'Thread moved: x → y', origin: { kind: 'model' } })
  expect(w.calls).toEqual([])
})

test('a VS Code session keeps the hive', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'peers' ? '## Other sessions (session hive)' : '' }))
  on('env.get', (_: unknown, e: { name?: string; key?: string }) => ({ value: (e.name ?? e.key) === 'CLAUDE_CODE_ENTRYPOINT' ? 'claude-vscode' : '/home/me' }))
  on('session.surfaces', () => ({ value: [] }))
  on('session.start', (_: unknown, e: { cwd: string }) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/work/repo', surface: null, isInteractive: false })
  const ctx = await $.prompt.context({ blocks: [] })
  expect(ctx.blocks.map(b => b.name)).toEqual(['sessionHive'])
  expect(w.calls.length).toBe(1)
})

// A sub-session opened as a VS Code tab: the panel put "[hive:<token>]" in the new tab's box.

function freshTab(on: any, box: { text: string }, opening = ['aaaa1111bbbb2222.opening']) {
  const w = world(on, argv => ({ stdout: sub(argv) === 'pickup' ? JSON.stringify({ action: 'submit', name: 'notice-drafts', text: 'You are **notice-drafts**…\n\n## Brief\n\nDig in.' }) : '' }))
  const clock = mock.clock(on)
  mock.env(on, { CLAUDE_CODE_ENTRYPOINT: 'claude-vscode', HOME: '/home/me' })
  const fills: string[] = []
  const commands: string[] = []
  on('command.run', (_: unknown, e: { command: string; args?: string }) => { commands.push(`/${e.command} ${e.args ?? ''}`.trim()); w.submitted.length && commands.push('AFTER SUBMIT'); return { text: '' } })
  on('session.surfaces', () => ({ value: [] }))
  on('session.turns', () => ({ value: 0 }))
  on('fs.exists', () => ({ value: true }))
  on('fs.list', () => ({ value: opening.map(name => ({ name, kind: 'file' })) }))
  on('prompt.read', () => ({ value: { text: box.text, cursor: 0 } }))
  on('prompt.fill', (_: unknown, e: { text: string }) => { fills.push(e.text); box.text = e.text; return { isFilled: true, text: e.text } })
  on('session.start', (_: unknown, e: { cwd: string }) => ({ cwd: e.cwd }))
  return { w, clock, fills, commands }
}

test('a fresh VS Code tab opened with a hive tag takes its request and submits the brief as typed', async ($, on) => {
  const box = { text: '' }
  const { w, clock, fills, commands } = freshTab(on, box)
  await $.session.start({ cwd: '/work/repo', surface: null, isInteractive: false })
  await clock.advance(500)
  expect(w.calls.filter(c => sub(c.argv) === 'pickup')).toEqual([])
  box.text = 'Starting sub-session notice-drafts… [hive:aaaa1111bbbb2222]'
  await clock.advance(500)
  const pickups = w.calls.filter(c => sub(c.argv) === 'pickup')
  expect(pickups.length).toBe(1)
  expect(pickups[0]!.argv.join(' ')).toContain('pickup --token aaaa1111bbbb2222')
  expect(fills).toEqual([''])
  expect(commands).toEqual(['/rename notice-drafts'], 'named before the brief is sent')
  expect(w.submitted.map(s => s.text)).toEqual(['You are **notice-drafts**…\n\n## Brief\n\nDig in.'])
  await clock.advance(5000)
  expect(w.calls.filter(c => sub(c.argv) === 'pickup').length).toBe(1)
})

test('a fresh tab where the person types first, or no request is open, is left alone', async ($, on) => {
  const box = { text: 'what does this function do' }
  const { w, clock } = freshTab(on, box)
  await $.session.start({ cwd: '/work/repo', surface: null, isInteractive: false })
  await clock.advance(1000)
  box.text = '[hive:aaaa1111bbbb2222]'
  await clock.advance(25000)
  expect(w.calls.filter(c => sub(c.argv) === 'pickup')).toEqual([])
  expect(w.submitted).toEqual([])
})

test('with no request open, a fresh tab does not watch its box', async ($, on) => {
  const box = { text: '[hive:aaaa1111bbbb2222]' }
  const { w, clock } = freshTab(on, box, ['aaaa1111bbbb2222.taken'])
  await $.session.start({ cwd: '/work/repo', surface: null, isInteractive: false })
  await clock.advance(5000)
  expect(w.calls.filter(c => sub(c.argv) === 'pickup')).toEqual([])
})

test('when the brief cannot be sent, it is left in the box for the person', async ($, on) => {
  const box = { text: 'Starting sub-session notice-drafts… [hive:aaaa1111bbbb2222]' }
  const { w, clock, fills } = freshTab(on, box)
  w.failSubmit = true
  on('ui.toast', () => ({ value: undefined }))
  await $.session.start({ cwd: '/work/repo', surface: null, isInteractive: false })
  await clock.advance(500)
  expect(fills).toEqual(['You are **notice-drafts**…\n\n## Brief\n\nDig in.'])
})

// A watching background session brought into VS Code: the panel left a note for it.

test('a session brought into VS Code mid-watch is told what was cut off, as the plugin', async ($, on) => {
  const note = '[session hive] The user opened this session in VS Code while it was watching a background command (Poll deploy).'
  const w = world(on, argv => ({ stdout: sub(argv) === 'resumed' ? note + '\n' : '' }))
  const clock = mock.clock(on)
  mock.env(on, { CLAUDE_CODE_ENTRYPOINT: 'claude-vscode', HOME: '/home/me' })
  on('session.surfaces', () => ({ value: [] }))
  on('session.turns', () => ({ value: 12 }))
  on('fs.exists', (_: unknown, e: { path: string }) => ({ value: e.path === '/home/me/.claude/session-hive/resume/s1.json' }))
  on('session.start', (_: unknown, e: { cwd: string }) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/work/repo', surface: null, isInteractive: false })
  await clock.settle()
  expect(w.calls.filter(c => sub(c.argv) === 'resumed').length).toBe(1)
  expect(w.submitted.map(s => s.text)).toEqual([note])
})

// A session with a message from Codex in its inbox; `box` empties when hive.py takes it.
async function withInbox($: any, on: any, entrypoint = 'claude-vscode') {
  const box = { full: true, of: 's1' }
  const w = world(on, argv => {
    if (sub(argv) !== 'inbox' || argv.includes('--restore')) return { stdout: '' }
    box.full = false
    return { stdout: '[session hive] From another session\n\nthe leak is in worker.py\n' }
  })
  const clock = mock.clock(on)
  mock.env(on, { CLAUDE_CODE_ENTRYPOINT: entrypoint, HOME: '/home/me' })
  on('session.surfaces', () => ({ value: [] }))
  on('session.turns', () => ({ value: 12 }))
  on('fs.exists', (_: unknown, e: { path: string }) => ({ value: box.full && e.path === `/home/me/.claude/session-hive/inbox/${box.of}.ndjson` }))
  on('session.start', (_: unknown, e: { cwd: string }) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/work/repo', surface: null, isInteractive: false })
  return { w, box, pass: async (ms: number) => { await clock.advance(ms); await clock.settle() } }
}
const inboxCalls = (w: { calls: Call[] }) => w.calls.filter(c => sub(c.argv) === 'inbox')

test('a message a Codex session left is handed over once, as the plugin', async ($, on) => {
  const { w, pass } = await withInbox($, on)
  await pass(3000)
  await pass(9000)
  expect(w.submitted.map(s => s.text)).toEqual(['[session hive] From another session\n\nthe leak is in worker.py'])
  expect(inboxCalls(w).length).toBe(1)
})

test('a message that could not be handed over is put back for the next prompt', async ($, on) => {
  const { w, pass } = await withInbox($, on)
  w.failSubmit = true
  await pass(3000)
  const back = inboxCalls(w).filter(c => c.argv.includes('--restore'))
  expect(back.map(c => c.stdin)).toEqual(['[session hive] From another session\n\nthe leak is in worker.py'])
})

test('a message a hook or a standing Stop dropped is put back too', async ($, on) => {
  const { w, pass } = await withInbox($, on)
  w.drop = 'a Stop stands'
  await pass(3000)
  expect(inboxCalls(w).filter(c => c.argv.includes('--restore')).length).toBe(1)
})

test('after /clear the inbox looked in is the new conversation\'s', async ($, on) => {
  const { w, box, pass } = await withInbox($, on)
  box.of = 's2'
  await pass(3000)
  expect(inboxCalls(w)).toEqual([])
  w.id = 's2'
  await pass(3000)
  expect(w.submitted.length).toBe(1)
})

test('a headless run looks in no inbox', async ($, on) => {
  const { w, pass } = await withInbox($, on, 'sdk-cli')
  await pass(9000)
  expect(inboxCalls(w)).toEqual([])
})

test('a VS Code session with no note left for it asks nothing', async ($, on) => {
  const w = world(on, () => ({ stdout: '' }))
  mock.env(on, { CLAUDE_CODE_ENTRYPOINT: 'claude-vscode', HOME: '/home/me' })
  on('session.surfaces', () => ({ value: [] }))
  on('session.turns', () => ({ value: 12 }))
  on('fs.exists', () => ({ value: false }))
  on('session.start', (_: unknown, e: { cwd: string }) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/work/repo', surface: null, isInteractive: false })
  expect(w.calls.filter(c => sub(c.argv) === 'resumed')).toEqual([])
  expect(w.submitted).toEqual([])
})

test('a message to a session that handed off is refused naming the holder, and nothing is sent in its place', async ($, on) => {
  const refusal = '[session hive] Not sent: desk-30 handed its desk role for hire to desk-31, who holds that role now. Nothing reached desk-30 or desk-31. Send this same message to desk-31.'
  const w = world(on, argv => ({ stdout: sub(argv) === 'addressed' ? JSON.stringify({ action: 'refuse', holder: 'desk-31', message: refusal }) : '' }))
  const r = await $.session.send({ to: 'desk-30', text: 'Question: merge 712?', origin: { kind: 'model' } })
  expect(r).toMatchObject({ isDelivered: false, reason: refusal })
  expect(w.sends).toBe(0)
  expect(w.sentAs).toEqual([])
  // hive.py logged the refusal itself: no `sent`, so no record says anything went out
  expect(w.calls.map(c => sub(c.argv))).toEqual(['addressed'])
  expect(w.calls[0]!.argv).toContain('desk-30')
  expect(w.calls[0]!.stdin).toBe('Question: merge 712?')
})

test('a send is never changed on its way: auto mode judges it as written, so a changed one is not sent (12-11)', async ($, on) => {
  // Whatever hive.py answers, the recipient and the text reach the engine as the session wrote them. Until 0.34.0
  // the hook took `to` and `text` from this answer; every such send was refused ("auto mode returned no verdict").
  const w = world(on, argv => ({ stdout: sub(argv) === 'addressed' ? JSON.stringify({ action: 'redirect', to: 'kit-lead-99', was: 'kit-lead-98', text: '[session hive: this was sent to kit-lead-98, ...; it reached kit-lead-99 ...]\n\n(12nt) design' }) : '' }))
  await $.session.send({ to: 'kit-lead-98', text: '(12nt) design', origin: { kind: 'model' } })
  expect(w.sentAs).toEqual([{ to: 'kit-lead-98', text: '(12nt) design' }])
  const sent = w.calls[1]!.argv
  expect(sent.slice(sent.indexOf('sent'))).toEqual(['sent', '--to', 'kit-lead-98'])
  expect(w.calls[1]!.stdin).toBe('(12nt) design')
  w.undelivered = 'auto mode returned no verdict'
  await $.session.send({ to: 'kit-lead-98', text: '(12nt) design', origin: { kind: 'model' } })
  const refused = w.calls[3]!.argv
  expect(refused.slice(refused.indexOf('sent'))).toEqual(['sent', '--to', 'kit-lead-98', '--undelivered'])
  expect(w.calls[3]!.stdin).toBe('(12nt) design')
})

test('a failed lookup of the addressee sends the message as addressed', async ($, on) => {
  const w = world(on, argv => (sub(argv) === 'addressed' ? { exitCode: 1 } : { stdout: '' }))
  await $.session.send({ to: 'desk-30', text: 'Question: merge 712?', origin: { kind: 'model' } })
  expect(w.sends).toBe(1)
  expect(w.calls[1]!.argv).toContain('desk-30')
})

// Ready to close: a final debrief is checked for open background tasks before it goes; new work clears the mark.

const DEBRIEF_TEXT = 'Debrief from sub-session ship-3: PR 712 merged, notes in docs/ship.md'

test('a final debrief hive.py refuses is not sent, and the session reads why', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'check' ? JSON.stringify({ action: 'refuse', message: '[session hive] Not sent: 1 background task is still open: Bash: Poll deploy' }) : '' }))
  const r = await $.session.send({ to: 'desk-4', text: DEBRIEF_TEXT, origin: { kind: 'model' } })
  expect(r).toMatchObject({ isDelivered: false, reason: expect.stringContaining('Poll deploy') })
  expect(w.sends).toBe(0)
  expect(w.calls.map(c => sub(c.argv))).toEqual(['addressed', 'check'])
  expect(w.calls[1]!.stdin).toBe(DEBRIEF_TEXT)
})

test('a final debrief hive.py allows is sent and logged as sent, which marks it', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'check' ? JSON.stringify({ action: 'allow' }) : '' }))
  const r = await $.session.send({ to: 'desk-4', text: DEBRIEF_TEXT, origin: { kind: 'model' } })
  expect(r.isDelivered).toBe(true)
  expect(w.calls.map(c => sub(c.argv))).toEqual(['addressed', 'check', 'sent'])
  expect(w.calls[2]!.argv).not.toContain('--undelivered')
})

test('a debrief whose check failed still goes; one that was not delivered is logged as such', async ($, on) => {
  const w = world(on, argv => (sub(argv) === 'check' ? { exitCode: 1 } : { stdout: '' }))
  w.undelivered = 'nobody by that name'
  const r = await $.session.send({ to: 'desk-9', text: DEBRIEF_TEXT, origin: { kind: 'model' } })
  expect(r).toMatchObject({ isDelivered: false, reason: 'nobody by that name' })
  expect(w.calls.map(c => sub(c.argv))).toEqual(['addressed', 'check', 'sent'])
  expect(w.calls[2]!.argv).toContain('--undelivered')
})

// A session Claude Code retired after an hour at its prompt: hive.py wakes it with the message, or keeps it.

const asleepWorld = (on: any, wake: object, extra: (argv: readonly string[]) => object | undefined = () => undefined) =>
  world(on, argv => ({ stdout: JSON.stringify(extra(argv) ?? (sub(argv) === 'addressed' ? { action: 'keep', asleep: true } : sub(argv) === 'wake' ? wake : {})) }))

test('a debrief to a retired parent wakes it once its check passes; the engine never gets it', async ($, on) => {
  const w = asleepWorld(on, { action: 'woke', job: 'abcd1234' }, argv => (sub(argv) === 'check' ? { action: 'allow' } : undefined))
  const r = await $.session.send({ to: 'desk-34', text: DEBRIEF_TEXT, origin: { kind: 'model' } })
  expect(r.isDelivered).toBe(true)
  expect(w.sends).toBe(0)
  expect(w.calls.map(c => sub(c.argv))).toEqual(['addressed', 'check', 'wake', 'sent'])
  expect(w.calls[2]!.argv.join(' ')).toContain('wake --to desk-34 --usage 20')
  expect(w.calls[2]!.stdin).toBe(DEBRIEF_TEXT)
  expect(w.calls[3]!.argv).not.toContain('--undelivered')
})

test('a refused debrief does not wake a retired parent', async ($, on) => {
  const w = asleepWorld(on, { action: 'woke' }, argv => (sub(argv) === 'check' ? { action: 'refuse', message: 'task open' } : undefined))
  const r = await $.session.send({ to: 'desk-34', text: DEBRIEF_TEXT, origin: { kind: 'model' } })
  expect(r.isDelivered).toBe(false)
  expect(w.calls.map(c => sub(c.argv))).toEqual(['addressed', 'check'])
})

test('a message kept for a retired session counts as sent, as a held one does', async ($, on) => {
  const w = asleepWorld(on, { action: 'hold', reason: 'desk-34 is asleep and was not woken: it is parked in the panel.' })
  const r = await $.session.send({ to: 'desk-34', text: 'Question: merge 712?', origin: { kind: 'model' } })
  expect(r.isDelivered).toBe(true)
  expect(w.sends).toBe(0)
  expect(w.calls.map(c => sub(c.argv))).toEqual(['addressed', 'wake', 'sent'])
})

test('when the retired session is up again, or wake fails, the message goes as addressed', async ($, on) => {
  let wakeFails = false
  const w = world(on, argv => (sub(argv) === 'wake' && wakeFails ? { exitCode: 1 } : { stdout: JSON.stringify(sub(argv) === 'addressed' ? { action: 'keep', asleep: true } : sub(argv) === 'wake' ? { action: 'live' } : {}) }))
  await $.session.send({ to: 'desk-34', text: 'Question: merge 712?', origin: { kind: 'model' } })
  wakeFails = true
  await $.session.send({ to: 'desk-34', text: 'Question: merge 713?', origin: { kind: 'model' } })
  expect(w.sends).toBe(2)
  expect(w.calls.map(c => sub(c.argv))).toEqual(['addressed', 'wake', 'sent', 'addressed', 'wake', 'sent'])
})

test('a message to a live session never asks wake', async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'addressed' ? JSON.stringify({ action: 'keep' }) : '' }))
  await $.session.send({ to: 'desk-4', text: 'Question: merge 712?', origin: { kind: 'model' } })
  expect(w.calls.map(c => sub(c.argv))).toEqual(['addressed', 'sent'])
})

test('a question or progress note to the Desk is not checked', async ($, on) => {
  const w = world(on, () => ({ stdout: '' }))
  await $.session.send({ to: 'desk-4', text: 'Question: merge 712 before 713?', origin: { kind: 'model' } })
  await $.session.send({ to: 'desk-4', text: '[keep going] Debrief from sub-session ship-3: 712 merged, 713 next', origin: { kind: 'model' } })
  expect(w.calls.map(c => sub(c.argv))).toEqual(['addressed', 'sent', 'addressed', 'sent'])
})

test('a background command, a commit, a PR and a Monitor or Agent are new work; a plain command is not', async ($, on) => {
  const w = world(on, () => ({ stdout: '' }))
  await $.tool.call({ tool: 'Bash', command: 'ls' })
  await $.tool.call({ tool: 'Bash', command: 'npm test', description: 'Run the tests', run_in_background: true })
  await $.tool.call({ tool: 'Bash', command: 'git -C /work/repo commit -m x' })
  await $.tool.call({ tool: 'Bash', command: 'gh pr create --draft' })
  await $.tool.call({ tool: 'Monitor', command: 'tail -f x', description: 'watch' } as any)
  await $.tool.call({ tool: 'Agent', description: 'review', prompt: 'x' } as any)
  const works = w.calls.filter(c => sub(c.argv) === 'work').map(c => c.argv[c.argv.length - 1])
  expect(works).toEqual(['a background command: Run the tests', 'git -C /work/repo commit', 'gh pr create', 'a background Monitor', 'a background Agent'])
  expect(w.edits).toEqual(['Bash', 'Bash', 'Bash', 'Bash', 'Monitor', 'Agent'])
})

// A turn's end (e1130-88): hive.py `turn-end` words what sends a Desk past 250k back to hand off; the hook asks
// once per Stop that was not already sent back, with the turn's id and the context size.
const TOLD = '[session hive] This turn is ending at 262k of context, past the 250k mark: hand off now'

async function startTurn($: any, on: any, turnId: string): Promise<void> {
  on('turn.start', (_: unknown, e: { turnId: string }) => ({ turnId: e.turnId }))
  await $.turn.start({ turnId, text: 'go' } as any)
}

test("a turn's end asks hive.py with the turn and the context size, and what it prints sends the session back", async ($, on) => {
  const w = world(on, argv => ({ stdout: sub(argv) === 'turn-end' ? TOLD + '\n' : '' }))
  w.tokens = 262000
  on('classic.Stop', () => ({}))
  await startTurn($, on, 't7')
  const r = await $.classic.Stop({ stop_hook_active: false } as any)
  expect(r.block).toBe(TOLD)
  const asked = w.calls.filter(c => sub(c.argv) === 'turn-end')
  expect(asked.length).toBe(1)
  expect(asked[0]!.argv.join(' ')).toContain('turn-end --turn t7 --tokens 262000')
})

test("a turn's end hive.py has nothing to say about ends as it would have", async ($, on) => {
  const w = world(on, () => ({ stdout: '' }))
  on('classic.Stop', () => ({}))
  await startTurn($, on, 't1')
  const r = await $.classic.Stop({ stop_hook_active: false } as any)
  expect(r.block).toBeUndefined()
  expect(w.calls.map(c => sub(c.argv))).toEqual(['turn-end'])
})

test("only hive.py's own line sends a session back, and it is asked with a ten-second limit", async ($, on) => {
  let limit: number | undefined
  on('session.id', () => ({ value: 's1' }))
  on('session.usage', () => ({ value: { startedAt: 0, context: { tokens: 262000, window: 1000000 }, rateLimits: [] } }))
  on('ui.log', () => ({ value: undefined }))
  on('process.run', (_: unknown, e: { argv: readonly string[]; init?: { timeoutMs?: number } }) => { limit = e.init?.timeoutMs; return { value: { exitCode: 0, stdout: 'error: cannot read the role log', stderr: '' } } })
  on('classic.Stop', () => ({}))
  await startTurn($, on, 't1')
  expect((await $.classic.Stop({ stop_hook_active: false } as any)).block).toBeUndefined()
  expect(limit).toBe(10000)
})

test('a Stop after the main turn completed is not asked about', async ($, on) => {
  const w = world(on, () => ({ stdout: TOLD }))
  on('classic.Stop', () => ({}))
  on('turn.complete', () => ({ text: '' }))
  on('turn.start', (_: unknown, e: { turnId: string }) => ({ turnId: e.turnId }))
  await $.turn.start({ turnId: 't1', text: 'go' } as any)
  await $.turn.start({ turnId: 'sub-1', text: 'go', agentId: 'a1' } as any)
  expect((await $.classic.Stop({ stop_hook_active: false } as any)).block).toBe(TOLD)
  expect(w.calls[0]!.argv.join(' ')).toContain('--turn t1', "a subagent's turn is not the main loop's")
  await $.turn.complete({ turnId: 't1', reason: 'answer' } as any)
  expect((await $.classic.Stop({ stop_hook_active: false } as any)).block).toBeUndefined()
  expect(w.calls.length).toBe(1)
})

test('a Stop that was already sent back is not asked about again, so a session that was told cannot loop', async ($, on) => {
  const w = world(on, () => ({ stdout: TOLD }))
  on('classic.Stop', () => ({}))
  await startTurn($, on, 't1')
  const r = await $.classic.Stop({ stop_hook_active: true } as any)
  expect(r.block).toBeUndefined()
  expect(w.calls).toEqual([])
})

test("another hook's block keeps its words, with the hand-off beneath; a Stop that ends the session is left alone", async ($, on) => {
  const w = world(on, () => ({ stdout: TOLD }))
  let beneath: Record<string, unknown> = { block: 'Capture the insight first.' }
  on('classic.Stop', () => beneath)
  await startTurn($, on, 't1')
  expect((await $.classic.Stop({ stop_hook_active: false } as any)).block).toBe('Capture the insight first.\n\n' + TOLD)
  beneath = { preventContinuation: true, stopReason: 'done' }
  const r = await $.classic.Stop({ stop_hook_active: false } as any)
  expect(r.block).toBeUndefined()
  expect(w.calls.length).toBe(1)
})

test("a turn's end with no turn seen (the module reloaded mid-turn), a failed check, or a headless run ends the turn", async ($, on) => {
  const w = world(on, () => ({ exitCode: 1 }))
  on('classic.Stop', () => ({}))
  on('turn.start', (_: unknown, e: { turnId: string }) => ({ turnId: e.turnId }))
  on('env.get', (_: unknown, e: { name?: string; key?: string }) => ({ value: (e.name ?? e.key) === 'CLAUDE_CODE_ENTRYPOINT' ? 'sdk-cli' : '/home/me' }))
  on('session.surfaces', () => ({ value: [] }))
  on('session.start', (_: unknown, e: { cwd: string }) => ({ cwd: e.cwd }))
  expect((await $.classic.Stop({ stop_hook_active: false } as any)).block).toBeUndefined()
  expect(w.calls).toEqual([])
  await $.turn.start({ turnId: 't1', text: 'go' } as any)
  expect((await $.classic.Stop({ stop_hook_active: false } as any)).block).toBeUndefined()
  expect(w.calls.length).toBe(1)
  await $.session.start({ cwd: '/work/repo', surface: null, isInteractive: false })
  expect((await $.classic.Stop({ stop_hook_active: false } as any)).block).toBeUndefined()
  expect(w.calls.length).toBe(1)
})

// On an organization's account the Stop never reaches this mod, and a settings Stop hook (turn_end_hook.py) asks in its
// place. It goes by the stamp each turn leaves: which turn runs, and whether this mod heard its Stop.
function stamps(on: any, w: ReturnType<typeof world>, entrypoint = 'cli') {
  on('env.get', (_: unknown, e: { name: string }) => ({ value: e.name === 'CLAUDE_CODE_ENTRYPOINT' ? entrypoint : '/home/me' }))
  on('fs.write', (_: unknown, e: { path: string; text: string }) => { w.stamps.push({ path: e.path, ...JSON.parse(e.text) }); return { value: undefined } })
}
const STAMP = '/home/me/.claude/session-hive/turn/s1.json'

test('a turn stamps itself unheard, and a Stop this mod hears marks it so before the settings hooks run', async ($, on) => {
  const w = world(on, () => ({ stdout: '' }))
  stamps(on, w)
  let atHooks: unknown
  on('classic.Stop', () => { atHooks = w.stamps.at(-1); return {} })
  await startTurn($, on, 't1')
  expect(w.stamps).toEqual([{ path: STAMP, turn: 't1', heard: false }])
  await $.turn.start({ turnId: 'sub-1', text: 'go', agentId: 'a1' } as any)
  expect(w.stamps.length).toBe(1)
  await $.classic.Stop({ stop_hook_active: false } as any)
  expect(atHooks).toEqual({ path: STAMP, turn: 't1', heard: true })
})

test('a stamp that cannot be written holds up neither the turn nor its end', async ($, on) => {
  world(on, argv => ({ stdout: sub(argv) === 'turn-end' ? TOLD : '' }))
  on('env.get', () => ({ value: '/home/me' }))
  on('fs.write', () => { throw new Error('disk full') })
  on('classic.Stop', () => ({}))
  await startTurn($, on, 't1')
  expect((await $.classic.Stop({ stop_hook_active: false } as any)).block).toBe(TOLD)
})

test('a headless run leaves no stamp', async ($, on) => {
  const w = world(on, () => ({ stdout: '' }))
  stamps(on, w, 'sdk-cli')
  on('session.surfaces', () => ({ value: [] }))
  on('session.start', (_: unknown, e: { cwd: string }) => ({ cwd: e.cwd }))
  on('classic.Stop', () => ({}))
  on('turn.start', (_: unknown, e: { turnId: string }) => ({ turnId: e.turnId }))
  await $.session.start({ cwd: '/work/repo', surface: null, isInteractive: false })
  await $.turn.start({ turnId: 't1', text: 'go' } as any)
  await $.classic.Stop({ stop_hook_active: false } as any)
  expect(w.stamps).toEqual([])
})
