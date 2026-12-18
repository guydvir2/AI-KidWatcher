import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { config } from './config.js';
import { loadRules } from './rules.js';
import { telegram } from './notify.js';
import { KidSession } from './kid.js';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const rulesPaths = [path.join(config.dataDir, 'rules.yml'), path.join(root, 'rules.yml')];
let rules = loadRules(rulesPaths);
console.log(`rules: ${rules.path} (${rules.rules.cats.length} categories)`);
const getRules = () => rules.rules;

if (!config.kids.length) console.warn('KIDS is empty. Set KIDS="noa:Noa,ido:Ido" in the stack.');
if (!config.telegram.token) console.warn('TELEGRAM_BOT_TOKEN not set: alerts only go to the container log.');
if (config.logMessages) console.warn('LOG_MESSAGES=true: full message log is ON.');

const sessions = config.kids.map((k) => new KidSession(k, getRules));
for (const s of sessions) s.start().catch((e) => console.error(`[${s.kid.id}] start`, e));

const page = fs.readFileSync(path.join(root, 'static', 'index.html'));

function authed(req) {
  if (!config.authPass) return true;
  const h = req.headers.authorization || '';
  const [, b64] = h.split(' ');
  const [, pass] = Buffer.from(b64 || '', 'base64').toString().split(':');
  return pass === config.authPass;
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
      version: process.env.npm_package_version || '0.1.1',
      telegram: !!(config.telegram.token && config.telegram.chatId),
      gemini: config.gemini.enabled && !!config.gemini.apiKey,
      logMessages: config.logMessages,
      rulesFile: rules.path,
      kids: sessions.map((s) => s.status()),
    });
  }
  if (req.method === 'POST' && url.pathname === '/api/test-alert') {
    const ok = await telegram('🔔 Kids Guard test alert. Telegram works.');
    return json(res, ok ? 200 : 502, { ok });
  }
  if (req.method === 'POST' && url.pathname === '/api/reload-rules') {
    try { rules = loadRules(rulesPaths); return json(res, 200, { ok: true, path: rules.path }); }
    catch (e) { return json(res, 400, { ok: false, error: e.message }); }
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
