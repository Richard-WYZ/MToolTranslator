"""Related context lookups share one bounded index across each review plan."""
from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from difflib import SequenceMatcher
from typing import Any


class ExampleIndex:
    """Find source occurrences without rescanning every row in Python for each item."""

    def __init__(self, sources: list[str], translations: list[str]):
        self.ends: list[int] = []
        self.exact: dict[str, int] = {}
        self.matches: dict[str, list[int]] = {}
        parts = []
        end = 0
        for row, (source, translated) in enumerate(zip(sources, translations)):
            if not translated or translated == source or re.search(r"[\u3040-\u30ff]", translated):
                source = ""
            elif len(source) <= 64:
                self.exact[source.strip()] = row
            parts.append(source)
            end += len(source) + 1
            self.ends.append(end)
        self.text = "\0".join(parts)

    def near(self, row: int, terms: set[str]) -> set[int]:
        result = set()
        for term in terms:
            if not term:
                continue
            if term not in self.matches:
                indexes = []
                start = self.text.find(term)
                while start >= 0:
                    index = bisect_right(self.ends, start)
                    indexes.append(index)
                    start = self.text.find(term, self.ends[index])
                self.matches[term] = indexes
            indexes = self.matches[term]
            pivot = bisect_left(indexes, row)
            # Cap similarity comparisons for recurring speakers. Keep a
            # standalone label even if it is distant from the current line.
            result.update(indexes[max(0, pivot - 12):pivot + 12])
            if term in self.exact:
                result.add(self.exact[term])
        result.discard(row)
        return result


def related_translation_examples(
    row: int,
    source: str,
    source_texts: list[str],
    translated_texts: list[str],
    *,
    limit: int = 2,
    index: ExampleIndex | None = None,
) -> list[dict[str, Any]]:
    """Find bounded current-file examples for repeated names and near-duplicate text."""
    distinctive = sorted(
        set(re.findall(r"[A-Za-z]?[\u30a1-\u30fa\u30fc]{4,}", source)),
        key=len,
        reverse=True,
    )
    honorific_phrases = sorted(
        set(re.findall(
            r"[\u3400-\u9fff]{1,8}(?:\u3055(?:\u30fc|\u301c|\uff5e)*\u3093|\u3061\u3083\u3093|\u304f\u3093|\u69d8|\u3055\u307e)",
            source,
        )),
        key=len,
        reverse=True,
    )
    current_translation = str(translated_texts[row]) if row < len(translated_texts) else ""
    unresolved_honorifics = {
        term for term in honorific_phrases if term in current_translation
    }
    honorific_bases = {
        re.sub(
            r"(?:\u3055(?:\u30fc|\u301c|\uff5e)*\u3093|\u3061\u3083\u3093|\u304f\u3093|\u69d8|\u3055\u307e)$",
            "",
            term,
        )
        for term in honorific_phrases
    }
    honorific_bases = {
        base for base in honorific_bases if len(re.findall(r"[\u3400-\u9fff]", base)) >= 2
    }
    stripped_source = source.strip()
    short_name = (
        stripped_source
        if (
            2 <= len(stripped_source) <= 16
            and re.fullmatch(r"[\u3040-\u30ff\u3400-\u9fff]+", stripped_source)
            and len(re.findall(r"[\u3400-\u9fff]", stripped_source)) >= 2
            and re.search(r"[\u3040-\u30ff]", stripped_source)
        )
        else ""
    )
    ranked: list[tuple[int, int]] = []
    if not (short_name or distinctive or honorific_phrases or honorific_bases):
        return []
    index = index or ExampleIndex(source_texts, translated_texts)
    for candidate_row in index.near(row, {short_name, *distinctive, *honorific_phrases, *honorific_bases}):
        candidate_source = source_texts[candidate_row]
        score = 0
        if short_name and short_name in candidate_source:
            score = max(score, 100 + len(short_name))
        for term in distinctive:
            if term in candidate_source:
                similarity = int(SequenceMatcher(None, source, candidate_source).ratio() * 50)
                score = max(score, 20 + len(term) + similarity)
        for term in honorific_phrases:
            if term in candidate_source:
                similarity = int(SequenceMatcher(None, source, candidate_source).ratio() * 50)
                priority = 200 if term in unresolved_honorifics else 80
                score = max(score, priority + len(term) + similarity)
        for base in honorific_bases:
            if base in candidate_source:
                exact_base = candidate_source.strip() == base
                priority = 320 if exact_base else 160
                score = max(score, priority + len(base))
        if score:
            ranked.append((score, candidate_row))
    ranked.sort(key=lambda item: (-item[0], abs(item[1] - row), item[1]))
    return [
        {
            "row": candidate_row,
            "position": "related_occurrence",
            "original": source_texts[candidate_row],
            "translated": translated_texts[candidate_row],
        }
        for _score, candidate_row in ranked[:limit]
    ]
