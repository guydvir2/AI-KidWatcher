// Source 2: iPhone nightly backup over Wi-Fi (WhatsApp files only), read by ios/kg_ios.py.
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { config } from './config.js';
import { notify } from './events.js';
import { Processor } from './processor.js';

export function runPy(args, { onLog, timeoutMs = 2 * 3600 * 1000 } = {}) {
  return new Promise((resolve) => {
    const p = spawn(config.ios.python, [config.ios.script, ...args], { env: process.env });
    let out = '';
    let errTail = '';
    const timer = setTimeout(() => p.kill('SIGTERM'), timeoutMs);
    p.stdout.on('data', (d) => { out += d; });
    p.stderr.on('data', (d) => {
      for (const line of String(d).split('\n').filter(Boolean)) { errTail = line; onLog?.(line); }
    });
    p.on('error', (e) => { clearTimeout(timer); resolve({ ok: false, error: e.message }); });
    p.on('close', (code) => {
      clearTimeout(timer);
      const last = out.trim().split('\n').pop();
      try { resolve(JSON.parse(last)); } catch { resolve({ ok: false, error: errTail || `exit ${code}` }); }
    });
  });
}

const todayKey = (d = new Date()) => d.toLocaleDateString('en-CA'); // YYYY-MM-DD in TZ

export class IphoneSource {
  constructor(dev, getRules) {
    this.kid = { id: dev.id, name: dev.name };
    this.host = dev.host;
    this.dir = path.join(config.dataDir, 'ios', dev.id);
    this.proc = new Processor(this.kid, getRules, this.dir);
    this.busy = null;        // 'pair' | 'scan' | null
    this.progress = '';
    this.last = null;        // { at, ok, text }
    this.retries = 0;
    this.nextRetryAt = null;
    this.lastAutoDay = null;
  }

  paired() {
    try { return JSON.parse(fs.readFileSync(path.join(this.dir, 'state.json'), 'utf8')); } catch { return null; }
  }

  async pair() {
    if (this.busy) return { ok: false, error: `busy: ${this.busy}` };
    this.busy = 'pair'; this.progress = 'Waiting for the iPhone on USB…';
    const r = await runPy(['pair', '--id', this.kid.id], { onLog: (l) => { this.progress = l; } });
    this.busy = null; this.progress = '';
    this.last = { at: Date.now(), ok: r.ok, text: r.ok ? `Paired ${r.name || ''} (iOS ${r.ios})` : r.error };
    if (r.ok) {
      notify({ kind: 'info', kid: this.kid, title: `✅ ${this.kid.name}: iPhone paired`,
        text: `Nightly scans at ${config.ios.scanTime}.` +
          (r.encryptionWasOn ? ' Backup encryption was already on: IOS_BACKUP_PASSWORD must be that existing password.' : '') });
    }
    return r;
  }

  async scan({ auto = false } = {}) {
    if (this.busy) return { ok: false, error: `busy: ${this.busy}` };
    if (!this.host) return { ok: false, error: 'No IP set for this iPhone in IPHONES' };
    this.busy = 'scan'; this.progress = 'Connecting over Wi-Fi…';
    const r = await runPy(['scan', '--id', this.kid.id, '--host', this.host], { onLog: (l) => { this.progress = l; } });
    let alerts = 0;
    if (r.ok) {
      if (r.baseline) this.proc.addKnown(...r.chats);
      for (const m of r.messages) {
        if (m.isGroup && !config.includeGroups) continue;
        if (await this.proc.handle({ ...m, delayed: true })) alerts++;
      }
      this.retries = 0; this.nextRetryAt = null;
      this.last = { at: Date.now(), ok: true, text: `${r.messages.length} new messages, ${alerts} alerts, ${Math.round(r.seconds / 60)} min` };
      if (config.ios.summary || r.baseline) {
        notify({ kind: 'summary', kid: this.kid, title: `📱 ${this.kid.name}: scan done`,
          text: `${r.messages.length} new messages, ${alerts} alerts.` +
            (r.baseline ? ` (first scan: last ${config.ios.firstScanHours} h only)` : ''),
          messages: r.messages.length, alerts, groups: new Set(r.messages.filter((m) => m.isGroup).map((m) => m.chatId)).size,
          privates: new Set(r.messages.filter((m) => !m.isGroup).map((m) => m.chatId)).size },
          `📱 ${this.kid.name}: scan done. ${r.messages.length} new messages, ${alerts} alerts.` +
            (r.baseline ? ` (first scan: last ${config.ios.firstScanHours} h only)` : ''));
      }
    } else {
      this.last = { at: Date.now(), ok: false, text: r.error };
      if (auto && this.retries < config.ios.retries) {
        this.retries++;
        this.nextRetryAt = Date.now() + 30 * 60000;
      } else if (auto) {
        notify({ kind: 'error', kid: this.kid, title: `⚠️ ${this.kid.name}: nightly iPhone scan failed`,
          text: `${r.error}. Is the phone on home Wi-Fi?` }, `⚠️ ${this.kid.name}: nightly iPhone scan failed: ${r.error}\nIs the phone on home Wi-Fi? Check ${config.publicUrl}`);
        this.retries = 0; this.nextRetryAt = null;
      }
    }
    this.busy = null; this.progress = '';
    return { ...r, alerts, messages: undefined, chats: undefined };
  }

  tick(now = new Date()) {
    if (!this.paired()?.udid || this.busy) return;
    const hhmm = now.toTimeString().slice(0, 5);
    if (this.nextRetryAt && Date.now() >= this.nextRetryAt) { this.nextRetryAt = null; this.scan({ auto: true }); return; }
    if (hhmm === config.ios.scanTime && this.lastAutoDay !== todayKey(now)) {
      this.lastAutoDay = todayKey(now);
      this.scan({ auto: true });
    }
  }

  status() {
    const st = this.paired();
    return {
      source: 'iphone', id: this.kid.id, name: this.kid.name, host: this.host,
      state: this.busy ? this.busy : st?.udid ? 'paired' : 'not_paired',
      device: st?.udid ? `${st.name || 'iPhone'} · iOS ${st.ios}` : null,
      lastScanAt: st?.last_scan ? st.last_scan * 1000 : null,
      progress: this.progress, last: this.last, nextRetryAt: this.nextRetryAt,
      alertsSent: this.proc.alertsSent, scanTime: config.ios.scanTime,
    };
  }
}
