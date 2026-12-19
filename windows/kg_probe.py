"""Kids Guard Windows probe (proof of concept).

Answers one question: can a plain Windows PC, with only Apple's free "Apple Devices" app,
pair a kid's iPhone once by USB and then read WhatsApp (groups + private, in + out) from a
Wi-Fi backup, with no static IP?

Double-click the exe and follow the menu. It shows counts only, never message text, and
writes probe-report.txt next to the exe for you to send back. The backup is deleted after reading.

  KidsGuardProbe.exe              interactive menu
  KidsGuardProbe.exe --selftest   offline self test (used by the build)
"""
import asyncio
import getpass
import json
import os
import platform
import shutil
import sqlite3
import sys
import tempfile
import time
import traceback
from collections import Counter
from pathlib import Path

APP = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "KidsGuardProbe"
APP.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("DATA_DIR", str(APP))
HERE = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
REPORT = HERE / "probe-report.txt"
STATE = APP / "probe-state.json"
PAIR_DIR = APP / "pair"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ios"))
import kg_ios  # noqa: E402  (shared WhatsApp reader)

lines = []


def say(msg=""):
    print(msg, flush=True)
    lines.append(msg)


def save_report():
    head = [f"Kids Guard probe report  {time.strftime('%Y-%m-%d %H:%M')}",
            f"Windows {platform.version()}  Python {platform.python_version()}", ""]
    REPORT.write_text("\n".join(head + lines) + "\n", encoding="utf-8")
    say(f"\nReport saved: {REPORT}")


def state():
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def save_state(st):
    STATE.write_text(json.dumps(st, indent=1))


# ------------------------------------------------------------------ steps

async def list_devices():
    from pymobiledevice3 import usbmux
    try:
        return await usbmux.list_devices()
    except Exception as e:
        raise RuntimeError(
            "Can't reach Apple's device service. Install 'Apple Devices' from the Microsoft Store, "
            f"open it once, then try again. ({type(e).__name__}: {e})")


async def step_check():
    say("== 1. Check ==")
    devs = await list_devices()
    say("Apple device service: OK")
    if not devs:
        say("No iPhone seen. Plug it in by USB and unlock it.")
    for d in devs:
        say(f"  iPhone {d.serial[:8]}…  via {d.connection_type}")
    return devs


async def step_pair():
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service
    say("== 2. Pair (USB) ==")
    devs = [d for d in await list_devices() if d.is_usb]
    if not devs:
        raise RuntimeError("No iPhone on USB. Plug it in, unlock it, and try again.")
    dev = devs[0]
    say("Tap 'Trust' on the iPhone and enter its passcode (you have 2 minutes).")
    PAIR_DIR.mkdir(parents=True, exist_ok=True)
    lockdown = await create_using_usbmux(serial=dev.serial, autopair=True, pair_timeout=120,
                                         pairing_records_cache_folder=PAIR_DIR)
    async with lockdown:
        await lockdown.set_enable_wifi_connections(True)
        say("Wi-Fi sync: ON")
        info = {"udid": lockdown.udid, "name": lockdown.all_values.get("DeviceName"), "ios": lockdown.product_version}
        say(f"Paired: {info['name']}  iOS {info['ios']}")
        async with Mobilebackup2Service(lockdown) as bk:
            already = await bk.get_will_encrypt()
            st = state()
            if already:
                say("Backup encryption was already ON. Use that existing backup password in step 3.")
            else:
                pw = getpass.getpass("Choose a backup password (keep it, you'll need it later): ")
                if not pw:
                    raise RuntimeError("Empty password")
                say("Turning on backup encryption. Confirm with the passcode on the phone if asked.")
                with tempfile.TemporaryDirectory() as tmp:
                    await bk.change_password(backup_directory=tmp, new=pw)
                say("Backup encryption: ON")
    st.update(info, paired_at=int(time.time()))
    save_state(st)


async def step_scan(prefer="Network"):
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.mobilebackup2 import BackupSelection, Mobilebackup2Service
    say(f"== 3. Scan ({'Wi-Fi' if prefer == 'Network' else 'USB'}) ==")
    st = state()
    if not st.get("udid"):
        raise RuntimeError("Pair first (step 2).")
    devs = [d for d in await list_devices() if d.serial == st["udid"]]
    pick = next((d for d in devs if d.connection_type == prefer), None)
    if not pick:
        seen = ", ".join(d.connection_type for d in devs) or "nothing"
        raise RuntimeError(f"iPhone not found via {prefer} (seen: {seen}). For Wi-Fi: unplug it, keep it on the "
                           "same Wi-Fi as this PC, unlocked, and wait a minute.")
    say(f"Found the iPhone via {pick.connection_type} (no IP needed).")
    pw = os.environ.get("IOS_BACKUP_PASSWORD") or getpass.getpass("Backup password: ")
    kg_ios.PASSWORD = pw
    work = Path(tempfile.mkdtemp(prefix="bk-", dir=str(APP)))
    t0 = time.time()
    try:
        lockdown = await create_using_usbmux(serial=pick.serial, connection_type=pick.connection_type,
                                             autopair=False, pairing_records_cache_folder=PAIR_DIR)
        async with lockdown:
            async with Mobilebackup2Service(lockdown) as bk:
                last = [-10]

                def progress(p):
                    if p - last[0] >= 10:
                        last[0] = p
                        print(f"  backup {p:.0f}%", flush=True)
                keep = Mobilebackup2Service.selection_filter_callback(BackupSelection.WHATSAPP.rules())
                await bk.backup(full=True, backup_directory=work, filter_callback=keep, progress_callback=progress)
        say(f"Backup done in {int(time.time() - t0)} s.")
        with tempfile.TemporaryDirectory(dir=str(APP)) as tmp:
            db = kg_ios.extract_whatsapp(work / st["udid"], tmp)
            summarize(db)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    st["last_scan"] = int(time.time())
    save_state(st)


def summarize(db, hours=24 * 7):
    msgs, chats, _ = kg_ios.read_messages(db, 0, time.time() - hours * 3600)
    groups = {m["chatId"] for m in msgs if m["isGroup"]}
    privates = {m["chatId"] for m in msgs if not m["isGroup"]}
    c = Counter((m["isGroup"], m["fromMe"]) for m in msgs)
    say("WhatsApp read OK (counts only, no text shown):")
    say(f"  chats in database: {len(chats)}")
    say(f"  last 7 days: {len(msgs)} text messages in {len(groups)} groups and {len(privates)} private chats")
    say(f"    private: {c[(False, False)]} received, {c[(False, True)]} sent")
    say(f"    groups:  {c[(True, False)]} received, {c[(True, True)]} sent")
    if msgs:
        say(f"  newest message: {time.strftime('%Y-%m-%d %H:%M', time.localtime(max(m['ts'] for m in msgs)))}")
    return msgs


# ------------------------------------------------------------------ self test

def selftest():
    """Offline: build a tiny WhatsApp-shaped DB and read it back; check the device service call fails cleanly."""
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "ChatStorage.sqlite"
        con = sqlite3.connect(db)
        con.executescript("""
          CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT, ZSESSIONTYPE INT);
          CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INT, ZISFROMME INT, ZTEXT TEXT, ZMESSAGEDATE REAL);
          INSERT INTO ZWACHATSESSION VALUES (1,'111@s.whatsapp.net','Dana',0),(2,'222@g.us','Class 7B',1);
        """)
        now = time.time() - kg_ios.APPLE_EPOCH
        con.executemany("INSERT INTO ZWAMESSAGE VALUES (?,?,?,?,?)",
                        [(1, 1, 0, 'hi', now), (2, 1, 1, 'hey', now), (3, 2, 0, 'group msg', now)])
        con.commit(); con.close()
        msgs = summarize(db)
        assert len(msgs) == 3 and sum(m["fromMe"] for m in msgs) == 1 and sum(m["isGroup"] for m in msgs) == 1
    try:
        asyncio.run(list_devices())
        say("device service reachable")
    except RuntimeError as e:
        assert "Apple Devices" in str(e)
        say("device service missing: clean message OK")
    say("SELFTEST OK")


# ------------------------------------------------------------------ menu

MENU = """
Kids Guard probe
  1  Check     (is Apple's device service there? which iPhones are seen?)
  2  Pair      (USB, once: Trust + Wi-Fi sync + backup encryption)
  3  Scan over Wi-Fi   (unplug the phone first)
  4  Scan over USB     (if Wi-Fi fails, to compare)
  5  Save report and exit
"""


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    steps = {"1": step_check, "2": step_pair, "3": lambda: step_scan("Network"), "4": lambda: step_scan("USB")}
    while True:
        print(MENU)
        choice = input("Choose 1-5: ").strip()
        if choice == "5" or choice == "":
            save_report()
            input("Press Enter to close.")
            return
        if choice not in steps:
            continue
        try:
            asyncio.run(steps[choice]())
        except Exception as e:
            say(f"FAILED: {type(e).__name__}: {e}")
            lines.append(traceback.format_exc())
        save_report()


if __name__ == "__main__":
    main()
