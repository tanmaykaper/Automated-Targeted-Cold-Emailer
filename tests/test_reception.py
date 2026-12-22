"""Regressions from the Dec 2026 review of what recipients actually received: a finished job claimed as
current, namesakes' articles, old news called recent, internal notes in the text, 3 AM and holiday sends,
auto-replies read as replies, colleagues mailed minutes apart."""
from __future__ import annotations

import email
import email.policy
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage as Mime

import anthropic
import httpx2 as httpx
import pytest
from conftest import FakeSearch
from fakes import GOOD_BODY, FakeLLM, pick

from outreach import pipeline as P
from outreach.dates import fact_date, is_recent, parse_date
from outreach.drafting import (Drafter, claims_former_job, clean_stored, hard_blockers, lint, normalize_subject,
                               proper_nouns)
from outreach.enrich.domain import clean_company, company_name_ok, mentions_employer
from outreach.http import Http
from outreach.icp import audience_key, clean_location, fitted_proofs, infer_region, lead_timezone, region_from_company
from outreach.ingest.discovery import SearchDiscovery, parse_linkedin_result
from outreach.llm import LLM, LLMError
from outreach.mailer import classify_reply, followups_paused, in_send_window, wire_bytes
from outreach.models import (Company, EmailCandidate, EmailDraft, EmailMessage, EmailStatus, Fact, Lead, LeadScore,
                             LeadState, Person, ResearchDossier, SendRecord, VerificationResult, utcnow)
from outreach.profile import AUDIENCES, SENDER
from outreach.research import Researcher, Source, _is_about
from outreach.store import Store
from outreach.verify import Verifier, sendable
from outreach.web import SearchResult

UTC = timezone.utc


def mk(lid="ld_1", first="Ira", last="Shah", title="Head of Strategy", company="Praxis Global Alliance",
       mail="ira.shah@praxisga.com", state=LeadState.VERIFIED, **kw):
    dom = mail.split("@")[1]
    return Lead(id=lid, state=state, email=mail, region=kw.pop("region", "IN"),
                person=Person(first_name=first, last_name=last, full_name=f"{first} {last}", title=title,
                              linkedin_url=kw.pop("linkedin", f"https://www.linkedin.com/in/{lid}"), location=kw.pop("location", "")),
                company=Company(name=company, domain=dom, domain_confidence=0.9, domain_source="input", **kw.pop("co", {})),
                candidates=[EmailCandidate(email=mail, source="hunter", confidence=90, provider_status="valid")],
                verification=VerificationResult(email=mail, status=EmailStatus.VERIFIED, confidence=90, method="provider"), **kw)


def drafted(lead, body="Hi Ira,\n\nPraxis works across strategy.\n\nBest,\nTanmay Kaper", state=LeadState.APPROVED):
    lead.draft = EmailDraft(messages=[EmailMessage(step=0, subject="Praxis data work", body=body),
                                      EmailMessage(step=1, subject="Re: Praxis data work", body="Hi Ira,\n\nOne more thought.\n\nTanmay")])
    lead.score = LeadScore(total=75, tier="B", components=[], rationale="")
    lead.state = state
    return lead


@pytest.fixture
def ctx(settings):
    settings.force_window = True
    settings.followup_pause = None
    c = P.Context(settings, http=Http(sleep=lambda s: None), sleep=lambda s: None)
    c.search = FakeSearch()
    c.followups_allowed = True
    return c


# ── who Tanmay is ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("text", [
    "I'm a final-year student and a consulting intern in KPMG's Technology & Data Analytics team.",
    "I'm an economics student at NMIMS currently at KPMG.", "I'm currently interning in KPMG's data team.",
    "I'm a final-year economics student at NMIMS and an intern at KPMG."])
def test_current_kpmg_claims_are_blocked(text):
    assert claims_former_job(text) and hard_blockers(text)


@pytest.mark.parametrize("text", ["At KPMG I built an automated Python ETL pipeline.", "I finished a consulting internship at KPMG.",
                                  "As an analyst intern at Yokohama I analysed 200+ SKUs."])
def test_past_work_is_fine(text):
    assert not hard_blockers(text)


def test_profile_text_passes_its_own_rules():
    for t in (SENDER.identity, *(p.text for p in SENDER.proof_points)):
        assert not hard_blockers(t), t
    keys = {p.key for p in SENDER.proof_points}
    assert all(set(a.proofs) <= keys and len(a.proofs) == 3 for a in AUDIENCES.values())


# ── matching the pitch to the reader ────────────────────────────────────────
@pytest.mark.parametrize("title,desc,company,want", [
    ("Founder & CEO", "healthy snacking brand", "House of Makhana", "brand"), ("Head of Data", "broadcaster", "BBC Studios", "data"),
    ("Partner", "", "McKinsey & Company", "consulting"), ("Principal", "a venture capital firm", "Sofina", "investing"),
    ("Co-Founder", "interview software", "BarRaiser", "founder"), ("QA Manager", "", "Adwen", "general"),
    ("Program Manager | Product Owner", "", "Equinix", "general")])
def test_audience(title, desc, company, want):
    assert audience_key(mk(title=title, company=company, co={"description": desc})) == want


def test_founders_get_the_founder_story_and_the_ask_names_a_role():
    l = mk(title="Founder & CEO", company="House of Makhana", co={"description": "healthy snacking brand"})
    assert fitted_proofs(l)[0].key == "nightwalk_founder"
    prompt = Drafter(FakeLLM(), "internship")._context(l)
    assert "part-time, remote growth analyst internship" in prompt and "Work I could take on: competitor pricing" in prompt
    assert "fame2_research" not in prompt       # only proof points that suit this reader are offered


# ── dates and namesakes ─────────────────────────────────────────────────────
def test_dates_come_from_the_source():
    today = date(2026, 12, 22)
    assert parse_date("3 weeks ago", today) == "2026-12-01"
    assert parse_date("Mon, 14 Dec 2026 10:00:00 GMT", today) == "2026-12-14"
    assert parse_date("06th February 2026", today) == "2026-02-06"
    assert fact_date("", "https://x.com/2025/04/09/news", "", "It launched a lab.", today) == "2025-04-09"
    assert fact_date("", "https://x.com/a", "", "Taco Bueno announced plans in 2007 to expand.", today) == "2007"
    assert fact_date("", "https://x.com/a", "", "It aims to reach 1.5 GW by March 2028.", today) == ""
    assert is_recent("2026-11", today) and not is_recent("2026", today) and not is_recent("2025-04-09", today)


def test_a_namesakes_article_is_not_about_the_lead():
    l = mk(first="Rohan", last="Mehra", company="McKinsey & Company", mail="rohan.mehra@mckinsey.com", linkedin="https://in.linkedin.com/in/rohan-m")
    assert not _is_about(l, "https://rohanmehra.example/paper", "Rohan Mehra: financial networks at the Bank of Canada")
    assert _is_about(l, "https://news.example/a", "Rohan Mehra, partner at McKinsey, on retail")
    assert _is_about(l, "https://www.linkedin.com/posts/rohan-m_retail-activity-1", "My notes on retail")
    assert not _is_about(l, "https://news.example/b", "Mehra said Rohan from McKinsey was late")


def test_employer_mentions_are_whole_words():
    assert not mentions_employer("Ace Hardware Corporation", "acehardware.com", "a good place to be")
    assert not mentions_employer("Tata Chemicals", "tatachemicals.com", "Tata Motors launched a car")
    assert mentions_employer("House of Makhana", "houseofmakhana.com", "The House of Makhana story")


def test_person_searches_always_name_the_company():
    search = FakeSearch()
    Researcher(Http(), Http(), search, FakeLLM(facts=[]), "internship").gather(mk(mail="ira@"))
    assert all('"Praxis Global Alliance"' in q for q in search.queries if '"Ira Shah"' in q)


def test_old_company_news_is_dropped_and_undated_news_is_not_a_signal():
    l = mk()
    srcs = [Source("S1", "https://n.example/2019/05/01/a", "Praxis opens a Pune office", "Praxis opened an office in Pune this week.", "news"),
            Source("S2", "https://n.example/b", "Praxis launches an AI practice", "Praxis launched an AI practice for retailers.", "news")]
    llm = FakeLLM(facts=[pick("S1.1", "Praxis opened an office in Pune", kind="expansion"),
                         pick("S2.1", "Praxis launched an AI practice for retailers", kind="launch")])
    r = Researcher(Http(), Http(), FakeSearch(), llm, "internship")
    facts, _ = r.extract(l, srcs)
    assert [f.claim for f in facts] == ["Praxis launched an AI practice for retailers"] and facts[0].date == ""
    assert r.hook_confidence(facts)[0] == "low"
    facts[0].date = utcnow().date().isoformat()
    assert r.hook_confidence(facts)[0] == "medium"


def test_recent_needs_a_dated_fact():
    fu = ["One more thought on pricing work. Would that help?", "No worries if not a fit — I won't keep emailing."]
    body = GOOD_BODY.replace("Praxis describes", "Praxis recently described")
    assert any("recent" in i for i in lint("Praxis data work", body, fu, "Madhur", recent_ok=False))
    assert not lint("Praxis data work", body, fu, "Madhur", recent_ok=True)
    own = GOOD_BODY.replace("I'm looking", "I've recently wrapped up at Yokohama. I'm looking")
    assert not lint("Praxis data work", own, fu, "Madhur", recent_ok=False)


# ── text defects ────────────────────────────────────────────────────────────
@pytest.mark.parametrize("bad", ["autonomous agents (F5).", "I built a pipeline (kpmg_sony_etl).", "raw data for Sony Entertainment", "see [S1.2]"])
def test_internal_notes_and_client_names_are_blocked(bad):
    assert hard_blockers(bad)


def test_never_claims_to_have_watched_or_read_their_work():
    fu = ["One more thought on pricing work. Would that help?", "No worries if not a fit — I won't keep emailing."]
    bad = GOOD_BODY.replace("Praxis describes", "I saw your pricing panel. Praxis describes")
    assert any("read or watched" in i for i in lint("Praxis data work", bad, fu, "Madhur"))
    assert not lint("Praxis data work", GOOD_BODY.replace("Praxis describes", "Your pricing panel was useful context. Praxis describes"), fu, "Madhur")


def test_formula_one_is_not_a_fact_id():
    assert not hard_blockers("Your F1 sponsorship and F5 rollout")


def test_clean_stored():
    assert clean_stored("Yonder also launched Culture Magnet recently.") == "Yonder also launched Culture Magnet."
    assert clean_stored("You recently launched X for Sony Entertainment.") == "You launched X for a large media client."


@pytest.mark.parametrize("person,want", [(Person(first_name="R", last_name="Prakash", full_name="R Prakash"), "Prakash"),
                                         (Person(first_name="VIKRAM", full_name="VIKRAM KUMAR DAS"), "Vikram"),
                                         (Person(first_name="nisha", full_name="nisha iyer"), "Nisha"),
                                         (Person(first_name="JP", full_name="JP Rao"), "JP")])
def test_greeting_names(person, want):
    assert person.greeting_name() == want


def test_subject_keeps_proper_nouns():
    l = mk(company="Equinix")
    l.dossier = ResearchDossier(facts=[Fact(id="F1", claim="The company broke ground on a data center in Turkey", source_url="u",
                                            evidence="e", verified=True)])
    assert normalize_subject("equinix turkey Expansion", proper_nouns(l)) == "Equinix Turkey expansion"
    assert normalize_subject("equinix ai Tools", proper_nouns(l)) == "Equinix AI tools"


def test_lines_starting_with_from_arrive_intact():
    m = Mime()
    m["To"], m["Subject"] = "a@acme.com", "x"
    m.set_content("Hi Ira,\n\nFrom another angle, I analysed 200+ SKUs.\n")
    assert b"\nFrom another angle" in wire_bytes(m).replace(b"\r\n", b"\n") and b">From" not in wire_bytes(m)


# ── parsing, location, time zones ───────────────────────────────────────────
@pytest.mark.parametrize("name,ok", [
    ("Driving Innovation in Insurance", False), ("Head of Adecco Indonesia", False), ("Podcast Host", False), ("IIMB’25", False),
    ("STRIVE BUSINESS SOLUTION Looking to hire best Talent", False), ("Ex-Google", False), ("SPJIMR 2023-25", False),
    ("Big Data Analytics", False), ("Origin Hiring", True), ("Founders Factory", True), ("Partners Group", True), ("Here We Flo", True),
    ("YCP (erstwhile Auctus Advisors)", True), ("Frontline Food Consultants & Engineers", True), ("Prime Video & Amazon Studios", True)])
def test_headlines_are_not_companies(name, ok):
    assert company_name_ok(name)[0] is ok


def test_company_after_an_at_sign():
    assert clean_company("Founder’s Office @ NextNation") == "NextNation"
    r = SearchResult("Dev Malhotra - Engagement Manager@Practus - IIMB’25 | LinkedIn", "https://in.linkedin.com/in/dev-m", "")
    assert parse_linkedin_result(r)["company"] == "Practus"


def test_search_city_is_never_the_persons_location(settings, tmp_path):
    hits = [SearchResult("Alan Roe - Principal - HP | LinkedIn", "https://www.linkedin.com/in/alan-roe", ""),
            SearchResult("Ira Shah - Principal - Acme Foods | LinkedIn", "https://in.linkedin.com/in/ira", "")]
    search = FakeSearch({"site:linkedin": hits})
    search.any_available = lambda: True
    store = Store(tmp_path / "s")
    SearchDiscovery(search, settings).run(store, 5)
    by = {l.person.first_name: l for l in store.all()}
    assert by["Alan"].person.location == "" and by["Alan"].legacy["search_geo"] and lead_timezone(by["Alan"]) == ""
    assert by["Ira"].region == "IN"         # LinkedIn's country subdomain is evidence


def test_region_evidence():
    assert infer_region("Frisco, Texas") == "US" and infer_region("", "", "outra.co.uk") == "UK"
    assert infer_region("", "https://www.linkedin.com/in/x", "hp.com") == "OTHER"
    assert region_from_company(mk(company="Bagrrys India Private Limited")) == "IN"
    assert region_from_company(mk(company="McKinsey & Company", co={"description": "offices in India"})) == ""
    assert clean_location("London, England, United Kingdom\nLinkedIn:") == "London, England, United Kingdom"
    assert clean_location("Noida Company: Frontline Food") == "Noida"


def test_unknown_zone_is_never_mailed_at_night_in_the_us(settings):
    l = mk(region="OTHER")
    assert not in_send_window(l, settings, datetime(2026, 12, 8, 8, 25, tzinfo=UTC))    # 3:25 AM in New York
    assert in_send_window(l, settings, datetime(2026, 12, 8, 14, 0, tzinfo=UTC))


def test_holidays_and_year_end_pause(settings):
    ten_ist = lambda m, d, y=2026: datetime(y, m, d, 5, 0, tzinfo=UTC)
    assert not in_send_window(mk(), settings, ten_ist(12, 25)) and in_send_window(mk(), settings, ten_ist(12, 28))
    assert not in_send_window(mk(), settings, ten_ist(1, 26, 2027)) and in_send_window(mk(region="UK"), settings, datetime(2027, 1, 26, 11, tzinfo=UTC))
    assert [followups_paused(settings, date(*d)) for d in ((2026, 12, 22), (2026, 12, 23), (2027, 1, 3), (2027, 1, 4))] == [False, True, True, False]


def test_followups_wait_out_the_break_but_openers_do_not(ctx, monkeypatch):
    ctx.s.followup_pause = ((1, 1), (12, 31))
    due = drafted(mk("ld_f", company="Acme Foods", mail="ira@acmefoods.com"), state=LeadState.SENT)
    due.sends = [SendRecord(step=0, sent_at=utcnow() - timedelta(days=9), subject="s", to=due.email)]
    ctx.store.save(due)
    ctx.store.save(drafted(mk("ld_o")))
    rep = P.run(ctx, ["send"])
    assert [(w["lead"], w["step"]) for w in rep.would_send] == [("ld_o", 0)]
    assert rep.stage("send").outcomes["followups_paused_holidays"] == 1


# ── replies ─────────────────────────────────────────────────────────────────
def msg(body, subject="Re: Praxis data work", cte="base64", **headers):
    m = Mime()
    m["Subject"] = subject
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    m.set_content(body, cte=cte)
    return email.message_from_bytes(m.as_bytes(), policy=email.policy.default)


def test_reply_classification():
    assert classify_reply(msg("Is there a role you are targeting? Sure, send your CV.")) == "replied"
    assert classify_reply(msg("Not interested, please remove me from your list.")) == "opted_out"
    assert classify_reply(msg("Happy to chat.\n\n-- \nAcme Ltd. To unsubscribe from our newsletter, click here.")) == "replied"
    assert classify_reply(msg("Sure, call me.\n\nOn Tue, 8 Dec 2026 at 10:00, Tanmay Kaper wrote:\n> I'll stop emailing. Not interested?")) == "replied"
    assert classify_reply(msg("I'm away until Monday.", subject="Automatic reply: Praxis data work")) == "auto_reply"
    assert classify_reply(msg("Thanks, I'll respond soon.", Auto_Submitted="auto-replied")) == "auto_reply"
    assert classify_reply(msg("My new email address is ira@newco.com.", subject="Automatic reply: x")) == "moved"
    at = datetime(2026, 12, 21, 5, 0, tzinfo=UTC)
    assert classify_reply(msg("Please note my email has changed.", Date="Mon, 21 Dec 2026 05:00:40 +0000"), at) == "moved"
    assert classify_reply(msg("Sure.", Date="Mon, 21 Dec 2026 05:20:00 +0000"), at) == "replied"


def test_moved_contact_stops_followups_and_keeps_the_new_address(ctx, monkeypatch):
    ctx.s.keys.sender_email, ctx.s.keys.gmail_app_password = "me@gmail.com", "pw"
    l = drafted(mk(), state=LeadState.SENT)
    l.sends = [SendRecord(step=0, sent_at=utcnow() - timedelta(days=2), subject="s", to=l.email)]
    ctx.store.save(l)
    auto = msg("I have left Praxis. Write to ira@newco.com or me@gmail.com.", subject="Automatic reply: s")
    monkeypatch.setattr(ctx.gmail, "_search", lambda mb, c: [b"1"] if "mailer-daemon" not in c else [])
    monkeypatch.setattr(ctx.gmail, "_fetch_message", lambda mb, n: auto)
    P.run(ctx, ["sync_replies"])
    P.run(ctx, ["sync_replies"])
    got = ctx.store.get("ld_1")
    assert got.state == LeadState.SENT and got.legacy["no_followups"] and got.legacy["new_email"] == "ira@newco.com"
    assert (ctx.s.state_dir / "events.jsonl").read_text().count("followups_stopped") == 1


# ── sending rules ───────────────────────────────────────────────────────────
def test_one_person_per_company(ctx):
    for i, first in enumerate(("Ann", "Bob", "Cy")):
        ctx.store.save(drafted(mk(f"ld_{i}", first=first, company="Capgemini", mail=f"{first.lower()}@capgemini.com")))
    ctx.s.randomize_sends = False
    assert len(P.run(ctx, ["send"]).would_send) == 1


def test_colleague_waits_for_the_cooldown(ctx):
    old = mk("ld_old", company="Capgemini", mail="ann@capgemini.com", state=LeadState.SENT)
    old.legacy["no_followups"] = True
    old.sends = [SendRecord(step=0, sent_at=utcnow() - timedelta(days=10), to=old.email)]
    ctx.store.save(old)
    ctx.store.save(drafted(mk("ld_new", company="Capgemini Invent", mail="bob@capgemini.com")))
    assert not P.run(ctx, ["send"]).would_send
    old.sends[0].sent_at -= timedelta(days=15)
    ctx.store.save(old)
    assert len(P.run(ctx, ["send"]).would_send) == 1


def test_past_employer_and_bad_text_never_send(ctx):
    ctx.store.save(drafted(mk("ld_k", company="KPMG India", mail="ira@kpmg.com")))
    ctx.store.save(drafted(mk("ld_t"), body="Hi Ira,\n\nI'm an intern at KPMG (F2).\n\nBest,\nTanmay Kaper"))
    assert not P.run(ctx, ["send"]).would_send
    assert ctx.store.get("ld_k").state == LeadState.DISQUALIFIED
    assert "send blocked" in ctx.store.get("ld_t").state_reason


def test_finder_guess_on_catch_all_is_not_sendable(settings, monkeypatch):
    v = Verifier(Http(sleep=lambda s: None), settings)
    monkeypatch.setattr(v.dns, "mx", lambda d: ("ok", ["mx"]))
    r = v.verify(EmailCandidate(email="ann@acme.com", source="hunter", confidence=85, provider_status="accept_all", catch_all_hint=True))
    assert r.status == EmailStatus.CATCH_ALL and not sendable(r, settings)


# ── one-off repair of the existing queue ────────────────────────────────────
def test_repair_queue(ctx):
    ctx.store.set_meta("cleanup_bad_companies_v1", "done")
    ctx.store.save(drafted(mk("ld_redo", company="Founder’s Office @ NextNation", mail="ira@nextnation.co")))
    ctx.store.save(mk("ld_slogan", first="Al", company="Driving Growth", mail="al@growth.com", state=LeadState.NEEDS_ENRICHMENT))
    ctx.store.save(drafted(mk("ld_kpmg", first="Tara", company="KPMG", mail="s@kpmg.com"), state=LeadState.NEEDS_REVIEW))
    guess = mk("ld_guess", first="Bo", company="Acme Foods", mail="bo@acmefoods.com")
    guess.candidates[0].provider_status = "accept_all"
    guess.verification.status, guess.verification.confidence = EmailStatus.CATCH_ALL, 82
    ctx.store.save(guess)
    sent = drafted(mk("ld_sent", first="Baby", last="Rao", company="Acme Analytics", mail="m@acmeanalytics.com"), state=LeadState.SENT)
    sent.person.full_name = "Baby Meena Rao"
    sent.sends = [SendRecord(step=0, sent_at=utcnow(), subject="s", to=sent.email)]
    sent.draft.messages[1].body = "Hi Baby,\n\nI rebuilt dashboards for Sony Entertainment.\n\nTanmay"
    ctx.store.save(sent)
    wrong = drafted(mk("ld_wrong", first="Jo", company="Head of Adecco Indonesia", mail="j@adecco.com"), state=LeadState.SENT)
    wrong.sends = [SendRecord(step=0, sent_at=utcnow(), subject="s", to=wrong.email)]
    ctx.store.save(wrong)
    P.repair_queue(ctx)
    get = ctx.store.get
    assert get("ld_redo").state == LeadState.VERIFIED and not get("ld_redo").draft and get("ld_redo").company.name == "NextNation"
    assert get("ld_slogan") is None and get("ld_kpmg").state == LeadState.DISQUALIFIED
    assert get("ld_guess").state == LeadState.NEEDS_ENRICHMENT and not sendable(get("ld_guess").verification, ctx.s)
    assert get("ld_sent").draft.step(1).body == "Hi Meena,\n\nI rebuilt dashboards for a large media client.\n\nTanmay"
    assert get("ld_wrong").legacy["no_followups"] and get("ld_wrong").sends
    before = [l.model_dump_json() for l in ctx.store.all()]
    P.repair_queue(ctx)                     # runs once
    assert [l.model_dump_json() for l in ctx.store.all()] == before


# ── Opus 5.6 ────────────────────────────────────────────────────────────────
def _claude(settings, handler):
    settings.keys.anthropic, settings.keys.gemini = "k", ""
    llm = LLM(Http(sleep=lambda s: None), settings)
    llm._anthropic = anthropic.Anthropic(api_key="k", max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    return llm


def test_opus_request_shape(settings):
    import json
    seen = {}

    def handler(req):
        seen.update(json.loads(req.content), beta=req.headers.get("anthropic-beta", ""))
        out = {"unsupported_claims": [], "style_issues": [], "verdict": "pass"}
        return httpx.Response(200, json={"id": "m", "type": "message", "role": "assistant", "model": seen["model"],
                                         "stop_reason": "end_turn", "stop_sequence": None,
                                         "content": [{"type": "thinking", "thinking": "", "signature": "s"}, {"type": "text", "text": json.dumps(out)}],
                                         "usage": {"input_tokens": 1, "output_tokens": 1}})

    from outreach.drafting import _Critique
    got = _claude(settings, handler).structured("writer", "sys", "hi", _Critique, max_tokens=1500, effort="high")
    assert got.verdict == "pass" and seen["model"] == "claude-opus-5-6"
    assert seen["max_tokens"] == 16000 and seen["output_config"]["effort"] == "high"      # thinking counts toward the limit
    assert seen["fallbacks"] == "default" and "server-side-fallback" in seen["beta"]
    assert not {"thinking", "temperature", "tool_choice"} & set(seen)


@pytest.mark.parametrize("text,category", [("Your credit balance is too low", "quota"), ("messages: bad input", "client_error")])
def test_opus_400s_fall_through(settings, text, category):
    llm = _claude(settings, lambda r: httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error", "message": text}}))
    from outreach.drafting import _Critique
    with pytest.raises(LLMError) as e:
        llm.structured("writer", "sys", "hi", _Critique)
    assert e.value.category == category and bool(llm.exhausted) is (category == "quota")
