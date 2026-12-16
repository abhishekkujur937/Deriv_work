"""Ticket normalisation and the shared tokenizer."""
from __future__ import annotations

import re

from .validate_inputs import parse_iso

STOPWORDS = {
    "a", "an", "the", "and", "or", "but", "if", "to", "of", "in", "on", "at", "for", "with",
    "is", "are", "was", "were", "be", "been", "it", "its", "this", "that", "i", "me", "my",
    "we", "you", "your", "our", "us", "have", "has", "had", "do", "does", "did", "can",
    "could", "would", "should", "will", "just", "so", "as", "by", "from", "about", "into",
    "than", "then", "there", "their", "they", "them", "he", "she", "his", "her", "am",
    "what", "which", "who", "how", "when", "any", "all", "some", "please", "en", "un", "y",
    "not", "no",
}

TOKEN_RE = re.compile(r"[a-z0-9]+")


def collapse(text: str) -> str:
    """Lowercase and collapse whitespace."""
    return " ".join(text.lower().split())


def tokenize(text: str) -> list[str]:
    """Lowercase alphanumeric tokens with stopwords removed."""
    return [t for t in TOKEN_RE.findall(text.lower()) if t not in STOPWORDS]


def normalise_ticket(t: dict) -> dict:
    """Add derived text and metadata features to one ticket."""
    message = t.get("message", "")
    text_lower = collapse(f"{t.get('subject', '')} {message}")
    meta = t.get("metadata", {})
    dt = parse_iso(t.get("created_at"))
    return {
        "ticket_id": t["ticket_id"],
        "subject": t.get("subject", ""),
        "message": message,
        "text_lower": text_lower,
        "tokens": tokenize(text_lower),
        "text_length": len(message.strip()),
        "word_count": len(message.split()),
        "attachment_count": len(t.get("attachments", [])),
        "attachments": t.get("attachments", []),
        "logged_in": bool(meta.get("logged_in", False)),
        "country": meta.get("country"),
        "tier": t.get("customer_tier", "").lower(),
        "channel": t.get("channel", "").lower(),
        "language": t.get("language", "").strip().lower(),
        "created_at_iso": dt.isoformat() if dt else None,
        "valid": t["valid"],
        "validation_errors": t["validation_errors"],
    }


def normalise(tickets: list[dict]) -> list[dict]:
    """Normalise every ticket."""
    return [normalise_ticket(t) for t in tickets]
