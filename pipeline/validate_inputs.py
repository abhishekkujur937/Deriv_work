"""Schema validation for tickets and KB articles. Bad tickets are flagged, never dropped silently."""
from __future__ import annotations

from datetime import datetime

TICKET_FIELDS = ["ticket_id", "created_at", "channel", "language", "customer_tier",
                 "subject", "message", "attachments", "metadata"]
KB_FIELDS = ["article_id", "title", "category", "tags", "content", "safe_for_ai"]


class FatalInputError(Exception):
    """A file-level problem that makes the run impossible."""


def parse_iso(value: object) -> datetime | None:
    """Parse an ISO-8601 string (accepting a trailing Z), else None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def validate_tickets(raw: object) -> tuple[list[dict], list[dict]]:
    """Return (tickets with valid/validation_errors/warnings, issues list)."""
    if not isinstance(raw, list):
        raise FatalInputError("tickets file must contain a JSON list")
    tickets: list[dict] = []
    issues: list[dict] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            item = {"message": ""}
            errors = ["ticket is not a JSON object"]
        else:
            item = dict(item)
            errors = []
        warnings: list[str] = []
        tid = item.get("ticket_id")
        if not isinstance(tid, str) or not tid.strip():
            errors.append("missing ticket_id")
            tid = f"__missing_id_{idx}"
            item["ticket_id"] = tid
        if tid in seen:
            issues.append({"ticket_id": tid, "index": idx, "level": "error",
                           "errors": ["duplicate ticket_id; later occurrence dropped"]})
            continue
        seen.add(tid)
        for field in TICKET_FIELDS:
            if field not in item and field not in ("attachments", "metadata", "ticket_id"):
                errors.append(f"missing field: {field}")
        if parse_iso(item.get("created_at")) is None:
            errors.append("created_at is not valid ISO-8601")
        msg = item.get("message")
        if not isinstance(msg, str) or not msg.strip():
            errors.append("message is empty")
        lang = item.get("language")
        if not isinstance(lang, str) or not lang.strip():
            errors.append("language is missing")
        if not isinstance(item.get("attachments"), list):
            warnings.append("attachments missing or not a list; defaulted to []")
            item["attachments"] = []
        if not isinstance(item.get("metadata"), dict):
            warnings.append("metadata missing or not a dict; defaulted to {}")
            item["metadata"] = {}
        for field in ("subject", "message", "channel", "customer_tier", "language"):
            if not isinstance(item.get(field), str):
                item[field] = "" if item.get(field) is None else str(item.get(field))
        item["valid"] = not errors
        item["validation_errors"] = errors
        item["validation_warnings"] = warnings
        if errors or warnings:
            issues.append({"ticket_id": tid, "index": idx, "level": "error" if errors else "warning",
                           "errors": errors + warnings})
        tickets.append(item)
    return tickets, issues


def validate_kb(raw: object) -> tuple[list[dict], list[dict]]:
    """Return (usable KB articles, issues). Articles with bad schema are excluded."""
    if not isinstance(raw, list):
        raise FatalInputError("kb file must contain a JSON list")
    articles: list[dict] = []
    issues: list[dict] = []
    seen: set[str] = set()
    for idx, art in enumerate(raw):
        errors: list[str] = []
        if not isinstance(art, dict):
            issues.append({"index": idx, "level": "error", "errors": ["article is not a JSON object"]})
            continue
        aid = art.get("article_id")
        if not isinstance(aid, str) or not aid.strip():
            errors.append("missing article_id")
        elif aid in seen:
            errors.append("duplicate article_id")
        for field in KB_FIELDS:
            if field not in art:
                errors.append(f"missing field: {field}")
        if not isinstance(art.get("tags"), list):
            errors.append("tags must be a list")
        if not isinstance(art.get("content"), str) or not art.get("content", "").strip():
            errors.append("content is empty")
        if not isinstance(art.get("safe_for_ai"), bool):
            errors.append("safe_for_ai must be a bool")
        if errors:
            issues.append({"article_id": aid, "index": idx, "level": "error", "errors": errors})
            continue
        seen.add(aid)
        articles.append(art)
    return articles, issues


def forced_route_for_invalid(ticket: dict) -> str:
    """Route for an invalid ticket: HUMAN_REVIEW if only the date is bad, else INSUFFICIENT_CONTEXT."""
    errs = ticket.get("validation_errors", [])
    has_message = bool(str(ticket.get("message", "")).strip())
    only_date = bool(errs) and all("created_at" in e for e in errs)
    return "HUMAN_REVIEW" if has_message and only_date else "INSUFFICIENT_CONTEXT"
