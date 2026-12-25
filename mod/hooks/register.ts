import type { EngineInterface, Register } from 'claude-code'

// session-trail: writes ~/.claude/session-trail/<session id>.json whenever a
// VS Code window shows or hides this session. The Claude Sessions panel reads
// those files to walk back through the sessions you looked at (Alt+Q).

type Trail = { sessionId: string; cwd: string; shown: boolean; shownAt: number; hiddenAt: number }

let shownAt = 0
let hiddenAt = 0

async function write($: EngineInterface, shown: boolean): Promise<void> {
  const home = await $.env.get('HOME')
  if (!home) return
  const sessionId = await $.session.id()
  const now = await $.clock.now()
  if (shown) shownAt = now
  else hiddenAt = now
  const trail: Trail = { sessionId, cwd: await $.session.cwd(), shown, shownAt, hiddenAt }
  await $.fs.write(`${home}/.claude/session-trail/${sessionId}.json`, JSON.stringify(trail) + '\n')
}

async function vscodeShows($: EngineInterface): Promise<boolean> {
  return (await $.session.surfaces()).includes('vscode')
}

// session hive: sessions that know about each other. The decisions live in
// skills/session-hive/scripts/hive.py; these hooks only hand it what the
// engine knows (who sent a message, whether a turn is running, the context
// size, the usage windows) and act on its answer. Any failure lets the
// message through as it came: the hive never loses one.
//
// Headless runs (`claude -p`, scripted workers like an overnight build
// runner) are left out entirely: no rules, no list, no claims, no logging.
// Headless means Claude Code stamped the process `sdk-cli` (or another
// `sdk-*`) in CLAUDE_CODE_ENTRYPOINT. A `-p` run started from inside a VS Code
// session inherits that session's stamp and keeps the hive; a runner that
// starts its workers from a clean environment gets `sdk-cli`.

let busy = false
let headless = false
let turn = ''   // the main loop's running turn: what "once per turn" at its end is counted by

// The house rules and the session list reach a conversation once, by one of two ways. On most accounts it is the
// `prompt.context` block. On a Team or Enterprise organization's account Claude Code seats its own sec-default module
// outermost, which continues `prompt.context` and `classic.*` past every mod a person installed and leaves them
// `prompt.submit`'s added context (its README, "The rows"): there the rules ride with a prompt. The first prompt comes
// before the block would, so the early sign is `classic.SessionStart`, raised before both and held back with them.
let blockExpected = false   // the session's start reached this mod: the block will too, in this conversation's first turn
let blockGiven = false      // it did, so the engine raises it again itself after a summary
let sent = ''               // the session handed the rules since the model's last request: its messages may not show them yet
let messageCount = 0        // how many messages that request carried: fewer the next time means a summary came between

async function rules($: EngineInterface): Promise<string> {
  return (await hive($, ['peers', '--cwd', await $.session.cwd(), ...(await weekly($))])).trim()
}

// Whether what the model reads still holds the rules: a resume keeps them, a summary takes them. Asked of the engine,
// since a resumed session's transcript is not on disk yet at its first prompt. They count in the engine's own frames
// alone: a reminder or a system message, where a prompt's context, a context block and most notes go, and the line it
// puts over a plugin's note, which on some models is folded into a tool result. Quoted anywhere else they don't.
const TITLE_LINE = /(?:^|: )## Other sessions \(session hive\)$/m
const NOTE = /^Note from the session-trail plugin, not from the user:\n## Other sessions \(session hive\)$/m

async function rulesHeld($: EngineInterface): Promise<boolean> {
  const rows = await $.session.messages({ as: 'api' })
  if ('deny' in rows) throw new Error(`messages not read: ${rows.deny}`)
  // `by`: whose block it is, a message's role, or 'tool' inside a tool result
  const held = (by: string, content: unknown): boolean => {
    if (Array.isArray(content)) return content.some(b => (b.type === 'text' ? held(by, b.text) : b.type === 'tool_result' && held('tool', b.content)))
    if (typeof content !== 'string') return false
    return NOTE.test(content) || ((by === 'system' || (by !== 'tool' && content.startsWith('<system-reminder>'))) && TITLE_LINE.test(content))
  }
  return rows.some(m => held(m.role, m.content))
}

// The rules when the conversation lacks them and no context block will bring them, or ''. Marked as sent before the
// first wait, so of two prompts close together one carries them.
async function rulesDue($: EngineInterface): Promise<string> {
  if (headless || blockExpected || blockGiven) return ''
  const self = await $.session.id()
  if (sent === self) return ''
  sent = self
  let text = ''
  try {
    if (!(await rulesHeld($))) text = await rules($)
  } catch (err) {
    $.ui.log(`session hive: no peer list (${err})`, { to: 'debug' })
  }
  if (!text) sent = ''
  return text
}

async function hive($: EngineInterface, args: string[], stdin = '', timeoutMs = 60000): Promise<string> {
  const script = `${$.plugin.root}/skills/session-hive/scripts/hive.py`
  const self = await $.session.id()
  const r = await $.process.run(['python3', '-I', script, '--self', self, ...args], { stdin, timeoutMs })
  if (r.exitCode !== 0) throw new Error(`hive.py ${args[0]} exited ${r.exitCode}: ${r.stderr.slice(0, 300)}`)
  return r.stdout
}

function senderOf(text: string): string {
  const m = /<cross-session-message\b[^>]*\bfrom-name="([^"]+)"/.exec(text) ?? /<cross-session-message\b[^>]*\bfrom="([^"]+)"/.exec(text)
  return m?.[1] ?? 'unknown'
}

async function measures($: EngineInterface): Promise<string[]> {
  const u = await $.session.usage()
  const out: string[] = []
  if (u.context?.tokens) out.push('--tokens', String(u.context.tokens))
  // Only the five-hour window holds wakes: it resets within hours, so a held
  // note never sits for days. The weekly window is a warning in the list.
  const fiveHour = (u.rateLimits ?? []).find(l => l.kind === 'five_hour')
  if (fiveHour) out.push('--usage', String(fiveHour.percentUsed))
  return out
}

async function weekly($: EngineInterface): Promise<string[]> {
  const week = ((await $.session.usage()).rateLimits ?? []).find(l => l.kind === 'seven_day')
  return week ? ['--week', String(week.percentUsed)] : []
}

// A file edit's claim check: a refusal to hand back, or undefined to go on.
async function claimRefusal($: EngineInterface, path: string | undefined): Promise<{ deny: string } | undefined> {
  if (!path || headless) return undefined
  try {
    const verdict = JSON.parse(await hive($, ['claim', '--path', path])) as { action: string; message?: string }
    if (verdict.action === 'refuse' && verdict.message) return { deny: verdict.message }
  } catch (err) {
    $.ui.log(`session hive: claim not checked (${err})`, { to: 'debug' })
  }
  return undefined
}

// Ready to close: a sub-session's final debrief (first line `Debrief from sub-session …`) is refused while a
// background task it started is still open, and once sent marks it ready to close (the panel's red row). New
// work clears the mark: an edit (the claim check above clears it), a commit, push, merge or PR, or starting a
// background task. Conversation doesn't. The decisions are hive.py's (`check`, `sent`, `work`).
const DEBRIEF = /^\s*Debrief from sub-session\b/
const WORK_CMD = /\bgit\s+(?:-C\s+\S+\s+)?(?:commit|push|merge)\b|\bgh\s+pr\s+(?:create|merge)\b/

async function newWork($: EngineInterface, what: string): Promise<void> {
  if (headless) return
  await hive($, ['work', '--what', what]).catch(err => $.ui.log(`session hive: mark not cleared (${err})`, { to: 'debug' }))
}

// Who submitted the prompt, for the settings hooks beneath (UserPromptSubmit), whose input carries no source: the
// engine runs them inside `next`, so a hook reads the stamp of the prompt it was handed. `chars` ties the two.
async function stampSource($: EngineInterface, e: { text: string; origin?: { kind: string } }): Promise<void> {
  try {
    const home = await $.env.get('HOME')
    if (!home || !e.origin) return
    const stamp = { kind: e.origin.kind, chars: (e.text ?? '').trim().length, at: await $.clock.now() }
    await $.fs.write(`${home}/.claude/session-hive/prompt-source/${await $.session.id()}.json`, JSON.stringify(stamp) + '\n')
  } catch (err) {
    $.ui.log(`session hive: the prompt's source not stamped (${err})`, { to: 'debug' })
  }
}

// Which turn runs and whether its Stop reached this mod, for the settings Stop hook that asks `turn-end` where it
// can't (turn_end_hook.py: an organization's account keeps `classic.Stop` from an installed mod).
async function stampTurn($: EngineInterface, heard: boolean): Promise<void> {
  if (headless) return
  try {
    const home = await $.env.get('HOME')
    if (home) await $.fs.write(`${home}/.claude/session-hive/turn/${await $.session.id()}.json`, JSON.stringify({ turn, heard }) + '\n')
  } catch (err) {
    $.ui.log(`session hive: the turn not stamped (${err})`, { to: 'debug' })
  }
}

function isUser(origin: { kind: string } | undefined): boolean {
  return !origin || origin.kind === 'composer' || origin.kind === 'bridge'
}

// A hive sub-session opened as a VS Code tab: the Claude Sessions panel opens a new tab with
// "[hive:<token>]" in its prompt box (spawns.js in the panel). This new session takes the request
// (`hive.py pickup`) and submits its brief as if typed, so the turn runs in the tab. Only a fresh
// session looks, only while a request is open, and only for about 20 seconds; anything else in the
// box (the person typing) ends the look.
const TAG = /\[hive:([0-9a-f]{8,32})\]/

async function watchForSubSession($: EngineInterface): Promise<void> {
  if ((await $.session.turns()) > 0) return
  const home = await $.env.get('HOME')
  const dir = `${home}/.claude/session-hive/spawn`
  if (!(await $.fs.exists(dir))) return
  if (!(await $.fs.list(dir)).some(f => f.name.endsWith('.opening'))) return
  let tries = 0
  let done = false
  const timer = $.clock.every(500, () => {
    if (done) return
    void (async () => {
      tries++
      const box = await $.prompt.read()
      const m = TAG.exec(box.text)
      if (!m) {
        if (box.text.trim() || tries >= 40) { done = true; timer.cancel() }
        return
      }
      done = true
      timer.cancel()
      const verdict = JSON.parse(await hive($, ['pickup', '--token', m[1]])) as { action: string; name?: string; text?: string }
      if (verdict.action !== 'submit' || !verdict.text) return
      const brief = verdict.text
      // Named first, while the session is idle: the tab and the session list show the sub-session's
      // name, and messages reach it by that name.
      if (verdict.name) {
        await $.command.run({ command: 'rename', args: verdict.name })
          .catch(err => $.ui.log(`session hive: sub-session not renamed (${err})`, { to: 'debug' }))
      }
      try {
        await $.prompt.submit({ text: brief, asUser: true })
      } catch (err) {
        // Not sent: hand the brief to the person, one Enter away, rather than lose it.
        await $.prompt.fill({ text: brief, mode: 'replace' }).catch(() => {})
        $.ui.toast('Session hive: the sub-session brief could not be sent by itself; it is in the box, press Enter.')
        throw err
      }
      await $.prompt.fill({ text: '', mode: 'replace' }).catch(() => {})
    })().catch(err => { done = true; timer.cancel(); $.ui.log(`session hive: sub-session not taken (${err})`, { to: 'debug' }) })
  })
}

// A background session the Claude Sessions panel brought into VS Code while it watched a command:
// the stop that freed it ended the command. The panel left a note; the session gets it as its next
// prompt (framed as this plugin's, not the person's) and can start the command again.
async function tellWhatWasCutOff($: EngineInterface): Promise<void> {
  const home = await $.env.get('HOME')
  if (!(await $.fs.exists(`${home}/.claude/session-hive/resume/${await $.session.id()}.json`))) return
  const note = (await hive($, ['resumed'])).trim()
  if (note) void $.prompt.submit({ text: note })
}

// What a Codex session sends this one: it has no SendMessage, so hive.py leaves the message in a file and this
// hands it over, framed by hive.py as another session's and never as the user's words. It enters a running turn
// or starts one, as a message Claude Code carries does. The gates (parked, long, usage) were the sender's to pass.
const INBOX_EVERY_MS = 3000

async function watchInbox($: EngineInterface): Promise<void> {
  const dir = `${await $.env.get('HOME')}/.claude/session-hive/inbox`
  let taking = false
  $.clock.every(INBOX_EVERY_MS, () => {
    if (taking) return
    taking = true
    void (async () => {
      // The id is asked for each time: /clear gives this process a new one.
      if (!(await $.fs.exists(`${dir}/${await $.session.id()}.ndjson`))) return
      const text = (await hive($, ['inbox'])).trim()
      if (!text) return
      // Not waited for: it resolves when the turn takes it. Dropped (a hook's block, a Stop that stands) or failed,
      // it waits for the user's next prompt.
      void $.prompt.submit({ text, wait: false })
        .then(r => r.drop !== undefined, () => true)
        .then(lost => lost && hive($, ['inbox', '--restore'], text))
        .catch(err => $.ui.log(`session hive: a message was lost (${err})`, { to: 'debug' }))
    })()
      .catch(err => $.ui.log(`session hive: inbox not read (${err})`, { to: 'debug' }))
      .finally(() => { taking = false })
  })
}

export const register: Register = on => {
  on('prompt.context', async ($, e, next) => {
    const r = await next(e)
    if (headless || sent === await $.session.id()) return r
    try {
      const text = await rules($)
      if (text) {
        blockGiven = true
        return { ...r, blocks: [...r.blocks, { name: 'sessionHive', text }] }
      }
    } catch (err) {
      $.ui.log(`session hive: no peer list (${err})`, { to: 'debug' })
    }
    return r
  })

  on('classic.SessionStart', async ($, e, next) => {
    blockExpected = true
    return next(e)
  })

  on('turn.start', async ($, e, next) => {
    if (!e.agentId) {
      busy = true
      turn = e.turnId
      await stampTurn($, false)
    }
    return next(e)
  })

  // A turn's end: the holder of HIRE's desk role past 250k, or its kit lead at 350k, with no successor started is sent back once to hand
  // off (hive.py `turn-end` decides and words it; e1130-88). A Stop that was already sent back, by this or any
  // other hook, is left alone, and hive.py answers once per turn, so a session that was told is never told in a
  // loop. A failed check lets the turn end.
  on('classic.Stop', async ($, e, next) => {
    await stampTurn($, true)   // before the settings hooks beneath run: this Stop is answered here
    const r = await next(e)
    if (headless || e.stop_hook_active || !turn || r.preventContinuation) return r
    try {
      const u = await measures($)
      const tokens = u.includes('--tokens') ? ['--tokens', u[u.indexOf('--tokens') + 1]!] : []
      // Ten seconds at most on every session's turn end; only hive.py's own line sends a session back.
      const text = (await hive($, ['turn-end', '--turn', turn, ...tokens], '', 10000)).trim()
      if (text.startsWith('[session hive]')) return { ...r, block: r.block ? `${r.block}\n\n${text}` : text }
    } catch (err) {
      $.ui.log(`session hive: the turn's end not checked (${err})`, { to: 'debug' })
    }
    return r
  }).catch(($, e, next) => next(e))

  on('turn.complete', async ($, e, next) => {
    if (!e.agentId) {
      busy = false
      turn = ''   // a Stop outside a main-loop turn is not asked about
      blockExpected = false   // its turn has passed: from here only a block that came counts
    }
    return next(e)
  })

  // A summary in the middle of a turn takes the rules too, and a long errand is one turn: put them back as a note
  // beside the turn's next request.
  on('turn.step', async function* ($, e, next) {
    if (!e.agentId && !headless) {
      const shrank = e.messageCount < messageCount
      messageCount = e.messageCount
      sent = ''   // this request carries what was sent before it
      if (shrank) {
        const text = await rulesDue($)
        if (text) {
          const r = await $.session.append({ message: { type: 'user', content: [{ type: 'text', text }] } }).catch(err => ({ deny: String(err) }))
          if ('deny' in r && r.deny !== undefined) {
            sent = ''
            $.ui.log(`session hive: the rules were not put back (${r.deny})`, { to: 'debug' })
          }
        }
      }
    }
    return yield* next(e)
  })

  on('session.receive', async ($, e, next) => {
    if (headless || e.origin.kind !== 'peer' || 'teammate' in e.origin || e.agentId) return next(e)
    try {
      const args = ['receive', '--from', senderOf(e.text), '--busy', busy ? '1' : '0', ...(await measures($))]
      const verdict = JSON.parse(await hive($, args, e.text)) as { action: string; reason?: string; text?: string }
      if (verdict.action === 'hold') return { consumed: `session hive: waits for the user (${verdict.reason})` }
      if (verdict.text) return next({ ...e, text: verdict.text })
    } catch (err) {
      $.ui.log(`session hive: delivered unchecked (${err})`, { to: 'debug' })
    }
    return next(e)
  }).catch(($, e, next) => next(e))

  // Each user prompt carries the notes that waited for this session, then
  // "Since you last looked": what other sessions in this workspace did since
  // the last prompt (decisions, roles, handoffs, notes, messages, claims). The
  // fold rides here and not in prompt.context, which the engine computes once
  // per conversation. Nothing new adds nothing. After a long wait hive.py
  // screens the news against what this session is doing, so the prompt goes
  // to it on stdin.
  on('prompt.submit', async ($, e, next) => {
    if (headless) return next(e)
    // A prompt that starts a turn carries the rules when they are missing; one that joins a running turn leaves them
    // to `turn.step`. Neither /compact nor /clear leaves a conversation to give them to.
    const house = e.turnId !== undefined || e.command?.name === 'compact' || e.command?.name === 'clear' ? Promise.resolve('') : rulesDue($)
    const enter = async (blocks: string[]) => {
      const text = await house
      const all = [text, ...blocks].filter(Boolean)
      await stampSource($, e)   // last, so it is fresh when the settings hooks read it
      const r = await next(all.length ? { ...e, context: [...(e.context ?? []), ...all] } : e)
      if (text && r.drop !== undefined) sent = ''   // it never entered, nor did they
      return r
    }
    if (e.origin?.kind === 'scheduled-trigger') {
      // A lead wakes on its own timer too: name its crew sessions past the hand-off ceiling.
      return enter([(await hive($, ['crew']).catch(() => '')).trim()])
    }
    if (e.command || !isUser(e.origin)) return enter([])
    const read = async (args: string[], what: string, stdin = ''): Promise<string> => {
      try {
        return (await hive($, args, stdin)).trim()
      } catch (err) {
        $.ui.log(`session hive: ${what} not read (${err})`, { to: 'debug' })
        return ''
      }
    }
    const cwd = await $.session.cwd()
    return enter(await Promise.all([
      read(['held', '--take'], 'waiting notes'),
      read(['since', '--take', '--cwd', cwd], 'since you last looked', e.text ?? ''),
    ]))
  }).catch(($, e, next) => next(e))

  on('session.send', async ($, e, next) => {
    if (e.agentId || headless) return next(e)
    // A message to a session that handed its role or its work on (a replaced Desk, a builder with a successor) is
    // refused, naming the session that answers for it now, and the sender writes to that one itself. The send is
    // never changed here: auto mode judges a SendMessage as the model wrote it, so one whose recipient or text a
    // hook changed has no verdict and is not sent (every redirect 12-05 to 12-11). A failed lookup sends it as
    // addressed.
    let asleep = false
    try {
      const v = JSON.parse(await hive($, ['addressed', '--to', e.to], e.text)) as { action: string; message?: string; asleep?: boolean }
      if (v.action === 'refuse' && v.message) return { isDelivered: false, reason: v.message }
      asleep = v.action === 'keep' && v.asleep === true
    } catch (err) {
      $.ui.log(`session hive: addressee not checked (${err})`, { to: 'debug' })
    }
    if (DEBRIEF.test(e.text)) {
      try {
        const verdict = JSON.parse(await hive($, ['check', '--to', e.to], e.text)) as { action: string; message?: string }
        if (verdict.action === 'refuse' && verdict.message) return { isDelivered: false, reason: verdict.message }
      } catch (err) {
        $.ui.log(`session hive: debrief not checked (${err})`, { to: 'debug' })
      }
    }
    // A session Claude Code retired after an hour at its prompt has no process to take the message: hive.py
    // resumes it with the message as its prompt (once, within the wake limits), or keeps the message for it.
    if (asleep) {
      try {
        const u = await measures($)
        const usage = u.includes('--usage') ? ['--usage', u[u.indexOf('--usage') + 1]!] : []
        const w = JSON.parse(await hive($, ['wake', '--to', e.to, ...usage], e.text)) as { action: string; job?: string; reason?: string }
        // Kept for it, the message is queued as a held one is on the receiving side: the sender sees it delivered.
        if (w.action === 'woke' || w.action === 'hold') {
          if (w.action === 'hold') $.ui.log(`session hive: ${w.reason ?? 'asleep: the message waits for it'}`, { to: 'debug' })
          await hive($, ['sent', '--to', e.to], e.text).catch(() => {})
          return { isDelivered: true }
        }
      } catch (err) {
        $.ui.log(`session hive: wake not tried (${err})`, { to: 'debug' })
      }
    }
    const r = await next(e)
    await hive($, ['sent', '--to', e.to, ...(r.isDelivered ? [] : ['--undelivered'])], e.text).catch(() => {})
    return r
  }).catch(($, e, next) => next(e))

  // File claims: the first edit claims a file for an hour; another live
  // session's first edit of it inside that hour is refused once, naming the
  // holder, and its retry goes through. A failed check never blocks an edit.
  on('tool.call', { tool: 'Edit' }, async ($, e, next) => (await claimRefusal($, e.file_path)) ?? next(e))
    .catch(($, e, next) => next(e))
  on('tool.call', { tool: 'Write' }, async ($, e, next) => (await claimRefusal($, e.file_path)) ?? next(e))
    .catch(($, e, next) => next(e))
  on('tool.call', { tool: 'NotebookEdit' }, async ($, e, next) => (await claimRefusal($, e.notebook_path)) ?? next(e))
    .catch(($, e, next) => next(e))

  on('tool.call', { tool: 'Bash' }, async ($, e, next) => {
    if (e.run_in_background) await newWork($, 'a background command: ' + (e.description || e.command).slice(0, 60))
    else if (WORK_CMD.test(e.command)) await newWork($, (WORK_CMD.exec(e.command)?.[0] ?? 'a commit').replace(/\s+/g, ' '))
    return next(e)
  }).catch(($, e, next) => next(e))
  // Agent calls run in the background in this build; its old name, Task, reaches the same hook.
  for (const tool of ['Agent', 'Monitor', 'Workflow'] as const) {
    on('tool.call', { tool }, async ($, e, next) => {
      await newWork($, `a background ${tool}`)
      return next(e)
    }).catch(($, e, next) => next(e))
  }

  on('session.start', async ($, e, next) => {
    const entrypoint = (await $.env.get('CLAUDE_CODE_ENTRYPOINT').catch(() => undefined)) ?? ''
    headless = entrypoint.startsWith('sdk')
    const r = await next(e)
    if (await vscodeShows($)) await write($, true).catch(() => {})
    if (!headless) await watchInbox($).catch(err => $.ui.log(`session hive: no inbox (${err})`, { to: 'debug' }))
    // VS Code starts its sessions with isInteractive false, so the entrypoint is the test.
    if (entrypoint === 'claude-vscode') {
      await watchForSubSession($).catch(() => {})
      await tellWhatWasCutOff($).catch(err => $.ui.log(`session hive: resume note not read (${err})`, { to: 'debug' }))
    }
    return r
  })

  on('session.attach', async ($, e, next) => {
    const r = await next(e)
    if (e.surface === 'vscode') await write($, true).catch(() => {})
    return r
  })

  on('session.detach', async ($, e, next) => {
    const r = await next(e)
    if (e.surface === 'vscode' && !(await vscodeShows($))) await write($, false).catch(() => {})
    return r
  })

  on('session.end', async ($, e, next) => {
    if (await vscodeShows($)) await write($, false).catch(() => {})
    return next(e)
  })
}
