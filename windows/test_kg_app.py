"""Tests for the all-in-one app: store, rules editor, the check (rules / AI), schedule, web API."""
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

TMP = tempfile.mkdtemp()
os.environ["LOCALAPPDATA"] = TMP
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ios"))
import kg_app  # noqa: E402
import kg_ai  # noqa: E402
import kg_ios  # noqa: E402
from kg_store import Store  # noqa: E402


def make_db(path, rows):
    con = sqlite3.connect(path)
    con.executescript("""
      CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT, ZSESSIONTYPE INT);
      CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INT, ZISFROMME INT, ZTEXT TEXT, ZMESSAGEDATE REAL);
      INSERT INTO ZWACHATSESSION VALUES (1,'111@s.whatsapp.net','Dana',0),(2,'222@g.us','Class 7B',1),
                                        (3,'333@s.whatsapp.net',NULL,0);
    """)
    now = time.time() - kg_ios.APPLE_EPOCH
    con.executemany("INSERT INTO ZWAMESSAGE VALUES (?,?,?,?,?)", [(pk, c, me, t, now) for pk, c, me, t in rows])
    con.commit()
    con.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        kg_app.STORE = Store(self.dir / "data", kg_app.P.rules_path())
        self.db = self.dir / "ChatStorage.sqlite"
        make_db(self.db, [(1, 1, 0, "hi"), (2, 1, 1, "hey"), (3, 2, 0, "everyone hates you"), (4, 2, 1, "lol stop")])
        self.pid = kg_app.STORE.save_phone({"udid": "u1", "kid": "Or", "password": "secret"})


class TestStore(Base):
    def test_phone_password_sealed(self):
        raw = json.loads((self.dir / "data" / "phones.json").read_text())
        self.assertNotIn("secret", json.dumps(raw))
        self.assertEqual(kg_app.STORE.phone(self.pid, reveal=True)["password"], "secret")
        self.assertIs(kg_app.STORE.phone(self.pid)["password"], True)

    def test_settings_validation_and_secret(self):
        s = kg_app.STORE.update_settings({"scan_time": "03:15", "engine": "ai", "ai_key": "k-123", "bogus": 1})
        self.assertEqual((s["scan_time"], s["engine"], s["ai_key"]), ("03:15", "ai", "set"))
        self.assertEqual(kg_app.STORE.settings(reveal=True)["ai_key"], "k-123")
        kg_app.STORE.update_settings({"ai_key": "set"})  # placeholder keeps it
        self.assertEqual(kg_app.STORE.settings(reveal=True)["ai_key"], "k-123")
        with self.assertRaises(ValueError):
            kg_app.STORE.update_settings({"scan_time": "25:00"})

    def test_rules_edit(self):
        st = kg_app.STORE
        st.edit_rules({"action": "add_keyword", "category": "bullying", "keyword": "  you stink "})
        st.edit_rules({"action": "add_category", "label": "Gambling", "severity": "high", "keywords": ["casino", "bet"]})
        cats = {c["id"]: c for c in st.describe_rules()}
        self.assertIn({"kw": "you stink", "custom": True}, cats["bullying"]["keywords"])
        self.assertTrue(cats["my_gambling"]["custom"])
        with self.assertRaises(ValueError):
            st.edit_rules({"action": "remove_keyword", "category": "bullying", "keyword": "loser"})
        with self.assertRaises(ValueError):
            st.edit_rules({"action": "add_keyword", "category": "bullying", "keyword": "LOSER"})
        st.edit_rules({"action": "remove_category", "category": "my_gambling"})
        self.assertNotIn("my_gambling", {c["id"] for c in st.describe_rules()})


class TestCheck(Base):
    def test_rules_only(self):
        s = kg_app.process(kg_app.STORE.phone(self.pid), self.db)
        self.assertEqual((s["messages"], s["alerts"], s["group_in"], s["private_out"]), (4, 1, 1, 1))
        ev = kg_app.STORE.events(kind="alert")[0]
        self.assertEqual((ev["severity"], ev["chat"], ev["isGroup"], ev["kid"]), ("medium", "Class 7B", True, "Or"))
        self.assertEqual(ev["source"], "rule")
        # second scan: nothing new
        s2 = kg_app.process(kg_app.STORE.phone(self.pid), self.db)
        self.assertEqual(s2["messages"], 0)

    def test_new_contact_plus_low_word_alerts(self):
        kg_app.process(kg_app.STORE.phone(self.pid), self.db)  # learns chats 1-3 exist
        con = sqlite3.connect(self.db)
        con.execute("INSERT INTO ZWACHATSESSION VALUES (4,'444@s.whatsapp.net','Stranger',0)")
        con.execute("INSERT INTO ZWAMESSAGE VALUES (5,4,0,'what is your password',?)", (time.time() - kg_ios.APPLE_EPOCH,))
        con.commit(); con.close()
        s = kg_app.process(kg_app.STORE.phone(self.pid), self.db)
        self.assertEqual(s["alerts"], 1)

    def test_rules_plus_ai_dismisses_false_alarm(self):
        kg_app.STORE.update_settings({"engine": "rules+ai", "ai_key": "k"})
        with mock.patch.object(kg_ai, "ask", return_value='{"results":[{"i":2,"risky":false,"severity":"low","reason":"joke"}]}') as a:
            s = kg_app.process(kg_app.STORE.phone(self.pid), self.db)
        self.assertEqual((s["alerts"], s["dismissed"]), (0, 1))
        prompt = a.call_args[0][3]
        self.assertIn("everyone hates you", prompt)
        self.assertNotIn("lol stop", prompt)  # only the flagged message (+ earlier lines) goes out

    def test_ai_reads_all_and_finds_more(self):
        kg_app.STORE.update_settings({"engine": "ai", "ai_key": "k", "ai_provider": "claude"})
        reply = '{"results":[{"i":0,"risky":true,"severity":"high","category":"Grooming","reason":"stranger asks"}]}'
        with mock.patch.object(kg_ai, "ask", return_value=reply) as a:
            s = kg_app.process(kg_app.STORE.phone(self.pid), self.db)
        self.assertEqual(s["alerts"], 2)  # AI hit + rules safety net
        self.assertIn("lol stop", a.call_args[0][3])
        top = [e for e in kg_app.STORE.events(kind="alert") if e["severity"] == "high"][0]
        self.assertEqual((top["text"], top["ai"], top["source"]), ("hi", "stranger asks", "ai"))
        other = [e for e in kg_app.STORE.events(kind="alert") if e["severity"] != "high"][0]
        self.assertEqual(other["source"], "rule")

    def test_ai_failure_falls_back_to_rules(self):
        kg_app.STORE.update_settings({"engine": "rules+ai", "ai_key": "k"})
        with mock.patch.object(kg_ai, "ask", side_effect=OSError("down")):
            s = kg_app.process(kg_app.STORE.phone(self.pid), self.db)
        self.assertEqual(s["alerts"], 1)
        self.assertIn("down", s["ai_error"])

    def test_providers_request_shape(self):
        seen = []

        def fake_post(url, headers, body, timeout=60):
            seen.append((url, headers, body))
            if "googleapis" in url:
                return {"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]}
            if "anthropic" in url:
                return {"content": [{"type": "text", "text": '```json\n{"ok": true}\n```'}]}
            return {"choices": [{"message": {"content": '{"ok": true}'}}]}
        with mock.patch.object(kg_ai, "_post", fake_post):
            for p in ("gemini", "claude", "openai"):
                self.assertTrue(kg_ai.test_key(p, "KEY", ""))
        self.assertIn("gemini-flash-latest", seen[0][0])
        self.assertEqual(seen[1][2]["model"], "claude-haiku-5-5")
        self.assertEqual(seen[2][1]["authorization"], "Bearer KEY")


class TestSchedule(Base):
    def test_nightly_then_retry(self):
        kg_app.STORE.update_settings({"scan_time": "02:30"})
        lt = time.localtime()
        at = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 2, 31, 0, 0, 0, -1))
        added = []
        with mock.patch.object(kg_app.JOBS, "add", lambda *a, **k: added.append(a[0]) or True):
            state = {"last_run": at - 3600}
            self.assertEqual(kg_app.scheduler_tick(state, now=at), [self.pid])
            self.assertEqual(kg_app.scheduler_tick(state, now=at + 60), [])  # once per night
            kg_app.STORE.update_phone(self.pid, retry_at=at + 1800)
            self.assertEqual(kg_app.scheduler_tick(state, now=at + 1801), [self.pid])
        self.assertEqual(len(added), 2)
        self.assertGreater(kg_app.next_scan_at(now=at), at)


class TestTopics(Base):
    def test_off_raise_locked(self):
        st = kg_app.STORE
        self.assertEqual(len(st.topics()), 17)
        st.update_settings({"topics": {"bullying": "off"}})
        s = kg_app.process(st.phone(self.pid), self.db)
        self.assertEqual(s["alerts"], 0)  # "everyone hates you" ignored
        with self.assertRaises(ValueError):
            st.update_settings({"topics": {"self_harm": "off"}})
        st.update_settings({"topics": {"bullying": "high", "language": "high"}})
        self.assertEqual(next(t for t in st.topics() if t["id"] == "bullying")["level"], "high")
        r = st.compiled_rules()
        self.assertEqual(next(c for c in r["cats"] if c["id"] == "curses")["severity"], "high")
        st.update_settings({"topics": {"bullying": "medium"}})  # back to default: stored change removed
        self.assertNotIn("bullying", st.settings()["topics"])

    def test_late_night_and_strangers(self):
        st = kg_app.STORE
        con = sqlite3.connect(self.db)
        lt = time.localtime()
        night = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 2, 0, 0, 0, 0, -1))
        con.execute("INSERT INTO ZWAMESSAGE VALUES (9,1,1,'u up?',?)", (night - kg_ios.APPLE_EPOCH,))
        con.commit(); con.close()
        st.update_settings({"topics": {"late_night": "medium"}})
        kg_app.process(st.phone(self.pid), self.db, now=night + 3600)
        labels = [c["label"] for e in st.events(kind="alert") for c in e["categories"]]
        self.assertIn("Late-night chat", labels)
        st.update_settings({"topics": {"strangers": "off"}})
        self.assertIsNone(st.compiled_rules()["new_contact_severity"])

    def test_ai_gets_topics(self):
        st = kg_app.STORE
        st.update_settings({"engine": "ai", "ai_key": "k", "topics": {"gambling": "off", "porn": "high"}})
        with mock.patch.object(kg_ai, "ask", return_value='{"results": []}') as a:
            kg_app.process(st.phone(self.pid), self.db)
        prompt = a.call_args[0][3]
        self.assertIn("Pornography / sexual content (urgent)", prompt)
        self.assertIn("Do NOT flag: Gambling / betting", prompt)


class TestCheckin(Base):
    def test_locked_phone_beeps_twice_then_skipped(self):
        import asyncio
        calls = {"n": 0}

        async def locked(*a, **k):
            calls["n"] += 1
            raise RuntimeError("locked")

        real_sleep = asyncio.sleep

        async def fast_sleep(_):
            await real_sleep(0)
        sent = []
        t = [1000.0]
        with mock.patch.object(kg_app, "_backup", locked), mock.patch.object(kg_app.asyncio, "sleep", fast_sleep), \
                mock.patch.object(kg_app, "telegram", lambda text, settings=None: sent.append(text)), \
                mock.patch.object(kg_app, "pc_alert", lambda *a: None), \
                mock.patch.object(kg_app.time, "time", lambda: t.__setitem__(0, t[0] + 7) or t[0]):
            with self.assertRaises(RuntimeError):
                asyncio.run(kg_app.scan_phone(self.pid, wait=3000, checkin=True))
        self.assertGreater(calls["n"], 2)
        kinds = [e["kind"] for e in kg_app.STORE.events()]
        self.assertEqual(kinds.count("checkin"), 2)  # beep + one reminder
        self.assertEqual(kg_app.STORE.phone(self.pid)["last"]["code"], "skipped_locked")
        self.assertTrue(any("skipped" in x for x in sent))

    def test_stats(self):
        kg_app.process(kg_app.STORE.phone(self.pid), self.db)
        st = kg_app.stats(14)
        today = st["days"][-1]
        self.assertEqual(st["phones"][self.pid]["days"][today]["medium"], 1)
        self.assertEqual(st["phones"][self.pid]["days"][today]["messages"], 4)
        self.assertEqual((st["week"]["alerts"], st["week"]["messages"]), (1, 4))


class TestApi(Base):
    @classmethod
    def setUpClass(cls):
        cls.srv = kg_app.serve(0)
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def call(self, path, body=None, headers=None):
        h = {"content-type": "application/json", "x-kg": "1"} if body is not None else {}
        h.update(headers or {})
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode() if body is not None else None,
                                     headers=h, method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read()) if "json" in r.headers["content-type"] else r.read()
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_page_status_events(self):
        code, page = self.call("/")
        self.assertEqual(code, 200)
        self.assertIn(b"Kids Guard", page)
        code, st = self.call("/api/status")
        self.assertEqual(st["phones"][0]["kid"], "Or")
        self.assertNotIn("secret", json.dumps(st))
        kg_app.process(kg_app.STORE.phone(self.pid), self.db)
        self.assertEqual(len(self.call("/api/events?kind=alert")[1]["events"]), 1)

    def test_post_needs_header_and_local_host(self):
        req = urllib.request.Request(self.url + "/api/events/clear", data=b"{}", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req)
        self.assertEqual(e.exception.code, 403)
        code, _ = self.call("/api/status", headers={"host": "evil.example"})
        self.assertEqual(code, 403)

    def test_rename_settings_rules_remove(self):
        self.assertTrue(self.call(f"/api/phones/{self.pid}/rename", {"kid": "Or B"})[1]["ok"])
        self.assertEqual(kg_app.STORE.phone(self.pid)["kid"], "Or B")
        self.assertEqual(self.call("/api/settings", {"engine": "rules+ai"})[1]["settings"]["engine"], "rules+ai")
        self.assertTrue(self.call("/api/rules/edit", {"action": "add_keyword", "category": "drugs", "keyword": "dab"})[1]["ok"])
        self.assertEqual(self.call("/api/settings", {"scan_time": "x"})[0], 400)
        self.assertEqual(len(self.call("/api/topics")[1]["topics"]), 17)
        self.assertEqual(self.call("/api/settings", {"topics": {"self_harm": "off"}})[0], 400)
        self.assertEqual(self.call(f"/api/phones/{self.pid}/password")[1]["password"], "secret")
        self.assertTrue(self.call(f"/api/phones/{self.pid}/remove", {})[1]["ok"])
        self.assertEqual(kg_app.STORE.phones(), [])

    def test_dismiss_keeps_in_log(self):
        kg_app.process(kg_app.STORE.phone(self.pid), self.db)
        alert = self.call("/api/events?kind=alert")[1]["events"][0]
        self.assertTrue(self.call(f"/api/events/{alert['id']}/dismiss", {})[1]["ok"])
        self.assertEqual(self.call("/api/events?kind=alert")[1]["events"], [])
        log = self.call("/api/events?kind=alert&log=1")[1]["events"]
        self.assertTrue(log[0]["dismissed"])
        self.assertEqual(self.call("/api/events/clear", {})[1]["dismissed"], 1)  # the summary
        self.assertEqual(self.call("/api/events")[1]["events"], [])
        self.assertEqual(len(self.call("/api/events?log=1")[1]["events"]), 2)

    def test_edit_name_and_password(self):
        self.assertTrue(self.call(f"/api/phones/{self.pid}/edit", {"kid": "Ori", "password": "new-pw"})[1]["ok"])
        p = kg_app.STORE.phone(self.pid, reveal=True)
        self.assertEqual((p["kid"], p["password"]), ("Ori", "new-pw"))
        self.call(f"/api/phones/{self.pid}/edit", {"kid": "Ori", "password": ""})  # empty keeps it
        self.assertEqual(kg_app.STORE.phone(self.pid, reveal=True)["password"], "new-pw")

    def test_history_and_update_check(self):
        kg_app.STORE.add_history(self.pid, {"ok": True, "secs": 280, "messages": 4, "alerts": 1})
        kg_app.STORE.add_history(self.pid, {"ok": False, "secs": 12, "code": "locked"})
        h = self.call("/api/status")[1]["phones"][0]["history"]
        self.assertEqual([x["ok"] for x in h], [False, True])

        class R:
            def __init__(self, b): self.b = b
            def read(self): return self.b
            def __enter__(self): return self
            def __exit__(self, *a): pass
        rel = {"assets": [{"name": "version.json", "browser_download_url": "u/v"},
                          {"name": "KidsGuard.exe", "browser_download_url": "u/e"}]}
        with mock.patch.object(kg_app, "_gh", lambda url, timeout=20: R(json.dumps(
                rel if "api.github" in url else {"version": "9.0.0", "sha256": "ab"}).encode())):
            u = self.call("/api/update/check", {})[1]["update"]
        self.assertTrue(u["available"])
        self.assertEqual(self.call("/api/status")[1]["update"]["latest"], "9.0.0")
        kg_app.UPDATE.update(available=False, latest=None)

    def test_hebrew_telegram_text(self):
        kg_app.STORE.update_settings({"lang": "he"})
        sent = []
        with mock.patch.object(kg_app, "telegram", lambda text, settings=None: sent.append(text)):
            kg_app.process(kg_app.STORE.phone(self.pid), self.db)
        self.assertIn("בריונות", sent[0])
        kg_app.STORE.update_settings({"lang": "en"})

    def test_import_probe(self):
        probe = kg_app.PROBE_DIR
        (probe / "pair").mkdir(parents=True, exist_ok=True)
        (probe / "probe-state.json").write_text(json.dumps({"udid": "u9", "name": "Or's iPhone", "ios": "16.7"}))
        (probe / "pair" / "u9.plist").write_bytes(b"x")
        self.assertEqual(self.call("/api/status")[1]["probe_found"]["name"], "Or's iPhone")
        self.assertTrue(self.call("/api/phones/import-probe", {"kid": "Or", "password": "p"})[1]["ok"])
        self.assertIsNone(self.call("/api/status")[1]["probe_found"])
        self.assertTrue((kg_app.P.PAIR_DIR / "u9.plist").exists())


class TestJobs(Base):
    def wait_until(self, cond, secs=5):
        t0 = time.time()
        while not cond():
            if time.time() - t0 > secs:
                self.fail("timed out")
            time.sleep(0.02)

    def test_two_phones_scan_at_the_same_time_and_stop(self):
        import asyncio
        p2 = kg_app.STORE.save_phone({"udid": "u2", "kid": "Noa", "password": "pw", "state": "paired"})
        started = []

        async def fake_backup(pid, *a, **k):
            started.append(pid)
            await asyncio.sleep(30)  # "waiting for the passcode"
        jobs = kg_app.Jobs()
        with mock.patch.object(kg_app, "_backup", fake_backup):
            jobs.add(f"Scan {self.pid}", lambda: kg_app.scan_phone(self.pid), phone=self.pid)
            jobs.add(f"Scan {p2}", lambda: kg_app.scan_phone(p2), phone=p2)
            self.wait_until(lambda: len(started) == 2)  # the 2nd one does not wait for the 1st
            self.assertEqual(len(jobs.view()["running"]), 2)
            self.assertTrue(jobs.cancel(p2))
            self.wait_until(lambda: not jobs.busy(p2))
            self.assertTrue(jobs.busy(self.pid))
            self.assertEqual(jobs.view()["last"]["state"], "cancelled")
            ph = kg_app.STORE.phone(p2)
            self.assertEqual((ph["state"], ph["last"]["code"]), ("paired", "cancelled"))
            jobs.cancel(self.pid)
            self.wait_until(lambda: not jobs.busy())

    def test_cancel_waiting_job_and_pairing_runs_alone(self):
        import asyncio
        gate = threading.Event()

        async def slow():
            while not gate.is_set():
                await asyncio.sleep(0.02)
        jobs = kg_app.Jobs()
        jobs.add("Add Oz", slow, phone="new")
        jobs.add(f"Scan {self.pid}", slow, phone=self.pid)
        self.wait_until(lambda: jobs.view()["running"])
        time.sleep(0.2)
        self.assertEqual([j["title"] for j in jobs.view()["running"]], ["Add Oz"])  # the scan waits
        self.assertTrue(jobs.cancel(self.pid))
        self.assertFalse(jobs.busy(self.pid))
        gate.set()
        self.wait_until(lambda: not jobs.busy())

    def test_backup_gives_up_when_no_passcode(self):
        import asyncio
        import contextlib
        from pymobiledevice3.services import mobilebackup2

        class FakeBk:
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def backup(self, **k): await asyncio.sleep(30)

        @contextlib.asynccontextmanager
        async def lockdown():
            yield None

        async def fake_find(phone):
            return lockdown()
        with mock.patch.object(kg_app, "_find", fake_find), mock.patch.object(kg_app, "POLL", 0.02), \
                mock.patch.object(mobilebackup2, "Mobilebackup2Service",
                                  type("S", (), {"__new__": lambda cls, ld: FakeBk(),
                                                 "selection_filter_callback": staticmethod(lambda r: None)})):
            with self.assertRaisesRegex(RuntimeError, "locked"):
                asyncio.run(kg_app._backup(self.pid, kg_app.STORE.phone(self.pid), Path("/tmp"), time.time(), 60,
                                           passcode_wait=0.1))


class TestPairRetry(unittest.TestCase):
    def test_serial_padding_removed(self):
        import kgmux
        import usb.util
        d = mock.Mock(iSerialNumber=3)
        with mock.patch.object(usb.util, "get_string", return_value="00008110001151380000000E" + "\x00" * 16):
            self.assertEqual(kgmux.UsbTransport._serial(d), "00008110-001151380000000E")

    def test_usb_dropped(self):
        from pymobiledevice3.exceptions import MuxException
        self.assertTrue(kg_app._usb_dropped(MuxException("usbmuxd closed the connection.")))
        self.assertFalse(kg_app._usb_dropped(RuntimeError("This iPhone already has a backup password")))


if __name__ == "__main__":
    unittest.main()

