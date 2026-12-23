#!/usr/bin/env python3
"""Sanity-check a schedule update before it is auto-merged.

Compares a proposed index.html against the current one (usually main's)
and exits non-zero if anything looks off. It is deliberately strict:
a failure doesn't lose data, it just leaves the PR open for a human.

Usage:
  python scripts/validate_schedule.py BASE_HTML NEW_HTML [--today YYYY-MM-DD]

Checks:
  - Only the SCHEDULE block changed; the rest of index.html is identical.
  - The block is a season end date plus one well-formed entry per line,
    with the expected keys and types (date, season, optional note, and
    either both host and guest or neither if they aren't announced yet).
  - Dates are real, unique, sorted, Saturdays, and within a sane window.
  - Names are non-empty, reasonably short, and contain no characters
    that could break out of the inline <script> (<, >, backtick, etc.).
  - All entries belong to one season, and it is the same season as
    before or exactly one higher (a season rollover).
  - No drastic changes: the block isn't emptied, current-season entries
    with a host aren't dropped, episodes that already aired aren't
    rewritten, and the number of added/changed entries stays small.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

START_MARKER = "// --- SCHEDULE:START (auto-updated by scripts/update_schedule.py) ---"
END_MARKER = "// --- SCHEDULE:END ---"

ALLOWED_KEYS = {"date", "season", "host", "guest", "double", "note"}
REQUIRED_KEYS = {"date", "season"}

# The whole block, exactly as update_schedule.render_block emits it.
BLOCK_RE = re.compile(
    r'\n  const SEASON_END = (?:null|"([^"\n]*)");'
    r"\n  const SCHEDULE = \[\n(.*)  \];\n  ",
    re.DOTALL,
)

# One rendered entry per line, exactly as update_schedule.render_entry emits.
LINE_RE = re.compile(r"^\s*(\{.*\}),\s*$")
KEY_RE = re.compile(r'(?<=[{,])\s*([a-z]+)\s*:')
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# Characters that have no business in a host/guest name and could break
# out of the JS string or the surrounding <script> element.
FORBIDDEN_CHARS = set("<>`\\{}") | {chr(c) for c in range(0x20)}

MAX_NAME_LEN = 120
MAX_NOTE_LEN = 120
MAX_ADDED = 25           # a full season is ~21 episodes
MAX_CHANGED = 5          # TVMaze corrections are usually one or two at a time
AIRED_GRACE_DAYS = 7     # episodes older than this are considered settled
PAST_WINDOW_DAYS = 400   # oldest acceptable date
FUTURE_WINDOW_DAYS = 400 # furthest-out acceptable date


class ValidationError(Exception):
    pass


def split_html(html: str, label: str) -> tuple[str, str, str]:
    """Return (before, block_body, after) around the schedule markers."""
    if html.count(START_MARKER) != 1 or html.count(END_MARKER) != 1:
        raise ValidationError(f"{label}: expected exactly one START and END marker")
    start = html.index(START_MARKER) + len(START_MARKER)
    end = html.index(END_MARKER)
    if end < start:
        raise ValidationError(f"{label}: END marker precedes START marker")
    return html[:start], html[start:end], html[end:]


def parse_block(body: str, label: str) -> tuple[list[dict], str | None]:
    """Return (entries, season end date)."""
    block = BLOCK_RE.fullmatch(body)
    if not block:
        raise ValidationError(f"{label}: SCHEDULE block isn't in the expected format")
    entries = []
    for n, raw in enumerate(block.group(2).splitlines(), 1):
        if not raw.strip():
            continue
        m = LINE_RE.match(raw)
        if not m:
            raise ValidationError(f"{label}: unparseable schedule line {n}: {raw.strip()!r}")
        obj_text = KEY_RE.sub(lambda k: f'"{k.group(1)}":', m.group(1))
        try:
            obj = json.loads(obj_text)
        except json.JSONDecodeError as e:
            raise ValidationError(f"{label}: invalid entry on line {n}: {raw.strip()!r} ({e})")
        if not isinstance(obj, dict):
            raise ValidationError(f"{label}: entry on line {n} is not an object")
        entries.append(obj)
    return entries, block.group(1)


def check_date(date: object, tag: str, today: dt.date) -> tuple[dt.date | None, list[str]]:
    if not isinstance(date, str) or not DATE_RE.match(date):
        return None, [f"{tag}: bad date {date!r}"]
    try:
        d = dt.date.fromisoformat(date)
    except ValueError:
        return None, [f"{tag}: not a real date"]
    errs = []
    if d < today - dt.timedelta(days=PAST_WINDOW_DAYS):
        errs.append(f"{tag}: more than {PAST_WINDOW_DAYS} days in the past")
    if d > today + dt.timedelta(days=FUTURE_WINDOW_DAYS):
        errs.append(f"{tag}: more than {FUTURE_WINDOW_DAYS} days in the future")
    return d, errs


def check_entry(e: dict, today: dt.date) -> list[str]:
    errs: list[str] = []
    tag = e.get("date", "?")
    keys = set(e)
    if missing := REQUIRED_KEYS - keys:
        errs.append(f"{tag}: missing {sorted(missing)}")
    if extra := keys - ALLOWED_KEYS:
        errs.append(f"{tag}: unexpected keys {sorted(extra)}")

    d, date_errs = check_date(e.get("date"), tag, today)
    errs.extend(date_errs)
    if d and d.weekday() != 5:
        errs.append(f"{tag}: not a Saturday")

    season = e.get("season")
    if not isinstance(season, int) or isinstance(season, bool) or not 1 <= season <= 200:
        errs.append(f"{tag}: bad season {season!r}")

    if ("host" in e) != ("guest" in e):
        errs.append(f"{tag}: has only one of host and guest")
    for field in ("host", "guest"):
        if field not in e:
            continue
        v = e[field]
        if not isinstance(v, str) or not v.strip():
            errs.append(f"{tag}: empty {field}")
            continue
        if v != v.strip():
            errs.append(f"{tag}: {field} has leading/trailing whitespace")
        if len(v) > MAX_NAME_LEN:
            errs.append(f"{tag}: {field} longer than {MAX_NAME_LEN} chars")
        if bad := FORBIDDEN_CHARS & set(v):
            errs.append(f"{tag}: {field} contains forbidden characters {sorted(bad)!r}")
        if v.strip().upper() == "TBA":
            errs.append(f"{tag}: {field} is TBA")

    if "double" in e and e["double"] is not True:
        errs.append(f"{tag}: double must be true when present")
    if "double" in e and "host" not in e:
        errs.append(f"{tag}: double without a host")
    host, guest = e.get("host"), e.get("guest")
    if isinstance(host, str) and isinstance(guest, str):
        same = host.lower() == guest.lower()
        if same != bool(e.get("double")):
            errs.append(f"{tag}: double flag inconsistent with host/guest")

    if "note" in e:
        note = e["note"]
        if not isinstance(note, str) or not note.strip() or len(note) > MAX_NOTE_LEN:
            errs.append(f"{tag}: bad note {note!r}")
        elif FORBIDDEN_CHARS & set(note):
            errs.append(f"{tag}: note contains forbidden characters")
    return errs


def validate(base_html: str, new_html: str, today: dt.date) -> list[str]:
    base_before, base_body, base_after = split_html(base_html, "base")
    new_before, new_body, new_after = split_html(new_html, "new")

    errs: list[str] = []
    if base_before != new_before or base_after != new_after:
        errs.append("index.html changed outside the SCHEDULE block")

    old, _ = parse_block(base_body, "base")
    new, season_end = parse_block(new_body, "new")

    if not new:
        return errs + ["new schedule is empty"]

    for e in new:
        errs.extend(check_entry(e, today))
    if season_end is not None:
        errs.extend(check_date(season_end, "season end", today)[1])
    if errs:
        return errs

    dates = [e["date"] for e in new]
    if len(set(dates)) != len(dates):
        errs.append("duplicate dates in schedule")
    if dates != sorted(dates):
        errs.append("schedule is not sorted by date")
    if season_end is not None and season_end < min(dates):
        errs.append("season ends before its first episode")

    seasons = {e["season"] for e in new}
    if len(seasons) != 1:
        errs.append(f"schedule mixes seasons {sorted(seasons)}")
        return errs
    new_season = seasons.pop()
    old_season = max((e.get("season", 0) for e in old), default=None)

    old_by_date = {e["date"]: e for e in old}
    new_by_date = {e["date"]: e for e in new}
    added = [d for d in new_by_date if d not in old_by_date]
    # A date with no host yet is only planned, so it may move or go away.
    removed = [d for d in old_by_date if d not in new_by_date and "host" in old_by_date[d]]
    changed = [
        d for d in new_by_date
        if d in old_by_date and old_by_date[d] != new_by_date[d]
    ]
    announced = [d for d in changed if "host" not in old_by_date[d] and "host" in new_by_date[d]]
    lost_host = [d for d in changed if "host" in old_by_date[d] and "host" not in new_by_date[d]]

    rollover = old_season is not None and new_season == old_season + 1
    if old_season is not None and new_season not in (old_season, old_season + 1):
        errs.append(f"season jumped from {old_season} to {new_season}")

    if rollover:
        # Rollover replaces the whole list; the new season must start after the old one ended.
        if old and min(dates) <= max(old_by_date):
            errs.append("new season starts on or before the last episode of the old season")
    else:
        if removed:
            errs.append(f"entries removed from the current season: {removed}")
    if lost_host:
        errs.append(f"entries lost their host: {lost_host}")

    # Announcing a host fills in a planned date, so it counts as an addition.
    n_added = len(added) + len(announced)
    n_changed = len(changed) - len(announced)
    if n_added > MAX_ADDED:
        errs.append(f"{n_added} entries added (limit {MAX_ADDED})")
    if n_changed > MAX_CHANGED:
        errs.append(f"{n_changed} entries changed (limit {MAX_CHANGED})")

    settled = (today - dt.timedelta(days=AIRED_GRACE_DAYS)).isoformat()
    for d in changed:
        if d < settled:
            o, n = old_by_date[d], new_by_date[d]
            # Adding the "Season finale" note to an aired episode is expected.
            same_except_note = {k: v for k, v in o.items() if k != "note"} == {
                k: v for k, v in n.items() if k != "note"
            }
            if not (same_except_note and n.get("note") == "Season finale"):
                errs.append(f"{d}: already-aired episode was rewritten ({o} -> {n})")
    for d in added:
        if d < settled and not rollover:
            errs.append(f"{d}: new entry dated more than {AIRED_GRACE_DAYS} days ago")

    return errs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("base", type=Path, help="current index.html (e.g. from main)")
    ap.add_argument("new", type=Path, help="proposed index.html")
    ap.add_argument("--today", type=dt.date.fromisoformat, default=dt.date.today())
    args = ap.parse_args(argv)

    try:
        errs = validate(
            args.base.read_text(encoding="utf-8"),
            args.new.read_text(encoding="utf-8"),
            args.today,
        )
    except ValidationError as e:
        errs = [str(e)]

    if errs:
        print("Schedule validation FAILED:")
        for e in errs:
            print(f"- {e}")
        return 1
    print("Schedule validation passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
