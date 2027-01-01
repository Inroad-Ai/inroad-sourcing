"""Plain words for the failure codes sourcing stores. The stored code stays in
the answer; a code missing here is shown as its own words."""

from __future__ import annotations

from typing import Any

TEXTS = {
    # Reading a website or an API.
    "timeout": "The site took too long to answer.",
    "connect_timeout": "The site took too long to accept the connection.",
    "read_timeout": "The site took too long to answer.",
    "network_error": "The site could not be reached (no such address, or the connection dropped).",
    "dns_failure": "The address could not be reached (no such site, or the connection dropped).",
    "not_found": "The page does not exist on the site (404).",
    "rate_limited": "The source refused us for asking too often (429).",
    "provider_unavailable": "The source was down or returned a server error.",
    "unexpected_status": "The site answered with an error page.",
    "redirect_rejected": "The site sent us to another website, which we do not follow.",
    "too_many_redirects": "The site kept redirecting without ever showing a page.",
    "response_too_large": "The page was larger than we allow.",
    "unsupported_content": "The site returned something that is not a readable page.",
    "malformed_content": "The page could not be understood.",
    "malformed_html": "The page could not be understood.",
    "unsafe_url": "The address is not safe to open, so it was not read.",
    "invalid_url": "The address is not valid.",
    "robots_disallowed": "The site's robots.txt does not allow us to read it.",
    "robots_unavailable": "The site's robots.txt could not be read, so the site was left alone.",
    # Our own limits.
    "rate_gate_unavailable": "Our own rate limiter was not available, so nothing was asked.",
    "budget_exhausted": "The run used all the requests it is allowed.",
    "request_limit_reached": "The run used all the requests it is allowed.",
    "deadline_exceeded": "The run reached its time limit before it finished.",
    "item_limit_reached": "There was more to read than one run is allowed.",
    "quota_used_up": "The source's request quota is used up for now.",
    "missing_key": "The API key for this source is not set.",
    "unreadable_answer": "The source answered, but not in the form we expect.",
    "ambiguous_identity": "The company name is too common to search news for safely.",
    "identity_unavailable": "The company's own website could not be confirmed.",
    "recently_collected": "It was collected recently, so it was not read again.",
    "suppression_unavailable": "The do-not-collect list could not be checked, so nothing was read.",
    # Saving.
    "persist_failed": "It was read, but saving it to the database failed.",
    "persistence_failed": "It was read, but saving it to the database failed.",
    "lock_timeout": "Saving waited too long for the database.",
    "statement_timeout": "Saving took too long in the database.",
    "connection_error": "The database connection was lost.",
    "database_error": "The database refused the save.",
    # Whole runs.
    "collection_failed": "No source could be read for these companies.",
    "collection_in_progress": "Another run was already reading the same company.",
    "collection_disabled": "Collection is switched off.",
    "no_providers_enabled": "Every source for this work is switched off.",
    "discovery_disabled": "Company discovery is switched off.",
    "dispatch_failed": "The job could not be put in the queue.",
    "run_abandoned": "The worker stopped on this run again and again, so it was given up.",
    "stopped": "It was stopped before it finished.",
    "unexpected_error": "Something broke in our own code. The worker log has the details.",
    # Investor portfolio pages.
    "investor_blocked": "The investor's robots.txt does not allow us to read its portfolio.",
    "investor_suspect": "Far fewer companies than last time, so the result was not trusted.",
    "investor_failed": "The investor's portfolio page could not be read.",
}


def reason_text(code: str) -> str:
    if code in TEXTS:
        return TEXTS[code]
    if code.startswith("http_"):
        return f"The source answered with error {code.removeprefix('http_')}."
    if "_" not in code and code[:1].isupper():  # an exception's class name
        return f"Something broke in our own code ({code}). The worker log has the details."
    words = code.replace("_", " ")
    return f"{words[:1].upper()}{words[1:]}."


def with_text(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**row, "text": reason_text(row["code"])} for row in rows]
