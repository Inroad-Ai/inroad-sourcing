"""Deterministic HTML -> clean text + metadata. No LLM, no ML, no semantic
heuristics beyond tag-structure rules - same "cheap and explainable"
precedent as app/discovery/classifier.py. Uses BeautifulSoup, already a
dependency (app/discovery/homepage_parser.py already imports it for
link/title extraction) - no new dependency for this module."""

from __future__ import annotations

import hashlib
import re

from bs4 import BeautifulSoup, NavigableString, Tag

from app.discovery.scope_policy import classify_scope
from app.discovery.url_normalizer import normalize, resolve
from app.domain.website_crawl import CleanDocument, CrawlPolicy, FetchedDocument
from app.domain.website_discovery import SiteScope

_NOISE_TAGS = ("script", "style", "noscript", "svg", "template")

# Block-level tags whose own direct text is emitted as one unit. A nested
# block tag inside another (e.g. <li>Item <p>nested</p></li>) is NOT
# re-descended into for text purposes at the ancestor's level - it is
# visited and emitted in its own right during the same depth-first walk,
# so its text appears exactly once, never duplicated at both the ancestor
# and the nested tag.
_BLOCK_TAGS = {
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "p",
    "li",
    "td",
    "th",
    "blockquote",
}


def clean(doc: FetchedDocument, *, policy: CrawlPolicy, root_hostname: str) -> CleanDocument:
    raw_content_hash = hashlib.sha256(doc.raw_body).hexdigest()
    html = doc.raw_body.decode("utf-8", errors="replace")
    soup = BeautifulSoup(html, "html.parser")

    for tag in soup.find_all(_NOISE_TAGS):
        tag.decompose()

    title = _extract_title(soup)
    description = _extract_meta_description(soup)
    language = _extract_language(soup)
    canonical_url = _extract_canonical(soup, base_url=doc.final_url)
    metadata = _extract_metadata(soup, base_url=doc.final_url)

    blocks = _extract_structured_text(soup)
    normalized_text = "\n".join(block for block in blocks if block)

    original_clean_text_length = len(normalized_text)
    clean_content_hash = hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()

    truncated = original_clean_text_length > policy.max_clean_text_chars
    clean_text = normalized_text[: policy.max_clean_text_chars] if truncated else normalized_text

    return CleanDocument(
        url=doc.url,
        final_url=doc.final_url,
        normalized_url=doc.normalized_url,
        canonical_url=canonical_url,
        page_type=doc.page_type,
        depth=doc.depth,
        http_status=doc.status_code,
        content_type=doc.content_type,
        fetched_at=doc.fetched_at,
        raw_size_bytes=doc.raw_size_bytes,
        etag=doc.etag,
        last_modified=doc.last_modified,
        raw_content_hash=raw_content_hash,
        clean_content_hash=clean_content_hash,
        clean_text=clean_text,
        clean_text_length=len(clean_text),
        original_clean_text_length=original_clean_text_length,
        truncated=truncated,
        title=title,
        description=description,
        language=language,
        parent_url=doc.parent_url,
        metadata=metadata,
    )


def _extract_title(soup: BeautifulSoup) -> str | None:
    if soup.title and soup.title.string:
        return soup.title.string.strip() or None
    return None


def _extract_meta_description(soup: BeautifulSoup) -> str | None:
    tag = soup.find("meta", attrs={"name": "description"})
    if tag is None:
        return None
    content = tag.get("content")
    return content.strip() or None if isinstance(content, str) else None


def _extract_language(soup: BeautifulSoup) -> str | None:
    html_tag = soup.find("html")
    if html_tag is None:
        return None
    lang = html_tag.get("lang")
    return lang.strip() or None if isinstance(lang, str) else None


def _extract_canonical(soup: BeautifulSoup, *, base_url: str) -> str | None:
    """<link rel="canonical"> is untrusted, attacker/publisher-controlled
    input - recorded as-is for provenance, never used to redirect
    scope/fetch decisions. If its scope resolves to anything but
    ROOT_SITE, the caller (WebsiteCrawlService) emits a
    CrawlWarning(CANONICAL_OUT_OF_SCOPE); this function never raises or
    "corrects" it."""
    link = soup.find("link", rel="canonical", href=True)
    if link is None:
        return None
    href = link.get("href")
    if not isinstance(href, str) or not href.strip():
        return None
    absolute = resolve(base_url, href.strip())
    try:
        normalize(absolute)
    except Exception:  # noqa: BLE001 - an unparseable canonical is just dropped
        return None
    return absolute


def canonical_out_of_scope(canonical_url: str | None, *, root_hostname: str) -> bool:
    """True if canonical_url is present and resolves to a scope other than
    ROOT_SITE. Exposed as a standalone helper so WebsiteCrawlService can
    decide whether to emit a CrawlWarning without ContentCleaner itself
    reaching into warning-construction concerns."""
    if canonical_url is None:
        return False
    return classify_scope(canonical_url, root_hostname=root_hostname) != SiteScope.ROOT_SITE


def _extract_metadata(soup: BeautifulSoup, *, base_url: str) -> dict:
    metadata: dict = {}
    icon = _extract_icon(soup, base_url=base_url)
    if icon:
        metadata["icon"] = icon

    og_fields = {
        "og:title": "og_title",
        "og:description": "og_description",
        "og:image": "og_image",
        "og:site_name": "og_site_name",
    }
    for property_name, key in og_fields.items():
        tag = soup.find("meta", property=property_name)
        if tag is not None:
            content = tag.get("content")
            if isinstance(content, str) and content.strip():
                metadata[key] = content.strip()

    headings = []
    for level in ("h1", "h2", "h3"):
        for heading in soup.find_all(level):
            text = heading.get_text(strip=True)
            if text:
                headings.append({"level": level, "text": text})
    if headings:
        metadata["headings"] = headings

    return metadata


# Square and large first: an apple-touch-icon is a clean logo, a favicon is
# 16-32 px. og:image is left out on purpose, it is usually a wide banner.
_ICON_RELS = ("apple-touch-icon", "apple-touch-icon-precomposed", "icon", "shortcut icon")


def _extract_icon(soup: BeautifulSoup, *, base_url: str) -> str | None:
    """The site's own icon as an absolute https URL, or None. Stored as data
    for the browser to show, never fetched here."""
    links = soup.find_all("link", href=True)
    for rel in _ICON_RELS:
        candidates = [
            link
            for link in links
            if " ".join(link.get("rel") or []).lower() == rel and isinstance(link.get("href"), str)
        ]
        for link in sorted(candidates, key=_icon_size, reverse=True):
            href = link.get("href")
            if not isinstance(href, str):
                continue
            url = resolve(base_url, href.strip())
            if url.startswith("https://"):
                return url
    return None


def _icon_size(link: Tag) -> int:
    """ "180x180" is 180; unknown sizes rank last."""
    sizes = link.get("sizes")
    text = " ".join(sizes) if isinstance(sizes, list) else str(sizes or "")
    widths = [int(w) for w in re.findall(r"(\d+)x\d+", text)]
    return max(widths, default=0)


def _extract_structured_text(soup: BeautifulSoup) -> list[str]:
    """Depth-first walk emitting each block-level tag's own text exactly
    once. When a block tag is encountered, its direct text (including
    inline descendants like <a>/<span>/<strong>, but EXCLUDING any nested
    block-level descendant) is emitted as one unit, and the walk continues
    into children to find further block tags - without re-emitting text
    already captured at this level. This prevents the classic
    find_all(block_tags) bug where an outer tag's get_text() AND a nested
    block tag's get_text() both contribute the same words twice."""
    body = soup.body or soup
    blocks: list[str] = []
    _walk(body, blocks)
    return blocks


def _walk(node: Tag, blocks: list[str]) -> None:
    for child in node.children:
        if isinstance(child, NavigableString):
            continue
        if not isinstance(child, Tag):
            continue
        if child.name in _BLOCK_TAGS:
            text = _own_text(child)
            if text:
                blocks.append(text)
            # Continue walking inside this block for any further NESTED
            # block tags (e.g. <li>Item <p>nested</p></li>) - _own_text
            # already excluded their text above, so this never duplicates.
            _walk(child, blocks)
        else:
            _walk(child, blocks)


def _own_text(tag: Tag) -> str:
    """This tag's own text, including inline descendants, but excluding
    any nested block-level descendant's text (that gets emitted
    separately, in document order, by the outer _walk recursion)."""
    parts: list[str] = []
    for descendant in tag.children:
        if isinstance(descendant, NavigableString):
            parts.append(str(descendant))
        elif isinstance(descendant, Tag):
            if descendant.name in _BLOCK_TAGS:
                continue
            parts.append(descendant.get_text(separator=" "))
    text = " ".join(parts)
    return " ".join(text.split())
