"""Publication dates for research facts: parsed from sources, never guessed by a model.

A claim like "you recently launched X" is only allowed when a source dates X to the last
RECENT_DAYS days. Everything else is either undated or old, and the draft may not imply it is new.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

RECENT_DAYS = 180       # may be described as recent
STALE_NEWS_DAYS = 365   # company news older than this is dropped as a hook

_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_AGO = re.compile(r"\b(\d+|an?|one)\s+(minute|hour|day|week|month|year)s?\s+ago\b", re.I)
_ISO = re.compile(r"\b((?:19|20)\d\d)-(\d\d)(?:-(\d\d))?")
_URL = re.compile(r"/((?:19|20)\d\d)[/-](0?[1-9]|1[0-2])(?:[/-](0?[1-9]|[12]\d|3[01]))?(?=[/-]|$)")
_DMY = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+{_MON},?\s+((?:19|20)\d\d)\b", re.I)
_MDY = re.compile(rf"\b{_MON}\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+((?:19|20)\d\d)\b", re.I)
_MY = re.compile(rf"\b{_MON},?\s+((?:19|20)\d\d)\b", re.I)
_YEAR = re.compile(r"\b((?:19|20)\d\d)\b")


def _iso(y: int, m: int = 0, d: int = 0) -> str:
    try:
        if m and d:
            return date(y, m, d).isoformat()
        return f"{y:04d}-{m:02d}" if 1 <= m <= 12 else f"{y:04d}"
    except ValueError:
        return f"{y:04d}"


def parse_date(text: str, today: date) -> str:
    """'YYYY-MM-DD' | 'YYYY-MM' | '' from a date-like string. Bare years are ignored (see `old_year`)."""
    t = text or ""
    if m := _AGO.search(t):
        n = 1 if m.group(1).lower() in ("a", "an", "one") else int(m.group(1))
        unit = {"minute": 0, "hour": 0, "day": 1, "week": 7, "month": 30, "year": 365}[m.group(2).lower()]
        return (today - timedelta(days=min(n * unit, 36500))).isoformat()
    if m := _ISO.search(t):
        return _iso(int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))
    if m := _DMY.search(t):
        return _iso(int(m.group(3)), _MONTHS[m.group(2).lower()[:3]], int(m.group(1)))
    if m := _MDY.search(t):
        return _iso(int(m.group(3)), _MONTHS[m.group(1).lower()[:3]], int(m.group(2)))
    if m := _MY.search(t):
        return _iso(int(m.group(2)), _MONTHS[m.group(1).lower()[:3]])
    return ""


def url_date(url: str) -> str:
    m = _URL.search(url or "")
    return _iso(int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)) if m else ""


def old_year(text: str, today: date) -> str:
    """The latest year a text mentions, if that year is already over by more than a year ('2007')."""
    years = [int(y) for y in _YEAR.findall(text or "") if int(y) <= today.year + 10]
    return str(max(years)) if years and max(years) < today.year - 1 else ""


def fact_date(source_date: str, url: str, title: str, evidence: str, today: date) -> str:
    """Best date for a fact, from the source only: publisher's date → URL → title/sentence → old year."""
    d = parse_date(source_date, today) or url_date(url) or parse_date(f"{title}. {evidence}", today)
    if d and d[:7] > today.isoformat()[:7]:
        d = ""      # a future date is an event or a target, not a publication date
    return d or old_year(evidence, today)


def age_days(iso: str, today: date) -> int | None:
    """Age in days, counting a month or year as its last day (so nothing is called older than it is)."""
    if not re.fullmatch(r"\d{4}(-\d\d){0,2}", iso or ""):
        return None
    parts = [int(x) for x in iso.split("-")]
    try:
        if len(parts) == 3:
            d = date(*parts)
        elif len(parts) == 2:
            d = (date(parts[0], parts[1], 28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        else:
            d = date(parts[0], 12, 31)
    except ValueError:
        return None
    return max((today - d).days, 0)


def is_recent(iso: str, today: date | datetime) -> bool:
    """True only for a source dated to at least the month, within RECENT_DAYS."""
    if isinstance(today, datetime):
        today = today.date()
    age = age_days(iso, today)
    return age is not None and len(iso) >= 7 and age <= RECENT_DAYS


def is_stale(iso: str, today: date | datetime) -> bool:
    if isinstance(today, datetime):
        today = today.date()
    age = age_days(iso, today)
    return age is not None and age > STALE_NEWS_DAYS
