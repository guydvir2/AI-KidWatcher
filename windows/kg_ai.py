"""Optional AI engine for Kids Guard: Gemini, Claude or OpenAI, with the parent's own API key.

Fails open: if the AI is down or the key is wrong, the word rules still alert.
"""
import json
import urllib.request

DEFAULT_MODEL = {"gemini": "gemini-flash-latest", "claude": "claude-haiku-5-5", "openai": "gpt-5-mini"}
BATCH = 40

INTRO = (
    "You help a parent keep a child safe on WhatsApp. The child knows about this. "
    "Messages may be in Hebrew or English. Judge real risk only: self-harm, grooming or sexual "
    "requests, meeting a stranger, bullying or threats, drugs or alcohol, scams or asking for personal "
    "info or money. Jokes, games, songs and normal friend talk are NOT risky."
)


RETRY_WAIT = (5, 20, 60)  # busy AI (429/500/502/503/504): try again after these seconds


def _post(url, headers, body, timeout=60):
    import time
    import urllib.error
    for i in range(len(RETRY_WAIT) + 1):
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"content-type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or i == len(RETRY_WAIT):
                raise
        except (TimeoutError, urllib.error.URLError):
            if i == len(RETRY_WAIT):
                raise
        time.sleep(RETRY_WAIT[i])


def ask(provider, key, model, prompt):
    """One prompt in, the model's text out."""
    model = model or DEFAULT_MODEL[provider]
    if not key:
        raise RuntimeError("no API key set")
    if provider == "gemini":
        j = _post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                  {"x-goog-api-key": key},
                  {"contents": [{"parts": [{"text": prompt}]}],
                   "generationConfig": {"responseMimeType": "application/json", "temperature": 0}})
        return j["candidates"][0]["content"]["parts"][0]["text"]
    if provider == "claude":
        j = _post("https://api.anthropic.com/v1/messages",
                  {"x-api-key": key, "anthropic-version": "2023-06-01"},
                  {"model": model, "max_tokens": 4000, "messages": [{"role": "user", "content": prompt}]})
        return "".join(b.get("text", "") for b in j["content"] if b.get("type") == "text")
    if provider == "openai":
        j = _post("https://api.openai.com/v1/chat/completions", {"authorization": f"Bearer {key}"},
                  {"model": model, "response_format": {"type": "json_object"},
                   "messages": [{"role": "user", "content": prompt}]})
        return j["choices"][0]["message"]["content"]
    raise ValueError("unknown provider")


def _json(text):
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`")
        t = t[t.find("{"):]
    return json.loads(t[t.find("{"): t.rfind("}") + 1])


def _line(m):
    who = "KID" if m["fromMe"] else (m.get("sender") or "someone")
    return f"{who}: {m['text'][:500]}"


LEVEL_WORD = {"low": "notice", "medium": "alert", "high": "urgent"}


def topics_text(topics):
    if not topics:
        return ""
    on = [f"{t['label']} ({LEVEL_WORD[t['level']]})" for t in topics if t["level"] != "off" and t["id"] != "late_night"]
    off = [t["label"] for t in topics if t["level"] == "off" and t["id"] not in ("late_night", "strangers")]
    txt = "The parent chose what counts as bad. Flag ONLY these topics, with this severity: " + "; ".join(on) + "."
    if off:
        txt += " Do NOT flag: " + "; ".join(off) + "."
    return txt + " Map notice=low, alert=medium, urgent=high."


def review(provider, key, model, items, topics=None):
    """items: [{i, msg, context:[msg...], hits:[...]}]. Returns {i: {risky, severity, category, reason}}.
    Used for both modes: a second opinion on rule hits, or reading every new message."""
    out = {}
    for start in range(0, len(items), BATCH):
        chunk = items[start:start + BATCH]
        parts = [INTRO, topics_text(topics), "",
                 "For each numbered message decide if it is a real risk. Earlier lines are context only.", ""]
        for it in chunk:
            m = it["msg"]
            parts.append(f"#{it['i']} chat \"{m['chatName']}\" ({'group' if m['isGroup'] else 'private'})")
            for c in it.get("context") or []:
                parts.append(f"   before: {_line(c)}")
            if it.get("hits"):
                parts.append(f"   word rules matched: {', '.join(h['label'] for h in it['hits'])}")
            parts.append(f"   MESSAGE: {_line(m)}")
        parts += ["",
                  'Reply with JSON only: {"results": [{"i": <number>, "risky": true|false, '
                  '"severity": "high"|"medium"|"low", "category": "<2-4 words>", "reason": "<max 15 words, English>"}]}',
                  "Include every numbered message."]
        res = _json(ask(provider, key, model, "\n".join(parts)))
        for r in res.get("results") or []:
            try:
                sev = r.get("severity") if r.get("severity") in ("high", "medium", "low") else "medium"
                out[int(r["i"])] = {"risky": bool(r.get("risky")), "severity": sev,
                                    "category": str(r.get("category") or "AI")[:40],
                                    "reason": str(r.get("reason") or "")[:160]}
            except (KeyError, TypeError, ValueError):
                continue
    return out


def test_key(provider, key, model):
    text = ask(provider, key, model, 'Reply with JSON only: {"ok": true}')
    return bool(_json(text).get("ok"))
