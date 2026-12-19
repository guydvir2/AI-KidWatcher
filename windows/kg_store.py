"""Kids Guard app storage: settings, phones, alerts feed, parent's own rules, secrets.

Everything lives in one folder (%LOCALAPPDATA%\\KidsGuard). Secrets (backup passwords, AI keys,
Telegram token) are encrypted with Windows DPAPI, so they only open for this Windows user.
"""
import base64
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path

import kg_rules

_lock = threading.RLock()

DEFAULT_SETTINGS = {
    "scan_time": "20:30",          # daily check-in, local time
    "engine": "rules",             # rules | rules+ai | ai
    "ai_provider": "gemini",       # gemini | claude | openai
    "ai_model": "",                # empty = provider default
    "ai_key": "",                  # secret
    "telegram_token": "",          # secret
    "telegram_chat": "",
    "keep_days": 30,
    "first_scan_days": 7,
    "autostart": False,
    "lang": "en",                  # en | he
    "auto_update": True,           # check GitHub for a new version
    "topics": {},                  # what counts as bad: {topic: off|low|medium|high}, only the parent's changes
}
SECRET_KEYS = {"ai_key", "telegram_token"}


# ------------------------------------------------------------------ secrets

def _dpapi(data, protect):
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]
    buf = ctypes.create_string_buffer(data, len(data))
    src, dst = BLOB(len(data), buf), BLOB()
    fn = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(dst)):
        raise OSError("DPAPI failed")
    out = ctypes.string_at(dst.pbData, dst.cbData)
    ctypes.windll.kernel32.LocalFree(dst.pbData)
    return out


def seal(text):
    if not text:
        return ""
    raw = text.encode()
    if os.name == "nt":
        return "dp:" + base64.b64encode(_dpapi(raw, True)).decode()
    return "b64:" + base64.b64encode(raw).decode()  # tests / non-Windows only


def unseal(blob):
    if not blob:
        return ""
    kind, _, b = blob.partition(":")
    raw = base64.b64decode(b)
    return (_dpapi(raw, False) if kind == "dp" else raw).decode()


# ------------------------------------------------------------------ store

class Store:
    def __init__(self, root, rules_file):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.rules_file = Path(rules_file)
        self.f_settings = self.root / "settings.json"
        self.f_phones = self.root / "phones.json"
        self.f_events = self.root / "events.jsonl"
        self.f_custom = self.root / "rules-custom.json"

    # -- json helpers
    def _read(self, f, default):
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            return default

    def _write(self, f, obj):
        tmp = f.with_suffix(f.suffix + ".tmp")
        tmp.write_text(json.dumps(obj, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, f)

    # -- settings
    def settings(self, reveal=False):
        with _lock:
            s = dict(DEFAULT_SETTINGS, **self._read(self.f_settings, {}))
        for k in SECRET_KEYS:
            s[k] = unseal(s[k]) if reveal else ("set" if s[k] else "")
        return s

    def update_settings(self, changes):
        with _lock:
            s = dict(DEFAULT_SETTINGS, **self._read(self.f_settings, {}))
            for k, v in changes.items():
                if k not in DEFAULT_SETTINGS:
                    continue
                if k in SECRET_KEYS:
                    if v == "set":  # unchanged placeholder from the page
                        continue
                    v = seal(str(v).strip())
                elif k == "scan_time":
                    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(v)):
                        raise ValueError("time must be HH:MM")
                elif k == "engine" and v not in ("rules", "rules+ai", "ai"):
                    raise ValueError("unknown engine")
                elif k == "ai_provider" and v not in ("gemini", "claude", "openai"):
                    raise ValueError("unknown AI provider")
                elif k in ("keep_days", "first_scan_days"):
                    v = max(1, min(365, int(v)))
                elif k in ("autostart", "auto_update"):
                    v = bool(v)
                elif k == "lang" and v not in ("en", "he"):
                    raise ValueError("unknown language")
                elif k == "topics":
                    known = {t["id"]: t for t in self.rules_doc().get("topics") or []}
                    cur = dict(s.get("topics") or {})
                    for tid, lvl in dict(v).items():
                        if tid not in known or lvl not in ("off", "low", "medium", "high"):
                            raise ValueError(f"unknown topic or level: {tid}={lvl}")
                        if lvl == "off" and known[tid].get("locked"):
                            raise ValueError("this topic can't be turned off")
                        if lvl == known[tid].get("default"):
                            cur.pop(tid, None)
                        else:
                            cur[tid] = lvl
                    v = cur
                else:
                    v = str(v).strip()[:200]
                s[k] = v
            self._write(self.f_settings, s)
        return self.settings()

    # -- phones
    def phones(self, reveal=False):
        with _lock:
            ps = self._read(self.f_phones, [])
        out = []
        for p in ps:
            p = dict(p)
            p["password"] = unseal(p.get("password", "")) if reveal else bool(p.get("password"))
            out.append(p)
        return out

    def phone(self, pid, reveal=False):
        return next((p for p in self.phones(reveal) if p["id"] == pid or p.get("udid") == pid), None)

    def save_phone(self, phone):
        """Insert or update by udid. 'password' given in plain text is sealed; True/False keeps the old one."""
        with _lock:
            ps = self._read(self.f_phones, [])
            old = next((p for p in ps if p.get("udid") == phone.get("udid") or p["id"] == phone.get("id")), None)
            rec = dict(old or {"id": uuid.uuid4().hex[:8], "added_at": int(time.time()), "last_pk": 0})
            for k, v in phone.items():
                if k == "password":
                    if isinstance(v, str):
                        rec["password"] = seal(v)
                elif k != "id":
                    rec[k] = v
            if old:
                ps[ps.index(old)] = rec
            else:
                ps.append(rec)
            self._write(self.f_phones, ps)
        return rec["id"]

    def update_phone(self, pid, **fields):
        with _lock:
            ps = self._read(self.f_phones, [])
            for p in ps:
                if p["id"] == pid:
                    if "kid" in fields:
                        fields["kid"] = str(fields["kid"]).strip()[:40] or p.get("kid")
                    p.update(fields)
                    self._write(self.f_phones, ps)
                    return p
        raise KeyError("no such phone")

    def add_history(self, pid, entry, keep=30):
        """One line per scan: {at, ok, secs, messages, alerts, chats, text}."""
        with _lock:
            p = next((p for p in self._read(self.f_phones, []) if p["id"] == pid), None)
            if p is None:
                return
            hist = ([dict(entry, at=int(time.time()))] + (p.get("history") or []))[:keep]
            self.update_phone(pid, history=hist)

    def remove_phone(self, pid):
        with _lock:
            ps = self._read(self.f_phones, [])
            keep = [p for p in ps if p["id"] != pid]
            if len(keep) == len(ps):
                raise KeyError("no such phone")
            self._write(self.f_phones, keep)
            return next(p for p in ps if p["id"] == pid)

    # -- events (alerts feed)
    def add_event(self, e):
        e = dict(e, id=uuid.uuid4().hex[:10], at=int(time.time() * 1000))
        with _lock:
            with open(self.f_events, "a", encoding="utf-8") as f:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
            self._trim()
        return e

    def _trim(self):
        keep_ms = self.settings()["keep_days"] * 86400 * 1000
        lines = self.f_events.read_text(encoding="utf-8").splitlines() if self.f_events.exists() else []
        cut = time.time() * 1000 - keep_ms
        kept = [x for x in lines if x.strip() and json.loads(x).get("at", 0) >= cut][-2000:]
        if len(kept) != len(lines):
            self.f_events.write_text("".join(x + "\n" for x in kept), encoding="utf-8")

    def _all_events(self):
        lines = self.f_events.read_text(encoding="utf-8").splitlines() if self.f_events.exists() else []
        return [json.loads(x) for x in lines if x.strip()]

    def events(self, limit=200, kid=None, kind=None, dismissed=False):
        """dismissed=False: the feed (hidden ones left out). True: the full log."""
        with _lock:
            evs = self._all_events()
        if not dismissed:
            evs = [e for e in evs if not e.get("dismissed")]
        if kid:
            evs = [e for e in evs if e.get("phone") == kid]
        if kind:
            evs = [e for e in evs if e.get("kind") == kind]
        return list(reversed(evs))[:limit]

    def dismiss(self, eid=None):
        """Hide one event (or all, eid=None) from the feed. It stays in the log until keep_days."""
        with _lock:
            evs = self._all_events()
            n = 0
            for e in evs:
                if (eid is None or e["id"] == eid) and not e.get("dismissed"):
                    e["dismissed"] = int(time.time() * 1000)
                    n += 1
            self.f_events.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in evs), encoding="utf-8")
        return n

    def clear_events(self):
        with _lock:
            self.f_events.unlink(missing_ok=True)

    # -- rules (built-in file + parent's own words)
    def rules_doc(self):
        import yaml
        return yaml.safe_load(self.rules_file.read_text(encoding="utf-8"))

    def custom(self):
        c = self._read(self.f_custom, {})
        return {"keywords": c.get("keywords") or {}, "categories": c.get("categories") or {}}

    def topics(self):
        """The parent's list: [{id, label, label_he, level, default, locked}]."""
        chosen = self.settings().get("topics") or {}
        return [dict(t, default=t.get("default", "medium"), locked=bool(t.get("locked")),
                     level=chosen.get(t["id"], t.get("default", "medium")))
                for t in self.rules_doc().get("topics") or []]

    def levels(self):
        """Effective level per topic, only where the parent changed it (else categories keep their own)."""
        return dict(self.settings().get("topics") or {})

    def level(self, topic):
        return next((t["level"] for t in self.topics() if t["id"] == topic), "off")

    def compiled_rules(self):
        return kg_rules.compile_rules(self.rules_doc(), self.custom(), self.levels())

    def describe_rules(self):
        doc, c = self.rules_doc(), self.custom()
        cats = []
        for cid, cat in (doc.get("categories") or {}).items():
            cats.append({"id": cid, "label": cat.get("label", cid), "label_he": cat.get("label_he") or cat.get("label", cid),
                         "severity": cat.get("severity", "medium"), "custom": False,
                         "keywords": [{"kw": k, "custom": False} for k in cat.get("keywords") or []]
                         + [{"kw": k, "custom": True} for k in c["keywords"].get(cid, [])]})
        for cid, cat in c["categories"].items():
            if cid in (doc.get("categories") or {}):
                continue
            cats.append({"id": cid, "label": cat.get("label", cid), "label_he": cat.get("label", cid),
                         "severity": cat.get("severity", "medium"), "custom": True, "keywords": [{"kw": k, "custom": True} for k in cat.get("keywords") or []]})
        return cats

    def edit_rules(self, op):
        """Same operations as the server's editCustom (src/rules.js)."""
        norm = kg_rules.normalize

        def clean(k):
            return re.sub(r"\s+", " ", str(k or "")).strip()[:60]
        with _lock:
            doc, c = self.rules_doc(), self.custom()
            builtin = doc.get("categories") or {}
            a = op.get("action")
            if a in ("add_keyword", "remove_keyword"):
                cid = str(op.get("category") or "")
                if cid not in builtin and cid not in c["categories"]:
                    raise ValueError("unknown category")
                kw = clean(op.get("keyword"))
                if not kw:
                    raise ValueError("empty keyword")
                lst = c["keywords"].setdefault(cid, []) if cid in builtin else c["categories"][cid].setdefault("keywords", [])
                has = [k for k in lst if norm(k) == norm(kw)]
                if a == "add_keyword":
                    if has or any(norm(k) == norm(kw) for k in (builtin.get(cid) or {}).get("keywords") or []):
                        raise ValueError("already in the list")
                    lst.append(kw)
                else:
                    if not has:
                        raise ValueError("only words you added can be removed")
                    lst.remove(has[0])
                    if cid in builtin and not lst:
                        del c["keywords"][cid]
            elif a == "add_category":
                label = clean(op.get("label"))
                if not label:
                    raise ValueError("name is required")
                sev = op.get("severity") if op.get("severity") in ("low", "medium", "high") else "medium"
                slug = re.sub(r"[^a-z0-9\u0590-\u05ff]+", "_", norm(label)).strip("_")[:40] or uuid.uuid4().hex[:6]
                cid = "my_" + slug
                if cid in builtin or cid in c["categories"]:
                    raise ValueError("a category with that name exists")
                kws = list(dict.fromkeys(clean(k) for k in op.get("keywords") or [] if clean(k)))
                c["categories"][cid] = {"label": label, "severity": sev, "keywords": kws}
            elif a == "remove_category":
                cid = str(op.get("category") or "")
                if cid not in c["categories"]:
                    raise ValueError("only categories you added can be removed")
                del c["categories"][cid]
            else:
                raise ValueError("unknown action")
            self._write(self.f_custom, c)
        return c
