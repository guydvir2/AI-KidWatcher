#!/usr/bin/env python3
"""Kids Guard iPhone source.

  kg_ios.py devices                      list iPhones on USB
  kg_ios.py pair  --id ID                pair over USB, turn on Wi-Fi sync and backup encryption
  kg_ios.py scan  --id ID --host IP      Wi-Fi backup (WhatsApp files only), read new messages, delete backup
  kg_ios.py read  --db ChatStorage.sqlite --since PK     (testing) read messages from a database file

Each command prints ONE JSON object on the last stdout line. Progress goes to stderr.
Nothing here sends anything to the phone besides what a backup needs.
"""
import argparse
import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DATA = Path(os.environ.get("DATA_DIR", "/data")) / "ios"
PAIR_DIR = DATA / "pair"
PASSWORD = os.environ.get("IOS_BACKUP_PASSWORD", "")
FIRST_SCAN_HOURS = float(os.environ.get("FIRST_SCAN_HOURS", "24"))
WA_GROUP_DOMAIN = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
WA_FILES = ["ChatStorage.sqlite", "ChatStorage.sqlite-wal", "ChatStorage.sqlite-shm"]
APPLE_EPOCH = 978307200  # 2001-01-01 in unix seconds


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def out(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def state_path(dev_id):
    return DATA / dev_id / "state.json"


def load_state(dev_id):
    try:
        return json.loads(state_path(dev_id).read_text())
    except Exception:
        return {}


def save_state(dev_id, st):
    p = state_path(dev_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    tmp.replace(p)


# ---------------------------------------------------------------- WhatsApp DB

def _cols(cur, table):
    return {r[1] for r in cur.execute(f"PRAGMA table_info({table})")}


def read_messages(db_path, since_pk=0, since_ts=None):
    """Read text messages with Z_PK > since_pk (and, if given, date >= since_ts unix).
    Returns (messages, chats, max_pk). Robust to missing optional columns."""
    # A normal open (on our temp copy) so SQLite replays the -wal file: the newest messages often live only there.
    con = sqlite3.connect(str(db_path))
    cur = con.cursor()
    mc = _cols(cur, "ZWAMESSAGE")
    sc = _cols(cur, "ZWACHATSESSION")
    has_gm = "ZGROUPMEMBER" in mc and _cols(cur, "ZWAGROUPMEMBER")
    has_push = bool(_cols(cur, "ZWAPROFILEPUSHNAME"))

    sel = ["m.Z_PK", "m.ZISFROMME", "m.ZTEXT", "m.ZMESSAGEDATE", "s.ZCONTACTJID",
           "s.ZPARTNERNAME" if "ZPARTNERNAME" in sc else "NULL",
           "s.ZSESSIONTYPE" if "ZSESSIONTYPE" in sc else "0",
           "gm.ZMEMBERJID" if has_gm else "NULL",
           "gm.ZCONTACTNAME" if has_gm and "ZCONTACTNAME" in _cols(cur, "ZWAGROUPMEMBER") else "NULL",
           "pn.ZPUSHNAME" if has_push else "NULL"]
    q = f"SELECT {', '.join(sel)} FROM ZWAMESSAGE m JOIN ZWACHATSESSION s ON m.ZCHATSESSION = s.Z_PK"
    if has_gm:
        q += " LEFT JOIN ZWAGROUPMEMBER gm ON m.ZGROUPMEMBER = gm.Z_PK"
    if has_push:
        q += (" LEFT JOIN ZWAPROFILEPUSHNAME pn ON pn.ZJID = "
              + ("gm.ZMEMBERJID" if has_gm else "s.ZCONTACTJID"))
    q += " WHERE m.Z_PK > ? AND m.ZTEXT IS NOT NULL AND m.ZTEXT != ''"
    args = [since_pk]
    if since_ts is not None:
        q += " AND m.ZMESSAGEDATE >= ?"
        args.append(since_ts - APPLE_EPOCH)
    q += " ORDER BY m.Z_PK"

    msgs = []
    for pk, from_me, text, mdate, jid, partner, stype, mjid, mname, push in cur.execute(q, args):
        if not jid or jid.endswith("@broadcast") or jid.endswith("@status"):
            continue
        is_group = stype == 1 or jid.endswith("@g.us")
        chat_name = partner or ("+" + jid.split("@")[0])
        if from_me:
            sender = None
        elif is_group:
            sender = mname or push or ("+" + (mjid or "").split("@")[0] if mjid else "Someone")
        else:
            sender = partner or push or chat_name
        msgs.append({
            "pk": pk, "chatId": jid, "chatName": chat_name, "isGroup": bool(is_group),
            "fromMe": bool(from_me), "sender": sender, "text": text,
            "ts": int((mdate or 0) + APPLE_EPOCH),
        })
    max_pk = cur.execute("SELECT COALESCE(MAX(Z_PK), 0) FROM ZWAMESSAGE").fetchone()[0]
    chats = [r[0] for r in cur.execute("SELECT ZCONTACTJID FROM ZWACHATSESSION WHERE ZCONTACTJID IS NOT NULL")]
    con.close()
    return msgs, chats, max_pk


# ---------------------------------------------------------------- backup files

def extract_whatsapp(backup_dir, dest, password=None):
    """Copy ChatStorage.sqlite (+wal/shm) out of a backup into dest. Returns db path."""
    manifest = Path(backup_dir) / "Manifest.plist"
    import plistlib
    encrypted = plistlib.loads(manifest.read_bytes()).get("IsEncrypted", False)
    password = password or PASSWORD
    if encrypted:
        if not password:
            raise RuntimeError("Backup is encrypted but IOS_BACKUP_PASSWORD is not set")
        from iphone_backup_decrypt import EncryptedBackup
        eb = EncryptedBackup(backup_directory=str(backup_dir), passphrase=password)
        for name in WA_FILES:
            try:
                eb.extract_file(relative_path=name, domain_like=WA_GROUP_DOMAIN,
                                output_filename=str(Path(dest) / name))
            except Exception as e:  # wal/shm may not exist
                if name == WA_FILES[0]:
                    raise RuntimeError(f"WhatsApp database not in backup ({e}). Is WhatsApp installed?")
    else:
        con = sqlite3.connect(str(Path(backup_dir) / "Manifest.db"))
        for name in WA_FILES:
            row = con.execute("SELECT fileID FROM Files WHERE domain = ? AND relativePath = ?",
                              (WA_GROUP_DOMAIN, name)).fetchone()
            if row:
                src = Path(backup_dir) / row[0][:2] / row[0]
                if src.exists():
                    shutil.copy(src, Path(dest) / name)
            elif name == WA_FILES[0]:
                raise RuntimeError("WhatsApp database not in backup. Is WhatsApp installed?")
        con.close()
    for name in WA_FILES:
        f = Path(dest) / name
        log(f"extracted {name}: {f.stat().st_size if f.exists() else 'missing'}")
    return Path(dest) / WA_FILES[0]


# ---------------------------------------------------------------- device ops

def _start_usbmuxd():
    if not shutil.which("usbmuxd"):
        raise RuntimeError("usbmuxd is not installed in the container")
    Path("/var/run").mkdir(exist_ok=True)
    subprocess.run(["pkill", "-x", "usbmuxd"], capture_output=True)
    time.sleep(0.5)
    return subprocess.Popen(["usbmuxd", "-f", "-U", "root"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def _wait_usb_device(timeout=90):
    from pymobiledevice3 import usbmux
    t0 = time.time()
    proc = _start_usbmuxd()
    try:
        while time.time() - t0 < timeout:
            await asyncio.sleep(2)
            try:
                devs = [d for d in await usbmux.list_devices() if d.is_usb]
            except Exception:
                devs = []
            if devs:
                return proc, devs[0]
            if int(time.time() - t0) % 15 < 2:  # libusb sees new plugs only at start: restart
                proc.terminate()
                proc = _start_usbmuxd()
        proc.terminate()
        raise RuntimeError("No iPhone on USB. Check the cable and the Proxmox USB passthrough, and unlock the phone.")
    except BaseException:
        proc.terminate()
        raise


async def cmd_devices(_):
    from pymobiledevice3 import usbmux
    proc = _start_usbmuxd()
    try:
        await asyncio.sleep(3)
        devs = await usbmux.list_devices()
        out({"ok": True, "devices": [{"udid": d.serial, "type": d.connection_type} for d in devs]})
    finally:
        proc.terminate()


async def cmd_pair(a):
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service
    if not PASSWORD:
        raise RuntimeError("Set IOS_BACKUP_PASSWORD in the stack before pairing")
    PAIR_DIR.mkdir(parents=True, exist_ok=True)
    proc, dev = await _wait_usb_device()
    try:
        log("iPhone found, tap Trust on the phone and enter the passcode")
        lockdown = await create_using_usbmux(serial=dev.serial, autopair=True, pair_timeout=120,
                                             pairing_records_cache_folder=PAIR_DIR)
        async with lockdown:
            await lockdown.set_enable_wifi_connections(True)
            info = {"udid": lockdown.udid, "name": lockdown.all_values.get("DeviceName"),
                    "ios": lockdown.product_version}
            async with Mobilebackup2Service(lockdown) as bk:
                already = await bk.get_will_encrypt()
                if not already:
                    log("Turning on backup encryption: confirm with the passcode on the phone")
                    with tempfile.TemporaryDirectory() as tmp:
                        await bk.change_password(backup_directory=tmp, new=PASSWORD)
        st = load_state(a.id)
        st.update(info, paired_at=int(time.time()), encryption_was_on=already)
        save_state(a.id, st)
        out({"ok": True, **info, "encryptionWasOn": already})
    finally:
        proc.terminate()


async def cmd_scan(a):
    from pymobiledevice3.lockdown import create_using_mobdev2
    from pymobiledevice3.services.mobilebackup2 import BackupSelection, Mobilebackup2Service
    st = load_state(a.id)
    if not st.get("udid"):
        raise RuntimeError("This iPhone is not paired yet")
    work = Path(tempfile.mkdtemp(prefix="bk-", dir=str(DATA)))
    t0 = time.time()
    try:
        log(f"connecting to {a.host}")
        lockdown = await create_using_mobdev2(hostname=a.host, udid=st["udid"], pair_records=PAIR_DIR)
        async with lockdown:
            async with Mobilebackup2Service(lockdown) as bk:
                last = [-10]

                def progress(p):
                    if p - last[0] >= 10:
                        last[0] = p
                        log(f"backup {p:.0f}%")
                keep = Mobilebackup2Service.selection_filter_callback(BackupSelection.WHATSAPP.rules())
                await bk.backup(full=True, backup_directory=work, filter_callback=keep, progress_callback=progress)
        with tempfile.TemporaryDirectory(dir=str(DATA)) as tmp:
            db = extract_whatsapp(work / st["udid"], tmp)
            baseline = "last_pk" not in st
            since_ts = time.time() - FIRST_SCAN_HOURS * 3600 if baseline else None
            msgs, chats, max_pk = read_messages(db, 0 if baseline else st["last_pk"], since_ts)
        st.update(last_pk=max_pk, last_scan=int(time.time()))
        save_state(a.id, st)
        out({"ok": True, "baseline": baseline, "messages": msgs, "chats": chats if baseline else [],
             "seconds": int(time.time() - t0)})
    finally:
        shutil.rmtree(work, ignore_errors=True)  # alerts only: no backup is kept


def cmd_read(a):
    msgs, chats, max_pk = read_messages(a.db, a.since)
    out({"ok": True, "messages": msgs, "chats": chats, "maxPk": max_pk})


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("devices")
    p = sub.add_parser("pair"); p.add_argument("--id", required=True)
    s = sub.add_parser("scan"); s.add_argument("--id", required=True); s.add_argument("--host", required=True)
    r = sub.add_parser("read"); r.add_argument("--db", required=True); r.add_argument("--since", type=int, default=0)
    a = ap.parse_args()
    try:
        if a.cmd == "read":
            cmd_read(a)
        else:
            asyncio.run({"devices": cmd_devices, "pair": cmd_pair, "scan": cmd_scan}[a.cmd](a))
    except Exception as e:
        log(f"error: {type(e).__name__}: {e}")
        out({"ok": False, "error": f"{type(e).__name__}: {e}"})
        sys.exit(1)


if __name__ == "__main__":
    main()
