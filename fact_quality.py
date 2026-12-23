"""Deterministic quality checks for generated facts."""
from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from urllib.parse import urlparse


def normalize_text(value: str) -> str:
    value = unicodedata.normalize("NFKC", str(value or "")).casefold()
    value = re.sub(r"https?://\S+", " ", value)
    value = re.sub(r"[^\w\s]", " ", value, flags=re.UNICODE)
    return " ".join(value.split())


def _tokens(value: str) -> set[str]:
    return {token for token in normalize_text(value).split() if len(token) > 2}


def _char_ngrams(value: str, n: int = 4) -> set[str]:
    compact = normalize_text(value)
    compact = re.sub(r"\s+", " ", compact)
    if len(compact) < n:
        return {compact} if compact else set()
    return {compact[i:i + n] for i in range(len(compact) - n + 1)}


def similarity_score(left: str, right: str) -> float:
    """Return a conservative lexical similarity score in [0, 1]."""
    a, b = normalize_text(left), normalize_text(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    seq = SequenceMatcher(None, a, b, autojunk=False).ratio()
    ta, tb = _tokens(a), _tokens(b)
    token = len(ta & tb) / len(ta | tb) if ta and tb else 0.0
    ga, gb = _char_ngrams(a), _char_ngrams(b)
    grams = len(ga & gb) / len(ga | gb) if ga and gb else 0.0
    return max(seq, token, grams)


def find_near_duplicate(candidate: dict, existing_posts: list[dict],
                        threshold: float = 0.72) -> dict | None:
    """Find likely repeated content; returns matched post and score."""
    title = candidate.get("title", "")
    body = candidate.get("body", "")
    for post in existing_posts:
        old_title = post.get("title", "")
        old_body = post.get("body", "")
        title_score = similarity_score(title, old_title)
        body_score = similarity_score(body, old_body)
        # Exact/near-identical titles are strong signals; body similarity catches
        # rewritten headlines that retain essentially the same fact.
        if title_score >= 0.88 or body_score >= threshold:
            return {
                "id": post.get("id"),
                "title": old_title,
                "title_score": round(title_score, 4),
                "body_score": round(body_score, 4),
            }
    return None


def extract_grounding_sources(response: dict) -> list[dict]:
    """Extract unique web sources supplied by Gemini Search grounding metadata."""
    candidates = response.get("candidates") or []
    if not candidates:
        return []
    metadata = candidates[0].get("groundingMetadata") or {}
    chunks = metadata.get("groundingChunks") or []
    supports = metadata.get("groundingSupports") or []
    supported_indices = {
        index
        for support in supports
        for index in (support.get("groundingChunkIndices") or [])
        if isinstance(index, int)
    }
    if supported_indices:
        chunks = [chunk for index, chunk in enumerate(chunks) if index in supported_indices]
    sources = []
    seen = set()
    for chunk in chunks:
        web = chunk.get("web") or {}
        uri = str(web.get("uri") or "").strip()
        title = str(web.get("title") or "").strip()
        parsed = urlparse(uri)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            continue
        host = (parsed.hostname or "").lower()
        if host == "google.com" or host.endswith(".google.com") or host.endswith(".googleusercontent.com"):
            continue
        canonical = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
        if canonical in seen:
            continue
        seen.add(canonical)
        sources.append({"title": title[:240], "url": uri[:2000], "domain": parsed.netloc.lower()})
    return sources


def has_independent_sources(sources: list[dict], minimum: int = 2) -> bool:
    domains = {source.get("domain", "").lower().removeprefix("www.")
               for source in sources if source.get("domain")}
    return len(domains) >= minimum


def has_grounding_support(response: dict) -> bool:
    candidates = response.get("candidates") or []
    if not candidates:
        return False
    metadata = candidates[0].get("groundingMetadata") or {}
    return any(
        support.get("groundingChunkIndices")
        for support in (metadata.get("groundingSupports") or [])
    )


def extract_search_entry_point(response: dict) -> str:
    candidates = response.get("candidates") or []
    if not candidates:
        return ""
    metadata = candidates[0].get("groundingMetadata") or {}
    entry_point = metadata.get("searchEntryPoint") or {}
    return str(entry_point.get("renderedContent") or "")


def extract_search_queries(response: dict) -> list[str]:
    candidates = response.get("candidates") or []
    if not candidates:
        return []
    metadata = candidates[0].get("groundingMetadata") or {}
    return [str(query) for query in (metadata.get("webSearchQueries") or []) if query]
