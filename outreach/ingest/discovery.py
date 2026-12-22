"""Autonomous lead discovery adapters (plug-and-play; each runs only if its provider is available).

* ApolloDiscovery   POST /api/v1/mixed_people/api_search (0 credits, no emails returned). People with
                    `has_email` are queued; the email itself comes from /people/match in the enrichment
                    waterfall (1 credit each, capped by APOLLO_MATCH_BUDGET).
* SearchDiscovery   `site:linkedin.com/in` queries through Serper / Tavily / DuckDuckGo, with strict
                    result parsing: truncated ("…") or missing companies are dropped, never guessed.
"""
from __future__ import annotations

import logging
import re
from datetime import timedelta

from ..http import Http, ProviderError
from ..enrich.domain import clean_company, company_name_ok
from ..icp import clean_location, infer_region, title_tier
from ..models import HONORIFICS, Company, Lead, Person, utcnow
from ..profile import DISCOVERY_ROTATION, DISCOVERY_TITLES, VERTICALS
from ..settings import Settings
from ..store import Store
from ..web import Search, SearchResult
from . import upsert

log = logging.getLogger(__name__)

_SEP = re.compile(r"\s+[-–—|]\s+")
# Serper snippets: "Experience: Acme · Education: …". Tavily page text: "Experience: 27 years 1 month\nLinkedIn: …"
# (a duration, not an employer). Never read across a line break.
_EXPERIENCE = re.compile(r"Experience:[ \t]*([^·|\n]+?)[ \t]*(?:·|\||\n|$)")
_LOCATION = re.compile(r"Location:[ \t]*([^·|\n]+?)[ \t]*(?:·|\||\n|$)")
_NAME_OK = re.compile(r"^[A-Za-zÀ-ÿ.'’\-]+(?: [A-Za-zÀ-ÿ.'’\-]+){1,3}$")


def split_name(full: str) -> list[str]:
    """Name tokens without leading honorifics ('Baby Khushboo Sahu' → ['Khushboo', 'Sahu'])."""
    parts = full.split()
    while len(parts) > 2 and parts[0].lower().rstrip(".") in HONORIFICS:
        parts = parts[1:]
    if len(parts) == 2 and parts[0].lower().rstrip(".") in HONORIFICS:
        parts = parts[1:]
    return parts


def _truncated(s: str) -> bool:
    return s.endswith(("...", "…")) or not s.strip()


def parse_linkedin_result(r: SearchResult) -> dict | None:
    if "linkedin.com/in/" not in r.url:
        return None
    raw = re.sub(r"\s*[|·]\s*LinkedIn.*$", "", r.title, flags=re.I).strip()
    parts = [p.strip() for p in _SEP.split(raw) if p.strip()]
    if not parts or not _NAME_OK.match(parts[0]):
        return None
    name = re.sub(r"\s*\(.*?\)", "", parts[0]).strip()
    title, company = "", ""
    if len(parts) >= 2:
        title = parts[1]
        m = re.match(r"^(.+?)(?:\s+at\s+|\s*@\s*)(.+)$", title, re.I)
        if m:
            title, company = m.group(1).strip(), m.group(2).strip()
    if len(parts) >= 3 and not company:
        company = clean_company(parts[2])
    exp = _EXPERIENCE.search(r.snippet or "")
    if exp and not _truncated(exp.group(1)) and company_name_ok(exp.group(1).strip())[0]:
        company = exp.group(1).strip()
    loc = _LOCATION.search(r.snippet or "")
    if _truncated(title) or not company_name_ok(company)[0]:
        return None
    if title_tier(title)[0] is None:
        return None
    return {"name": name, "title": title, "company": company, "location": clean_location(loc.group(1)) if loc else "",
            "linkedin_url": re.sub(r"\?.*$", "", r.url)}


class SearchDiscovery:
    def __init__(self, search: Search, settings: Settings):
        self.search = search
        self.s = settings

    META_KEY = "discovery_queries"      # {query: ISO date it last ran}

    @staticmethod
    def candidate_queries(week: int) -> list[tuple[str, str, str]]:
        """(query, geo, vertical) for this week's slot, round-robin across the slot's markets.
        Depth 0–1 are the original fixed pair per market; deeper levels walk further titles/keywords."""
        slot = DISCOVERY_ROTATION[week % len(DISCOVERY_ROTATION)]
        out, seen = [], set()
        for d in range(len(DISCOVERY_TITLES) * 2):
            for i, (geo, vertical) in enumerate(slot):
                kws = VERTICALS[vertical]["keywords"]
                title = DISCOVERY_TITLES[(week + i * 2 + d) % len(DISCOVERY_TITLES)]
                kw = kws[(week + d) % len(kws)]
                q = f'site:linkedin.com/in "{title}" "{kw}" {geo} -jobs -hiring'
                if q not in seen:
                    seen.add(q)
                    out.append((q, geo, vertical))
        return out

    def run(self, store: Store, limit: int) -> dict:
        now = utcnow()
        week = now.isocalendar()[1]
        today = now.date()
        cutoff = (today - timedelta(days=self.s.discovery_query_cooldown_days)).isoformat()
        # Forget entries older than the cooldown so meta.json stays small.
        ran: dict = {q: d for q, d in store.meta.get(self.META_KEY, {}).items() if d >= cutoff}
        stats = {"queries": 0, "results": 0, "parsed": 0, "created": 0, "skipped_recent": 0,
                 "failed": 0, "last_error": ""}
        # Every tick used to re-run the same ~12 queries all week: identical results, credits burnt.
        # Now a query runs at most once per cooldown and each tick spends a small fixed budget.
        for q, geo, vertical in self.candidate_queries(week):
            if stats["created"] >= limit or stats["queries"] >= self.s.discovery_queries_per_tick:
                break
            if q in ran:
                stats["skipped_recent"] += 1
                continue
            if not self.search.any_available():
                stats["last_error"] = self.search.unavailable_reason()
                break
            try:
                results = self.search.search(q, num=10)
            except ProviderError as e:
                log.info("discovery search failed (%s)", e.category)
                stats["failed"] += 1
                stats["last_error"] = str(e)[:200]
                if e.category in ("quota", "auth", "budget", "circuit_open"):
                    break
                continue
            ran[q] = today.isoformat()
            stats["queries"] += 1
            stats["results"] += len(results)
            for r in results:
                p = parse_linkedin_result(r)
                if not p:
                    continue
                stats["parsed"] += 1
                parts = split_name(p["name"])
                lead = Lead(id="", source=f"search:{r.provider}", source_detail=q, outreach_mode=self.s.outreach_mode,
                            vertical=vertical, region=infer_region(p["location"], p["linkedin_url"]),
                            person=Person(first_name=parts[0], last_name=parts[-1], full_name=p["name"],
                                          title=p["title"], linkedin_url=p["linkedin_url"], location=p["location"]),
                            # The city searched for is not where the person is: keep it as a note only.
                            company=Company(name=p["company"]), legacy={"search_geo": geo})
                _, created = upsert(store, lead)
                stats["created"] += int(created)
        store.set_meta(self.META_KEY, dict(sorted(ran.items())))
        return stats


class ApolloDiscovery:
    SENIORITIES = ["owner", "founder", "c_suite", "partner", "vp", "director", "head", "manager"]

    def __init__(self, http: Http, settings: Settings):
        self.http = http
        self.s = settings

    def enabled(self) -> bool:
        return bool(self.s.keys.apollo) and self.http.available("apollo")

    def run(self, store: Store, limit: int) -> dict:
        week = utcnow().isocalendar()[1]
        slot = DISCOVERY_ROTATION[week % len(DISCOVERY_ROTATION)]
        stats = {"queries": 0, "results": 0, "created": 0}
        for geo, vertical in slot:
            if stats["created"] >= limit:
                break
            body = {"person_titles": list(DISCOVERY_TITLES), "person_seniorities": self.SENIORITIES,
                    "q_keywords": VERTICALS[vertical]["keywords"][week % len(VERTICALS[vertical]["keywords"])],
                    "page": 1 + (week // len(DISCOVERY_ROTATION)) % 5, "per_page": 25}
            if geo not in ("remote", "think tank"):
                body["person_locations"] = [geo]
            try:
                data = self.http.request("POST", "https://api.apollo.io/api/v1/mixed_people/api_search",
                                         provider="apollo", json=body,
                                         headers={"x-api-key": self.s.keys.apollo, "Cache-Control": "no-cache"})
            except ProviderError as e:
                if e.category == "auth":
                    log.error("Apollo People API Search refused (HTTP %s). Free-plan API access requires an Apollo "
                              "account registered with a work email; keep using CSV exports via inputs/.", e.status)
                    break
                continue
            stats["queries"] += 1
            for p in data.get("people") or []:
                stats["results"] += 1
                if not p.get("has_email") or not p.get("id"):
                    continue
                org = p.get("organization") or {}
                # Apollo filtered on person_locations, so here the slot's city is where the person is.
                place = "" if geo in ("remote", "think tank") else geo
                lead = Lead(id="", source="apollo_api", source_detail=f"{geo}/{vertical}", outreach_mode=self.s.outreach_mode,
                            vertical=vertical, region=infer_region(place),
                            person=Person(first_name=p.get("first_name", ""), title=p.get("title", ""), location=place),
                            company=Company(name=org.get("name", "")), legacy={"apollo_id": p["id"]})
                _, created = upsert(store, lead)
                stats["created"] += int(created)
                if stats["created"] >= limit:
                    break
        return stats
