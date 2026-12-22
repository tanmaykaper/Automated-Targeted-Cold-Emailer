"""Company → email domain resolution with ownership checks.

v1 took the first search hit that wasn't on a short noise list, which is how leads ended up
emailed at x.com, whitehouse.gov, support.linkedhelper.com and rocketreach.co. Here a domain
is only accepted if its label matches the company name (or an acronym of it), or the site's
own title contains the company name, and it is never an aggregator/social/news/gov site.
"""
from __future__ import annotations

import logging
import re
from typing import Callable

from ..models import Lead, norm_company
from ..web import Search

log = logging.getLogger(__name__)

BLOCKED_DOMAINS = {
    "linkedin.com", "x.com", "twitter.com", "facebook.com", "instagram.com", "youtube.com", "tiktok.com",
    "crunchbase.com", "zoominfo.com", "rocketreach.co", "signalhire.com", "apollo.io", "lusha.com",
    "contactout.com", "glassdoor.com", "glassdoor.co.in", "indeed.com", "naukri.com", "ambitionbox.com",
    "wikipedia.org", "bloomberg.com", "reuters.com", "forbes.com", "economictimes.com",
    "economictimes.indiatimes.com", "indiatimes.com", "livemint.com", "moneycontrol.com", "techcrunch.com",
    "yourstory.com", "inc42.com", "medium.com", "substack.com", "reddit.com", "quora.com", "threads.net",
    "github.io", "github.com", "blogspot.com", "wordpress.com", "wix.com", "tracxn.com", "pitchbook.com",
    "owler.com", "dnb.com", "craft.co", "cbinsights.com", "companieshouse.gov.uk", "find-and-update.company-information.service.gov.uk",
    "zaubacorp.com", "tofler.in", "linkedhelper.com", "connectsafely.ai", "salezshark.com", "falconebiz.com",
    "privateequityinternational.com", "recruitingdaily.com", "healthtechmagazine.net", "builtin.com",
    "theorg.com", "wellfound.com", "angel.co", "f6s.com", "clutch.co", "goodfirms.co", "g2.com",
    "amazon.com", "aws.amazon.com", "google.com", "about.google", "microsoft.com", "apple.com",
    "adobeaemcloud.com", "login.gov", "whitehouse.gov", "gov.in", "nic.in", "slideshare.net", "scribd.com",
    "issuu.com", "prnewswire.com", "businesswire.com", "globenewswire.com", "eventbrite.com", "meetup.com",
}
# Some companies really do own these (google.com for Google); allow when the company name matches exactly.
_SECOND_LEVEL = {"co", "com", "org", "net", "ac", "gov", "edu", "ltd", "plc"}
_GENERIC = {"and", "the", "group", "global", "india", "solutions", "services", "technologies", "technology",
            "consulting", "partners", "capital", "ventures", "advisors", "advisory", "associates",
            "international", "holdings", "labs", "data", "analytics", "digital", "systems", "management"}


def registrable(host: str) -> str:
    host = (host or "").lower().strip().strip(".")
    host = re.sub(r"^https?://", "", host).split("/")[0].split(":")[0]
    host = re.sub(r"^www\d?\.", "", host)
    parts = host.split(".")
    if len(parts) >= 3 and parts[-2] in _SECOND_LEVEL and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def is_blocked(domain: str) -> bool:
    d = registrable(domain)
    return d in BLOCKED_DOMAINS or any(d.endswith("." + b) or d == b for b in BLOCKED_DOMAINS) or \
        d.endswith(".gov") or ".gov." in d


_DURATION = re.compile(r"\b\d+\s*(?:\+\s*)?(?:years?|yrs?|months?|mos?)\b", re.I)


# Words that describe a function or field, not an employer: "Data, Analytics and AI", "Brand Strategy",
# "Corporate Strategy & M&A" are LinkedIn headline fragments, not company names.
FUNCTION_WORDS = {
    "ai", "analytics", "data", "and", "of", "the", "for", "in", "strategy", "strategic", "brand", "branding",
    "business", "transformation", "corporate", "m", "a", "technology", "tech", "digital", "marketing", "growth",
    "product", "products", "operations", "finance", "sales", "content", "health", "wellness", "advisor",
    "advisory", "consultant", "go", "to", "market", "gtm", "innovation", "management", "leadership",
    "engineering", "research", "science", "insights", "intelligence", "ml", "machine", "learning", "genai",
    "cloud", "ecommerce", "commerce", "retail", "consumer", "fmcg", "investments", "investment", "banking",
    "private", "equity", "venture", "capital", "public", "policy", "economics", "economic", "development",
    "social", "impact", "media", "communications", "partnerships", "alliances", "projects", "program",
    "programs", "solutions", "services", "experience", "customer", "people", "talent", "hr", "mba", "student",
    "big", "b", "c", "d", "saas", "blockchain", "acquisition", "recruitment", "wealthtech", "fintech", "gcc", "ops",
    "planning", "portfolio", "risk", "credit", "campaign", "accounts", "global", "school", "government",
    "consulting", "segment", "cards", "loans", "food",
}
# Words that describe a person, not an employer: "Podcast Host", "Angel Investor", "Marketing Head".
_ROLE_WORDS = {
    "podcast", "host", "speaker", "keynote", "author", "writer", "blogger", "mentor", "coach", "trainer", "investor",
    "angel", "board", "member", "entrepreneur", "founder", "cofounder", "ceo", "cto", "cmo", "coo", "cfo", "dr", "ex",
    "independent", "director", "thought", "leader", "leading", "head", "heads", "manager", "lead", "advisor", "technical",
    "expert", "specialist", "professional", "luxury", "chief", "officer", "office", "s", "senior", "vice", "president",
}
_HEADLINE = re.compile(
    r"\||•|\bl{1,2}\b.*[®™]|[!]|[’']\s?\d{2}\b|\b20\d\d\s*[-–]\s*\d\d|"                       # separators, batch years
    r"\bdm (?:now|me|for)\b|looking (?:to|for)\b|\bwe[’']?re hiring\b|^\W*(?:now |actively )?hiring$|/\w+ hiring$|"                     # adverts
    r"^(?:ex|former)\b[- ]|\bex-[a-z]|specializing|"                                                  # past jobs
    r"^ai[- ](?:driven|powered)\b|"
    r"^(?:head|director|vp|vice president|manager|founder|co-?founder|partner|lead|chief|president)\s+(?:of|at|-)\s|"
    r"^(?:driving|building|helping|leading|enabling|empowering|transforming|scaling|creating|delivering|redefining|"
    r"making|turning|shaping|growing|accelerating)\s+\S+", re.I)


def clean_company(name: str) -> str:
    """'Founder’s Office @ NextNation' → 'NextNation'. Longer headlines are left alone (and then rejected)."""
    n = re.sub(r"[ \t]+", " ", name or "").strip()
    left, at, right = n.partition("@")
    if (at and right.strip() and "@" not in right and len(left.split()) <= 4
            and not re.search(r"[|•]|\b(mba|pgdm|bba|b\.?tech|m\.?tech|phd|student|alum)", left, re.I)):
        return right.strip()
    return n


# Real employers whose names happen to be made only of function words
_REAL_FIRMS = {"strategy&", "socialcapital"}


def company_name_ok(name: str) -> tuple[bool, str]:
    """Is this a plausible employer name (not a scraped fragment like '27 years 1 month\\nLinkedIn:')?"""
    n = (name or "").strip()
    if len(n) < 2 or n.endswith(("...", "…")):
        return False, "company name empty or truncated"
    if "\n" in n or "\r" in n:
        return False, "company name contains a line break"
    if _DURATION.search(n):
        return False, "company name is a duration"
    if re.search(r"\blinked\s*in\b", n, re.I) or norm_company(n) in ("", "self employed", "freelance", "confidential",
                                                                     "stealth", "stealth mode", "independent"):
        return False, "company name is not an employer"
    if n.count(",") >= 2:
        return False, "company name looks like a skills list"
    if not re.search(r"[A-Za-zÀ-ÿ]", n):
        return False, "company name has no letters"
    if _HEADLINE.search(n) or "@" in n or n.count(")") > n.count("(") or len(n.split()) > 8:
        return False, "company name is a headline or slogan, not an employer"
    words = re.findall(r"[a-z]+", re.sub(r"\([^)]*\)", " ", n.lower()))
    if words and all(w in FUNCTION_WORDS or w in _ROLE_WORDS for w in words) and n.lower().replace(" ", "") not in _REAL_FIRMS:
        return False, "company name is a job function, not an employer"
    return True, ""


def identity_ok(lead) -> tuple[bool, str]:
    """Send-time guard against mailing the wrong person: the employer must be a real name, and the
    mailbox's domain must be the employer's domain (or plainly named after the employer)."""
    c = lead.company
    ok, why = company_name_ok(c.name)
    if not ok:
        return False, why
    if not lead.email or "@" not in lead.email:
        return False, "no email"
    mail_dom = registrable(lead.email.split("@", 1)[1])
    comp_dom = registrable(c.domain) if c.domain else ""
    if mail_dom in WEBMAIL:
        return False, f"personal webmail address ({mail_dom})"
    if comp_dom and c.domain_source == "search" and name_match_score(c.name, comp_dom) < 0.7:
        return False, f"company domain {comp_dom} does not match '{c.name}'"
    if comp_dom and mail_dom == comp_dom:
        return True, ""
    if name_match_score(c.name, mail_dom) >= 0.7:
        return True, ""
    return False, f"email domain {mail_dom} is not {c.name}'s domain ({comp_dom or 'unresolved'})"


# First words too common to identify an employer alone ("House of Makhana", "Tata Chemicals"): need the next word too.
_WEAK_FIRST = {"house", "here", "first", "home", "black", "grain", "create", "origin", "state", "easy", "peace", "beauty",
               "prime", "premium", "india", "indian", "american", "united", "national", "international", "general", "open",
               "tata", "reliance", "aditya", "mahindra", "godrej", "adani", "bank", "blue", "green", "smart", "next", "good"}


def mentions_employer(company: str, domain: str, text: str) -> bool:
    """Does `text` name this employer, as whole words? Guards against namesakes ('ace' in 'place', another Tan)."""
    def toks(x: str) -> list[str]:
        return [t for t in re.sub(r"[^a-z0-9]+", " ", x.lower()).split() if t not in ("and", "the", "of")]
    hay = f" {' '.join(toks(text))} "
    core = toks(norm_company(re.sub(r"\([^)]*\)", " ", company or "")))
    names = [" ".join(toks(a)) for a in re.findall(r"\(([^)]+)\)", company or "")]
    if core:
        weak = len(core[0]) < 4 or core[0] in _WEAK_FIRST or core[0] in _GENERIC or core[0] in FUNCTION_WORDS
        names.append(" ".join(core[:3 if core[0] in ("here",) else 2]) if weak else core[0])
    label = registrable(domain).split(".")[0] if domain else ""
    if len(label) >= 5 and label not in _WEAK_FIRST:
        names.append(label.replace("-", " "))
    return any(n and f" {n} " in hay for n in names)


def allowed_for(company: str, domain: str) -> bool:
    """Blocked domains are allowed only for the company that owns them (Google → google.com)."""
    return bool(domain) and (not is_blocked(domain) or name_match_score(company, domain) >= 1.0)


def name_tokens(company: str) -> list[str]:
    return [t for t in norm_company(company).split() if len(t) >= 2]


def name_match_score(company: str, domain: str) -> float:
    """0..1 — how plausibly `domain` belongs to `company`, from the name alone."""
    label = registrable(domain).split(".")[0].replace("-", "")
    aliases = [norm_company(a).replace(" ", "") for a in re.findall(r"\(([^)]+)\)", company or "")]
    toks = name_tokens(re.sub(r"\([^)]*\)", " ", company or ""))
    if not label or not toks:
        return 0.0
    if label in aliases or (label in toks and len(label) >= 2 and label not in _GENERIC):
        return 0.9
    joined = "".join(toks)
    core = [t for t in toks if t not in _GENERIC] or toks
    acronym = "".join(t[0] for t in toks)
    if label == joined or label == "".join(core):
        return 1.0
    if len(acronym) >= 2 and label in (acronym, "".join(t[0] for t in core)):
        return 0.85
    if label.startswith(core[0]) and len(core[0]) >= 4:
        return 0.85
    if joined.startswith(label) and len(label) >= 4:
        return 0.8
    if any(len(t) >= 4 and t in label for t in core):
        return 0.7
    return 0.0


def resolve_domain(lead: Lead, search: Search, has_mx: Callable[[str], bool] = lambda d: True) -> tuple[str, float, str]:
    """(domain, confidence, source). Empty domain when nothing trustworthy is found.
    Search-derived domains must name-match the company AND have mail exchangers."""
    c = lead.company
    if c.domain and allowed_for(c.name, c.domain) and c.domain_confidence >= 0.6:
        return registrable(c.domain), c.domain_confidence, c.domain_source or "input"
    if c.website and allowed_for(c.name, registrable(c.website)):
        return registrable(c.website), 0.9, "input:website"
    # Email domains from trustworthy candidates (provider-verified, non-webmail)
    for cand in lead.candidates:
        if cand.provider_status in ("verified", "valid") and "@" in cand.email:
            d = cand.email.split("@", 1)[1]
            if allowed_for(c.name, d) and d not in WEBMAIL and name_match_score(c.name, d) >= 0.7:
                return registrable(d), 0.85, f"email:{cand.source}"
    # URLs mentioned in an existing company description ("Website: https://www.amarapt.com/")
    for host in re.findall(r"https?://(?:www\.)?([a-z0-9.-]+\.[a-z]{2,})", c.description.lower()):
        d = registrable(host)
        if allowed_for(c.name, d) and name_match_score(c.name, d) >= 0.7 and has_mx(d):
            return d, 0.8, "description"
    ok, why = company_name_ok(c.name)
    if not ok:
        return "", 0.0, f"company name unusable: {why}"
    results = search.search(f'"{c.name}" official website', num=8)
    scored: dict[str, float] = {}
    core = [t for t in name_tokens(c.name) if t not in _GENERIC] or name_tokens(c.name)
    for r in results:
        dom = registrable(r.url)
        if not allowed_for(c.name, dom):
            continue
        score = name_match_score(c.name, dom)
        # A page that merely mentions the company (a data broker, a news site) does not make its
        # domain the company's: the domain itself must look like the company's name.
        if score < 0.7:
            continue
        text = (r.title + " " + r.snippet).lower()
        if core and all(t in text for t in core[:2]):
            score += 0.1
        scored[dom] = max(scored.get(dom, 0.0), min(score, 1.0))
    for dom, score in sorted(scored.items(), key=lambda kv: -kv[1]):
        if score < 0.6:
            break
        if has_mx(dom):
            return dom, round(score, 2), "search"
    best = max(scored.values(), default=0.0)
    return "", best, "no mail-capable domain matched the company name"


WEBMAIL = {"gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "outlook.com", "hotmail.com",
           "live.com", "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com", "rediffmail.com",
           "zoho.com", "yandex.com", "gmx.com", "mail.com"}
