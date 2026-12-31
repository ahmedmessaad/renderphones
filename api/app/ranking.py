"""Ordering rules shared by every ranked list.

1. A phone never ranks above its own newer model.
2. Between close scores the newer phone goes first.
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Callable

CLOSE = 0.1
# A real successor does not score this far below the model it replaces. Guards against names that only look related.
SUCCESSOR_SLACK = 1.0

YEAR = re.compile(r"\((20\d\d)\)|\b(20\d\d)\b")
NUMBER = re.compile(r"(?<![\d.])\d+(?![\d.])")
ROMAN = {r: n for n, r in enumerate("ii iii iv v vi vii viii ix x xi xii".split(), 2)}
# In Galaxy A, M, F and Moto G names the first digit is the price series and the second the generation.
SERIES = re.compile(r"\b(galaxy [amf]|moto g)(\d)(\d)(?!\d)")


def model_line(brand: str, name: str) -> tuple[tuple[str, str], int] | None:
    """(line, generation). Xiaomi 15 Ultra and 17 Ultra share a line; the number is the generation."""
    text = " ".join(name.lower().split())
    year = YEAR.search(text)
    text = " ".join(YEAR.sub(" ", text).split())
    words = text.split()
    # Sony numbers generations in Roman numerals ("Xperia 1 VII"); the digit there is the line.
    if len(words) > 1 and words[-1] in ROMAN and words[0] == "xperia":
        return (brand, " ".join(words[:-1])), ROMAN[words[-1]]
    series = SERIES.search(text)
    if series:
        return (brand, SERIES.sub(r"\1\2#", text)), int(series[3])
    stripped, found = NUMBER.subn("#", text, count=1)
    if found:
        return (brand, stripped), int(NUMBER.search(text)[0])
    return ((brand, text), int(year[1] or year[2])) if year else None


def mark_newer(phones: list[dict]) -> None:
    """Sets newer_ids on each phone: later releases in the same line with a higher generation."""

    def holds_up(old: dict, new: dict) -> bool:
        a, b = old.get("overall_score"), new.get("overall_score")
        return a is None or b is None or b >= a - SUCCESSOR_SLACK

    lines: dict[tuple[str, str], list[tuple[int, dict]]] = defaultdict(list)
    for p in phones:
        p["newer_ids"] = []
        found = model_line(p["brand"], p["name"])
        if found:
            lines[found[0]].append((found[1], p))
    for members in lines.values():
        for generation, p in members:
            p["newer_ids"] = sorted(q["id"] for later, q in members
                                    if later > generation and (q["release_ts"] or 0) > (p["release_ts"] or 0) and holds_up(p, q))


def order(phones: list[dict], key: Callable[[dict], tuple[Any, ...]]) -> list[dict]:
    """Best first. key returns scores, main one first, on a scale where CLOSE means "about the same"."""
    scores = {p["id"]: key(p) for p in phones}
    pool = sorted(phones, key=lambda p: (tuple(-v for v in scores[p["id"]]), -p["_value"], -(p["release_ts"] or 0), p["id"]))
    ranked: list[dict] = []
    while pool:
        best = scores[pool[0]["id"]]
        near = []
        for p in pool:
            if best[0] - scores[p["id"]][0] > CLOSE + 1e-9:
                break
            if all(a - b <= CLOSE + 1e-9 for a, b in zip(best, scores[p["id"]])):
                near.append(p)
        # max keeps the earliest of equals, so the higher score wins a tie on date.
        pick = max(near, key=lambda p: p["release_ts"] or 0)
        ranked.append(pick)
        pool.remove(pick)
    return newer_first(ranked)


def newer_first(phones: list[dict]) -> list[dict]:
    """Holds a phone back until every newer model of it in the same list has been placed."""
    present = {p["id"] for p in phones}
    placed: set[int] = set()
    held: list[dict] = []
    out: list[dict] = []
    for p in phones:
        held.append(p)
        i = 0
        while i < len(held):
            q = held[i]
            if all(n in placed or n not in present for n in q["newer_ids"]):
                out.append(held.pop(i))
                placed.add(q["id"])
                i = 0
            else:
                i += 1
    return out + held


def cap_brands(phones: list[dict], per_brand: int = 2) -> list[dict]:
    seen: dict[str, int] = defaultdict(int)
    out = []
    for p in phones:
        seen[p["brand_slug"]] += 1
        if seen[p["brand_slug"]] <= per_brand:
            out.append(p)
    return out
