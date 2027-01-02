# doctorfix-notify

Telegram notifications for the Doctor Fix Pro build index: someone subscribes to
one device codename and gets a message when a new build for it appears at
<https://elfaresgsm.github.io/doctorfixpro/>.

This is a separate bot from the repair assistant `@DOCTORFIXPRO_AI_BOT`. Nothing
here imports, deploys or calls that project.

## What runs

| Piece | Where | Why |
| --- | --- | --- |
| `api/index.py` | Vercel, project `doctorfix-notify` | Telegram webhook (`/start`, `/stop`, `/list`, `/lang`), the daily check at `?job=check`, and the exam endpoints behind `/api/exam/start` and `/api/exam/submit`. |
| `api/certificate.py` | same deployment | Verification only: `GET /api/certificate?number=DFP-...`. Its POST answers 405; nothing can be minted there. |
| Scheduling | Vercel cron, `45 3 * * *` UTC | The site publishes at 03:17 and retries at 06:17. `.github/workflows/notify.yml` is the catch-up path. |
| Data | private repository `elfaresgsm/doctorfix-notify-data` | Subscriptions, build state, exam tokens, the answer key and the certificate registry. Reached with `STORE_TOKEN`. |
| Delivery | Telegram Bot API `sendMessage` | Free, and it lands where the audience already is. |
| Source of truth | the published index `data/build-data.b64` | The site already computes it daily. No second crawler. |

Cost: zero. Nothing here expires, needs a card, or has a trial.

**This repository is code only.** No subscription, no certificate and no exam
material is stored here, and no file in it should ever carry one.

## Environment on the Vercel project

- `TELEGRAM_BOT_TOKEN` - the notification bot's token.
- `TELEGRAM_WEBHOOK_SECRET` - the `secret_token` given to `setWebhook`.
- `CRON_SECRET` - 32+ random characters. The check endpoint accepts
  `Authorization: Bearer <CRON_SECRET>` and nothing else; there is no header
  shortcut, and the function refuses every cron call if the secret is shorter
  than 24 characters.
- `STORE_TOKEN` - fine-grained GitHub token, contents read/write on
  `elfaresgsm/doctorfix-notify-data` only. Expires 2027-04-02; rotate before then.
- `STORE_REPO` - `elfaresgsm/doctorfix-notify-data`.

## The subscribe link on a device page

The button on a device page opens `https://t.me/DoctorFixProNotifyBot?start=<payload>`.

- `l_<lang>__<codename>`, for example `l_en__odin_m2`, carries the language of
  the page it was tapped on. The bot answers in that language and stores it as
  the chat's language. Telegram allows letters, digits, underscore and hyphen in
  a start payload, and codenames carry underscores, so `l_xx__` is the separator.
- A bare `<codename>` still works and keeps whatever language the chat already
  has, Arabic for a new chat. Old links and old posts use this form.
- A page language the bot does not speak (es, pt, id today) is answered in
  English, the wider second language, rather than Arabic.

## How a certificate is issued

1. The quiz page calls `POST /api/exam/start {"course": "..."}` and gets a
   one-time token (32 characters, 30 minute life), the question count and the
   pass mark. Unknown course: 400. More than 10 starts an hour or 60 a day from
   one address: 429.
2. The student answers. The page calls
   `POST /api/exam/submit {"token","course","name","answers":[20 integers 0-2]}`.
3. The server scores the answers against the key in the private repository. It
   never reads a score from the client. The token is marked used before any
   record is written, so a token can never score twice.
4. On a pass it writes one record to the private registry and returns the number
   and issue date. On a fail it returns the score and stores nothing.
5. `GET /api/certificate?number=DFP-...` answers the verification page. A number
   carries a check character (`DFP-2027-1A2B3C4D-K`), so a number that does not
   check out is answered exactly like one that does not exist, and lookups are
   limited per address.

## Student progress

`api/progress.py` keeps a student's finished lessons without an account:

- `POST /api/progress {"new": true}` issues a code, `DFP-XXXXXXX`: six base32
  characters (30 bits) plus a check character. Four-character codes are still
  accepted so nothing already printed breaks, but they are never issued - four
  characters plus a check is only 32,768 codes, which one address could walk.
- `POST /api/progress {"code", "mask"}` stores that student's 20-bit tick mask.
- `GET /api/progress?code=DFP-XXXXXXX` returns `{"mask": n}`.

It stores nothing but the mask and the time it changed: no name, no email, no
address, no IP. A typo fails the check character and is refused, on read and on
write. The record lives in `progress.json` in the private data repository and
the first write creates it.

## Applying the answer key

The key lives at `exam_key.json` in the private repository:

```json
{"version": 1, "courses": {"phone-repair-from-zero": {"title": "Phone repair from zero",
 "pass": 16, "total": 20, "key": [0,1,2, ...20 integers...]}}}
```

While that file is empty, every start for a real course answers 400 and no
certificate can be issued. That is the intended failure direction.
