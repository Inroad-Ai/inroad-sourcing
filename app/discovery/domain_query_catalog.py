"""The hand-written Discover query catalog. Static: edit and deploy.

Filter keys: industry, country (ISO), city, region (e.g. EU), signal, days,
source (register source), role_keyword, workplace, visa, threshold."""

from __future__ import annotations

from app.domain.domain_query import DomainQuery, QueryCategory

_IL = QueryCategory.INDUSTRY_LOCATION
_SIGNAL = QueryCategory.SIGNAL
_ROLE = QueryCategory.ROLE
_VISA = QueryCategory.VISA_SPONSOR

_CATALOG: tuple[DomainQuery, ...] = (
    DomainQuery(
        "ai-amsterdam",
        "AI companies in Amsterdam",
        _IL,
        {"industry": "ai", "country": "NL", "city": "Amsterdam"},
    ),
    DomainQuery(
        "fintech-london",
        "Fintech startups in London",
        _IL,
        {"industry": "fintech", "country": "GB", "city": "London"},
    ),
    DomainQuery(
        "saas-berlin",
        "SaaS companies in Berlin",
        _IL,
        {"industry": "saas", "country": "DE", "city": "Berlin"},
    ),
    DomainQuery(
        "devtools-san-francisco",
        "Developer tools in San Francisco",
        _IL,
        {"industry": "developer_tools", "country": "US", "city": "San Francisco"},
    ),
    DomainQuery(
        "cybersecurity-dublin",
        "Cybersecurity companies in Dublin",
        _IL,
        {"industry": "cybersecurity", "country": "IE", "city": "Dublin"},
    ),
    DomainQuery(
        "healthtech-singapore",
        "Healthtech companies in Singapore",
        _IL,
        {"industry": "healthtech", "country": "SG", "city": "Singapore"},
    ),
    DomainQuery(
        "climate-tech-stockholm",
        "Climate tech companies in Stockholm",
        _IL,
        {"industry": "climate_tech", "country": "SE", "city": "Stockholm"},
    ),
    DomainQuery(
        "robotics-toronto",
        "Robotics companies in Toronto",
        _IL,
        {"industry": "robotics", "country": "CA", "city": "Toronto"},
    ),
    DomainQuery(
        "ecommerce-paris",
        "E-commerce companies in Paris",
        _IL,
        {"industry": "ecommerce", "country": "FR", "city": "Paris"},
    ),
    DomainQuery(
        "blockchain-zurich",
        "Blockchain companies in Zurich",
        _IL,
        {"industry": "blockchain", "country": "CH", "city": "Zurich"},
    ),
    DomainQuery(
        "software-bangalore",
        "Software companies in Bangalore",
        _IL,
        {"industry": "software", "country": "IN", "city": "Bangalore"},
    ),
    DomainQuery(
        "tech-tel-aviv",
        "Tech startups in Tel Aviv",
        _IL,
        {"industry": "tech", "country": "IL", "city": "Tel Aviv"},
    ),
    DomainQuery(
        "recently-funded",
        "Recently funded startups",
        _SIGNAL,
        {"signal": "funding_recent", "days": 90},
    ),
    DomainQuery(
        "first-engineer",
        "Companies hiring their first engineer",
        _SIGNAL,
        {"signal": "first_engineer"},
    ),
    DomainQuery(
        "fast-growing-teams",
        "Fast-growing teams (10+ open jobs)",
        _SIGNAL,
        {"signal": "open_jobs", "threshold": 10},
    ),
    DomainQuery(
        "new-sec-form-d",
        "US startups that just filed to raise funding",
        _SIGNAL,
        {"source": "sec_edgar", "days": 90},
    ),
    DomainQuery(
        "new-jobs-this-week",
        "Companies with new job postings this week",
        _SIGNAL,
        {"signal": "new_jobs", "days": 7},
    ),
    DomainQuery(
        "found-on-bluesky",
        "Companies recently spotted on Bluesky",
        _SIGNAL,
        {"source": "bluesky", "days": 30},
    ),
    DomainQuery(
        "backend-eu",
        "Backend engineering in the EU",
        _ROLE,
        {"role_keyword": "backend", "region": "EU"},
    ),
    DomainQuery(
        "product-design-remote",
        "Product design roles, remote",
        _ROLE,
        {"role_keyword": "product design", "workplace": "remote"},
    ),
    DomainQuery(
        "machine-learning-uk",
        "Machine learning roles in the UK",
        _ROLE,
        {"role_keyword": "machine learning", "country": "GB"},
    ),
    DomainQuery(
        "frontend-us",
        "Frontend developer roles in the US",
        _ROLE,
        {"role_keyword": "frontend", "country": "US"},
    ),
    DomainQuery(
        "devops-germany",
        "DevOps engineer roles in Germany",
        _ROLE,
        {"role_keyword": "devops", "country": "DE"},
    ),
    DomainQuery(
        "data-engineer-netherlands",
        "Data engineer roles in the Netherlands",
        _ROLE,
        {"role_keyword": "data engineer", "country": "NL"},
    ),
    DomainQuery(
        "uk-sponsors-engineers",
        "UK visa sponsors hiring engineers",
        _VISA,
        {"visa": "uk_sponsor", "role_keyword": "engineer"},
    ),
    DomainQuery(
        "nl-sponsors-tech",
        "Netherlands visa sponsors hiring in tech",
        _VISA,
        {"visa": "nl_sponsor", "industry": "tech"},
    ),
    DomainQuery(
        "uk-sponsors-data",
        "UK visa sponsors hiring data roles",
        _VISA,
        {"visa": "uk_sponsor", "role_keyword": "data"},
    ),
    DomainQuery(
        "nl-sponsors-developers",
        "Netherlands visa sponsors hiring developers",
        _VISA,
        {"visa": "nl_sponsor", "role_keyword": "developer"},
    ),
)

_BY_SLUG = {q.slug: q for q in _CATALOG}


def get_catalog() -> list[DomainQuery]:
    return list(_CATALOG)


def get_by_slug(slug: str) -> DomainQuery | None:
    return _BY_SLUG.get(slug)
