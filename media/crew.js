// The kit's crew on a tab (layout C, e1207-18): your own sessions first, the crew folded into one
// line under them. A crew session that needs you lifts into your part, tagged "crew". Pure, so the
// tests load it too (module.exports); the webview gets it as window.crewFold.
(function (root) {
  'use strict';
  // A crew row stays with the crew unless it needs you (blue).
  const lifts = r => !!r.crew && r.attention === 'waiting';
  // rows, in the panel's order -> { mine: rows of yours plus lifted crew, crew: the rest, kit leads first }
  function split(rows) {
    const mine = rows.filter(r => !r.crew || lifts(r));
    const crew = rows.filter(r => r.crew && !lifts(r));
    crew.sort((a, b) => !!b.crewLead - !!a.crewLead); // stable: each keeps the panel's order otherwise
    return { mine, crew };
  }
  // The fold line's count: [[count, words, kind]], only the ones that aren't zero, in this order.
  function summary(crew) {
    const n = k => crew.filter(k).length;
    const need = n(r => r.attention === 'waiting');
    return [
      [need, need === 1 ? 'needs you' : 'need you', 'waiting'],
      [n(r => r.status === 'busy' || r.status === 'watching'), 'running', 'busy'],
      [n(r => r.attention === 'closable'), 'ready to close', 'closable'],
      [n(r => r.attention === 'paused'), 'paused', 'paused'],
      [n(r => r.status === 'idle' && !r.attention && !r.closed), 'idle', ''],
    ].filter(p => p[0]);
  }
  const api = { split, summary, lifts };
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.crewFold = api;
})(this);
