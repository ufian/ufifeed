"""How far a post has moved from the text that was first observed."""

from __future__ import annotations

import json
import re
from difflib import SequenceMatcher

from ufifeed.store import Store

# A change is substantial when it touches this share of the text and is more than a typo.
SHARE = 0.25
MIN_CHARS = 40


def compare(original: str, current: str) -> dict:
    """Word-level difference with the segments needed to highlight it."""
    before, after = (re.findall(r"\s*\S+", text) for text in (original, current))
    matcher = SequenceMatcher(
        None, [w.strip() for w in before], [w.strip() for w in after], autojunk=False
    )
    old: list[list] = []
    new: list[list] = []
    removed = added = 0
    for operation, a, b, c, d in matcher.get_opcodes():
        changed = operation != "equal"
        if a < b:
            old.append([changed, "".join(before[a:b])])
        if c < d:
            new.append([changed, "".join(after[c:d])])
        if changed:
            removed += sum(len(w.strip()) for w in before[a:b])
            added += sum(len(w.strip()) for w in after[c:d])
    removed_share = removed / max(sum(len(w.strip()) for w in before), 1)
    added_share = added / max(sum(len(w.strip()) for w in after), 1)
    return {
        "significant": max(removed, added) >= MIN_CHARS
        and max(removed_share, added_share) >= SHARE,
        "removed": round(100 * removed_share),
        "added": round(100 * added_share),
        "original": old,
        "current": new,
    }


def first_observed_text(store: Store, source_id: int, message_id: int) -> str:
    for row in store.conn.execute(
        "SELECT payload FROM message_events WHERE source_id=? AND message_id=? ORDER BY id",
        (source_id, message_id),
    ):
        text = json.loads(store.decrypt(row["payload"])).get("text")
        if text:
            return text
    return ""
