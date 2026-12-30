"""Tell a used-up plan apart from every other kind of failure.

The wording lives in limits.json next to this file, so updating it never means
touching code. Callers pass only error output (failed results, error events,
stderr): never the model's own messages.
"""
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

WORDING = json.loads((Path(__file__).parent / "limits.json").read_text())


def asked_too_often(tool, error_text):
    """The line that says this tool was sent requests too quickly, else None. That passes by itself: it is
    never a used-up plan, so check it before detect()."""
    words = WORDING.get(tool, {})
    for line in error_text.splitlines():
        if any(re.search(p, line, re.I) for p in words.get("not_wait", [])):
            continue
        if any(re.search(p, line, re.I) for p in words.get("wait", [])):
            return line.strip()[:1000]
    return None


def detect(tool, error_text):
    """Return {'raw': the line, 'resets': when or None} if this is a usage limit, else None."""
    words = WORDING.get(tool)
    if not words:
        return None
    for line in error_text.splitlines():
        if any(re.search(p, line, re.I) for p in words["not_limit"]):
            continue
        if any(re.search(p, line, re.I) for p in words["limit"]):
            return {"raw": line.strip()[:1000], "resets": reset_time(tool, line)}
    return None


MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
JUST = 600  # seconds: a time that was reached this shortly before the limit was hit is that same time, not tomorrow's


def moment(words, hit):
    """The moment a tool's own words for a reset mean, seen from when the limit was hit, or None when they don't clearly say:
    "3pm (UTC)", "at 9:45 AM", "in 2 hours 5 minutes", "Wed 14:00", "Dec 30th, 2026 9:45 AM"."""
    text = " ".join((words or "").lower().replace(",", " ").split())
    m = re.search(r"\(([\w/+-]+)\)$", text)
    zone = None
    if m:
        try:
            zone = ZoneInfo(next((z for z in available_timezones() if z.lower() == m.group(1)), ""))
        except (ValueError, OSError, ZoneInfoNotFoundError):
            return None
        text = text[:m.start()].strip()
    if text.startswith("in "):
        found = re.findall(r"(\d+)\s*(d|h|m|s)(?:ays?|ours?|rs?|in(?:ute)?s?|ec(?:ond)?s?)?\b", text[3:])
        rest = re.sub(r"(\d+)\s*(d|h|m|s)(?:ays?|ours?|rs?|in(?:ute)?s?|ec(?:ond)?s?)?\b|\band\b", "", text[3:]).strip(" .")
        return hit + sum(int(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit] for n, unit in found) if found and not rest else None
    text = re.sub(r"^(at|on) ", "", text).replace(" at ", " ").rstrip(".")
    m = re.fullmatch(r"(?:(?P<month>[a-z]{3})[a-z]* (?P<date>\d{1,2})(?:st|nd|rd|th)?(?: (?P<year>\d{4}))? |(?P<day>[a-z]{3})[a-z]* )?"
                     r"(?P<hour>\d{1,2})(?::(?P<minute>\d\d))?(?: ?(?P<half>am|pm))?", text)
    if not m or not (m["minute"] or m["half"]):
        return None
    hour, minute, began = int(m["hour"]), int(m["minute"] or 0), datetime.fromtimestamp(hit, zone)
    if m["half"]:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if m["half"] == "pm" else 0)
    try:
        at = began.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if m["month"]:
            at = at.replace(year=int(m["year"] or at.year), month=MONTHS.index(m["month"]) + 1, day=int(m["date"]))
            return (at if m["year"] or at.timestamp() > hit - 86400 else at.replace(year=at.year + 1)).timestamp()
        if m["day"]:
            at += timedelta(days=(DAYS.index(m["day"]) - at.weekday()) % 7)
            return (at if at.timestamp() > hit - JUST else at + timedelta(days=7)).timestamp()
        return (at if at.timestamp() > hit - JUST else at + timedelta(days=1)).timestamp()
    except ValueError:  # no such month, day or hour
        return None


def reset_time(tool, line):
    for pattern in WORDING.get(tool, {}).get("resets", []):
        m = re.search(pattern, line, re.I)
        if m:
            when = m.group(1).strip()
            if re.fullmatch(r"\d{10}", when):
                when = datetime.fromtimestamp(int(when)).strftime("%a %H:%M")
            return when
    return None
