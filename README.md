# Kids Guard

WhatsApp safety alerts for kids. It runs as one Docker container on docker-host, by default on
port 8100 (`HOST_PORT`). Alerts and nightly scan summaries show **on the web page**. **Telegram** is an optional copy.
Only alerts are stored (the flagged message snippet), for `EVENTS_KEEP_DAYS` (default 30), and the page has a Clear button.
Normal messages are never stored.

There are two sources. Use either one or both:

| Source | Phones | Delay | Needs |
|---|---|---|---|
| **iPhone backup** (main) | iPhone | nightly, so up to a day | one USB pairing per phone, the phone on home Wi-Fi at night |
| **WhatsApp link** (optional) | any | live | a WhatsApp account that can link devices. **Parent-managed accounts can't.** |

## iPhone source: how it works

1. **Once:** plug the iPhone into docker-host by USB, then tap **Trust** and enter the passcode. The container
   turns on Wi-Fi sync and **encrypted backups** with your `IOS_BACKUP_PASSWORD`.
2. **Every night** (`IOS_SCAN_TIME`, default 02:30) it backs up the phone over Wi-Fi. Only WhatsApp's chat
   database is kept, and the phone's other data is streamed and dropped. Then it decrypts the database,
   reads the messages that are new since the last scan, checks them against the rules and sends alerts.
3. **It deletes the backup.** All it keeps between runs is the last message number and the list of known chats.

Nothing is installed on the phone. The pairing lasts until the phone is reset or "Reset Location &
Privacy" is used. If a scan fails, it retries every 30 minutes, up to 4 times, and then sends you an alert.

**First scan:** this covers the last 24 hours only (`FIRST_SCAN_HOURS`), and you also get a summary message.
That makes a good first test on your own phone.

### iPhone setup

1. **Proxmox USB passthrough (once):** go to the docker-host VM, then Hardware, then Add, then USB Device.
   Choose "Use USB Vendor/Device ID" and pick the Apple iPhone. Plug the phone in first so it shows up in the list.
2. **Give the phone a fixed IP** with a DHCP reservation on your router. On the iPhone's Wi-Fi settings,
   set **Private Wi-Fi Address** to *Fixed* or *Off* for the home network.
3. **Stack variables:** `IPHONES=guy:Guy:192.168.30.50` (`id:Name:IP`, comma separated) and
   `IOS_BACKUP_PASSWORD=<pick one, keep it safe>`.
   If the phone **already** has encrypted backups from Finder or iTunes, use *that* password.
4. Redeploy, open the page, plug the phone in, unlock it, press **Pair (USB)**, then tap **Trust** and
   enter the passcode. You may be asked for the passcode a second time, for backup encryption.
5. Unplug the phone and press **Scan now**. The first scan takes a while, roughly one minute per GB on the phone.

**Tips:** the backup works best when the phone is charging and on Wi-Fi, which is why it runs at night.
iOS can show "Backing up" in Settings while it runs.

## WhatsApp link source (optional)

This links a WhatsApp account as a "linked device", the same way WhatsApp Web works, and gives live
alerts. Set `KIDS=noa:Noa`, open the page and scan the QR code. **Not possible on parent-managed accounts.**

⚠️ It uses the unofficial [Baileys](https://github.com/WhiskeySockets/Baileys) library, which carries a WhatsApp
ToS / ban risk. It is read-only to keep that risk low. The phone has to open WhatsApp about every 14 days.
The iPhone source has **no** ban risk, because it only reads the phone's own backup.

## Setup common to both

1. **Telegram bot (optional):** in Telegram, message @BotFather, send `/newbot` and copy the token. Send your bot any
   message, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `chat.id`.
2. **Portainer:** go to Stacks, then Add stack, then Repository. Use `https://github.com/guydvir2/AI-KidWatcher`,
   reference `refs/heads/main`, compose path `docker-compose.yml`.
3. **Variables:** `AUTH_PASS` (the page password), `HOST_PORT` if 8100 is taken, and optionally
   `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`.
4. Open `http://192.168.30.12:8100` and press **Send test alert**.

## How alerts are decided

`rules.yml` has the categories self-harm, grooming, meetup, bullying, drugs and personal info, each
with a severity:

- **high** or **medium**: you get an alert.
- **low**: you get an alert only together with another low hit. For example, a **new contact**
  (a private chat from a number not in the kid's contacts or chats) asking for a password.
- The same chat and category gets at most one alert every 10 minutes (`ALERT_COOLDOWN_MIN`).
- The kid's own messages are checked too, which matters most for self-harm.

**Rules tab on the page:** every built-in word is listed, so parents can see exactly what is checked. Parents can
add their own words to any category, or add their own category with a severity. Their additions are kept in
`/data/rules-custom.json` and work from the next message. Built-in words can't be removed from the page.
To replace the built-in list completely, put your own copy at `/data/rules.yml` and press **Reload rules file**.

## Optional: Gemini second opinion (off)

`GEMINI_ENABLED=true` plus `GEMINI_API_KEY` (free tier from Google AI Studio). Only messages that the rules
already flagged are sent to Google, together with up to 5 earlier lines from that chat. Gemini can
dismiss a false alarm on medium or low hits. **High hits always alert.** If Gemini is down, the alert
is sent anyway. Trade-off: fewer false alarms, but those snippets leave your network.

## Optional: full log (option B, off)

`LOG_MESSAGES=true` writes every text message to `log-YYYY-MM.jsonl` in that person's data folder. There is no viewer yet.

## Dev

```
npm ci
pip install -r ios/requirements.txt   # for the iPhone tests
npm test
KIDS="noa:Noa" DATA_DIR=./.data npm start
```
