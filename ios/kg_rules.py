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


LEVELS = ("off", "low", "medium", "high")


def compile_rules(doc, custom=None, levels=None):
    """levels: the parent's choice per topic ({topic: off|low|medium|high}); a topic not in it keeps
    each category's own severity. 'off' drops the topic's categories."""
    custom = custom or {"keywords": {}, "categories": {}}
    levels = levels or {}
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
        sev = levels.get(c.get("topic")) or c.get("severity", "medium")
        if sev == "off":
            continue
        cats.append({"id": cid, "label": c.get("label", cid), "label_he": c.get("label_he") or c.get("label", cid),
                     "topic": c.get("topic"), "severity": sev,
                     "matchers": matchers})
    nc = levels.get("strangers") or doc.get("new_contact_severity", "low")
    return {"cats": cats, "new_contact_severity": None if nc == "off" else nc}


def load_rules(path, custom=None, levels=None):
    with open(path, encoding="utf-8") as f:
        return compile_rules(yaml.safe_load(f), custom, levels)


def evaluate(rules, text, new_contact=False):
    t = normalize(text)
    hits = []
    if t:
        for c in rules["cats"]:
            m = next((kw for kw, rx in c["matchers"] if rx.search(t)), None)
            if m:
                hits.append({"id": c["id"], "label": c["label"], "label_he": c["label_he"], "severity": c["severity"], "kw": m})
    if new_contact and rules["new_contact_severity"]:
        hits.append({"id": "new_contact", "label": "New contact", "label_he": "איש קשר חדש", "severity": rules["new_contact_severity"], "kw": None})
    return combine(hits)


def combine(hits):
    top = max((RANK.get(h["severity"], 0) for h in hits), default=0)
    lows = sum(1 for h in hits if h["severity"] == "low")
    severity = next((k for k, v in RANK.items() if v == top), None)
    return {"alert": top >= RANK["medium"] or lows >= 2, "severity": severity, "hits": hits}
