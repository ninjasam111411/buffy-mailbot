"""Edit set 3 of 6: exact replacements for the pending fix."""

EDITS = [
    (
        'buffy_bot.py',
        'two-pass search',
        r"""def search_candidates(imap: imaplib.IMAP4_SSL) -> List[str]:
    try:
        return imap_search(imap, ["X-GM-RAW", SEARCH_QUERY])
    except BotError:
        since = imap_date(datetime.now(timezone.utc) - timedelta(days=FALLBACK_DAYS))
        log("Gmail search extension unavailable, using a plain IMAP search")
        return imap_search(imap, ["SUBJECT", '"Buffy"', "SINCE", since])
""",
        r'''def recent_query(days: int = FALLBACK_DAYS) -> str:
    return RECENT_QUERY.format(days=days)


def search_candidates(imap: imaplib.IMAP4_SSL) -> List[str]:
    """UIDs worth looking at: unread first, then recent mail that was opened."""
    found: List[str] = []

    def extend(uids: Sequence[str]) -> None:
        for uid in uids:
            if uid not in found:
                found.append(uid)

    try:
        extend(imap_search(imap, ["X-GM-RAW", SEARCH_QUERY]))
    except BotError:
        since = imap_date(datetime.now(timezone.utc) - timedelta(days=FALLBACK_DAYS))
        log("Gmail search extension unavailable, using a plain IMAP search")
        extend(imap_search(imap, ["SUBJECT", '"Buffy"', "SINCE", since]))
        return found
    try:
        extend(imap_search(imap, ["X-GM-RAW", recent_query()]))
    except BotError as exc:
        # The unread pass already ran; this one only widens it.
        log(f"recent-mail search skipped: {str(exc)[:120]}")
    return found
''',
    ),
    (
        'buffy_bot.py',
        'demo flag',
        r"""    parser.add_argument("--selftest", action="store_true", help="offline checks, no network")
""",
        r"""    parser.add_argument("--selftest", action="store_true", help="offline checks, no network")
    parser.add_argument("--demo", action="store_true", help="offline walkthrough, no network")
""",
    ),
    (
        'buffy_bot.py',
        'demo branch in main',
        r"""    if args.selftest:
        from tests.test_bot import selftest as offline_checks

        return offline_checks()
""",
        r"""    if args.selftest:
        from tests.test_bot import selftest as offline_checks

        return offline_checks()
    if args.demo:
        from tests.test_bot import demo as offline_demo

        return offline_demo()
""",
    ),
    (
        'tests/test_bot.py',
        'import the ceiling',
        r"""    MAX_REPLY_CHARS,
    SIGNATURE,
""",
        r"""    MAX_REPLY_CHARS,
    MAX_REPLY_WORDS,
    SIGNATURE,
""",
    ),
    (
        'tests/test_bot.py',
        'record the searches',
        r"""        self.refuse_thread_search = refuse_thread_search
        self.logged_out = False
""",
        r"""        self.refuse_thread_search = refuse_thread_search
        self.searches: List[List[str]] = []
        self.logged_out = False
""",
    ),
]
