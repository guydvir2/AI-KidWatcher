# Kids Guard

WhatsApp safety alerts for kids. It runs as one Docker container on docker-host, port 8100 by default (`HOST_PORT`).
Nothing is installed on the phones. Works with Android and iPhone.

Each kid's WhatsApp is linked once by QR, the same way WhatsApp Web works. Live messages are
checked against keyword rules (English + Hebrew), and a risky message sends you a **Telegram alert**
with the kid's name, the chat, the reason and a short snippet.

> **Alerts only.** By default, no messages are stored. Message text stays in RAM, plus the last
> 6 lines per chat for AI context, and is gone on restart. The only thing written to disk is the
> list of chat IDs the kid already knows, which powers "new contact" detection.

## ⚠️ Read first

- **WhatsApp ToS / ban risk.** This uses an unofficial WhatsApp Web library ([Baileys](https://github.com/WhiskeySockets/Baileys)).
  WhatsApp does not allow unofficial clients. Kids Guard is **read-only**: it never sends messages, read
  receipts or presence, which keeps the risk low. The risk is still not zero, and in the worst case
  WhatsApp could ban the kid's number.
- **The kid's phone has to open WhatsApp about every 14 days**, or WhatsApp drops the link. When that
  happens you get a Telegram alert and the page shows a new QR code.
- **The kid can see it** under Linked devices, where it shows as "Kids Guard" on Ubuntu, and can unlink
  it. That fits with the kids knowing about it.
- Only the official `baileys` npm package is used, pinned in `package-lock.json`. Fake "baileys" forks on npm have shipped malware.

## Setup

1. **Telegram bot:** in Telegram, message @BotFather, send `/newbot` and copy the token. Send your new bot
   any message, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `chat.id`.
2. **Portainer:** go to Stacks, then Add stack, then Repository. Use the URL `https://github.com/guydvir2/AI-KidWatcher`,
   reference `refs/heads/main`, compose path `docker-compose.yml`. Turn authentication on (your GitHub token) only if the repo is private.
3. **Environment variables** in the stack:

   | Variable | Example | Notes |
   |---|---|---|
   | `KIDS` | `noa:Noa,ido:Ido` | `id:Name`, comma separated. Add a kid by adding one entry. |
   | `TELEGRAM_BOT_TOKEN` | `123:ABC…` | from BotFather |
   | `TELEGRAM_CHAT_ID` | `12345678` | your chat, or a parents' group |
   | `HOST_PORT` | `8100` | host port for the web page, change it if 8100 is taken |
   | `AUTH_PASS` | `…` | password for the web page (any username) |
   | `GEMINI_ENABLED` | `false` | optional AI second opinion, see below |
   | `LOG_MESSAGES` | `false` | option B, full log, see below |

4. Deploy, open `http://192.168.30.12:8100`, press **Send test alert**, then scan each kid's QR code
   from their phone: WhatsApp, then Settings, then Linked devices, then Link a device.

## How alerts are decided

`rules.yml` has the categories self-harm, grooming, meetup, bullying, drugs and personal info, each
with a severity:

- **high** or **medium**: you get an alert.
- **low**: you get an alert only together with another low hit. For example, a **new contact**
  (a private chat from a number not in the kid's contacts or chats) asking for a password.
- The same chat and category gets at most one alert every 10 minutes (`ALERT_COOLDOWN_MIN`).
- The kid's own messages are checked too, which matters most for self-harm.

To change the rules, put your own copy at `/data/rules.yml` in the volume, then press **Reload rules**.

## Optional: Gemini second opinion (off)

`GEMINI_ENABLED=true` plus `GEMINI_API_KEY` (free tier from Google AI Studio). Only messages that the rules
already flagged are sent to Google, together with up to 5 earlier lines from that chat. Gemini can
dismiss a false alarm on medium or low hits. **High hits always alert.** If Gemini is down, the alert
is sent anyway. Trade-off: fewer false alarms, but those snippets leave your network.

## Optional: full log (option B, off)

`LOG_MESSAGES=true` writes every text message to `/data/kids/<id>/log-YYYY-MM.jsonl`. There is no viewer yet.

## Dev

```
npm ci
npm test
KIDS="noa:Noa" DATA_DIR=./.data npm start
```
