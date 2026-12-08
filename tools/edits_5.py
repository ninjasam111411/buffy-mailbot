"""Edit set 5 of 6: exact replacements for the pending fix."""

EDITS = [
    (
        'tests/test_bot.py',
        'demo part 1',
        r"""def selftest() -> int:
    owner = "sam.matthew.starner@gmail.com"
""",
        r'''def demo() -> int:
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



# @@DEMO2@@

def selftest() -> int:
    owner = "sam.matthew.starner@gmail.com"
''',
    ),
]
