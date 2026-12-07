#!/usr/bin/env python3
"""Buffy mail bot.

Watches a Gmail inbox for mail the owner sends to themselves with a subject
starting with "Buffy", answers it with the Freebuff API, and replies in-thread.
Python 3 standard library only.

Runs from GitHub Actions every five minutes (see .github/workflows/buffy-bot.yml)
or locally:

    python3 buffy_bot.py --dry-run     # fetch + generate, print, send nothing
    python3 buffy_bot.py               # fetch + generate + reply
    python3 buffy_bot.py --selftest    # offline checks, no network, no credentials

Settings come from the environment, or from a .env file beside this script:

    GMAIL_ADDRESS        mailbox to watch and send from
    GMAIL_APP_PASSWORD   16-character Google app password (2FA must be on)
    FREEBUFF_API_KEY     key from freebuff.com/account/api
    BUFFY_MODEL          optional, default claude-sonnet-5-5
    BUFFY_API_URL        optional, OpenAI-compatible chat completions endpoint
    BUFFY_MAX_PER_THREAD optional, replies per thread per 24h, default 6
    BUFFY_MAX_PER_RUN    optional, replies per run, default 5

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
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.message import EmailMessage, Message
from email.utils import formatdate, make_msgid, parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

APP_DIR = Path(__file__).resolve().parent
PROMPT_PATH = APP_DIR / "prompts" / "buffy.md"

IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465

DEFAULT_MODEL = "claude-sonnet-5-5"
DEFAULT_API_URL = "https://freebuff.com/api/v1/paid/chat/completions"

BOT_HEADER = "X-Buffy-Bot"
SIGNATURE = "\u2014 Buffy"

# Gmail's own search syntax, evaluated by the server: only unread mail sent by the
# owner with "Buffy" somewhere in the subject comes back.
SEARCH_QUERY = '"from:me subject:Buffy is:unread"'

HEADER_FIELDS = "Message-ID In-Reply-To References Subject From Date X-Buffy-Bot"
HEADER_SPEC = (
    "(X-GM-THRID BODY.PEEK[HEADER.FIELDS (" + HEADER_FIELDS + ")])"
)
FULL_SPEC = "(X-GM-THRID RFC822)"

MAX_CONTEXT_MESSAGES = 8
MAX_BODY_CHARS = 1500
MAX_INPUT_CHARS = 4000
MAX_REPLY_CHARS = 6000
QUOTE_MARKS = re.compile(r"^\s*>")


class BotError(Exception):
    """Something the run cannot continue past, with a message safe to log."""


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


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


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


_ATTRIBUTION = re.compile(r"^on\s.+wrote:\s*$", re.IGNORECASE)
_ORIGINAL = re.compile(r"^-{2,}\s*(original message|forwarded message)\s*-{2,}", re.IGNORECASE)
_HEADER_LINE = re.compile(r"^(from|sent|date|to|subject|cc):\s*\S", re.IGNORECASE)


def strip_quoted(text: str) -> str:
    """Drop the quoted history and signature so the model sees only new words."""
    lines = text.replace("\r\n", "\n").split("\n")
    kept: List[str] = []
    for index, line in enumerate(lines):
        if _ATTRIBUTION.match(line.strip()):
            break
        if _ORIGINAL.match(line.strip()):
            break
        if _HEADER_LINE.match(line.strip()):
            following = [l.strip() for l in lines[index + 1 : index + 3]]
            if any(_HEADER_LINE.match(l) for l in following):
                break
        if line.strip() in {"--", "-- "}:
            break
        if QUOTE_MARKS.match(line):
            continue
        kept.append(line)

    cleaned = "\n".join(kept)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned[:MAX_INPUT_CHARS]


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
        chain = [part for part in (references or "").split() if part]
        if parent_message_id not in chain:
            chain.append(parent_message_id)
        reply["References"] = " ".join(chain[-20:])
    reply.set_content(body)
    return reply


def finalise_reply(text: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        raise BotError("model returned an empty reply")
    if SIGNATURE not in cleaned:
        cleaned = f"{cleaned}\n\n{SIGNATURE}"
    if len(cleaned) > MAX_REPLY_CHARS:
        cut = cleaned.rfind("\n", 0, MAX_REPLY_CHARS)
        cleaned = cleaned[: cut if cut > 0 else MAX_REPLY_CHARS].rstrip()
    return cleaned


def failure_note(error: str) -> str:
    first = (error or "unknown error").strip().splitlines()[0][:200]
    return (
        "Could not answer this one: " + first + "\n"
        "Fix: check the FREEBUFF_API_KEY secret, then send the email again.\n\n" + SIGNATURE
    )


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
        raise BotError("model API returned no choices")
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
        raise BotError("model API returned an empty reply")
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
            with send(request, timeout=120) as response:
                payload = response.read().decode("utf-8", "replace")
            return extract_reply(json.loads(payload))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            last_error = BotError(f"model API returned HTTP {exc.code}. {detail}".strip())
            if exc.code not in (408, 409, 425, 429, 500, 502, 503, 504):
                raise last_error
        except urllib.error.URLError as exc:
            last_error = BotError(f"model API unreachable: {exc.reason}")
        except (TimeoutError, OSError) as exc:
            last_error = BotError(f"model API unreachable: {exc}")
        except json.JSONDecodeError as exc:
            last_error = BotError(f"model API sent invalid JSON: {exc}")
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
        "Answer the last message from Sam. Plain text, at most 250 words, next action "
        f"first, one next action at the end, signed {SIGNATURE}."
    )


def summarise_thread(messages: Sequence[Message]) -> Dict[str, Any]:
    """Pure helpers over thread headers: who replied, and how recently."""
    bot_ids: List[str] = []
    parents: List[str] = []
    recent = 0
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    for message in messages:
        if not is_bot_message(message):
            continue
        bot_ids.append(clean_message_id(message.get("Message-ID")))
        parents.append(clean_message_id(message.get("In-Reply-To")))
        try:
            when = parsedate_to_datetime(_header_text(message.get("Date")))
        except (TypeError, ValueError):
            when = None
        if when is not None and when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when is not None and when >= cutoff:
            recent += 1
    return {"bot_ids": bot_ids, "parents": parents, "recent": recent}


def has_bot_reply_to(messages: Sequence[Message], parent_message_id: str) -> bool:
    return parent_message_id in summarise_thread(messages)["parents"]


# --------------------------------------------------------------------------- #
# IMAP
# --------------------------------------------------------------------------- #


def _decode(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("ascii", "replace")
    return str(value)


def imap_search(imap: imaplib.IMAP4_SSL, criteria: Sequence[str]) -> List[str]:
    try:
        status, data = imap.uid("SEARCH", *criteria)
    except imaplib.IMAP4.error as exc:
        raise BotError(f"IMAP search failed: {exc}") from exc
    if status != "OK" or not data:
        return []
    found: List[str] = []
    for chunk in data:
        if not chunk:
            continue
        found.extend(_decode(chunk).split())
    return found


def fetch_message(imap: imaplib.IMAP4_SSL, uid: str, spec: str = FULL_SPEC) -> Tuple[str, Optional[bytes]]:
    status, data = imap.uid("FETCH", uid, spec)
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


def fetch_headers(imap: imaplib.IMAP4_SSL, uids: Sequence[str]) -> List[Message]:
    if not uids:
        return []
    status, data = imap.uid("FETCH", ",".join(uids), HEADER_SPEC)
    if status != "OK" or not data:
        return []
    messages: List[Message] = []
    for item in data:
        if not isinstance(item, tuple) or not item[1]:
            continue
        try:
            messages.append(message_from_bytes(item[1]))
        except Exception:
            continue
    return messages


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


def send_message(config: Config, message: EmailMessage) -> None:
    context = ssl.create_default_context()
    last_error: Optional[Exception] = None
    for attempt in range(2):
        try:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=context, timeout=60) as smtp:
                smtp.login(config.address, config.app_password)
                smtp.send_message(message)
            return
        except (smtplib.SMTPException, OSError) as exc:
            last_error = BotError(f"SMTP send failed: {exc}")
            if attempt == 0:
                time.sleep(2)
    raise last_error or BotError("SMTP send failed")


def check_smtp(config: Config) -> None:
    context = ssl.create_default_context()
    try:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=context, timeout=45) as smtp:
            smtp.login(config.address, config.app_password)
    except (smtplib.SMTPException, OSError) as exc:
        raise BotError(f"Gmail SMTP login failed: {exc}") from exc


# --------------------------------------------------------------------------- #
# pipeline
# --------------------------------------------------------------------------- #


def thread_headers(imap: imaplib.IMAP4_SSL, thread_id: str) -> List[Message]:
    if not thread_id:
        return []
    uids = imap_search(imap, ["X-GM-THRID", thread_id])
    return fetch_headers(imap, uids[-20:])


def thread_bodies(
    imap: imaplib.IMAP4_SSL, thread_id: str, owner: str
) -> List[ThreadMessage]:
    if not thread_id:
        return []
    uids = imap_search(imap, ["X-GM-THRID", thread_id])[-MAX_CONTEXT_MESSAGES:]
    collected: List[ThreadMessage] = []
    for uid in uids:
        _, raw = fetch_message(imap, uid)
        if not raw:
            continue
        message = parse_message(raw)
        role = "Buffy" if is_bot_message(message) else "Sam"
        if role == "Sam" and address_of(message) != owner:
            role = _header_text(message.get("From")) or "someone else"
        try:
            when = parsedate_to_datetime(_header_text(message.get("Date")))
        except (TypeError, ValueError):
            when = None
        if when is not None and when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        collected.append(
            ThreadMessage(
                role=role,
                subject=subject_of(message),
                date=when,
                body=strip_quoted(message_text(message)),
            )
        )
    return collected


def already_answered(imap: imaplib.IMAP4_SSL, parent_message_id: str, thread: Sequence[Message]) -> bool:
    if has_bot_reply_to(thread, parent_message_id):
        return True
    # Thread search only sees the inbox, so ask Gmail directly as a second opinion.
    try:
        uids = imap_search(imap, ["HEADER", "In-Reply-To", f'"{parent_message_id}"'])
    except BotError:
        log("inbox-wide In-Reply-To search unavailable, relying on the thread")
        return False
    for message in fetch_headers(imap, uids[:10]):
        if is_bot_message(message) and parent_message_id in _header_text(message.get("In-Reply-To")):
            return True
    return False


def handle_uid(
    imap: imaplib.IMAP4_SSL,
    config: Config,
    uid: str,
    *,
    dry_run: bool,
    verbose: bool,
) -> bool:
    thread_id, raw = fetch_message(imap, uid)
    if not raw:
        return False
    message = parse_message(raw)

    if is_bot_message(message):
        if verbose:
            log(f"uid {uid}: own reply, skipping")
        mark_seen(imap, uid)
        return False
    if address_of(message) != config.address:
        return False
    if not is_buffy_subject(subject_of(message)):
        return False

    parent_id = clean_message_id(message.get("Message-ID"))
    if not parent_id:
        log(f"uid {uid}: no Message-ID, leaving it alone")
        return False

    thread = thread_headers(imap, thread_id)
    if thread and already_answered(imap, parent_id, thread):
        if verbose:
            log(f"uid {uid}: already answered")
        mark_seen(imap, uid)
        return False

    recent = summarise_thread(thread)["recent"] if thread else 0
    if recent >= config.max_per_thread:
        log(f"uid {uid}: thread already has {recent} replies in 24h, stopping")
        mark_seen(imap, uid)
        return False

    history = thread_bodies(imap, thread_id, config.address)
    subject = subject_of(message)
    transcript = thread_transcript(history)
    prompt = build_user_prompt(transcript)

    try:
        reply_text = finalise_reply(
            ask_model(config, system_prompt(), prompt)
        )
        failed = False
    except BotError as exc:
        log(f"uid {uid}: model failed: {str(exc)[:200]}")
        reply_text = failure_note(str(exc))
        failed = True

    reply = build_reply(
        from_addr=config.address,
        to_addr=address_of(message) or config.address,
        subject=subject,
        parent_message_id=parent_id,
        references=_header_text(message.get("References")),
        body=reply_text,
    )

    if dry_run:
        log(f"uid {uid} [{thread_id}]: dry run, not sending. Reply below.")
        print("-" * 60)
        print(reply_text)
        print("-" * 60)
        if not failed:
            check_smtp(config)
            log("SMTP login ok (no message sent)")
        return False

    send_message(config, reply)
    mark_seen(imap, uid)
    log(f"uid {uid} [{thread_id}]: replied ({len(reply_text)} chars{', error note' if failed else ''})")
    return not failed


def run(config: Config, *, dry_run: bool = False, limit: int = 5, verbose: bool = False) -> int:
    imap = connect_imap(config)
    answered = 0
    try:
        status, data = imap.select("INBOX", readonly=False)
        if status != "OK":
            raise BotError(f"cannot open INBOX: {data}")
        try:
            candidates = imap_search(imap, ["X-GM-RAW", SEARCH_QUERY])
        except BotError:
            log("Gmail search extension unavailable, using a plain IMAP search")
            candidates = imap_search(imap, ["UNSEEN", "SUBJECT", '"Buffy"'])
        if verbose:
            log(f"{len(candidates)} unread candidate(s) from Gmail search")
        for uid in candidates:
            if answered >= limit:
                log(f"per-run limit of {limit} reached")
                break
            try:
                if handle_uid(imap, config, uid, dry_run=dry_run, verbose=verbose):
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


# --------------------------------------------------------------------------- #
# offline self test
# --------------------------------------------------------------------------- #


def _raw_email(
    *,
    subject: str,
    sender: str,
    to: str,
    body: str,
    message_id: str,
    in_reply_to: Optional[str] = None,
    references: Optional[str] = None,
    bot: bool = False,
    html_only: bool = False,
    date: Optional[str] = None,
) -> bytes:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = date or formatdate(localtime=False)
    message["Message-ID"] = message_id
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
    if references:
        message["References"] = references
    if bot:
        message[BOT_HEADER] = "1"
    if html_only:
        message.set_content("<p>Need <b>help</b> with physics</p>", subtype="html")
    else:
        message.set_content(body)
    return message.as_bytes()


class _FakeResponse:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False


def _headers_only(raw: bytes) -> bytes:
    message = parse_message(raw)
    lines = [f"{name}: {value}" for name, value in message.items()]
    return ("\n".join(lines) + "\n\n").encode("utf-8", "replace")


class _FakeImap:
    """Enough of imaplib.IMAP4_SSL to drive run() with no network."""

    def __init__(
        self,
        entries: Sequence[Tuple[str, str, bytes]],
        owner: str,
        seen: Iterable[str] = (),
        no_gmail_search: bool = False,
    ) -> None:
        self.entries = list(entries)
        self.owner = owner.lower()
        self.seen = set(seen)
        self.no_gmail_search = no_gmail_search
        self.logged_out = False

    def select(self, mailbox: str, readonly: bool = False) -> Tuple[str, List[bytes]]:
        return "OK", [b"1"]

    def logout(self) -> Tuple[str, List[bytes]]:
        self.logged_out = True
        return "BYE", [b""]

    def uid(self, command: str, *args: Any) -> Tuple[str, List[Any]]:
        if command == "SEARCH":
            return "OK", [" ".join(self._search(args)).encode()]
        if command == "FETCH":
            return self._fetch(args)
        if command == "STORE":
            self.seen.add(str(args[0]))
            return "OK", [b""]
        return "NO", [None]

    def _search(self, args: Sequence[str]) -> List[str]:
        key = args[0].upper() if args else ""
        if key == "X-GM-RAW":
            if self.no_gmail_search:
                raise imaplib.IMAP4.error("search is not supported here")
            query = str(args[1]).lower() if len(args) > 1 else ""
            found: List[str] = []
            for uid, _, raw in self.entries:
                if uid in self.seen:
                    continue
                message = parse_message(raw)
                if "subject:buffy" in query and not is_buffy_subject(subject_of(message)):
                    continue
                if "from:me" in query and address_of(message) != self.owner:
                    continue
                found.append(uid)
            return found
        if key == "UNSEEN":
            word = str(args[2]).strip('"').lower() if len(args) > 2 else "buffy"
            return [
                uid
                for uid, _, raw in self.entries
                if uid not in self.seen and word in subject_of(parse_message(raw)).lower()
            ]
        if key == "X-GM-THRID":
            return [uid for uid, thrid, _ in self.entries if thrid == str(args[1])]
        if key == "HEADER":
            wanted = str(args[2]).strip('"')
            return [
                uid
                for uid, _, raw in self.entries
                if wanted in _header_text(parse_message(raw).get("In-Reply-To"))
            ]
        return []

    def _fetch(self, args: Sequence[str]) -> Tuple[str, List[Any]]:
        wanted = str(args[0]).split(",")
        spec = str(args[1]) if len(args) > 1 else ""
        data: List[Any] = []
        for uid in wanted:
            for entry_uid, thrid, raw in self.entries:
                if entry_uid != uid:
                    continue
                content = _headers_only(raw) if "HEADER.FIELDS" in spec else raw
                prefix = f"1 (X-GM-THRID {thrid} BODY[] {{{len(content)}}}".encode()
                data.append((prefix, content))
                break
        return "OK", data


def _pipeline_checks(check: Any) -> None:
    """Drive run() end to end against a fake inbox, a fake SMTP and a fake model."""
    owner = "sam.matthew.starner@gmail.com"
    config = Config(address=owner, app_password="x", api_key="k")
    sent: List[EmailMessage] = []
    patched = ("connect_imap", "send_message", "ask_model")
    originals = {name: globals()[name] for name in patched}

    def wire(imap: _FakeImap) -> None:
        globals()["connect_imap"] = lambda _config: imap

    try:
        globals()["send_message"] = lambda _config, message: sent.append(message)
        globals()["ask_model"] = lambda *a, **k: "Start with units.\n\n— Buffy"

        first = _FakeImap(
            [
                (
                    "1",
                    "500",
                    _raw_email(
                        subject="Buffy: physics",
                        sender=owner,
                        to=owner,
                        message_id="<u1@mail.gmail.com>",
                        body="Help me i dont know how to do physics",
                    ),
                )
            ],
            owner=owner,
        )
        wire(first)
        answered = run(config, verbose=False)
        check("pipeline replies once", answered == 1 and len(sent) == 1)
        check("pipeline marks mail read", "1" in first.seen)
        check("pipeline logs out", first.logged_out)
        if sent:
            reply = sent[0]
            check("pipeline threads reply", reply["In-Reply-To"] == "<u1@mail.gmail.com>")
            check("pipeline sets bot header", reply[BOT_HEADER] == "1")
            check("pipeline reply subject", reply["Subject"] == "Re: Buffy: physics")
            check("pipeline reply signed", SIGNATURE in reply.get_content())

        # Same message unread again, with the sent reply already in the thread.
        if sent:
            first.entries.append(("2", "500", sent[0].as_bytes()))
        first.seen.clear()
        sent.clear()
        run(config, verbose=False)
        check("pipeline skips answered mail", len(sent) == 0)

        # Thread cap: six recent bot replies in the same thread.
        capped_entries: List[Tuple[str, str, bytes]] = [
            (
                "10",
                "600",
                _raw_email(
                    subject="Buffy: again",
                    sender=owner,
                    to=owner,
                    message_id="<u2@mail.gmail.com>",
                    body="one more please",
                ),
            )
        ]
        for index in range(6):
            capped_entries.append(
                (
                    str(11 + index),
                    "600",
                    _raw_email(
                        subject="Re: Buffy: again",
                        sender=owner,
                        to=owner,
                        message_id=f"<b{index}@mail.gmail.com>",
                        in_reply_to=f"<c{index}@mail.gmail.com>",
                        body="answer\n\n— Buffy",
                        bot=True,
                    ),
                )
            )
        capped = _FakeImap(capped_entries, owner=owner)
        wire(capped)
        sent.clear()
        run(config, verbose=False)
        check("pipeline honours thread cap", len(sent) == 0 and "10" in capped.seen)

        # Mail that is not for the bot.
        other = _FakeImap(
            [
                (
                    "20",
                    "700",
                    _raw_email(
                        subject="buffering notes",
                        sender=owner,
                        to=owner,
                        message_id="<u3@mail.gmail.com>",
                        body="not for the bot",
                    ),
                )
            ],
            owner=owner,
        )
        wire(other)
        sent.clear()
        run(config, verbose=False)
        check("pipeline ignores other mail", len(sent) == 0)

        # Gmail search extension missing: fall back to plain IMAP search.
        fallback = _FakeImap(
            [
                (
                    "40",
                    "900",
                    _raw_email(
                        subject="Buffy: fallback",
                        sender=owner,
                        to=owner,
                        message_id="<u5@mail.gmail.com>",
                        body="does the fallback work",
                    ),
                )
            ],
            owner=owner,
            no_gmail_search=True,
        )
        wire(fallback)
        sent.clear()
        run(config, verbose=False)
        check(
            "pipeline falls back without Gmail search",
            len(sent) == 1 and "40" in fallback.seen,
        )

        # Model failure still tells the owner, and does not retry forever.
        def boom(*_a: Any, **_k: Any) -> str:
            raise BotError("model API returned HTTP 401. bad key")

        globals()["ask_model"] = boom
        broken = _FakeImap(
            [
                (
                    "30",
                    "800",
                    _raw_email(
                        subject="Buffy",
                        sender=owner,
                        to=owner,
                        message_id="<u4@mail.gmail.com>",
                        body="help",
                    ),
                )
            ],
            owner=owner,
        )
        wire(broken)
        sent.clear()
        run(config, verbose=False)
        check("pipeline sends failure note", len(sent) == 1)
        if sent:
            note_text = sent[0].get_content()
            check("failure note explains", "Could not answer" in note_text and SIGNATURE in note_text)
        check("pipeline marks failed mail read", "30" in broken.seen)
    finally:
        for name, function in originals.items():
            globals()[name] = function


def selftest() -> int:
    owner = "sam.matthew.starner@gmail.com"
    checks: List[Tuple[str, bool]] = []

    def check(name: str, condition: bool) -> None:
        checks.append((name, bool(condition)))

    # subject rules
    check("plain subject matches", is_buffy_subject("Buffy"))
    check("subject with colon matches", is_buffy_subject("Buffy: physics"))
    check("replied subject matches", is_buffy_subject("Re: Buffy"))
    check("fwd subject matches", is_buffy_subject("Fwd: RE: Buffy help"))
    check("different subject rejected", not is_buffy_subject("buffering the stream"))
    check("buffy mid-subject rejected", not is_buffy_subject("Hello Buffy"))
    check("subject normalised", normalise_subject("Re: Fwd: Buffy") == "Buffy")

    # parsing a user message and a bot reply
    user_raw = _raw_email(
        subject="Buffy: physics",
        sender=f"Sam Starner <{owner}>",
        to=f"Sam Starner <{owner}>",
        message_id="<user-1@mail.gmail.com>",
        body="Help me i dont know how to do physics\n\nOn Mon, Dec 7, 2026 at 12:50 PM "
        "Sam Starner <sam.matthew.starner@gmail.com> wrote:\n> older text\n",
    )
    user = parse_message(user_raw)
    check("from parsed", address_of(user) == owner)
    check("not marked as bot", not is_bot_message(user))
    check(
        "quoted history stripped",
        strip_quoted(message_text(user)) == "Help me i dont know how to do physics",
    )

    html_raw = _raw_email(
        subject="Buffy",
        sender=owner,
        to=owner,
        message_id="<html-1@mail.gmail.com>",
        body="",
        html_only=True,
    )
    check("html body flattened", "help" in message_text(parse_message(html_raw)).lower())
    check("html tags removed", "<b>" not in message_text(parse_message(html_raw)))

    bot_raw = _raw_email(
        subject="Re: Buffy: physics",
        sender=f"Sam Starner <{owner}>",
        to=owner,
        message_id="<bot-1@mail.gmail.com>",
        in_reply_to="<user-1@mail.gmail.com>",
        references="<user-1@mail.gmail.com>",
        body="Multiply both sides by mass.\n\n\u2014 Buffy",
        bot=True,
    )
    bot = parse_message(bot_raw)
    check("bot reply detected", is_bot_message(bot))
    check("bot reply found for parent", has_bot_reply_to([user, bot], "<user-1@mail.gmail.com>"))
    check(
        "unrelated parent not answered",
        not has_bot_reply_to([user, bot], "<user-2@mail.gmail.com>"),
    )
    check("recent reply counted", summarise_thread([user, bot])["recent"] == 1)

    old = parse_message(
        _raw_email(
            subject="Re: Buffy",
            sender=owner,
            to=owner,
            message_id="<bot-old@mail.gmail.com>",
            in_reply_to="<user-0@mail.gmail.com>",
            body="old\n\n\u2014 Buffy",
            bot=True,
            date="Tue, 1 Jan 2019 10:00:00 -0500",
        )
    )
    check("old reply not counted as recent", summarise_thread([old])["recent"] == 0)

    # reply construction
    reply = build_reply(
        from_addr=owner,
        to_addr=owner,
        subject="Buffy: physics",
        parent_message_id="<user-1@mail.gmail.com>",
        references="<root@mail.gmail.com>",
        body="Do this first.\n\n\u2014 Buffy",
        message_id="<bot-2@mail.gmail.com>",
        date="Mon, 7 Dec 2026 13:00:00 -0000",
    )
    check("reply subject prefixed", reply["Subject"] == "Re: Buffy: physics")
    check("reply keeps parent", reply["In-Reply-To"] == "<user-1@mail.gmail.com>")
    check(
        "references chain extended",
        reply["References"].split()
        == ["<root@mail.gmail.com>", "<user-1@mail.gmail.com>"],
    )
    check("reply carries bot header", reply[BOT_HEADER] == "1")
    check("reply is plain text", reply.get_content_type() == "text/plain")
    check(
        "reply body intact",
        "Do this first." in reply.get_content(),
    )
    again = build_reply(
        from_addr=owner,
        to_addr=owner,
        subject="Re: Buffy",
        parent_message_id="<user-1@mail.gmail.com>",
        body="x\n\n\u2014 Buffy",
    )
    check("re: not doubled", again["Subject"] == "Re: Buffy")

    # reply finalising
    check("signature added once", finalise_reply("Answer").count(SIGNATURE) == 1)
    check(
        "existing signature kept",
        finalise_reply("Answer\n\n\u2014 Buffy").strip().endswith(SIGNATURE),
    )
    note = failure_note("model API returned HTTP 401. bad key")
    check("failure note is short", len(note.splitlines()) <= 4 and SIGNATURE in note)

    # prompt + payload
    persona = system_prompt()
    check("persona has no date placeholder", "{{DATE}}" not in persona)
    check("persona names the signature", SIGNATURE.split()[-1] in persona)
    transcript = thread_transcript(
        [
            ThreadMessage("Sam", "Buffy", None, "first question"),
            ThreadMessage("Buffy", "Re: Buffy", None, "first answer"),
        ]
    )
    check("transcript keeps both authors", "From: Sam" in transcript and "From: Buffy" in transcript)
    payload = build_payload("claude-sonnet-5-5", "sys", build_user_prompt(transcript))
    check("payload model", payload["model"] == "claude-sonnet-5-5")
    check("payload not streaming", payload["stream"] is False)
    check("payload roles", [m["role"] for m in payload["messages"]] == ["system", "user"])

    # API parsing + request shape
    calls: List[Any] = []

    def fake_opener(request: Any, timeout: int = 0) -> _FakeResponse:
        calls.append(request)
        return _FakeResponse(
            json.dumps({"choices": [{"message": {"content": "Do the reading."}}]}).encode()
        )

    config = Config(address=owner, app_password="x", api_key="k")
    text = ask_model(config, "sys", "user", opener=fake_opener, sleep=lambda _s: None)
    check("api reply parsed", text == "Do the reading.")
    check("api used bearer auth", calls and calls[0].get_header("Authorization") == "Bearer k")
    check("api hit default url", calls and calls[0].full_url == DEFAULT_API_URL)
    list_reply = extract_reply(
        {"choices": [{"message": {"content": [{"type": "text", "text": "a"}, {"text": "b"}]}}]}
    )
    check("list content joined", list_reply == "ab")
    try:
        extract_reply({"choices": []})
    except BotError:
        empty_raised = True
    else:
        empty_raised = False
    check("empty choices rejected", empty_raised)

    # config parsing
    with tempfile.TemporaryDirectory() as tmp:
        dotenv = Path(tmp) / ".env"
        dotenv.write_text(
            'GMAIL_ADDRESS="me@example.com"\nGMAIL_APP_PASSWORD=abcd efgh\n'
            "FREEBUFF_API_KEY=secret\nBUFFY_MAX_PER_RUN=2\n",
            encoding="utf-8",
        )
        saved = {k: os.environ.get(k) for k in (
            "GMAIL_ADDRESS",
            "GMAIL_APP_PASSWORD",
            "FREEBUFF_API_KEY",
            "BUFFY_MAX_PER_RUN",
        )}
        for key in saved:
            os.environ.pop(key, None)
        try:
            load_dotenv(dotenv)
            parsed = config_from_env()
            check("dotenv address", parsed.address == "me@example.com")
            check("dotenv password unspaced", parsed.app_password == "abcdefgh")
            check("dotenv run limit", parsed.max_per_run == 2)
            check("default model", parsed.model == DEFAULT_MODEL)
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    try:
        config_from_env()
        missing_raises = False
    except BotError as exc:
        missing_raises = "GMAIL" in str(exc) and "FREEBUFF_API_KEY" in str(exc)
    check("missing settings reported", missing_raises)

    # End to end over a fake inbox.
    _pipeline_checks(check)

    failures = [name for name, ok in checks if not ok]
    for name in failures:
        print(f"FAIL  {name}")
    print(f"selftest: {len(checks) - len(failures)}/{len(checks)} checks passed")
    return 1 if failures else 0


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Reply to Buffy mail in Gmail.")
    parser.add_argument("--dry-run", action="store_true", help="generate and print, send nothing")
    parser.add_argument("--selftest", action="store_true", help="offline checks, no network")
    parser.add_argument("--limit", type=int, default=0, help="max replies this run")
    parser.add_argument("--verbose", action="store_true", help="log every candidate")
    args = parser.parse_args(argv)

    if args.selftest:
        return selftest()

    load_dotenv()
    try:
        config = config_from_env(strict=False)
    except BotError as exc:
        print(f"buffy: {exc}", file=sys.stderr)
        return 1

    if not config.address or not config.app_password or not config.api_key:
        # Not configured yet: stay quiet and green so scheduled runs do not look broken.
        log(
            "not configured: set GMAIL_ADDRESS, GMAIL_APP_PASSWORD and FREEBUFF_API_KEY "
            "(repo secrets or .env). Nothing to do."
        )
        return 0

    limit = args.limit if args.limit and args.limit > 0 else config.max_per_run
    try:
        run(config, dry_run=args.dry_run, limit=limit, verbose=args.verbose)
    except BotError as exc:
        print(f"buffy: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
