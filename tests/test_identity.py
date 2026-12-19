"""Wrong-person guards, from the Dec 2026 Tavily incident: LinkedIn page text gave 'Experience: 27 years
1 month\\nLinkedIn:' as the employer, domain search then accepted unrelated sites (theceo.in, seamless.ai),
and emails went to people who were not the lead."""
from __future__ import annotations

import pytest
from conftest import FakeSearch

from outreach import pipeline as P
from outreach.enrich.domain import company_name_ok, identity_ok, resolve_domain
from outreach.http import Http
from outreach.ingest.discovery import parse_linkedin_result, split_name
from outreach.models import (Company, EmailDraft, EmailMessage, Lead, LeadState, Person, SendRecord, utcnow)
from outreach.store import Store
from outreach.web import SearchResult


def tav(title, content, url="https://in.linkedin.com/in/someone"):
    return SearchResult(title=title, url=url, snippet=content, provider="tavily")


# ── parsing ────────────────────────────────────────────────────────────────
def test_tavily_duration_is_never_the_company():
    r = tav("Rakesh Nyamagoudar - Business Head - Acme Foods | LinkedIn",
            "Location: Bengaluru, Karnataka, India\nExperience: 26 years 5 months\nLinkedIn: 500+ connections")
    p = parse_linkedin_result(r)
    assert p["company"] == "Acme Foods"
    assert p["location"] == "Bengaluru, Karnataka, India"


def test_tavily_result_without_a_real_company_is_dropped():
    r = tav("Rakesh Nyamagoudar - Business Head | LinkedIn", "Experience: 26 years 5 months\nLinkedIn: 500+")
    assert parse_linkedin_result(r) is None
    r = tav("Asha Rao - Principal AI Engineer - LLMs, RAG, agents | LinkedIn", "")
    assert parse_linkedin_result(r) is None


def test_serper_experience_company_still_wins():
    r = SearchResult(title="Ira Shah - Director - Old Co | LinkedIn", url="https://in.linkedin.com/in/ira",
                     snippet="Experience: Mosaic Wellness · Education: NMIMS · Location: Mumbai", provider="serper")
    assert parse_linkedin_result(r)["company"] == "Mosaic Wellness"


@pytest.mark.parametrize("name,ok", [
    ("27 years 1 month\nLinkedIn:", False), ("14 years 6 months", False), ("LLMs, RAG, agents", False),
    ("Data, Analytics and AI", False), ("Brand Strategy", False), ("Accenture - LinkedIn", False), ("...", False),
    ("Bates White", True), ("boAt", True), ("a16z", True), ("Strategy&", True), ("McKinsey & Company", True),
    ("Tata Strategic Management Group", True), ("Data Sutram", True)])
def test_company_name_ok(name, ok):
    assert company_name_ok(name)[0] is ok


def test_honorifics_are_not_first_names():
    assert split_name("Baby Khushboo Sahu") == ["Khushboo", "Sahu"]
    assert split_name("Dr. Asha Rao") == ["Asha", "Rao"]
    assert Person(first_name="Baby", last_name="Sahu", full_name="Baby Khushboo Sahu").greeting_name() == "Khushboo"
    assert Person(first_name="Ira", full_name="Ira Shah").greeting_name() == "Ira"


# ── domain + identity ──────────────────────────────────────────────────────
def lead(company="Ace Hardware Corporation", email="", domain="", source="search", state=LeadState.DISCOVERED):
    return Lead(id="ld_x", state=state, person=Person(first_name="Kim", last_name="Lefko", full_name="Kim Lefko",
                                                      title="Chief Marketing Officer"),
                company=Company(name=company, domain=domain, domain_source=source,
                                domain_confidence=0.8 if domain else 0.0), email=email)


def test_page_that_only_mentions_the_company_does_not_own_it():
    search = FakeSearch({"official website": [
        SearchResult(title="Ace Hardware Corporation - Kim Lefko email", url="https://seamless.ai/c/ace-hardware",
                     snippet="Ace Hardware Corporation contacts and emails")]})
    dom, _, _ = resolve_domain(lead(), search)
    assert dom == ""


def test_identity_ok():
    assert identity_ok(lead(email="kim.lefko@acehardware.com", domain="acehardware.com"))[0]
    assert not identity_ok(lead(email="kim@seamless.ai", domain="seamless.ai"))[0]
    assert not identity_ok(lead(email="kim@seamless.ai", domain="acehardware.com"))[0]
    assert not identity_ok(lead(company="26 years 5 months\nLinkedIn:", email="rakesh@theceo.in", domain="theceo.in"))[0]
    assert not identity_ok(lead(email="kim@gmail.com", domain="acehardware.com"))[0]
    # an email domain named after the company is fine even if the stored domain differs
    assert identity_ok(lead(company="Bates White", email="kw@bateswhite.com", domain=""))[0]


# ── pipeline ───────────────────────────────────────────────────────────────
@pytest.fixture
def ctx(settings):
    c = P.Context(settings, http=Http(sleep=lambda s: None), sleep=lambda s: None)
    c.search = FakeSearch()
    return c


def test_cleanup_deletes_uncontacted_bad_leads_and_stops_followups(ctx):
    bad = lead(company="27 years 1 month\nLinkedIn:", state=LeadState.NEEDS_ENRICHMENT)
    bad.id = "ld_bad"
    good = lead(company="Bates White", state=LeadState.NEEDS_ENRICHMENT)
    good.id, good.person.linkedin_url = "ld_good", "https://linkedin.com/in/good"
    sent = lead(company="26 years 5 months\nLinkedIn:", email="rakesh@theceo.in", domain="theceo.in", state=LeadState.SENT)
    sent.id, sent.person.linkedin_url = "ld_sent", "https://linkedin.com/in/sent"
    sent.sends = [SendRecord(step=0, sent_at=utcnow(), to="rakesh@theceo.in")]
    for l in (bad, good, sent):
        ctx.store.save(l)
    P.cleanup_bad_companies(ctx)
    assert ctx.store.get("ld_bad") is None
    assert ctx.store.get("ld_good") is not None
    s = ctx.store.get("ld_sent")
    assert s.legacy["no_followups"] and s.sends            # history kept, no more mail
    P.cleanup_bad_companies(ctx)                           # runs once
    with pytest.raises(ValueError):
        ctx.store.delete("ld_sent")


def test_send_stage_blocks_wrong_person_followups(ctx):
    from datetime import timedelta
    ctx.s.force_window = True
    l = lead(email="kim@seamless.ai", domain="seamless.ai", state=LeadState.SENT)
    l.draft = EmailDraft(messages=[EmailMessage(step=0, subject="s", body="Hi Kim,\n\nx"),
                                   EmailMessage(step=1, subject="Re: s", body="Hi Kim,\n\ny")])
    l.sends = [SendRecord(step=0, sent_at=utcnow() - timedelta(days=30), subject="s", to=l.email)]
    from outreach.models import EmailStatus, VerificationResult
    l.verification = VerificationResult(email=l.email, status=EmailStatus.VERIFIED, confidence=95, method="api")
    ctx.store.save(l)
    ctx.followups_allowed = True                    # as after a successful IMAP reply sync
    P.run(ctx, ["send"])
    assert ctx.store.get("ld_x").state == LeadState.NEEDS_REVIEW
    assert "identity" in ctx.store.get("ld_x").state_reason


def test_fix_greeting():
    l = lead()
    l.person = Person(first_name="Baby", full_name="Baby Khushboo Sahu")
    m = EmailMessage(step=1, subject="Re: x", body="Hi Baby,\n\nJust following up.")
    P.fix_greeting(m, l)
    assert m.body.startswith("Hi Khushboo,")
