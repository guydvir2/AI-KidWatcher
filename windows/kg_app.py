"""Kids Guard for Windows: the all-in-one app.

Runs quietly on the parent's PC and serves its page at http://127.0.0.1:8765 :
  Phones  - add a kid's iPhone (one USB pairing), rename, remove, scan now
  Alerts  - flagged messages (groups + private, sent + received) and nightly scan summaries
  Rules   - built-in word lists (bullying, threats, grooming...) plus the parent's own words
  Settings- engine (word rules / rules + AI check / AI reads everything), AI provider and key,
            nightly scan time, optional Telegram copy, start with Windows

No Apple software. Nothing is sent to WhatsApp. Backups hold WhatsApp files only and are deleted
after reading. Only alerts and counts are kept.

  KidsGuard.exe               start (opens the page; a second start just opens the page)
  KidsGuard.exe --background  start without opening the page (used by "start with Windows")
  KidsGuard.exe --selftest    offline self test (used by the build)
"""
import os

os.environ.setdefault("KG_APP_NAME", "KidsGuard")

import asyncio  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import secrets  # noqa: E402
import shutil  # noqa: E402
import sys  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import traceback  # noqa: E402
import urllib.parse  # noqa: E402
import urllib.request  # noqa: E402
import webbrowser  # noqa: E402
from collections import Counter, defaultdict  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402
from pathlib import Path  # noqa: E402

import kg_probe as P  # noqa: E402  (USB driver, our usbmuxd helper, logging)
import kg_ios  # noqa: E402
import kg_rules  # noqa: E402
import kg_ai  # noqa: E402
from kg_store import Store  # noqa: E402


def _https_setup():
    """Some Windows PCs miss root certificates (they are fetched on demand), so HTTPS from the exe failed with
    CERTIFICATE_VERIFY_FAILED. Trust Mozilla's list (certifi, bundled) plus the Windows store."""
    import ssl
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ctx = ssl.create_default_context()
    try:
        ctx.load_default_certs()
    except Exception:
        pass
    ssl._create_default_https_context = lambda *a, **k: ctx


_https_setup()

VERSION = "0.10.0"
CHANGES = [
    ("0.10.0", "Stop button for a scan. Several phones now scan at the same time, so each iPhone asks for its "
               "passcode right away (the 2nd one no longer waits behind the 1st). A scan gives up when nobody "
               "types the passcode in time, or when the backup stops moving."),
    ("0.9.5", "Fix: adding some iPhones failed at once ('usbmuxd closed the connection'): their USB serial "
              "has hidden padding characters. They are removed now."),
    ("0.9.4", "More detail in the USB log when adding a phone fails."),
    ("0.9.3", "Details boxes no longer fold or jump while a job runs, and have a Copy button. "
              "Adding a phone waits longer (5 tries, up to 60 s for the iPhone to come back)."),
    ("0.9.2", "Adding a phone: if the iPhone reconnects its USB right after Trust, the app connects again "
              "(up to 3 tries) instead of failing. The USB log is kept and shown when adding fails."),
    ("0.9.1", "Fix: no more 'Failed to remove temporary directory' warning after an update. Old temp folders are cleaned."),
    ("0.9.0", "Simpler look: alerts are clear cards (who, where, why). Each alert shows how it was found: "
              "🔤 word rule or 🤖 AI. Settings has a Simple / Advanced switch; Simple is for parents."),
    ("0.8.0", "Settings: 'What counts as bad' list, 17 topics, each Off / Notice / Alert / Urgent, used by the word rules "
              "and the AI. New topics: scams, weapons, gambling, hate, eating disorders, dangerous challenges, late-night chat."),
    ("0.7.2", "Curses are now low (alert only together with another hit). AI retries when the service is busy (503)."),
    ("0.7.1", "New built-in categories: pornography, curses, asking for photos/video, flattery/seduction; grooming extended."),
    ("0.7.0", "Tray icon next to the clock: open, scan all now, quit. A red dot shows open alerts. Stop the app now really stops it. Clear warnings: unlock the iPhone and type its passcode for every scan; night-time check-in warning."),
    ("0.6.1", "Fix: update check, Telegram and AI failed with 'certificate verify failed' on some PCs."),
    ("0.6.0", "New dashboard (overview numbers, charts per kid, alert table). Daily check-in: the app beeps you "
              "(PC + Telegram) to type the iPhone passcode, waits up to 30 min, reminds once, logs skipped."),
    ("0.5.0", "Hebrew/English, one scan bar with time left, scan history per kid, edit name + password, "
              "dismiss alerts (kept in the log), update from GitHub, no firewall question."),
    ("0.4.0", "First all-in-one app: phones, alerts, rules, AI engine, nightly scan."),
]
REPO = "guydvir2/AI-KidWatcher"
CHANNEL = "app-latest"
PORT = int(os.environ.get("KG_PORT", "8765"))
APP = P.APP
P.REPORT = APP / "kidsguard.log"
WEB = P.RES / "web" if (P.RES / "web").exists() else Path(__file__).resolve().parent / "web"
STORE = Store(APP, P.rules_path())
PROBE_DIR = APP.parent / "KidsGuardProbe"


# ------------------------------------------------------------------ jobs (one at a time)

class Jobs:
    """Background jobs with a live log for the page. Scans of different phones run side by side
    (each phone is reached on its own over Wi-Fi), so every kid's iPhone asks for its passcode at
    the same time. Adding a phone, the USB driver and updates run alone."""

    MAX_SCANS = 4

    def __init__(self):
        self.q, self.running, self.cv = [], [], threading.Condition()
        self.last = None
        self.local = threading.local()
        threading.Thread(target=self._dispatch, daemon=True, name="jobs").start()

    @staticmethod
    def _is_scan(j):
        return j["title"].startswith("Scan ")

    def add(self, title, fn, phone=None):
        with self.cv:
            if any(j["title"] == title for j in self.q + self.running):
                return False
            self.q.append({"title": title, "fn": fn, "phone": phone, "log": [], "state": "waiting",
                           "queued": time.time()})
            self.cv.notify_all()
        return True

    def busy(self, phone=None):
        with self.cv:
            return any(phone is None or j["phone"] == phone for j in self.running + self.q)

    def cancel(self, phone):
        """Stop the job of this phone: drop it from the queue, or cancel it while it runs."""
        with self.cv:
            for j in self.q:
                if j["phone"] == phone:
                    self.q.remove(j)
                    j.update(state="cancelled", ended=time.time())
                    j["log"].append("Stopped before it started.")
                    self.last = j
                    self.cv.notify_all()
                    return True
            for j in self.running:
                if j["phone"] == phone and j.get("loop") and j.get("task"):
                    j["cancel"] = True
                    j["loop"].call_soon_threadsafe(j["task"].cancel)
                    return True
        return False

    def post(self, msg):  # kg_probe.say() lands here while a job runs
        j = getattr(self.local, "job", None)
        if j is None:
            with self.cv:
                j = self.running[-1] if self.running else None
        if j is not None:
            j["log"].append(msg)

    def ask_password(self, prompt):
        raise RuntimeError("password needed")  # the page always sends it up front

    def _can_start(self, j):
        if not self._is_scan(j):
            return not self.running
        return (len(self.running) < self.MAX_SCANS and all(self._is_scan(r) for r in self.running)
                and not any(r["phone"] == j["phone"] for r in self.running))

    def _dispatch(self):
        while True:
            with self.cv:
                job = None
                while job is None:
                    for j in self.q:
                        if self._can_start(j):
                            job = j
                            break
                        if not self._is_scan(j):
                            break  # keep the order: a waiting non-scan job blocks newer ones
                    if job is None:
                        self.cv.wait(1)
                self.q.remove(job)
                job.update(state="running", started=time.time())
                self.running.append(job)
            threading.Thread(target=self._run, args=(job,), daemon=True, name=job["title"]).start()

    def _run(self, job):
        self.local.job = job

        async def main():
            job["loop"], job["task"] = asyncio.get_running_loop(), asyncio.current_task()
            await job["fn"]()
        try:
            asyncio.run(main())
            job["state"] = "done"
        except BaseException as e:
            if job.get("cancel"):
                job["state"] = "cancelled"
                P.say("Stopped by you.")
            else:
                job["state"] = "failed"
                job["error"] = str(e) or type(e).__name__
                P.say(f"FAILED: {type(e).__name__}: {e}")
                if P._logf:
                    P._logf.write(traceback.format_exc())
        job["ended"] = time.time()
        job.pop("loop", None), job.pop("task", None)
        with self.cv:
            self.running.remove(job)
            self.last = job
            self.cv.notify_all()

    @property
    def current(self):
        with self.cv:
            return self.running[0] if self.running else None

    def view(self):
        def v(j):
            return j and {k: j.get(k) for k in ("title", "phone", "state", "error", "started", "ended")} | \
                {"log": j["log"][-60:]}
        with self.cv:
            running = [v(j) for j in self.running]
            other = next((j for j in self.running if not self._is_scan(j)), None)
            return {"current": v(other) or (running[0] if running else None), "running": running,
                    "last": v(self.last), "waiting": [j["title"] for j in self.q],
                    "queued_phones": [j["phone"] for j in self.q if j["phone"]]}


JOBS = Jobs()
P.GUI = JOBS


# ------------------------------------------------------------------ alerts out

def telegram(text, settings=None):
    s = settings or STORE.settings(reveal=True)
    if not (s["telegram_token"] and s["telegram_chat"]):
        return False
    body = urllib.parse.urlencode({"chat_id": s["telegram_chat"], "text": text[:4000]}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{s['telegram_token']}/sendMessage", body, timeout=15)
        return True
    except Exception as e:
        P.say(f"Telegram failed: {e}")
        return False


def notify(event, tg_text=None):
    e = STORE.add_event(event)
    if tg_text:
        telegram(tg_text)
    return e


# ------------------------------------------------------------------ the check (rules / AI)

SEV_ICON = {"high": "🔴", "medium": "🟠", "low": "🟡"}
REASON = {
    "en": {"not_found": "the iPhone was not on the home Wi-Fi", "locked": "nobody typed the passcode on the iPhone",
           "bad_password": "the backup password is wrong"},
    "he": {"not_found": "האייפון לא היה מחובר ל-Wi-Fi של הבית", "locked": "אף אחד לא הקליד את קוד הנעילה באייפון",
           "bad_password": "סיסמת הגיבוי שגויה"},
}
TG = {  # Telegram texts, in the parent's language
    "en": {"kid_wrote": "{kid} wrote", "wrote": "{who} wrote", "someone": "Someone", "group": "group",
           "private": "private", "test": "✅ Kids Guard test: alerts will arrive here.",
           "failed": "⚠️ Kids Guard: could not scan {kid}'s iPhone: {why}",
           "checkin": "Time to sync {kid}'s iPhone: unlock it and type its passcode when it asks.",
           "checkin_again": "Reminder: {kid}'s iPhone is still waiting for its passcode.",
           "skipped": "⚠️ {kid}'s check-in was skipped tonight (no passcode / phone not home)."},
    "he": {"kid_wrote": "{kid} כתב/ה", "wrote": "{who} כתב/ה", "someone": "מישהו", "group": "קבוצה",
           "private": "פרטי", "test": "✅ בדיקת Kids Guard: ההתראות יגיעו לכאן.",
           "failed": "⚠️ Kids Guard: לא הצלחתי לסרוק את האייפון של {kid}: {why}",
           "checkin": "זמן לסנכרן את האייפון של {kid}: פתחו אותו והקלידו את הקוד כשהוא מבקש.",
           "checkin_again": "תזכורת: האייפון של {kid} עדיין מחכה לקוד.",
           "skipped": "⚠️ הבדיקה של {kid} דולגה הלילה (לא הוקלד קוד / הטלפון לא בבית)."},
}
RANK = kg_rules.RANK


SRC_ICON = {"rule": "🔤", "ai": "🤖", "both": "🔤🤖"}


def process(phone, db, now=None):
    """Check new messages of one phone. Returns the summary dict. Saves alerts as events."""
    s = STORE.settings(reveal=True)
    now = now or time.time()
    first = not phone.get("last_pk")
    since_ts = now - s["first_scan_days"] * 86400 if first else None
    msgs, chats, max_pk = kg_ios.read_messages(db, phone.get("last_pk") or 0, since_ts)
    # context: earlier lines in the same chat
    oldest = min((m["ts"] for m in msgs), default=now)
    ctx_all, _, _ = kg_ios.read_messages(db, 0, oldest - 2 * 86400)
    by_chat = defaultdict(list)
    for m in ctx_all:
        by_chat[m["chatId"]].append(m)

    def context(m, n=5):
        lst = by_chat[m["chatId"]]
        i = next((k for k, x in enumerate(lst) if x["pk"] == m["pk"]), len(lst))
        return lst[max(0, i - n):i]

    known = set(phone.get("known_chats") or [])
    rules = STORE.compiled_rules()
    late = STORE.level("late_night")
    rule_res = {}
    for i, m in enumerate(msgs):
        new_contact = (not first) and (not m["isGroup"]) and (not m["fromMe"]) and m["chatId"] not in known
        rule_res[i] = kg_rules.evaluate(rules, m["text"], new_contact)
        if late != "off" and time.localtime(m["ts"]).tm_hour < 5:
            rule_res[i] = kg_rules.combine(rule_res[i]["hits"] + [
                {"id": "late_night", "label": "Late-night chat", "label_he": "צ'אט בלילה", "severity": late, "kw": None}])

    engine, ai, ai_error = s["engine"], {}, None
    if engine != "rules" and msgs:
        if engine == "rules+ai":
            items = [{"i": i, "msg": m, "context": context(m), "hits": rule_res[i]["hits"]}
                     for i, m in enumerate(msgs) if rule_res[i]["alert"]]
        else:
            items = [{"i": i, "msg": m, "context": context(m, 3), "hits": rule_res[i]["hits"]}
                     for i, m in enumerate(msgs)]
        if items:
            try:
                ai = kg_ai.review(s["ai_provider"], s["ai_key"], s["ai_model"], items, topics=STORE.topics())
            except Exception as e:
                ai_error = f"{type(e).__name__}: {e}"
                P.say(f"AI check failed, using word rules only: {ai_error}")

    alerts, dismissed = [], 0
    for i, m in enumerate(msgs):
        r, a = rule_res[i], ai.get(i)
        cats = [{"label": h["label"], "label_he": h.get("label_he") or h["label"], "kw": h["kw"]} for h in r["hits"]]
        sev = r["severity"] if r["alert"] else None
        if engine == "rules+ai" and r["alert"] and a and not a["risky"] and r["severity"] != "high":
            dismissed += 1  # AI says false alarm (high always goes through)
            continue
        if engine == "ai" and a and a["risky"]:
            if not sev or RANK[a["severity"]] > RANK[sev]:
                sev = a["severity"]
            if not r["alert"]:
                cats = [{"label": a["category"], "label_he": a["category"], "kw": None}]
        if not sev:
            continue
        ai_yes = bool(a and a["risky"])
        source = ("both" if r["alert"] and ai_yes else "ai" if ai_yes else "rule")
        alerts.append((m, sev, cats, a, source))

    kid = phone.get("kid") or phone.get("name") or "Kid"
    t = TG[s.get("lang", "en")]
    lk = "label_he" if s.get("lang") == "he" else "label"
    for m, sev, cats, a, source in alerts:
        who = t["kid_wrote"].format(kid=kid) if m["fromMe"] else t["wrote"].format(who=m["sender"] or t["someone"])
        where = f"{m['chatName']} ({t['group'] if m['isGroup'] else t['private']})"
        title = f"{kid}: {', '.join(c['label'] for c in cats)}"
        notify({"kind": "alert", "phone": phone["id"], "kid": kid, "severity": sev, "title": title,
                "chat": m["chatName"], "isGroup": m["isGroup"], "fromMe": m["fromMe"], "who": m["sender"],
                "text": m["text"][:600], "categories": cats, "ai": a["reason"] if a else None, "source": source,
                "sentAt": m["ts"] * 1000},
               f"{SEV_ICON.get(sev, '')} Kids Guard: {kid}: {', '.join(c[lk] for c in cats)} {SRC_ICON[source]}\n{where}\n{who}: {m['text'][:400]}"
               + (f"\nAI: {a['reason']}" if a and a.get("reason") else ""))

    c = Counter((m["isGroup"], m["fromMe"]) for m in msgs)
    sev_c = Counter(x[1] for x in alerts)
    summary = {"messages": len(msgs), "alerts": len(alerts), "high": sev_c["high"], "medium": sev_c["medium"],
               "low": sev_c["low"], "dismissed": dismissed, "ai_error": ai_error,
               "chats": len({m["chatId"] for m in msgs}), "private_in": c[(False, False)],
               "private_out": c[(False, True)], "group_in": c[(True, False)], "group_out": c[(True, True)]}
    text = (f"{len(msgs)} new messages in {summary['chats']} chats "
            f"(private {summary['private_in']} in / {summary['private_out']} out, "
            f"groups {summary['group_in']} in / {summary['group_out']} out). "
            f"{len(alerts)} alerts." + (f" AI dismissed {dismissed} false alarms." if dismissed else "")
            + (f" AI failed: {ai_error}" if ai_error else ""))
    notify({"kind": "summary", "phone": phone["id"], "kid": kid, "title": f"{kid}: scan done", "text": text,
            "summary": summary})
    known.update(m["chatId"] for m in ctx_all if not m["isGroup"])
    known.update(chats)
    STORE.update_phone(phone["id"], last_pk=max_pk, known_chats=sorted(known)[-5000:])
    return summary


# ------------------------------------------------------------------ device steps

def _new_password():
    return "KG-" + secrets.token_urlsafe(12)


def _usb():
    """Open our usbmuxd; install the USB driver first if it is not there yet (one admin prompt)."""
    try:
        return P.UsbMux().__enter__()
    except Exception as e:
        P.say(f"USB not ready ({e}). Installing the USB driver (one time).")
    P.run_driver("install", admin=True)
    time.sleep(3)
    return P.UsbMux().__enter__()


def _usb_dropped(e):
    txt = f"{type(e).__name__} {e}".lower()
    return any(k in txt for k in ("closed the connection", "connectionterminated", "connection reset",
                                  "connectionabort", "broken pipe", "no device", "notpaired", "muxexception"))


async def _usb_again(tries=12):
    """The iPhone is coming back on USB: wait for it (the driver is already there)."""
    for i in range(tries):
        await asyncio.sleep(5)
        try:
            return P.UsbMux().__enter__()
        except Exception as e:
            if i == tries - 1:
                raise RuntimeError(f"The iPhone did not come back on USB: {e}") from e


def _mux_log_tail(n=40):
    try:
        return "\n".join((P.APP / "mux.log").read_text(errors="replace").splitlines()[-n:])
    except OSError:
        return "(no USB log)"


async def pair_phone(kid, password=None):
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service
    P.PAIR_DIR.mkdir(parents=True, exist_ok=True)
    P.say(f"Adding {kid}'s iPhone. Keep it plugged in and unlocked.")
    mux = _usb()
    try:
        P.say("Tap 'Trust' on the iPhone and enter its passcode (2 minutes).")
        for attempt in range(5):
            try:
                lockdown = await create_using_usbmux(serial=mux.serial, autopair=True, pair_timeout=120,
                                                     pairing_records_cache_folder=P.PAIR_DIR, usbmux_address=mux.addr)
                break
            except Exception as e:
                # Some iPhones reconnect their USB right after Trust; the link drops, so open it again.
                if attempt == 4 or not _usb_dropped(e):
                    P.say("USB log (end):\n" + _mux_log_tail())
                    raise
                P.say(f"Try {attempt + 2} of 5: the iPhone reconnected its USB ({type(e).__name__}). "
                      "Take your time: unlock it, tap Trust and type the passcode if it asks.")
                P.say("USB log (end):\n" + _mux_log_tail(12))
                mux.__exit__()
                mux = await _usb_again()
        async with lockdown:
            await lockdown.set_enable_wifi_connections(True)
            info = {"udid": lockdown.udid, "name": lockdown.all_values.get("DeviceName"),
                    "ios": lockdown.product_version}
            P.say(f"Paired: {info['name']} (iOS {info['ios']}). Wi-Fi sync on.")
            async with Mobilebackup2Service(lockdown) as bk:
                if await bk.get_will_encrypt():
                    if not password:
                        raise RuntimeError("This iPhone already has a backup password. Type it in the form and try again.")
                    P.say("Checking the existing backup password…")
                    await _with_unlock(lambda tmp: bk.change_password(backup_directory=tmp, old=password, new=password))
                    P.say("Backup password OK.")
                else:
                    password = password or _new_password()
                    P.say("Turning on encrypted backups (the app keeps the password for you).")
                    await _with_unlock(lambda tmp: bk.change_password(backup_directory=tmp, new=password))
                    P.say("Encrypted backups: ON")
    finally:
        mux.__exit__()
    pid = STORE.save_phone(dict(info, kid=kid, password=password, paired_at=int(time.time()), state="paired"))
    notify({"kind": "info", "phone": pid, "kid": kid, "title": f"{kid}'s iPhone added",
            "text": f"{info['name']}, iOS {info['ios']}. Unplug it: from now on it is checked over Wi-Fi."})
    P.say("Done. Unplug the iPhone. The first scan can run now (Scan now) or tonight.")


async def _with_unlock(call):
    for attempt in range(24):  # ~2 minutes
        try:
            with tempfile.TemporaryDirectory() as tmp:
                return await call(tmp)
        except Exception as e:
            if "208" not in str(e) and "locked" not in str(e).lower():
                if "password" in str(e).lower() or "205" in str(e):
                    raise RuntimeError("Wrong backup password for this iPhone.")
                raise
            if attempt == 0:
                P.say("The iPhone is locked: unlock it and keep the screen on. Waiting…")
            await asyncio.sleep(5)
    raise RuntimeError("The iPhone stayed locked. Unlock it and try again.")


def _progress(pid, stage, pct, t0, expected):
    """One bar for the whole scan: find 0-5, backup 5-85, read 85-92, check 92-100."""
    elapsed = time.time() - t0
    eta = max(5, int(expected - elapsed)) if pct < 100 else 0
    if pct > 10:  # better guess once we are going
        eta = max(5, int(elapsed / (pct / 100) - elapsed))
    STORE.update_phone(pid, state="scan", progress={"stage": stage, "pct": int(pct), "eta": eta})


async def _find(phone):
    from pymobiledevice3.lockdown import create_using_mobdev2
    for attempt in range(3):
        try:
            return await create_using_mobdev2(udid=phone["udid"], pair_records=P.PAIR_DIR, timeout=10)
        except Exception as e:
            P.say(f"  try {attempt + 1}: not found yet ({type(e).__name__})")
    raise RuntimeError("not_found")


PASSCODE_WAIT = 180  # a manual scan: how long the iPhone may wait for its passcode
POLL = 5
STALL_SECS = 300      # backup running but no progress at all for this long: give up


async def _backup(pid, phone, work, t0, expected, passcode_wait=PASSCODE_WAIT):
    from pymobiledevice3.services.mobilebackup2 import BackupSelection, Mobilebackup2Service
    lockdown = await _find(phone)
    P.say(f"Found it at {getattr(lockdown, 'hostname', '?')}. The iPhone asks for its passcode: type it there.")
    _progress(pid, "passcode", 5, t0, expected)
    async with lockdown:
        async with Mobilebackup2Service(lockdown) as bk:
            last = [-10]

            def progress(p):
                _progress(pid, "backup", 5 + p * 0.8, t0, expected)
                if p - last[0] >= 10:
                    last[0] = p
                    P.say(f"  backup {p:.0f}%")
            keep = Mobilebackup2Service.selection_filter_callback(BackupSelection.WHATSAPP.rules())
            moved = [time.time(), False]
            inner = progress

            def progress(p):  # noqa: F811
                moved[0], moved[1] = time.time(), moved[1] or p > 0
                inner(p)
            task = asyncio.ensure_future(bk.backup(full=True, backup_directory=work, filter_callback=keep,
                                                   progress_callback=progress))
            started = time.time()
            try:
                while not task.done():
                    await asyncio.wait({task}, timeout=POLL)
                    if task.done():
                        break
                    if not moved[1] and time.time() - started > passcode_wait:
                        task.cancel()
                        P.say("Nobody typed the passcode on the iPhone in time.")
                        raise RuntimeError("locked")
                    if moved[1] and time.time() - moved[0] > STALL_SECS:
                        task.cancel()
                        P.say(f"The backup stopped moving for {STALL_SECS // 60} minutes.")
                        raise RuntimeError("stalled")
                task.result()
            except asyncio.CancelledError:
                task.cancel()
                raise
            except RuntimeError as e:
                if str(e) in ("locked", "stalled"):
                    raise
                if "208" in str(e) or "locked" in str(e).lower() or "passcode" in str(e).lower():
                    raise RuntimeError("locked")
                raise
            except Exception as e:
                if "208" in str(e) or "locked" in str(e).lower() or "passcode" in str(e).lower():
                    raise RuntimeError("locked")
                raise


async def scan_phone(pid, wait=180, checkin=False):
    """Scan one phone. Since iOS 16.1 the phone asks for its passcode before every backup, so we keep
    trying for `wait` seconds while the phone is away or locked. checkin=True: the nightly check-in,
    which beeps the parent first and once more halfway."""
    phone = STORE.phone(pid, reveal=True)
    if not phone:
        raise RuntimeError("phone was removed")
    kid = phone.get("kid") or phone.get("name")
    t0 = time.time()
    expected = (phone.get("last_secs") or 300) + 20
    _progress(pid, "find", 1, t0, expected)
    summ = None
    reminded = False
    if checkin:
        beep_parent(pid, kid, first=True)
    try:
        P.say(f"Scanning {kid}'s iPhone. Looking for it on Wi-Fi…")
        while True:
            work = Path(tempfile.mkdtemp(prefix="bk-", dir=str(APP)))
            try:
                try:
                    await _backup(pid, phone, work, t0, expected,
                                  passcode_wait=max(60, wait - (time.time() - t0)))
                except RuntimeError as e:
                    code = str(e)
                    left = wait - (time.time() - t0)
                    if code not in ("not_found", "locked") or left <= 0:
                        raise
                    STORE.update_phone(pid, state="scan", checkin={"since": int(t0), "code": code},
                                       progress={"stage": "waiting_" + code, "pct": 2, "eta": int(left)})
                    if checkin and not reminded and time.time() - t0 > wait / 2:
                        reminded = True
                        beep_parent(pid, kid, first=False)
                    P.say(f"  {'not on Wi-Fi' if code == 'not_found' else 'locked'}: trying again in 30 s "
                          f"({int(left // 60)} min left)")
                    await asyncio.sleep(30)
                    continue
                STORE.update_phone(pid, checkin=None)
                P.say(f"Backup done in {int(time.time() - t0)} s. Reading WhatsApp…")
                _progress(pid, "read", 85, t0, expected)
                with tempfile.TemporaryDirectory(dir=str(APP)) as tmp:
                    try:
                        db = kg_ios.extract_whatsapp(work / phone["udid"], tmp, password=phone["password"])
                    except Exception as e:
                        if "WhatsApp database not in backup" in str(e):
                            raise
                        raise RuntimeError("bad_password") from e
                    _progress(pid, "check", 92, t0, expected)
                    summ = process(STORE.phone(pid), db)
                break
            finally:
                shutil.rmtree(work, ignore_errors=True)
        secs = int(time.time() - t0)
        P.say(f"Done in {secs} s: {summ['messages']} new messages, {summ['alerts']} alerts.")
        STORE.update_phone(pid, state="paired", progress=None, last_scan=int(time.time()), last_secs=min(secs, 900),
                           last={"ok": True, "code": "ok", "messages": summ["messages"], "alerts": summ["alerts"]},
                           retries=0, retry_at=None, checkin=None)
        STORE.add_history(pid, {"ok": True, "secs": secs, "messages": summ["messages"], "alerts": summ["alerts"],
                                "chats": summ["chats"], "high": summ["high"], "medium": summ["medium"],
                                "low": summ["low"], "checkin": checkin})
    except BaseException as e:
        code = str(e) if str(e) in ("not_found", "locked", "bad_password", "stalled") else "error"
        if isinstance(e, asyncio.CancelledError):
            code = "cancelled"
        if checkin and code in ("not_found", "locked"):
            code = "skipped_" + code
        STORE.update_phone(pid, state="paired", progress=None, last_try=int(time.time()), checkin=None,
                           last={"ok": False, "code": code, "text": str(e)[:200]})
        STORE.add_history(pid, {"ok": False, "secs": int(time.time() - t0), "code": code, "text": str(e)[:200],
                                "checkin": checkin})
        if checkin and code != "cancelled":
            lang = STORE.settings().get("lang", "en")
            notify({"kind": "error", "phone": pid, "kid": kid, "title": f"{kid}: check-in skipped", "code": code,
                    "text": str(e)[:200]}, TG[lang]["skipped"].format(kid=kid))
        raise


def pc_alert(title, text):
    """Sound + a Windows notification on this PC (no extra software)."""
    if os.name != "nt":
        return
    import subprocess
    try:
        import winsound
        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
    except Exception:
        pass
    esc_ = lambda x: x.replace("'", "''")  # noqa: E731
    ps = ("Add-Type -AssemblyName System.Windows.Forms; Add-Type -AssemblyName System.Drawing; "
          "$n = New-Object System.Windows.Forms.NotifyIcon; $n.Icon = [System.Drawing.SystemIcons]::Information; "
          f"$n.Visible = $true; $n.ShowBalloonTip(20000, '{esc_(title)}', '{esc_(text)}', 'Info'); "
          "Start-Sleep 25; $n.Dispose()")
    subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=P.NO_WINDOW)


def beep_parent(pid, kid, first=True):
    lang = STORE.settings().get("lang", "en")
    t = TG[lang]
    msg = (t["checkin"] if first else t["checkin_again"]).format(kid=kid)
    notify({"kind": "checkin", "phone": pid, "kid": kid, "title": msg, "first": first}, "🔔 " + msg)
    pc_alert("Kids Guard", msg)


def remove_phone(pid):
    p = STORE.remove_phone(pid)
    for f in P.PAIR_DIR.glob(f"{p.get('udid', '-')}*.plist"):
        f.unlink(missing_ok=True)
    notify({"kind": "info", "phone": pid, "kid": p.get("kid"), "title": f"{p.get('kid')}'s iPhone removed",
            "text": "Its pairing was deleted from this PC. Its alerts stay until cleared."})


def import_probe(kid, password):
    """Use a phone already paired by the test probe, without pairing again."""
    st = json.loads((PROBE_DIR / "probe-state.json").read_text())
    rec = PROBE_DIR / "pair" / f"{st['udid']}.plist"
    if not rec.exists():
        raise RuntimeError("the probe's pairing file is missing")
    P.PAIR_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copy(rec, P.PAIR_DIR / rec.name)
    pid = STORE.save_phone({"udid": st["udid"], "name": st.get("name"), "ios": st.get("ios"), "kid": kid,
                            "password": password, "paired_at": st.get("paired_at"), "state": "paired"})
    return pid


def probe_found():
    try:
        st = json.loads((PROBE_DIR / "probe-state.json").read_text())
    except Exception:
        return None
    if st.get("udid") and not STORE.phone(st["udid"]) and (PROBE_DIR / "pair" / f"{st['udid']}.plist").exists():
        return {"name": st.get("name"), "ios": st.get("ios")}
    return None


# ------------------------------------------------------------------ nightly schedule

def next_scan_at(s=None, now=None):
    s = s or STORE.settings()
    now = now or time.time()
    h, m = map(int, s["scan_time"].split(":"))
    lt = time.localtime(now)
    t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, m, 0, 0, 0, -1))
    return t if t > now else t + 86400


RETRY_MIN, RETRIES = 30, 4
CHECKIN_WAIT = 30 * 60  # beep, wait up to 30 min for the passcode (reminder at 15)


def scheduler_tick(state, now=None):
    """Queue the nightly scans; retry a failed phone every 30 min, up to 4 times. Returns queued ids."""
    now = now or time.time()
    s = STORE.settings()
    queued = []
    due = next_scan_at(s, now) - 86400  # the most recent planned time
    if state.get("last_run", 0) < due <= now and now - due < 6 * 3600:
        state["last_run"] = now
        for p in STORE.phones():
            STORE.update_phone(p["id"], retries=0, retry_at=None)
            queued.append(p["id"])
    for p in STORE.phones():
        if p["id"] in queued:
            continue
        if p.get("retry_at") and p["retry_at"] <= now:
            STORE.update_phone(p["id"], retry_at=None)
            queued.append(p["id"])
    for pid in queued:
        if not JOBS.busy(pid):
            JOBS.add(f"Scan {pid}", _checkin(pid), phone=pid)
    return queued


def _checkin(pid):
    async def run():
        await scan_phone(pid, wait=CHECKIN_WAIT, checkin=True)
    return run


def scheduler():
    state = {"last_run": time.time()}
    while True:
        try:
            scheduler_tick(state)
        except Exception as e:
            P.say(f"scheduler: {e}")
        time.sleep(30)


# ------------------------------------------------------------------ update from GitHub

UPDATE = {"checked_at": None, "latest": None, "available": False, "error": None}


def _vt(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:3])


def _gh(url, timeout=20):
    req = urllib.request.Request(url, headers={"user-agent": "KidsGuard", "accept": "application/vnd.github+json"})
    return urllib.request.urlopen(req, timeout=timeout)


def _release_assets():
    with _gh(f"https://api.github.com/repos/{REPO}/releases/tags/{CHANNEL}") as r:
        rel = json.loads(r.read().decode())
    return {a["name"]: a["browser_download_url"] for a in rel.get("assets") or []}


def check_update():
    """Reads version.json next to the exe in the release: {"version", "sha256"}."""
    try:
        assets = _release_assets()
        with _gh(assets["version.json"]) as r:
            info = json.loads(r.read().decode())
        UPDATE.update(checked_at=int(time.time()), latest=info["version"], sha256=info["sha256"],
                      url=assets.get("KidsGuard.exe"), available=_vt(info["version"]) > _vt(VERSION), error=None)
    except Exception as e:
        UPDATE.update(checked_at=int(time.time()), error=f"{type(e).__name__}: {e}")
    return UPDATE


async def install_update():
    import hashlib
    import subprocess
    if not getattr(sys, "frozen", False):
        raise RuntimeError("updates work only in the exe")
    check_update()
    if not UPDATE.get("available"):
        raise RuntimeError(UPDATE.get("error") or "already the newest version")
    P.say(f"Downloading Kids Guard {UPDATE['latest']}…")
    new = APP / "update" / "KidsGuard.exe"
    new.parent.mkdir(exist_ok=True)
    h = hashlib.sha256()
    with _gh(UPDATE["url"], timeout=120) as r, open(new, "wb") as f:
        while chunk := r.read(1 << 20):
            h.update(chunk)
            f.write(chunk)
    if h.hexdigest() != UPDATE["sha256"]:
        new.unlink(missing_ok=True)
        raise RuntimeError("download check failed (SHA-256 mismatch), nothing was changed")
    exe = Path(sys.executable)
    old = exe.with_name(exe.stem + ".old.exe")
    old.unlink(missing_ok=True)
    os.replace(exe, old)  # Windows lets a running exe be renamed, not overwritten
    shutil.move(str(new), str(exe))
    P.say("Restarting…")
    P.kill_old_helpers()  # the USB helper runs from our temp folder; it must be gone before we exit
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")  # new copy = its own temp folder, not ours
    subprocess.Popen([str(exe), "--after-update"], creationflags=0x00000008 | 0x00000200, close_fds=True, env=env)
    threading.Timer(1.0, lambda: os._exit(0)).start()


def update_checker():
    while True:
        if STORE.settings().get("auto_update"):
            check_update()
        time.sleep(6 * 3600)


# ------------------------------------------------------------------ start with Windows

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def set_autostart(on):
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, "KidsGuard", 0, winreg.REG_SZ, f'"{sys.executable}" --background')
        else:
            try:
                winreg.DeleteValue(k, "KidsGuard")
            except FileNotFoundError:
                pass


# ------------------------------------------------------------------ web page + API

def status():
    s = STORE.settings()
    phones = []
    for p in STORE.phones():
        phones.append({k: p.get(k) for k in ("id", "kid", "name", "ios", "udid", "state", "progress", "last_scan",
                                             "last", "retry_at", "paired_at", "history", "last_secs", "checkin")}
                      | {"busy": JOBS.busy(p["id"])})
    return {"version": VERSION, "settings": s, "phones": phones, "jobs": JOBS.view(),
            "next_scan": next_scan_at(s) * 1000, "probe_found": probe_found(), "changes": CHANGES,
            "unseen": len(STORE.events(limit=1000, kind="alert")),
            "update": {k: UPDATE.get(k) for k in ("checked_at", "latest", "available", "error")},
            "frozen": bool(getattr(sys, "frozen", False)),
            "ai_default_model": kg_ai.DEFAULT_MODEL}


def stats(days=14, now=None):
    """Per kid, per day (local): alerts by severity and messages checked. Plus 7-day totals."""
    now = now or time.time()
    day0 = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1)) - (days - 1) * 86400
    keys = [time.strftime("%Y-%m-%d", time.localtime(day0 + i * 86400 + 3600)) for i in range(days)]
    per = {p["id"]: {"kid": p.get("kid"), "days": {k: {"high": 0, "medium": 0, "low": 0, "messages": 0} for k in keys}}
           for p in STORE.phones()}
    tot = {"alerts": 0, "high": 0, "messages": 0, "scans": 0, "failed": 0}
    week = now - 7 * 86400
    for e in STORE.events(limit=100000, dismissed=True):
        k = per.get(e.get("phone"))
        at = (e.get("sentAt") or e.get("at", 0)) / 1000
        d = time.strftime("%Y-%m-%d", time.localtime(at))
        if e["kind"] == "alert":
            if k and d in k["days"]:
                k["days"][d][e.get("severity") or "low"] += 1
            if at >= week:
                tot["alerts"] += 1
                tot["high"] += e.get("severity") == "high"
        elif e["kind"] == "summary":
            n = (e.get("summary") or {}).get("messages", 0)
            if k and d in k["days"]:
                k["days"][d]["messages"] += n
            if at >= week:
                tot["messages"] += n
                tot["scans"] += 1
        elif e["kind"] == "error" and at >= week:
            tot["failed"] += 1
    return {"days": keys, "phones": per, "week": tot}


class Api(BaseHTTPRequestHandler):
    server_version = "KidsGuard"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("cache-control", "no-store")
        self.send_header("x-content-type-options", "nosniff")
        self.send_header("x-frame-options", "DENY")
        self.end_headers()
        self.wfile.write(data)

    def _host_ok(self):
        # only our own page: blocks other websites (DNS rebinding) from reading or driving the app
        host = (self.headers.get("host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"ok": False, "error": "forbidden"})
        u = urllib.parse.urlparse(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        try:
            if u.path in ("/", "/index.html"):
                return self._send(200, (WEB / "index.html").read_bytes(), "text/html; charset=utf-8")
            if u.path == "/api/status":
                return self._send(200, status())
            if u.path == "/api/events":
                return self._send(200, {"events": STORE.events(int(q.get("limit", 200)), q.get("phone"), q.get("kind"),
                                                                     dismissed=q.get("log") == "1"),
                                        "keepDays": STORE.settings()["keep_days"]})
            if u.path == "/api/stats":
                return self._send(200, stats(int(q.get("days", 14))))
            if u.path == "/api/topics":
                return self._send(200, {"topics": STORE.topics()})
            if u.path == "/api/rules":
                return self._send(200, {"categories": STORE.describe_rules(), "engine": STORE.settings()["engine"]})
            m = re.fullmatch(r"/api/phones/(\w+)/password", u.path)
            if m:
                p = STORE.phone(m.group(1), reveal=True)
                return self._send(200 if p else 404, {"ok": bool(p), "password": p and p["password"]})
            return self._send(404, {"ok": False, "error": "not found"})
        except Exception as e:
            return self._send(500, {"ok": False, "error": str(e)})

    def do_POST(self):
        # a custom header forces a CORS preflight, which we never allow: other sites can't post here
        if not self._host_ok() or self.headers.get("x-kg") != "1":
            return self._send(403, {"ok": False, "error": "forbidden"})
        n = int(self.headers.get("content-length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            return self._send(200, {"ok": True, **(self.route(self.path, body) or {})})
        except (ValueError, KeyError, RuntimeError) as e:
            return self._send(400, {"ok": False, "error": str(e)})
        except Exception as e:
            return self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})

    def route(self, path, b):
        if path == "/api/settings":
            s = STORE.update_settings(b)
            if "autostart" in b:
                set_autostart(s["autostart"])
            return {"settings": s}
        if path == "/api/events/clear":  # "Clear" hides all from the feed; the log keeps them
            return {"dismissed": STORE.dismiss()}
        m = re.fullmatch(r"/api/events/(\w+)/dismiss", path)
        if m:
            return {"dismissed": STORE.dismiss(m.group(1))}
        if path == "/api/update/check":
            return {"update": check_update()}
        if path == "/api/update/install":
            JOBS.add("Update", install_update)
            return {"started": True}
        if path == "/api/rules/edit":
            STORE.edit_rules(b)
            return {}
        if path == "/api/phones/add":
            kid = str(b.get("kid") or "").strip()[:40]
            if not kid:
                raise ValueError("Type the kid's name")
            pw = str(b.get("password") or "") or None
            if not JOBS.add(f"Add {kid}", lambda: pair_phone(kid, pw), phone="new"):
                raise RuntimeError("already running")
            return {"started": True}
        if path == "/api/phones/import-probe":
            kid = str(b.get("kid") or "").strip()[:40]
            if not kid or not b.get("password"):
                raise ValueError("Type the kid's name and the backup password you chose in the probe")
            return {"id": import_probe(kid, str(b["password"]))}
        if path == "/api/scan-all":
            for p in STORE.phones():
                if not JOBS.busy(p["id"]):
                    JOBS.add(f"Scan {p['id']}", lambda pid=p["id"]: scan_phone(pid), phone=p["id"])
            return {"started": True}
        m = re.fullmatch(r"/api/phones/(\w+)/edit", path)
        if m:
            pid = m.group(1)
            if not STORE.phone(pid):
                raise KeyError("no such phone")
            if "kid" in b:
                STORE.update_phone(pid, kid=b["kid"])
            if b.get("password"):
                STORE.save_phone({"id": pid, "udid": STORE.phone(pid)["udid"], "password": str(b["password"])})
            return {}
        m = re.fullmatch(r"/api/phones/(\w+)/(scan|stop|rename|remove)", path)
        if m:
            pid, act = m.groups()
            if not STORE.phone(pid):
                raise KeyError("no such phone")
            if act == "scan":
                if not JOBS.add(f"Scan {pid}", lambda: scan_phone(pid), phone=pid):
                    raise RuntimeError("already scanning")
                return {"started": True}
            if act == "stop":
                if not JOBS.cancel(pid):
                    raise RuntimeError("nothing to stop")
                return {}
            if act == "rename":
                STORE.update_phone(pid, kid=b.get("kid", ""))
                return {}
            if JOBS.busy(pid):
                raise RuntimeError("wait for the scan to finish")
            remove_phone(pid)
            return {}
        if path == "/api/ai/test":
            s = STORE.settings(reveal=True)
            kg_ai.test_key(s["ai_provider"], s["ai_key"], s["ai_model"])
            return {"text": f"{s['ai_provider']} answered. The key works."}
        if path == "/api/telegram/test":
            if not telegram(TG[STORE.settings()["lang"]]["test"]):
                raise RuntimeError("Telegram did not accept it. Check the bot token and chat.")
            return {}
        if path == "/api/telegram/find-chat":
            s = STORE.settings(reveal=True)
            if not s["telegram_token"]:
                raise ValueError("Save the bot token first")
            with urllib.request.urlopen(f"https://api.telegram.org/bot{s['telegram_token']}/getUpdates", timeout=15) as r:
                ups = json.loads(r.read().decode()).get("result") or []
            chats = [u["message"]["chat"] for u in ups if "message" in u]
            if not chats:
                raise RuntimeError("No message found. Send any message to your bot in Telegram, then press again.")
            chat = chats[-1]
            STORE.update_settings({"telegram_chat": str(chat["id"])})
            return {"chat": chat.get("first_name") or chat.get("title") or chat["id"]}
        if path == "/api/driver/remove":
            JOBS.add("Remove USB driver", lambda: _driver("remove"))
            return {"started": True}
        if path == "/api/quit":
            threading.Timer(0.5, quit_app).start()
            return {}
        raise KeyError("not found")


async def _driver(action):
    P.run_driver(action, admin=True)


def serve(port=PORT):
    srv = ThreadingHTTPServer(("127.0.0.1", port), Api)
    threading.Thread(target=srv.serve_forever, daemon=True, name="web").start()
    return srv


# ------------------------------------------------------------------ self test

def selftest():
    P.GUI = None  # print to selftest.txt
    P.selftest()  # USB/mux/Bonjour/driver files, as in the probe
    import sqlite3
    global STORE
    real = STORE
    with tempfile.TemporaryDirectory() as tmp:
        STORE = Store(Path(tmp) / "data", P.rules_path())
        db = Path(tmp) / "ChatStorage.sqlite"
        con = sqlite3.connect(db)
        con.executescript("""
          CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT, ZSESSIONTYPE INT);
          CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INT, ZISFROMME INT, ZTEXT TEXT, ZMESSAGEDATE REAL);
          INSERT INTO ZWACHATSESSION VALUES (1,'111@s.whatsapp.net','Dana',0),(2,'222@g.us','Class 7B',1);
        """)
        now = time.time() - kg_ios.APPLE_EPOCH
        con.executemany("INSERT INTO ZWAMESSAGE VALUES (?,?,?,?,?)",
                        [(1, 1, 0, 'hi', now), (2, 1, 1, 'hey', now), (3, 2, 0, 'everyone hates you', now)])
        con.commit(); con.close()
        pid = STORE.save_phone({"udid": "test", "kid": "Test", "password": "pw"})
        summ = process(STORE.phone(pid), db)
        assert summ["alerts"] == 1 and summ["messages"] == 3, summ
        assert STORE.phone(pid, reveal=True)["password"] == "pw"
        P.say(f"engine + store OK: {summ}")
        srv = serve(0)
        port = srv.server_address[1]
        page = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read()
        st = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status").read())
        assert b"Kids Guard" in page and st["version"] == VERSION and st["phones"][0]["kid"] == "Test"
        srv.shutdown()
        P.say("web page + API OK")
    tray_image(3).save(Path(tempfile.gettempdir()) / "kg-tray.png")  # PIL is bundled, icon draws
    if os.name == "nt":
        import pystray  # noqa: F401  (win32 backend loads)
        P.say("tray icon OK")
    import certifi
    P.say(f"certificates bundled: {Path(certifi.where()).exists()}")
    u = check_update()  # live HTTPS to GitHub (informational: CI may be rate limited)
    P.say(f"update check: latest={u.get('latest')} error={u.get('error')}")
    STORE = real
    P.say("APP SELFTEST OK")


def quit_app():
    """Stop everything: our USB helper, the onefile launcher (parent) and this process."""
    import subprocess
    P.say("Kids Guard stopped by the user.")
    try:
        if os.name == "nt":
            P.kill_old_helpers()
            if getattr(sys, "frozen", False):  # the onefile exe = a small launcher + this child
                subprocess.run(["taskkill", "/F", "/PID", str(os.getppid())], capture_output=True,
                               stdin=subprocess.DEVNULL, creationflags=P.NO_WINDOW)
    finally:
        os._exit(0)


# ------------------------------------------------------------------ tray icon

def tray_image(alerts=0, size=64):
    """A shield; a red dot when there are open alerts."""
    from PIL import Image, ImageDraw
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    w = size
    shield = [(w * .5, w * .06), (w * .88, w * .2), (w * .84, w * .58), (w * .5, w * .94), (w * .16, w * .58), (w * .12, w * .2)]
    d.polygon(shield, fill=(59, 130, 246, 255))
    d.line([(w * .32, w * .5), (w * .45, w * .64), (w * .7, w * .36)], fill=(255, 255, 255, 255), width=max(2, w // 12))
    if alerts:
        r = w * .2
        d.ellipse([w - 2 * r - 1, 1, w - 1, 2 * r + 1], fill=(242, 95, 92, 255), outline=(255, 255, 255, 255), width=2)
    return im


TRAY_TXT = {"en": ("Open Kids Guard", "Scan all now", "Quit Kids Guard", "{n} open alerts"),
            "he": ("פתח את Kids Guard", "סרוק את כולם עכשיו", "צא מ-Kids Guard", "{n} התראות פתוחות")}


def run_tray(url):
    """Blocks (runs on the main thread). Returns False if no tray is possible here."""
    try:
        import pystray
    except Exception as e:
        P.say(f"tray not available: {e}")
        return False
    txt = TRAY_TXT[STORE.settings().get("lang", "en")]

    def scan_all(icon=None, item=None):
        for p in STORE.phones():
            if not JOBS.busy(p["id"]):
                JOBS.add(f"Scan {p['id']}", lambda pid=p["id"]: scan_phone(pid), phone=p["id"])
        webbrowser.open(url)

    def quit_(icon, item=None):
        icon.visible = False
        quit_app()
    icon = pystray.Icon("KidsGuard", tray_image(), "Kids Guard", menu=pystray.Menu(
        pystray.MenuItem(txt[0], lambda icon, item: webbrowser.open(url), default=True),
        pystray.MenuItem(txt[1], scan_all),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(txt[2], quit_)))

    def watch(icon):
        icon.visible = True
        last = None
        while True:
            try:
                n = len(STORE.events(limit=1000, kind="alert"))
                waiting = [p for p in STORE.phones() if p.get("checkin")]
                state = (n, len(waiting))
                if state != last:
                    last = state
                    icon.icon = tray_image(n)
                    tip = "Kids Guard" + (" · " + TRAY_TXT[STORE.settings().get("lang", "en")][3].format(n=n) if n else "")
                    icon.title = tip[:120]
            except Exception as e:
                P.say(f"tray: {e}")
            time.sleep(5)
    icon.run(setup=watch)
    return True


# ------------------------------------------------------------------ main

def clean_old_temp():
    """Remove temp folders that earlier Kids Guard runs left behind (only ours, only ones not in use)."""
    if not getattr(sys, "frozen", False):
        return
    import tempfile
    me = Path(getattr(sys, "_MEIPASS", "")).resolve()
    for d in Path(tempfile.gettempdir()).glob("_MEI*"):
        try:
            if d.resolve() != me and (d / "driver.ps1").exists() and (d / "web" / "index.html").exists():
                gone = d.with_name(d.name + "-del")
                d.rename(gone)  # Windows refuses this while a running copy uses the folder
                shutil.rmtree(gone, ignore_errors=True)
        except OSError:
            pass


def main():
    if "--mux" in sys.argv:
        return P.mux_helper()
    if "--selftest" in sys.argv:
        return selftest()
    P.open_log()
    url = f"http://127.0.0.1:{PORT}/"
    if getattr(sys, "frozen", False):
        Path(sys.executable).with_name(Path(sys.executable).stem + ".old.exe").unlink(missing_ok=True) \
            if "--after-update" not in sys.argv else None
    tries = 40 if "--after-update" in sys.argv else 1  # the old copy is still closing
    for i in range(tries):
        try:
            serve()
            break
        except OSError:
            if i == tries - 1:  # already running: just show it
                webbrowser.open(url)
                return
            time.sleep(0.5)
    P.say(f"Kids Guard {VERSION} at {url}")
    threading.Thread(target=clean_old_temp, daemon=True, name="clean").start()
    threading.Thread(target=scheduler, daemon=True, name="scheduler").start()
    threading.Thread(target=update_checker, daemon=True, name="update").start()
    if "--background" not in sys.argv and "--after-update" not in sys.argv:
        webbrowser.open(url)
    if not run_tray(url):
        while True:
            time.sleep(3600)


if __name__ == "__main__":
    try:
        main()
    except BaseException as e:
        if isinstance(e, SystemExit):
            raise
        P.say(f"CRASH: {type(e).__name__}: {e}")
        if P._logf:
            P._logf.write(traceback.format_exc())
        if "--selftest" in sys.argv:
            traceback.print_exc()
            sys.exit(1)
