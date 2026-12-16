"""In-memory BM25 over the KB with a tag boost -> retrieval.json."""
from __future__ import annotations

import math

from .normalise import tokenize


def expand_tag(tag: str) -> str:
    """'bank_transfer' -> 'bank_transfer bank transfer'."""
    return f"{tag} {tag.replace('_', ' ')}" if "_" in tag else tag


def doc_text(art: dict) -> str:
    """Indexable text for one article."""
    tags = " ".join(expand_tag(t) for t in art["tags"])
    return f"{art['title']} {expand_tag(art['category'])} {tags} {art['content']}"


class BM25Index:
    """Okapi BM25 over tokenised KB articles."""

    def __init__(self, articles: list[dict], k1: float = 1.5, b: float = 0.75) -> None:
        self.articles = articles
        self.k1, self.b = k1, b
        self.docs = [tokenize(doc_text(a)) for a in articles]
        self.tfs = [{} for _ in self.docs]
        df: dict[str, int] = {}
        for tf, doc in zip(self.tfs, self.docs):
            for tok in doc:
                tf[tok] = tf.get(tok, 0) + 1
            for tok in tf:
                df[tok] = df.get(tok, 0) + 1
        n = len(self.docs)
        self.idf = {t: math.log((n - d + 0.5) / (d + 0.5) + 1.0) for t, d in df.items()}
        self.avgdl = (sum(len(d) for d in self.docs) / n) if n else 0.0

    def score(self, query: set[str], i: int) -> tuple[float, list[str]]:
        """BM25 score of document i for a set of query terms, plus matched terms."""
        tf, dl = self.tfs[i], len(self.docs[i])
        total, matched = 0.0, []
        for term in query:
            f = tf.get(term, 0)
            if not f:
                continue
            matched.append(term)
            denom = f + self.k1 * (1 - self.b + self.b * dl / (self.avgdl or 1))
            total += self.idf[term] * f * (self.k1 + 1) / denom
        return total, sorted(matched)


def expand_query(tokens: list[str], synonyms: dict[str, list[str]]) -> set[str]:
    """Ticket tokens plus configured synonyms (used for tag matching)."""
    out = set(tokens)
    for tok in tokens:
        out.update(synonyms.get(tok, []))
    return out


def retrieve_ticket(t: dict, index: BM25Index, cfg: dict) -> dict:
    """Top-k candidates for one ticket."""
    query = set(t["tokens"])
    expanded = expand_query(t["tokens"], cfg.get("synonyms", {}))
    scored = []
    for i, art in enumerate(index.articles):
        s, matched = index.score(query, i)
        tag_hits = []
        for tag in art["tags"]:
            words = tokenize(tag.replace("_", " "))
            if words and all(w in expanded for w in words):
                tag_hits.append(tag)
        s += cfg["tag_boost"] * len(tag_hits)
        scored.append((s, art["article_id"], art, matched, sorted(tag_hits)))
    scored.sort(key=lambda x: (-x[0], x[1]))
    top = scored[: cfg["top_k"]]
    max_s = top[0][0] if top and top[0][0] > 0 else 0.0
    cands = [{
        "rank": r + 1,
        "article_id": aid,
        "title": art["title"],
        "score": round(s, 4),
        "normalized_score": round(s / max_s, 4) if max_s else 0.0,
        "matched_terms": matched,
        "tag_hits": tags,
        "safe_for_ai": art["safe_for_ai"],
    } for r, (s, aid, art, matched, tags) in enumerate(top)]
    ok = bool(cands) and cands[0]["score"] >= cfg["min_retrieval_score"] \
        and len(cands[0]["matched_terms"]) >= cfg["min_matched_terms"]
    return {"ticket_id": t["ticket_id"], "candidates": cands, "retrieval_ok": ok,
            "top_score": cands[0]["score"] if cands else 0.0}


def retrieve(tickets: list[dict], index: BM25Index, cfg: dict) -> list[dict]:
    """Retrieve candidates for every ticket."""
    return [retrieve_ticket(t, index, cfg) for t in tickets]
