// Shared per-person alert logic. Sources (WhatsApp link, iPhone backup) feed messages here.
import fs from 'node:fs';
import path from 'node:path';
import { config } from './config.js';
import { evaluate } from './rules.js';
import { formatAlert } from './notify.js';
import { notify } from './events.js';
import { geminiCheck } from './gemini.js';

export class Processor {
  constructor(kid, getRules, dir) {
    this.kid = kid;
    this.getRules = getRules;
    this.dir = dir;
    this.knownFile = path.join(dir, 'known.json');
    this.known = new Set();      // chat ids seen (no message content)
    this.context = new Map();    // chat id -> last lines (RAM only, for AI)
    this.cooldown = new Map();   // chat|categories -> ts
    this.alertsSent = 0;
    this.lastMessageAt = null;
    fs.mkdirSync(dir, { recursive: true });
    try { for (const j of JSON.parse(fs.readFileSync(this.knownFile, 'utf8'))) this.known.add(j); } catch {}
  }

  addKnown(...ids) {
    let changed = false;
    for (const j of ids) if (j && !this.known.has(j)) { this.known.add(j); changed = true; }
    if (changed) fs.writeFileSync(this.knownFile, JSON.stringify([...this.known]));
  }

  /**
   * m = { chatId, altId?, chatName, isGroup, fromMe, sender, text, ts? (unix s) }
   * Returns true if an alert was sent.
   */
  async handle(m) {
    const text = String(m.text || '').trim();
    if (!text) return false;
    this.lastMessageAt = m.ts ? m.ts * 1000 : Date.now();
    const newContact = !m.isGroup && !m.fromMe && !this.known.has(m.chatId) && !(m.altId && this.known.has(m.altId));
    this.addKnown(m.chatId, m.altId);

    const who = m.fromMe ? this.kid.name : (m.sender || m.chatName);
    const ctx = this.context.get(m.chatId) || [];
    ctx.push(`${who}: ${text.slice(0, 300)}`);
    if (ctx.length > 6) ctx.shift();
    this.context.set(m.chatId, ctx);

    if (config.logMessages) {
      const f = path.join(this.dir, `log-${new Date().toISOString().slice(0, 7)}.jsonl`);
      fs.appendFileSync(f, JSON.stringify({ ...m, text }) + '\n');
    }

    const result = evaluate(this.getRules(), text, { newContact });
    if (!result.alert) return false;

    const key = `${m.chatId}|${result.hits.map((h) => h.id).sort().join(',')}`;
    const now = Date.now();
    if (now - (this.cooldown.get(key) || 0) < config.cooldownMin * 60000) return false;

    let ai = null;
    if (config.gemini.enabled) {
      ai = await geminiCheck({ text, context: ctx.slice(0, -1), hits: result.hits });
      if (ai && !ai.risky && result.severity !== 'high') {
        console.log(`[${this.kid.id}] AI dismissed: ${ai.reason}`);
        return false; // high always alerts
      }
    }
    this.cooldown.set(key, now);
    this.alertsSent++;
    const snip = text.length > config.snippetChars ? text.slice(0, config.snippetChars) + '…' : text;
    await notify({
      kind: 'alert', kid: this.kid, severity: result.severity,
      title: `${this.kid.name}: ${result.hits.map((h) => h.label).join(', ')}`,
      categories: result.hits.map((h) => ({ id: h.id, label: h.label, kw: h.kw })),
      chat: m.chatName, isGroup: !!m.isGroup, fromMe: !!m.fromMe,
      who: m.fromMe ? this.kid.name : (m.sender || 'Someone'), text: snip,
      sentAt: m.ts ? m.ts * 1000 : null, ai: ai ? ai.reason : null,
    }, formatAlert({ kid: this.kid, chatName: m.chatName, isGroup: m.isGroup, fromMe: m.fromMe,
      sender: m.sender, text, result, ai, ts: m.delayed ? m.ts : null }));
    return true;
  }
}
