import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { config } from './config.js';
import { loadRules, describeRules, editCustom } from './rules.js';
import { listEvents, clearEvents, notify } from './events.js';
import { telegram } from './notify.js';
import { WhatsAppLink } from './whatsapp-link.js';
import { IphoneSource } from './iphone.js';

const VERSION = '0.3.0';
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const rulesPaths = [path.join(config.dataDir, 'rules.yml'), path.join(root, 'rules.yml')];
const customPath = path.join(config.dataDir, 'rules-custom.json');
fs.mkdirSync(config.dataDir, { recursive: true });
let rules = loadRules(rulesPaths, customPath);
console.log(`rules: ${rules.path} (${rules.rules.cats.length} categories)`);
const getRules = () => rules.rules;

if (!config.kids.length && !config.iphones.length) console.warn('Nothing to watch: set IPHONES and/or KIDS in the stack.');
if (!config.telegram.token) console.log('Telegram not set: alerts show on the web page only.');
if (config.logMessages) console.warn('LOG_MESSAGES=true: full message log is ON.');

const sessions = config.kids.map((k) => new WhatsAppLink(k, getRules));
for (const s of sessions) s.start().catch((e) => console.error(`[${s.kid.id}] start`, e));
const iphones = config.iphones.map((d) => new IphoneSource(d, getRules));
setInterval(() => { for (const p of iphones) p.tick(); }, 20000);

const page = fs.readFileSync(path.join(root, 'static', 'index.html'));

function authed(req) {
  if (!config.authPass) return true;
  const h = req.headers.authorization || '';
  const [, b64] = h.split(' ');
  const [, pass] = Buffer.from(b64 || '', 'base64').toString().split(':');
  return pass === config.authPass;
}

function readBody(req, max = 64 * 1024) {
  return new Promise((resolve, reject) => {
    let b = '';
    req.on('data', (d) => { b += d; if (b.length > max) { reject(new Error('too large')); req.destroy(); } });
    req.on('end', () => { try { resolve(b ? JSON.parse(b) : {}); } catch { reject(new Error('bad JSON')); } });
    req.on('error', reject);
  });
}

const json = (res, code, obj) => { res.writeHead(code, { 'content-type': 'application/json' }); res.end(JSON.stringify(obj)); };

http.createServer(async (req, res) => {
  const url = new URL(req.url, 'http://x');
  if (url.pathname === '/health') return json(res, 200, { ok: true });
  if (!authed(req)) {
    res.writeHead(401, { 'www-authenticate': 'Basic realm="kids-guard"' });
    return res.end('login required');
  }
  if (req.method === 'GET' && url.pathname === '/') {
    res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' });
    return res.end(page);
  }
  if (req.method === 'GET' && url.pathname === '/api/status') {
    return json(res, 200, {
      version: VERSION,
      telegram: !!(config.telegram.token && config.telegram.chatId),
      gemini: config.gemini.enabled && !!config.gemini.apiKey,
      logMessages: config.logMessages,
      rulesFile: rules.path,
      kids: sessions.map((s) => s.status()),
      iphones: iphones.map((p) => p.status()),
    });
  }
  if (req.method === 'GET' && url.pathname === '/api/events') {
    const limit = Math.min(500, Number(url.searchParams.get('limit') || 200));
    return json(res, 200, { events: listEvents({ limit, kid: url.searchParams.get('kid'), kind: url.searchParams.get('kind') }),
      keepDays: config.events.keepDays });
  }
  if (req.method === 'POST' && url.pathname === '/api/events/clear') {
    clearEvents();
    return json(res, 200, { ok: true });
  }
  if (req.method === 'POST' && url.pathname === '/api/test-alert') {
    const r = await notify({ kind: 'info', title: '🔔 Kids Guard test alert', text: 'This is how an alert looks.' },
      '🔔 Kids Guard test alert. Telegram works.');
    return json(res, 200, { ok: true, telegram: r.telegram });
  }
  if (req.method === 'GET' && url.pathname === '/api/rules') {
    return json(res, 200, { file: rules.path, ...describeRules(rules.doc, rules.custom),
      engine: config.gemini.enabled && config.gemini.apiKey ? 'rules+ai' : 'rules' });
  }
  if (req.method === 'POST' && url.pathname === '/api/rules/edit') {
    try {
      editCustom(customPath, rules.doc, await readBody(req));
      rules = loadRules(rulesPaths, customPath);
      return json(res, 200, { ok: true });
    } catch (e) { return json(res, 400, { ok: false, error: e.message }); }
  }
  if (req.method === 'POST' && url.pathname === '/api/reload-rules') {
    try { rules = loadRules(rulesPaths, customPath); return json(res, 200, { ok: true, path: rules.path }); }
    catch (e) { return json(res, 400, { ok: false, error: e.message }); }
  }
  const ip = url.pathname.match(/^\/api\/iphones\/([a-z0-9_-]+)\/(pair|scan)$/);
  if (req.method === 'POST' && ip) {
    const p = iphones.find((x) => x.kid.id === ip[1]);
    if (!p) return json(res, 404, { ok: false, error: 'unknown iPhone' });
    if (p.busy) return json(res, 409, { ok: false, error: `busy: ${p.busy}` });
    (ip[2] === 'pair' ? p.pair() : p.scan()); // runs in the background; the page polls status
    return json(res, 202, { ok: true, started: ip[2] });
  }
  const m = url.pathname.match(/^\/api\/kids\/([a-z0-9_-]+)\/unlink$/);
  if (req.method === 'POST' && m) {
    const s = sessions.find((x) => x.kid.id === m[1]);
    if (!s) return json(res, 404, { ok: false });
    await s.unlink();
    return json(res, 200, { ok: true });
  }
  json(res, 404, { error: 'not found' });
}).listen(config.port, () => console.log(`kids-guard on :${config.port}`));

for (const sig of ['SIGTERM', 'SIGINT']) process.on(sig, () => process.exit(0));
