"""Kids Guard Windows probe (proof of concept).

Answers one question: can a plain Windows PC, with NO Apple software, pair a kid's iPhone once
by USB and then read WhatsApp (groups + private, in + out) from a Wi-Fi backup, with no static IP?

USB pairing goes through a Microsoft-signed libusb-win32 filter driver (installed for the pairing,
removed after) and our own small usbmuxd (kgmux.py). Wi-Fi scans find the phone by Bonjour.

Double-click the exe and follow the menu. It shows counts only, never message text, and
writes probe-report.txt next to the exe for you to send back. The backup is deleted after reading.

  KidsGuardProbe.exe              interactive menu
  KidsGuardProbe.exe --selftest   offline self test (used by the build)
"""
import asyncio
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

APP = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / os.environ.get("KG_APP_NAME", "KidsGuardProbe")
APP.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("DATA_DIR", str(APP))
HERE = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
REPORT = HERE / "probe-report.txt"
STATE = APP / "probe-state.json"
PAIR_DIR = APP / "pair"

RES = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
TOOLS = APP / "tools"
MUX_PORT = 27116
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ios"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import kg_ios  # noqa: E402  (shared WhatsApp reader)
import kgmux  # noqa: E402
import kg_rules  # noqa: E402

lines = []
# Windowed exe: there is no console, so stdout/stderr may be None.
if sys.stdout is None or "--selftest" in sys.argv and getattr(sys, "frozen", False):
    sys.stdout = open(HERE / "selftest.txt", "w", encoding="utf-8") if "--selftest" in sys.argv else open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = sys.stdout
GUI = None  # set when the window runs: say() and ask_password() go through it
_logf = None


def open_log():
    """Everything goes to probe-report.txt as it happens, so a crash still leaves the log."""
    global _logf
    import faulthandler
    import logging
    import threading
    _logf = open(REPORT, "a", encoding="utf-8", buffering=1)
    _logf.write(f"\n===== Kids Guard probe {time.strftime('%Y-%m-%d %H:%M:%S')}  "
                f"Windows {platform.version()}  Python {platform.python_version()} =====\n")
    faulthandler.enable(file=_logf, all_threads=True)  # native crashes (e.g. in the USB driver DLL)
    h = logging.StreamHandler(_logf)
    h.setFormatter(logging.Formatter("  [%(name)s] %(message)s"))
    logging.basicConfig(level=logging.DEBUG, handlers=[h])
    for noisy in ("asyncio", "zeroconf", "urllib3", "charset_normalizer"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    def thread_hook(a):
        say(f"THREAD CRASH in {a.thread.name}: {a.exc_type.__name__}: {a.exc_value}")
        _logf.write("".join(traceback.format_exception(a.exc_type, a.exc_value, a.exc_traceback)))
    threading.excepthook = thread_hook


def say(msg=""):
    if GUI:
        GUI.post(msg)
    else:
        try:
            print(msg, flush=True)
        except Exception:
            pass
    lines.append(msg)
    if _logf:
        _logf.write(f"{time.strftime('%H:%M:%S')} {msg}\n")


def save_report():
    if _logf:
        _logf.flush()
    say(f"Report: {REPORT}")


def state():
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def save_state(st):
    STATE.write_text(json.dumps(st, indent=1))


# ------------------------------------------------------------------ steps

def tools():
    """Copy the bundled driver files to a fixed place (needed again later for removal)."""
    src = RES / "libusb-win32"
    if src.exists() and not (TOOLS / "libusb-win32").exists():
        shutil.copytree(src, TOOLS / "libusb-win32")
    if (RES / "driver.ps1").exists():
        TOOLS.mkdir(parents=True, exist_ok=True)
        shutil.copy(RES / "driver.ps1", TOOLS / "driver.ps1")
    return TOOLS


NO_WINDOW = 0x08000000 if os.name == "nt" else 0  # child gets its own hidden console, never shares ours


def run_driver(action, admin):
    import subprocess
    t = tools()
    logf = APP / f"driver-{action}.log"
    logf.unlink(missing_ok=True)
    ps1, lib = t / "driver.ps1", t / "libusb-win32"
    app = sys.executable if getattr(sys, "frozen", False) else ""
    if admin:
        say("Windows will ask for admin permission: click Yes.")
        inner = (f"-NoProfile -ExecutionPolicy Bypass -File \"{ps1}\" -Action {action} "
                 f"-Tools \"{lib}\" -Log \"{logf}\" -App \"{app}\"").replace("'", "''")
        ps = f"Start-Process powershell -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList '{inner}'"
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], stdin=subprocess.DEVNULL,
                       capture_output=True, creationflags=NO_WINDOW)
    else:
        subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1),
                        "-Action", action, "-Tools", str(lib), "-Log", str(logf)],
                       stdin=subprocess.DEVNULL, capture_output=True, creationflags=NO_WINDOW)
    text = logf.read_text(encoding="utf-8-sig") if logf.exists() else "(no output: admin prompt declined?)"
    for line in text.splitlines():
        say("  " + line)
    if "FAILED" in text or not logf.exists():
        raise RuntimeError(f"driver {action} did not finish")


def libusb_dll():
    arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "amd64"
    return tools() / "libusb-win32" / "bin" / arch / "libusb0.dll"


class UsbMux:
    """Our own usbmuxd for the duration of a step, in a separate hidden helper process.
    All USB/driver-DLL work happens there, so nothing it does can take this window down."""

    def __enter__(self):
        import subprocess
        status = APP / "mux-status.json"
        status.unlink(missing_ok=True)
        kill_old_helpers()
        cmd = [sys.executable, "--mux"] if getattr(sys, "frozen", False) else [sys.executable, __file__, "--mux"]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
        t0 = time.time()
        st = None
        while time.time() - t0 < 20:
            if status.exists():
                try:
                    st = json.loads(status.read_text())
                    break
                except Exception:
                    pass
            if self.proc.poll() is not None:
                break
            time.sleep(0.3)
        log_tail = (APP / "mux.log").read_text(encoding="utf-8", errors="replace").splitlines()[-25:] \
            if (APP / "mux.log").exists() else []
        if _logf:
            _logf.write("".join(f"  [mux] {x}\n" for x in log_tail))
        if not st or not st.get("ok"):
            self.__exit__()
            raise RuntimeError((st or {}).get("error") or f"USB helper stopped (exit {self.proc.poll()})")
        say(f"iPhone on USB via filter driver: {st['serial'][:8]}... ({st['config']}), mux v{st['version']}")
        self.serial = st["serial"]
        self.addr = f"127.0.0.1:{MUX_PORT}"
        return self

    def __exit__(self, *a):
        # the onefile exe is a launcher + a child: kill the whole tree so the port is free next time
        try:
            if os.name == "nt":
                import subprocess
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)], capture_output=True,
                               stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
            else:
                self.proc.terminate()
            self.proc.wait(5)
        except Exception:
            pass


def kill_old_helpers():
    """A helper left over from an earlier run would hold the port."""
    if os.name != "nt":
        return
    import subprocess
    exe = Path(sys.executable).stem if getattr(sys, "frozen", False) else "kg_"
    ps = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*" + exe + "*--mux*' } | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True,
                   stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)


def mux_helper():
    """--mux: run the USB multiplexor until killed. Reports readiness in mux-status.json."""
    import logging
    status = APP / "mux-status.json"
    log_f = APP / "mux.log"
    if log_f.exists() and log_f.stat().st_size > 2_000_000:  # keep earlier runs, but not forever
        log_f.replace(APP / "mux.old.log")
    logging.basicConfig(filename=str(log_f), filemode="a", level=logging.DEBUG,
                        format="%(asctime)s %(name)s %(message)s")
    import faulthandler
    fh = open(APP / "mux-crash.log", "w")
    faulthandler.enable(file=fh, all_threads=True)
    try:
        t = kgmux.UsbTransport(dll_path=libusb_dll())
        dev = kgmux.MuxDevice(t)
        dev.start()
        kgmux.MuxServer(dev, PAIR_DIR, port=MUX_PORT).start()
        status.write_text(json.dumps({"ok": True, "serial": dev.serial, "config": t.config_info, "version": dev.version}))
        while dev.alive:
            time.sleep(1)
    except Exception as e:
        logging.exception("helper failed")
        status.write_text(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}))


async def step_check():
    say("== 1. Check ==")
    run_driver("status", admin=False)
    try:
        with UsbMux():
            say("USB path: OK")
    except Exception as e:
        say(f"USB path not ready yet: {e}")


async def step_driver_install():
    say("== 2. Install USB driver ==")
    run_driver("install", admin=True)
    time.sleep(3)


async def step_pair():
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service
    say("== 3. Pair (USB) ==")
    PAIR_DIR.mkdir(parents=True, exist_ok=True)
    with UsbMux() as mux:
        say("Tap 'Trust' on the iPhone and enter its passcode (you have 2 minutes).")
        lockdown = await create_using_usbmux(serial=mux.serial, autopair=True, pair_timeout=120,
                                             pairing_records_cache_folder=PAIR_DIR, usbmux_address=mux.addr)
        async with lockdown:
            await lockdown.set_enable_wifi_connections(True)
            say("Wi-Fi sync: ON")
            info = {"udid": lockdown.udid, "name": lockdown.all_values.get("DeviceName"),
                    "ios": lockdown.product_version, "wifi_mac": lockdown.all_values.get("WiFiAddress")}
            say(f"Paired: {info['name']}  iOS {info['ios']}")
            async with Mobilebackup2Service(lockdown) as bk:
                already = await bk.get_will_encrypt()
                if already:
                    say("Backup encryption was already ON. Use that existing backup password when scanning.")
                else:
                    pw = ask_password("Choose a backup password (keep it, you'll need it later):")
                    if not pw:
                        raise RuntimeError("Empty password")
                    say("Turning on backup encryption. Keep the iPhone UNLOCKED; it may ask for its passcode.")
                    for attempt in range(24):  # up to ~2 minutes
                        try:
                            with tempfile.TemporaryDirectory() as tmp:
                                await bk.change_password(backup_directory=tmp, new=pw)
                            break
                        except Exception as e:
                            if "208" not in str(e) and "locked" not in str(e).lower():
                                raise
                            if attempt == 0:
                                say("The iPhone is locked: unlock it and keep the screen on. Waiting…")
                            await asyncio.sleep(5)
                    else:
                        raise RuntimeError("The iPhone stayed locked. Unlock it and press 3 again.")
                    say("Backup encryption: ON")
    st = state()
    st.update(info, paired_at=int(time.time()))
    save_state(st)
    say(f"Pair record saved: {sorted(p.name for p in PAIR_DIR.glob('*.plist'))}")
    say("Next: step 5 removes the USB driver (optional), then unplug and run step 4.")


async def step_scan():
    from pymobiledevice3.lockdown import create_using_mobdev2
    from pymobiledevice3.services.mobilebackup2 import BackupSelection, Mobilebackup2Service
    say("== 4. Scan over Wi-Fi (no Apple software) ==")
    st = state()
    if not st.get("udid"):
        raise RuntimeError("Pair first (step 3).")
    say("Looking for the iPhone on Wi-Fi (Bonjour). If Windows asks about the firewall, click Allow.")
    lockdown = None
    for attempt in range(3):
        try:
            lockdown = await create_using_mobdev2(udid=st["udid"], pair_records=PAIR_DIR, timeout=10)
            break
        except Exception as e:
            say(f"  try {attempt + 1}: not found yet ({type(e).__name__})")
    if lockdown is None:
        raise RuntimeError("iPhone not found on Wi-Fi. Keep it unlocked, on the same Wi-Fi as this PC, and try again.")
    say(f"Found the iPhone on Wi-Fi at {getattr(lockdown, 'hostname', '?')} (no IP was set).")
    pw = os.environ.get("IOS_BACKUP_PASSWORD") or ask_password("Backup password of this iPhone:")
    kg_ios.PASSWORD = pw
    work = Path(tempfile.mkdtemp(prefix="bk-", dir=str(APP)))
    t0 = time.time()
    try:
        async with lockdown:
            async with Mobilebackup2Service(lockdown) as bk:
                last = [-10]

                def progress(p):
                    if p - last[0] >= 10:
                        last[0] = p
                        say(f"  backup {p:.0f}%")
                keep = Mobilebackup2Service.selection_filter_callback(BackupSelection.WHATSAPP.rules())
                try:
                    await bk.backup(full=True, backup_directory=work, filter_callback=keep, progress_callback=progress)
                except Exception as e:
                    if "208" in str(e) or "locked" in str(e).lower():
                        raise RuntimeError("The iPhone refused the backup because it is locked. "
                                           "Unlock it once and press 4 again (we'll learn if night scans need this).")
                    raise
        say(f"Backup done in {int(time.time() - t0)} s.")
        with tempfile.TemporaryDirectory(dir=str(APP)) as tmp:
            db = kg_ios.extract_whatsapp(work / st["udid"], tmp)
            summarize(db)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    st["last_scan"] = int(time.time())
    save_state(st)


async def step_driver_remove():
    say("== 5. Remove USB driver ==")
    run_driver("remove", admin=True)


def rules_path():
    for p in (RES / "rules.yml", Path(__file__).resolve().parent.parent / "rules.yml"):
        if p.exists():
            return p
    raise RuntimeError("rules.yml not bundled")


def summarize(db, hours=24 * 7):
    msgs, chats, _ = kg_ios.read_messages(db, 0, time.time() - hours * 3600)
    all_msgs, _, _ = kg_ios.read_messages(db, 0)
    groups = {m["chatId"] for m in msgs if m["isGroup"]}
    privates = {m["chatId"] for m in msgs if not m["isGroup"]}
    c = Counter((m["isGroup"], m["fromMe"]) for m in msgs)
    say("WhatsApp read OK:")
    say(f"  chats in database: {len(chats)}, text messages in total: {len(all_msgs)}")
    if all_msgs:
        say(f"  newest message overall: {time.strftime('%Y-%m-%d %H:%M', time.localtime(max(m['ts'] for m in all_msgs)))}")
    say(f"  last 7 days: {len(msgs)} text messages in {len(groups)} groups and {len(privates)} private chats")
    say(f"    private: {c[(False, False)]} received, {c[(False, True)]} sent")
    say(f"    groups:  {c[(True, False)]} received, {c[(True, True)]} sent")
    check_rules(msgs)
    return msgs


def check_rules(msgs):
    """The data part: the same rules as Kids Guard. Only flagged messages are shown."""
    rules = kg_rules.load_rules(rules_path())
    alerts = []
    for m in msgs:
        r = kg_rules.evaluate(rules, m["text"])
        if r["alert"]:
            alerts.append((m, r))
    say("")
    say(f"== Safety check (rules: {len(rules['cats'])} categories, last 7 days) ==")
    if not alerts:
        say("  No alerts. Nothing matched the rules.")
    icon = {"high": "RED", "medium": "ORANGE", "low": "YELLOW"}
    for m, r in alerts:
        where = f"{m['chatName']} ({'group' if m['isGroup'] else 'private'})"
        who = "Kid wrote" if m["fromMe"] else f"{m['sender'] or 'Someone'} wrote"
        snip = m["text"] if len(m["text"]) <= 160 else m["text"][:160] + "…"
        cats = ", ".join(f"{h['label']} (\"{h['kw']}\")" for h in r["hits"])
        say(f"  [{icon.get(r['severity'], '?')}] {time.strftime('%d/%m %H:%M', time.localtime(m['ts']))}  {where}")
        say(f"      {who}: {snip}")
        say(f"      matched: {cats}")
    sev = Counter(r["severity"] for _, r in alerts)
    say(f"  Summary: {len(alerts)} alerts ({sev['high']} high, {sev['medium']} medium, {sev['low']} low) "
        f"in {len(msgs)} messages.")
    return alerts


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
                        [(1, 1, 0, 'hi', now), (2, 1, 1, 'hey', now), (3, 2, 0, 'everyone hates you', now)])
        con.commit(); con.close()
        msgs = summarize(db)
        assert len(msgs) == 3 and sum(m["fromMe"] for m in msgs) == 1 and sum(m["isGroup"] for m in msgs) == 1
        assert len(check_rules(msgs)) == 1, "rules did not flag the bullying line"
    # the mux against a simulated iPhone, through pymobiledevice3
    from fake_device import FakeTransport
    from pymobiledevice3 import usbmux
    dev = kgmux.MuxDevice(FakeTransport())
    dev.start(timeout=3)
    srv = kgmux.MuxServer(dev, Path(tempfile.mkdtemp()), port=0).start()

    async def tunnel():
        addr = f"127.0.0.1:{srv.port}"
        d = (await usbmux.list_devices(usbmux_address=addr))[0]
        sock = await d.connect(62078, usbmux_address=addr)
        loop = asyncio.get_running_loop()
        await loop.sock_sendall(sock, b"hello" * 5000)
        got = b""
        while len(got) < 25000:
            got += await asyncio.wait_for(loop.sock_recv(sock, 65536), 10)
        sock.close()
        return got
    assert asyncio.run(tunnel()) == b"HELLO" * 5000
    srv.close(); dev.stop()
    say("mux tunnel OK")
    if (RES / "libusb-win32" / "bin" / "libusb0.cat").exists():
        say("driver files bundled OK")
    import usb.backend.libusb0  # noqa: F401  (bundled)
    # everything pairing and the Wi-Fi scan import must be in the exe
    from pymobiledevice3.lockdown import create_using_usbmux, create_using_mobdev2  # noqa: F401
    from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service, BackupSelection  # noqa: F401
    from iphone_backup_decrypt import EncryptedBackup  # noqa: F401

    async def bonjour():
        try:
            await create_using_mobdev2(pair_records=Path(tempfile.mkdtemp()), timeout=1)
        except ImportError:
            raise
        except Exception as e:
            return type(e).__name__
    say(f"Wi-Fi lookup runs: {asyncio.run(bonjour())}")
    try:
        with UsbMux():
            pass
    except RuntimeError as e:
        say(f"USB helper process reports cleanly: {e}")
    if os.name == "nt":
        run_driver("status", admin=False)  # read-only PowerShell check
        be = usb.backend.libusb0.get_backend(find_library=lambda _: str(libusb_dll()))
        say(f"libusb0.dll loads: {be is not None}")
    say("SELFTEST OK")


# ------------------------------------------------------------------ menu

def ask_password(prompt):
    if GUI:
        return GUI.ask_password(prompt)
    import getpass
    return getpass.getpass(prompt + " ")


STEPS = [
    ("1  Check", "How Windows sees the iPhone", "step_check"),
    ("2  Install USB driver", "Admin prompt. Phone plugged in and unlocked", "step_driver_install"),
    ("3  Pair (USB)", "Tap Trust on the phone", "step_pair"),
    ("4  Scan over Wi-Fi", "Unplug the phone first", "step_scan"),
    ("5  Remove USB driver", "Undoes step 2", "step_driver_remove"),
]


class Window:
    def __init__(self):
        import queue
        import threading
        import tkinter as tk
        from tkinter import scrolledtext
        self.tk, self.q, self.threading = tk, queue.Queue(), threading
        self.root = root = tk.Tk()
        root.title("Kids Guard probe")
        root.geometry("900x560")
        left = tk.Frame(root, padx=10, pady=10)
        left.pack(side="left", fill="y")
        tk.Label(left, text="Kids Guard probe", font=("Segoe UI", 14, "bold")).pack(anchor="w")
        tk.Label(left, text="No Apple software needed", fg="#666").pack(anchor="w", pady=(0, 10))
        self.buttons = []
        for title, hint, fn in STEPS:
            b = tk.Button(left, text=title, width=24, anchor="w", command=lambda f=fn, t=title: self.run(f, t))
            b.pack(anchor="w", pady=(6, 0))
            tk.Label(left, text=hint, fg="#666", font=("Segoe UI", 8)).pack(anchor="w")
            self.buttons.append(b)
        tk.Button(left, text="Open report file", width=24, anchor="w",
                  command=lambda: os.startfile(str(REPORT)) if os.name == "nt" else None).pack(anchor="w", pady=(18, 0))
        self.status = tk.Label(left, text="Ready", fg="#0a0")
        self.status.pack(anchor="w", pady=(12, 0))
        self.log = scrolledtext.ScrolledText(root, font=("Consolas", 9), wrap="word")
        self.log.pack(side="right", fill="both", expand=True)
        root.after(100, self.drain)

    def post(self, msg):
        self.q.put(("log", msg))

    def drain(self):
        while not self.q.empty():
            kind, val = self.q.get()
            if kind == "log":
                self.log.insert("end", val + "\n")
                self.log.see("end")
            elif kind == "pw":
                prompt, box = val
                from tkinter import simpledialog
                box["value"] = simpledialog.askstring("Kids Guard probe", prompt, show="*", parent=self.root)
                box["event"].set()
            elif kind == "done":
                for b in self.buttons:
                    b.config(state="normal")
                self.status.config(text=val, fg="#0a0" if val.startswith("Done") else "#c00")
        self.root.after(100, self.drain)

    def ask_password(self, prompt):
        box = {"event": self.threading.Event(), "value": None}
        self.q.put(("pw", (prompt, box)))
        box["event"].wait()
        if not box["value"]:
            raise RuntimeError("No password entered")
        return box["value"]

    def run(self, fn, title):
        for b in self.buttons:
            b.config(state="disabled")
        self.status.config(text=f"Running: {title}…", fg="#06c")

        def work():
            t0 = time.time()
            result = "Done"
            try:
                asyncio.run(globals()[fn]())
            except BaseException as e:
                say(f"FAILED: {type(e).__name__}: {e}")
                if _logf:
                    _logf.write(traceback.format_exc())
                result = "Failed (see log)"
            say(f"(step took {time.time() - t0:.0f} s)")
            save_report()
            self.q.put(("done", f"{result}: {title}"))
        self.threading.Thread(target=work, daemon=True).start()


def main():
    global GUI
    if "--selftest" in sys.argv:
        selftest()
        return
    if "--mux" in sys.argv:
        mux_helper()
        return
    if "--guitest" in sys.argv:  # CI: open the window, run a step, screenshot, close
        GUI = Window()
        say("GUI test: Plug in the iPhone, unlock it, and start with 1.")
        GUI.run("step_check", STEPS[0][0])

        def shot():
            try:
                from PIL import ImageGrab
                GUI.root.update()
                x, y = GUI.root.winfo_rootx(), GUI.root.winfo_rooty()
                ImageGrab.grab((x, y, x + GUI.root.winfo_width(), y + GUI.root.winfo_height())).save("gui.png")
            except Exception as e:
                print("screenshot failed", e)
            GUI.root.destroy()
        GUI.root.after(12000, shot)
        GUI.root.mainloop()
        print("GUITEST OK")
        return
    open_log()
    GUI = Window()
    say(f"Log file: {REPORT}")
    say("Plug in the iPhone, unlock it, and start with 1.")
    GUI.root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except BaseException as e:
        say(f"CRASH: {type(e).__name__}: {e}")
        if _logf:
            _logf.write(traceback.format_exc())
        if "--selftest" in sys.argv:
            traceback.print_exc()
            sys.exit(1)

