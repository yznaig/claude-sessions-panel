# Sessions panel: design
> What the panel's look is settled on, and who settled it. A locked look changes only on Aaron's recorded word.
> Started 2026-12-11; older looks are in the comments of `media/panel.css`, with their decision ids.

**Tier:** long-lived (2026-12-11; 47 UI commits in 60 days and several sessions build on it. UI build framework, `architecture.md` §1).

## Locked looks
| Look | Rule | Applies to | Decision | Superseded by |
|---|---|---|---|---|
| Icon lane | A 14px icon before every session's name: Claude's burst in Claude orange (`#d97757`; `#c15f3c` on light themes), Codex's `>_` in the text color. No tag, no box. | every session row in `#list` and `#dismissed` | e1211-74, replaces the **codex** tag of 0.48.0 | e1211-79 |
| App badge | The same two marks as an 8px badge on the top-right edge of the session's dot, with a halo in the panel's background: Claude's burst in Claude orange (`#d97757`; `#c15f3c` on light themes), Codex's `>_` in the text color. Nothing before the name. The note's yellow dot (5px) sits on the top-left edge, its center the badge's mirrored (Aaron, 12-11; one owner, `--mark-x` / `--mark-y` in `.dotwrap`). | every session row in `#list` and `#dismissed`, open or closed, in every dot state | e1211-79, amends e1211-74 | |
