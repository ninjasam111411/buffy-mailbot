"""Edit set 1 of 6: exact replacements for the pending fix."""

EDITS = [
    (
        'buffy_bot.py',
        'docstring demo line',
        r"""    python3 buffy_bot.py --selftest    # offline checks, no network, no credentials
""",
        r"""    python3 buffy_bot.py --selftest    # offline checks, no network, no credentials
    python3 buffy_bot.py --demo        # offline walkthrough with a fake inbox
""",
    ),
    (
        'buffy_bot.py',
        'unread search plus recent pass',
        r"""# Gmail's own search syntax, evaluated by the server. Deliberately NOT is:unread:
# opening the mail yourself before the next run must not cancel the reply. What a
# message has already been answered is decided below, from the thread's headers.
SEARCH_QUERY = '"from:me subject:Buffy newer_than:7d"'
FALLBACK_DAYS = 7
""",
        r"""# Gmail's own search syntax, evaluated by the server.
SEARCH_QUERY = '"from:me subject:Buffy is:unread"'
# A second pass, because Gmail marks a mail read the moment it is opened: a question
# opened on a phone before the next run is no longer unread, and must still be
# answered. Dedupe stays thread-based, so the two passes cannot answer twice.
RECENT_QUERY = '"from:me subject:Buffy newer_than:{days}d"'
FALLBACK_DAYS = 7
""",
    ),
    (
        'buffy_bot.py',
        'word ceiling constant',
        r"""MAX_INPUT_CHARS = 4000
MAX_REPLY_CHARS = 6000
""",
        r"""MAX_INPUT_CHARS = 4000
MAX_REPLY_WORDS = 250
MAX_REPLY_CHARS = 6000
""",
    ),
    (
        'buffy_bot.py',
        'sentence and word patterns',
        r"""_ATTRIBUTION = re.compile(r"^on\s.+wrote:\s*$", re.IGNORECASE)
""",
        r"""_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")
_WORD = re.compile(r"\S+")

_ATTRIBUTION = re.compile(r"^on\s.+wrote:\s*$", re.IGNORECASE)
""",
    ),
]
