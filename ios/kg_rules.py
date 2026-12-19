"""Python port of src/rules.js (same rules.yml), for the Windows app.
Alert if: any high, any medium, or two+ low hits ("new contact" counts as low)."""
import re
import unicodedata

import yaml

RANK = {"low": 1, "medium": 2, "high": 3}


def normalize(text):
    t = str(text or "").lower()
    t = re.sub(r"[\u0591-\u05C7]", "", t)  # Hebrew niqqud
    t = t.replace("\u2019", "'").replace("`", "'")
    return re.sub(r"\s+", " ", t).strip()


def compile_rules(doc, custom=None):
    custom = custom or {"keywords": {}, "categories": {}}
    cats = []
    items = dict(doc.get("categories") or {})
    for cid, c in (custom.get("categories") or {}).items():
        items.setdefault(cid, c)
    for cid, c in items.items():
        kws = list(c.get("keywords") or []) + list((custom.get("keywords") or {}).get(cid, []))
        matchers = []
        for kw in kws:
            k = normalize(kw)
            if not k:
                continue
            if k.isascii():  # whole word
                rx = re.compile(r"(^|[^a-z0-9])" + re.escape(k) + r"($|[^a-z0-9])")
            else:  # Hebrew etc.: substring
                rx = re.compile(re.escape(k))
            matchers.append((str(kw), rx))
        cats.append({"id": cid, "label": c.get("label", cid), "label_he": c.get("label_he") or c.get("label", cid),
                     "severity": c.get("severity", "medium"),
                     "matchers": matchers})
    return {"cats": cats, "new_contact_severity": doc.get("new_contact_severity", "low")}


def load_rules(path, custom=None):
    with open(path, encoding="utf-8") as f:
        return compile_rules(yaml.safe_load(f), custom)


def evaluate(rules, text, new_contact=False):
    t = normalize(text)
    hits = []
    if t:
        for c in rules["cats"]:
            m = next((kw for kw, rx in c["matchers"] if rx.search(t)), None)
            if m:
                hits.append({"id": c["id"], "label": c["label"], "label_he": c["label_he"], "severity": c["severity"], "kw": m})
    if new_contact:
        hits.append({"id": "new_contact", "label": "New contact", "label_he": "איש קשר חדש", "severity": rules["new_contact_severity"], "kw": None})
    top = max((RANK.get(h["severity"], 0) for h in hits), default=0)
    lows = sum(1 for h in hits if h["severity"] == "low")
    severity = next((k for k, v in RANK.items() if v == top), None)
    return {"alert": top >= RANK["medium"] or lows >= 2, "severity": severity, "hits": hits}
