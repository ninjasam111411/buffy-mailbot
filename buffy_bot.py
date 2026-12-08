#!/usr/bin/env python3
"""Buffy mail bot.

Watches a Gmail inbox for mail the owner sends to themselves with a subject
starting with "Buffy", answers it with the Freebuff API, and replies in-thread.
Python 3 standard library only.

Runs from GitHub Actions every five minutes (see .github/workflows/buffy-bot.yml)
or locally:

    python3 buffy_bot.py --dry-run     # fetch + generate, print, send nothing
    python3 buffy_bot.py --check       # logins + one model ping, send nothing
    python3 buffy_bot.py               # fetch + generate + reply
    python3 buffy_bot.py --selftest    # offline checks, no network, no credentials
    python3 buffy_bot.py --demo        # offline walkthrough with a fake inbox

Settings come from the environment, or from a .env file beside this script:

    GMAIL_ADDRESS        mailbox to watch and send from
    GMAIL_APP_PASSWORD   16-character Google app password (2FA must be on)
    FREEBUFF_API_KEY     key from freebuff.com/account/api
    BUFFY_MODEL          optional, default claude-sonnet-5-5
    BUFFY_API_URL        optional, OpenAI-compatible chat completions endpoint
    BUFFY_MAX_PER_THREAD optional, replies per thread per 24h, default 6
    BUFFY_MAX_PER_RUN    optional, replies per run, default 5

state/ignore.txt lists Message-IDs that must never be answered (mail that was in
the mailbox before the bot existed). Delete lines as they stop mattering.

Note: GitHub Actions logs are public on a public repo, so this program logs message
ids, thread ids and counts only. It never prints email bodies or model replies.
"""

from __future__ import annotations

import argparse
import html
import imaplib
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.message import EmailMessage, Message
from email.utils import formatdate, make_msgid, parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

APP_DIR = Path(__file__).resolve().parent
PROMPT_PATH = APP_DIR / "prompts" / "buffy.md"
IGNORE_PATH = APP_DIR / "state" / "ignore.txt"

IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465

DEFAULT_MODEL = "claude-sonnet-5-5"
DEFAULT_API_URL = "https://freebuff.com/api/v1/paid/chat/completions"

BOT_HEADER = "X-Buffy-Bot"
BOT_ANSWER_HEADER = "X-Buffy-Answers"
SIGNATURE = "\u2014 Buffy"

# Gmail's own search syntax, evaluated by the server. is:unread is the filter the
# plan names: handled mail is marked read, so it drops out of the next search.
SEARCH_QUERY = '"from:me subject:Buffy is:unread"'
FALLBACK_DAYS = 7
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

FULL_SPEC = "(X-GM-THRID RFC822)"

# Statuses where the same request can succeed a few minutes later.
RETRYABLE_STATUS = (408, 409, 425, 429, 500, 502, 503, 504)

MAX_CONTEXT_MESSAGES = 8
MAX_BODY_CHARS = 1500
MAX_INPUT_CHARS = 4000
MAX_REPLY_WORDS = 250
MAX_REPLY_CHARS = 6000


class BotError(Exception):
    """Something the run cannot continue past, with a message safe to log."""


class TransientError(BotError):
    """A failure worth retrying: the next run should try this mail again."""


class EmptyReply(BotError):
    """The model answered, but with nothing left once the body was cleaned."""


# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #


@dataclass
class Config:
    address: str
    app_password: str
    api_key: str
    model: str = DEFAULT_MODEL
    api_url: str = DEFAULT_API_URL
    max_per_thread: int = 6
    max_per_run: int = 5


_ADDRESS = re.compile(r"[^\s<>@(),;:]+@[^\s<>@(),;:]+\.[A-Za-z]{2,}")


def redact(text: Any) -> str:
    """Mail addresses out of anything headed for the log.

    This repo is public, so its Actions logs are public, and Gmail's own SMTP
    errors routinely quote the recipient back at you.
    """
    return _ADDRESS.sub("[address]", str(text))


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%SZ")
    print(f"[{stamp}] {redact(message)}", flush=True)


def load_dotenv(path: Optional[Path] = None) -> None:
    """Read KEY=VALUE lines into os.environ without overriding real env vars."""
    dotenv = path or (APP_DIR / ".env")
    if not dotenv.exists():
        return
    for raw_line in dotenv.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def load_ignore(path: Optional[Path] = None) -> Set[str]:
    """Message-IDs listed in state/ignore.txt, lowercased for comparison."""
    ignore_file = path or IGNORE_PATH
    try:
        lines = ignore_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return set()
    return {
        line.strip().lower()
        for line in lines
        if line.strip() and not line.strip().startswith("#")
    }


def env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def config_from_env(strict: bool = True) -> Config:
    address = env("GMAIL_ADDRESS")
    app_password = env("GMAIL_APP_PASSWORD").replace(" ", "")
    api_key = env("FREEBUFF_API_KEY")

    missing = [
        name
        for name, value in (
            ("GMAIL_ADDRESS", address),
            ("GMAIL_APP_PASSWORD", app_password),
            ("FREEBUFF_API_KEY", api_key),
        )
        if not value
    ]
    if missing and strict:
        raise BotError(
            "missing settings: "
            + ", ".join(missing)
            + " (local runs: copy .env.example to .env; Actions: add repo secrets)"
        )

    return Config(
        address=address.lower(),
        app_password=app_password,
        api_key=api_key,
        model=env("BUFFY_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL,
        api_url=env("BUFFY_API_URL", DEFAULT_API_URL) or DEFAULT_API_URL,
        max_per_thread=_int_env("BUFFY_MAX_PER_THREAD", 6),
        max_per_run=_int_env("BUFFY_MAX_PER_RUN", 5),
    )


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(env(name, str(default))))
    except ValueError:
        return default


# --------------------------------------------------------------------------- #
# message helpers
# --------------------------------------------------------------------------- #


def _header_text(raw: Any) -> str:
    if raw is None:
        return ""
    return re.sub(r"\s+", " ", str(raw)).strip()


def subject_of(message: Message) -> str:
    return _header_text(message.get("Subject"))


def address_of(message: Message) -> str:
    return (parseaddr(_header_text(message.get("From")))[1] or "").lower()


def clean_message_id(raw: Any) -> str:
    text = _header_text(raw)
    match = re.search(r"<[^<>]+>", text)
    return match.group(0) if match else text


def _parse_date(raw: Any) -> Optional[datetime]:
    """A Date header as an aware UTC datetime, or None.

    Always aware on purpose: thread entries are sorted together, and a "-0000"
    date parses naive, which makes that sort raise against aware neighbours.
    """
    try:
        when = parsedate_to_datetime(_header_text(raw))
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        return when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc)


def normalise_subject(subject: str) -> str:
    text = re.sub(r"^\s*((re|fwd|fw)\s*:\s*)+", "", subject, flags=re.IGNORECASE)
    return text.strip()


def is_buffy_subject(subject: str) -> bool:
    return normalise_subject(subject).lower().startswith("buffy")


def reply_subject(subject: str) -> str:
    return subject if re.match(r"^\s*re\s*:", subject, re.IGNORECASE) else f"Re: {subject}"


def is_bot_message(message: Message) -> bool:
    return bool(_header_text(message.get(BOT_HEADER)))


def _part_text(part: Message) -> str:
    try:
        return part.get_content()
    except Exception:
        payload = part.get_payload(decode=True)
        if payload is None:
            return ""
        charset = part.get_content_charset() or "utf-8"
        return payload.decode(charset, "replace")


def strip_tags(markup: str) -> str:
    text = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", markup, flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(p|div|tr|li|h[1-6])>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def message_text(message: Message) -> str:
    plain: Optional[str] = None
    markup: Optional[str] = None
    for part in message.walk():
        if part.get_content_maintype() == "multipart":
            continue
        disposition = (part.get("Content-Disposition") or "").lower()
        if "attachment" in disposition:
            continue
        content_type = part.get_content_type()
        if content_type == "text/plain" and plain is None:
            plain = _part_text(part)
        elif content_type == "text/html" and markup is None:
            markup = _part_text(part)
    if plain is not None and plain.strip():
        return plain
    if markup is not None:
        return strip_tags(markup)
    return plain or ""


_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")
_WORD = re.compile(r"\S+")

_ATTRIBUTION = re.compile(r"^on\s.+wrote:\s*$", re.IGNORECASE)
_ORIGINAL = re.compile(r"^-{2,}\s*(original message|forwarded message)\s*-{2,}", re.IGNORECASE)
_HEADER_LINE = re.compile(r"^(from|sent|date|to|subject|cc):\s*\S", re.IGNORECASE)
_FROM_LINE = re.compile(r"^from:\s*\S", re.IGNORECASE)
_SIGN_OFF = re.compile(r"^[\u2014\u2013-]\s*Buffy\s*$", re.IGNORECASE)


def _looks_like_attribution(lines: Sequence[str], index: int) -> bool:
    """An "On ... wrote:" line, including one hard-wrapped over two lines."""
    line = lines[index].strip()
    if _ATTRIBUTION.match(line):
        return True
    if not line.lower().startswith("on "):
        return False
    following = [item.strip().lower() for item in lines[index + 1 : index + 3]]
    return any(item.endswith("wrote:") for item in following)


def strip_quoted(text: str) -> str:
    """Drop the quoted history under a message, and nothing else.

    Only unambiguous markers cut the body: an "On ... wrote:" attribution (even a
    hard-wrapped one), an "Original Message" rule, a "--" signature rule, or a
    pasted header block that starts at "From:" and continues with header lines.
    Nothing is cut before there is text to keep, and lines beginning with ">" are
    kept on purpose: a pasted traceback is evidence, not a quote.
    """
    lines = text.replace("\r\n", "\n").split("\n")
    kept: List[str] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        # Only cut once there is something to keep: a body that merely mentions a
        # quote must never be emptied.
        has_content = any(item.strip() for item in kept)
        if has_content and (
            _looks_like_attribution(lines, index) or _ORIGINAL.match(stripped)
        ):
            break
        if stripped in {"--", "-- "}:
            break
        if has_content and _FROM_LINE.match(stripped):
            following = [item.strip() for item in lines[index + 1 : index + 3]]
            if any(_HEADER_LINE.match(item) for item in following):
                break
        kept.append(line)

    cleaned = "\n".join(kept)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned[:MAX_INPUT_CHARS]


def is_bot_authored(message: Message, owner: str) -> bool:
    """The header is the signal; the sign-off is the belt to its braces.

    Gmail does not promise to keep custom headers forever, and this flag is the
    only thing standing between the bot and answering itself in a loop.
    """
    if is_bot_message(message):
        return True
    if not owner or address_of(message) != owner:
        return False
    looks_like_reply = bool(_header_text(message.get("In-Reply-To"))) or bool(
        re.match(r"^\s*re\s*:", subject_of(message), re.IGNORECASE)
    )
    if not looks_like_reply:
        return False
    lines = [line.strip() for line in message_text(message).splitlines() if line.strip()]
    return bool(lines) and bool(_SIGN_OFF.match(lines[-1]))


# --------------------------------------------------------------------------- #
# reply construction
# --------------------------------------------------------------------------- #


def build_reply(
    *,
    from_addr: str,
    to_addr: str,
    subject: str,
    parent_message_id: str,
    references: str = "",
    body: str,
    message_id: Optional[str] = None,
    date: Optional[str] = None,
) -> EmailMessage:
    reply = EmailMessage()
    reply["From"] = from_addr
    reply["To"] = to_addr
    reply["Subject"] = reply_subject(subject)
    reply["Date"] = date or formatdate(localtime=False)
    reply["Message-ID"] = message_id or make_msgid(domain=from_addr.split("@")[-1] or None)
    reply[BOT_HEADER] = "1"
    if parent_message_id:
        reply["In-Reply-To"] = parent_message_id
        # A second anchor for the dedupe: In-Reply-To is Gmail's to rewrite.
        reply[BOT_ANSWER_HEADER] = parent_message_id
        chain = [part for part in (references or "").split() if part]
        if parent_message_id not in chain:
            chain.append(parent_message_id)
        reply["References"] = " ".join(chain[-20:])
    reply.set_content(body)
    return reply


def _word_count(text: str) -> int:
    return len(text.split())


def clamp_words(text: str, limit: int) -> str:
    """Cut text to at most `limit` words, at a sentence break when one is close.

    A hard cut mid-sentence loses the single next action the persona promises, so
    a sentence break in the second half of the budget wins. Anything else is cut
    at the last whole word and marked with an ellipsis, which adds no extra word.
    """
    matches = list(_WORD.finditer(text))
    if len(matches) <= limit:
        return text
    trimmed = text[: matches[limit - 1].end()].rstrip()
    ends = [match.end() for match in _SENTENCE_END.finditer(trimmed)]
    if ends and ends[-1] >= len(trimmed) // 2:
        return trimmed[: ends[-1]].rstrip()
    return trimmed.rstrip(" ,;:-.") + "\u2026"


def _strip_sign_off(text: str) -> str:
    """Drop trailing sign-off lines, so exactly one can be added at the end.

    The rule is _SIGN_OFF, the same one the loop guard uses, so a "- Buffy" the
    guard would read as the bot's own is never left in the body to be doubled up.
    """
    lines = text.rstrip().splitlines()
    while lines and (_SIGN_OFF.match(lines[-1].strip()) or not lines[-1].strip()):
        lines.pop()
    return "\n".join(lines).rstrip()


def finalise_reply(text: str) -> str:
    # Strip first: a body that quotes the sign-off mid-text still needs its own one
    # at the end, and a trailing one must not be counted twice.
    cleaned = _strip_sign_off((text or "").strip())
    if not cleaned:
        raise EmptyReply("the model returned an empty reply")
    # Cut to the body budget, then sign once: the sign-off is inside the ceiling.
    cleaned = clamp_words(cleaned, MAX_REPLY_WORDS - _word_count(SIGNATURE))
    char_budget = MAX_REPLY_CHARS - len(SIGNATURE) - 2
    if len(cleaned) > char_budget:
        cut = cleaned.rfind("\n", 0, char_budget)
        cleaned = cleaned[: cut if cut > 0 else char_budget].rstrip()
    return f"{cleaned}\n\n{SIGNATURE}"


def failure_note(error: str, *, empty: bool = False) -> str:
    first = (error or "unknown error").strip().splitlines()[0][:200]
    # An empty answer is not a key problem, so it must not send anyone to the secret.
    fix = (
        "the model sent no text; send the mail again in a minute."
        if empty
        else "check the FREEBUFF_API_KEY secret, then send the email again."
    )
    return f"Could not answer this one: {first}\nFix: {fix}\n\n{SIGNATURE}"


# --------------------------------------------------------------------------- #
# Freebuff API
# --------------------------------------------------------------------------- #


def system_prompt(path: Optional[Path] = None) -> str:
    prompt_file = path or PROMPT_PATH
    try:
        persona = prompt_file.read_text(encoding="utf-8")
    except OSError as exc:
        raise BotError(f"cannot read persona prompt: {exc}") from exc
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return persona.replace("{{DATE}}", today)


def build_payload(model: str, system: str, user: str) -> Dict[str, Any]:
    return {
        "model": model,
        "stream": False,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }


def extract_reply(data: Any) -> str:
    choices = data.get("choices") if isinstance(data, dict) else None
    if not choices:
        # A gateway hiccup that returns 200 with nothing: worth another attempt.
        raise TransientError("model API returned no choices")
    first = choices[0] or {}
    message = first.get("message") or {}
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    if not content:
        content = first.get("text")
    text = (content or "").strip()
    if not text:
        raise TransientError("model API returned an empty reply")
    return text


def ask_model(
    config: Config,
    system: str,
    user: str,
    *,
    opener: Any = None,
    sleep: Any = time.sleep,
) -> str:
    send = opener or urllib.request.urlopen
    body = json.dumps(build_payload(config.model, system, user)).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "buffy-mailbot/1.0",
    }

    last_error: Optional[Exception] = None
    for attempt in range(3):
        request = urllib.request.Request(
            config.api_url, data=body, headers=headers, method="POST"
        )
        try:
            with send(request, timeout=90) as response:
                payload = response.read().decode("utf-8", "replace")
            return extract_reply(json.loads(payload))
        except urllib.error.HTTPError as exc:
            # The status only. Actions logs on a public repo are public, and an
            # echoed request body would put email text in them.
            message = f"model API returned HTTP {exc.code}"
            if exc.code not in RETRYABLE_STATUS:
                raise BotError(message)
            last_error = TransientError(message)
        except urllib.error.URLError as exc:
            last_error = TransientError(f"model API unreachable: {exc.reason}")
        except (TimeoutError, OSError) as exc:
            last_error = TransientError(f"model API unreachable: {exc}")
        except json.JSONDecodeError as exc:
            last_error = TransientError(f"model API sent invalid JSON: {exc}")
        except TransientError as exc:
            last_error = exc
        if attempt < 2:
            sleep(2 if attempt == 0 else 5)

    raise last_error or BotError("model API failed")


# --------------------------------------------------------------------------- #
# transcript
# --------------------------------------------------------------------------- #


@dataclass
class ThreadMessage:
    role: str
    subject: str
    date: Optional[datetime]
    body: str
    message_id: str = ""
    in_reply_to: str = ""
    answers: str = ""
    is_bot: bool = False


def thread_transcript(messages: Sequence[ThreadMessage]) -> str:
    ordered = sorted(
        messages, key=lambda item: item.date or datetime(1970, 1, 1, tzinfo=timezone.utc)
    )[-MAX_CONTEXT_MESSAGES:]
    blocks: List[str] = []
    for message in ordered:
        when = message.date.strftime("%Y-%m-%d %H:%M UTC") if message.date else "unknown date"
        body = message.body.strip()[:MAX_BODY_CHARS] or "(empty)"
        blocks.append(
            f"From: {message.role}\nDate: {when}\nSubject: {message.subject}\n\n{body}"
        )
    return "\n\n---\n\n".join(blocks)


def build_user_prompt(transcript: str) -> str:
    return (
        "Email thread, oldest first. Sam is the owner and wrote the messages marked "
        "Sam. Buffy is you and wrote the messages marked Buffy.\n\n"
        f"{transcript}\n\n"
        "Answer the last message above, the one from Sam. Plain text, at most 250 "
        f"words, next action first, one next action at the end, signed {SIGNATURE}."
    )


def already_answered(entries: Sequence[ThreadMessage], parent_message_id: str) -> bool:
    """A message is answered when any answer in the thread points back at it.

    Every reply counts, a hand-written one by Sam included. Bot authorship still
    comes from bodies, not just headers, because a reply whose X-Buffy-Bot header
    was dropped in transit is recognised by its sign-off, and that is what stops
    the bot answering itself every five minutes forever.
    """
    target = (parent_message_id or "").strip().lower()
    if not target:
        return False
    return any(
        entry.in_reply_to.strip().lower() == target
        or entry.answers.strip().lower() == target
        for entry in entries
    )


def recent_bot_replies(entries: Sequence[ThreadMessage]) -> int:
    """How many of the bot's own replies landed in this thread in the last day."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    recent = 0
    for entry in entries:
        if not entry.is_bot:
            continue
        if entry.date is None:
            # A reply whose date cannot be read still counts: stopping early is
            # safer than trusting a clock a broken header can hide.
            recent += 1
            continue
        when = entry.date
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when >= cutoff:
            recent += 1
    return recent


# --------------------------------------------------------------------------- #
# IMAP
# --------------------------------------------------------------------------- #


def _decode(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("ascii", "replace")
    return str(value)


def imap_date(when: datetime) -> str:
    return f"{when.day:02d}-{MONTHS[when.month - 1]}-{when.year}"


def imap_search(imap: imaplib.IMAP4_SSL, criteria: Sequence[str]) -> List[str]:
    try:
        status, data = imap.uid("SEARCH", *criteria)
    except imaplib.IMAP4.error as exc:
        raise BotError(f"IMAP search failed: {exc}") from exc
    if status != "OK":
        # An empty list means "nothing matched"; a refused search means "unknown",
        # and treating those alike is how a thread looks unanswered twice.
        raise TransientError(f"IMAP search was refused ({status})")
    if not data:
        return []
    found: List[str] = []
    for chunk in data:
        if not chunk:
            continue
        found.extend(_decode(chunk).split())
    return found


def fetch_message(imap: imaplib.IMAP4_SSL, uid: str, spec: str = FULL_SPEC) -> Tuple[str, Optional[bytes]]:
    try:
        status, data = imap.uid("FETCH", uid, spec)
    except (imaplib.IMAP4.error, OSError) as exc:
        # A socket that dies here must not escape as a traceback and fail the job.
        raise TransientError(f"IMAP fetch failed for uid {uid}: {exc}") from exc
    if status != "OK" or not data:
        return "", None
    thread_id = ""
    raw: Optional[bytes] = None
    for item in data:
        if isinstance(item, tuple):
            prefix = _decode(item[0])
            match = re.search(r"X-GM-THRID\s+(\d+)", prefix)
            if match:
                thread_id = match.group(1)
            raw = item[1] if isinstance(item[1], bytes) else None
            break
    return thread_id, raw


def parse_message(raw: bytes) -> Message:
    try:
        return message_from_bytes(raw)
    except Exception as exc:  # pragma: no cover - defensive
        raise BotError(f"cannot parse message: {exc}") from exc


def connect_imap(config: Config) -> imaplib.IMAP4_SSL:
    try:
        imap = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=60)
        imap.login(config.address, config.app_password)
    except (imaplib.IMAP4.error, OSError) as exc:
        raise BotError(
            "Gmail IMAP login failed: "
            + str(exc)
            + " (check GMAIL_ADDRESS and GMAIL_APP_PASSWORD; app passwords need 2FA)"
        ) from exc
    return imap


def mark_seen(imap: imaplib.IMAP4_SSL, uid: str) -> None:
    try:
        imap.uid("STORE", uid, "+FLAGS", "(\\Seen)")
    except imaplib.IMAP4.error as exc:
        log(f"uid {uid}: could not mark read: {exc}")


def smtp_login(config: Config) -> smtplib.SMTP_SSL:
    context = ssl.create_default_context()
    try:
        smtp = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=context, timeout=60)
        smtp.login(config.address, config.app_password)
    except (smtplib.SMTPException, OSError) as exc:
        raise BotError(f"Gmail SMTP login failed: {exc}") from exc
    return smtp


def send_message(
    config: Config, message: EmailMessage, *, sleep: Any = time.sleep
) -> None:
    """Connect and send. Only the login is retried, never the send itself.

    A connection can drop after the server has already taken the mail, so a second
    send_message() could deliver a second copy. The retry covers the login, which is
    the half that fails without consequences.
    """
    smtp: Optional[smtplib.SMTP_SSL] = None
    login_error: Optional[BotError] = None
    for attempt in range(2):
        try:
            smtp = smtp_login(config)
            break
        except BotError as exc:
            login_error = exc
            if attempt == 0:
                sleep(2)
    if smtp is None:
        raise login_error or BotError("Gmail SMTP login failed")
    try:
        smtp.send_message(message)
    except (smtplib.SMTPException, OSError) as exc:
        # The run has to carry on, and the error text can quote the address.
        raise BotError(f"Gmail SMTP send failed: {exc}") from exc
    finally:
        try:
            smtp.quit()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# pipeline
# --------------------------------------------------------------------------- #


def thread_uids(imap: imaplib.IMAP4_SSL, thread_id: str) -> List[str]:
    if not thread_id:
        return []
    return imap_search(imap, ["X-GM-THRID", thread_id])


def thread_entries(imap: imaplib.IMAP4_SSL, uids: Sequence[str], owner: str) -> List[ThreadMessage]:
    """Full thread messages, oldest first. One fetch per message, used twice."""
    entries: List[ThreadMessage] = []
    missing = 0
    for uid in list(uids)[-20:]:
        _, raw = fetch_message(imap, uid)
        if not raw:
            missing += 1
            continue
        message = parse_message(raw)
        is_bot = is_bot_authored(message, owner)
        role = "Buffy" if is_bot else "Sam"
        if not is_bot and address_of(message) != owner:
            role = _header_text(message.get("From")) or "someone else"
        entries.append(
            ThreadMessage(
                role=role,
                subject=subject_of(message),
                date=_parse_date(message.get("Date")),
                body=strip_quoted(message_text(message)),
                message_id=clean_message_id(message.get("Message-ID")),
                in_reply_to=clean_message_id(message.get("In-Reply-To")),
                answers=clean_message_id(message.get(BOT_ANSWER_HEADER)),
                is_bot=is_bot,
            )
        )
    if missing:
        # A half-read thread can make an answered mail look unanswered, and the
        # duplicate reply that follows is worse than a five-minute delay.
        raise TransientError(f"could not read {missing} message(s) in the thread")
    return entries


def _index_of(entries: Sequence[ThreadMessage], message_id: str) -> int:
    for index, entry in enumerate(entries):
        if entry.message_id == message_id:
            return index
    return len(entries) - 1


def handle_uid(
    imap: imaplib.IMAP4_SSL,
    config: Config,
    uid: str,
    *,
    dry_run: bool,
    verbose: bool,
    ignored: Optional[Set[str]] = None,
) -> bool:
    ignored = ignored or set()
    thread_id, raw = fetch_message(imap, uid)
    if not raw:
        return False
    message = parse_message(raw)

    if is_bot_authored(message, config.address):
        if verbose:
            log(f"uid {uid}: own reply, skipping")
        mark_seen(imap, uid)
        return False
    if address_of(message) != config.address:
        return False

    parent_id = clean_message_id(message.get("Message-ID"))
    if not parent_id:
        log(f"uid {uid}: no Message-ID, skipping for good")
        mark_seen(imap, uid)
        return False
    if parent_id.lower() in ignored:
        log(f"uid {uid}: on the pre-install ignore list")
        mark_seen(imap, uid)
        return False
    if not is_buffy_subject(subject_of(message)):
        # Gmail matches "Buffy" anywhere in the subject; this is not for the bot, so
        # it is left alone: the bot never marks mail it refuses to answer.
        log(f"uid {uid}: subject does not start with Buffy, left alone")
        return False

    # One rule, one owner: the thread decides. It sees every reply, whoever wrote
    # it, including the bot's own when its header was stripped somewhere in transit.
    uids = thread_uids(imap, thread_id)
    thread = thread_entries(imap, uids, config.address)
    if already_answered(thread, parent_id):
        if verbose:
            log(f"uid {uid}: already answered")
        mark_seen(imap, uid)
        return False
    recent = recent_bot_replies(thread)
    if recent >= config.max_per_thread:
        log(f"uid {uid}: thread already has {recent} replies in 24h, stopping")
        mark_seen(imap, uid)
        return False

    history = [entry for entry in thread[: _index_of(thread, parent_id) + 1]]
    history = history[-MAX_CONTEXT_MESSAGES:]
    if not history or history[-1].message_id != parent_id:
        history.append(
            ThreadMessage(
                role="Sam",
                subject=subject_of(message),
                date=_parse_date(message.get("Date")),
                body=strip_quoted(message_text(message)),
                message_id=parent_id,
            )
        )

    prompt = build_user_prompt(thread_transcript(history))

    try:
        reply_text = finalise_reply(ask_model(config, system_prompt(), prompt))
        failed = False
    except TransientError as exc:
        # Worth retrying: leave the mail unread and unanswered instead of burning
        # the question on one bad five minutes.
        log(f"uid {uid}: model unavailable, trying again next run: {str(exc)[:120]}")
        return False
    except BotError as exc:
        log(f"uid {uid}: model failed: {str(exc)[:200]}")
        reply_text = failure_note(str(exc), empty=isinstance(exc, EmptyReply))
        failed = True

    reply = build_reply(
        from_addr=config.address,
        to_addr=address_of(message) or config.address,
        subject=subject_of(message),
        parent_message_id=parent_id,
        references=_header_text(message.get("References")),
        body=reply_text,
    )

    if dry_run:
        log(f"uid {uid} [{thread_id}]: dry run, not sending. Reply below.")
        print("-" * 60)
        print(reply_text)
        print("-" * 60)
        smtp_login(config).quit()
        log("SMTP login ok (no message sent)")
        return False

    send_message(config, reply)
    mark_seen(imap, uid)
    log(f"uid {uid} [{thread_id}]: replied ({len(reply_text)} chars{', error note' if failed else ''})")
    return not failed


def search_candidates(imap: imaplib.IMAP4_SSL) -> List[str]:
    try:
        return imap_search(imap, ["X-GM-RAW", SEARCH_QUERY])
    except BotError:
        since = imap_date(datetime.now(timezone.utc) - timedelta(days=FALLBACK_DAYS))
        log("Gmail search extension unavailable, using a plain IMAP search")
        return imap_search(imap, ["SUBJECT", '"Buffy"', "SINCE", since])


def run(config: Config, *, dry_run: bool = False, limit: int = 5, verbose: bool = False) -> int:
    ignored = load_ignore()
    imap = connect_imap(config)
    answered = 0
    try:
        try:
            status, data = imap.select("INBOX", readonly=False)
        except (imaplib.IMAP4.error, OSError) as exc:
            raise TransientError(f"cannot open INBOX: {exc}") from exc
        if status != "OK":
            raise BotError(f"cannot open INBOX: {data}")
        candidates = search_candidates(imap)
        if verbose:
            log(f"{len(candidates)} candidate(s) from the search")
        for uid in candidates:
            if answered >= limit:
                log(f"per-run limit of {limit} reached")
                break
            try:
                if handle_uid(
                    imap, config, uid, dry_run=dry_run, verbose=verbose, ignored=ignored
                ):
                    answered += 1
            except BotError as exc:
                log(f"uid {uid}: {exc}")
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    log(f"run finished: {answered} replied, dry_run={dry_run}")
    return answered


def check(config: Config) -> int:
    """Prove the wiring without sending mail: IMAP, SMTP, then one model call."""
    imap = connect_imap(config)
    try:
        try:
            imap.select("INBOX", readonly=True)
        except (imaplib.IMAP4.error, OSError) as exc:
            raise TransientError(f"cannot open INBOX: {exc}") from exc
        visible = len(search_candidates(imap))
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    log("gmail login: ok")
    smtp_login(config).quit()
    log("smtp login: ok")
    answer = ask_model(
        config,
        "You are a health check. Reply with the single word OK and nothing else.",
        "ping",
    )
    # The text itself never reaches the log: Actions logs on a public repo are public.
    log(f"model ping: ok ({len(answer.split())} word(s) back)")
    log(f"search: ok ({visible} Buffy message(s) visible)")
    return 0


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Reply to Buffy mail in Gmail.")
    parser.add_argument("--dry-run", action="store_true", help="generate and print, send nothing")
    parser.add_argument("--check", action="store_true", help="test logins and the model, send nothing")
    parser.add_argument("--selftest", action="store_true", help="offline checks, no network")
    parser.add_argument("--demo", action="store_true", help="offline walkthrough, no network")
    parser.add_argument("--limit", type=int, default=0, help="max replies this run")
    parser.add_argument("--verbose", action="store_true", help="log every candidate")
    args = parser.parse_args(argv)

    if args.selftest:
        from tests.test_bot import selftest as offline_checks

        return offline_checks()
    if args.demo:
        from tests.test_bot import demo as offline_demo

        return offline_demo()

    load_dotenv()
    try:
        config = config_from_env(strict=False)
    except BotError as exc:
        print(f"buffy: {redact(exc)}", file=sys.stderr)
        return 1

    if not config.address or not config.app_password or not config.api_key:
        # Not configured yet: stay quiet and green so scheduled runs do not look broken.
        log(
            "not configured: set GMAIL_ADDRESS, GMAIL_APP_PASSWORD and FREEBUFF_API_KEY "
            "(repo secrets or .env). Nothing to do."
        )
        return 0

    try:
        if args.check:
            return check(config)
        limit = args.limit if args.limit and args.limit > 0 else config.max_per_run
        run(config, dry_run=args.dry_run, limit=limit, verbose=args.verbose)
    except BotError as exc:
        print(f"buffy: {redact(exc)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
