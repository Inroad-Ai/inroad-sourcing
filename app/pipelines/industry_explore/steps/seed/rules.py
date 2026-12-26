"""Pure rules for seeding a new industry: the searches to run, and how a
search result or a Wikidata row becomes a company lead. No model: a result is
kept only when its own host could be a company site and its title is not a
list or an article."""

from __future__ import annotations

import csv
import io
import re
from urllib.parse import urlencode, urlsplit

from app.domain.olostep import SearchHit
from app.domain.register_discovery import RegisterEntry, RegisterSource, company_host
from app.pipelines.industry_explore.core.industry_list import Industry

# Sites that write about companies rather than being one.
_NOT_COMPANIES = (
    "wikipedia.org",
    "wikidata.org",
    "linkedin.com",
    "crunchbase.com",
    "youtube.com",
    "medium.com",
    "reddit.com",
    "quora.com",
    "forbes.com",
    "techcrunch.com",
    "bloomberg.com",
    "reuters.com",
    "businessinsider.com",
    "cnbc.com",
    "nytimes.com",
    "glassdoor.com",
    "indeed.com",
    "g2.com",
    "capterra.com",
    "clutch.co",
    "f6s.com",
    "tracxn.com",
    "cbinsights.com",
    "pitchbook.com",
    "zoominfo.com",
    "dnb.com",
    "builtin.com",
    "angel.co",
    "wellfound.com",
    "producthunt.com",
    "facebook.com",
    "instagram.com",
    "x.com",
    "twitter.com",
    "tiktok.com",
    "pinterest.com",
    "github.com",
    "amazon.com",
    "alibaba.com",
    "made-in-china.com",
    "yelp.com",
    "statista.com",
    "ibisworld.com",
    "investopedia.com",
    "britannica.com",
    "yahoo.com",
    "google.com",
    "apple.com",
    "seekingalpha.com",
    "glossary",
    "techinasia.com",
    "fibre2fashion.com",
    "textileworld.com",
    "just-style.com",
    "businesswire.com",
    "prnewswire.com",
    "globenewswire.com",
    "europages",
    "kompass.com",
    "yellowpages",
    "thomasnet.com",
    "indiamart.com",
    "tradeindia.com",
    "rocketreach.co",
    "startus-insights.com",
    "inven.ai",
    "finsmes.com",
    "ycombinator.com",
    "thesaasnews.com",
    "marketcap.company",
    "companydata.com",
    "naukri.com",
    "6wresearch.com",
    "manufacturingdigital.com",
    "builtinindustrial.com",
    "owler.com",
    "craft.co",
    "apollo.io",
    "lusha.com",
    "signalhire.com",
    "datanyze.com",
)
_NOT_COMPANY_ENDINGS = (".gov", ".edu", ".mil", ".int", ".gov.uk", ".ac.uk", ".edu.au")
# Titles of lists, guides and news, not of a company's own page.
_ARTICLE_TITLE = re.compile(
    r"\b(top|best|largest|biggest|leading)\s+\d+\b|\blist of\b"
    r"|\b\d[\d,]*\s+(companies|startups|brands|manufacturers|suppliers)\b"
    r"|\b(companies|startups|manufacturers) (in|to know|to watch)\b"
    r"|\b(market size|what is|how to|press release|announced)\b",
    re.IGNORECASE,
)
# Paths of articles, listings and profiles rather than a company's own pages.
_ARTICLE_PATH = re.compile(
    r"/(news|blog|blogs|press|press-releases?|articles?|top-lists?|lists?|category|showroom)\b",
    re.IGNORECASE,
)
_TITLE_SPLIT = re.compile(r"\s*:\s+|\s+[|\-–—·]\s+")
_GENERIC_TITLES = {
    "home",
    "homepage",
    "welcome",
    "official site",
    "official website",
    "about",
    "about us",
    "contact",
    "contact us",
    "our story",
    "company",
    "who we are",
}
# A title part that names a kind of business rather than the business.
_KIND_WORDS = re.compile(
    r"\b(company|companies|manufacturer|manufacturers|suppliers|services|solutions)\b", re.I
)
# Words too broad to pick a Wikidata industry by themselves.
_BROAD = {
    "tech",
    "technology",
    "technologies",
    "company",
    "companies",
    "industry",
    "services",
    "service",
    "products",
    "product",
    "solutions",
    "systems",
    "software",
    "management",
    "business",
    "digital",
    "online",
    "global",
    "other",
    "general",
    "design",
    "and",
    "the",
    "manufacturing",
    "manufacturer",
    "industrial",
    "production",
    "retail",
    "wholesale",
}
MAX_QUERY_WORDS = 12
QLEVER_HOST = "qlever.dev"
QLEVER_URL = f"https://{QLEVER_HOST}/api/wikidata"


def search_queries(industry: Industry, *, limit: int) -> list[str]:
    """The industry's own name first, then one per sub-industry."""
    # "official website" ranks companies' own sites over lists and news
    # (measured: about 10 of 12 results, against 2 of 12 for "X companies").
    names = [industry.name, *(sub.name for sub in industry.sub_industries)]
    place = industry.location
    queries = [
        f"{name} company official website"
        if not place or name == industry.name
        else f"{name} company in {place} official website"
        for name in names
    ]
    seen: list[str] = []
    for q in queries:
        if q.lower() not in (s.lower() for s in seen):
            seen.append(q)
    return seen[:limit]


def _blocked(host: str) -> bool:
    if host.endswith(_NOT_COMPANY_ENDINGS):
        return True
    return any(host == b or host.endswith("." + b) or b in host for b in _NOT_COMPANIES)


def _letters(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _name(title: str | None, host: str) -> str:
    """The title part that matches the site's own name, else the site's name."""
    label = host.split(".")[0]
    parts = [p.strip() for p in _TITLE_SPLIT.split(title or "") if p.strip()]
    for part in parts:
        key = _letters(part)
        if key and (key in _letters(label) or _letters(label) in key) and len(part) <= 60:
            return label[:1].upper() + label[1:] if "." in part else part
    for part in parts:
        if (
            part.lower() not in _GENERIC_TITLES
            and not _KIND_WORDS.search(part)
            and len(part.split()) <= 4
        ):
            return part
    return label[:1].upper() + label[1:]


def lead_from_hit(industry: Industry, hit: SearchHit, query: str) -> RegisterEntry | None:
    """A search result as a lead, or None when it is not a company's own page."""
    host = company_host(hit.url)
    if host is None or _blocked(host):
        return None
    if hit.title and _ARTICLE_TITLE.search(hit.title):
        return None
    path = urlsplit(hit.url).path
    if _ARTICLE_PATH.search(path):
        return None
    if path.count("/") > 3:
        return None  # deep pages are articles and product listings, not the company
    return RegisterEntry(
        source=RegisterSource.OLOSTEP_INDUSTRY,
        external_id=f"{industry.slug}:{host}",
        company_name=_name(hit.title, host),
        country="",
        industry_hint=industry.name,
        raw_data={
            "description": hit.description,
            "title": hit.title,
            "url": hit.url,
            "query": query,
        },
        domain=host,
    )


def leads_from_hits(
    industry: Industry, results: list[tuple[str, list[SearchHit]]]
) -> list[RegisterEntry]:
    """One lead per company host across every search, first seen wins."""
    found: dict[str, RegisterEntry] = {}
    for query, hits in results:
        for hit in hits:
            lead = lead_from_hit(industry, hit, query)
            if lead is not None and lead.domain:
                found.setdefault(lead.domain, lead)
    return list(found.values())


def industry_words(industry: Industry) -> list[str]:
    """Words to find the industry in Wikidata's own industry labels."""
    words: list[str] = []
    place = set(re.findall(r"[a-z]+", (industry.location or "").lower())) | {"in"}
    for text in (industry.name, *(sub.name for sub in industry.sub_industries)):
        for word in re.findall(r"[a-z]+", text.lower()):
            if industry.location and word in place:
                continue
            stem = word[:-1] if word.endswith("s") and len(word) > 4 else word
            if len(stem) >= 4 and stem not in _BROAD and stem not in words:
                words.append(stem)
    return words[:MAX_QUERY_WORDS]


def wikidata_query(words: list[str], *, limit: int, country: str | None = None) -> str:
    pattern = "|".join(re.escape(w) for w in words)
    # A typed place goes into the query only as a plain-letters label.
    place = re.sub(r"[^A-Za-z .'-]", "", country or "").replace("'", "\\'")
    within = f'?item wdt:P17 ?home . ?home rdfs:label "{place}"@en .' if place else ""
    return f"""PREFIX wd: <http://www.wikidata.org/entity/>
PREFIX wdt: <http://www.wikidata.org/prop/direct/>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
SELECT ?item (SAMPLE(?nm) AS ?name) (SAMPLE(?w) AS ?website)
  (SAMPLE(?il) AS ?industry) (SAMPLE(?iso) AS ?country)
WHERE {{
  {{ SELECT DISTINCT ?ind ?il WHERE {{
      {{ SELECT DISTINCT ?ind WHERE {{ ?any wdt:P452 ?ind }} }}
      ?ind rdfs:label ?il FILTER(LANG(?il) = "en" && STRLEN(?il) <= 60
        && REGEX(?il, "\\\\b({pattern})", "i"))
  }} }}
  ?item wdt:P452 ?ind .
  ?item wdt:P856 ?w .
  ?item rdfs:label ?nm FILTER(LANG(?nm) = "en")
  {within}
  MINUS {{ ?item wdt:P576 ?dissolved }}
  OPTIONAL {{ ?item wdt:P17 ?c . ?c wdt:P297 ?iso }}
}} GROUP BY ?item LIMIT {limit}"""


def wikidata_url(words: list[str], *, limit: int, country: str | None = None) -> str:
    query = urlencode(
        {"query": wikidata_query(words, limit=limit, country=country), "action": "csv_export"}
    )
    return f"{QLEVER_URL}?{query}"


def leads_from_wikidata(industry: Industry, body: bytes) -> list[RegisterEntry]:
    rows = list(csv.DictReader(io.StringIO(body.decode("utf-8", errors="replace"))))
    found: dict[str, RegisterEntry] = {}
    for row in rows:
        qid = (row.get("item") or "").rsplit("/", 1)[-1].strip()
        name = (row.get("name") or "").strip()
        host = company_host((row.get("website") or "").strip())
        if not qid.startswith("Q") or not name or host is None or _blocked(host):
            continue
        label = (row.get("industry") or "").strip()
        found.setdefault(
            host,
            RegisterEntry(
                source=RegisterSource.WIKIDATA_INDUSTRY,
                external_id=f"{industry.slug}:{qid}",
                company_name=name[:200],
                country=(row.get("country") or "").strip()[:2],
                industry_hint=f"{industry.name}; {label}" if label else industry.name,
                raw_data={"wikidata": qid, "wikidata_industry": label},
                domain=host,
            ),
        )
    return list(found.values())
