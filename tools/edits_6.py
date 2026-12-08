"""Edit set 6 of 6: exact replacements for the pending fix."""

EDITS = [
    (
        'tests/test_bot.py',
        'demo part 2',
        r"""

# @@DEMO2@@

def selftest() -> int:
    owner = "sam.matthew.starner@gmail.com"
""",
        r"""        print("4. loop guard: six answers already in this thread today")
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
""",
    ),
]
