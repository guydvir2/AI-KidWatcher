// Event feed shown on the web page: alerts, scan summaries, link/pair status.
// Kept in DATA_DIR/events.jsonl, trimmed to EVENTS_KEEP_DAYS / EVENTS_MAX. Telegram is an optional copy.
import fs from 'node:fs';
import path from 'node:path';
import { config } from './config.js';
import { telegram } from './notify.js';

const file = () => path.join(config.dataDir, 'events.jsonl');
let cache = null;
let seq = 0;

function load() {
  if (cache) return cache;
  cache = [];
  try {
    for (const line of fs.readFileSync(file(), 'utf8').split('\n')) {
      if (!line.trim()) continue;
      try { cache.push(JSON.parse(line)); } catch {}
    }
  } catch {}
  prune(false);
  seq = cache.reduce((a, e) => Math.max(a, e.id || 0), 0);
  return cache;
}

function persist() {
  fs.mkdirSync(config.dataDir, { recursive: true });
  const tmp = file() + '.tmp';
  fs.writeFileSync(tmp, cache.map((e) => JSON.stringify(e)).join('\n') + (cache.length ? '\n' : ''));
  fs.renameSync(tmp, file());
}

function prune(write = true) {
  const minAt = Date.now() - config.events.keepDays * 86400000;
  const before = cache.length;
  cache = cache.filter((e) => e.at >= minAt).slice(-config.events.max);
  if (write && cache.length !== before) persist();
}

/**
 * e = { kind: 'alert'|'summary'|'info'|'error', kid?: {id,name}, title, text?, severity?, chat?, isGroup?,
 *       fromMe?, who?, categories?, sentAt?, ai? }
 * telegramText: optional text for the Telegram copy (defaults to title + text).
 */
export async function notify(e, telegramText) {
  load();
  const ev = { id: ++seq, at: Date.now(), ...e, kid: e.kid ? { id: e.kid.id, name: e.kid.name } : undefined };
  cache.push(ev);
  fs.mkdirSync(config.dataDir, { recursive: true });
  fs.appendFileSync(file(), JSON.stringify(ev) + '\n');
  if (cache.length > config.events.max * 1.2) prune();
  const sent = await telegram(telegramText || [ev.title, ev.text].filter(Boolean).join('\n'));
  return { event: ev, telegram: sent };
}

export function listEvents({ limit = 200, kid = null, kind = null } = {}) {
  load();
  prune();
  let out = cache;
  if (kid) out = out.filter((e) => e.kid?.id === kid);
  if (kind) out = out.filter((e) => e.kind === kind);
  return out.slice(-limit).reverse();
}

export function clearEvents() {
  cache = [];
  persist();
}

export function resetEventsForTest() { cache = null; seq = 0; }
