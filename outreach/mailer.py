"""Sending (Gmail SMTP) + reply/bounce/opt-out detection (Gmail IMAP), same App Password.

Safety rails:
  * DRY_RUN defaults to true; nothing leaves the machine unless DRY_RUN=false.
  * Only APPROVED leads with a sendable verification (VERIFIED, or CATCH_ALL ≥ threshold).
  * Recipient-local send windows (weekdays, business hours, no public holidays), daily/weekly/per-tick
    caps, randomised human-like gaps between sends. Follow-ups pause over the year-end break.
  * Suppression list (opt-outs, bounces, manual) is checked on every send.
  * Before a live send, Gmail's Sent folder is checked for an earlier message to the recipient,
    so a crashed run can never double-send.
  * Follow-ups are only sent when IMAP confirms there's no reply or bounce.
"""
from __future__ import annotations

import email
import email.policy
import email.utils
import imaplib
import logging
import random
import re
import smtplib
import time
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage as MimeMessage
from pathlib import Path
from zoneinfo import ZoneInfo

from .icp import lead_timezone
from .models import Lead, LeadState, SendRecord, utcnow
from .settings import Settings
from .verify import sendable
from .web import html_to_text

log = logging.getLogger(__name__)

OPT_OUT_RX = re.compile(
    r"\b(?:remove me|unsubscribe me|please unsubscribe|stop (?:emailing|contacting|messaging)|not interested|"
    r"do not (?:contact|e-?mail)|don['’]t (?:contact|e-?mail)|take me off|opt(?:ing)? out)\b|\A\W*unsubscribe\b", re.I)
_AUTO_SUBJECT = re.compile(r"^\s*(?:automatic reply|auto(?:matic)?[- ]?(?:reply|response|responder)|autoreply|"
                           r"out of (?:the )?office|ooo\b|away from (?:the )?office|on leave)", re.I)
_MOVED = re.compile(
    r"no longer (?:with|at|works?|working|employed|part of|in use|active|monitored|valid|associated)|"
    r"\b(?:has|have) (?:left|moved on)|(?:new|updated|changed) e-?mail|e-?mail (?:address |id )?(?:has|have|is) (?:been |now )?chang", re.I)
_ADDRESS = re.compile(r"[a-z0-9._%+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+", re.I)
_QUOTE_START = re.compile(
    r"^\s*(?:On\b.{5,200}?\bwrote:|-{2,}\s*(?:Original|Forwarded) Message|_{8,}|From:\s.+\n\s*(?:Sent|Date|To):)", re.I | re.M | re.S)


def body_text(msg: MimeMessage) -> str:
    """Decoded text of an email (base64 / quoted-printable / HTML), tolerant of a truncated download."""
    parts = [p for p in msg.walk() if p.get_content_maintype() == "text" and not p.get_filename()]
    for kind in ("plain", "html"):
        for p in parts:
            if p.get_content_subtype() == kind:
                raw = p.get_payload(decode=True) or b""
                try:
                    text = raw.decode(p.get_content_charset() or "utf-8", errors="replace")
                except LookupError:
                    text = raw.decode("utf-8", errors="replace")
                if text.strip():
                    return html_to_text(text)[1] if kind == "html" else text
    return ""


def own_words(text: str) -> str:
    """What the sender typed: without the quoted thread, '>' lines or anything after a '-- ' signature line."""
    text = text.replace("\r\n", "\n")
    if m := _QUOTE_START.search(text):
        text = text[:m.start()]
    text = re.split(r"^-- ?$", text, maxsplit=1, flags=re.M)[0]
    return "\n".join(ln for ln in text.split("\n") if not ln.lstrip().startswith(">")).strip()


def classify_reply(msg: MimeMessage, sent_at: datetime | None = None) -> str:
    """'opted_out' | 'moved' (auto-reply: left, or a new address) | 'auto_reply' | 'replied'."""
    text = own_words(body_text(msg))
    auto = (msg.get("Auto-Submitted", "no").strip().lower() not in ("", "no")
            or bool(msg.get("X-Autoreply") or msg.get("X-Autorespond"))
            or msg.get("Precedence", "").strip().lower() in ("auto_reply", "junk")
            or _AUTO_SUBJECT.search(msg.get("Subject", "")) is not None)
    if not auto and sent_at:
        try:    # nobody reads and answers a cold email within a minute and a half
            got = email.utils.parsedate_to_datetime(msg.get("Date", ""))
            got = got if got.tzinfo else got.replace(tzinfo=timezone.utc)
            auto = timedelta(0) <= got - sent_at <= timedelta(seconds=90)
        except (TypeError, ValueError):
            pass
    if auto:
        return "moved" if _MOVED.search(text) else "auto_reply"
    return "opted_out" if OPT_OUT_RX.search(text[:1500]) else "replied"


class Suppression:
    def __init__(self, path: Path):
        self.path = path
        self.entries: set[str] = set()
        if path.exists():
            self.entries = {ln.strip().lower() for ln in path.read_text(encoding="utf-8").splitlines()
                            if ln.strip() and not ln.startswith("#")}

    def blocked(self, email_addr: str) -> bool:
        e = email_addr.lower()
        return e in self.entries or ("@" + e.split("@", 1)[-1]) in self.entries

    def add(self, email_addr: str, reason: str) -> None:
        e = email_addr.lower()
        if e in self.entries:
            return
        self.entries.add(e)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(f"{e}\n")
        log.info("suppressed %s (%s)", e, reason)


# 17:30–22:00 in India, 07:00–11:30 in New York, noon–16:30 in London: a tolerable hour almost anywhere.
# Not narrower: GitHub fires only a few of the scheduled runs a day, at unpredictable times.
UNKNOWN_ZONE_WINDOW_UTC = (12 * 60, 16 * 60 + 30)
# Fixed-date public holidays, by recipient region ("" = everyone). Nothing is sent on these.
HOLIDAYS: dict[str, tuple[tuple[int, int], ...]] = {
    "": ((12, 24), (12, 25), (12, 26), (12, 31), (1, 1)),
    "IN": ((1, 26), (8, 15), (10, 2)), "US": ((7, 4),), "US_W": ((7, 4),), "SG": ((8, 9),), "ME": ((12, 2), (12, 3)),
    "AU": ((1, 26), (4, 25)),
}


def is_holiday(lead: Lead, day: date) -> bool:
    return (day.month, day.day) in HOLIDAYS[""] + HOLIDAYS.get(lead.region, ())


def followups_paused(settings: Settings, day: date) -> bool:
    if not settings.followup_pause:
        return False
    start, end = settings.followup_pause
    md = (day.month, day.day)
    return start <= md <= end if start <= end else (md >= start or md <= end)


def in_send_window(lead: Lead, settings: Settings, now: datetime | None = None) -> bool:
    now = now or utcnow()
    zone = lead_timezone(lead)
    local = now.astimezone(ZoneInfo(zone or "UTC"))
    if is_holiday(lead, local.date()):
        return False
    if not zone:
        return local.weekday() in settings.send_weekdays and (
            UNKNOWN_ZONE_WINDOW_UTC[0] <= local.hour * 60 + local.minute <= UNKNOWN_ZONE_WINDOW_UTC[1])
    if local.weekday() not in settings.send_weekdays:
        return False
    minutes = local.hour * 60 + local.minute
    return any(a <= minutes <= b for a, b in settings.send_windows)


def week_bounds(now: datetime) -> tuple[datetime, datetime]:
    start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=7)


def day_bounds(now: datetime) -> tuple[datetime, datetime]:
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=1)


def wire_bytes(mime: MimeMessage) -> bytes:
    return mime.as_bytes(policy=email.policy.SMTP)


class Gmail:
    def __init__(self, settings: Settings):
        self.s = settings
        self.imap: imaplib.IMAP4_SSL | None = None
        self.imap_error = ""

    # ── IMAP ────────────────────────────────────────────────────────────────
    def _imap(self) -> imaplib.IMAP4_SSL | None:
        if self.imap or self.imap_error:
            return self.imap
        if not self.s.can_send_mail:
            self.imap_error = "no SENDER_EMAIL / GMAIL_APP_PASSWORD"
            return None
        try:
            m = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=20)
            m.login(self.s.keys.sender_email, self.s.keys.gmail_app_password)
            self.imap = m
        except (imaplib.IMAP4.error, OSError) as e:
            self.imap_error = f"IMAP unavailable: {type(e).__name__}"
            log.warning("%s — reply detection and follow-ups disabled this tick", self.imap_error)
        return self.imap

    def _retrying(self, op):
        """Run an IMAP operation; on a dropped connection (Gmail resets idle sockets) reconnect once."""
        for attempt in (0, 1):
            m = self._imap()
            if not m:
                raise RuntimeError(self.imap_error)
            try:
                return op(m)
            except (imaplib.IMAP4.abort, OSError) as e:
                log.warning("IMAP connection dropped (%s); %s", type(e).__name__,
                            "reconnecting" if attempt == 0 else "giving up for this tick")
                try:
                    m.logout()
                except Exception:
                    pass
                self.imap = None
                if attempt == 1:
                    self.imap_error = f"IMAP connection lost: {type(e).__name__}"
                    raise RuntimeError(self.imap_error) from e

    def _search(self, mailbox: str, criteria: str) -> list[bytes]:
        def op(m):
            typ, _ = m.select(f'"{mailbox}"', readonly=True)
            if typ != "OK":
                return []
            typ, data = m.search(None, criteria)
            return data[0].split() if typ == "OK" and data and data[0] else []
        return self._retrying(op)

    def _fetch_message(self, mailbox: str, num: bytes) -> MimeMessage:
        def op(m):
            m.select(f'"{mailbox}"', readonly=True)
            typ, data = m.fetch(num, "(BODY.PEEK[]<0.60000>)")
            raw = data[0][1] if typ == "OK" and data and isinstance(data[0], tuple) else b""
            return email.message_from_bytes(raw, policy=email.policy.default)
        return self._retrying(op)

    def check_lead(self, lead: Lead) -> str:
        """'replied' | 'opted_out' | 'moved' | 'auto_reply' | 'bounced' | 'none'. A person's reply outranks an
        automatic one. 'moved' also notes any new address in lead.legacy['new_email'] (never mailed
        automatically: it is unverified). Raises RuntimeError if IMAP is unavailable."""
        last = lead.last_send
        if not last:
            return "none"
        since = (last.sent_at - timedelta(days=1)).strftime("%d-%b-%Y")
        addr = lead.email
        replies = self._search("INBOX", f'(FROM "{addr}" SINCE {since})')
        auto = ""
        for num in reversed(replies[-5:]):
            msg = self._fetch_message("INBOX", num)
            kind = classify_reply(msg, last.sent_at)
            if kind in ("opted_out", "replied"):
                return kind
            if kind == "moved":
                own = {addr.lower(), self.s.keys.sender_email.lower()}
                new = [a for a in _ADDRESS.findall(own_words(body_text(msg))) if a.lower() not in own]
                if new:
                    lead.legacy["new_email"] = new[0].lower()
            auto = kind if auto != "moved" else auto
        # Gmail DSNs come from mailer-daemon; Microsoft 365 / Exchange NDRs from postmaster@<tenant>.
        # "Delay" DSNs are transient warnings, not bounces.
        bounces = self._search(
            "INBOX",
            f'(OR FROM "mailer-daemon" FROM "postmaster" SINCE {since} BODY "{addr}" NOT SUBJECT "Delay")',
        )
        return "bounced" if bounces else auto or "none"

    def already_sent(self, to: str, subject: str, step: int, since: datetime) -> bool:
        """True if Gmail's Sent folder already holds this step (crash-recovery idempotency check)."""
        subj = subject.replace('"', "").replace("\\", "")[:80]
        try:
            hits = self._search("[Gmail]/Sent Mail",
                                f'(TO "{to}" SUBJECT "{subj}" SINCE {since.strftime("%d-%b-%Y")})')
        except RuntimeError:
            return False
        # step 0: any hit means sent. step n: n-1 earlier "Re:" messages are expected.
        return len(hits) >= max(step, 1)

    def confirmed_sent(self, lead: Lead) -> bool:
        """True only if Gmail's Sent folder holds the opening email to this lead.

        Follow-ups are threaded replies; never send one unless the original is provably in Sent.
        IMAP errors count as unconfirmed."""
        first = next((s for s in sorted(lead.sends, key=lambda s: s.sent_at) if s.step == 0), None)
        opener = lead.draft.step(0) if lead.draft else None
        subject = (first.subject if first and first.subject else (opener.subject if opener else ""))
        if not first or not subject:
            return False
        subj = subject.replace('"', "").replace("\\", "")[:80]
        since = (first.sent_at - timedelta(days=1)).strftime("%d-%b-%Y")
        try:
            return bool(self._search("[Gmail]/Sent Mail", f'(TO "{lead.email}" SUBJECT "{subj}" SINCE {since})'))
        except RuntimeError:
            return False

    # ── SMTP ────────────────────────────────────────────────────────────────
    def send(self, lead: Lead, step: int) -> SendRecord:
        msg_spec = lead.draft.step(step)
        mime = MimeMessage()
        mime["From"] = email.utils.formataddr(("Tanmay Kaper", self.s.keys.sender_email))
        mime["To"] = lead.email
        mime["Subject"] = msg_spec.subject
        mime["Date"] = email.utils.formatdate(localtime=False)
        mid = email.utils.make_msgid(domain=self.s.keys.sender_email.split("@")[-1])
        mime["Message-ID"] = mid
        if step > 0:
            prev = next((s for s in lead.sends if s.message_id), None)
            if prev:
                mime["In-Reply-To"] = prev.message_id
                mime["References"] = prev.message_id
        mime.set_content(msg_spec.body, subtype="plain", charset="utf-8")
        if step == 0 and self.s.attach_resume and self.s.resume_path.exists():
            mime.add_attachment(self.s.resume_path.read_bytes(), maintype="application", subtype="pdf",
                                filename="Tanmay_Kaper_CV.pdf")
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
            server.login(self.s.keys.sender_email, self.s.keys.gmail_app_password)
            # Not send_message(): its default generator turns a line starting "From" into ">From".
            server.sendmail(self.s.keys.sender_email, [lead.email], wire_bytes(mime))
        return SendRecord(step=step, sent_at=utcnow(), message_id=mid, subject=msg_spec.subject, to=lead.email)

    def close(self):
        if self.imap:
            try:
                self.imap.logout()
            except Exception:
                pass


def followup_due(lead: Lead, settings: Settings, now: datetime) -> int | None:
    """Next follow-up step number if one is due, else None."""
    if lead.state != LeadState.SENT or lead.legacy.get("no_followups") or not lead.draft:
        return None
    steps = sorted(s.step for s in lead.sends)
    if not steps:
        return None
    nxt = steps[-1] + 1
    if nxt > settings.max_followups or not lead.draft.step(nxt):
        return None
    gap = settings.followup_gaps_days[min(nxt - 1, len(settings.followup_gaps_days) - 1)]
    return nxt if now - lead.last_send.sent_at >= timedelta(days=gap) else None


def human_delay(settings: Settings, sleep=time.sleep, rng: random.Random | None = None) -> None:
    """Irregular gap between sends: uniform base, occasionally a much longer pause."""
    rng = rng or random
    gap = rng.uniform(settings.min_send_delay_s, settings.max_send_delay_s)
    if settings.randomize_sends and rng.random() < 0.15:
        gap *= rng.uniform(1.5, 2.5)
    sleep(gap)


def daily_budget(settings: Settings, day: str) -> int:
    """Today's send ceiling: random in [floor, cap], stable for the whole day (ticks stay idempotent)."""
    if not settings.randomize_sends:
        return settings.daily_send_cap
    lo = min(settings.daily_send_floor, settings.daily_send_cap)
    return random.Random(f"daily-budget:{day}").randint(lo, settings.daily_send_cap)


def run_budget(settings: Settings, rng: random.Random | None = None) -> int:
    """This run's send count: sometimes zero, otherwise random in [min, cap]."""
    if not settings.randomize_sends:
        return settings.per_tick_send_cap
    rng = rng or random
    if rng.random() < settings.send_skip_probability:
        return 0
    lo = min(settings.per_tick_send_min, settings.per_tick_send_cap)
    return rng.randint(lo, settings.per_tick_send_cap)


__all__ = ["Gmail", "Suppression", "in_send_window", "followup_due", "week_bounds", "day_bounds",
           "human_delay", "daily_budget", "run_budget", "sendable"]
