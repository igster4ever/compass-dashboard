# P64 Gain-Gated Learning Promotion — spike re-check

Date: 2026-11-29. Status: **NO-GO** (void, not only "not yet"). Written in Simplified Technical English.
Replaces the 2026-09-11 check in the reality backlog.

## Question

The 2026-09-11 spike found no data to design a promotion panel against. It said: re-check when a
namespace runs `promote-learning`. Does any data exist now?

## Findings (all 17 namespace folders under `~/.claude/loop/`, 687 learnings)

| Check | 2026-09-11 | 2026-11-29 |
|-------|-----------|-----------|
| Learnings with `promoted: true` | 0 | **0** |
| Learnings with any `promot*` or `gain*` key | not checked | **0** |
| `promote-learning` command in compass core | existed (never run) | **gone**: `compass.sh promote-learning` answers "Unknown command" |
| Non-empty `learning_applications.jsonl` | 0 namespaces | 5 namespaces, 51 rows (click-news 23, compass-dashboard 9, standards-compliance-audit 9, compass 8, compass-pulse 2) |

Core still reads `promoted` once, as a 1.15x retrieval-rank nudge (`_PROMOTED_RANK_NUDGE` in
`compass/learnings.py`). Nothing writes the field any more, so the nudge never fires. `_compute_learning_gain`
left core earlier (ca3f659), and the command that set `promoted` has now gone too.

## Decision

**No-go.** The mechanism the panel would show (gain-gated promotion) no longer exists in core, and
no learning was ever promoted. Do not build a promotion panel, and drop P64 from the dashboard backlog.

What changed since September is the Applied data, and it is already wired: `appliedSessions` feeds
the Learnings "Applied" column (`learningApplied()`). That column covers the useful part of P64's
intent (which learnings were used), without a promotion state.

## Re-open only if

Core re-introduces a writer for `promoted` (or a gain field) **and** at least one learning carries it.
`tests/test_surface_inventory.py` will fail on a new learning key, so that event surfaces by itself.

## Follow-up for close

The reality bullet "P64 Gain-Gated Learning Promotion spike (2026-09-11)…" in the Backlog should be
replaced by a one-line "P64 closed no-go 2026-11-29, see docs/backlog/p64-promotion-spike-2026-11-29.md".
That edit goes through `compass.sh` at session close, never by hand.
