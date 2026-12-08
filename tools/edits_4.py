"""Edit set 4 of 6: exact replacements for the pending fix."""

EDITS = [
    (
        'tests/test_bot.py',
        'log every search',
        r"""        if command == "SEARCH":
            return "OK", [" ".join(self._search(args)).encode()]
""",
        r"""        if command == "SEARCH":
            self.searches.append([str(arg) for arg in args])
            return "OK", [" ".join(self._search(args)).encode()]
""",
    ),
    (
        'tests/test_bot.py',
        'assert the search shape',
        r"""            check("pipeline reply signed", SIGNATURE in reply.get_content())
""",
        r"""            check("pipeline reply signed", SIGNATURE in reply.get_content())
        check(
            "pipeline searches unread Buffy mail first",
            bool(first.searches)
            and first.searches[0] == ["X-GM-RAW", '"from:me subject:Buffy is:unread"'],
        )
        check(
            "pipeline also scans mail already opened",
            any("newer_than" in search[1] for search in first.searches if len(search) > 1),
        )
""",
    ),
    (
        'tests/test_bot.py',
        'assert the clamp and the search string',
        r"""    check("a long reply stays within budget", len(long_reply) <= MAX_REPLY_CHARS)
""",
        r"""    check("a long reply stays within budget", len(long_reply) <= MAX_REPLY_CHARS)
    spoken = " ".join(f"word{index}" for index in range(312))
    wordy = finalise_reply(spoken)
    check("a long reply is cut to the word ceiling", len(wordy.split()) <= MAX_REPLY_WORDS)
    check("a cut reply keeps its sign-off", wordy.rstrip().endswith(SIGNATURE))
    check("a short reply is untouched", finalise_reply("Short answer.").splitlines()[0] == "Short answer.")
    check(
        "the plan's search string is the one used",
        buffy_bot.SEARCH_QUERY == '"from:me subject:Buffy is:unread"',
    )
    check("the recent pass widens it", "newer_than:7d" in buffy_bot.recent_query())
""",
    ),
]
