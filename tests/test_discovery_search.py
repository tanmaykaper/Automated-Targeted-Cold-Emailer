"""Search discovery must not burn credits: no repeat queries, a per-tick cap, and a hard stop when
the search account is out of credits (Serper answers HTTP 400 "Not enough credits")."""
from __future__ import annotations

import pytest
import responses

from outreach.http import Http, ProviderError
from outreach.ingest.discovery import SearchDiscovery
from outreach.store import Store
from outreach.web import Search

SERPER = "https://google.serper.dev/search"


@pytest.fixture
def search(settings, monkeypatch):
    s = Search(Http(sleep=lambda s: None), settings)
    monkeypatch.setattr(Search, "providers", property(lambda self: ["serper"]))
    monkeypatch.setattr(settings.keys, "serper", "test-key", raising=False)
    return s


def _hit(name: str) -> dict:
    return {"title": f"{name} - Founder - Acme Foods | LinkedIn", "link": f"https://in.linkedin.com/in/{name.lower()}",
            "snippet": "Experience: Acme Foods · Location: Mumbai"}


@responses.activate
def test_serper_out_of_credits_is_quota_and_trips(search):
    responses.add(responses.POST, SERPER, status=400, json={"message": "Not enough credits", "statusCode": 400})
    with pytest.raises(ProviderError) as e:
        search.search("anything")
    assert e.value.category == "quota"
    assert not search.http.available("serper")
    assert "credits" in search.http.metrics.breaker_reasons["serper"]
    assert len(responses.calls) == 1


@responses.activate
def test_discovery_stops_after_credits_run_out(settings, search):
    responses.add(responses.POST, SERPER, status=400, json={"message": "Not enough credits", "statusCode": 400})
    store = Store(settings.state_dir)
    res = SearchDiscovery(search, settings).run(store, limit=50)
    assert res["queries"] == 0 and res["failed"] == 1
    assert "credits" in res["last_error"].lower()
    assert len(responses.calls) == 1               # not one failing call per query
    assert store.meta.get(SearchDiscovery.META_KEY, {}) == {}   # failed queries are not marked as run


@responses.activate
def test_discovery_never_repeats_a_query_within_cooldown(settings, search):
    responses.add(responses.POST, SERPER, status=200, json={"organic": [_hit("Ira Shah")]})
    store = Store(settings.state_dir)
    d = SearchDiscovery(search, settings)
    first = d.run(store, limit=50)
    assert first["queries"] == settings.discovery_queries_per_tick
    q1 = [c.request.body for c in responses.calls]

    search.cache.clear()                            # a new tick starts with an empty per-run cache
    search.used = 0
    second = d.run(store, limit=50)
    q2 = [c.request.body for c in responses.calls][len(q1):]
    assert second["queries"] == settings.discovery_queries_per_tick
    assert second["skipped_recent"] == len(q1)
    assert not set(q1) & set(q2)
    assert len(store.meta[SearchDiscovery.META_KEY]) == len(q1) + len(q2)


def test_candidate_queries_start_with_original_pairs_and_are_unique():
    qs = [q for q, _, _ in SearchDiscovery.candidate_queries(49)]
    assert len(qs) == len(set(qs)) > 12
