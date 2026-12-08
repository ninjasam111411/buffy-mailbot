"""Offline checks for buffy_bot.py: no network, no credentials.

Run them with:  python3 buffy_bot.py --selftest
"""

from __future__ import annotations

import imaplib
import json
import os
import smtplib
import tempfile
from datetime import datetime, timezone
from email.message import EmailMessage, Message
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterable, List, Optional, Sequence, Tuple

import buffy_bot
from buffy_bot import (
    _header_text,
    _parse_date,
    BOT_ANSWER_HEADER,
    BOT_HEADER,
    DEFAULT_API_URL,
    DEFAULT_MODEL,
    MAX_REPLY_CHARS,
    MAX_REPLY_WORDS,
    SIGNATURE,
    BotError,
    Config,
    EmptyReply,
    ThreadMessage,
    TransientError,
    address_of,
    already_answered,
    ask_model,
    build_payload,
    build_reply,
    build_user_prompt,
    clean_message_id,
    config_from_env,
    extract_reply,
    failure_note,
    finalise_reply,
    imap_date,
    is_bot_authored,
    is_bot_message,
    is_buffy_subject,
    load_dotenv,
    load_ignore,
    message_text,
    normalise_subject,
    parse_message,
    recent_bot_replies,
    redact,
    run,
    send_message,
    strip_quoted,
    subject_of,
    system_prompt,
    thread_transcript,
)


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
        drop_fetch: Iterable[str] = (),
        refuse_thread_search: bool = False,
    ) -> None:
        self.entries = list(entries)
        self.owner = owner.lower()
        self.seen = set(seen)
        self.no_gmail_search = no_gmail_search
        self.drop_fetch = set(drop_fetch)
        self.refuse_thread_search = refuse_thread_search
        self.searches: List[List[str]] = []
        self.logged_out = False

    def select(self, mailbox: str, readonly: bool = False) -> Tuple[str, List[bytes]]:
        return "OK", [b"1"]

    def logout(self) -> Tuple[str, List[bytes]]:
        self.logged_out = True
        return "BYE", [b""]

    def uid(self, command: str, *args: Any) -> Tuple[str, List[Any]]:
        if command == "SEARCH":
            self.searches.append([str(arg) for arg in args])
            return "OK", [" ".join(self._search(args)).encode()]
        if command == "FETCH":
            return self._fetch(args)
        if command == "STORE":
            self.seen.add(str(args[0]))
            return "OK", [b""]
        return "NO", [None]

    def _search(self, args: Sequence[str]) -> List[str]:
        key = args[0].upper() if args else ""
        if key in {"X-GM-RAW", "SUBJECT"}:
            if key == "X-GM-RAW" and self.no_gmail_search:
                raise imaplib.IMAP4.error("search is not supported here")
            return [
                uid
                for uid, _, raw in self.entries
                if "buffy" in subject_of(parse_message(raw)).lower()
            ]
        if key == "X-GM-THRID":
            if self.refuse_thread_search:
                raise imaplib.IMAP4.error("thread search refused")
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
            if uid in self.drop_fetch:
                continue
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
    prompts: List[str] = []
    patched = ("connect_imap", "send_message", "ask_model", "load_ignore")
    originals = {name: getattr(buffy_bot, name) for name in patched}

    def wire(imap: _FakeImap) -> None:
        setattr(buffy_bot, "connect_imap", lambda _config: imap)

    def question(uid: str, thrid: str, subject: str, body: str, message_id: str) -> Tuple[str, str, bytes]:
        return (
            uid,
            thrid,
            _raw_email(
                subject=subject,
                sender=owner,
                to=owner,
                message_id=message_id,
                body=body,
            ),
        )

    try:
        setattr(buffy_bot, "load_ignore", lambda: set())
        setattr(buffy_bot, "send_message", lambda _config, message: sent.append(message))

        def fake_model(_config: Any, _system: str, user: str, **_kwargs: Any) -> str:
            prompts.append(user)
            return "Start with units.\n\n\u2014 Buffy"

        setattr(buffy_bot, "ask_model", fake_model)

        # 1. the ordinary case
        first = _FakeImap(
            [question("1", "500", "Buffy: physics", "Help me i dont know how to do physics", "<u1@mail.gmail.com>")],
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
        check(
            "pipeline searches unread Buffy mail first",
            bool(first.searches)
            and first.searches[0] == ["X-GM-RAW", '"from:me subject:Buffy is:unread"'],
        )

        # 2. the same mail again, now answered: the header is gone but the sign-off stays
        if sent:
            stripped = sent[0].as_bytes()
            parsed = parse_message(stripped)
            del parsed[BOT_HEADER]
            first.entries.append(("2", "500", parsed.as_bytes()))
        sent.clear()
        run(config, verbose=False)
        check("pipeline skips answered mail", len(sent) == 0)
        check(
            "pipeline spots a reply without the header",
            is_bot_authored(parse_message(first.entries[-1][2]), owner),
        )

        # 3. two unanswered mails in one thread: each answer fits its own message
        pair = _FakeImap(
            [
                question("3", "550", "Buffy: first", "first question", "<p1@mail.gmail.com>"),
                question("4", "550", "Buffy: first", "second question", "<p2@mail.gmail.com>"),
            ],
            owner=owner,
        )
        wire(pair)
        sent.clear()
        prompts.clear()
        run(config, verbose=False)
        check("pipeline answers both mails", len(sent) == 2)
        check(
            "first answer never sees the later mail",
            len(prompts) == 2 and "second question" not in prompts[0],
        )
        check(
            "second answer carries the whole thread in order",
            len(prompts) == 2
            and "second question" in prompts[1]
            and prompts[1].index("first question") < prompts[1].index("second question"),
        )

        # 4. the thread cap
        capped_entries: List[Tuple[str, str, bytes]] = [
            question("10", "600", "Buffy: again", "one more please", "<u2@mail.gmail.com>")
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
                        body="answer\n\n\u2014 Buffy",
                    ),
                )
            )
        capped = _FakeImap(capped_entries, owner=owner)
        wire(capped)
        sent.clear()
        run(config, verbose=False)
        check("pipeline honours thread cap", len(sent) == 0 and "10" in capped.seen)

        # 5. mail that is not for the bot
        other = _FakeImap(
            [
                question("20", "700", "About buffy", "not addressed to the bot", "<u3@mail.gmail.com>"),
                question("21", "700", "Hello Buffy", "only mentions the name", "<u6@mail.gmail.com>"),
            ],
            owner=owner,
        )
        wire(other)
        sent.clear()
        run(config, verbose=False)
        check("pipeline ignores other mail", len(sent) == 0 and "20" not in other.seen and "21" not in other.seen)

        # 6. the pre-install ignore list
        ignored = _FakeImap(
            [question("25", "720", "Buffy: old", "pre-install backlog", "<old@mail.gmail.com>")],
            owner=owner,
        )
        wire(ignored)
        setattr(buffy_bot, "load_ignore", lambda: {"<old@mail.gmail.com>"})
        sent.clear()
        run(config, verbose=False)
        check("pipeline honours the ignore list", len(sent) == 0 and "25" in ignored.seen)
        setattr(buffy_bot, "load_ignore", lambda: set())

        # 7. Gmail search extension missing: fall back to plain IMAP search
        fallback = _FakeImap(
            [question("40", "900", "Buffy: fallback", "does the fallback work", "<u5@mail.gmail.com>")],
            owner=owner,
            no_gmail_search=True,
        )
        wire(fallback)
        sent.clear()
        run(config, verbose=False)
        check("pipeline falls back without Gmail search", len(sent) == 1 and "40" in fallback.seen)

        # 8. a hand-written answer already counts, so the owner is not answered twice
        hand = _FakeImap(
            [
                question("50", "950", "Buffy: hand", "already handled", "<h1@mail.gmail.com>"),
                (
                    "51",
                    "950",
                    _raw_email(
                        subject="Re: Buffy: hand",
                        sender=owner,
                        to=owner,
                        message_id="<h2@mail.gmail.com>",
                        in_reply_to="<h1@mail.gmail.com>",
                        body="I sorted it out myself.\n\nSam",
                    ),
                ),
            ],
            owner=owner,
        )
        wire(hand)
        sent.clear()
        run(config, verbose=False)
        # The hand-written note is itself a Buffy-subject mail, so it may be answered;
        # the question it answers must not be.
        check(
            "pipeline never answers an answered question",
            "50" in hand.seen
            and not any(message["In-Reply-To"] == "<h1@mail.gmail.com>" for message in sent),
        )

        # 9. model failure still tells the owner, and does not retry forever
        def boom(*_a: Any, **_k: Any) -> str:
            raise BotError("model API returned HTTP 401. bad key")

        setattr(buffy_bot, "ask_model", boom)
        broken = _FakeImap(
            [question("30", "800", "Buffy", "help", "<u4@mail.gmail.com>")],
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

        # 10. a transient model failure leaves the mail for the next run
        def flaky(*_a: Any, **_k: Any) -> str:
            raise TransientError("model API unreachable: timed out")

        setattr(buffy_bot, "ask_model", flaky)
        retry = _FakeImap(
            [question("60", "960", "Buffy: retry", "please try again", "<r1@mail.gmail.com>")],
            owner=owner,
        )
        wire(retry)
        sent.clear()
        run(config, verbose=False)
        check("a transient failure sends nothing", len(sent) == 0)
        check("a transient failure leaves the mail unread", "60" not in retry.seen)

        # 11. a thread longer than the fetch window still answers, even when the
        #     question outside it carries a naive "-0000" date
        long_entries: List[Tuple[str, str, bytes]] = [
            (
                "70",
                "970",
                _raw_email(
                    subject="Buffy: long",
                    sender=owner,
                    to=owner,
                    message_id="<l0@mail.gmail.com>",
                    body="the question",
                    date="Mon, 7 Dec 2026 13:00:00 -0000",
                ),
            )
        ]
        for index in range(20):
            long_entries.append(
                (
                    str(71 + index),
                    "970",
                    _raw_email(
                        subject="Re: Buffy: long",
                        sender=owner,
                        to=owner,
                        message_id=f"<l{index + 1}@mail.gmail.com>",
                        in_reply_to=f"<x{index}@mail.gmail.com>",
                        body="an old answer\n\n\u2014 Buffy",
                        date="Tue, 1 Jan 2019 10:00:00 -0500",
                    ),
                )
            )
        long_thread = _FakeImap(long_entries, owner=owner)
        wire(long_thread)
        sent.clear()
        setattr(buffy_bot, "ask_model", fake_model)
        run(config, verbose=False)
        check(
            "a parent outside the fetch window still answers",
            len(sent) == 1 and sent[0]["In-Reply-To"] == "<l0@mail.gmail.com>" and "70" in long_thread.seen,
        )

        # 12. a thread that cannot be read completely is never answered twice
        unreadable = _FakeImap(
            [
                question("80", "980", "Buffy: half read", "already answered once", "<q1@mail.gmail.com>"),
                (
                    "81",
                    "980",
                    _raw_email(
                        subject="Re: Buffy: half read",
                        sender=owner,
                        to=owner,
                        message_id="<r2@mail.gmail.com>",
                        in_reply_to="<q1@mail.gmail.com>",
                        body="the answer\n\n\u2014 Buffy",
                        date="Tue, 1 Jan 2019 10:00:00 -0500",
                    ),
                ),
            ],
            owner=owner,
            drop_fetch=("81",),
        )
        wire(unreadable)
        sent.clear()
        run(config, verbose=False)
        check("an unreadable thread sends nothing", len(sent) == 0)
        check("an unreadable thread leaves the mail unread", "80" not in unreadable.seen)

        # 13. a refused thread search means unknown, not empty
        refused = _FakeImap(
            [question("90", "990", "Buffy: refused", "does this answer", "<s1@mail.gmail.com>")],
            owner=owner,
            refuse_thread_search=True,
        )
        wire(refused)
        sent.clear()
        run(config, verbose=False)
        check("a refused thread search sends nothing", len(sent) == 0)
        check("a refused thread search leaves the mail unread", "90" not in refused.seen)
    finally:
        for name, function in originals.items():
            setattr(buffy_bot, name, function)


def demo() -> int:
    """Walk the whole path on fakes and print what it did.

    No network, no credentials, no mail: the IMAP client, the SMTP client and the
    HTTP transport are all replaced, so this runs on a laptop with no keys set.
    """
    owner = "sam.matthew.starner@gmail.com"
    config = Config(address=owner, app_password="x", api_key="k")
    sent: List[EmailMessage] = []
    calls = {"model": 0}

    answer = (
        "Start with one worked example, not the start of the chapter.\n\n"
        "1. Open the formula sheet and copy the three motion equations onto paper.\n"
        "2. List the problem's numbers as distance, time or speed.\n"
        "3. Pick the equation whose three letters match that list.\n\n"
        "Do step 1 now, about 2 minutes. Send me the problem text and I will pick "
        "the equation with you.\n\n"
        "\u2014 Buffy"
    )

    def fake_open(request: Any, timeout: Any = 0) -> _FakeResponse:
        calls["model"] += 1
        return _FakeResponse(
            json.dumps({"choices": [{"message": {"content": answer}}]}).encode()
        )

    class _Quiet:
        def quit(self) -> None:
            return None

    saved = {
        name: getattr(buffy_bot, name)
        for name in ("connect_imap", "send_message", "smtp_login", "load_ignore")
    }
    real_open = buffy_bot.urllib.request.urlopen
    try:
        buffy_bot.load_ignore = lambda: set()  # type: ignore[assignment]
        buffy_bot.send_message = lambda _c, message: sent.append(message)  # type: ignore[assignment]
        buffy_bot.smtp_login = lambda _c: _Quiet()  # type: ignore[assignment]
        buffy_bot.urllib.request.urlopen = fake_open  # type: ignore[assignment]

        def wire(entries: Sequence[Tuple[str, str, bytes]], **kwargs: Any) -> _FakeImap:
            imap = _FakeImap(list(entries), owner=owner, **kwargs)
            buffy_bot.connect_imap = lambda _c: imap  # type: ignore[assignment]
            return imap

        def mail(
            uid: str,
            thrid: str,
            subject: str,
            body: str,
            message_id: str,
            *,
            in_reply_to: Optional[str] = None,
            bot: bool = False,
        ) -> Tuple[str, str, bytes]:
            return (
                uid,
                thrid,
                _raw_email(
                    subject=subject,
                    sender=owner,
                    to=owner,
                    message_id=message_id,
                    in_reply_to=in_reply_to,
                    body=body,
                    bot=bot,
                ),
            )

        physics = mail(
            "25",
            "500",
            "Buffy: physics",
            "Help me i dont know how to do physics\n\n"
            "On Sun, Dec 6, 2026 at 9:12 PM Sam Starner <sam@example.com> wrote:\n"
            "> earlier answer about units\n> and another quoted line\n",
            "<physics@mail.gmail.com>",
        )

        print("Buffy offline demo: fake inbox, fake SMTP, fake model API.")
        print("No network, no credentials, no mail sent.\n")

        print("1. --dry-run on the unanswered physics mail")
        imap = wire([physics])
        sent.clear()
        before = calls["model"]
        run(config, dry_run=True, verbose=True)
        print(f"   model calls: {calls['model'] - before}, messages sent: {len(sent)}")
        print(f"   question left unread: {'25' not in imap.seen}\n")

        print("2. loop guard: a message carrying X-Buffy-Bot")
        own_reply = mail(
            "26",
            "500",
            "Re: Buffy: physics",
            answer,
            "<own@mail.gmail.com>",
            in_reply_to="<physics@mail.gmail.com>",
            bot=True,
        )
        imap = wire([own_reply])
        sent.clear()
        before = calls["model"]
        run(config, verbose=True)
        print(f"   model calls: {calls['model'] - before}, messages sent: {len(sent)}")
        print(f"   bot mail marked read: {'26' in imap.seen}\n")

        print("3. loop guard: thread already holds an answer to that mail")
        asked = mail(
            "28",
            "501",
            "Buffy: physics",
            "Help me i dont know how to do physics",
            "<physics2@mail.gmail.com>",
        )
        answered = mail(
            "27",
            "501",
            "Re: Buffy: physics",
            answer,
            "<answered@mail.gmail.com>",
            in_reply_to="<physics2@mail.gmail.com>",
            bot=True,
        )
        imap = wire([asked, answered])
        sent.clear()
        before = calls["model"]
        run(config, verbose=True)
        print(f"   model calls: {calls['model'] - before}, messages sent: {len(sent)}")
        print(f"   question marked read: {'28' in imap.seen}\n")

        print("4. loop guard: six answers already in this thread today")
        capped: List[Tuple[str, str, bytes]] = [
            mail("35", "600", "Buffy: again", "one more please", "<cap-question@mail.gmail.com>")
        ]
        for index in range(6):
            capped.append(
                mail(
                    str(36 + index),
                    "600",
                    "Re: Buffy: again",
                    "an answer\n\n\u2014 Buffy",
                    f"<cap{index}@mail.gmail.com>",
                    in_reply_to=f"<other{index}@mail.gmail.com>",
                    bot=True,
                )
            )
        imap = wire(capped)
        sent.clear()
        before = calls["model"]
        run(config, verbose=True)
        print(f"   model calls: {calls['model'] - before}, messages sent: {len(sent)}")
        print(f"   capped mail marked read: {'35' in imap.seen}\n")

        print("5. quoted history")
        raw_body = message_text(parse_message(physics[2]))
        print(f"   raw message: {len(raw_body)} characters")
        print(f"   after strip_quoted: {strip_quoted(raw_body)!r}\n")

        print("6. the 250-word ceiling")
        spoken = " ".join(f"word{index}" for index in range(312))
        final = finalise_reply(spoken)
        print(f"   model said: {len(spoken.split())} words")
        print(f"   reply is: {len(final.split())} words")
        print(f"   sign-off intact: {final.rstrip().endswith(SIGNATURE)}\n")

        print(f"messages sent in the whole demo: {len(sent)}")
        return 0
    finally:
        for name, value in saved.items():
            setattr(buffy_bot, name, value)
        buffy_bot.urllib.request.urlopen = real_open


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
    check("not bot authored", not is_bot_authored(user, owner))
    check(
        "quoted history stripped",
        strip_quoted(message_text(user)) == "Help me i dont know how to do physics",
    )
    headerish = "Subject: my struggle\nTo: nobody\n\nI cannot do physics, help"
    check("a header-ish body survives", strip_quoted(headerish) == headerish)
    check(
        "a pasted traceback survives",
        "> Traceback (most recent call last) > ValueError"
        in " ".join(strip_quoted("help\n\n> Traceback (most recent call last)\n> ValueError").split()),
    )
    check(
        "a pasted header block is dropped",
        strip_quoted(
            "question\n\nFrom: Sam <sam@example.com>\nSent: today\nTo: Sam\n\nold text"
        )
        == "question",
    )
    check(
        "a wrapped attribution is stripped",
        strip_quoted(
            "the question\n\nOn Mon, Dec 7, 2026 at 12:50 PM Sam Starner\n"
            "<sam@example.com> wrote:\n> old thread\n"
        )
        == "the question",
    )
    prose = "On the parser I wrote:\nit strips quotes now"
    check("prose ending in wrote: is not emptied", strip_quoted(prose) == prose)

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

    def entry_of(raw: bytes) -> ThreadMessage:
        message = parse_message(raw)
        is_bot = is_bot_authored(message, owner)
        return ThreadMessage(
            role="Buffy" if is_bot else "Sam",
            subject=subject_of(message),
            date=parsedate_to_datetime(_header_text(message.get("Date"))),
            body=strip_quoted(message_text(message)),
            message_id=clean_message_id(message.get("Message-ID")),
            in_reply_to=clean_message_id(message.get("In-Reply-To")),
            is_bot=is_bot,
        )

    user_entry = entry_of(user_raw)
    bot_entry = entry_of(bot_raw)
    check(
        "bot reply found for parent",
        already_answered([user_entry, bot_entry], "<user-1@mail.gmail.com>"),
    )
    check(
        "unrelated parent not answered",
        not already_answered([user_entry, bot_entry], "<user-2@mail.gmail.com>"),
    )
    check("recent reply counted", recent_bot_replies([user_entry, bot_entry]) == 1)
    hand_raw = _raw_email(
        subject="Re: Buffy: physics",
        sender=owner,
        to=owner,
        message_id="<hand-1@mail.gmail.com>",
        in_reply_to="<user-1@mail.gmail.com>",
        body="Handled it myself.\n\nSam",
    )
    check(
        "a hand-written answer counts too",
        already_answered([user_entry, entry_of(hand_raw)], "<user-1@mail.gmail.com>"),
    )
    check(
        "a reply found only by its answers header counts",
        already_answered(
            [ThreadMessage("Buffy", "Re: Buffy", None, "x", answers="<lost@mail.gmail.com>")],
            "<lost@mail.gmail.com>",
        ),
    )

    unsigned = parse_message(
        _raw_email(
            subject="Re: Buffy",
            sender=owner,
            to=owner,
            message_id="<bot-2@mail.gmail.com>",
            in_reply_to="<user-1@mail.gmail.com>",
            body="no signature here",
        )
    )
    check("unsigned reply is not bot mail", not is_bot_authored(unsigned, owner))
    stripped = parse_message(
        _raw_email(
            subject="Re: Buffy",
            sender=owner,
            to=owner,
            message_id="<bot-3@mail.gmail.com>",
            in_reply_to="<user-1@mail.gmail.com>",
            body="signature only\n\n\u2014 Buffy",
        )
    )
    check("signature alone marks a reply as bot mail", is_bot_authored(stripped, owner))
    fresh = parse_message(
        _raw_email(
            subject="Buffy: physics",
            sender=owner,
            to=owner,
            message_id="<user-2@mail.gmail.com>",
            body="a question\n\n\u2014 Buffy",
        )
    )
    check("a sign-off alone is not a reply", not is_bot_authored(fresh, owner))

    old_raw = _raw_email(
        subject="Re: Buffy",
        sender=owner,
        to=owner,
        message_id="<bot-old@mail.gmail.com>",
        in_reply_to="<user-0@mail.gmail.com>",
        body="old\n\n\u2014 Buffy",
        bot=True,
        date="Tue, 1 Jan 2019 10:00:00 -0500",
    )
    check(
        "old reply not counted as recent",
        recent_bot_replies([entry_of(old_raw)]) == 0,
    )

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
    check(
        "reply records the parent it answers",
        reply[BOT_ANSWER_HEADER] == "<user-1@mail.gmail.com>",
    )
    check("reply is plain text", reply.get_content_type() == "text/plain")
    check("reply body intact", "Do this first." in reply.get_content())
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
    long_reply = finalise_reply("x" * (MAX_REPLY_CHARS + 500))
    check("a long reply keeps the signature", long_reply.endswith(SIGNATURE))
    check("a long reply stays within budget", len(long_reply) <= MAX_REPLY_CHARS)
    spoken = " ".join(f"word{index}" for index in range(312))
    wordy = finalise_reply(spoken)
    check("a long reply is cut to the word ceiling", len(wordy.split()) <= MAX_REPLY_WORDS)
    check("a cut reply keeps its sign-off", wordy.rstrip().endswith(SIGNATURE))
    check("a short reply is untouched", finalise_reply("Short answer.").splitlines()[0] == "Short answer.")
    at_limit = " ".join(f"word{index}" for index in range(250))
    check("250 words in stays within the ceiling", len(finalise_reply(at_limit).split()) <= MAX_REPLY_WORDS)
    near_limit = " ".join(f"word{index}" for index in range(249))
    check("249 words in stays within the ceiling", len(finalise_reply(near_limit).split()) <= MAX_REPLY_WORDS)
    check("the ceiling keeps the sign-off", finalise_reply(at_limit).rstrip().endswith(SIGNATURE))
    quoted_sig = finalise_reply("Quoting: \u2014 Buffy\n\nand then the answer continues.")
    check("a quoted sign-off still gets one at the end", quoted_sig.rstrip().endswith(SIGNATURE))
    check("the quoted line survives", "Quoting: \u2014 Buffy" in quoted_sig)
    check("only one line ends the reply", quoted_sig.rstrip().splitlines()[-1] == SIGNATURE)
    for variant in ("\u2014 Buffy", "\u2013 Buffy", "- Buffy"):
        once = finalise_reply(f"Answer.\n\n{variant}")
        check(
            f"a {variant!r} sign-off is not doubled",
            once.splitlines()[-1] == SIGNATURE and variant not in once.splitlines()[:-1],
        )
    try:
        finalise_reply("\u2014 Buffy")
        only_sign = False
    except EmptyReply:
        only_sign = True
    doubled = finalise_reply("Answer.\n\n\u2014 Buffy\n\n- Buffy")
    check("a doubled sign-off is collapsed", doubled.splitlines() == ["Answer.", "", SIGNATURE])
    check("a reply that is only a sign-off is refused", only_sign)
    empty_hint = failure_note("the model returned an empty reply", empty=True)
    check("an empty reply does not blame the key", "FREEBUFF_API_KEY" not in empty_hint)
    check("a real failure still names the key", "FREEBUFF_API_KEY" in failure_note("HTTP 401"))
    dateless = ThreadMessage("Buffy", "Re: Buffy", None, "no date", is_bot=True)
    check("an undated bot reply counts toward the cap", recent_bot_replies([dateless]) == 1)
    check(
        "the plan's search string is the one used",
        buffy_bot.SEARCH_QUERY == '"from:me subject:Buffy is:unread"',
    )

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

    # API hiccups that are worth another attempt
    attempts = {"count": 0}

    def flaky_opener(request: Any, timeout: int = 0) -> _FakeResponse:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return _FakeResponse(b'{"choices": []}')
        return _FakeResponse(
            json.dumps({"choices": [{"message": {"content": "Second time."}}]}).encode()
        )

    retried = ask_model(config, "sys", "user", opener=flaky_opener, sleep=lambda _s: None)
    check("an empty 200 is retried", retried == "Second time." and attempts["count"] == 2)
    try:
        extract_reply({"choices": []})
    except TransientError:
        transient_empty = True
    else:
        transient_empty = False
    check("no choices counts as transient", transient_empty)

    # An SMTP connection that dies mid-send must not take the run down with it
    saved_login = buffy_bot.smtp_login

    class _DeadSmtp:
        sent = 0

        def send_message(self, _message: Any) -> None:
            _DeadSmtp.sent += 1
            raise smtplib.SMTPServerDisconnected("connection lost")

        def quit(self) -> None:
            pass

    buffy_bot.smtp_login = lambda _config: _DeadSmtp()
    try:
        send_message(config, EmailMessage(), sleep=lambda _s: None)
        smtp_wrapped = False
    except BotError as exc:
        smtp_wrapped = "SMTP" in str(exc)
    finally:
        buffy_bot.smtp_login = saved_login
    check("a dead smtp connection becomes a bot error", smtp_wrapped)
    check("a dropped send is not retried, so no second copy", _DeadSmtp.sent == 1)

    # A socket that dies mid-IMAP call must be a logged error, not a traceback
    class _DropFetch:
        def uid(self, *_args: Any, **_kwargs: Any) -> Any:
            raise imaplib.IMAP4.abort("socket error: connection reset")

    try:
        buffy_bot.fetch_message(_DropFetch(), "7")
        fetch_wrapped = False
    except TransientError:
        fetch_wrapped = True
    check("a dropped fetch is a transient bot error", fetch_wrapped)

    class _DropSelect(_FakeImap):
        def select(self, *_args: Any, **_kwargs: Any) -> Any:
            raise imaplib.IMAP4.abort("socket error: connection reset")

    saved_connect = buffy_bot.connect_imap
    buffy_bot.connect_imap = lambda _config: _DropSelect([], owner=config.address)
    select_wrapped = False
    try:
        run(config, verbose=False)
    except TransientError:
        select_wrapped = True
    finally:
        buffy_bot.connect_imap = saved_connect
    check("a dropped select cannot escape as a traceback", select_wrapped)

    # dates and the ignore list
    check("imap date format", imap_date(datetime(2026, 12, 7, tzinfo=timezone.utc)) == "07-Dec-2026")
    offsetless = _parse_date("Mon, 7 Dec 2026 13:00:00 -0000")
    offset = _parse_date("Mon, 7 Dec 2026 13:00:00 +0100")
    check("a -0000 date is made aware", offsetless is not None and offsetless.tzinfo is not None)
    check("an offset date is normalised to utc", offset is not None and offset.hour == 12)
    check(
        "addresses are redacted from logs",
        redact("Gmail said <sam@example.com> failed") == "Gmail said <[address]> failed",
    )
    with tempfile.TemporaryDirectory() as tmp:
        ignore_file = Path(tmp) / "ignore.txt"
        ignore_file.write_text("# comments skip\n<One@Mail>\n\n<two@mail>\n", encoding="utf-8")
        entries = load_ignore(ignore_file)
        check("ignore list parsed", entries == {"<one@mail>", "<two@mail>"})
        check("missing ignore list is empty", load_ignore(Path(tmp) / "absent.txt") == set())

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


