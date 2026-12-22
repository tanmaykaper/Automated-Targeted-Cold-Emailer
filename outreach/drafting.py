"""Cold-email drafting + QA gate (lint → LLM critic → one rewrite → NEEDS_REVIEW)."""
from __future__ import annotations

import logging
import re

from pydantic import BaseModel, Field

from .dates import is_recent, is_stale
from .enrich.domain import FUNCTION_WORDS
from .icp import audience, fitted_proofs, outreach_goal
from .llm import LLM, LLMError
from .models import EmailDraft, EmailMessage, Fact, Lead, QAReport, utcnow
from .profile import CONFIDENTIAL_NAMES, FORMER_EMPLOYERS, MODE_GOALS, SENDER

log = logging.getLogger(__name__)

SIGN_OFF = f"Best,\n{SENDER.full_name}\nBSc Economics, NMIMS Mumbai '27 · {SENDER.linkedin}"
FOLLOWUP_SIGN_OFF = SENDER.first_name

BANNED_PHRASES = (
    "hope this email finds you", "hope this finds you", "hope you're doing well", "hope you are doing well",
    "i hope you", "i came across", "came across your", "i was impressed", "impressed by", "impressive",
    "your journey", "delve", "synergy", "synergies", "game-changer", "game changer", "i am reaching out",
    "i'm reaching out", "reaching out to", "i wanted to reach out", "passionate", "thrilled", "eager",
    "leverage", "aligns with", "align with", "aligned with", "resonate", "resonated", "esteemed", "humbly",
    "cutting-edge", "cutting edge", "pick your brain", "touch base", "circle back", "circling back",
    "just following up", "bumping this", "value-add", "fast-paced", "in today's", "unlock", "elevate",
    "seamless", "revolutioniz", "testament", "tapestry", "kindly", "dear sir", "dear ma'am", "to whom it may concern",
    "i would love to", "i'd love to", "excited to", "inspiring", "admire", "fascinat", "deeply", "truly",
    "my name is", "quick question", "attached my", "i have attached", "please find attached", "as an ai language", "as an ai model",
    "rest assured", "look forward to hearing", "at your earliest convenience", "rigorous", "hands-on experience",
    "deep expertise", "this helped streamline",
)
SPAM_WORDS = (
    "free", "guarantee", "act now", "urgent", "100%", "risk-free", "click here", "limited time", "winner",
    "no obligation", "opportunity of a lifetime", "$$$", "cash", "earn money", "special promotion", "offer expires",
)
PLACEHOLDER_RX = re.compile(r"\{\{.*?\}\}|\{[a-z_]+\}|\[[A-Z][A-Za-z ]+\]|<[A-Z][A-Za-z ]+>|\bXX+\b|\bTBD\b|\blorem\b", re.I)
URL_RX = re.compile(r"https?://|www\.|\b[a-z0-9-]+\.(com|io|in|co|org|net)\b/?", re.I)


# Internal notes that leaked into sent emails: "(F2)", "[S1.3]", "(kpmg_sony_etl)".
LEAK_RX = re.compile(r"[(\[]\s*(?:facts?\s+|source\s+)?[FS]\d+(?:\.\d+)?(?:\s*[,&]\s*[FS]\d+(?:\.\d+)?)*\s*[)\]]"
                     r"|\b[a-z]+(?:_[a-z0-9]+)+\b")
RECENCY_RX = re.compile(
    r"\brecent(?:ly)?\b|\bnewly\b|\blatest\b|\b(?:this|last|past) (?:week|month|quarter)\b|"
    r"\bjust (?:launched|announced|opened|raised|closed|joined|released|published|expanded|acquired|signed|won)\b|"
    r"(?:[’']s|\bits|\byour|\btheir|\bthe) new (?!york|delhi|zealand|jersey|mumbai)", re.I)
_SELF_RECENT = re.compile(r"\bI(?:[’'](?:ve|m)| have)? (?:just|recently)\b[^.!?]*", re.I)
_NOW_WORKING = re.compile(r"\bcurrent(?:ly)?\b|\binterning\b|\bintern\b|\bI(?: am|[’']m) (?:at|with)\b|\bI work\b", re.I)
_PAST = re.compile(r"\b(?:was|were|former|formerly|previous|previously|finished|completed|ended|last summer)\b", re.I)


_CLAIMS_READING = re.compile(r"\bI(?:[’']ve| have)? (?:just |recently )?(?:saw|seen|watched|heard|listened to|read|enjoyed|attended|followed)\b"
                             r"[^.!?\n]{0,30}\b(?:your|you)\b", re.I)
# Always written this way in a subject line, whatever the model did
_SUBJECT_TERMS = {w.lower(): w for w in ("AI", "ML", "ETL", "SAP", "SQL", "BI", "D2C", "FMCG", "B2B", "SaaS", "Python", "India",
                                         "Mumbai", "Delhi", "London", "Singapore", "Dubai")}


def recency_claim(text: str) -> str:
    """The word that calls something about the reader recent or new ('' if none). Tanmay's own 'I recently…' is fine."""
    m = RECENCY_RX.search(_SELF_RECENT.sub("", text))
    return m.group(0).strip() if m else ""


def claims_former_job(text: str) -> str:
    """The sentence that says or implies Tanmay still works at a past employer, or ''."""
    for sent in re.split(r"(?<=[.!?])\s+|\n+", text):
        if (any(re.search(rf"\b{e}\b", sent, re.I) for e in FORMER_EMPLOYERS)
                and _NOW_WORKING.search(sent) and not _PAST.search(sent)):
            return sent.strip()
    return ""


def hard_blockers(text: str) -> list[str]:
    """Defects no email may be sent with. Checked when drafting and again just before every send."""
    issues = []
    if m := LEAK_RX.search(text):
        issues.append(f"internal reference in the text: '{m.group(0)}'")
    if m := PLACEHOLDER_RX.search(text):
        issues.append(f"placeholder/merge-tag leak: '{m.group(0)}'")
    if sent := claims_former_job(text):
        issues.append(f"implies a finished job is current: '{sent[:90]}'")
    for name in CONFIDENTIAL_NAMES:
        if re.search(rf"\b{name}\b", text, re.I):
            issues.append(f"names a client: '{name}'")
    return issues


def clean_text(text: str) -> str:
    """Typographic characters that make a plain email look machine-written."""
    return text.translate(str.maketrans({"\u2011": "-", "\u202f": " ", "\u00a0": " ", "\u200b": None}))


def clean_stored(text: str) -> str:
    """Bring an email drafted before Dec 2026 up to today's rules: client unnamed, no undated 'recently'."""
    text = clean_text(text)
    text = re.sub(r"Sony Entertainment(['’]s) raw (?:BARC )?viewership", r"a large media client\1 raw TV viewership", text)
    text = re.sub(r"\bSony(?: Entertainment)?\b", "a large media client", text)
    return re.sub(r"\s+recently\b|\brecently\s+", lambda m: " " if m.group(0)[:1].isspace() and m.group(0)[-1:].isspace()
                  else "", text)


class _Draft(BaseModel):
    subject: str = Field(description="2-5 words, lowercase except proper nouns/acronyms")
    body: str = Field(description="Starts with 'Hi <first name>,' then blank line; 65-110 words; NO sign-off/signature")
    followup_1: str = Field(description="< 60 words, new angle, ends with a simple question; NO greeting line, NO signature")
    followup_2: str = Field(description="< 45 words, gracious close with an easy out; NO greeting line, NO signature")
    fact_ids: list[str] = Field(description="Ids of the verified facts the email relies on")
    proof_point: str = Field(description="Key of the sender proof point used")
    angle: str = Field(description="One line: the outreach angle used")


class _Critique(BaseModel):
    unsupported_claims: list[str] = Field(description="Claims about recipient/company not supported by the facts, or sender claims not in the proof points")
    style_issues: list[str] = Field(description="Generic, salesy, robotic, flattering or awkward phrasing; weak subject; pushy CTA")
    verdict: str = Field(description="'pass' only if there are no unsupported claims and no serious style issues, else 'fail'")


REGION_TONE = {
    "IN": "Indian senior professional: warm, respectful and direct; no flattery, no 'Sir/Ma'am'.",
    "UK": "UK reader: understated and precise; no hype.",
    "US": "US reader: direct and brisk; get to the point in line one.",
    "US_W": "US reader: direct and brisk; get to the point in line one.",
    "SG": "Singapore reader: precise, professional, efficient.",
    "ME": "Gulf reader: courteous and professional, still concise.",
    "EU": "European reader: clear, factual, unembellished.",
    "AU": "Australian reader: relaxed, plain-spoken, no corporate jargon.",
}

WRITER_SYSTEM = f"""You write first-touch cold emails for {SENDER.full_name}, a final-year economics student at NMIMS Mumbai,
to senior professionals. The only goal of email 1 is to earn a reply. Write like a sharp, well-prepared 21-year-old
who respects the reader's time — specific, plain, human. Never like a salesperson, a template, or an AI.

HARD RULES
1. Subject: 2-5 words, lowercase (keep proper nouns/acronyms as written), reads like a note between colleagues.
   No "!", no ":", no emojis, no "quick question", no "opportunity", no clickbait. It must name something specific
   to THEM or to the overlap (their report/practice/news, or the concrete skill you bring) — never a generic
   category like "strategy consulting at X". Good shapes: "your bank-ai report", "bcg x data pipelines",
   "kearney energy + data", "econ student, python etl work".
2. Body starts "Hi <first name>," on its own line, then a blank line.
3. Opening line:
   - If ANY verified fact exists (person or company), open with one plain, specific observation from the most specific
     one (cite its id in fact_ids). Say what you noticed, not how you feel about it — no compliments, no adjectives
     like impressive/inspiring. A fact about the PERSON (their article, talk, post) beats any company news.
     After that prefer launches, reports, initiatives and named offerings over generic descriptions.
   - Every fact is labelled with its date. Only a fact marked RECENT may be called recent, new, latest or just
     announced. For UNDATED or OLD facts say what it is, with no hint of when ("Yonder's Decode launch", never
     "you recently launched Decode"); for an OLD one you may name the year.
   - Only if there are NO verified facts: open with who you are and why you're writing to this person at this firm,
     in one honest sentence.
   - Never describe the reader's personal remit ("your role leading X", "you oversee Y") unless a fact states it —
     their title is all you know. Never describe what people in their job "often" do. Never claim you read,
     watched or heard their work ("I saw your panel"): name the work instead ("Your panel on delivery prices…").
   - If the only facts are descriptions of what the company does, don't recite them back: they know. Say in one
     sentence why you're writing to them, with that detail as the reason.
4. Bridge: 1-2 sentences linking their context to ONE proof point, using its concrete detail. Use the FIRST one
   listed (chosen for this reader) and keep the SECOND for follow-up 1.
   Use only the proof-point text given. Do not add outcomes, benefits or adjectives the proof point doesn't state
   (no "this helped streamline…", "rigorous", "hands-on", "deep expertise"). No resume dumps, no self-praise.
   Tanmay's KPMG internship is FINISHED: write "At KPMG I built…", never "I'm an intern at KPMG" or "currently".
   Never name a client.
5. Ask: one sentence that names the exact role under ASK and one concrete thing from "Work I could take on", so the
   reader never has to ask what the role is. Then one low-friction question.
   Say "part-time", never a number of hours. No calendar links, no meeting lengths, no "this week". Don't beg; don't
   apologise for writing.
6. Voice: warm and direct, contractions are fine (I'm, I've), short sentences. Body is 65-110 words (count them). Plain text, 2-4 short paragraphs, no bullets, no links, no attachments
   mentioned, no sign-off or signature (the system adds it).
7. Follow-up 1 (< 60 words, sent a week later in the same thread): lead straight with a genuinely different angle —
   a second offered proof point or another fact — and one line on why it matters to them; end with a simple question
   that names the role again.
   Don't restate company slogans. Never "just following up", "bumping", "circling back".
8. Follow-up 2 (< 45 words, final): short and gracious; offer an easy out ("if this isn't a fit, no worries — I won't
   keep emailing") and optionally ask who else might be right to talk to.
9. Never use these words/phrases: {", ".join(sorted(set(BANNED_PHRASES)))}.
10. Never invent facts about the recipient, the company, or the sender. If unsure, leave it out.
11. Fact ids (F1) and proof-point keys are for the structured fields only. Never write them in the subject or text."""

CRITIC_SYSTEM = """You are a strict reviewer of cold emails before they are sent. Check the draft against the
verified facts and the sender proof points ONLY.
- unsupported_claims: statements about the recipient, their company or their work that the facts do not support
  (including any description of the recipient's personal remit beyond their title), and statements about the sender
  not present in the identity/proof points — including added outcomes or benefits ("this helped streamline…").
  Paraphrase is fine; new specifics are not. The sender stating their own goal or why they chose to write is fine.
- Also unsupported: calling something recent, new, latest or just announced unless its fact is marked RECENT; saying
  or implying the sender still works at KPMG; naming a client. The role, availability and tasks under SENDER ASK are
  approved: do not flag them.
- style_issues: only real problems a busy senior reader would notice — flattery, lecturing the reader about their
  own job, generic self-descriptions ("I combine rigorous coursework with…"), filler sentences, salesy tone, clichés,
  a vague or clickbait subject, a pushy or calendar-style CTA.
- verdict: "pass" if there are no unsupported claims and no serious style issue; minor nitpicks still pass.
Be concrete. Empty lists are fine."""


def normalize_subject(subject: str, proper: dict[str, str] | None = None) -> str:
    """Internal-looking subjects: lowercase everything except acronyms (ETL, AI, BCG) and the proper nouns
    given (lowercase → correct form); strip end punctuation."""
    proper = proper or {}

    def fix(w: str) -> str:
        m = re.match(r"^(\W*)(.*?)((?:['’]s)?\W*)$", w)
        lead, core, tail = m.groups()
        if core.lower() in proper:
            return lead + proper[core.lower()] + tail
        return w if w.isupper() or any(c.isdigit() for c in w) else w.lower()

    return " ".join(fix(w) for w in clean_text(subject).strip().rstrip(".!?:").split())


def proper_nouns(lead: Lead) -> dict[str, str]:
    """Names a subject line must not lowercase: the company, the person, and names inside verified facts."""
    out: dict[str, str] = dict(_SUBJECT_TERMS)
    for f in lead.dossier.verified_facts() if lead.dossier else []:
        words = f.claim.split()
        if sum(w[:1].islower() for w in words) * 2 < len(words):
            continue        # a Title Case headline says nothing about which words are names
        for w in words[1:]:
            core = re.sub(r"['’]s$", "", w.strip(".,;:()\"'“”’"))
            if re.fullmatch(r"[A-Z][A-Za-zÀ-ÿ-]{2,}", core):
                out[core.lower()] = core
    for w in re.findall(r"[A-Za-zÀ-ÿ0-9]+", f"{lead.company.name} {lead.person.display_name()}"):
        if len(w) >= 2 and w.lower() not in FUNCTION_WORDS and not w.islower():
            out[w.lower()] = w.capitalize() if w.isupper() and len(w) > 5 else w
    return out


def lint(subject: str, body: str, followups: list[str], first_name: str, recent_ok: bool = True) -> list[str]:
    """`recent_ok`: does a fact the draft cites carry a date recent enough to call something new?"""
    issues = []
    if len(first_name.replace(".", "")) < 2:
        issues.append(f"no usable first name to greet ('{first_name}')")
    sw = subject.split()
    if not 2 <= len(sw) <= 5:
        issues.append(f"subject has {len(sw)} words (want 2-5)")
    if re.search(r"[!:]|\?\?", subject):
        issues.append("subject contains salesy punctuation")
    if sum(1 for w in sw if w[:1].isupper()) > max(2, len(sw) // 2 + 1) and not subject.isupper():
        issues.append("subject is Title Case — should read lowercase/natural")
    if subject.isupper() and len(subject) > 4:
        issues.append("subject is ALL CAPS")
    wc = len(re.findall(r"[A-Za-z0-9'’\-]+", body))
    if not 60 <= wc <= 120:     # a little slack: a good email is not worth losing over a word or two
        issues.append(f"body is {wc} words (want 65-110)")
    if not re.match(rf"^\s*(hi|hello|hey)\s+{re.escape(first_name)}\b", body, re.I):
        issues.append(f"body must open with 'Hi {first_name},'")
    for i, fu in enumerate(followups, 1):
        n = len(re.findall(r"[A-Za-z0-9'’\-]+", fu))
        limit, slack = (60, 5) if i == 1 else (45, 5)
        if n == 0 or n >= limit + slack:
            issues.append(f"follow-up {i} is {n} words (want 1-{limit - 1})")
    everything = "\n".join([subject, body, *followups])
    low = everything.lower()
    for p in BANNED_PHRASES:
        if p in low:
            issues.append(f"banned phrase: '{p}'")
    spam_scan = re.sub(r"feel free|free time|free to", "", low)
    for w in SPAM_WORDS:
        if re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", spam_scan):
            issues.append(f"spam-trigger word: '{w}'")
    issues += hard_blockers(everything)
    if m := _CLAIMS_READING.search(everything):
        issues.append(f"claims Tanmay read or watched something ('{m.group(0)}'): name the work instead")
    if not recent_ok and (word := recency_claim(everything)):
        issues.append(f"implies something is recent ('{word}') but no cited fact is dated within 6 months")
    if URL_RX.search(body) or any(URL_RX.search(f) for f in followups):
        issues.append("contains a link (keep email 1 and follow-ups link-free)")
    if everything.count("!") > 1:
        issues.append("too many exclamation marks")
    if re.search(r"(best|regards|cheers|thanks),?\s*\n\s*tanmay", low):
        issues.append("contains a sign-off (the system adds it)")
    return issues


class Drafter:
    def __init__(self, llm: LLM, mode: str):
        self.llm = llm
        self.mode = mode

    @staticmethod
    def _dated(f: Fact) -> str:
        now = utcnow()
        when = (f"RECENT, {f.date}" if is_recent(f.date, now) else f"OLD, {f.date}" if is_stale(f.date, now)
                else f"dated {f.date}, not recent" if f.date else "UNDATED")
        return f"{f.id} [{f.about}/{f.kind}; {when}] {f.claim}"

    def _ask(self, lead: Lead) -> str:
        return (f"Role: {outreach_goal(lead, self.mode)} ({MODE_GOALS[self.mode]['availability']})\n"
                f"Work I could take on: {audience(lead).work}")

    def _context(self, lead: Lead) -> str:
        d = lead.dossier
        facts = d.verified_facts() if d else []
        fact_txt = "\n".join(self._dated(f) for f in facts) or "(none)"
        angles = "\n".join(f"- {a.angle} (facts {', '.join(a.fact_ids) or '-'}; proof {a.proof_point or '-'})"
                           for a in (d.angles if d else [])) or "(none)"
        goal = MODE_GOALS[self.mode]
        tier = lead.score.tier if lead.score else "B"
        depth = ("TIER A — bespoke 1:1: make it unmistakably written for this one person; use the person-level fact "
                 "if there is one." if tier == "A" else
                 "TIER B — tailored to their role and company; one sharp company/role observation is enough.")
        return f"""Today: {utcnow().date().isoformat()}

RECIPIENT
Name: {lead.person.display_name()} (first name: {lead.person.greeting_name()})
Title: {lead.person.title}
Company: {lead.company.name}
Location: {lead.person.location or 'unknown'}
Tone: {REGION_TONE.get(lead.region, 'International reader: clear, direct, warm.')}
{depth}

RESEARCH (hook confidence: {d.hook_confidence if d else 'low'} — {d.hook_reason if d else ''})
Company summary: {d.company_summary if d else ''}
Role scope (inference): {d.role_scope if d else ''}
Verified facts:
{fact_txt}
Suggested angles:
{angles}

SENDER
Identity (may be stated freely): {SENDER.identity}
Proof points (first for email 1, second for follow-up 1, third only if one of those clearly doesn't fit; key: text):
""" + "\n".join(f"- {p.key}: {p.text}" for p in fitted_proofs(lead)) + f"""

ASK
{self._ask(lead)}
Example closing questions (adapt, don't copy verbatim): {' | '.join(goal['soft_asks'])}"""

    def _write(self, lead: Lead, feedback: list[str] | None) -> _Draft:
        prompt = self._context(lead)
        if feedback:
            prompt += "\n\nYOUR PREVIOUS DRAFT FAILED REVIEW. Fix every issue:\n- " + "\n- ".join(feedback[:12])
        return self.llm.structured("writer", WRITER_SYSTEM, prompt, _Draft, max_tokens=3000, effort="high")

    def _critic(self, lead: Lead, dr: _Draft) -> list[str]:
        d = lead.dossier
        facts = "\n".join(self._dated(f) for f in (d.verified_facts() if d else [])) or "(none)"
        proof = f"- {SENDER.identity}\n" + "\n".join(f"- {p.text}" for p in SENDER.proof_points)
        prompt = (f"VERIFIED FACTS about {lead.person.display_name()} / {lead.company.name} "
                  f"(title: {lead.person.title}):\n{facts}\n\nSENDER PROOF POINTS:\n{proof}\n\n"
                  f"SENDER ASK\n{self._ask(lead)}\n\n"
                  f"DRAFT\nSubject: {dr.subject}\n\n{dr.body}\n\nFollow-up 1:\n{dr.followup_1}\n\nFollow-up 2:\n{dr.followup_2}")
        c = self.llm.structured("writer", CRITIC_SYSTEM, prompt, _Critique, max_tokens=1500, effort="medium")
        issues = [f"unsupported claim: {x}" for x in c.unsupported_claims]
        if c.verdict.strip().lower() != "pass":
            issues += [f"style: {x}" for x in c.style_issues]
        return issues

    def _check(self, lead: Lead, dr: _Draft) -> tuple[list[str], list[str]]:
        dr.subject = normalize_subject(dr.subject, proper_nouns(lead))
        dr.body, dr.followup_1, dr.followup_2 = (clean_text(t) for t in (dr.body, dr.followup_1, dr.followup_2))
        first = lead.person.greeting_name()
        valid = {f.id: f for f in (lead.dossier.verified_facts() if lead.dossier else [])}
        recent_ok = any(is_recent(valid[i].date, utcnow()) for i in dr.fact_ids if i in valid)
        lint_issues = lint(dr.subject, dr.body, [dr.followup_1, dr.followup_2], first, recent_ok)
        bad_ids = [i for i in dr.fact_ids if i not in valid]
        if bad_ids:
            lint_issues.append(f"cites unknown/unverified fact ids {bad_ids}")
        critic = [] if lint_issues else self._critic(lead, dr)
        return lint_issues, critic

    def draft(self, lead: Lead) -> EmailDraft:
        """Raises LLMError on provider failure. Returns a draft whose qa.passed decides APPROVED vs NEEDS_REVIEW."""
        dr = self._write(lead, None)
        lint_issues, critic = self._check(lead, dr)
        attempts = 1
        if lint_issues or critic:
            log.info("draft for %s failed QA (%d lint, %d critic) — rewriting once: %s", lead.id, len(lint_issues),
                     len(critic), " | ".join((lint_issues + critic)[:4])[:500])
            dr = self._write(lead, lint_issues + critic)
            lint_issues, critic = self._check(lead, dr)
            attempts = 2
        subject = dr.subject.strip().rstrip(".")
        msgs = [EmailMessage(step=0, subject=subject, body=dr.body.strip() + "\n\n" + SIGN_OFF),
                EmailMessage(step=1, subject=f"Re: {subject}", body=f"Hi {lead.person.greeting_name()},\n\n".replace(" ,", ",")
                             + dr.followup_1.strip() + f"\n\n{FOLLOWUP_SIGN_OFF}"),
                EmailMessage(step=2, subject=f"Re: {subject}", body=f"Hi {lead.person.greeting_name()},\n\n".replace(" ,", ",")
                             + dr.followup_2.strip() + f"\n\n{FOLLOWUP_SIGN_OFF}")]
        return EmailDraft(messages=msgs, angle=dr.angle, fact_ids=dr.fact_ids, proof_point=dr.proof_point,
                          model=self.llm.model("writer"),
                          qa=QAReport(passed=not (lint_issues or critic), lint_issues=lint_issues,
                                      critic_issues=critic, attempts=attempts))


__all__ = ["Drafter", "lint", "normalize_subject", "hard_blockers", "recency_claim", "clean_stored", "LLMError", "SIGN_OFF"]
