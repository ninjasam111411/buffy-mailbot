"""Edit set 2 of 6: exact replacements for the pending fix."""

EDITS = [
    (
        'buffy_bot.py',
        'word clamp in finalise_reply',
        r"""def finalise_reply(text: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        raise BotError("model returned an empty reply")
    # Cut first, sign afterwards: a long answer must never lose its sign-off, which
    # is also the fallback the loop guard looks for when the header is stripped.
    budget = MAX_REPLY_CHARS - len(SIGNATURE) - 2
    if len(cleaned) > budget:
        cut = cleaned.rfind("\n", 0, budget)
        cleaned = cleaned[: cut if cut > 0 else budget].rstrip()
    if SIGNATURE not in cleaned:
        cleaned = f"{cleaned}\n\n{SIGNATURE}"
    return cleaned
""",
        r'''def _word_count(text: str) -> int:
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


def finalise_reply(text: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        raise BotError("model returned an empty reply")
    # Cut first, sign afterwards: a long answer must never lose its sign-off, which
    # is also the fallback the loop guard looks for when the header is stripped.
    if _word_count(cleaned) > MAX_REPLY_WORDS:
        # The sign-off is counted inside the ceiling, so it cannot be what is cut.
        cleaned = clamp_words(cleaned, MAX_REPLY_WORDS - _word_count(SIGNATURE))
    budget = MAX_REPLY_CHARS - len(SIGNATURE) - 2
    if len(cleaned) > budget:
        cut = cleaned.rfind("\n", 0, budget)
        cleaned = cleaned[: cut if cut > 0 else budget].rstrip()
    if SIGNATURE not in cleaned:
        cleaned = f"{cleaned}\n\n{SIGNATURE}"
    return cleaned
''',
    ),
]
