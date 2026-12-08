# buffy-mailbot

Answers mail you send yourself with a subject starting with `Buffy`. It runs on
GitHub Actions every five minutes, so your Mac can be off.

```
You    →  to: you@gmail.com   subject: Buffy: how do I get past this error?
Buffy  →  same thread         next action first, signed "— Buffy"
```

Replies follow the style of [ayghri/i-have-adhd](https://github.com/ayghri/i-have-adhd):
next action first, numbered steps, five items at most, concrete time estimates, one
next action at the end, no preamble or closing pleasantries.

## Setup (about 4 minutes, one time)

1. **Make a Gmail app password.** Turn on 2-Step Verification, then open
   [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords),
   create one named `buffy-bot`, and copy the 16 characters.
2. **Get a Freebuff API key** at [freebuff.com/account/api](https://freebuff.com/account/api).
3. **Add three repository secrets** (Settings → Secrets and variables → Actions →
   New repository secret). Never put them in a file here:

   | Secret | Value |
   | --- | --- |
   | `GMAIL_ADDRESS` | the mailbox to watch, e.g. `you@gmail.com` |
   | `GMAIL_APP_PASSWORD` | the 16-character app password |
   | `FREEBUFF_API_KEY` | the key from step 2 |

4. **Test it.** Email yourself with the subject `Buffy test`, then watch
   Actions → buffy-mailbot. The answer usually lands within 5 minutes; GitHub can
   be slow at busy times.

Until those secrets exist every run exits 0 with a warning, so the Actions tab
stays green while you set things up.

## What it does, and how it decides

- Searches `from:me subject:Buffy is:unread` over IMAP, then checks the thread
  itself. Handled mail is marked read, so it drops out of the next search. Gmail
  matches "Buffy" anywhere in a subject, so a mail is only answered when the
  subject *starts* with `Buffy`.
- Scans the INBOX for unread mail only: a `Buffy…` mail you open before the next
  run is not answered, and one sitting in Trash, Spam or an archive is not seen at
  all. Leave it unread in the INBOX and the reply arrives within about five minutes.
- Never answers a message twice: it looks for any reply to that message, and a
  reply you wrote by hand counts too. The `X-Buffy-Bot` header is the main signal,
  with the `— Buffy` sign-off as the fallback for when the header is stripped.
- If the model API is down or rate-limited, the mail stays unread and the next run
  tries again: nothing is sent and nothing is marked read. A rejected key (401 or
  403) is not worth retrying, so that one sends a short note instead.
- Sends the last eight messages of the thread (quoted history removed) and answers
  the newest one, plain text. The prompt asks for at most 250 words, and a longer
  answer is cut at a sentence break inside that budget, sign-off kept. Threaded with
  `In-Reply-To` and `References`.
- Stops after 6 answers in one thread per day, and after 5 answers in one run.
- `state/ignore.txt` holds Message-IDs that must never be answered, one per line.
  It ships empty. While it is empty, any `Buffy…` mail already unread in the INBOX
  when you first set the secrets will be answered, so add those Message-IDs first
  if you want them left alone.

## Options

Set these as repository *variables* (Settings → Secrets and variables → Actions →
Variables). Each one is passed to the job, and an unset one leaves its default in
place:

| Name | Default | Meaning |
| --- | --- | --- |
| `BUFFY_MODEL` | `claude-sonnet-5-5` | any model in `GET /api/v1/paid/models` |
| `BUFFY_API_URL` | Freebuff chat completions | a different OpenAI-compatible endpoint |
| `BUFFY_MAX_PER_THREAD` | `6` | answers per thread per 24 hours |
| `BUFFY_MAX_PER_RUN` | `5` | answers per run |

## Running it locally

```sh
cp .env.example .env          # fill in the three settings, never commit .env
python3 buffy_bot.py --check     # IMAP, SMTP and one model call; sends nothing
python3 buffy_bot.py --dry-run   # prints the reply it would send
python3 buffy_bot.py             # actually replies
python3 buffy_bot.py --selftest  # offline checks, no network, no credentials
python3 buffy_bot.py --demo      # offline walkthrough: fake inbox, nothing sent
```

Python 3.9 or newer, standard library only: nothing to install.

## Privacy

This repository is public, so its Actions logs are public. The bot logs message
ids, thread ids and counts only: never bodies, addresses or model replies, and the
API error text stops at the HTTP status. Secrets live in the repository settings,
never in the code or the logs.

## Layout

```
buffy_bot.py            the bot: search, dedupe, prompt, reply
prompts/buffy.md        the persona, including the i-have-adhd rules
tests/test_bot.py       offline checks, run with --selftest
.github/workflows/      the five-minute schedule and the daily heartbeat
state/ignore.txt        Message-IDs that must never be answered
```
