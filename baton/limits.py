"""Tell a used-up plan apart from every other kind of failure.

The wording lives in limits.json next to this file, so updating it never means
touching code. Callers pass only error output (failed results, error events,
stderr): never the model's own messages.
"""
import json
import re
from datetime import datetime
from pathlib import Path

WORDING = json.loads((Path(__file__).parent / "limits.json").read_text())


def detect(tool, error_text):
    """Return {'raw': the line, 'resets': when or None} if this is a usage limit, else None."""
    words = WORDING[tool]
    for line in error_text.splitlines():
        if any(re.search(p, line, re.I) for p in words["not_limit"]):
            continue
        if any(re.search(p, line, re.I) for p in words["limit"]):
            return {"raw": line.strip()[:1000], "resets": reset_time(tool, line)}
    return None


def reset_time(tool, line):
    for pattern in WORDING[tool]["resets"]:
        m = re.search(pattern, line, re.I)
        if m:
            when = m.group(1).strip()
            if re.fullmatch(r"\d{10}", when):
                when = datetime.fromtimestamp(int(when)).strftime("%a %H:%M")
            return when
    return None
