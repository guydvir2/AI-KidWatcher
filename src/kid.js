// One read-only WhatsApp linked-device session per kid.
// This code NEVER sends messages, read receipts or presence.
import fs from 'node:fs';
import path from 'node:path';
import pino from 'pino';
import QRCode from 'qrcode';
import makeWASocket, {
  Browsers, DisconnectReason, fetchLatestBaileysVersion, getContentType,
  isJidBroadcast, isJidGroup, isJidStatusBroadcast, jidNormalizedUser,
  normalizeMessageContent, useMultiFileAuthState,
} from 'baileys';
import { config } from './config.js';
import { evaluate } from './rules.js';
import { telegram, formatAlert } from './notify.js';
import { geminiCheck } from './gemini.js';

const logger = pino({ level: process.env.LOG_LEVEL || 'warn' });

export function extractText(message) {
  const m = normalizeMessageContent(message);
  if (!m) return '';
  const type = getContentType(m);
  const c = m[type];
  if (type === 'conversation') return m.conversation || '';
  return c?.text || c?.caption || c?.title || c?.description || '';
}

export class KidSession {
  constructor(kid, getRules) {
    this.kid = kid;
    this.getRules = getRules;
    this.dir = path.join(config.dataDir, 'kids', kid.id);
    this.authDir = path.join(this.dir, 'auth');
    this.knownFile = path.join(this.dir, 'known.json');
    this.state = 'starting'; // starting | qr | connected | reconnecting | logged_out
    this.qrDataUrl = null;
    this.me = null;
    this.lastMessageAt = null;
    this.alertsSent = 0;
    this.known = new Set();      // jids of chats/contacts seen (no message content)
    this.names = new Map();      // jid -> display name (RAM only)
    this.context = new Map();    // chat jid -> last few lines (RAM only, for AI)
    this.cooldown = new Map();   // chat|category -> ts
    this.groupNames = new Map();
    this.retry = 0;
    fs.mkdirSync(this.authDir, { recursive: true });
    try { for (const j of JSON.parse(fs.readFileSync(this.knownFile, 'utf8'))) this.known.add(j); } catch {}
  }

  saveKnown() {
    fs.writeFileSync(this.knownFile, JSON.stringify([...this.known]));
  }

  addKnown(...jids) {
    let changed = false;
    for (const j of jids) {
      if (j && !this.known.has(j)) { this.known.add(j); changed = true; }
    }
    if (changed) this.saveKnown();
  }

  async start() {
    const { state, saveCreds } = await useMultiFileAuthState(this.authDir);
    let version;
    try { ({ version } = await fetchLatestBaileysVersion()); } catch {}
    const sock = makeWASocket({
      auth: state,
      version,
      logger,
      browser: Browsers.ubuntu('Kids Guard'),
      markOnlineOnConnect: false,  // keep the kid's phone notifications working
      syncFullHistory: false,
      emitOwnEvents: false,
      fireInitQueries: true,
      generateHighQualityLinkPreview: false,
      getMessage: async () => undefined,
    });
    this.sock = sock;
    sock.ev.on('creds.update', saveCreds);
    sock.ev.on('connection.update', (u) => this.onConnection(u));
    sock.ev.on('messaging-history.set', ({ chats, contacts }) => {
      // Learn who the kid already talks to. History messages are ignored, never scanned or stored.
      this.addKnown(...chats.map((c) => c.id), ...contacts.flatMap((c) => [c.id, c.lid, c.phoneNumber]));
      for (const c of contacts) if (c.name || c.notify) this.names.set(c.id, c.name || c.notify);
    });
    sock.ev.on('contacts.upsert', (cs) => {
      for (const c of cs) {
        if (c.name) this.addKnown(c.id, c.lid, c.phoneNumber); // saved in the kid's phone book
        if (c.name || c.notify) this.names.set(c.id, c.name || c.notify);
      }
    });
    sock.ev.on('messages.upsert', ({ messages, type }) => {
      if (type !== 'notify') return; // live messages only
      for (const msg of messages) this.onMessage(msg).catch((e) => console.error(`[${this.kid.id}] msg`, e));
    });
  }

  async onConnection({ connection, lastDisconnect, qr }) {
    if (qr) {
      this.state = 'qr';
      this.qrDataUrl = await QRCode.toDataURL(qr, { margin: 1, width: 280 });
    }
    if (connection === 'open') {
      const first = this.state === 'qr';
      this.state = 'connected';
      this.qrDataUrl = null;
      this.retry = 0;
      this.me = jidNormalizedUser(this.sock.user?.id || '');
      console.log(`[${this.kid.id}] connected as ${this.me}`);
      if (first) telegram(`✅ ${this.kid.name}: WhatsApp linked. Alerts are on.`);
    }
    if (connection === 'close') {
      const code = lastDisconnect?.error?.output?.statusCode;
      if (code === DisconnectReason.loggedOut) {
        this.state = 'logged_out';
        console.log(`[${this.kid.id}] logged out`);
        telegram(`⚠️ ${this.kid.name}: WhatsApp link dropped (unlinked, or phone offline ~14 days). Re-scan: ${config.publicUrl}`);
        fs.rmSync(this.authDir, { recursive: true, force: true });
        fs.mkdirSync(this.authDir, { recursive: true });
        setTimeout(() => this.start(), 2000);
      } else {
        this.state = 'reconnecting';
        const wait = code === DisconnectReason.restartRequired ? 500 : Math.min(60000, 2000 * 2 ** this.retry++);
        setTimeout(() => this.start(), wait);
      }
    }
  }

  async chatName(jid, msg) {
    if (isJidGroup(jid)) {
      if (!this.groupNames.has(jid)) {
        try { this.groupNames.set(jid, (await this.sock.groupMetadata(jid)).subject); } catch { this.groupNames.set(jid, 'group'); }
      }
      return this.groupNames.get(jid);
    }
    if (!msg.key.fromMe && msg.pushName) this.names.set(jid, msg.pushName);
    return this.names.get(jid) || '+' + jid.split('@')[0];
  }

  async onMessage(msg) {
    const jid = msg.key.remoteJid;
    if (!jid || isJidStatusBroadcast(jid) || isJidBroadcast(jid)) return;
    const isGroup = isJidGroup(jid);
    if (isGroup && !config.includeGroups) return;
    const text = extractText(msg.message).trim();
    if (!text) return;
    this.lastMessageAt = Date.now();

    const fromMe = !!msg.key.fromMe;
    const chatName = await this.chatName(jid, msg);
    const sender = fromMe ? this.kid.name : (msg.pushName || chatName);

    // New contact = private chat, other side wrote, never seen in chats/contacts before.
    const alt = msg.key.remoteJidAlt;
    const newContact = !isGroup && !fromMe && !this.known.has(jid) && !(alt && this.known.has(alt));
    this.addKnown(jid, alt);

    const ctx = this.context.get(jid) || [];
    ctx.push(`${fromMe ? this.kid.name : sender}: ${text.slice(0, 300)}`);
    if (ctx.length > 6) ctx.shift();
    this.context.set(jid, ctx);

    if (config.logMessages) this.logLine({ jid, chatName, fromMe, sender, text, ts: msg.messageTimestamp });

    const result = evaluate(this.getRules(), text, { newContact });
    if (!result.alert) return;

    // Per chat + category cooldown, so one fight doesn't flood you.
    const key = `${jid}|${result.hits.map((h) => h.id).sort().join(',')}`;
    const now = Date.now();
    if (now - (this.cooldown.get(key) || 0) < config.cooldownMin * 60000) return;

    let ai = null;
    if (config.gemini.enabled) {
      ai = await geminiCheck({ text, context: ctx.slice(0, -1), hits: result.hits });
      if (ai && !ai.risky && result.severity !== 'high') {
        console.log(`[${this.kid.id}] AI dismissed: ${ai.reason}`);
        return; // high severity always alerts, even if AI disagrees
      }
    }
    this.cooldown.set(key, now);
    this.alertsSent++;
    await telegram(formatAlert({ kid: this.kid, chatName, isGroup, fromMe, sender, text, result, ai }));
  }

  logLine(rec) {
    // Option B: full log. Only runs when LOG_MESSAGES=true.
    const f = path.join(this.dir, `log-${new Date().toISOString().slice(0, 7)}.jsonl`);
    fs.appendFileSync(f, JSON.stringify(rec) + '\n');
  }

  status() {
    return {
      id: this.kid.id, name: this.kid.name, state: this.state, qr: this.qrDataUrl,
      me: this.me ? '+' + this.me.split('@')[0] : null,
      lastMessageAt: this.lastMessageAt, alertsSent: this.alertsSent, knownChats: this.known.size,
    };
  }

  async unlink() {
    try { await this.sock?.logout(); } catch {}
  }
}
