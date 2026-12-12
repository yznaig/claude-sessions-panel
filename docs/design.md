# Sessions panel: design
> What the panel's look is settled on, and who settled it. A locked look changes only on Aaron's recorded word.
> Started 2026-12-11 with one row; older looks are in the comments of `media/panel.css`, with their decision ids.

**Tier:** long-lived (2026-12-11; 47 UI commits in 60 days and several sessions build on it. UI build framework, `architecture.md` §1).

## Locked looks
| Look | Rule | Applies to | Decision | Superseded by |
|---|---|---|---|---|
| Icon lane | A 14px icon before every session's name: Claude's burst in Claude orange (`#d97757`; `#c15f3c` on light themes), Codex's `>_` in the text color. No tag, no box. | every session row in `#list` and `#dismissed` | e1211-74, replaces the **codex** tag of 0.48.0 | |
