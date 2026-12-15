"""Reuse unambiguous standalone MTool lines from a jointly translated sentence."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, Callable

from translation.analysis.composition import requires_joint_translation

Candidate = dict[str, Any]
Payload = tuple[str, str, list[dict[str, Any]]]
LineTargets = dict[int, list[tuple[int, Candidate]]]
_BREAK = re.compile(r"\r\n?|\n")
_UNSAFE = re.compile(r"[\\%$<>{}=\[\]\t0-9０-９]")


def _plain_dialogue(candidate: Candidate) -> bool:
    # An already restored parent cannot be fed through a child's different
    # placeholder map. Leave control codes, terms and mixed-width fixes alone.
    source = candidate["source"]
    return (
        8 <= len(source) <= 96 and source == source.strip()
        and candidate.get("protected") == source
        and not candidate.get("term_hits")
        and not _UNSAFE.search(source)
        and bool(re.search(r"[ぁ-んァ-ヺ]", source))
    )


def defer_aligned_lines(
    items: list[tuple[Any, Any]], candidates: list[Candidate],
) -> tuple[list[Candidate], LineTargets]:
    """Defer only complete, unique, ordered runs of matching standalone keys.

    MTool commonly puts the paragraphs and their individual lines in separate
    parts of the file. A sentence split at a particle needs its full paragraph.
    Keep that paragraph as the model input. This optimization is independent of
    the forward composition graph and never acts on a completed or manual row.
    """
    by_row = {candidate["idx"]: candidate for candidate in candidates}
    standalone: dict[str, int] = {}
    occurrences: Counter[str] = Counter()
    paragraphs: dict[int, list[str]] = {}
    for index, (key, _) in enumerate(items):
        if "\n" not in key and "\r" not in key:
            core = key.strip()
            standalone[core] = -1 if core in standalone else index
            continue
        lines = [line.strip() for line in _BREAK.split(key)]
        occurrences.update(lines)
        if (index in by_row and 2 <= len(lines) <= 4 and len(key) <= 240
                and any(requires_joint_translation(a, b) for a, b in zip(lines, lines[1:]))):
            paragraphs[index] = lines

    deferred: LineTargets = {}
    skipped: set[int] = set()
    for parent, lines in paragraphs.items():
        first = standalone.get(lines[0], -1)
        if first < 0 or any(
            not line or occurrences[line] != 1 or standalone.get(line) != first + offset
            or first + offset not in by_row
            for offset, line in enumerate(lines)
        ):
            continue
        targets = [
            (offset, by_row[first + offset]) for offset in range(len(lines))
            if _plain_dialogue(by_row[first + offset])
        ]
        if targets:
            deferred[parent] = targets
            skipped.update(target["idx"] for _, target in targets)
    return [item for item in candidates if item["idx"] not in skipped], deferred


def validate_aligned_lines(
    parents: list[Candidate],
    payloads: dict[int, Payload],
    deferred: LineTargets,
    finish: Callable[[Candidate, str], Payload],
) -> tuple[list[Candidate], list[Candidate]]:
    """Validate a restored line exactly as if the model had translated it alone."""
    accepted, fallback = [], []
    for parent in parents:
        targets = deferred.pop(parent["idx"], None)
        if not targets:
            continue
        text, status, issues = payloads[parent["idx"]]
        translated = _BREAK.split(text)
        if (status != "translated" or issues or len(translated) != len(_BREAK.split(parent["source"]))
                or any(not part.strip() for part in translated)
                or len({part.strip() for part in translated}) != len(translated)):
            fallback.extend(target for _, target in targets)
            continue
        for offset, target in targets:
            line = translated[offset].strip()
            length = len(target["source"])
            if not (max(3, length * 0.3) <= len(line) <= length * 1.5) or _UNSAFE.search(line):
                fallback.append(target)
                continue
            result = finish(target, line)
            if result[0] != line or result[1] != "translated" or result[2]:
                fallback.append(target)
                continue
            payloads[target["idx"]] = result
            accepted.append(dict(target, entry_classification="aligned_line", parent_first=True, parent_first_index=parent["idx"]))
    return accepted, fallback
