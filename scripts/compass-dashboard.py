#!/usr/bin/env python3
"""
compass-dashboard.py — generate a self-contained HTML dashboard from compass loop data.
stdlib-only (json, pathlib, datetime, re, subprocess, argparse). No pip installs.

Usage:
    python3 compass-dashboard.py [--namespace <ns>] [--output <path>] [--no-open]
"""

import copy
import hashlib
import json
import math
import os
import sys
import time
import re
import statistics
import subprocess
import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import datetime, timezone, timedelta

LOOP_DIR    = Path.home() / ".claude" / "loop"
OUTPUT_PATH = Path.home() / "Downloads" / "compass-dashboard.html"


# ─────────────────────────────────────────────────────────────────────────────
# Utilities
# ─────────────────────────────────────────────────────────────────────────────

def _now_utc():
    return datetime.now(timezone.utc)


def _parse_iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def _time_ago(dt):
    if dt is None:
        return "never"
    delta = _now_utc() - dt
    secs = int(delta.total_seconds())
    if secs < 0:
        return "just now"
    if secs < 60:
        return f"{secs}s ago"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    days = secs // 86400
    return f"{days}d ago"


def _read_file(path):
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def _read_jsonl(path, problems=None):
    """Dict records of a JSONL file; [] when it is absent. Lines that are not valid JSON,
    or not a JSON object, are dropped. When `problems` is a list, each file with dropped
    lines or a read error adds one {file, issue} entry, so corruption is counted rather
    than rendered as "no data"."""
    items, bad = [], []
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return items
    except (OSError, UnicodeDecodeError) as e:
        if problems is not None:
            problems.append({"file": Path(path).name, "issue": f"unreadable: {e.__class__.__name__}"})
        return items
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            bad.append(n)
            continue
        if isinstance(rec, dict):
            items.append(rec)
        else:
            bad.append(n)
    if bad and problems is not None:
        noun = "line" if len(bad) == 1 else "lines"
        problems.append({"file": Path(path).name,
                         "issue": f"{len(bad)} malformed {noun} dropped (first: line {bad[0]})"})
    return items


def _read_json(path, problems=None):
    """A JSON object file as a dict; {} when it is absent. A corrupt or non-object file
    also gives {}, and adds one {file, issue} entry to `problems` when that is a list."""
    def fail(issue):
        if problems is not None:
            problems.append({"file": Path(path).name, "issue": issue})
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as e:
        return fail(f"invalid JSON at line {e.lineno}")
    except (OSError, UnicodeDecodeError) as e:
        return fail(f"unreadable: {e.__class__.__name__}")
    return data if isinstance(data, dict) else fail(f"not a JSON object ({type(data).__name__})")


def _e(s):
    """HTML-escape a string."""
    return (str(s)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;"))


# Local copies — keep in sync with scripts/compass/reality.py (can't import; stdlib-only constraint).
# Both sets are identical to core as of 2026-09-30.
_COMPLETION_MARKERS = frozenset({
    "complete", "live", "exists and works", "shipped", "passing", "done", "✓", "✅", "operational",
})
_BACKLOG_HEADERS = frozenset({
    "backlog", "planned", "missing", "next", "todo", "debt", "pending", "phase",
})

# Local copy of compass/reality.py's _NON_ACHIEVEMENT_HEADERS: sections that are neither
# achieved nor backlog (research signals, blocked work, known limitations), left out of the
# completeness denominator. In sync with core since 2026-09-30.
_NON_ACHIEVEMENT_HEADERS = frozenset({
    "external signals", "blocked", "known limitations", "known doc staleness",
})


def _iter_reality_bullets(reality_md):
    """Yield (text, excluded) for every non-empty, non-underscore bullet in reality_md.

    `excluded` bullets (backlog sections or non-achievement sections like directional
    research signals) are skipped from the P22 completeness denominator entirely.
    """
    excluded = False
    for line in reality_md.splitlines():
        s = line.strip()
        if s.startswith("#"):
            level = len(s) - len(s.lstrip("#"))
            if level == 2:
                header = s.lstrip("#").strip().lower()
                excluded = any(k in header for k in _BACKLOG_HEADERS | _NON_ACHIEVEMENT_HEADERS)
        elif s.startswith("- ") or s.startswith("* "):
            text = s[2:].strip()
            # A stub-skip check here (text.startswith("_")) was dead code: cmd_init's
            # stub reality.md ("_Not yet defined..._") has no "- "/"* " prefix at all, so
            # it never reaches this branch — the check only ever matched a *real* bullet
            # starting with a literal underscore, silently excluding it from completeness/
            # staleness/goal-outcome scans. Same bug fixed upstream in compass/reality.py
            # 2026-09-07 (da6a012); mirrored here.
            if not text:
                continue
            yield text, excluded


def _count_unbucketed_backlog_bullets(reality_md):
    """Mirror of compass core's reality._count_unbucketed_backlog_bullets: bullets under
    '## Backlog' that sit outside '### Tactical' / '### Strategic' (the only two buckets the
    backlog readers see), so they are invisible to the dashboard too."""
    count = 0
    in_backlog = in_bucket = False
    for line in reality_md.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            level = len(stripped) - len(stripped.lstrip("#"))
            name = stripped.lstrip("#").strip().casefold()
            if level <= 2:
                in_backlog, in_bucket = (level == 2 and name == "backlog"), False
            elif in_backlog and level == 3:
                in_bucket = name in ("tactical", "strategic")
            continue
        if in_backlog and not in_bucket and stripped[:2] in ("- ", "* "):
            count += 1
    return count


_WHAT_EXISTS_MAX = 20


def _count_what_exists_bullets(reality_md):
    """Mirror of compass core's reality._count_what_exists_bullets: bullets under
    '## What exists and works', its ### subsections included."""
    inside, count = False, 0
    for line in reality_md.splitlines():
        s = line.strip()
        if s.startswith("## ") or s == "##":
            inside = s.lstrip("#").strip().lower() == "what exists and works"
        elif inside and (s.startswith("- ") or s.startswith("* ")):
            count += 1
    return count


_HEADING_IN_TEXT_RE = re.compile(r"(?:^|\s|`)#{2,6} \S")  # mirrors core reality.py


def _check_reality_structure(reality_md):
    """P17 structure warnings, a mirror of compass core's reality._check_reality_structure:
    missing sections (any `#`-depth header counts, matched case-insensitively), then the
    an oversized 'What exists and works' (over 20 bullets), then bullets quoting a heading
    (by hash), then the count of backlog bullets outside the Tactical/Strategic buckets."""
    headers_found = {line.strip().lstrip("#").strip().lower()
                     for line in reality_md.splitlines() if line.strip().startswith("##")}
    warnings = [f"Missing section: {label}"
                for label, variant in (("## What exists and works", "what exists and works"),
                                       ("## Backlog", "backlog"))
                if variant not in headers_found]
    exists = _count_what_exists_bullets(reality_md)
    if exists > _WHAT_EXISTS_MAX:
        warnings.append(
            f"'## What exists and works' holds {exists} bullets (rule: about {_WHAT_EXISTS_MAX}). "
            f"Say what is true now, not what happened: at the next close, remove or merge the "
            f"bullets newer ones supersede. This is a close-time step (close-prepare's "
            f"`close_steps`), never a session goal.")
    headed = [hashlib.sha256(t.encode()).hexdigest()[:8]
              for t in (line.strip()[2:].strip() for line in reality_md.splitlines()
                        if line.strip().startswith(("- ", "* ")))
              if t and _HEADING_IN_TEXT_RE.search(t)]
    if headed:
        warnings.append(
            f"{len(headed)} bullet(s) contain heading text ({', '.join(headed[:5])}). Read sections "
            f"with `list-reality-bullets`, not by splitting on headings; reword the bullet if you can.")
    flat = _count_unbucketed_backlog_bullets(reality_md)
    if flat:
        warnings.append(
            f"{flat} bullet(s) sit directly under '## Backlog', outside '### Tactical' / "
            f"'### Strategic'. 'compass backlog' and the dashboard ignore them -- move them "
            f"under one of those headings.")
    return warnings


def _reality_completeness(reality_md):
    """P22 completeness %, a line-for-line mirror of compass core's section-aware
    reality.py::_compute_reality_completeness (2026-09-30): only `##` headers change
    section; backlog/non-achievement sections are left out; every bullet under an H2 that
    carries a completion marker ("What exists and works") counts as achieved; any other
    section scores per bullet. The live-parity test in test_data_loading.py fails if the
    two drift.
    """
    excluded = False
    section_achieved = False
    total = 0
    achieved = 0
    for line in reality_md.splitlines():
        s = line.strip()
        if s.startswith("#"):
            if len(s) - len(s.lstrip("#")) == 2:
                header = s.lstrip("#").strip().lower()
                excluded = any(k in header for k in _BACKLOG_HEADERS | _NON_ACHIEVEMENT_HEADERS)
                section_achieved = any(m in header for m in _COMPLETION_MARKERS)
        elif s.startswith("- ") or s.startswith("* "):
            text = s[2:].strip()
            if not text or excluded:
                continue
            total += 1
            if section_achieved or any(marker in text.lower() for marker in _COMPLETION_MARKERS):
                achieved += 1
    if total == 0:
        return None
    return round(achieved / total * 100, 1)


def _corpus_health(active_learnings, superseded_count):
    total = len(active_learnings)
    if total < 3:
        return None
    unvalidated_hyp = sum(
        1 for l in active_learnings
        if l.get("learning_type") == "hypothesis" and not l.get("validation_result")
    )
    low_weight = sum(1 for l in active_learnings if (l.get("weight") or 1) == 1)
    total_with_sup = total + superseded_count

    score = 100
    score -= int((unvalidated_hyp / total) * 30)
    score -= int((low_weight / total) * 20)
    if superseded_count > 0:
        score += min(10, int(superseded_count / total_with_sup * 20))

    return {
        "score":                 max(0, min(100, score)),
        "unvalidatedHypotheses": unvalidated_hyp,
        "lowWeightCount":        low_weight,
        "totalActive":           total,
        "supersededCount":       superseded_count,
    }


_ZONE_LABELS = ("golden", "warning", "preference")  # P56 — mirrors template.html's zoneLabels map


def _zone_distribution(learnings):
    """Count active learnings by P56 zone classification (golden/warning/preference).

    A learning with no `zone` key (pre-P56 entries) or a value outside the three known
    labels is counted as 'unclassified' — matches template.html's per-row zone badge
    guard, which silently renders no badge for those cases. Counts always sum to
    len(learnings). Kept as a top-level sibling to corpus_health rather than nested
    under it, since corpus_health returns None below 3 active learnings but a zone
    count is meaningful even at 1-2.
    """
    counts = {"golden": 0, "warning": 0, "preference": 0, "unclassified": 0}
    for l in learnings:
        z = l.get("zone")
        counts[z if z in _ZONE_LABELS else "unclassified"] += 1
    return counts


_FAILURE_DIMENSIONS = ("cadence-timing", "api-schema-gap", "step-sequencing", "cross-namespace-scope")


def _failure_dimension_distribution(skill_feedback):
    """P69 — dashboard-only aggregation of skill_feedback[] by failure_dimension.

    compass core (feedback.py) only added the per-entry closed-enum field plus a
    single-value exact-match filter on cmd_get_skill_feedback — no grouping/counting
    exists upstream, this is purely a dashboard-side rollup on top of the raw entries
    already loaded by load_namespace(). Entries with no failure_dimension (pre-P69) or
    a value outside the closed enum count as "unclassified", so counts always sum to
    len(skill_feedback) — mirrors _zone_distribution's same convention. `dominant` is
    the highest-count bucket (enum order breaks ties, "unclassified" last), or None
    when skill_feedback is empty.
    """
    counts = {k: 0 for k in _FAILURE_DIMENSIONS}
    counts["unclassified"] = 0
    for f in skill_feedback:
        dim = f.get("failure_dimension")
        counts[dim if dim in counts else "unclassified"] += 1
    total = sum(counts.values())
    dominant = max(counts, key=lambda k: counts[k]) if total else None
    return {"counts": counts, "total": total, "dominant": dominant}


_CONFIDENCE_ORDER = ("low", "medium", "high")  # P59: local copy of compass/learnings.py's constant
_MIN_RESOLVED_HYPOTHESES = 8  # P59: sample-size guard — below this, bucket percentages are noise


def _compute_confidence_calibration(learnings):
    """P59 — mirrors compass core's compass/learnings.py::_compute_confidence_calibration exactly.

    Groups resolved hypothesis learnings (learning_type == "hypothesis" with
    validation_result in ("confirmed", "disproven")) by stated confidence and computes a
    confirm_rate per bucket, then flags miscalibration: either a non-monotonic ordering
    (a higher stated confidence should never confirm less often than a lower one) or weak
    discrimination (low/high buckets differ by less than 0.20). Purely observational —
    never mutates a learning or feeds back into ranking/priority. Takes the *unfiltered*
    learnings list (all_learnings, not active_learnings) to match compass core reading
    learnings.jsonl raw — an archived/superseded hypothesis is still a resolved data point.
    """
    resolved = [
        l for l in learnings
        if l.get("learning_type") == "hypothesis" and l.get("validation_result") in ("confirmed", "disproven")
    ]
    if len(resolved) < _MIN_RESOLVED_HYPOTHESES:
        return {
            "sufficient_sample": False,
            "resolved_count": len(resolved),
            "min_required": _MIN_RESOLVED_HYPOTHESES,
            "buckets": {},
            "miscalibrated": None,
        }

    buckets = {}
    for level in _CONFIDENCE_ORDER:
        bucket_learnings = [l for l in resolved if l.get("confidence") == level]
        confirmed = sum(1 for l in bucket_learnings if l["validation_result"] == "confirmed")
        n = len(bucket_learnings)
        buckets[level] = {
            "n": n,
            "confirmed": confirmed,
            "confirm_rate": round(confirmed / n, 3) if n else None,
        }

    rates = [buckets[level]["confirm_rate"] for level in _CONFIDENCE_ORDER if buckets[level]["confirm_rate"] is not None]
    monotonic = all(rates[i] <= rates[i + 1] for i in range(len(rates) - 1))

    low_rate, high_rate = buckets["low"]["confirm_rate"], buckets["high"]["confirm_rate"]
    low_high_delta = (high_rate - low_rate) if (low_rate is not None and high_rate is not None) else None
    weak_discrimination = low_high_delta is not None and low_high_delta < 0.20

    miscalibrated = (not monotonic) or weak_discrimination

    return {
        "sufficient_sample": True,
        "resolved_count": len(resolved),
        "min_required": _MIN_RESOLVED_HYPOTHESES,
        "buckets": buckets,
        "monotonic": monotonic,
        "low_high_delta": round(low_high_delta, 3) if low_high_delta is not None else None,
        "miscalibrated": miscalibrated,
    }


_RETRIEVAL_STALE_SURFACED_THRESHOLD = 10  # P58: local copy of compass's retrieval_stale_surfaced_threshold
_MINDMAP_CROSS_NS_GATE = 50  # E25e: min active-learning corpus size for a namespace to qualify as a bridge target


def _retrieval_stale_texts(active_learnings, surfaced_threshold=_RETRIEVAL_STALE_SURFACED_THRESHOLD):
    """Active, non-hypothesis learnings surfaced often (times_surfaced) but never reinforced past weight 1.

    Mirrors compass's own _get_retrieval_stale_candidates() (P58) — kept as a local copy since
    the dashboard reads namespace directories directly rather than shelling out to compass.py.
    """
    texts = set()
    for l in active_learnings:
        if l.get("learning_type") == "hypothesis":
            continue
        if (l.get("weight") or 1) > 1:
            continue
        if l.get("times_surfaced", 0) >= surfaced_threshold:
            texts.add(l.get("text", ""))
    return texts


def _application_counts(rows):
    """{learning_id: number of distinct sessions that applied it} from learning_applications.jsonl.

    A plain count: the row's quality_score belongs to the session, not the learning, so it is
    never shown per learning (docs/backlog/raw-impulse-learning-applications-design-note.md)."""
    sessions = {}
    for r in rows:
        lid, sid = r.get("learning_id"), r.get("session_id")
        if lid and sid:
            sessions.setdefault(lid, set()).add(sid)
    return {lid: len(sids) for lid, sids in sessions.items()}


def _goal_origin_text(learning, history_parsed):
    """Planned-goal text a learning came from, or None.

    `goal_origin` is a list of indexes into the Planned goals of the session that logged the
    learning, with no session reference, so the session is found by date: the history file whose
    Opened..Closed window holds `date`. A learning logged after close (dream pass, manual
    log-learning) is outside every window and yields None; never guess."""
    origin, date = learning.get("goal_origin"), str(learning.get("date") or "")
    if not origin or not date:
        return None
    try:
        idxs = [int(i) for i in origin]
    except (TypeError, ValueError):
        return None
    for h in history_parsed:
        if h.get("opened") and h.get("closed") and h["opened"] <= date <= h["closed"]:
            planned = h.get("planned") or []
            if idxs and all(0 <= i < len(planned) for i in idxs):
                return "; ".join(planned[i] for i in idxs)
            return None
    return None


def _normalize_confidence(value):
    """Bucket a raw numeric confidence (0.0-1.0) to compass's canonical high/medium/low
    label. Learnings normally carry confidence as one of these three strings — compass
    core's _CONFIDENCE_MULTIPLIER (learnings.py) and _compute_confidence_calibration only
    recognise them — but a handful of live entries instead have a raw float from some
    other write path. Bucketed rather than dropped so every consumer (mindmap
    tooltip) keeps working identically to an author-supplied string.
    Thresholds are this dashboard's own heuristic (compass core has no float scale to
    mirror here, unlike other local-mirror helpers in this file).
    """
    if isinstance(value, str) or value is None:
        return value
    try:
        v = float(value)
    except (TypeError, ValueError):
        return value
    if v >= 0.85:
        return "high"
    if v >= 0.6:
        return "medium"
    return "low"


def _backlog_bullet_texts(reality_md):
    """Texts of bullets under an H2 whose text contains "backlog" -- never stale, since
    they are pending work rather than claims. Mirrors compass/reality.py's
    _backlog_bullet_hashes (2026-10-02); ### subsections inherit."""
    texts, in_backlog = set(), False
    for line in reality_md.splitlines():
        s = line.strip()
        if s.startswith("#"):
            if len(s) - len(s.lstrip("#")) == 2:
                in_backlog = "backlog" in s.lstrip("#").strip().lower()
        elif in_backlog and (s.startswith("- ") or s.startswith("* ")):
            if s[2:].strip():
                texts.add(s[2:].strip())
    return texts


def _stale_bullet_count(reality_md, state, days=30):
    """Count non-backlog reality bullets not verified within `days` days (mirrors compass logic).

    compass's P66 (2026-07-28) changed reality_validation values from a bare ISO
    string to a {"verified_at", "confidence"} dict; existing namespaces still have
    bare-string entries live, so accept both shapes rather than assuming one.
    """
    validation = state.get("reality_validation", {})
    now = _now_utc()
    stale = 0
    backlog = _backlog_bullet_texts(reality_md)
    for text, _ in _iter_reality_bullets(reality_md):
        if text in backlog:
            continue
        h = hashlib.sha256(text.encode()).hexdigest()[:8]
        entry = validation.get(h)
        if not entry:
            stale += 1
        else:
            ts = entry.get("verified_at") if isinstance(entry, dict) else entry
            dt = _parse_iso(ts)
            # Whole days, matching core's _get_stale_bullets: its confidence decays on
            # (now - verified_at).days, so 30 days + some hours is still "day 30".
            if dt and (now - dt).days > days:
                stale += 1
    return stale


def _parse_section_bullets(reality_md, section_header):
    """(hash, text) bullets under one exact-match header, stopping at the next header of
    the same or higher level (subsections stay included). Mirrors compass/reality.py's
    _parse_section_bullets(); [] when the header is absent."""
    target = section_header.strip()
    target_level = len(target) - len(target.lstrip("#"))
    lines = reality_md.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip() == target), None)
    if start is None:
        return []
    bullets = []
    for line in lines[start + 1:]:
        s = line.strip()
        if s.startswith("#"):
            if len(s) - len(s.lstrip("#")) <= target_level:
                break
            continue
        if s.startswith("- ") or s.startswith("* "):
            text = s[2:].strip()
            if text:
                bullets.append((hashlib.sha256(text.encode()).hexdigest()[:8], text))
    return bullets


def _normalise_validation_entry(raw):
    """Full {verified_at, confidence, times_verified, first_verified_at} shape for a
    reality_validation value, accepting the pre-P66 bare-ISO-string form and dicts written
    before the compaction fields existed. Mirrors compass/reality.py."""
    if isinstance(raw, dict):
        verified_at = raw.get("verified_at")
        return {
            "verified_at": verified_at,
            "confidence": raw.get("confidence", 1.0),
            "times_verified": raw.get("times_verified", 1),
            "first_verified_at": raw.get("first_verified_at", verified_at),
        }
    return {"verified_at": raw, "confidence": 1.0, "times_verified": 1, "first_verified_at": raw}


def _verification_durability(reality_md, state):
    """How durable reality verification is across the bullets currently in reality.md
    (the same set _stale_bullet_count scans): `{verified, reverified, max_times,
    first_verified_at}`, where `reverified` counts bullets confirmed 2+ times and
    `first_verified_at` is the earliest first confirmation. None when nothing is verified.
    Validation entries for bullets no longer in reality.md are ignored."""
    validation = state.get("reality_validation", {})
    entries = []
    for text, _ in _iter_reality_bullets(reality_md):
        raw = validation.get(hashlib.sha256(text.encode()).hexdigest()[:8])
        if raw:
            entries.append(_normalise_validation_entry(raw))
    if not entries:
        return None
    firsts = [dt for dt in (_parse_iso(e["first_verified_at"]) for e in entries) if dt]
    return {
        "verified": len(entries),
        "reverified": sum(1 for e in entries if e["times_verified"] >= 2),
        "max_times": max(e["times_verified"] for e in entries),
        "first_verified_at": min(firsts).strftime("%Y-%m-%d") if firsts else None,
    }


def _goal_session(ts, entry):
    """One `goal_completions` entry in a single shape, whatever vintage wrote it: a legacy bare
    status list, a dict with `statuses` (strings, or `{goal, status}` dicts), or a dict without.

    ts, date, month   the key and its `YYYY-MM-DD` / `YYYY-MM` prefixes
    shape             "dict" | "list" | "other"; empty is `not entry`
    statuses, goals   parallel lists: the status string, and the goal text when the entry named it
    planned, types    `planned_actions` / `types` lists, [] when absent (list entries have neither)
    total, rate       goals counted and hit-rate % (int); 0, 0 for an unreadable entry
    stored_rate       the dict's own `hit_rate` as a float (core keeps fractions), else None"""
    ts = str(ts)
    shape = "dict" if isinstance(entry, dict) else "list" if isinstance(entry, list) else "other"
    raw = entry if shape == "list" else (entry.get("statuses") or []) if shape == "dict" else []
    statuses, goals = [], []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict):
            statuses.append(item.get("status"))
            goals.append(item.get("goal"))
        else:
            statuses.append(item)
            goals.append(None)
    planned = (entry.get("planned_actions") or []) if shape == "dict" else []
    types = (entry.get("types") or []) if shape == "dict" else []
    stored = entry.get("hit_rate") if shape == "dict" else None
    stored_rate = float(stored) if isinstance(stored, (int, float)) and not isinstance(stored, bool) else None
    if shape == "dict":
        total, rate = entry.get("total_goals", 0), int(stored_rate or 0)
    elif shape == "list" and statuses:
        total, rate = len(statuses), int(statuses.count("completed") / len(statuses) * 100)
    else:
        total, rate = 0, 0
    return {"ts": ts, "date": ts[:10], "month": ts[:7], "shape": shape, "empty": not entry,
            "statuses": statuses, "goals": goals, "planned": planned, "types": types,
            "total": total, "rate": rate, "stored_rate": stored_rate}


def _goal_sessions(state):
    """Every `goal_completions` entry as a `_goal_session` dict, oldest first. The one place
    that knows the entry shapes; the readers below never look at a raw entry."""
    return [_goal_session(ts, entry)
            for ts, entry in sorted((state.get("goal_completions") or {}).items())]


def _suggested_goal_count(state):
    """P-DC2 goal-count suggestion. Mirrors compass core's `_get_goal_completion_trend`
    (the trailing FIVE sessions by timestamp, fractional hit rates kept) feeding
    `_compute_suggested_goal_count` (average rounded to one decimal, then the 80/60
    thresholds). Parity-tested in tests/test_core_parity.py."""
    default = {"count": 4, "basis": "no history \u2014 using default"}
    recent = [x for x in _goal_sessions(state)[::-1][:5] if not x["empty"]]
    rates = [x["stored_rate"] if x["stored_rate"] is not None else float(x["rate"]) for x in recent]
    if not rates:
        return default
    avg = round(sum(rates) / len(rates), 1)
    if avg >= 80:
        return {"count": 5, "basis": f"\u226580% avg hit-rate ({avg:.1f}%) \u2014 capacity to spare"}
    if avg >= 60:
        return {"count": 4, "basis": f"60\u201379% avg hit-rate ({avg:.1f}%) \u2014 calibrated"}
    return {"count": 3, "basis": f"<60% avg hit-rate ({avg:.1f}%) \u2014 reduce scope"}


# ─────────────────────────────────────────────────────────────────────────────
# Data loading
# ─────────────────────────────────────────────────────────────────────────────

_BACKLOG_MATCH_ITEM_RE = re.compile(
    r"^\[(?P<section>[^,\]]*),\s*(?P<basis>[^,\]]*),\s*overlap\s+(?P<overlap>\d+),\s*(?P<hash>[^\]]*)\]\s*(?P<text>.*)$")


def _parse_backlog_match_item(item):
    """One `## Backlog match` candidate line, as core's history._backlog_match_lines()
    writes it: `[section, match_basis, overlap N, bullet_hash|no-hash] text`."""
    m = _BACKLOG_MATCH_ITEM_RE.match(item)
    if not m:
        return {"section": "?", "match_basis": "?", "overlap": 0, "bullet_hash": None, "text": item}
    h = m["hash"].strip()
    return {"section": m["section"].strip(), "match_basis": m["basis"].strip(),
            "overlap": int(m["overlap"]), "bullet_hash": None if h in ("", "no-hash") else h,
            "text": m["text"].strip()}


def _parse_history_file(path):
    """A session history file, as core's history.py writes it. Sections the parser does not
    model are kept verbatim in `other_sections` ({heading: text}) rather than dropped."""
    text = _read_file(path)
    if not text:
        return None

    result = {
        "filename": Path(path).name,
        "opened": "",
        "closed": "",
        "duration_minutes": None,
        "close_mode": "",
        "planned": [],
        "completed": [],
        "incomplete": [],
        "notes": "",
        "learnings_extracted": [],
        "backlog_match": None,
        "other_sections": {},
    }

    section = None
    match_part = None   # "candidates" | "excluded" inside ## Backlog match
    other = None        # heading of an unmodelled ## section
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("**Opened:**"):
            result["opened"] = s.replace("**Opened:**", "").strip()
        elif s.startswith("**Closed:**"):
            result["closed"] = s.replace("**Closed:**", "").strip()
        elif s.startswith("**Duration:**"):
            m = re.match(r"(\d+)\s*m\b", s.replace("**Duration:**", "").strip())
            result["duration_minutes"] = int(m.group(1)) if m else None
        elif s.startswith("**Close mode:**"):
            result["close_mode"] = s.replace("**Close mode:**", "").strip()
        elif s == "## Planned":
            section = "planned"
        elif s == "## Completed":
            section = "completed"
        elif s == "## Incomplete":
            section = "incomplete"
        elif s == "## Notes":
            section = "notes"
        elif s == "## Learnings extracted":
            section = "learnings_extracted"
        elif s == "## Backlog match":
            section, match_part = "backlog_match", None
            result["backlog_match"] = {"context": "", "candidates": [], "excluded": []}
        elif s.startswith("## "):
            section, other = "other", s[3:].strip()
            result["other_sections"].setdefault(other, "")
        elif section == "backlog_match":
            bm = result["backlog_match"]
            if s.startswith("**Context:**"):
                bm["context"] = s.replace("**Context:**", "").strip()
            elif s == "**Candidates:**":
                match_part = "candidates"
            elif s.startswith("**Excluded"):
                match_part = "excluded"
            elif s.startswith("- ") and match_part:
                item = s[2:].strip()
                if item and not item.lower().startswith("(none"):
                    bm[match_part].append(_parse_backlog_match_item(item))
        elif section == "other":
            if s:
                result["other_sections"][other] += s + "\n"
        elif (s.startswith("- ") or s.startswith("* ")) and section in (
            "planned", "completed", "incomplete", "learnings_extracted"
        ):
            item = s[2:].strip().lstrip("✓✗ ").strip()
            if item and not item.lower().startswith("(none"):
                result[section].append(item)
        elif section == "notes" and s:
            result["notes"] += s + " "

    return result


_MATCH_BASES = ("ratio", "identifier", "rare")


def _backlog_match_summary(history_parsed, reality_md, recent=5):
    """`## Backlog match` across every close: backlog bullets offered as done at close, and
    whether each is still in reality.md (by core's sha256(text)[:8] bullet hash) or gone
    since, i.e. acted on. `unknown` counts candidates with no hash, which can't be checked. None when no close recorded a match. `recent` holds the newest
    closes that offered candidates."""
    matched = [h for h in history_parsed if h.get("backlog_match")]
    if not matched:
        return None
    live = {hashlib.sha256(t.encode()).hexdigest()[:8] for t, _ in _iter_reality_bullets(reality_md)}
    by_basis = {b: 0 for b in _MATCH_BASES} | {"other": 0}
    offered = still_open = unknown = excluded = 0
    sessions = []
    for h in matched:
        bm = h["backlog_match"]
        excluded += len(bm["excluded"])
        cands = []
        for c in bm["candidates"]:
            offered += 1
            by_basis[c["match_basis"] if c["match_basis"] in _MATCH_BASES else "other"] += 1
            open_ = c["bullet_hash"] in live if c["bullet_hash"] else None
            still_open += bool(open_)
            unknown += open_ is None
            cands.append({**c, "still_open": open_})
        if cands:
            sessions.append({"date": h["filename"][:10], "context": bm["context"], "candidates": cands})
    return {
        "closes":          len(matched),
        "with_candidates": len(sessions),
        "offered":         offered,
        "still_open":      still_open,
        "unknown":         unknown,
        "excluded":        excluded,
        "by_basis":        by_basis,
        "recent":          sessions[::-1][:recent],
    }


# (label, state key[, legacy key]) for each cadence whose last run core timestamps.
_CADENCE_LAST_RUN = (
    ("dream",            "last_dream_at"),
    ("code_review",      "last_review_at"),
    ("research",         "last_research_at"),
    ("skill_opt",        "last_skill_opt_at", "last_skillopt_at"),
    ("claude_review",    "last_claude_review_at"),
)


def _cadence_last_run(state):
    """{cadence: {at, ago}} from core's last-run timestamps, so a cadence card can say
    'last run 18d ago' beside its session-counter verdict. `at` is None (ago "never")
    when the cadence has never run."""
    out = {}
    for name, key, *legacy in _CADENCE_LAST_RUN:
        at = state.get(key) or next((state.get(k) for k in legacy if state.get(k)), None)
        out[name] = {"at": at, "ago": _time_ago(_parse_iso(at)) if at else "never"}
    return out


def _text_or_empty(value):
    """A jsonl field the page will `.slice`/escape as text: str as-is, None as "", anything
    else stringified, so a malformed row can't throw in the renderer."""
    return value if isinstance(value, str) else "" if value is None else str(value)


def _cooldown_violation_summary(violations, session_count, recent=5):
    """Session-hygiene overrides: opens acknowledged inside the cooldown window
    (core's acknowledge-cooldown-violation). `rate` is per recorded session; None
    without sessions. None when there are no violations."""
    if not violations:
        return None
    return {
        "count":  len(violations),
        "rate":   round(len(violations) / session_count, 3) if session_count else None,
        "recent": [{"timestamp": v.get("timestamp") if isinstance(v.get("timestamp"), str) else None,
                    "reason": _text_or_empty(v.get("reason"))}
                   for v in reversed(violations[-recent:])],
    }


def _classify_session(session, hit_rate=None):
    """Classify a parsed history session as 'high', 'neutral', or 'poor'.

    hit_rate (0–100) from goal_completions is preferred; falls back to
    completed/planned ratio from the history file.
    """
    planned   = len(session.get("planned", []))
    completed = len(session.get("completed", []))
    if hit_rate is None:
        if planned == 0:
            return "neutral"
        hit_rate = completed / planned * 100
    if hit_rate >= 80:
        return "high"
    if hit_rate < 50:
        return "poor"
    return "neutral"


def _top_tags(learnings, n=5):
    counts = {}
    for l in learnings:
        for tag in l.get("tags", []):
            counts[tag] = counts.get(tag, 0) + 1
    return [t for t, _ in sorted(counts.items(), key=lambda x: -x[1])[:n]]


_REVIEW_GIT_TIMEOUT_S = 10


def _git(repo, *args, timeout):
    """Run one read-only git command in `repo`: (stdout, None) on success, else
    (None, reason). The reason names a timeout, an unrunnable git, or a non-zero exit with
    the first stderr line. `--no-optional-locks` keeps a probe from contending with the
    user's own git commands for the index lock."""
    repo = str(Path(repo).expanduser())
    try:
        p = subprocess.run(["git", "--no-optional-locks", "-C", repo, *args],
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"timeout after {timeout}s"
    except OSError as e:
        return None, f"git not runnable: {e.strerror or e}"
    if p.returncode != 0:
        first = (p.stderr.strip().splitlines() or [""])[0]
        return None, f"exit {p.returncode}: {first}".rstrip(": ")
    return p.stdout, None


def _review_complexity_signal(decisions, state, config):
    """Measure code-change complexity since the last review, independent of elapsed
    session count. Mirrors compass/_monolith.py's _get_review_complexity_signal() — same
    four proxies (lines changed, new files, new design docs, clustered complex/chaotic
    decisions), same score = max(ratio) with high = score >= 1.0. Degrades to a zero/False
    signal rather than raising when repo_path is unset, git is unavailable, or the window
    has no history. `errors` is dashboard-only, as in `_pulse_git`: {field: reason} for each
    git probe that failed, so a failed probe is told apart from a quiet window.
    """
    empty = {
        "lines_changed": 0, "new_files": 0, "new_design_docs": 0,
        "complex_decisions": 0, "score": 0.0, "high": False, "errors": {},
    }
    repo_path = state.get("repo_path")
    if not repo_path:
        return empty

    last_review_at = state.get("last_review_at")
    since_arg = f"--since={last_review_at}" if last_review_at else \
        f"--since={config.get('review_interval_days', 7)} days ago"

    errors = {}
    numstat, err = _git(repo_path, "log", since_arg, "--numstat", "--format=",
                        timeout=_REVIEW_GIT_TIMEOUT_S)
    if err:
        errors["lines_changed"] = err
    added, err = _git(repo_path, "log", since_arg, "--diff-filter=A", "--name-only", "--format=",
                      timeout=_REVIEW_GIT_TIMEOUT_S)
    if err:
        errors["new_files"] = err
    if errors:
        return {**empty, "errors": errors}

    lines_changed = 0
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        for n in parts[:2]:
            if n.isdigit():
                lines_changed += int(n)

    new_paths = [p for p in added.splitlines() if p.strip()]
    new_files = len(new_paths)
    new_design_docs = sum(1 for p in new_paths if p.startswith("docs/"))

    complex_decisions = 0
    for dec in decisions:
        if dec.get("complexity_domain") not in ("complex", "chaotic"):
            continue
        if last_review_at and dec.get("date", "") < last_review_at:
            continue
        complex_decisions += 1

    loc_threshold   = int(config.get("review_complexity_loc_threshold", 400))
    files_threshold = int(config.get("review_complexity_new_files_threshold", 3))
    score = max(
        lines_changed / loc_threshold if loc_threshold else 0.0,
        new_files / files_threshold if files_threshold else 0.0,
        1.0 if new_design_docs > 0 else 0.0,
        complex_decisions / 2.0,
    )

    return {
        "lines_changed":     lines_changed,
        "new_files":         new_files,
        "new_design_docs":   new_design_docs,
        "complex_decisions": complex_decisions,
        "score":             round(score, 2),
        "high":              score >= 1.0,
        "errors":            {},
    }


def _check_code_review_due(decisions, state, config):
    """Whether a periodic code quality review is due. Mirrors compass/_monolith.py's
    _check_review_due(): base gate is sessions_since_review >= review_interval_sessions
    AND days-since-last-review >= review_interval_days (or never reviewed), pulled forward
    ahead of the base gate when _review_complexity_signal(...)["high"] is true — but never
    before review_complexity_min_sessions (default 2) sessions have elapsed, so a single
    large commit moments after opening doesn't demand a review every session.
    """
    repo_path = state.get("repo_path", "")
    empty_signal = {
        "lines_changed": 0, "new_files": 0, "new_design_docs": 0,
        "complex_decisions": 0, "score": 0.0, "high": False, "errors": {},
    }
    if not repo_path:
        return False, {
            "due": False, "sessions_since_review": state.get("sessions_since_review", 0),
            "interval_sessions": config.get("review_interval_sessions", 5),
            "last_review_at": state.get("last_review_at"), "days_since_review": None,
            "interval_days": config.get("review_interval_days", 7),
            "pulled_forward_by_complexity": False, "complexity_signal": empty_signal,
        }

    complexity_signal = _review_complexity_signal(decisions, state, config)

    interval_sessions     = config.get("review_interval_sessions", 5)
    sessions_since_review = state.get("sessions_since_review", 0)
    last_review_at        = state.get("last_review_at")
    interval_days         = config.get("review_interval_days", 7)

    if not last_review_at:
        days_since = None
        days_gate  = True
    else:
        age        = _now_utc() - _parse_iso(last_review_at)
        days_since = age.days
        days_gate  = age >= timedelta(days=interval_days)

    base_due = sessions_since_review >= interval_sessions and days_gate

    min_sessions   = int(config.get("review_complexity_min_sessions", 2))
    pulled_forward = bool(
        complexity_signal.get("high")
        and not base_due
        and sessions_since_review >= min_sessions
    )
    due = base_due or pulled_forward

    return due, {
        "due":                          due,
        "sessions_since_review":        sessions_since_review,
        "interval_sessions":            interval_sessions,
        "last_review_at":               last_review_at,
        "days_since_review":            days_since,
        "interval_days":                interval_days,
        "pulled_forward_by_complexity": pulled_forward,
        "complexity_signal":            complexity_signal,
    }


def _complexity_clustering_signals(decisions):
    """P50: tag domains where ≥2 complex/chaotic decisions cluster.

    Mirrors compass/_monolith.py's _get_complexity_clustering_signals() exactly —
    same grouping-by-tag, same ≥2 threshold, same count-descending sort.
    """
    by_tag = {}
    for dec in decisions:
        if dec.get("complexity_domain") not in ("complex", "chaotic"):
            continue
        for tag in dec.get("tags", []):
            by_tag.setdefault(tag, []).append(dec)
    signals = []
    for tag, decs in by_tag.items():
        if len(decs) >= 2:
            signals.append({
                "tag":            tag,
                "count":          len(decs),
                "domains":        [d.get("complexity_domain") for d in decs],
                "decision_texts": [d.get("decision", "")[:80] for d in decs],
            })
    return sorted(signals, key=lambda s: -s["count"])


def _goal_outcomes_breakdown(history_parsed, state, reality_md, limit=20):
    """P49: per-goal reality-outcome links, newest first.

    state["goal_outcomes"] is {goal_hash: [bullet_hash, ...]} (compass/_monolith.py's
    cmd_link_goal_outcome), keyed by _goal_hash(goal_text) = sha256(text)[:8] — mirrored
    here rather than imported (dashboard reads namespace dirs directly, no shared module).
    Goal text isn't stored in state.json, only its hash, so it's recovered by re-hashing
    every "## Planned" bullet from history/*.md and matching against the stored keys.
    Bullet hashes are resolved to text via the *current* reality.md — a linked bullet that
    has since been edited or removed renders with a placeholder rather than stale text.
    """
    goal_outcomes = state.get("goal_outcomes", {})
    if not goal_outcomes:
        return []

    bullet_hash_to_text = {
        hashlib.sha256(text.encode()).hexdigest()[:8]: text
        for text, _ in _iter_reality_bullets(reality_md)
    }

    breakdown = []
    seen_hashes = set()
    for parsed in reversed(history_parsed):
        for goal_text in parsed.get("planned", []):
            gh = hashlib.sha256(goal_text.encode()).hexdigest()[:8]
            if gh not in goal_outcomes or gh in seen_hashes:
                continue
            seen_hashes.add(gh)
            breakdown.append({
                "goal_text": goal_text,
                "date":      parsed["filename"][:10],
                "linked_bullets": [
                    {"hash": h, "text": bullet_hash_to_text.get(h, "(bullet no longer in reality.md)")}
                    for h in goal_outcomes[gh]
                ],
            })
            if len(breakdown) >= limit:
                return breakdown
    return breakdown


def _goal_stats(state):
    sessions = _goal_sessions(state)[-5:]
    if not sessions:
        return None, []
    dots = [{"level": "high" if x["rate"] >= 80 else "mid" if x["rate"] >= 50 else "low",
             "rate": x["rate"]} for x in sessions]
    latest = sessions[-1]
    return (latest["rate"] if latest["total"] else None), dots


_GOAL_STATUSES = ("completed", "partial", "skipped", "blocked", "abandoned")


_WHY_DASH_RE = re.compile(r"\s[—–-]\s")
_WHY_LEAD_RE = re.compile(r"^[\s—–:-]+")


def _incomplete_why(goal, reason):
    """The part of an `## Incomplete` bullet worth showing under its goal: the *why*.

    The bullet usually restates the goal (often shortened), then explains after a dash. So:
    nothing when the bullet is empty or sits wholly inside the goal; the text after the first
    ` — `/` – `/` - ` when what precedes it is a prefix of the goal; the bullet whole when it is
    worded differently (or when no goal text was recorded). None means nothing to show."""
    reason = reason or ""
    if not reason:
        return None
    goal_l = (goal or "").lower()
    if goal and reason.lower() in goal_l:
        return None
    m = _WHY_DASH_RE.search(reason)
    cut = m.start() if m else -1
    head = (reason[:cut] if cut > 0 else reason).strip().lower()
    if goal and head and goal_l.startswith(head):
        return (_WHY_LEAD_RE.sub("", reason[cut:]) if cut > 0 else "") or None
    return reason


def _match_incomplete_reasons(missed, reasons):
    """Attach each history `## Incomplete` bullet to the goal it explains: first by a shared
    30-character prefix (the bullet usually restates the goal, then adds why), then, when the
    leftovers pair up one to one, in order. Returns new `{**item, reason, why}` dicts (`reason`
    the matched bullet or None, `why` from `_incomplete_why`); `missed` is left untouched."""
    pool = list(reasons)
    matched = [None] * len(missed)
    for i, item in enumerate(missed):
        key = (item["goal"] or "").lower()[:30]
        hit = next((r for r in pool if key and r.lower().startswith(key)), None)
        if hit is not None:
            matched[i] = hit
            pool.remove(hit)
    unmatched = [i for i, r in enumerate(matched) if r is None]
    if unmatched and len(unmatched) == len(pool):
        for i, r in zip(unmatched, pool):
            matched[i] = r
    return [{**item, "reason": r, "why": _incomplete_why(item["goal"], r)}
            for item, r in zip(missed, matched)]


def _goal_status_breakdown(state, history_by_opened=None, recent=10):
    """Per-status goal counts over every goal_completions entry, plus the `recent` latest goals
    that did not complete, newest first. Statuses are core-normalised strings; older entries
    hold {goal, status} dicts or are a bare status list. Unknown statuses count as `other`, so
    the counts sum to `total`. None when there are no completions.

    `history_by_opened` maps a history file's **Opened:** timestamp (the goal_completions key)
    to its parsed file. It supplies goal text when state has no planned_actions (status i is
    `## Planned` bullet i, used only when the counts agree) and each goal's reason from
    `## Incomplete`."""
    sessions = _goal_sessions(state)
    if not sessions:
        return None
    history_by_opened = history_by_opened or {}
    counts = dict.fromkeys(_GOAL_STATUSES + ("other",), 0)
    not_completed = []
    for sess in sessions:
        statuses = sess["statuses"]
        planned = sess["planned"]
        hist = history_by_opened.get(sess["ts"]) or {}
        if not planned and len(hist.get("planned") or []) == len(statuses):
            planned = hist["planned"]
        missed = []
        for i, status in enumerate(statuses):
            goal = sess["goals"][i]
            if goal is None and i < len(planned):
                goal = planned[i]
            key = status if status in _GOAL_STATUSES else "other"
            counts[key] += 1
            if key != "completed":
                missed.append({"date": sess["date"], "status": key, "goal": goal})
        not_completed += _match_incomplete_reasons(missed, hist.get("incomplete") or [])
    return {"counts": counts, "total": sum(counts.values()), "sessions": len(sessions),
            "not_completed": not_completed[::-1][:recent]}


_CODE_REVIEW_SEVERITIES = ("critical", "high", "medium", "low")
_SEV_ALT = "|".join(x.upper() for x in _CODE_REVIEW_SEVERITIES)
_CODE_REVIEW_TAG_RE = re.compile(rf"^\[({_SEV_ALT})\]\s*(.*)$", re.I)
_CODE_REVIEW_HEADING_SEV_RE = re.compile(rf"^\[({_SEV_ALT})\](?:\s|$)", re.I)
_MD_BULLET_RE = re.compile(r"^\s*[-*]\s+(.*?)\s*$")
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_REVIEW_TITLE_MAX = 200


def _review_title(text, bold):
    """A finding's title: the bold run when the bullet opened with `**`, else the text up to
    the first spaced dash (the location usually follows it), capped."""
    if bold:
        end = text.find("**")
        title = text[:end] if end >= 0 else text
    else:
        title = re.split(r"\s[—–]\s|\s--\s", text, maxsplit=1)[0]
    return title.strip()[:_REVIEW_TITLE_MAX]


def _parse_code_review(path):
    """One `code_reviews/<date>.md` as {date, counts, total, findings[{severity, title,
    category}]}. The format is a prompt convention, not a schema, and three shapes are live:
      - **[HIGH] title** — location       (tagged bullet, under a `####` category heading)
      - [HIGH] title — location           (tagged, not bold)
      ### [HIGH]  /  - title ...          (a severity heading, untagged bullets under it)
    Only those are read; prose and untagged bullets under any other heading are ignored, so
    format drift shows as `total` 0 rather than an exception."""
    counts = dict.fromkeys(_CODE_REVIEW_SEVERITIES, 0)
    findings, category, heading_sev = [], None, None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        heading = _MD_HEADING_RE.match(line)
        if heading:
            level, text = len(heading.group(1)), heading.group(2)
            sev = _CODE_REVIEW_HEADING_SEV_RE.match(text)
            heading_sev = sev.group(1).lower() if sev else None
            category = text if (level == 4 and not sev) else None if level <= 4 else category
            continue
        bullet = _MD_BULLET_RE.match(line)
        if not bullet:
            continue
        text = bullet.group(1)
        bold = text.startswith("**")
        body = text[2:] if bold else text
        tag = _CODE_REVIEW_TAG_RE.match(body)
        if tag:
            severity, rest = tag.group(1).lower(), tag.group(2)
        elif heading_sev and not line[:1].isspace():
            # Untagged bullets count only at top level: an indented sub-bullet elaborates the
            # finding above it.
            severity, rest = heading_sev, body
        else:
            continue
        counts[severity] += 1
        findings.append({"severity": severity, "title": _review_title(rest, bold), "category": category})
    return {"date": path.stem[:10], "counts": counts, "total": sum(counts.values()),
            "findings": findings}


def _read_code_reviews(directory, problems):
    """Every parsed review in `directory`, oldest first; [] when it is absent. An unreadable
    file is a `dataProblems` entry; a readable one with no tagged findings is kept (total 0)."""
    if not directory.is_dir():
        return []
    reviews = []
    for path in sorted(directory.glob("*.md")):
        try:
            reviews.append(_parse_code_review(path))
        except OSError as e:
            problems.append({"file": f"code_reviews/{path.name}", "issue": f"unreadable: {e}"})
    return reviews


def _code_review_summary(reviews):
    """NS `codeReviews`: severity counts per review (the last 12) for a code-health trend, and
    the latest review's findings (first 10) so a card can say what the last review found.
    None with no reviews."""
    if not reviews:
        return None
    latest = reviews[-1]
    return {
        "count":   len(reviews),
        "reviews": [{"date": r["date"], **r["counts"], "total": r["total"]} for r in reviews[-12:]],
        "latest":  {"date": latest["date"], "total": latest["total"],
                    "findings": latest["findings"][:10]},
    }


def _goal_by_month(state):
    monthly = {}
    for x in _goal_sessions(state):
        if x["empty"] or len(x["month"]) != 7 or x["month"][4] != '-':
            continue
        monthly.setdefault(x["month"], []).append(x["rate"])
    return {m: int(sum(rates) / len(rates)) for m, rates in monthly.items()}


def _load_watch_signals(my_learnings, config, state):
    """P54: tag-overlap-scored decisions/learnings from watched namespaces since last_close.
    `my_learnings` is this namespace's already-loaded learnings; only the *watched*
    namespaces' files are read here (that cross-namespace I/O is the point of the feature).
    Mirrors compass's cmd_watch_signals (scripts/compass/_monolith.py) — the dashboard reads
    namespace directories directly rather than shelling out to compass.py, so the scoring
    logic (weighted tag overlap, bootstrap fallback, top-3/top-5 caps) is duplicated here
    and must be kept in sync if compass's algorithm changes.
    """
    watches = config.get("watches", [])
    if not watches:
        return {"bootstrapped": False, "signals": [], "total_signals": 0, "empty": True}

    last_close = state.get("last_close") or ""

    active = [l for l in my_learnings if l.get("status") not in ("archived", "superseded")]
    top = sorted(active, key=lambda l: -l.get("weight", 1))[:15]
    tag_freq = {}
    for l in top:
        for t in l.get("tags", []):
            tag_freq[t] = tag_freq.get(t, 0) + l.get("weight", 1)

    bootstrapped = not tag_freq

    def _overlap(tags):
        if bootstrapped:
            return 1 if tags else 0
        return sum(tag_freq.get(t, 0) for t in tags)

    signals = []
    total = 0
    for watched_ns in watches:
        wd = LOOP_DIR / watched_ns
        if not wd.exists():
            continue

        new_decisions = [
            dec for dec in _read_jsonl(wd / "decisions.jsonl")
            if (dec.get("date") or "") > last_close
        ]
        scored_decisions = [
            {**dec, "overlap_score": ov}
            for dec in new_decisions
            if (ov := _overlap(dec.get("tags", []))) >= 1
        ]
        scored_decisions.sort(key=lambda x: -x["overlap_score"])
        scored_decisions = scored_decisions[:3]

        new_learnings = [
            l for l in _read_jsonl(wd / "learnings.jsonl")
            if (l.get("date") or "") > last_close and l.get("status") not in ("archived", "superseded")
        ]
        scored_learnings = [
            {**l, "overlap_score": ov}
            for l in new_learnings
            if (ov := _overlap(l.get("tags", []))) >= 1
        ]
        scored_learnings.sort(key=lambda x: -x["overlap_score"])
        scored_learnings = scored_learnings[:5]

        signals.append({
            "watched_namespace": watched_ns,
            "new_since":         last_close,
            "decisions":         scored_decisions,
            "learnings":         scored_learnings,
        })
        total += len(scored_decisions) + len(scored_learnings)

    return {
        "bootstrapped":   bootstrapped,
        "signals":        signals,
        "total_signals":  total,
        "empty":          total == 0,
    }


def _compute_exploration_ratio(state):
    """Replicate compass _compute_exploration_ratio logic (stdlib-only, can't import)."""
    recent  = _goal_sessions(state)[::-1][:5]
    typed   = [x["types"] for x in recent if x["types"]]
    if len(typed) < 2:
        return None
    explore = sum(t.count("explore") for t in typed)
    total   = sum(len(t) for t in typed)
    ratio   = round(explore / total * 100, 1) if total else 0.0
    return {
        "ratio":             ratio,
        "sessionsWithTypes": len(typed),
        "explore":           explore,
        "total":             total,
        "low":               ratio < 20.0 and len(typed) >= 3,
    }


# ── Maturity ladder ──────────────────────────────────────────────────────────
# Levels L1-L4, each a list of named checks over the assembled namespace dict
# (docs/backlog/maturity-ladder-scorecard-design-note.md). A check returns True to pass or a
# reason string to fail: no data is a fail with its own reason. A check is N/A only when its
# `applies` is false. Level = highest tier with every check up to it passing; completeness =
# passed / applicable over all tiers, so partial progress still shows.

_ZONE_SHIP_DATE = "2026-07-05"


def _round_half_up(x):
    return int(math.floor(x + 0.5))


def _ladder_zone(n):
    ls = [l for l in n.get("learnings") or [] if str(l.get("date") or "")[:10] >= _ZONE_SHIP_DATE]
    if not ls:
        return f"no learnings since {_ZONE_SHIP_DATE}"
    z = sum(1 for l in ls if l.get("zone"))
    return True if z * 2 >= len(ls) else f"{z} of {len(ls)} zoned"


def _ladder_tagged(n):
    ls = n.get("learnings") or []
    if not ls:
        return "no active learnings"
    untagged = sum(1 for l in ls if not l.get("tags"))
    return f"{untagged} of {len(ls)} untagged" if untagged else True


def _ladder_goal_types(n):
    last = (n.get("goal_type_by_session") or [])[-5:]
    if not last:
        return "no goal records"
    typed = sum(1 for s in last if s.get("typed"))
    return True if typed >= 3 else f"{typed} of the last {len(last)} session{'' if len(last) == 1 else 's'} typed"


def _ladder_outcome(n):
    rate = n.get("outcome_rate")
    if rate is None:
        return "no goal-outcome links yet"
    return True if rate >= 0.3 else f"outcome rate {_round_half_up(rate * 100)}%"


def _ladder_stale(n):
    stale = n.get("stale_bullet_count")
    if stale is None:
        return "stale bullets not computed"
    return True if stale == 0 else f"{stale} stale reality bullets"


def _ladder_reality_sections(n):
    if not (n.get("reality") or "").strip():
        return "reality.md is empty"
    warnings = n.get("reality_structure_warnings") or []
    return "; ".join(warnings) if warnings else True


def _ladder_sessions(n):
    count = n.get("session_count") or 0
    return True if count >= 3 else f"{count} of 3 sessions"


_LADDER_TIERS = {1: "Registered", 2: "Wired", 3: "Instrumented", 4: "Calibrated"}

# (tier, id, label, applies-or-None, test)
_LADDER = [
    (1, "intent", "intent.md written", None,
     lambda n: True if (n.get("intent") or "").strip() else "intent.md is empty"),
    (1, "reality", "reality.md written", None,
     lambda n: True if (n.get("reality") or "").strip() else "reality.md is empty"),
    (1, "closed", "At least 1 closed session", None,
     lambda n: True if (n.get("session_count") or 0) >= 1 else "no closed sessions"),
    (2, "repo_path", "repo_path set", None,
     lambda n: True if n.get("has_repo_path") else "no repo_path in state.json"),
    (2, "claude_md", "CLAUDE.md exists", None,
     lambda n: True if ((n.get("claude_review_status") or {}).get("claude_md_files") or {}).get("CLAUDE.md") is not None
     else "no CLAUDE.md"),
    (2, "code_context", "code_context.md written", None,
     lambda n: True if (n.get("code_context") or "").strip() else "no code_context.md"),
    (2, "reality_sections", "reality.md has the standard sections", None, _ladder_reality_sections),
    (2, "sessions", "At least 3 sessions", lambda n: n.get("namespace") != "global", _ladder_sessions),
    (3, "tagged", "Every active learning tagged", None, _ladder_tagged),
    (3, "zone", f"At least half of learnings since {_ZONE_SHIP_DATE} zoned", None, _ladder_zone),
    (3, "goal_typing", "Goal types in 3 of the last 5 sessions", None, _ladder_goal_types),
    (3, "decision", "At least 1 decision logged", None,
     lambda n: True if n.get("decisions") else "no decisions logged"),
    (4, "outcome", "Outcome rate at least 30%", None, _ladder_outcome),
    (4, "stale", "No stale reality bullets", None, _ladder_stale),
]


def _maturity_ladder(n):
    """NS `maturityLadder`: {level, passed, applicable, completeness, checks[{tier, id, label,
    status pass|fail|na, reason}], next[failing checks one tier above level], chipClass, title,
    tiers{tier: name}}.
    The card chip and the Scorecard both render this; neither recomputes it."""
    checks = []
    for tier, cid, label, applies, test in _LADDER:
        if applies and not applies(n):
            checks.append({"tier": tier, "id": cid, "label": label, "status": "na", "reason": ""})
            continue
        r = test(n)
        checks.append({"tier": tier, "id": cid, "label": label,
                       "status": "pass" if r is True else "fail", "reason": "" if r is True else str(r)})
    level = 0
    for tier in sorted({c["tier"] for c in checks}):
        if any(c["tier"] == tier and c["status"] == "fail" for c in checks):
            break
        level = tier
    applicable = sum(1 for c in checks if c["status"] != "na")
    passed = sum(1 for c in checks if c["status"] == "pass")
    nxt = [c for c in checks if c["tier"] == level + 1 and c["status"] == "fail"]
    title = f"Maturity ladder: {passed} of {applicable} checks pass"
    if nxt:
        title += f". Next step to L{level + 1}: {'; '.join(c['label'] for c in nxt)}"
    return {
        "level": level, "passed": passed, "applicable": applicable, "checks": checks, "next": nxt,
        "completeness": _round_half_up(passed / applicable * 100) if applicable else 0,
        "chipClass": "high" if level >= 3 else "mid" if level == 2 else "low",
        "title": title,
        "tiers": {str(t): name for t, name in _LADDER_TIERS.items()},  # string keys: the JSON round-trip
    }


def _goal_type_by_session(state):
    """Per-session E/X breakdown from goal_completions[*].types, chronological. Legacy bare
    status lists carry no goal counts or types, so they are left out."""
    result = []
    for x in _goal_sessions(state):
        if x["shape"] != "dict":
            continue
        types = x["types"]
        result.append({"date": x["date"],
                       "exploit": types.count("exploit") if types else x["total"],
                       "explore": types.count("explore") if types else 0,
                       "typed": bool(types)})
    return result


def _check_dream_due(state, config):
    """Whether an inter-loop dream consolidation pass is due (P12.1). Mirrors
    compass/dream.py's _check_dream_due(): OR gate of session cadence
    (`dream_interval_sessions`, default 5) and corpus growth since the last pass
    (`corpus_delta_threshold`, default 10). No absolute corpus-size gate upstream.
    """
    sessions_since_dream = state.get("sessions_since_dream", 0)
    corpus_delta = state.get("corpus_delta", 0) or 0
    interval = int(config.get("dream_interval_sessions", 5))
    delta_threshold = int(config.get("corpus_delta_threshold", 10))
    due = sessions_since_dream >= interval or corpus_delta >= delta_threshold
    return due, {"sessions_since_dream": sessions_since_dream, "corpus_delta": corpus_delta}


def _check_research_due(state, config, complexity_signal=None):
    """Whether a periodic external research cycle is due (P11). Base gate:
    sessions_since_research >= research_interval_sessions.

    Mirrors compass core's P68 (MemoHarness carryforward) complexity pull-forward:
    when complexity_signal (P50's complexity-clustering signals — tag domains where
    ≥2 complex/chaotic decisions cluster) is non-empty, research is pulled forward
    ahead of the base gate — but never before research_complexity_min_sessions
    (default 2) sessions have elapsed, same *_complexity_min_sessions floor
    convention _check_code_review_due already uses, so a single complex decision
    moments after opening doesn't demand research every session.
    """
    interval_sessions       = config.get("research_interval_sessions", 10)
    sessions_since_research = state.get("sessions_since_research", 0)
    base_due                = sessions_since_research >= interval_sessions

    min_sessions   = int(config.get("research_complexity_min_sessions", 2))
    pulled_forward = bool(
        complexity_signal
        and not base_due
        and sessions_since_research >= min_sessions
    )
    due = base_due or pulled_forward

    return due, {
        "due":                          due,
        "sessions_since_research":      sessions_since_research,
        "interval_sessions":            interval_sessions,
        "last_research_at":             state.get("last_research_at"),
        "pulled_forward_by_complexity": pulled_forward,
    }


def _claude_md_files(ns_dir, repo_path):
    """{repo-relative label: bytes} for the rules files the CLAUDE.md budget covers. Mirrors
    core's orient._claude_md_files: the root CLAUDE.md, every top-level `<dir>/CLAUDE.md`, and
    every `docs/claude/*.md`; hidden dirs and deeper nesting skipped; root first, the rest
    sorted. Base is `repo_path`, else ~/.claude/skills/<namespace> (mirrors core's
    _resolve_claude_md_path). Shared by the review-due gate and the Live strip pulse."""
    base = Path(repo_path).expanduser() if repo_path else Path.home() / ".claude" / "skills" / ns_dir.name
    candidates = []
    try:
        candidates += [d / "CLAUDE.md" for d in base.iterdir()
                       if d.is_dir() and not d.name.startswith(".")]
    except OSError:
        pass
    candidates += list((base / "docs" / "claude").glob("*.md"))
    files = {}
    for label, path in [("CLAUDE.md", base / "CLAUDE.md")] + sorted(
            (p.relative_to(base).as_posix(), p) for p in candidates):
        try:
            if path.is_file():
                files[label] = path.stat().st_size
        except OSError:
            continue
    return files


def _check_claude_review_due(files, state, config):
    """CLAUDE.md hygiene review status. Mirrors compass/orient.py's
    _check_claude_review_due() + _resolve_claude_md_path(): the CLAUDE.md is
    `repo_path/CLAUDE.md`, else ~/.claude/skills/<namespace>/CLAUDE.md only when repo_path
    is unset. `files` is the `{path: bytes}` map `_claude_md_files()` built in the read phase.
    The size budget applies per file, over every rules file in it; `claude_md_bytes` is the largest, `claude_md_files` each.
    Due on the session cadence (`claude_review_interval_sessions`, default 15), or pulled
    forward once the largest file exceeds `claude_md_size_budget_bytes` (default 20000) and at
    least `claude_review_size_min_sessions` (default 2) sessions have passed.
    Never due when no CLAUDE.md exists (the skill resets the counter and skips).
    """
    size = max(files.values()) if files else None
    sessions_since = state.get("sessions_since_claude_review", 0)
    cadence_due = sessions_since >= int(config.get("claude_review_interval_sessions", 15))
    budget = int(config.get("claude_md_size_budget_bytes", 20000))
    min_sessions = int(config.get("claude_review_size_min_sessions", 2))
    pulled_forward = bool(
        size is not None and size > budget and not cadence_due and sessions_since >= min_sessions
    )
    return {
        "due": size is not None and (cadence_due or pulled_forward),
        "pulled_forward_by_size": pulled_forward,
        "claude_md_bytes": size,
        "claude_md_files": files,
        "size_budget_bytes": budget,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Live strip: a baked `pulse` object per namespace
# ─────────────────────────────────────────────────────────────────────────────
# Mirrors compass/pulse.py's `cmd_pulse` field for field, under tests/test_pulse_parity.py.
# Cadences use pulse's cheap gates only (no git complexity pull-forward) by decision, so the
# strip says what the in-Claude pane says, not what the wider ORIENT brief would.

_PULSE_MAX_CHANGES = 20


def _pulse_session_ledger(reality_changes, state):
    """Mirrors compass/orient.py's _session_window() + _session_ledger(): reality_changes.jsonl
    rows from last_open to now while open, to last_close once closed."""
    start = state.get("last_open")
    if not start:
        return []
    end = None if state.get("open_session") else state.get("last_close")
    return [r for r in reality_changes
            if r.get("at", "") >= start and not (end and r.get("at", "") > end)]


def _pulse_section_parents(reality_md):
    """Header line -> the H2 it sits under (an H2 maps to itself)."""
    parents, current_h2 = {}, None
    for line in reality_md.splitlines():
        stripped = line.strip()
        if not stripped.startswith("#"):
            continue
        if len(stripped) - len(stripped.lstrip("#")) == 2:
            current_h2 = stripped
        parents.setdefault(stripped, current_h2 or stripped)
    return parents


def _pulse_classify(section, parents):
    """achieved | backlog | other: the P22 section rules applied to the bullet's H2."""
    h2 = parents.get(section.strip())
    text = (h2 or section).lstrip("#").strip().lower()
    if h2 is None and text in ("tactical", "strategic"):
        return "backlog"
    if any(k in text for k in _BACKLOG_HEADERS):
        return "backlog"
    if any(k in text for k in _NON_ACHIEVEMENT_HEADERS):
        return "other"
    if any(m in text for m in _COMPLETION_MARKERS):
        return "achieved"
    return "other"


def _pulse_cadences(state, config, reality_md, claude_md_size):
    """The seven cadences in pulse's order, each {name, sessions_since, interval_sessions, due}."""
    def base(sessions_key, interval_key, default):
        since = state.get(sessions_key, 0)
        interval = int(config.get(interval_key, default))
        return since or 0, interval, since >= interval

    out = []

    since, interval, due = base("sessions_since_review", "review_interval_sessions", 5)
    last_review = state.get("last_review_at")
    if last_review and _parse_iso(last_review):
        due = due and (_now_utc() - _parse_iso(last_review)
                       >= timedelta(days=config.get("review_interval_days", 7)))
    out.append(("review", since, interval, due))

    out.append(("research", *base("sessions_since_research", "research_interval_sessions", 10)))

    since, interval, due = base("sessions_since_dream", "dream_interval_sessions", 5)
    due = due or (state.get("corpus_delta", 0) or 0) >= int(config.get("corpus_delta_threshold", 10))
    out.append(("dream", since, interval, due))

    out.append(("skill_opt", *base("sessions_since_skill_opt", "skill_opt_interval_sessions", 10)))

    since, interval, due = base("sessions_since_claude_review", "claude_review_interval_sessions", 15)
    if (claude_md_size is not None and claude_md_size > int(config.get("claude_md_size_budget_bytes", 20000))
            and not due and since >= int(config.get("claude_review_size_min_sessions", 2))):
        due = True
    out.append(("claude_review", since, interval, due))

    return [{"name": n, "sessions_since": s, "interval_sessions": i, "due": bool(d)}
            for n, s, i, d in out]


_PULSE_GIT_TIMEOUT_S = 3


def _pulse_git(repo_path):
    """Unpushed commits and dirty files for the namespace's repo; None without one.
    `repo`/`ahead`/`dirty_files` mirror core's pulse exactly (a failed probe is None there
    too). `errors` is dashboard-only: {field: reason} for each probe that failed, so a
    timeout or a missing upstream is told apart from "nothing to report"."""
    if not repo_path:
        return None
    repo = str(Path(repo_path).expanduser())
    errors = {}

    def run(field, *args):
        out, err = _git(repo, *args, timeout=_PULSE_GIT_TIMEOUT_S)
        if err:
            errors[field] = err
        return out

    ahead = run("ahead", "rev-list", "--count", "@{u}..HEAD")
    status = run("dirty_files", "status", "--porcelain")
    return {"repo": repo,
            "ahead": int(ahead.strip()) if ahead and ahead.strip().isdigit() else None,
            "dirty_files": len(status.splitlines()) if status is not None else None,
            "errors": errors}


def _build_pulse(namespace, raw):
    """The Live strip's per-namespace snapshot: `compass.py pulse <ns>`'s fields, computed
    from `_read_namespace_files()` output, plus `generated_at` (the clock `elapsed_seconds` is
    measured on, so the page can keep ticking from it without trusting the viewer's clock).
    No disk reads; its only I/O is the `_pulse_git()` probe."""
    state = raw["state"]
    config = raw["config"]
    reality_md = raw["reality"]

    now = _now_utc()
    is_open = bool(state.get("open_session"))
    phase = ("closing" if state.get("close_phase_started_at") else "work") if is_open else "idle"
    opened = _parse_iso(state.get("last_open"))
    elapsed = max(0, int((now - opened).total_seconds())) if is_open and opened else None

    planned = state.get("planned_actions", []) if is_open else []
    progress = state.get("goal_progress", [])
    goals = [{"text": t, "done": bool(progress[i]) if i < len(progress) else False}
             for i, t in enumerate(planned)]

    parents = _pulse_section_parents(reality_md)
    changes = [{"op": r.get("op"), "text": r.get("text", ""), "section": r.get("section", ""),
                "kind": _pulse_classify(r.get("section", ""), parents), "at": r.get("at", "")}
               for r in _pulse_session_ledger(raw["reality_changes"], state)]
    changes.sort(key=lambda r: r["at"], reverse=True)

    minutes = [c["minutes"] for c in state.get("cycle_history", [])
               if isinstance(c.get("minutes"), (int, float))]
    history = state.get("quality_history") or []
    quality = None
    if history:
        weakest = history[-1].get("weakest_component")
        quality = {"score": history[-1].get("score"), "weakest_component": weakest,
                   "weakest_value": (history[-1].get("components") or {}).get(weakest)}

    claude_files = raw["claude_md_files"]
    claude_md_size = max(claude_files.values()) if claude_files else None

    return {
        "namespace": namespace,
        "phase": phase,
        "open_session": is_open,
        "last_open": state.get("last_open"),
        "last_close": state.get("last_close"),
        "close_phase_started_at": state.get("close_phase_started_at"),
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "elapsed_seconds": elapsed,
        "typical_minutes": statistics.median(minutes) if minutes else None,
        "goals": goals,
        "reality_changes": changes[:_PULSE_MAX_CHANGES],
        "reality_delta": {
            "appended":        sum(c["op"] == "append" for c in changes),
            "removed":         sum(c["op"] == "remove" for c in changes),
            "achieved_added":  sum(c["op"] == "append" and c["kind"] == "achieved" for c in changes),
            "backlog_removed": sum(c["op"] == "remove" and c["kind"] == "backlog" for c in changes),
        },
        "cadences": _pulse_cadences(state, config, reality_md, claude_md_size),
        "quality": quality,
        "git": _pulse_git(state.get("repo_path")),
    }


_SESSION_FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def _session_history_files(history_dir):
    """History files that are sessions: names start with a YYYY-MM-DD date. A stray file such as
    `reality-pre-condense-<date>.md` is not one, and its name would otherwise bake a non-date into
    `sessionDates` (every timeline x-position then turns NaN and the dots vanish)."""
    if not history_dir.exists():
        return []
    return [f for f in history_dir.glob("*.md") if _SESSION_FILE_RE.match(f.stem)]


def _read_namespace_files(ns_dir):
    """File-reading/parsing phase of load_namespace() — every disk read this
    namespace needs, with only the trivial per-record parsing that belongs with
    the read itself (confidence normalisation, abs_file resolution, retired-entry
    filtering). No derived/computed fields live here — those belong to
    `_assemble_namespace_dict()`, the dict-assembly phase. Split out 2026-09-25
    (Tactical backlog, code-review-2026-09-11) so the two concerns — I/O vs.
    derived-value computation — can be read, tested, and changed independently.
    """
    problems     = []   # {file, issue} per corrupt file — surfaced as `data_problems`
    state        = _read_json(ns_dir / "state.json", problems)
    intent       = _read_file(ns_dir / "intent.md")
    reality      = _read_file(ns_dir / "reality.md")
    learnings    = _read_jsonl(ns_dir / "learnings.jsonl", problems)
    for _l in learnings:
        if "confidence" in _l:
            _l["confidence"] = _normalize_confidence(_l["confidence"])
    decisions    = _read_jsonl(ns_dir / "decisions.jsonl", problems)
    learning_applications = _read_jsonl(ns_dir / "learning_applications.jsonl", problems)
    code_context = _read_file(ns_dir / "code_context.md")
    config       = _read_json(ns_dir / "config.json", problems)

    history_dir   = ns_dir / "history"
    # Every history file parsed once, oldest first; consumers slice or filter this
    # instead of re-reading the directory.
    session_files = _session_history_files(history_dir)
    history_parsed = []
    if history_dir.exists():
        for f in sorted(session_files):
            parsed = _parse_history_file(f)
            if parsed:
                history_parsed.append(parsed)
    history_files = list(reversed(history_parsed))[:5]

    session_count = len(session_files)
    session_dates = sorted(f.stem[:10] for f in session_files)

    # Intent drift timeline
    intent_history = _read_jsonl(ns_dir / "intent_history.jsonl", problems)

    # Deferral escalation counts (used in Priorities scoring)
    code_review_defer_count = len(_read_jsonl(ns_dir / "code_review_deferrals.jsonl", problems))
    research_defer_count    = len(_read_jsonl(ns_dir / "research_deferrals.jsonl", problems))

    code_reviews = _read_code_reviews(ns_dir / "code_reviews", problems)

    # External research signals
    external_signals = list(reversed(_read_jsonl(ns_dir / "external_signals.jsonl", problems)))

    # P51–P53: skill feedback (skillopt cadence/quality-history fields are read
    # straight off `state` in the assembly phase — no separate file for those)
    skill_feedback = _read_jsonl(ns_dir / "skill_feedback.jsonl", problems)

    # Session artefacts (P41) — resolve abs_file so JS can open/preview via file://
    artefacts = []
    for _a in _read_jsonl(ns_dir / "artefacts.jsonl", problems):
        _ac = dict(_a)
        _rel = _a.get("file", "")
        if _rel:
            _abs = ns_dir / _rel
            _ac["abs_file"] = str(_abs) if _abs.exists() else None
        else:
            _ac["abs_file"] = None
        artefacts.append(_ac)

    # Cross-namespace learning links — raw records only; the text-keyed lookup
    # dicts consumers actually want are built in the assembly phase.
    back_refs_raw = _read_jsonl(ns_dir / "back_references.jsonl", problems)
    conflicts_raw = _read_jsonl(ns_dir / "conflict_resolutions.jsonl", problems)

    # Live strip pulse inputs: the session ledger and CLAUDE.md sizes
    reality_changes = _read_jsonl(ns_dir / "reality_changes.jsonl", problems)
    cooldown_violations = _read_jsonl(ns_dir / "cooldown_violations.jsonl", problems)
    claude_md_files = _claude_md_files(ns_dir, state.get("repo_path"))

    return {
        "state":                   state,
        "intent":                  intent,
        "reality":                 reality,
        "learnings":               learnings,
        "learning_applications":   learning_applications,
        "decisions":               decisions,
        "code_context":            code_context,
        "config":                  config,
        "history_dir":             history_dir,
        "history_files":           history_files,
        "history_parsed":          history_parsed,
        "session_count":           session_count,
        "session_dates":           session_dates,
        "intent_history":          intent_history,
        "code_review_defer_count": code_review_defer_count,
        "research_defer_count":    research_defer_count,
        "code_reviews":            code_reviews,
        "external_signals":        external_signals,
        "skill_feedback":          skill_feedback,
        "artefacts":               artefacts,
        "back_refs_raw":           back_refs_raw,
        "conflicts_raw":           conflicts_raw,
        "reality_changes":         reality_changes,
        "claude_md_files":         claude_md_files,
        "cooldown_violations":     cooldown_violations,
        "data_problems":           problems,
    }


def _assemble_namespace_dict(ns_dir, raw):
    """Dict-assembly phase of load_namespace() — every derived/computed field,
    consuming the raw file contents `_read_namespace_files()` already loaded.
    Own-namespace disk reads happen only in the read phase; the one remaining I/O here is
    `_load_watch_signals()` reading *other* namespaces' files, and the git probes behind
    `_check_code_review_due()` / `_build_pulse()`.
    """
    state         = raw["state"]
    intent        = raw["intent"]
    reality       = raw["reality"]
    learnings     = raw["learnings"]
    decisions     = raw["decisions"]
    code_context  = raw["code_context"]
    config        = raw["config"]
    history_files = raw["history_files"]
    session_count = raw["session_count"]
    session_dates = raw["session_dates"]

    open_session = state.get("open_session", False)
    last_close   = _parse_iso(state.get("last_close"))
    last_open    = _parse_iso(state.get("last_open"))
    goal_rate, goal_dots = _goal_stats(state)
    goal_by_month = _goal_by_month(state)

    all_learnings    = sorted(learnings, key=lambda x: -x.get("weight", 1))
    active_learnings = [
        l for l in all_learnings
        if not l.get("superseded_by") and l.get("status") not in ("archived", "superseded")
    ]
    superseded_count = len(all_learnings) - len(active_learnings)

    retrieval_stale_texts = _retrieval_stale_texts(active_learnings)
    for l in active_learnings:
        l["retrievalStale"] = l.get("text", "") in retrieval_stale_texts
    retrieval_stale_count = len(retrieval_stale_texts)
    applied_counts = _application_counts(raw["learning_applications"])
    for l in active_learnings:
        l["appliedSessions"] = applied_counts.get(l.get("learning_id"), 0)
        l["fromGoal"] = _goal_origin_text(l, raw["history_parsed"])

    cycle_history      = state.get("cycle_history", [])
    last_cycle_minutes = state.get("last_cycle_minutes")

    dream_due, _dream_status  = _check_dream_due(state, config)
    sessions_since_dream      = _dream_status["sessions_since_dream"]
    reality_completeness_score = _reality_completeness(reality)
    suggested_goal_count      = _suggested_goal_count(state)

    # P50 — complexity clustering signals: tag domains where ≥2 complex/chaotic decisions
    # cluster. Mirrors compass/_monolith.py's _get_complexity_clustering_signals(), but reads
    # from the `decisions` list already loaded above rather than re-reading decisions.jsonl.
    # Computed early so P68's research pull-forward (below) can reuse it — same convention
    # compass core's own read() uses.
    complexity_clustering_signals = _complexity_clustering_signals(decisions)

    research_due, research_status = _check_research_due(state, config, complexity_clustering_signals)

    watches       = config.get("watches", [])
    watch_signals = _load_watch_signals(raw["learnings"], config, state)

    review_interval    = config.get("review_interval_sessions", 5)
    repo_path          = state.get("repo_path", "")
    code_review_due, code_review_status = _check_code_review_due(decisions, state, config)

    # CLAUDE.md hygiene review due chip — gated the same way the skill itself gates
    # Step 2b.3b: repo_path configured AND a CLAUDE.md actually exists there.
    claude_review_status = _check_claude_review_due(raw["claude_md_files"], state, config)
    claude_review_due    = claude_review_status["due"]

    # dream_defer_count — a scalar in state.json (set by compass/dream.py's cmd_defer_dream),
    # NOT a *_deferrals.jsonl file like code_review_defer_count/research_defer_count above.
    dream_defer_count = state.get("dream_defer_count", 0)

    intent_version     = state.get("intent_versions", 1)
    stale_bullet_count = _stale_bullet_count(reality, state)
    verification_durability = _verification_durability(reality, state)
    corpus_health      = _corpus_health(active_learnings, superseded_count)
    zone_distribution  = _zone_distribution(active_learnings)
    confidence_calibration = _compute_confidence_calibration(all_learnings)

    exploration_ratio    = _compute_exploration_ratio(state)
    last_reality_score   = state.get("last_reality_score")
    outcome_rate         = state.get("outcome_rate")
    goal_outcomes        = _goal_outcomes_breakdown(raw["history_parsed"], state, reality)
    goal_type_by_session = _goal_type_by_session(state)
    # Carry-forward trend + quality distribution: all history files (uncapped) — sorted chronologically
    carry_forward_trend = []
    quality_dist = {"high": 0, "neutral": 0, "poor": 0}
    # Build date-keyed lookup from goal_completions for hit_rate matching
    completions_by_date = {x["date"]: x["stored_rate"] for x in _goal_sessions(state)
                           if x["shape"] == "dict"}
    history_by_opened = {}
    for parsed in raw["history_parsed"]:
        date = parsed["filename"][:10]
        if parsed["opened"]:
            history_by_opened[parsed["opened"]] = parsed
        carry_forward_trend.append({
            "date":           date,
            "carryForward":   len(parsed["incomplete"]),
            "goalsCompleted": len(parsed["completed"]),
        })
        quality_dist[_classify_session(parsed, completions_by_date.get(date))] += 1

    # All sessions' incomplete items, deduped — used by _extract_blocking_edges()
    _seen_items: set = set()
    all_incomplete_items: list = []
    for _hf in history_files:
        for _item in _hf.get("incomplete", []):
            if _item not in _seen_items:
                _seen_items.add(_item)
                all_incomplete_items.append(_item)

    intent_history          = raw["intent_history"]
    code_review_defer_count = raw["code_review_defer_count"]
    research_defer_count    = raw["research_defer_count"]
    external_signals        = raw["external_signals"]

    # P51–P53: skill feedback + skillopt cadence + quality history + holdout state
    skill_feedback                  = raw["skill_feedback"]
    failure_dimension_distribution = _failure_dimension_distribution(skill_feedback)
    sessions_since_skill_opt = state.get("sessions_since_skill_opt", 0)
    skill_opt_interval       = int(config.get("skill_opt_interval_sessions", 10))
    skill_opt_due            = sessions_since_skill_opt >= skill_opt_interval

    # P61c: friction-count gate — mirrors compass/skillopt.py's
    # _check_skill_opt_friction_gate(). Advisory only; never suppresses skill_opt_due.
    _friction_threshold  = int(config.get("skill_opt_friction_threshold", 3))
    _friction_open_count = sum(1 for e in skill_feedback if e.get("status", "open") == "open")
    skill_opt_friction_gate = {
        "open_feedback_count": _friction_open_count,
        "threshold":           _friction_threshold,
        "sufficient_signal":   _friction_open_count >= _friction_threshold,
    }
    quality_history          = state.get("quality_history", [])
    holdout_session_ids      = state.get("holdout_session_ids", [])
    skillopt_rounds          = state.get("skillopt_rounds", [])
    skillopt_rwi             = state.get("skillopt_rounds_without_improvement", 0)
    holdout_score_map        = {e["session_id"]: e["score"] for e in quality_history}
    holdout_scores           = [holdout_score_map[s] for s in holdout_session_ids if s in holdout_score_map]
    holdout_mean             = round(sum(holdout_scores) / len(holdout_scores), 3) if holdout_scores else None


    artefacts          = raw["artefacts"]

    # Cross-namespace learning links — the raw records were already read in the
    # file-reading phase; only the text-keyed lookup dicts are built here.
    back_refs_raw = raw["back_refs_raw"]
    conflicts_raw = raw["conflicts_raw"]
    back_refs_by_text = {
        r["learning_text"]: {"sourceNamespace": r.get("source_namespace", ""), "recordedAt": r.get("recorded_at", "")}
        for r in back_refs_raw if r.get("learning_text")
    }
    conflicts_by_text = {}
    for r in conflicts_raw:
        txt = r.get("learning_text", "")
        if txt:
            conflicts_by_text.setdefault(txt, []).append({
                "decision":        r.get("decision", ""),
                "sourceNamespace": r.get("source_namespace", ""),
                "targetNamespace": r.get("target_namespace", ""),
            })

    intent_summary = ""
    for line in intent.split("\n"):
        line = line.strip()
        if line and not line.startswith("#"):
            intent_summary = line
            break

    ns = {
        "namespace":            ns_dir.name,
        "open_session":         open_session,
        "last_close":           last_close,
        "last_open":            last_open,
        "planned_actions":      state.get("planned_actions", []),
        "deferred":             state.get("deferred_opportunities", {}),
        "intent":               intent,
        "intent_summary":       intent_summary,
        "reality":              reality,
        "learnings":            active_learnings,
        "superseded_count":     superseded_count,
        "decisions":            decisions,
        "code_context":         code_context,
        "history":              history_files,
        "session_dates":        session_dates,
        "goal_rate":            goal_rate,
        "goal_dots":            goal_dots,
        "goal_by_month":        goal_by_month,
        "top_tags":             _top_tags(active_learnings),
        "session_count":        session_count,
        "cycle_history":        cycle_history,
        "last_cycle_minutes":   last_cycle_minutes,
        "sessions_since_dream":      sessions_since_dream,
        "dream_due":                 dream_due,
        "reality_completeness_score": reality_completeness_score,
        "suggested_goal_count":      suggested_goal_count,
        "research_due":              research_due,
        "research_status":           research_status,
        "code_review_due":           code_review_due,
        "code_review_status":        code_review_status,
        "watches":                   watches,
        "watch_signals":             watch_signals,
        "intent_version":            intent_version,
        "stale_bullet_count":        stale_bullet_count,
        "has_repo_path":             bool(repo_path),
        "reality_structure_warnings": _check_reality_structure(reality),
        "data_problems":             raw["data_problems"],
        "cadence_last_run":          _cadence_last_run(state),
        "cooldown_violation_summary": _cooldown_violation_summary(raw["cooldown_violations"],
                                                                  raw["session_count"]),
        "back_refs_by_text":         back_refs_by_text,
        "conflicts_by_text":         conflicts_by_text,
        "intent_history":            intent_history,
        "corpus_health":             corpus_health,
        "zone_distribution":         zone_distribution,
        "confidence_calibration":    confidence_calibration,
        "retrieval_stale_count":     retrieval_stale_count,
        "external_signals":          external_signals,
        "exploration_ratio":         exploration_ratio,
        "last_reality_score":        last_reality_score,
        "outcome_rate":              outcome_rate,
        "goal_outcomes":             goal_outcomes,
        "goal_type_by_session":      goal_type_by_session,
        "goal_status_breakdown":     _goal_status_breakdown(state, history_by_opened),
        "backlog_match_summary":     _backlog_match_summary(raw["history_parsed"], reality),
        "carry_forward_trend":       carry_forward_trend,
        "quality_dist":              quality_dist,
        "code_review_defer_count":    code_review_defer_count,
        "code_review_summary":        _code_review_summary(raw["code_reviews"]),
        "research_defer_count":       research_defer_count,
        "artefacts":                  artefacts,
        "all_incomplete_items":       all_incomplete_items,
        "skill_feedback":             skill_feedback,
        "failure_dimension_distribution": failure_dimension_distribution,
        "sessions_since_skill_opt":   sessions_since_skill_opt,
        "skill_opt_due":              skill_opt_due,
        "quality_history":            quality_history,
        "skillopt_holdout_frozen":    bool(holdout_session_ids),
        "skillopt_holdout_mean":      holdout_mean,
        "skillopt_rounds_completed":  len(skillopt_rounds),
        "skillopt_rwi":               skillopt_rwi,
        "skill_opt_friction_gate":    skill_opt_friction_gate,
        "claude_review_due":          claude_review_due,
        "claude_review_status":       claude_review_status,
        "verification_durability":    verification_durability,
        "dream_defer_count":          dream_defer_count,
        "complexity_clustering_signals": complexity_clustering_signals,
        "pulse":                      _build_pulse(ns_dir.name, raw),
    }
    ns["maturity_ladder"] = _maturity_ladder(ns)
    return ns


def load_namespace(ns_dir):
    raw = _read_namespace_files(ns_dir)
    return _assemble_namespace_dict(ns_dir, raw)


def discover_namespaces(filter_ns=None):
    if not LOOP_DIR.exists():
        return []

    dirs = []
    for d in sorted(LOOP_DIR.iterdir()):
        if not d.is_dir() or d.name.startswith("_") or d.name.startswith("."):
            continue
        if not (d / "state.json").exists():
            continue
        if filter_ns and d.name != filter_ns:
            continue
        dirs.append(d)

    # Namespaces load concurrently: each spends most of its time waiting on git probes
    # (`_pulse_git`, code-review churn) and file reads, and load_namespace() shares no state.
    with ThreadPoolExecutor(max_workers=min(8, len(dirs) or 1)) as pool:
        result = list(pool.map(load_namespace, dirs))

    def sort_key(n):
        if n["open_session"]:
            return (0, 0)
        lc = n["last_close"]
        return (1, -(lc.timestamp() if lc else 0))

    result.sort(key=sort_key)
    return result


# ─────────────────────────────────────────────────────────────────────────────
# HTML card generation (Python side — static markup)
# ─────────────────────────────────────────────────────────────────────────────

def _card_html(n, i):
    status_cls   = "open" if n["open_session"] else "closed"
    status_label = "OPEN" if n["open_session"] else "CLOSED"
    time_label   = _time_ago(n["last_open"] if n["open_session"] else n["last_close"])

    summary = n["intent_summary"][:90]
    if len(n["intent_summary"]) > 90:
        summary += "…"

    tags_html = "".join(
        f'<span class="tag">{_e(t)}</span>' for t in n["top_tags"][:3]
    )

    rate_html = ""
    if n["goal_rate"] is not None:
        rc = "high" if n["goal_rate"] >= 80 else "mid" if n["goal_rate"] >= 50 else "low"
        rate_html = f'<span class="rate-pill {rc}">{n["goal_rate"]}%</span>'

    deferred_html = ""
    dc = len(n["deferred"])
    if dc > 0:
        escalated = sum(1 for v in n["deferred"].values() if v.get("defer_count", 0) >= 2)
        if escalated:
            deferred_html = f'<span class="deferred-chip escalated">⚠ {dc} deferred</span>'
        else:
            deferred_html = f'<span class="deferred-chip">{dc} deferred</span>'

    dream_html     = '<span class="dream-chip">🌙 dream due</span>' if n["dream_due"] else ""
    if n["research_due"]:
        if n.get("research_status", {}).get("pulled_forward_by_complexity"):
            research_html = ('<span class="cadence-chip research" title="Pulled forward by '
                              'complex/chaotic decision clustering, not session cadence">🔬 research due ⚡</span>')
        else:
            research_html = '<span class="cadence-chip research">🔬 research due</span>'
    else:
        research_html = ""
    if n["code_review_due"]:
        if n.get("code_review_status", {}).get("pulled_forward_by_complexity"):
            review_html = ('<span class="cadence-chip review" title="Pulled forward by '
                            'code-change complexity, not session cadence">🔍 review due ⚡</span>')
        else:
            review_html = '<span class="cadence-chip review">🔍 review due</span>'
    else:
        review_html = ""
    if not n.get("claude_review_due"):
        claude_review_html = ""
    elif n.get("claude_review_status", {}).get("pulled_forward_by_size"):
        crs = n["claude_review_status"]
        claude_review_html = (
            '<span class="cadence-chip claude" title="Pulled forward by CLAUDE.md size '
            f'({(crs.get("claude_md_bytes") or 0) // 1000}KB, over the '
            f'{crs.get("size_budget_bytes", 20000) // 1000}KB budget), not session cadence">'
            '📋 CLAUDE.md review due ⚡</span>')
    else:
        claude_review_html = '<span class="cadence-chip claude">📋 CLAUDE.md review due</span>'

    dream_defer_html = ""
    ddc = n.get("dream_defer_count", 0)
    if ddc > 0:
        ddc_cls = "escalated" if ddc >= 2 else ""
        dream_defer_html = f'<span class="cadence-chip dreamdefer {ddc_cls}">🌙 dream deferred {ddc}x</span>'

    completeness_html = ""
    rcs = n["reality_completeness_score"]
    if rcs is not None:
        rc_cls = "high" if rcs >= 60 else "mid" if rcs >= 30 else "low"
        lrs = n.get("last_reality_score")
        delta_html = ""
        if lrs is not None:
            delta = rcs - lrs
            if abs(delta) >= 1:
                delta_sign = "+" if delta > 0 else ""
                delta_col  = "green" if delta > 0 else "red"
                delta_html = f' <span style="font-size:.7rem;color:var(--{delta_col})">{delta_sign}{delta:.0f}</span>'
        completeness_html = f'<span class="rate-pill {rc_cls}" title="Reality completeness">{rcs:.0f}% done{delta_html}</span>'

    lad = n.get("maturity_ladder")
    ladder_html = (f'<span class="rate-pill ladder-chip {lad["chipClass"]}" title="{_e(lad["title"])}">'
                   f'L{lad["level"]} · {lad["completeness"]}%</span>') if lad else ""

    outcome_html = ""
    orate = n.get("outcome_rate")
    if orate is not None:
        oc_cls = "high" if orate >= 0.5 else "mid" if orate >= 0.3 else "low"
        outcome_html = (f'<span class="rate-pill {oc_cls}" '
                         f'title="Outcome rate — completed goals linked to reality changes">'
                         f'{orate * 100:.0f}% linked</span>')

    # E14 — Exploration ratio badge
    explore_html = ""
    er = n.get("exploration_ratio")
    if er and er.get("ratio") is not None:
        er_style = "color:var(--amber)" if er.get("low") else "color:var(--muted)"
        explore_html = (f'<span class="cadence-chip" style="{er_style}" '
                        f'title="{er.get("sessionsWithTypes", 0)} typed sessions">'
                        f'{er["ratio"]:.0f}% explore</span>')

    # Corrupt loop files would otherwise render as "no data"; name them on the card.
    data_html = ""
    dp = n.get("data_problems") or []
    if dp:
        title = "; ".join(f'{d["file"]}: {d["issue"]}' for d in dp)
        data_html = (f'<span class="cadence-chip" style="color:var(--red)" title="{_e(title)}">'
                     f'⚠ {len(dp)} corrupt file{"s" if len(dp) != 1 else ""}</span>')

    watching_html = ""
    if n.get("watches"):
        ws = n["watch_signals"]
        title = f'watching: {", ".join(n["watches"])}'
        if ws["total_signals"] > 0:
            watching_html = f'<span class="cadence-chip watching" title="{_e(title)}">📡 {ws["total_signals"]} watch signal{"s" if ws["total_signals"] != 1 else ""}</span>'
        else:
            watching_html = f'<span class="cadence-chip watching" style="color:var(--muted)" title="{_e(title)}">👁 watching</span>'

    return f"""
    <div class="card" id="card-{i}" data-idx="{i}" onclick="selectCard({i})">
      <div class="card-top">
        <span class="ns-name">{_e(n["namespace"])}</span>
        <span class="badge {status_cls}">{status_label}</span>
      </div>
      <div class="card-time">{_e(time_label)}</div>
      <div class="card-intent">{_e(summary)}</div>
      <div class="card-stats">
        {ladder_html}
        <span>{n["session_count"]} sessions</span>
        <span>{len(n["learnings"])} learnings</span>
        {data_html}
        {rate_html}
        {completeness_html}
        {outcome_html}
        {deferred_html}
        {dream_html}
        {research_html}
        {review_html}
        {claude_review_html}
        {dream_defer_html}
        {explore_html}
        {watching_html}
      </div>
      <div class="card-tags">{tags_html}</div>
    </div>"""


# ─────────────────────────────────────────────────────────────────────────────
# Cross-namespace blocking edge extraction (E24a)
# ─────────────────────────────────────────────────────────────────────────────

_BLOCKED_RE = re.compile(r'\[(?::\s*)?blocked:\s*(.+?)\]', re.IGNORECASE)


def _extract_blocking_edges(namespaces):
    """Return cross-namespace blocking edges parsed from carry-forward incomplete items.

    Each edge: {source, target, reason, carryForward, pcodes, tags}
    source  — namespace whose carry-forward item is blocked
    target  — namespace named as the blocker in the [blocked: ...] annotation
    """
    # Build name lookup sorted longest-first to avoid "compass" matching inside
    # "compass-dashboard" when both are present.
    ns_by_len = sorted(
        ((n["namespace"].lower(), n["namespace"]) for n in namespaces),
        key=lambda t: -len(t[0]),
    )

    edges = []
    for ns in namespaces:
        for item in ns.get("all_incomplete_items", []):
            m = _BLOCKED_RE.search(item)
            if not m:
                continue
            reason = m.group(1).strip()
            reason_lower = reason.lower()

            blocker = None
            for name_lower, name_orig in ns_by_len:
                if name_lower == ns["namespace"].lower():
                    continue
                if name_lower in reason_lower:
                    blocker = name_orig
                    break

            if not blocker:
                continue

            pcodes = list(dict.fromkeys(re.findall(r'\bP\d+\b', item)))
            edges.append({
                "source":       ns["namespace"],
                "target":       blocker,
                "reason":       reason,
                "carryForward": item,
                "pcodes":       pcodes,
                "tags":         [p.lower() for p in pcodes],
            })

    return edges


def _js_blocking_edges(namespaces):
    raw = json.dumps(_extract_blocking_edges(namespaces), ensure_ascii=False, default=str)
    return raw.replace("</script>", r"<\/script>").replace("<!--", r"<\!--")


# ─────────────────────────────────────────────────────────────────────────────
# Mind map data layer (E25a)
# ─────────────────────────────────────────────────────────────────────────────

def _mindmap_data(n: dict) -> dict:
    """Return a D3-ready nested hierarchy for namespace n (E25a data layer)."""
    ns_name = n["namespace"]

    # ── Learnings branch: clustered by primary tag ────────────────────────────
    tag_clusters: dict[str, list] = {}
    for i, l in enumerate(n["learnings"]):
        tag = (l.get("tags") or ["untagged"])[0]
        tag_clusters.setdefault(tag, []).append(
            {
                "id":    f"l-{i}",
                "label": l["text"][:60] + ("…" if len(l["text"]) > 60 else ""),
                "type":  "leaf",
                "meta":  {
                    "weight":        l.get("weight", 1),
                    "learning_type": l.get("learning_type", "fact"),
                    "confidence":    l.get("confidence"),
                    "date":          l.get("date", ""),
                    "full_text":     l["text"],
                },
            }
        )
    learning_children = [
        {
            "id":       f"cluster-{tag}",
            "label":    f"{tag} ({len(leaves)})",
            "type":     "cluster",
            "tag":      tag,
            "children": leaves,
        }
        for tag, leaves in sorted(tag_clusters.items(), key=lambda kv: -len(kv[1]))
    ]
    learnings_branch = {
        "id":       "learnings",
        "label":    f"Learnings ({len(n['learnings'])})",
        "type":     "branch",
        "children": learning_children,
    }

    # ── Decisions branch: flat, newest first ─────────────────────────────────
    decision_leaves = [
        {
            "id":    f"d-{i}",
            "label": (d.get("decision") or "")[:60] + ("…" if len(d.get("decision") or "") > 60 else ""),
            "type":  "leaf",
            "meta":  {
                "rationale":    d.get("rationale", ""),
                "alternatives": d.get("alternatives", ""),
                "date":         d.get("date", ""),
                "full_text":    d.get("decision", ""),
            },
        }
        for i, d in enumerate(n["decisions"])
    ]
    decisions_branch = {
        "id":       "decisions",
        "label":    f"Decisions ({len(n['decisions'])})",
        "type":     "branch",
        "children": decision_leaves,
    }

    # ── Goals branch: last 5 sessions → completed items as leaves ────────────
    session_nodes = []
    for hi, h in enumerate(n["history"][:5]):
        date_label = (h.get("opened") or h.get("filename", ""))[:10]
        completed  = h.get("completed") or []
        session_nodes.append(
            {
                "id":    f"s-{hi}",
                "label": date_label or f"session-{hi+1}",
                "type":  "session",
                "children": [
                    {
                        "id":    f"s-{hi}-g-{gi}",
                        "label": g[:60] + ("…" if len(g) > 60 else ""),
                        "type":  "leaf",
                        "meta":  {"full_text": g},
                    }
                    for gi, g in enumerate(completed)
                ],
            }
        )
    goals_branch = {
        "id":       "goals",
        "label":    "Goals (recent)",
        "type":     "branch",
        "children": session_nodes,
    }

    # ── Reality branch: top-level ## sections ────────────────────────────────
    reality_sections: list[dict] = []
    current_title = None
    current_bullets: list = []
    for line in (n.get("reality") or "").splitlines():
        if line.startswith("## "):
            if current_title is not None:
                reality_sections.append(
                    {"title": current_title, "bullets": current_bullets}
                )
            current_title   = line[3:].strip()
            current_bullets = []
        elif current_title and line.strip().startswith(("- ", "* ")):
            current_bullets.append(line.strip()[2:].strip())
    if current_title is not None:
        reality_sections.append({"title": current_title, "bullets": current_bullets})

    reality_leaves = [
        {
            "id":    f"r-{i}",
            "label": sec["title"][:50] + ("…" if len(sec["title"]) > 50 else ""),
            "type":  "leaf",
            "meta":  {"bullet_count": len(sec["bullets"]), "bullets": sec["bullets"]},
        }
        for i, sec in enumerate(reality_sections)
    ]
    reality_branch = {
        "id":       "reality",
        "label":    "Reality",
        "type":     "branch",
        "children": reality_leaves,
    }

    # ── Artefacts branch: flat list ───────────────────────────────────────────
    artefact_leaves = [
        {
            "id":    f"a-{i}",
            "label": a.get("title", "")[:60] + ("…" if len(a.get("title", "")) > 60 else ""),
            "type":  "leaf",
            "meta":  {
                "artefact_type": a.get("type", ""),
                "created_at":    a.get("created_at", ""),
                "description":   a.get("description", ""),
                "tags":          a.get("tags", []),
            },
        }
        for i, a in enumerate(n["artefacts"])
    ]
    artefacts_branch = {
        "id":       "artefacts",
        "label":    f"Artefacts ({len(n['artefacts'])})",
        "type":     "branch",
        "children": artefact_leaves,
    }

    return {
        "id":       "root",
        "label":    ns_name,
        "type":     "root",
        "children": [
            learnings_branch,
            decisions_branch,
            goals_branch,
            reality_branch,
            artefacts_branch,
        ],
    }


def _add_mindmap_bridges(data: list) -> None:
    """E25e: annotate each namespace's mind-map tag clusters with cross-namespace
    'bridge' info — other namespaces (above the corpus gate) that also have active
    learnings tagged with the same tag. Mutates `data` (the JS-serialisation list
    built in `_js_data()`, each entry already carrying its own `mindmap` tree) in place.
    Must run after each entry's `mindmap` key is populated — `_mindmap_data(n)` builds
    a fresh tree per call rather than caching it on the namespace dict itself.

    Bridge targets are gated at _MINDMAP_CROSS_NS_GATE active learnings: a namespace
    needs enough corpus for its tag clusters to be a meaningful comparison point, not
    a single stray learning matching by coincidence.
    """
    qualifying = [n for n in data if len(n["learnings"]) >= _MINDMAP_CROSS_NS_GATE]
    if not qualifying:
        return

    # tag -> {namespace: count}, built only from qualifying namespaces
    tag_owners: dict[str, dict[str, int]] = {}
    for n in qualifying:
        counts: dict[str, int] = {}
        for l in n["learnings"]:
            for tag in (l.get("tags") or ["untagged"])[:1]:  # primary tag only, matches cluster grouping
                counts[tag] = counts.get(tag, 0) + 1
        for tag, count in counts.items():
            tag_owners.setdefault(tag, {})[n["namespace"]] = count

    for n in data:
        learning_clusters = n["mindmap"]["children"][0]["children"]
        for cluster in learning_clusters:
            tag = cluster.get("tag")
            if not tag:
                continue
            others = {
                ns: count for ns, count in tag_owners.get(tag, {}).items()
                if ns != n["namespace"]
            }
            if others:
                cluster["bridge_namespaces"] = sorted(
                    ({"namespace": ns, "count": c} for ns, c in others.items()),
                    key=lambda b: -b["count"],
                )


# ─────────────────────────────────────────────────────────────────────────────
# JS data serialisation
# ─────────────────────────────────────────────────────────────────────────────

_MISSING = object()

# Pure snake_case -> camelCase renames in _js_data()'s per-namespace dict — a plain
# key rename with no reshape/transform, optionally with a default for a newer,
# not-always-populated field. Extracted 2026-09-25 (Tactical backlog,
# code-review-2026-09-11) to collapse the ~85% of _js_data() fields that were
# pure boilerplate rename lines into one data-driven table. The remaining
# fields stay hand-written in _js_data() itself: `deferred` is a
# genuine reshape (a comprehension), `lastClose`/`lastOpen`/`intentSummary`
# apply a transform (_time_ago()/slicing), `mindmap` is a function call, and
# `researchStatus`/`codeReviewStatus` have a *dynamic* default that reads
# another field of `n` at call time — none of those fit a static table.
#
# Each entry is (camelCaseKey, snakeCaseKey, default). `default` is the
# `_MISSING` sentinel for an established field load_namespace() always sets —
# bracket access (`n[key]`), so a KeyError here surfaces a real shape-drift bug
# loudly rather than masking it. Any other value is the fallback for a newer/
# optional field (`n.get(key, default)`), matching CLAUDE.md's convention that
# new _js_data() fields must use `.get()`, never bracket-indexing.
_JS_DATA_RENAME_FIELDS = [
    ("namespace",                 "namespace",                 _MISSING),
    ("open",                      "open_session",               _MISSING),
    ("intent",                    "intent",                     _MISSING),
    ("reality",                   "reality",                    _MISSING),
    ("learnings",                 "learnings",                  _MISSING),
    ("decisions",                 "decisions",                  _MISSING),
    ("codeContext",                "code_context",              _MISSING),
    ("history",                   "history",                    _MISSING),
    ("sessionDates",               "session_dates",             _MISSING),
    ("goalRate",                  "goal_rate",                  _MISSING),
    ("goalDots",                  "goal_dots",                  _MISSING),
    ("topTags",                   "top_tags",                   _MISSING),
    ("goalByMonth",                "goal_by_month",              _MISSING),
    ("sessionCount",               "session_count",             _MISSING),
    ("plannedActions",             "planned_actions",           _MISSING),
    ("supersededCount",            "superseded_count",          _MISSING),
    ("cycleHistory",               "cycle_history",             _MISSING),
    ("lastCycleMinutes",           "last_cycle_minutes",        _MISSING),
    ("sessionsSinceDream",         "sessions_since_dream",      _MISSING),
    ("dreamDue",                   "dream_due",                 _MISSING),
    ("realityCompletenessScore",   "reality_completeness_score", _MISSING),
    ("suggestedGoalCount",         "suggested_goal_count",      _MISSING),
    ("researchDue",                "research_due",              _MISSING),
    ("codeReviewDue",              "code_review_due",           _MISSING),
    ("watches",                    "watches",                   []),
    ("watchSignals",               "watch_signals",              {"bootstrapped": False, "signals": [], "total_signals": 0, "empty": True}),
    ("intentVersion",              "intent_version",            _MISSING),
    ("staleBulletCount",           "stale_bullet_count",        _MISSING),
    ("hasRepoPath",                "has_repo_path",             False),
    ("realityStructureWarnings",   "reality_structure_warnings", []),
    ("dataProblems",               "data_problems",             []),
    ("cadenceLastRun",             "cadence_last_run",          {}),
    ("cooldownViolationSummary",   "cooldown_violation_summary", None),
    ("backRefsByText",             "back_refs_by_text",         _MISSING),
    ("conflictsByText",            "conflicts_by_text",         _MISSING),
    ("intentHistory",              "intent_history",            _MISSING),
    ("corpusHealth",               "corpus_health",             _MISSING),
    ("zoneDistribution",           "zone_distribution",          {"golden": 0, "warning": 0, "preference": 0, "unclassified": 0}),
    ("confidenceCalibration",      "confidence_calibration",     {"sufficient_sample": False, "resolved_count": 0, "min_required": 8, "buckets": {}, "miscalibrated": None}),
    ("retrievalStaleCount",        "retrieval_stale_count",     _MISSING),
    ("externalSignals",            "external_signals",          _MISSING),
    ("explorationRatio",           "exploration_ratio",         _MISSING),
    ("lastRealityScore",           "last_reality_score",        _MISSING),
    ("outcomeRate",                "outcome_rate",               None),
    ("goalOutcomes",               "goal_outcomes",              []),
    ("goalTypeBySession",          "goal_type_by_session",      _MISSING),
    ("goalStatusBreakdown",        "goal_status_breakdown",     None),
    ("backlogMatchSummary",        "backlog_match_summary",     None),
    ("carryForwardTrend",          "carry_forward_trend",       _MISSING),
    ("qualityDist",                "quality_dist",              _MISSING),
    ("codeReviewDeferCount",       "code_review_defer_count",   _MISSING),
    ("codeReviews",                "code_review_summary",       None),
    ("researchDeferCount",         "research_defer_count",      _MISSING),
    ("artefacts",                  "artefacts",                 _MISSING),
    ("skillFeedback",              "skill_feedback",            _MISSING),
    ("failureDimensionDistribution", "failure_dimension_distribution", {
        "counts": {"cadence-timing": 0, "api-schema-gap": 0, "step-sequencing": 0,
                   "cross-namespace-scope": 0, "unclassified": 0},
        "total": 0, "dominant": None,
    }),
    ("sessionsSinceSkillOpt",      "sessions_since_skill_opt",  _MISSING),
    ("skillOptDue",                "skill_opt_due",             _MISSING),
    ("qualityHistory",             "quality_history",           _MISSING),
    ("skilloptHoldoutFrozen",      "skillopt_holdout_frozen",   _MISSING),
    ("skilloptHoldoutMean",        "skillopt_holdout_mean",     _MISSING),
    ("skilloptRoundsCompleted",    "skillopt_rounds_completed", _MISSING),
    ("skilloptRwi",                "skillopt_rwi",              _MISSING),
    ("skillOptFrictionGate",       "skill_opt_friction_gate",    None),
    ("claudeReviewDue",            "claude_review_due",          False),
    ("claudeReviewStatus",         "claude_review_status",       {
        "due": False, "pulled_forward_by_size": False,
        "claude_md_bytes": None, "size_budget_bytes": 20000,
    }),
    ("dreamDeferCount",            "dream_defer_count",          0),
    ("verificationDurability",     "verification_durability",    None),
    ("complexityClusteringSignals", "complexity_clustering_signals", []),
    ("pulse",                      "pulse",                      None),
    ("maturityLadder",             "maturity_ladder",            None),
]


def _apply_camel_case_renames(n, mapping):
    """Apply _JS_DATA_RENAME_FIELDS-style (camelKey, snakeKey, default) tuples
    against a load_namespace() dict. A mutable (dict/list) default is deep-copied
    per call so namespaces missing the same optional field never share one
    dict/list instance — matching the original inline code, where each dict/list
    default literal was re-evaluated fresh on every loop iteration.
    """
    out = {}
    for camel_key, snake_key, default in mapping:
        if default is _MISSING:
            out[camel_key] = n[snake_key]
        elif isinstance(default, (dict, list)):
            out[camel_key] = n.get(snake_key, copy.deepcopy(default))
        else:
            out[camel_key] = n.get(snake_key, default)
    return out


def _js_data(namespaces):
    data = []
    for n in namespaces:
        entry = _apply_camel_case_renames(n, _JS_DATA_RENAME_FIELDS)
        entry.update({
            "lastClose":      _time_ago(n["last_close"]),
            "lastOpen":       _time_ago(n["last_open"]),
            "intentSummary":  n["intent_summary"][:150],
            "deferred":       [
                {"key": k, "escalated": v.get("defer_count", 0) >= 2, **v}
                for k, v in n["deferred"].items()
            ],
            "researchStatus":          n.get("research_status", {
                "due": n["research_due"], "pulled_forward_by_complexity": False,
            }),
            "codeReviewStatus":        n.get("code_review_status", {
                "due": n["code_review_due"], "pulled_forward_by_complexity": False,
                "complexity_signal": {"lines_changed": 0, "new_files": 0,
                                      "new_design_docs": 0, "complex_decisions": 0,
                                      "score": 0.0, "high": False},
            }),
            "mindmap":                 _mindmap_data(n),
        })
        data.append(entry)
    _add_mindmap_bridges(data)  # E25e: cross-namespace tag-cluster bridges — needs the
                                # already-built mindmap trees, so this runs here, not in generate()
    raw = json.dumps(data, ensure_ascii=False, default=str)
    # Prevent </script> from breaking the embedding
    return raw.replace("</script>", r"<\/script>").replace("<!--", r"<\!--")


# ─────────────────────────────────────────────────────────────────────────────
# HTML assembly
# ─────────────────────────────────────────────────────────────────────────────

_SECTION_LOADS_FILE = "section_loads.jsonl"  # loop root, written by core's `prompt --section`
_SECTION_LOADS_SHOWN = 15


def _read_section_loads(loop_dir=None):
    """Global prompt-section fire rates from `<loop>/section_loads.jsonl` as {total, firstAt,
    lastAt, distinct, sections[<=15: {file, section, count, lastAt}]}, most-loaded first;
    None when the file is absent or holds no usable rows. Not per namespace, so it is baked
    as its own `SECTION_LOADS` constant. Only `prompt --section` loads are logged: inline
    sub-skill steps never appear, so a section missing here is unmeasured, not unused."""
    path = (loop_dir or LOOP_DIR) / _SECTION_LOADS_FILE
    if not path.is_file():
        return None
    rows = [r for r in _read_jsonl(path) if r.get("file") and r.get("section") and r.get("at")]
    if not rows:
        return None
    counts, last = {}, {}
    for r in rows:
        key = (str(r["file"]), str(r["section"]))
        counts[key] = counts.get(key, 0) + 1
        last[key] = max(last.get(key, ""), str(r["at"]))
    ranked = sorted(counts, key=lambda k: (-counts[k], k))
    stamps = [str(r["at"]) for r in rows]
    return {
        "total":    len(rows),
        "firstAt":  min(stamps)[:10],
        "lastAt":   max(stamps)[:10],
        "distinct": len(counts),
        "sections": [{"file": f, "section": sec, "count": counts[(f, sec)],
                      "lastAt": last[(f, sec)][:10]} for f, sec in ranked[:_SECTION_LOADS_SHOWN]],
    }


def generate(namespaces, watch_seconds=None, rev_file=None, section_loads=None):
    now         = _now_utc().strftime("%d %b %Y %H:%M UTC")
    n_open      = sum(1 for n in namespaces if n["open_session"])
    n_learnings = sum(len(n["learnings"]) for n in namespaces)
    n_sessions  = sum(n["session_count"] for n in namespaces)

    cards = "".join(_card_html(n, i) for i, n in enumerate(namespaces))

    html = (Path(__file__).parent / "template.html").read_text(encoding="utf-8")
    # Only a --watch page polls the sidecar, so the rev and its file name are baked only then.
    values = {
        "GENERATED_AT":   now,
        "N_NS":           str(len(namespaces)),
        "N_OPEN":         str(n_open),
        "N_LEARNINGS":    str(n_learnings),
        "N_SESSIONS":     str(n_sessions),
        "CARDS":          cards,
        "NS_DATA":        _js_data(namespaces),
        "BLOCKING_EDGES": _js_blocking_edges(namespaces),
        "SECTION_LOADS":  json.dumps(section_loads),
        "WATCH_SECONDS":  json.dumps(watch_seconds),
        "PAGE_REV":       json.dumps(_content_rev(namespaces, section_loads) if rev_file else None),
        "REV_FILE":       json.dumps(rev_file),
    }
    # One pass: text a substitution inserts is never rescanned, so a learning or review title that
    # quotes a marker (e.g. "[[PAGE_REV]]") reaches the page verbatim instead of being expanded.
    html = re.sub(r"\[\[([A-Z_]+)\]\]", lambda m: values.get(m.group(1), m.group(0)), html)

    return html


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

# Keys that change with the clock alone, not with the data. `_time_ago` labels and the Live
# strip's tick origin would make every --watch pass look "changed", so the rev ignores them.
_REV_VOLATILE_KEYS = ("lastClose", "lastOpen")
_REV_VOLATILE_PULSE_KEYS = ("elapsed_seconds", "generated_at")
# `cadenceLastRun[name].ago` is a `_time_ago` label; `.at` is data and stays in the rev.
_REV_VOLATILE_CADENCE_KEYS = ("ago",)


def _content_rev(namespaces, section_loads=None):
    """Short hash of what the page shows, ignoring clock-only fields. Two --watch passes with
    the same rev would render the same page, so the second write and reload are skipped."""
    data = json.loads(_js_data(namespaces))
    for entry in data:
        for key in _REV_VOLATILE_KEYS:
            entry.pop(key, None)
        pulse = entry.get("pulse")
        if isinstance(pulse, dict):
            for key in _REV_VOLATILE_PULSE_KEYS:
                pulse.pop(key, None)
        cadences = entry.get("cadenceLastRun")
        if isinstance(cadences, dict):
            for cadence in cadences.values():
                if isinstance(cadence, dict):
                    for key in _REV_VOLATILE_CADENCE_KEYS:
                        cadence.pop(key, None)
    blob = json.dumps([data, json.loads(_js_blocking_edges(namespaces)), section_loads],
                      sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


def _rev_path(out_path):
    """Sidecar the page polls: `<page>.rev.js`, a one-line `window.__DASH_REV = "<rev>";`.
    A script tag can load it from file://, where fetch() is blocked."""
    out_path = Path(out_path)
    return out_path.with_name(out_path.name + ".rev.js")


def _write_atomic(path, text):
    """Write `text` to `path` via a temp file in the same directory and `os.replace`, so a
    browser reloading the page mid-write sees the old file or the new one, never half of it."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _generate_once(filter_ns, out_path, watch_seconds, prev_rev=None):
    """One discover -> generate -> atomic write pass: the summary dict, or an error dict.

    Under --watch (`watch_seconds` set) the pass hashes the content first: when it equals
    `prev_rev` the page and sidecar are left untouched (`written` is False). Otherwise the page
    is written, then the sidecar, so a polling page never sees a rev it cannot yet load."""
    namespaces = discover_namespaces(filter_ns=filter_ns)
    if not namespaces:
        msg = (f"Namespace '{filter_ns}' not found" if filter_ns
               else "No compass namespaces found in ~/.claude/loop/")
        return {"ok": False, "error": msg}
    section_loads = _read_section_loads()
    rev = _content_rev(namespaces, section_loads) if watch_seconds else None
    written = not (rev is not None and rev == prev_rev)
    if written:
        rev_file = _rev_path(out_path).name if watch_seconds else None
        _write_atomic(out_path, generate(namespaces, watch_seconds=watch_seconds, rev_file=rev_file,
                                         section_loads=section_loads))
        if rev is not None:
            _write_atomic(_rev_path(out_path), f'window.__DASH_REV = {json.dumps(rev)};\n')
    return {
        "ok":        True,
        "path":      str(out_path),
        "namespaces": len(namespaces),
        "learnings": sum(len(n["learnings"]) for n in namespaces),
        "sessions":  sum(n["session_count"] for n in namespaces),
        "rev":       rev,
        "written":   written,
    }


def _watch(filter_ns, out_path, seconds, last_rev=None):
    """Regenerate every `seconds` until interrupted, rewriting only when the content hash
    changed. A failed pass leaves the last good file in place and is reported on stderr; the
    page polls the sidecar and reloads when its rev differs (Live strip step 4)."""
    try:
        while True:
            time.sleep(seconds)
            try:
                result = _generate_once(filter_ns, out_path, seconds, last_rev)
            except Exception as e:  # keep watching: the next pass may succeed
                result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            if result["ok"]:
                last_rev = result.get("rev", last_rev)
            else:
                print(json.dumps(result), file=sys.stderr, flush=True)
    except KeyboardInterrupt:
        pass


def main():
    parser = argparse.ArgumentParser(description="Generate compass HTML dashboard")
    parser.add_argument("--namespace", "-n", help="Focus on a single namespace")
    parser.add_argument("--output",    "-o", default=str(OUTPUT_PATH), help="Output HTML path")
    parser.add_argument("--no-open",   action="store_true", help="Don't open in browser")
    parser.add_argument("--watch",     nargs="?", type=int, const=30, metavar="SECONDS",
                        help="Regenerate every SECONDS (default 30) until Ctrl-C; the page reloads to match")
    args = parser.parse_args()
    if args.watch is not None and args.watch < 1:
        parser.error("--watch SECONDS must be at least 1")

    out_path = Path(args.output)
    result = _generate_once(args.namespace, out_path, args.watch)
    if not result["ok"]:
        print(json.dumps(result))
        sys.exit(1)

    if not args.no_open:
        if sys.platform == "darwin":
            subprocess.run(["open", str(out_path)], check=False)
        else:
            subprocess.run(["xdg-open", str(out_path)], check=False)

    if args.watch:
        result["watch_seconds"] = args.watch
    print(json.dumps(result), flush=True)
    if args.watch:
        _watch(args.namespace, out_path, args.watch, result.get("rev"))


if __name__ == "__main__":
    main()
