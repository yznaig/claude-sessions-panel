// Search over every Claude Code session on this machine: titles, what you said, Claude's final
// replies, and the files each session touched.
//
//   const index = new SearchIndex({ roots, cacheFile, now })
//   await index.update()                    reads what changed since the last update (a little at a time)
//   index.search(query, { shows, limit, origin, yours, byWords })  -> ranked results with a snippet
//   index.progress                          -> { done, total } while the first build runs
//   askPrompt(query, results) / readAnswer(text, results)   the Ask Claude request and its reply
//
// Each transcript is read once, then only the bytes added since; the index is saved to `cacheFile`
// so the next start only reads what changed. Tool output is left out: it is most of a transcript's
// size and most of the noise. No VS Code here.
'use strict';
const fs = require('fs');
const fsp = fs.promises;
const path = require('path');
const { performance } = require('perf_hooks');

const FORMAT = 3; // bump when what is kept per session changes, so saved indexes are rebuilt
const HEADLESS = new Set(['sdk-cli', 'sdk-ts', 'sdk-py', 'sdk']);
const NOISE = ['<ide_opened_file>', '<ide_selection>', '<command-name>', '<command-message>', '<local-command',
  '<system-reminder>', '<task-notification>', '<bash-stdout>', '<bash-stderr>', '<bash-input>',
  'This session is being continued from a previous conversation', 'Caveat: The messages below'];
const PATH_KEYS = ['file_path', 'path', 'notebook_path'];
// Sessions run in a session's scratchpad (probes, tests): not worth finding.
const THROWAWAY = /^\/tmp\/claude-\d+\/|\/scratchpad(\/|$)/;
const KEEP = { prompt: 4000, reply: 3000, prompts: 60000, replies: 80000, files: 60 };
// How much each place a word turns up counts.
const WEIGHT = { title: 4, you: 1.5, file: 1, claude: 1 };
const SLICE_MS = 12;
const SLOW_ROOT_MS = 120e3;
const SAVE_MS = 30e3;
const HEAD_BYTES = 256; // work in slices this long, so the editor stays responsive during the first build

const clean = t => String(t || '')
  .replace(/<(system-reminder|ide_selection|ide_opened_file)>[\s\S]*?<\/\1>/g, '')
  .replace(/<\/?pasted_content[^>]*>/g, '').trim();

function humanText(r) {
  if (r.isMeta || r.isSidechain) return null;
  const c = r.message && r.message.content;
  let parts;
  if (typeof c === 'string') parts = [c];
  else if (Array.isArray(c)) {
    if (c.some(b => b && b.type === 'tool_result')) return null;
    parts = c.filter(b => b && b.type === 'text').map(b => b.text || '');
  } else return null;
  const text = clean(parts.join('\n'));
  // A slash command: what you asked is its name and arguments.
  const name = /<command-name>([^<]*)<\/command-name>/.exec(text);
  if (name) {
    const args = /<command-args>([\s\S]*?)<\/command-args>/.exec(text);
    return `${name[1].trim()} ${args ? args[1].trim() : ''}`.trim() || null;
  }
  if (!text || NOISE.some(n => text.startsWith(n))) return null;
  return text;
}

// Keeps a list of texts under a total size, dropping the oldest.
function pushCapped(list, text, each, total) {
  list.push(text.slice(0, each));
  let size = list.reduce((n, t) => n + t.length, 0);
  while (size > total && list.length > 1) size -= list.shift().length;
}

function fresh(file) {
  return {
    file, id: path.basename(file, '.jsonl'), offset: 0, head: '', mtime: 0,
    title: '', ai: '', cwd: '', entry: '', start: 0, end: 0, turns: 0, firstKey: '',
    prompts: [], replies: [], reply: '', files: {},
  };
}

// One transcript line into the session's entry.
function scan(s, line) {
  const user = line.indexOf('"type":"user"') >= 0;
  const assistant = line.indexOf('"type":"assistant"') >= 0;
  if (!user && !assistant && line.indexOf('-title"') < 0) return;
  if (user && line.indexOf('"tool_result"') >= 0) return; // tool output
  let r;
  try { r = JSON.parse(line); } catch { return; }
  if (r.type === 'custom-title' && r.customTitle) { s.title = r.customTitle; return; }
  if (r.type === 'ai-title' && r.aiTitle) { s.ai = r.aiTitle; return; }
  if (r.type !== 'user' && r.type !== 'assistant') return;
  if (r.isSidechain) return;
  const at = Date.parse(r.timestamp) || 0;
  if (at) { s.start = s.start || at; s.end = Math.max(s.end, at); }
  s.cwd = s.cwd || r.cwd || '';
  s.entry = s.entry || r.entrypoint || '';
  if (r.type === 'user') {
    const text = humanText(r);
    if (!text) return;
    if (s.reply) { pushCapped(s.replies, s.reply, KEEP.reply, KEEP.replies); s.reply = ''; }
    s.turns += 1;
    // A fork copies its parent's history, timestamps included: the first prompt and its time mark the pair.
    if (!s.firstKey) s.firstKey = `${r.timestamp || ''}|${text.slice(0, 200)}`;
    pushCapped(s.prompts, text, KEEP.prompt, KEEP.prompts);
    return;
  }
  const blocks = Array.isArray(r.message && r.message.content) ? r.message.content : [];
  for (const b of blocks) {
    if (!b) continue;
    if (b.type === 'tool_use') {
      s.reply = ''; // text before a tool call was interim; the turn's final reply comes after the last one
      const input = b.input || {};
      for (const k of PATH_KEYS) if (typeof input[k] === 'string' && input[k]) s.files[input[k]] = (s.files[input[k]] || 0) + 1;
    } else if (b.type === 'text' && b.text) s.reply += (s.reply ? '\n\n' : '') + b.text;
  }
}

// Words a question is made of but a session is not found by.
const COMMON = new Set(('the and for are but not you your yours our ours was were has have had did does doing done ' +
  'what when where which who whom whose why how that this these those there here then than them they their ' +
  'with from into onto about over under again also just like some any all can could would should shall ' +
  'its it\'s been being get got let make made say said tell told know think want need one ones way thing things ' +
  'session sessions claude decide decided talk talked mention mentioned remember').split(' '));

// The words and "quoted phrases" of a query, lowercased, without common words (unless that is all
// there is).
function termsOf(q) {
  const phrases = [...String(q).matchAll(/"([^"]+)"/g)].map(m => m[1].trim().toLowerCase()).filter(Boolean);
  const rest = String(q).replace(/"[^"]*"/g, ' ');
  const words = (rest.match(/[\p{L}\p{N}_./'-]{3,}/gu) || []).map(w => w.toLowerCase());
  const telling = words.filter(w => !COMMON.has(w));
  return [...new Set([...phrases, ...(telling.length || phrases.length ? telling : words)])];
}

function count(hay, t) {
  let n = 0;
  for (let i = hay.indexOf(t); i >= 0; i = hay.indexOf(t, i + t.length)) n++;
  return n;
}

const SNIPPET = 200;
// The passage that best shows why a session matched: the one holding the most of the terms.
function snippetOf(s, terms) {
  const units = [];
  if (s.titleText) units.push(['title', s.titleText]);
  for (const t of s.prompts) units.push(['you', t]);
  for (const t of s.allReplies) units.push(['claude', t]);
  for (const f of Object.keys(s.files)) units.push(['file', f]);
  let best = null;
  for (const [where, text] of units) {
    const low = text.toLowerCase();
    const hits = terms.filter(t => low.includes(t)).length;
    if (hits && (!best || hits > best.hits)) best = { where, text, low, hits };
  }
  if (!best) return null;
  const first = Math.min(...terms.map(t => best.low.indexOf(t)).filter(i => i >= 0));
  const from = Math.max(0, first - 60);
  let snippet = best.text.slice(from, from + SNIPPET).replace(/\s+/g, ' ');
  const lead = from > 0 ? '…' : '';
  snippet = lead + snippet + (from + SNIPPET < best.text.length ? '…' : '');
  const low = snippet.toLowerCase();
  const marks = [];
  for (const t of terms) for (let i = low.indexOf(t); i >= 0; i = low.indexOf(t, i + t.length)) marks.push([i, i + t.length]);
  marks.sort((a, b) => a[0] - b[0]);
  return { where: best.where === 'claude' ? 'Claude' : best.where, snippet, marks };
}

class SearchIndex {
  constructor({ roots, cacheFile, now }) {
    this.roots = roots;
    this.cacheFile = cacheFile;
    this.now = now;
    this.byFile = new Map();
    this.progress = { done: 0, total: 0 };
    this.running = null;
    this.slowRoots = new Map(); // root -> { at, files }, for folders across the WSL boundary
    this.saveTimer = null;
    try {
      const saved = JSON.parse(fs.readFileSync(cacheFile, 'utf8'));
      if (saved.format === FORMAT) for (const s of saved.sessions) this.byFile.set(s.file, s);
    } catch { /* first start, or an old format: built from scratch */ }
  }

  // Every transcript with its size and time: [{ file, size, mtime }]. A folder across the WSL
  // boundary (/mnt/...) is slow to list, so it is looked at again only every SLOW_ROOT_MS.
  async files() {
    const out = [];
    for (const root of this.roots()) {
      const slow = root.startsWith('/mnt/');
      const kept = this.slowRoots.get(root);
      if (slow && kept && performance.now() - kept.at < SLOW_ROOT_MS) { out.push(...kept.files); continue; }
      const found = [];
      let dirs = [];
      try { dirs = (await fsp.readdir(root, { withFileTypes: true })).filter(d => d.isDirectory()); } catch { continue; }
      for (const d of dirs) {
        let names = [];
        try { names = await fsp.readdir(path.join(root, d.name), { withFileTypes: true }); } catch { continue; }
        // Only <project>/<id>.jsonl: subagents live a level down, in <id>/subagents/. A link is the panel's
        // (a worktree session opened in its repo's window, e1210-30): its file is indexed where it really is.
        const jsonl = names.filter(n => n.isFile() && n.name.endsWith('.jsonl')).map(n => path.join(root, d.name, n.name));
        const stats = await Promise.all(jsonl.map(f => fsp.stat(f).then(st => ({ file: f, size: st.size, mtime: st.mtimeMs }), () => null)));
        found.push(...stats.filter(Boolean));
      }
      if (slow) this.slowRoots.set(root, { at: performance.now(), files: found });
      out.push(...found);
    }
    return out;
  }

  // Reads whatever changed since the last update. Calls made while one runs share it.
  update() {
    if (!this.running) this.running = this.build().finally(() => { this.running = null; });
    return this.running;
  }

  async build() {
    const files = await this.files();
    const present = new Set(files.map(x => x.file));
    let changed = 0;
    for (const f of [...this.byFile.keys()]) if (!present.has(f)) { this.byFile.delete(f); changed++; }
    const todo = [];
    for (const { file: f, size, mtime } of files) {
      const s = this.byFile.get(f);
      if (!s || size !== s.offset || mtime !== s.mtime) todo.push([f, { size, mtimeMs: mtime }]);
    }
    this.progress = { done: 0, total: todo.length };
    let slice = performance.now();
    for (const [f, st] of todo) {
      if (this.stopped) return;
      let s = this.byFile.get(f);
      try {
        const fh = await fsp.open(f, 'r');
        try {
          // The file's first bytes tell a file rewritten in place (same size or longer) from one appended to.
          const first = Buffer.alloc(HEAD_BYTES);
          const got = (await fh.read(first, 0, HEAD_BYTES, 0)).bytesRead;
          const headOf = len => first.toString('base64', 0, Math.min(got, len));
          // Compared over the bytes already read, which an append never changes.
          if (!s || st.size < s.offset || (s.head && headOf(Math.min(HEAD_BYTES, s.offset)) !== s.head)) s = fresh(f);
          // Worked on as a copy: a save meanwhile keeps the last whole state.
          s = { ...s, prompts: [...s.prompts], replies: [...s.replies], files: { ...s.files } };
          // Whole lines only: the offset stays at a line's start, so a line still being written, or a
          // character split between reads, is read again whole next time.
          let chunk = 4 << 20;
          while (s.offset < st.size) {
            const buf = Buffer.alloc(Math.min(chunk, st.size - s.offset));
            const { bytesRead } = await fh.read(buf, 0, buf.length, s.offset);
            if (!bytesRead) break;
            const cut = buf.lastIndexOf(10, bytesRead - 1);
            if (cut < 0) {
              if (s.offset + bytesRead >= st.size) break; // the last line is not finished yet
              chunk *= 2; continue;                         // one line longer than the chunk
            }
            for (const line of buf.toString('utf8', 0, cut).split('\n')) {
              scan(s, line);
              if (performance.now() - slice > SLICE_MS) {
                await new Promise(r => setImmediate(r)); slice = performance.now();
                if (this.stopped) return;
              }
            }
            s.offset += cut + 1;
          }
          s.head = headOf(Math.min(HEAD_BYTES, s.offset));
        } finally { await fh.close(); }
      } catch { continue; }
      s.mtime = st.mtimeMs;
      delete s.low; // the lowercased copy is rebuilt on the next search
      this.byFile.set(f, s);
      changed++;
      this.progress.done += 1;
    }
    if (!changed) return;
    // Saving the whole index takes ~100 ms: at once after a big build, else at most every SAVE_MS.
    if (changed > 20 || !fs.existsSync(this.cacheFile)) this.save();
    else if (!this.saveTimer) { this.saveTimer = setTimeout(() => this.save(), SAVE_MS); this.saveTimer.unref(); }
  }

  // Writes any unsaved change now (the panel stopping), and stops a build under way.
  flush() { this.stopped = true; if (this.saveTimer) this.save(); }

  save() {
    if (this.saveTimer) { clearTimeout(this.saveTimer); this.saveTimer = null; }
    try {
      fs.mkdirSync(path.dirname(this.cacheFile), { recursive: true });
      const sessions = [...this.byFile.values()].map(({ low, titleText, allReplies, ...s }) => s);
      const tmp = `${this.cacheFile}.${process.pid}.tmp`; // windows saving at once each write their own
      fs.writeFileSync(tmp, JSON.stringify({ format: FORMAT, sessions }));
      fs.renameSync(tmp, this.cacheFile);
    } catch { /* kept in memory; rebuilt next start */ }
  }

  // The sessions worth searching: one per id (the longest copy across config folders), no headless
  // runs or throwaway folders.
  sessions() {
    const byId = new Map();
    for (const s of this.byFile.values()) {
      if (!s.turns || HEADLESS.has(s.entry) || THROWAWAY.test(s.cwd)) continue;
      const prev = byId.get(s.id);
      if (!prev || s.turns > prev.turns) byId.set(s.id, s);
    }
    return [...byId.values()];
  }

  // Ranked results for a query. `shows(cwd)` limits them to some folders (this window). `origin(id)` says who
  // started a session (origins.js): yours, sit-downs and Desks come before what sessions and timers started, unless
  // `byWords`; `yours` leaves the others out.
  search(query, { shows = () => true, limit = 30, origin = () => null, yours = false, byWords = false } = {}) {
    const terms = termsOf(query);
    if (!terms.length) return [];
    const now = this.now();
    const pool = this.sessions().filter(s => shows(s.cwd));
    for (const s of pool) {
      if (s.low) continue;
      s.titleText = s.title || s.ai || '';
      s.allReplies = s.reply ? [...s.replies, s.reply] : s.replies;
      s.low = {
        title: s.titleText.toLowerCase(), you: s.prompts.join('\n').toLowerCase(),
        file: Object.keys(s.files).join('\n').toLowerCase(), claude: s.allReplies.join('\n').toLowerCase(),
      };
    }
    // BM25-style: a word found in few sessions counts for more than one found in most; repeats add
    // less and less; a long session needs more repeats than a short one to count the same.
    const counts = pool.map(s => terms.map(t => Object.fromEntries(Object.keys(WEIGHT).map(f => [f, count(s.low[f], t)]))));
    const n = Math.max(1, pool.length);
    const idf = terms.map((_, i) => {
      const df = counts.filter(c => Object.values(c[i]).some(Boolean)).length;
      return Math.log(1 + (n - df + 0.5) / (df + 0.5));
    });
    const avg = f => pool.reduce((a, s) => a + s.low[f].length, 0) / n || 1;
    const avgLen = { you: avg('you'), claude: avg('claude') };
    const K = 1.2, B = 0.75;
    const scored = [];
    pool.forEach((s, si) => {
      let score = 0, matched = 0;
      terms.forEach((t, i) => {
        let here = 0;
        for (const [f, w] of Object.entries(WEIGHT)) {
          const tf = counts[si][i][f];
          if (!tf) continue;
          const norm = avgLen[f] ? 1 - B + B * s.low[f].length / avgLen[f] : 1;
          here += w * tf * (K + 1) / (tf + K * norm);
        }
        if (here) { matched += 1; score += idf[i] * here * (t.includes(' ') ? 1.5 : 1); }
      });
      if (!score) return;
      score *= (matched / terms.length) ** 2;                          // every word beats one word often
      if (terms.every(t => s.low.title.includes(t))) score *= 2;      // its title says it all
      const days = Math.max(0, now - (s.end || s.mtime)) / 86400e3;
      score *= 1 + Math.exp(-days / 14);                              // recent first, when close
      scored.push({ s, score });
    });
    const q = String(query).trim().replace(/^"(.*)"$/, '$1').toLowerCase();
    const qWords = new Set(q.replace(/"/g, ' ').split(/\s+/));
    for (const x of scored) {
      const title = x.s.titleText.trim().toLowerCase();
      // Named by its title, or by a one-word title with a digit in it (desk-12): first, whoever started it.
      x.named = !!title && (title === q || (/^\S*\d\S*$/.test(title) && qWords.has(title)));
      x.by = origin(x.s.id);
      x.mine = !!(x.by && x.by.mine);
    }
    scored.sort((a, b) => b.named - a.named || (byWords ? 0 : b.mine - a.mine) || b.score - a.score || (b.s.end || b.s.mtime) - (a.s.end || a.s.mtime));
    const out = [];
    // A fork and the session it came from share their start: a match in that shared part (the same
    // passage, word for word) shows once, as the better-ranked of the two.
    const shown = new Set();
    for (const { s, score, by, mine } of scored) {
      if (out.length >= limit) break;
      if (yours && !mine) continue;
      const snip = snippetOf(s, terms);
      const key = `${s.firstKey}\n${snip.where}\n${snip.snippet}`;
      if (shown.has(key)) continue;
      shown.add(key);
      out.push({
        id: s.id, title: s.titleText || s.prompts[0] && s.prompts[0].slice(0, 80) || s.id.slice(0, 8),
        cwd: s.cwd, repo: path.basename(s.cwd || '') || '?', end: s.end || s.mtime, turns: s.turns, file: s.file,
        score: Math.round(score * 10) / 10, by: by ? by.label : '', yours: mine, ...snip,
      });
    }
    return out;
  }

  // The most recently active sessions, for Ask Claude when few match the words.
  recent(limit, shows = () => true) {
    return this.sessions().filter(s => shows(s.cwd)).sort((a, b) => (b.end || b.mtime) - (a.end || a.mtime)).slice(0, limit)
      .map(s => ({ id: s.id, title: s.title || s.ai || (s.prompts[0] || '').slice(0, 80) || s.id.slice(0, 8), cwd: s.cwd, repo: path.basename(s.cwd || '') || '?', end: s.end || s.mtime, turns: s.turns }));
  }

  // What Ask Claude reads for one result: its title, first prompt, and the passages that matched.
  excerpt(id, terms, budget = 1500) {
    const s = this.sessions().find(x => x.id === id);
    if (!s) return '';
    const parts = [`First message: ${(s.prompts[0] || '').slice(0, 300)}`];
    // The passages holding the most of the words, each cut around where they cluster.
    const units = [];
    const consider = (who, text) => {
      const low = text.toLowerCase();
      let best = null;
      for (let at = 0; at < low.length; at += 300) {
        const win = low.slice(Math.max(0, at - 300), at + 600);
        const hits = terms.filter(t => win.includes(t)).length;
        if (hits && (!best || hits > best.hits)) best = { hits, from: Math.max(0, at - 300) };
      }
      if (best) units.push({ who, hits: best.hits, piece: text.slice(best.from, best.from + 600).replace(/\s+/g, ' ') });
    };
    for (const t of s.prompts) consider('You', t);
    for (const t of (s.reply ? [...s.replies, s.reply] : s.replies)) consider('Claude', t);
    units.sort((a, b) => b.hits - a.hits);
    let left = budget;
    for (const u of units) {
      if (left <= 0) break;
      parts.push(`${u.who}: …${u.piece}…`);
      left -= u.piece.length;
    }
    return parts.join('\n');
  }
}

// ---- Ask Claude -----------------------------------------------------------------------------

function askPrompt(query, results, index) {
  const terms = termsOf(query);
  const blocks = results.map((r, i) =>
    `[${i + 1}] "${r.title}" (${r.repo}, last active ${new Date(r.end).toISOString().slice(0, 10)})\n${index.excerpt(r.id, terms)}`);
  return [
    'You help someone find something in their own past Claude Code sessions.',
    `Their question: ${query}`,
    '',
    'Excerpts from the sessions that best match it, numbered:',
    '',
    blocks.join('\n\n'),
    '',
    'Answer from these excerpts only. Reply with JSON and nothing else:',
    '{"answer": "<the answer in at most three short sentences, plain words>", "sources": [{"session": <number>, "quote": "<the exact words from that excerpt that show it, under 200 characters>"}]}',
    'If the excerpts do not answer it, reply {"answer": null, "sources": []}. Never guess.',
  ].join('\n');
}

// Claude's reply into { state, text, sources }, keeping only sources that are real results.
function readAnswer(text, results) {
  let body;
  try {
    const m = String(text).match(/\{[\s\S]*\}/);
    body = JSON.parse(m ? m[0] : text);
  } catch { return { state: 'error', text: 'Claude answered in a form the panel could not read.', sources: [] }; }
  if (!body || !body.answer) return { state: 'none', text: '', sources: [] };
  const sources = (Array.isArray(body.sources) ? body.sources : [])
    .map(x => ({ r: results[Number(x && x.session) - 1], quote: String((x && x.quote) || '').slice(0, 300) }))
    .filter(x => x.r);
  // One entry per session, its quotes together.
  const byId = new Map();
  for (const { r, quote } of sources) {
    const e = byId.get(r.id) || { id: r.id, title: r.title, repo: r.repo, cwd: r.cwd, file: r.file, quotes: [] };
    if (quote) e.quotes.push(quote);
    byId.set(r.id, e);
  }
  return { state: 'done', text: String(body.answer), sources: [...byId.values()].map(({ quotes, ...e }) => ({ ...e, quote: quotes.join(' … ') })) };
}

module.exports = { SearchIndex, askPrompt, readAnswer, termsOf };
