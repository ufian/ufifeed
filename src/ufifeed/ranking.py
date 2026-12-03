"""Local importance ranking, so that one AI request per stream sees what matters most."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Callable
from statistics import median

TEXT_LIMITS = {"world": 900, "group": 500}
MAX_CLUSTER_REFS = 5
# Clustering heuristics: stems shared by two posts before they count as the same story.
MIN_SHARED_TOKENS = 5
MIN_SHARED_RATIO = 0.6
PLACEHOLDER_REF = 99999


def tokens(text: str) -> set[str]:
    words = [word for word in re.findall(r"[^\W\d_]+", text.casefold()) if len(word) >= 4]
    return {word[:6] for word in words[:80]}


def same_story(a: set[str], b: set[str]) -> bool:
    shared = len(a & b)
    return shared >= MIN_SHARED_TOKENS and shared / min(len(a), len(b)) >= MIN_SHARED_RATIO


def scores(rows: list[dict], profile: str) -> list[float]:
    reactions: dict[int, list[int]] = {}
    replies: Counter[tuple[int, int]] = Counter()
    for row in rows:
        reactions.setdefault(row["source_id"], []).append(row.get("reaction_count") or 0)
        if row.get("reply_to"):
            replies[row["source_id"], row["reply_to"]] += 1
    typical = {source: median(counts) for source, counts in reactions.items()}
    result = []
    for row in rows:
        text = row["text"].strip()
        count = row.get("reaction_count") or 0
        answered = replies[row["source_id"], row["id"]]
        # Reactions are compared within one source: audiences differ by orders of magnitude.
        score = 1 + min(len(text), 800) / 800
        score += min(math.log2(1 + count / (typical[row["source_id"]] + 1)), 4)
        if row.get("deleted") and text:
            score += 2
        if profile == "group":
            score += min(answered, 8) * 0.75
        if len(text) < 40 and not (row.get("deleted") or answered or count):
            score *= 0.3
        if profile == "world":
            score *= row.get("editorial_weight", 1.0)
        result.append(score)
    return result


def cluster(rows: list[dict], score: list[float]) -> list[list[int]]:
    """Group retellings of one story. The strongest post leads each group."""
    groups: list[tuple[set[str], list[int]]] = []
    for index in sorted(range(len(rows)), key=lambda i: (-score[i], i)):
        words = tokens(rows[index]["text"])
        for lead, members in groups:
            head = rows[members[0]]
            if bool(head.get("deleted")) != bool(rows[index].get("deleted")):
                continue
            stories = head.get("story"), rows[index].get("story")
            # A model's grouping, when both posts have one, replaces the word overlap guess.
            if stories[0] == stories[1] if None not in stories else same_story(lead, words):
                members.append(index)
                break
        else:
            groups.append((words, [index]))
    return [members for _, members in groups]


def select(
    rows: list[dict],
    make_record: Callable[[dict, str], dict],
    *,
    profile: str,
    budget: int,
    day_of: Callable[[dict], object] | None = None,
) -> list[tuple[dict, list[dict]]]:
    """Pick the most significant records that fit one request, in their original order.

    Returns (record, rows it stands for) pairs. Records carry no reference numbers yet.
    """
    score = scores(rows, profile)
    groups = cluster(rows, score) if profile == "world" else [[index] for index in range(len(rows))]
    text_limit = min(TEXT_LIMITS[profile], budget // 4)
    candidates = {}
    for members in groups:
        lead = rows[members[0]]
        text = lead["text"]
        if len(text) > text_limit:
            text = text[: text_limit - 1] + "…"
        record = make_record(lead, text)
        others = list(
            dict.fromkeys(
                rows[i]["title"][:100]
                for i in members[1:]
                if rows[i]["source_id"] != lead["source_id"]
            )
        )
        if others:
            record["also_reported_by"] = others[: MAX_CLUSTER_REFS - 1]
        # One citation per distinct source.
        cited = {lead["source_id"]: members[0]}
        for i in members[1:]:
            cited.setdefault(rows[i]["source_id"], i)
        cited_rows = [rows[i] for i in list(cited.values())[:MAX_CLUSTER_REFS]]
        refs = [PLACEHOLDER_REF] * len(cited_rows)
        sized = {**record, **({"refs": refs} if len(refs) > 1 else {"ref": refs[0]})}
        candidates[members[0]] = {
            "record": record,
            "rows": cited_rows,
            "size": len(json.dumps(sized, ensure_ascii=False)) + 2,
            # Independent corroboration raises a story above single-source posts.
            "score": score[members[0]] + 2 * min(len(cited) - 1, 3),
        }

    by_id = {(rows[i]["source_id"], rows[i]["id"]): i for i in candidates}
    chosen: set[int] = set()
    used = 0

    def take(index: int) -> bool:
        nonlocal used
        if index in chosen:
            return True
        if used + candidates[index]["size"] > budget:
            return False
        chosen.add(index)
        used += candidates[index]["size"]
        return True

    if sum(item["size"] for item in candidates.values()) <= budget:
        chosen = set(candidates)
    else:
        for index in priority(rows, candidates, day_of):
            if not take(index):
                continue
            # A reply is unreadable without what it answers.
            child = rows[index]
            for _ in range(3):
                parent = by_id.get((child["source_id"], child.get("reply_to")))
                if parent is None or not take(parent):
                    break
                child = rows[parent]
    return [(candidates[i]["record"], candidates[i]["rows"]) for i in sorted(chosen)]


def priority(
    rows: list[dict], candidates: dict, day_of: Callable[[dict], object] | None
) -> list[int]:
    """Order candidates so that no busy source or single day crowds out the others."""
    buckets: dict[object, list[int]] = {}
    for index in candidates:
        if not rows[index].get("context_only"):
            buckets.setdefault(day_of(rows[index]) if day_of else None, []).append(index)
    ordered = []
    for day in sorted(buckets, key=str):
        taken: Counter[int] = Counter()
        ranked = []
        for index in sorted(buckets[day], key=lambda i: (-candidates[i]["score"], i)):
            source = rows[index]["source_id"]
            position = taken[source]
            taken[source] += 1
            weighted = candidates[index]["score"] * 0.9**position
            ranked.append((position > 0, -weighted, index))
        ordered.append([index for *_, index in sorted(ranked)])
    # Round-robin across days.
    result = []
    for rank in range(max(map(len, ordered), default=0)):
        result.extend(day[rank] for day in ordered if rank < len(day))
    return result
