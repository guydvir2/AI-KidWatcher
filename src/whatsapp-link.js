// Source 1 (optional): one read-only WhatsApp linked-device session per kid.
// Parent-managed WhatsApp accounts can't link devices: use the iPhone source for those.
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
import { notify } from './events.js';
import { Processor } from './processor.js';

const logger = pino({ level: process.env.LOG_LEVEL || 'warn' });

export function extractText(message) {
  const m = normalizeMessageContent(message);
  if (!m) return '';
  const type = getContentType(m);
  const c = m[type];
  if (type === 'conversation') return m.conversation || '';
  return c?.text || c?.caption || c?.title || c?.description || '';
}

export class WhatsAppLink {
  constructor(kid, getRules) {
    this.kid = kid;
    this.dir = path.join(config.dataDir, 'kids', kid.id);
    this.authDir = path.join(this.dir, 'auth');
    this.proc = new Processor(kid, getRules, this.dir);
    this.state = 'starting'; // starting | qr | connected | reconnecting | logged_out
    this.qrDataUrl = null;
    this.me = null;
    this.names = new Map();      // jid -> display name (RAM only)
    this.groupNames = new Map();
    this.retry = 0;
    fs.mkdirSync(this.authDir, { recursive: true });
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
      this.proc.addKnown(...chats.map((c) => c.id), ...contacts.flatMap((c) => [c.id, c.lid, c.phoneNumber]));
      for (const c of contacts) if (c.name || c.notify) this.names.set(c.id, c.name || c.notify);
    });
    sock.ev.on('contacts.upsert', (cs) => {
      for (const c of cs) {
        if (c.name) this.proc.addKnown(c.id, c.lid, c.phoneNumber); // saved in the kid's phone book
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
      if (first) notify({ kind: 'info', kid: this.kid, title: `✅ ${this.kid.name}: WhatsApp linked`, text: 'Alerts are on.' });
    }
    if (connection === 'close') {
      const code = lastDisconnect?.error?.output?.statusCode;
      if (code === DisconnectReason.loggedOut) {
        this.state = 'logged_out';
        console.log(`[${this.kid.id}] logged out`);
        notify({ kind: 'error', kid: this.kid, title: `⚠️ ${this.kid.name}: WhatsApp link dropped`, text: 'Unlinked, or phone offline ~14 days. Scan the QR again.' }, `⚠️ ${this.kid.name}: WhatsApp link dropped (unlinked, or phone offline ~14 days). Re-scan: ${config.publicUrl}`);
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
    if (!jid || isJidStatusBroadcast(jid) || isJidBroadcast(jid)) return false;
    const isGroup = !!isJidGroup(jid);
    if (isGroup && !config.includeGroups) return false;
    const text = extractText(msg.message).trim();
    if (!text) return false;
    const fromMe = !!msg.key.fromMe;
    const chatName = await this.chatName(jid, msg);
    return this.proc.handle({
      chatId: jid, altId: msg.key.remoteJidAlt, chatName, isGroup, fromMe,
      sender: fromMe ? null : (msg.pushName || chatName), text,
    });
  }

  status() {
    return {
      source: 'whatsapp', id: this.kid.id, name: this.kid.name, state: this.state, qr: this.qrDataUrl,
      me: this.me ? '+' + this.me.split('@')[0] : null,
      lastMessageAt: this.proc.lastMessageAt, alertsSent: this.proc.alertsSent, knownChats: this.proc.known.size,
    };
  }

  async unlink() {
    try { await this.sock?.logout(); } catch {}
  }
}
