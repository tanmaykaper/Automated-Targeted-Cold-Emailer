"""Idempotent reconciler: every tick advances whatever is due, from durable state.

A dropped or late GitHub cron no longer matters: the next tick sees the same state and does
the same work. Each lead is processed in isolation — one bad record or flaky provider can't
crash the batch — and the store is checkpointed after every stage (and after every live send).
"""
from __future__ import annotations

import logging
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Callable

from pydantic import ValidationError

from .dates import is_recent
from .drafting import Drafter, clean_stored, hard_blockers, recency_claim
from .enrich.domain import WEBMAIL, clean_company, company_name_ok, identity_ok, registrable, resolve_domain
from .enrich.finders import build_finders, pattern_candidates
from .http import Http, ProviderError
from .icp import (REGION_TZ, clean_location, detect_vertical, infer_region, is_excluded_company, region_from_company,
                  title_tier)
from .ingest.csv_import import ingest_dropins
from .ingest.discovery import ApolloDiscovery, SearchDiscovery
from .ingest.legacy import migrate_legacy
from .llm import LLM, LLMError
from .mailer import (Gmail, Suppression, daily_budget, day_bounds, followup_due, followups_paused, human_delay,
                     in_send_window, run_budget, week_bounds)
from .models import EmailStatus, Lead, LeadState, SendRecord, VerificationResult, norm_company, utcnow
from .research import Researcher
from .scoring import prequalify, score_lead
from .settings import Settings
from .store import Store
from .verify import ACCEPT_ALL_CONFIDENCE, Verifier, sendable
from .web import Search

log = logging.getLogger(__name__)

# Provider-side conditions: retried next tick without counting against the lead
NOT_LEADS_FAULT = {"circuit_open", "budget", "unavailable", "rate_limit", "quota", "timeout", "network", "server_error"}
MAX_STAGE_ATTEMPTS = 3


@dataclass
class StageStats:
    processed: int = 0
    outcomes: Counter = field(default_factory=Counter)
    errors: Counter = field(default_factory=Counter)
    notes: list[str] = field(default_factory=list)
    seconds: float = 0.0


@dataclass
class RunReport:
    stages: dict[str, StageStats] = field(default_factory=lambda: defaultdict(StageStats))
    started: float = field(default_factory=time.time)
    crashed: dict[str, str] = field(default_factory=dict)
    would_send: list[dict] = field(default_factory=list)
    sent: list[dict] = field(default_factory=list)

    def stage(self, name: str) -> StageStats:
        return self.stages[name]

    def systemic_failures(self) -> list[str]:
        """Stages where every attempt failed — the only condition that turns the workflow red."""
        out = [f"{k}: {v}" for k, v in self.crashed.items()]
        for name, st in self.stages.items():
            if st.processed >= 3 and sum(st.errors.values()) >= st.processed and not st.outcomes:
                top = st.errors.most_common(1)[0][0]
                out.append(f"{name}: all {st.processed} records failed ({top})")
        return out


class Context:
    def __init__(self, settings: Settings, store: Store | None = None, http: Http | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.s = settings
        self.store = store or Store(settings.state_dir)
        self.http = http or Http()
        self.fetch_http = Http(max_retries=1, read_timeout=12, sleep=sleep) if http is None else http
        self.search = Search(self.http, settings)
        # LLM calls fail over to the next model quickly instead of burning minutes on retries
        self.llm = LLM(Http(max_retries=1, sleep=sleep) if http is None else http, settings)
        self.verifier = Verifier(self.http, settings)
        self.finders = build_finders(self.http, settings)
        self.researcher = Researcher(self.http, self.fetch_http, self.search, self.llm, settings.outreach_mode)
        self.drafter = Drafter(self.llm, settings.outreach_mode)
        self.gmail = Gmail(settings)
        self.suppression = Suppression(settings.state_dir / "suppression.txt")
        self.report = RunReport()
        self.deadline = time.time() + settings.tick_budget_s
        self.followups_allowed = False
        self.sleep = sleep

    def out_of_time(self, reserve: float = 0) -> bool:
        return time.time() + reserve > self.deadline


# ── per-lead isolation ──────────────────────────────────────────────────────
def _each(ctx: Context, stage: str, leads: list[Lead], fn: Callable[[Lead], str], limit: int | None = None) -> None:
    st = ctx.report.stage(stage)
    for lead in leads[: limit if limit is not None else len(leads)]:
        if ctx.out_of_time(reserve=120):
            st.notes.append("stopped early: tick time budget reached")
            break
        st.processed += 1
        try:
            st.outcomes[fn(lead)] += 1
        except (ProviderError, LLMError) as e:
            _fail(ctx, stage, lead, e.category, str(e))
        except ValidationError as e:
            _fail(ctx, stage, lead, "data", str(e))
        except Exception as e:  # a bug must not kill the batch; it is surfaced in the summary
            log.exception("unexpected error in %s for %s", stage, lead.id)
            _fail(ctx, stage, lead, "bug", f"{type(e).__name__}: {e}")
        finally:
            ctx.store.save(lead)


def _fail(ctx: Context, stage: str, lead: Lead, category: str, msg: str) -> None:
    ctx.report.stage(stage).errors[category] += 1
    if category in NOT_LEADS_FAULT:
        return
    attempts = lead.record_error(stage, category, msg)
    if attempts >= MAX_STAGE_ATTEMPTS:
        lead.set_state(LeadState.NEEDS_REVIEW, f"{stage} failed {attempts}x ({category}): {msg[:160]}")


# ── stages ──────────────────────────────────────────────────────────────────
def stage_migrate(ctx: Context) -> None:
    res = migrate_legacy(ctx.store, ctx.s.state_dir / "legacy", ctx.s.outreach_mode)
    if "skipped" not in res:
        ctx.report.stage("migrate").outcomes.update({k: v for k, v in res.items() if isinstance(v, int)})
    cleanup_bad_companies(ctx)
    repair_queue(ctx)


def stop_followups(ctx: Context, lead: Lead, reason: str) -> None:
    """Keep the contact history (and keep watching for a reply) but send this person nothing more."""
    lead.legacy["no_followups"] = True
    lead.legacy["no_followups_reason"] = reason
    ctx.store.save(lead)
    ctx.store.event("followups_stopped", lead.id, reason=reason, email=lead.email)


def redraft(lead: Lead, reason: str) -> None:
    """Send an uncontacted, verified lead back through research, scoring and drafting."""
    lead.dossier = lead.score = lead.draft = None
    for stage in ("research", "score", "draft"):
        lead.attempts.pop(stage, None)
    lead.set_state(LeadState.VERIFIED, reason)


def repair_queue(ctx: Context) -> None:
    """One-off: apply the Dec 2026 rules to leads processed before them.

    Uncontacted: headline "companies" are deleted (the fixed parser can rediscover the person), past
    employers disqualified, finder-guessed catch-all mailboxes quarantined, and anything already
    researched or drafted is redone. Contacted: follow-ups stop where the person or company was wrong;
    the rest keep their follow-ups with the wording brought up to date."""
    if ctx.store.meta.get("repair_queue_v1"):
        return
    st = ctx.report.stage("migrate")
    for lead in list(ctx.store.all()):
        if lead.sends and all(s.legacy for s in lead.sends):
            continue        # v1 contacts are history only
        lead.company.name = clean_company(lead.company.name)
        _repair_location(lead)
        excluded, bad = is_excluded_company(lead), not company_name_ok(lead.company.name)[0]
        if lead.sends:
            if lead.state == LeadState.SENT and not lead.legacy.get("no_followups") and lead.draft:
                ok, why = identity_ok(lead)
                if excluded or not ok:
                    stop_followups(ctx, lead, "past employer" if excluded else f"identity check failed: {why}")
                    st.outcomes["followups_stopped"] += 1
                else:
                    _clean_followups(lead)
            ctx.store.save(lead)
            continue
        if bad:
            ctx.store.delete(lead.id)
            st.outcomes["deleted_bad_company"] += 1
            continue
        proof = next((c for c in lead.candidates if c.email.lower() == lead.email.lower()), None)
        if excluded:
            lead.set_state(LeadState.DISQUALIFIED, "past employer (profile.EXCLUDED_COMPANIES)")
            st.outcomes["disqualified_past_employer"] += 1
        elif (lead.verification and lead.verification.status == EmailStatus.CATCH_ALL and proof
                and proof.provider_status == "accept_all"):
            lead.verification.confidence = min(lead.verification.confidence, ACCEPT_ALL_CONFIDENCE)
            if lead.state != LeadState.DISQUALIFIED:
                lead.set_state(LeadState.NEEDS_ENRICHMENT, "catch-all domain; the finder could not check the mailbox")
            st.outcomes["quarantined_accept_all"] += 1
        elif (lead.state in (LeadState.RESEARCHED, LeadState.SCORED, LeadState.DRAFTED, LeadState.APPROVED)
                or lead.state == LeadState.NEEDS_REVIEW and lead.state_reason.startswith("QA failed")):
            redraft(lead, "redo under the Dec 2026 drafting rules")
            st.outcomes["requeued_for_redraft"] += 1
        ctx.store.save(lead)
    ctx.store.set_meta("repair_queue_v1", utcnow().date().isoformat())


def _repair_location(lead: Lead) -> None:
    """Search leads used to get the searched city as their location when the profile gave none."""
    if not lead.source.startswith("search:"):
        return
    lead.person.location = clean_location(lead.person.location)
    if lead.person.location and lead.source_detail.endswith(f" {lead.person.location} -jobs -hiring"):
        lead.legacy["search_geo"], lead.person.location = lead.person.location, ""
    lead.region = infer_region(lead.person.location, lead.person.linkedin_url, lead.company.domain)
    if lead.region not in REGION_TZ:
        lead.region = region_from_company(lead) or lead.region


def _clean_followups(lead: Lead) -> None:
    done = {s.step for s in lead.sends}
    for m in lead.draft.messages:
        if m.step not in done:      # the subject must keep matching the thread it replies to
            m.body = clean_stored(m.body)
            fix_greeting(m, lead)


def company_key(lead: Lead) -> str:
    """One employer, however the lead names it: the mailbox's domain, else the normalised name."""
    host = registrable(lead.email.split("@", 1)[1]) if "@" in lead.email else ""
    return host if host and host not in WEBMAIL else norm_company(lead.company.name)


def recent_company_contacts(ctx: Context, days: float, step0_only: bool) -> dict[str, set[str]]:
    """company_key → ids of leads emailed there in the last `days` days."""
    since, out = utcnow() - timedelta(days=days), defaultdict(set)
    for lead in ctx.store.all():
        if any(s.sent_at > since and (s.step == 0 or not step0_only) for s in lead.sends):
            out[company_key(lead)].add(lead.id)
    return out


def cleanup_bad_companies(ctx: Context) -> None:
    """One-off repair for leads parsed from Tavily before 2026-12-19 (company = '27 years 1 month…').
    Never-contacted ones are deleted so the fixed parser can rediscover them; contacted ones keep
    their history but get no more follow-ups."""
    if ctx.store.meta.get("cleanup_bad_companies_v1"):
        return
    st = ctx.report.stage("migrate")
    for lead in list(ctx.store.all()):
        if lead.sends:
            ok, why = identity_ok(lead)
            if not ok and lead.state == LeadState.SENT and not lead.legacy.get("no_followups"):
                stop_followups(ctx, lead, f"identity check failed: {why}")
                st.outcomes["followups_stopped_identity"] += 1
            continue
        if not company_name_ok(lead.company.name)[0]:
            ctx.store.delete(lead.id)
            st.outcomes["deleted_bad_company"] += 1
    ctx.store.set_meta("cleanup_bad_companies_v1", utcnow().date().isoformat())


def stage_sync_replies(ctx: Context) -> None:
    st = ctx.report.stage("sync_replies")
    if not ctx.s.can_send_mail:
        st.notes.append("no Gmail credentials — reply detection off, follow-ups disabled")
        return
    recent = [l for l in ctx.store.by_state(LeadState.SENT)
              if l.last_send and not l.last_send.legacy and utcnow() - l.last_send.sent_at < timedelta(days=30)]
    try:
        for lead in recent:
            st.processed += 1
            result = ctx.gmail.check_lead(lead)
            st.outcomes[result] += 1
            if result == "replied":
                lead.set_state(LeadState.REPLIED, "reply detected via IMAP")
            elif result == "opted_out":
                lead.set_state(LeadState.OPTED_OUT, "opt-out language in reply")
                ctx.suppression.add(lead.email, "opt-out")
            elif result == "bounced":
                lead.set_state(LeadState.BOUNCED, "bounce notification via IMAP")
                ctx.suppression.add(lead.email, "bounce")
            elif result == "moved" and not lead.legacy.get("no_followups"):
                new = lead.legacy.get("new_email", "")
                stop_followups(ctx, lead, "auto-reply says the address is no longer used" + (f"; new: {new}" if new else ""))
                st.notes.append(f"{lead.id}: address no longer used" + (", new address saved on the lead" if new else ""))
            if result in ("replied", "opted_out", "bounced"):
                ctx.store.event(result, lead.id, email=lead.email)
                ctx.store.save(lead)
        ctx.followups_allowed = True
    except (RuntimeError, OSError) as e:
        st.notes.append(f"IMAP failed ({e}) — follow-ups disabled this tick")
        ctx.followups_allowed = False


def stage_ingest(ctx: Context) -> None:
    res = ingest_dropins(ctx.store, ctx.s.inputs_dir, (ctx.s.state_dir / "apollo_imports",), ctx.s.outreach_mode)
    st = ctx.report.stage("ingest")
    for r in res:
        st.processed += r.get("rows", 0)
        st.outcomes["created"] += r.get("created", 0)
        st.outcomes["merged"] += r.get("merged", 0)
        st.outcomes["skipped_rows"] += r.get("skipped", 0)
        if r.get("error"):
            st.errors["bad_file"] += 1
            st.notes.append(f"{r['file']}: {r['error']}")
        if r.get("skipped_duplicate_of"):
            st.notes.append(f"{r['file']}: identical to {r['skipped_duplicate_of']} (skipped)")


def stage_discover(ctx: Context) -> None:
    st = ctx.report.stage("discover")
    week = utcnow().strftime("%G-W%V")
    done = ctx.store.meta.get("discovered_by_week", {}).get(week, 0)
    remaining = ctx.s.weekly_source_target - done
    backlog = len(ctx.store.by_state(LeadState.DISCOVERED, LeadState.ENRICHED, LeadState.VERIFIED))
    if remaining <= 0:
        st.notes.append(f"weekly target reached ({done}/{ctx.s.weekly_source_target})")
        return
    if backlog >= ctx.s.weekly_source_target:
        st.notes.append(f"backlog of {backlog} unprocessed leads — skipping discovery")
        return
    created = 0
    apollo = ApolloDiscovery(ctx.http, ctx.s)
    if apollo.enabled():
        res = apollo.run(ctx.store, remaining)
        created += res["created"]
        st.outcomes["apollo_api"] += res["created"]
    if created < remaining and (ctx.s.keys.serper or ctx.s.keys.tavily):
        res = SearchDiscovery(ctx.search, ctx.s).run(ctx.store, remaining - created)
        created += res["created"]
        st.outcomes["search"] += res["created"]
        st.processed += res["results"]
        if res["queries"] == 0 and res["last_error"]:
            st.errors["search_unavailable"] += 1
            st.notes.append(f"web search unavailable — {res['last_error']}. Top up Serper credits or add "
                            "TAVILY_API_KEY; meanwhile drop Apollo/LinkedIn CSV exports into inputs/")
        elif res["skipped_recent"] and res["queries"] == 0:
            st.notes.append(f"all {res['skipped_recent']} queries for this week's slot ran recently — none repeated")
    elif created < remaining:
        st.notes.append("no SERPER_API_KEY/TAVILY_API_KEY — web discovery off (DuckDuckGo is used for research only)")
    by_week = dict(ctx.store.meta.get("discovered_by_week", {}))
    by_week[week] = done + created
    ctx.store.set_meta("discovered_by_week", by_week)


def _verify_lead(ctx: Context, lead: Lead) -> str:
    tier, why = title_tier(lead.person.title)
    if tier is None:
        lead.set_state(LeadState.DISQUALIFIED, why)
        return "disqualified_title"
    if any(ctx.suppression.blocked(c.email) for c in lead.candidates):
        lead.set_state(LeadState.DISQUALIFIED, "on suppression list")
        return "suppressed"
    if is_excluded_company(lead):
        lead.set_state(LeadState.DISQUALIFIED, "past employer (profile.EXCLUDED_COMPANIES)")
        return "disqualified_past_employer"
    ok, why = company_name_ok(lead.company.name)
    if not ok:
        lead.set_state(LeadState.DISQUALIFIED, f"unusable company '{lead.company.name[:40]}': {why}")
        return "disqualified_company"
    if lead.state == LeadState.DISCOVERED:
        domain, conf, src = resolve_domain(lead, ctx.search, lambda d: ctx.verifier.dns.mx(d)[0] in ("ok", "implicit"))
        if domain:
            lead.company.domain, lead.company.domain_confidence, lead.company.domain_source = domain, conf, src
        lead.vertical = lead.vertical or detect_vertical(lead)
        lead.set_state(LeadState.ENRICHED, f"domain: {domain or 'unresolved'} ({src})")
        ctx.store.save(lead)  # checkpointed sub-step

    domain = lead.company.domain
    best: VerificationResult | None = None
    checked: set[str] = {c.email for c in lead.candidates if c.email in lead.legacy.get("checked_emails", [])}

    def try_candidates(cands) -> VerificationResult | None:
        nonlocal best
        for cand in cands:
            if cand.email in checked or ctx.store.email_known(cand.email, exclude_id=lead.id):
                continue  # already checked, or the mailbox belongs to another (possibly contacted) lead
            checked.add(cand.email)
            res = ctx.verifier.verify(cand)
            if sendable(res, ctx.s):
                return res
            if res.status != EmailStatus.INVALID and (best is None or res.confidence > best.confidence):
                best = res
        return None

    hit = try_candidates(list(lead.candidates))
    if not hit and domain:
        for finder in ctx.finders:
            if hit or finder.name in lead.tried_finders or not finder.enabled():
                continue
            lead.tried_finders.append(finder.name)
            new = [c for c in finder.find(lead, domain) if c.email.lower() not in {x.email.lower() for x in lead.candidates}]
            lead.candidates.extend(new)
            hit = try_candidates(new)
    if not hit and domain and (ctx.verifier.apis.available() or (ctx.s.smtp_probe_enabled and not ctx.verifier.smtp.disabled_reason)):
        pats = [c for c in pattern_candidates(lead, domain, limit=3) if c.email not in {x.email for x in lead.candidates}]
        lead.candidates.extend(pats)
        hit = try_candidates(pats)
    lead.legacy["checked_emails"] = sorted(checked)

    if hit:
        lead.email, lead.verification = hit.email, hit
        ok, why = identity_ok(lead)
        if not ok:
            lead.set_state(LeadState.NEEDS_ENRICHMENT, f"identity check failed: {why}")
            return "identity_mismatch"
        lead.set_state(LeadState.VERIFIED, f"{hit.status.value} ({hit.method}, confidence {hit.confidence})")
        return hit.status.value.lower()
    lead.verification = best
    if not lead.candidates:
        lead.set_state(LeadState.NEEDS_ENRICHMENT, "no email found" + ("" if domain else "; company domain unresolved"))
        return "no_email"
    if best is None:
        lead.set_state(LeadState.NEEDS_ENRICHMENT, "all candidate emails INVALID")
        return "invalid"
    lead.set_state(LeadState.NEEDS_ENRICHMENT, f"{best.status.value}: {best.reason}")
    return best.status.value.lower()


def stage_verify(ctx: Context) -> None:
    leads = ctx.store.by_state(LeadState.DISCOVERED, LeadState.ENRICHED)
    _each(ctx, "verify", leads, lambda l: _verify_lead(ctx, l))


def _research_lead(ctx: Context, lead: Lead) -> str:
    ok, why = prequalify(lead, ctx.s)
    if not ok:
        lead.set_state(LeadState.DISQUALIFIED, why)
        return "prequalify_failed"
    lead.dossier = ctx.researcher.build(lead)
    if lead.region not in REGION_TZ:
        lead.region = region_from_company(lead) or lead.region
    lead.set_state(LeadState.RESEARCHED, f"hook {lead.dossier.hook_confidence}; {len(lead.dossier.verified_facts())} verified facts")
    return f"hook_{lead.dossier.hook_confidence}"


def stage_research(ctx: Context) -> None:
    leads = ctx.store.by_state(LeadState.VERIFIED)
    leads.sort(key=lambda l: -(l.verification.confidence if l.verification else 0))
    _each(ctx, "research", leads, lambda l: _research_lead(ctx, l), limit=ctx.s.research_per_tick)


def _score(ctx: Context, lead: Lead) -> str:
    lead.score = score_lead(lead, ctx.s)
    if lead.score.tier == "C":
        lead.set_state(LeadState.DISQUALIFIED, f"Tier C ({lead.score.total}): {lead.score.rationale}")
        return "tier_c"
    lead.set_state(LeadState.SCORED, lead.score.rationale)
    return f"tier_{lead.score.tier.lower()}"


def stage_score(ctx: Context) -> None:
    _each(ctx, "score", ctx.store.by_state(LeadState.RESEARCHED), lambda l: _score(ctx, l))


def _draft(ctx: Context, lead: Lead) -> str:
    lead.draft = ctx.drafter.draft(lead)
    if lead.draft.qa and lead.draft.qa.passed:
        lead.set_state(LeadState.APPROVED if ctx.s.auto_approve else LeadState.DRAFTED, "QA passed")
        return "approved" if ctx.s.auto_approve else "drafted"
    issues = (lead.draft.qa.lint_issues + lead.draft.qa.critic_issues) if lead.draft.qa else []
    lead.set_state(LeadState.NEEDS_REVIEW, "QA failed after rewrite: " + "; ".join(issues[:4]))
    return "needs_review"


def stage_draft(ctx: Context) -> None:
    st = ctx.report.stage("draft")
    if not ctx.llm.available:
        st.notes.append("no LLM provider configured — leads wait at SCORED")
        return
    leads = ctx.store.by_state(LeadState.SCORED)
    leads.sort(key=lambda l: (l.score.tier if l.score else "Z", -(l.score.total if l.score else 0)))
    # Draft one person per company, and none where someone was just emailed: research would be stale by the send.
    busy = set(recent_company_contacts(ctx, ctx.s.company_cooldown_days, step0_only=True))
    busy |= {company_key(l) for l in ctx.store.by_state(LeadState.APPROVED, LeadState.DRAFTED)}
    ready = []
    for l in leads:
        if company_key(l) in busy:
            st.outcomes["waiting_company_cooldown"] += 1
        else:
            busy.add(company_key(l))
            ready.append(l)
    leads = ready
    _each(ctx, "draft", leads, lambda l: _draft(ctx, l) if ctx.llm.available else _no_llm(), limit=ctx.s.drafts_per_tick)
    if not ctx.llm.available:
        st.notes.append("all LLM models out of quota for this run — remaining leads wait for the next tick")


def _no_llm() -> str:
    raise LLMError("unavailable", "LLM quota exhausted for this run")


def fix_greeting(msg, lead: Lead) -> None:
    """Drafts written before the name rules may open 'Hi Baby,', 'Hi S,' or 'Hi SUNIL,' — use the real first name."""
    want = lead.person.greeting_name()
    names = {lead.person.first_name.lower(), *lead.person.display_name().lower().split()}
    m = re.match(r"\s*Hi ([^,\n]{1,40}),", msg.body)
    if want and m and m.group(1) != want and m.group(1).lower() in names:
        msg.body = f"Hi {want}," + msg.body[m.end():]


def undated_news(lead: Lead, text: str) -> str:
    """The word that calls something recent, if none of the facts the draft cites is dated recently."""
    facts = {f.id: f for f in (lead.dossier.verified_facts() if lead.dossier else [])}
    if any(is_recent(facts[i].date, utcnow()) for i in lead.draft.fact_ids if i in facts):
        return ""
    return recency_claim(text)


def stage_send(ctx: Context) -> None:
    st = ctx.report.stage("send")
    now = utcnow()
    week_sent = ctx.store.sends_between(*week_bounds(now))
    day_sent = ctx.store.sends_between(*day_bounds(now))
    today_cap = daily_budget(ctx.s, now.date().isoformat())
    this_run = run_budget(ctx.s)
    budget = min(this_run, today_cap - day_sent, ctx.s.weekly_send_cap - week_sent)
    queue: list[tuple[Lead, int]] = []
    if ctx.followups_allowed:
        queue += [(l, s) for l in ctx.store.by_state(LeadState.SENT) if (s := followup_due(l, ctx.s, now)) is not None]
    queue += [(l, 0) for l in ctx.store.by_state(LeadState.APPROVED)]
    queue.sort(key=lambda x: (x[1] == 0, x[0].score.tier if x[0].score else "Z", -(x[0].score.total if x[0].score else 0)))
    st.notes.append(f"caps: today {day_sent}/{today_cap}, week {week_sent}/{ctx.s.weekly_send_cap}, "
                    f"this run drew {this_run} → ≤{max(budget, 0)}; {len(queue)} queued; dry_run={ctx.s.dry_run}")
    if this_run == 0 and queue and today_cap - day_sent > 0:
        st.outcomes["skipped_run_random"] += len(queue)
        return
    if budget <= 0:
        st.outcomes["cap_reached"] += len(queue)
        return
    if not ctx.s.dry_run and not ctx.s.can_send_mail:
        st.notes.append("live mode but SENDER_EMAIL/GMAIL_APP_PASSWORD missing — nothing sent")
        return
    sent_now = 0
    openers = recent_company_contacts(ctx, ctx.s.company_cooldown_days, step0_only=True)
    today = recent_company_contacts(ctx, 1, step0_only=False)
    for lead, step in queue:
        if sent_now >= budget or ctx.out_of_time(reserve=ctx.s.max_send_delay_s + 60):
            break
        st.processed += 1
        if ctx.suppression.blocked(lead.email):
            lead.set_state(LeadState.OPTED_OUT, "suppressed")
            ctx.store.save(lead)
            st.outcomes["suppressed"] += 1
            continue
        if not sendable(lead.verification, ctx.s):
            lead.set_state(LeadState.NEEDS_ENRICHMENT, "verification no longer sendable")
            ctx.store.save(lead)
            st.outcomes["blocked_unverified"] += 1
            continue
        ok, why = identity_ok(lead)
        if not ok:
            # Possibly the wrong person: stop (also follow-ups) and leave it for a human to look at.
            lead.set_state(LeadState.NEEDS_REVIEW, f"identity check failed: {why}")
            ctx.store.save(lead)
            st.outcomes["blocked_identity"] += 1
            continue
        if is_excluded_company(lead):
            if step:
                stop_followups(ctx, lead, "past employer")
            else:
                lead.set_state(LeadState.DISQUALIFIED, "past employer (profile.EXCLUDED_COMPANIES)")
                ctx.store.save(lead)
            st.outcomes["blocked_past_employer"] += 1
            continue
        if step and followups_paused(ctx.s, now.date()):
            st.outcomes["followups_paused_holidays"] += 1
            continue
        if not ctx.s.force_window and not in_send_window(lead, ctx.s, now):
            st.outcomes["outside_window"] += 1
            continue
        # One new person per company per cooldown; never two colleagues on the same day, follow-ups included.
        key = company_key(lead)
        if (step == 0 and openers[key] - {lead.id}) or today[key] - {lead.id}:
            st.outcomes["company_cooldown"] += 1
            continue
        # An opener that was delivered is better proof of a mailbox than any re-check.
        if step == 0 and lead.verification and now - lead.verification.verified_at > timedelta(days=ctx.s.reverify_after_days):
            fresh = ctx.verifier.verify(next((c for c in lead.candidates if c.email == lead.email),
                                             lead.candidates[0]))
            lead.verification = fresh
            if not sendable(fresh, ctx.s):
                lead.set_state(LeadState.NEEDS_ENRICHMENT, f"re-verification: {fresh.status.value}")
                ctx.store.save(lead)
                st.outcomes["failed_reverify"] += 1
                continue
        msg = lead.draft.step(step)
        fix_greeting(msg, lead)
        problems = hard_blockers(f"{msg.subject if step == 0 else ''}\n{msg.body}")
        if step == 0 and (word := undated_news(lead, msg.body)):
            problems.append(f"calls undated news recent ('{word}')")
        if problems:
            if step:
                stop_followups(ctx, lead, "follow-up text blocked: " + "; ".join(problems)[:200])
            else:
                lead.set_state(LeadState.NEEDS_REVIEW, "send blocked: " + "; ".join(problems)[:200])
                ctx.store.save(lead)
            st.outcomes["blocked_text"] += 1
            continue
        info = {"lead": lead.id, "to": lead.email, "step": step, "subject": msg.subject,
                "tier": lead.score.tier if lead.score else "", "words": msg.word_count}
        if ctx.s.dry_run:
            ctx.report.would_send.append(info)
            ctx.store.event("dry_run_send", lead.id, step=step, subject=msg.subject)
            st.outcomes["dry_run"] += 1
            sent_now += 1
            if step == 0:
                openers[key].add(lead.id)
            today[key].add(lead.id)
            continue
        if step > 0 and not ctx.gmail.confirmed_sent(lead):
            st.outcomes["followup_unconfirmed_original"] += 1
            continue
        try:
            since = (lead.draft.created_at - timedelta(days=1))
            if ctx.gmail.already_sent(lead.email, msg.subject, step, since):
                st.outcomes["already_in_sent_folder"] += 1
                lead.sends.append(SendRecord(step=step, sent_at=now, subject=msg.subject, to=lead.email))
                lead.set_state(LeadState.SENT, "reconciled from Gmail Sent folder")
                ctx.store.save(lead)
                ctx.store.checkpoint()
                continue
            if sent_now:
                human_delay(ctx.s, ctx.sleep)
            rec = ctx.gmail.send(lead, step)
        except Exception as e:  # SMTP auth/network: stop sending this tick, keep lead approved
            st.errors["smtp"] += 1
            st.notes.append(f"send failed ({type(e).__name__}); stopping sends this tick")
            log.error("send failed for %s: %s", lead.id, e)
            break
        lead.sends.append(rec)
        lead.set_state(LeadState.SENT, f"step {step} sent")
        ctx.store.save(lead)
        ctx.store.event("sent", lead.id, step=step, to=lead.email, subject=msg.subject, message_id=rec.message_id)
        ctx.store.checkpoint()  # irreversible action → persist immediately
        ctx.report.sent.append(info)
        st.outcomes[f"sent_step{step}"] += 1
        sent_now += 1
        if step == 0:
            openers[key].add(lead.id)
        today[key].add(lead.id)


STAGES: dict[str, Callable[[Context], None]] = {
    "migrate": stage_migrate,
    "sync_replies": stage_sync_replies,
    "ingest": stage_ingest,
    "discover": stage_discover,
    "verify": stage_verify,
    "research": stage_research,
    "score": stage_score,
    "draft": stage_draft,
    "send": stage_send,
}


def run(ctx: Context, stages: list[str] | None = None) -> RunReport:
    for name in stages or list(STAGES):
        if name not in STAGES:
            log.warning("unknown stage %s", name)
            continue
        if ctx.out_of_time(reserve=60):
            ctx.report.stage(name).notes.append("skipped: tick time budget reached")
            continue
        t0 = time.time()
        log.info("── stage %s ──", name)
        try:
            STAGES[name](ctx)
        except Exception as e:  # stage-level crash: record, checkpoint, continue with the next stage
            log.exception("stage %s crashed", name)
            ctx.report.crashed[name] = f"{type(e).__name__}: {e}"
        finally:
            ctx.report.stage(name).seconds += time.time() - t0
            ctx.store.checkpoint()
    ctx.gmail.close()
    return ctx.report
