"""Lightweight deterministic skill retrieval over ``skill.md`` descriptions.

This is the RAG-style shortlist layer: when the skill catalog grows large,
skill descriptions/triggers/instructions are indexed as TF-IDF documents
(character bigrams for Chinese + word tokens for English) and the top-k
relevant skills are selected for the LLM tool list / planner payload. With a
small catalog (current 6 skills) all skills are passed directly. No external
dependency or network call is required.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass

from bioa.skills.registry import SkillRegistry

_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_CJK_RE = re.compile(r"[一-鿿]+")


def tokenize(text: str) -> list[str]:
    lowered = (text or "").lower()
    tokens = _WORD_RE.findall(lowered)
    for run in _CJK_RE.findall(lowered):
        tokens.extend(run)
        tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


@dataclass(frozen=True)
class SkillHit:
    name: str
    score: float


class SkillRetriever:
    def __init__(self, documents: dict[str, str]):
        self._doc_tokens = {name: Counter(tokenize(text)) for name, text in documents.items()}
        n_docs = len(self._doc_tokens)
        df: Counter[str] = Counter()
        for counts in self._doc_tokens.values():
            df.update(counts.keys())
        self._idf = {
            token: math.log((1 + n_docs) / (1 + freq)) + 1.0
            for token, freq in df.items()
        }
        self._vectors: dict[str, dict[str, float]] = {}
        self._norms: dict[str, float] = {}
        for name, counts in self._doc_tokens.items():
            vec = {
                tok: (1.0 + math.log(tf)) * self._idf[tok]
                for tok, tf in counts.items()
                if tok in self._idf
            }
            norm = math.sqrt(sum(v * v for v in vec.values()))
            self._vectors[name] = vec
            self._norms[name] = norm or 1.0

    def search(self, query: str, top_k: int = 5) -> list[SkillHit]:
        counts = Counter(tokenize(query))
        query_vec = {
            tok: (1.0 + math.log(tf)) * self._idf[tok]
            for tok, tf in counts.items()
            if tok in self._idf
        }
        qnorm = math.sqrt(sum(v * v for v in query_vec.values()))
        if qnorm == 0:
            return []
        hits: list[SkillHit] = []
        for name, vec in self._vectors.items():
            common = set(vec) & set(query_vec)
            dot = sum(vec[tok] * query_vec[tok] for tok in common)
            if dot <= 0:
                continue
            score = dot / (self._norms[name] * qnorm)
            hits.append(SkillHit(name=name, score=round(score, 6)))
        hits.sort(key=lambda h: (-h.score, h.name))
        return hits[: max(1, top_k)]


def build_retriever(registry: SkillRegistry) -> SkillRetriever:
    documents: dict[str, str] = {}
    for name in registry.names():
        contract = registry.get(name)
        parts = [
            contract.name.replace("_", " "),
            contract.description,
            " ".join(contract.triggers),
            contract.instructions,
        ]
        documents[name] = "\n".join(p for p in parts if p)
    return SkillRetriever(documents)


def select_skills(
    query: str, registry: SkillRegistry, top_k: int
) -> list[str]:
    names = registry.names()
    if top_k <= 0 or len(names) <= top_k:
        return names
    hits = build_retriever(registry).search(query, top_k=top_k)
    selected = [h.name for h in hits]
    for name in names:
        if len(selected) >= top_k:
            break
        if name not in selected:
            selected.append(name)
    return selected
