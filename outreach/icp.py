"""ICP classification helpers (title tier, vertical, region, company type, timezone)."""
from __future__ import annotations

import re
from functools import lru_cache

from .models import Lead, norm_company
from .profile import (
    AUDIENCES, EXCLUDED_COMPANIES, INDIA_MARKERS, MODE_GOALS, REJECT_TITLES, RELEVANT_FUNCTIONS, RESEARCH_MARKERS,
    SENDER, TIER1_BRANDS, TITLE_GLOSSARY, TITLES_TIER_A, TITLES_TIER_B, TITLES_TIER_C, VERTICALS, Audience, ProofPoint,
)


@lru_cache(maxsize=512)
def _rx(term: str) -> re.Pattern:
    return re.compile(r"(?<![a-z])" + re.escape(term.strip()) + r"(?![a-z])", re.I)


def _has(text: str, terms) -> str:
    for t in terms:
        if _rx(t).search(text):
            return t
    return ""


def title_tier(title: str) -> tuple[str | None, str]:
    """('A'|'B'|'C'|None, reason)."""
    t = " " + (title or "").lower().replace("product owner", "product manager") + " "
    if not title or not title.strip():
        return None, "missing title"
    if bad := _has(t, REJECT_TITLES):
        return None, f"rejected title term '{bad.strip()}'"
    best: tuple[str, str] | None = None
    for tier, terms in (("A", TITLES_TIER_A), ("B", TITLES_TIER_B), ("C", TITLES_TIER_C)):
        if hit := _has(t, terms):
            best = (tier, f"title matches tier {tier} ('{hit}')")
            break
    for role, (tier, alts) in TITLE_GLOSSARY.items():
        if (best is None or tier < best[0]) and (hit := _has(t, alts)):
            best = (tier, f"title matches tier {tier} ('{hit}' = {role})")
    return best if best else (None, "title outside target seniority")


def canonical_role(title: str) -> str:
    """Glossary role a title maps to ('' if none), e.g. 'Brand Head' -> 'Head of Brand / Marketing'."""
    t = " " + (title or "").lower() + " "
    return next((role for role, (_, alts) in TITLE_GLOSSARY.items() if _has(t, alts)), "")


def function_relevance(title: str, departments: str = "") -> str:
    return _has(f"{title} {departments}".lower(), RELEVANT_FUNCTIONS)


def detect_vertical(lead: Lead) -> str:
    if lead.vertical and lead.vertical in VERTICALS:
        return lead.vertical
    blob = " ".join([lead.company.industry, " ".join(lead.company.keywords[:40]), lead.company.description,
                     lead.company.name, lead.person.title]).lower()
    best, best_hits = "", 0
    for vid, v in VERTICALS.items():
        hits = sum(1 for k in v["keywords"] if _rx(k).search(blob))
        if hits > best_hits:
            best, best_hits = vid, hits
    return best


@lru_cache(maxsize=1024)
def _kw_rx(term: str) -> re.Pattern:
    return re.compile(r"(?<![a-z])" + re.escape(term.strip()) + r"(?:s|es)?(?![a-z])", re.I)


def company_evidence(lead: Lead) -> str:
    """What we actually know about the company. Deliberately excludes `lead.vertical`, which for searched
    leads is only the query that found them, and the person's title."""
    facts = lead.dossier.verified_facts() if lead.dossier else []
    return " ".join([lead.company.name, lead.company.industry, " ".join(lead.company.keywords[:40]),
                     lead.company.description] + [f.evidence for f in facts if f.about == "company"]).lower()


def confirmed_vertical(lead: Lead) -> tuple[str, int]:
    """(vertical, keyword hits) supported by evidence about the company; ('', 0) if nothing supports one.
    The vertical the lead was found under wins ties, but needs evidence like any other."""
    blob, name = company_evidence(lead), lead.company.name.lower()
    best, best_hits = "", 0
    for vid, v in VERTICALS.items():
        hits = sum(1 + bool(_kw_rx(k).search(name)) for k in v["keywords"] if _kw_rx(k).search(blob))
        if hits > best_hits or (hits and hits == best_hits and vid == lead.vertical):
            best, best_hits = vid, hits
    return best, best_hits


_DATA_TITLE = re.compile(r"\b(data|analytics|insights?|business intelligence|bi|machine learning|decision science)\b", re.I)
_FOUNDER_TITLE = re.compile(r"\b(co-?founder|founder|founding|(?<!product )owner|proprietor|ceo|chief executive|chief of staff)\b", re.I)
_BRAND_TITLE = re.compile(r"\b(brands?|marketing|cmo|category|growth|d2c|e-?commerce|merchandising)\b", re.I)
_CONSUMER = {"STARTUP_BRANDS", "STARTUP_FOOD", "STARTUP_PRODUCT", "STARTUP_CONSUMER"}


def audience_key(lead: Lead) -> str:
    """Which AUDIENCES entry fits this reader, from their title and evidence about the company."""
    title, vertical = lead.person.title or "", confirmed_vertical(lead)[0]
    if _DATA_TITLE.search(title):
        return "data"
    if vertical in ("PE_VC", "IB"):
        return "investing"
    if vertical == "RESEARCH_ECON":
        return "research"
    if vertical == "CONSULTING" or company_type(lead) == "tier1":
        return "consulting"
    if _FOUNDER_TITLE.search(title):
        return "brand" if vertical in _CONSUMER else "founder"
    if vertical in ("DATA_ANALYTICS", "STARTUP_DATA_AI"):
        return "data"
    if _BRAND_TITLE.search(title):
        return "brand"
    if vertical in _CONSUMER or vertical == "CORP_STRAT" or "strateg" in title.lower():
        return "strategy"
    return "general"


def audience(lead: Lead) -> Audience:
    return AUDIENCES[audience_key(lead)]


def fitted_proofs(lead: Lead) -> list[ProofPoint]:
    """The proof points offered to the writer for this reader, best first."""
    by_key = {p.key: p for p in SENDER.proof_points}
    return [by_key[k] for k in audience(lead).proofs]


def outreach_goal(lead: Lead, mode: str) -> str:
    return MODE_GOALS[mode]["goal"].format(role=audience(lead).role)


def is_excluded_company(lead: Lead) -> bool:
    """Past employers (profile.EXCLUDED_COMPANIES), matched on company name, domain or mailbox."""
    hosts = [lead.company.domain, lead.email.split("@", 1)[-1] if "@" in lead.email else ""]
    toks = set(norm_company(lead.company.name).split()) | {t for h in hosts for t in h.lower().split(".")}
    return any(x in toks for x in EXCLUDED_COMPANIES)


def company_type(lead: Lead) -> str:
    blob = company_evidence(lead)
    if _has(" " + lead.company.name.lower() + " ", TIER1_BRANDS):
        return "tier1"
    if _has(f"{lead.company.name} {lead.company.industry} {lead.company.description}".lower(), RESEARCH_MARKERS):
        return "research"
    if lead.company.funding or re.search(
            r"\bseries [a-e]\b|\bseed[- ](?:round|stage|fund)|pre-seed|venture[- ]backed|raised (?:about |over )?(?:[$₹£€]|rs|inr|us)|"
            r"y combinator|\bstart-?ups?\b|early[- ]stage|\bd2c\b|direct[- ]to[- ]consumer", blob):
        return "startup"
    # A founder-level contact at a company with no big-company markers is a small firm.
    if re.search(r"\b(co-?founder|founder|founding)\b", lead.person.title, re.I) or 0 < (lead.company.employees or 0) <= 200:
        return "startup"
    return "corporate"


REGION_TZ = {
    "IN": "Asia/Kolkata", "UK": "Europe/London", "US": "America/New_York", "US_W": "America/Los_Angeles",
    "SG": "Asia/Singapore", "ME": "Asia/Dubai", "EU": "Europe/Amsterdam", "AU": "Australia/Sydney",
}
_US_STATES = ("alabama", "arizona", "arkansas", "colorado", "connecticut", "florida", "georgia, us", "illinois", "indiana",
              "iowa", "kansas", "kentucky", "louisiana", "maryland", "massachusetts", "michigan", "minnesota", "missouri",
              "nebraska", "new hampshire", "new jersey", "north carolina", "ohio", "oklahoma", "pennsylvania", "tennessee",
              "utah", "virginia", "wisconsin", "dallas", "houston", "austin", "denver", "miami", "philadelphia", "frisco")
_REGION_MARKERS = (
    ("IN", INDIA_MARKERS),
    ("UK", ("united kingdom", "england", "london", "manchester", "edinburgh", "leeds", "scotland")),
    ("US_W", ("san francisco", "bay area", "california", "los angeles", "seattle", "palo alto", "pasadena", "san diego",
              "oregon", "nevada")),
    ("US", ("united states", "new york", "boston", "chicago", "washington", "usa", "texas", "atlanta", "canada", "toronto",
            *_US_STATES)),
    ("SG", ("singapore", "malaysia", "kuala lumpur", "hong kong", "jakarta", "indonesia")),
    ("ME", ("dubai", "abu dhabi", "united arab emirates", "uae", "saudi", "riyadh", "qatar", "doha")),
    ("AU", ("australia", "sydney", "melbourne")),
    ("EU", ("germany", "berlin", "france", "paris", "netherlands", "amsterdam", "switzerland", "zurich",
            "spain", "madrid", "italy", "milan", "ireland", "dublin", "sweden", "stockholm", "denmark", "copenhagen",
            "belgium", "brussels")),
)
# LinkedIn serves member profiles on their country's subdomain (in.linkedin.com); "www" says nothing.
_LINKEDIN_CC = {"in": "IN", "uk": "UK", "ie": "UK", "sg": "SG", "my": "SG", "hk": "SG", "ae": "ME", "sa": "ME", "qa": "ME",
                "au": "AU", "nz": "AU", "ca": "US", "de": "EU", "fr": "EU", "nl": "EU", "ch": "EU", "it": "EU", "es": "EU",
                "se": "EU", "dk": "EU", "be": "EU"}
_TLD = ((".in", "IN"), (".uk", "UK"), (".sg", "SG"), (".ae", "ME"), (".au", "AU"), (".de", "EU"), (".fr", "EU"), (".nl", "EU"))


def detect_region(location: str) -> str:
    loc = " " + (location or "").lower() + " "
    for region, markers in _REGION_MARKERS:
        if _has(loc, markers):
            return region
    if "remote" in loc:
        return "REMOTE"
    return "OTHER"


def infer_region(location: str = "", linkedin_url: str = "", domain: str = "") -> str:
    """Region from evidence about the person, never from the city a search query asked for.
    'OTHER' means unknown: see mailer.in_send_window for when those are sent."""
    region = detect_region(location)
    if region in REGION_TZ:
        return region
    m = re.search(r"//([a-z]{2})\.linkedin\.com", linkedin_url or "", re.I)
    if m and m.group(1).lower() in _LINKEDIN_CC:
        return _LINKEDIN_CC[m.group(1).lower()]
    return next((r for tld, r in _TLD if (domain or "").lower().endswith(tld)), region)


def region_from_company(lead: Lead) -> str:
    """For someone whose own location is unknown: a small firm's own name or website naming exactly one
    region. '' for big firms (their people are anywhere) or mixed evidence. Needs the dossier."""
    name = lead.company.name.lower()
    if re.search(r"\b(pvt|private limited|india)\b", name):
        return "IN"
    if m := re.search(r"\b(singapore|uk|australia)\b", name):
        return {"singapore": "SG", "uk": "UK", "australia": "AU"}[m.group(1)]
    if company_type(lead) != "startup":
        return ""
    host = lead.company.domain.lower()
    own = [f.evidence for f in (lead.dossier.verified_facts() if lead.dossier else []) if host and host in f.source_url.lower()]
    text = " ".join([name, lead.company.description, *own]).lower()
    found = {region for region, markers in _REGION_MARKERS if _has(text, markers)}
    return found.pop() if len(found) == 1 else ""


def clean_location(location: str) -> str:
    """'London, England\\nLinkedIn:' → 'London, England'; page text that ran on after the city is cut."""
    loc = re.split(r"[\n\r]|\s+(?:Company|LinkedIn|Qualification|Education|Experience|View)\b", location or "")[0]
    loc = re.split(r"\.{3}|…", loc)[0].strip(" .,·|-")
    return loc if 2 <= len(loc) <= 60 else ""


def lead_timezone(lead: Lead) -> str:
    """'' when the recipient's time zone is unknown."""
    region = lead.region or infer_region(lead.person.location, lead.person.linkedin_url, lead.company.domain)
    return REGION_TZ.get(region, "")
