# doctorfix-notify

Telegram notifications for the Doctor Fix Pro build index: someone subscribes to
one device codename and gets a message when a new build for it appears at
<https://elfaresgsm.github.io/doctorfixpro/>.

This is a separate bot from the repair assistant `@DOCTORFIXPRO_AI_BOT`. Nothing
here imports, deploys or calls that project.

## Why this shape

| Need | Choice | Why |
| --- | --- | --- |
| Storage | `subs.json` in this repository | Free, versioned, no database, no card. Writes go through the GitHub API with the job's own token. |
| Scheduling | GitHub Actions cron | Free on a public repository, unlimited minutes, no trial. The site itself already publishes this way. |
| Webhook | none: the bot long-polls `getUpdates` for four minutes every five | Telegram needs a public HTTPS endpoint for a webhook, and a host is the one thing that is not free forever. Polling needs nothing. |
| Delivery | Telegram Bot API `sendMessage` | Free, and the message lands where the audience already is. |
| Source of truth | the published index `data/build-data.b64` | The site already computes it daily. No second crawler, no duplicated rules. |

Cost: zero. Nothing here expires, needs a card, or has a trial.


## Where it runs now

The webhook lives on Vercel, in its own project `doctorfix-notify` (Hobby plan,
free, no card), at https://doctorfix-notify.vercel.app. It is a separate project
from `doctorfix-bot` and shares nothing with it.

- `api/index.py` is the whole service: the Telegram webhook answers `/start`,
  `/stop`, `/list` and `/lang` in about a second, and the same function runs the
  daily check when the Vercel cron calls `?job=check` at 03:45 UTC.
- Subscriptions are still written to this repository, so both paths share one
  store and either can run without double-sending.
- This repository keeps the GitHub Actions versions as the fallback: the daily
  check still runs at 06:45 UTC as a catch-up, and the poller is manual only
  because a webhook and `getUpdates` cannot both be active on one bot.

Environment on the Vercel project: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`,
`GITHUB_TOKEN` (fine-grained, this repository only, contents and workflows write),
`SUBS_REPO`.

## How it works

- `notify.py poll` runs every five minutes. It reads commands from the bot,
  updates `subs.json`, and replies in the subscriber's language.
- `notify.py check` runs after each daily publish (03:45 and 06:45 UTC, after
  the site's 03:17 and 06:17 UTC builds). It reads the index, compares each
  subscribed codename's build signature with `builds.json`, and messages every
  subscriber of a codename that gained a build.
- The first run for a codename records a baseline and sends nothing, so a new
  subscriber is never greeted with the whole backlog.
- A chat that blocked the bot is recorded in `builds.json` and skipped.

## Commands

| Command | Effect |
| --- | --- |
| `/start <codename>` | subscribe, e.g. `/start a15` |
| `/stop <codename>` | unsubscribe from one device |
| `/stop` | unsubscribe from everything |
| `/list` | show subscriptions |
| `/lang ar\|en\|ru` | choose the reply language (default Arabic) |

Deep link from the site: `https://t.me/<bot_username>?start=<codename>`.

## Files

| File | Writer | Content |
| --- | --- | --- |
| `subs.json` | poll job | `{"subs": {"<chat_id>": {"lang": "ar", "codes": ["a15"]}}}` |
| `state.json` | poll job | the Telegram update offset |
| `builds.json` | notify job | last build signature per codename, blocked chats, last run time |

Each job writes only its own files, so the two workflows never conflict.

## Running it by hand

```bash
export TELEGRAM_BOT_TOKEN=...
python3 notify.py whoami            # confirm the token and the bot username
python3 notify.py render a15        # print the message for one codename
python3 notify.py check --dry-run   # what would be sent right now
python3 notify.py check             # send for real
python3 notify.py poll --seconds 60 # answer commands for a minute
python3 tests/test_flow.py          # offline end to end test, no token needed
```

`INDEX_FILE=/path/to/index.json` swaps the published index for a local file,
which is how the tests run offline.

## Limits worth knowing

- A subscribe reply can take up to about five minutes if a command lands in the
  gap between two poll runs. Scheduled workflows can also start late under load.
- GitHub disables scheduled workflows in a repository with no activity for 60
  days. The daily `builds.json` commit keeps this one active.
- `subs.json` is public because the repository is public. It holds chat ids,
  codenames and a language, no names. A chat id on its own cannot be messaged by
  anyone else's bot.
