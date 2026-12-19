// All settings come from environment variables (set them in the Portainer stack).
const bool = (v, d = false) => (v === undefined || v === '' ? d : /^(1|true|yes|on)$/i.test(v));

function parseKids(v) {
  // KIDS="noa:Noa,ido:Ido"  ->  [{id:'noa', name:'Noa'}, ...]
  return String(v || '')
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean)
    .map((s) => {
      const [id, name] = s.split(':').map((x) => x.trim());
      const safe = id.toLowerCase().replace(/[^a-z0-9_-]/g, '');
      if (!safe) throw new Error(`bad kid id in KIDS: "${s}"`);
      return { id: safe, name: name || id };
    });
}

function parseIphones(v) {
  // IPHONES="guy:Guy:192.168.30.50,noa:Noa:192.168.30.51"  (id:Name:Wi-Fi IP)
  return String(v || '').split(',').map((s) => s.trim()).filter(Boolean).map((s) => {
    const [id, name, host] = s.split(':').map((x) => x.trim());
    const safe = String(id).toLowerCase().replace(/[^a-z0-9_-]/g, '');
    if (!safe) throw new Error(`bad id in IPHONES: "${s}"`);
    return { id: safe, name: name || id, host: host || '' };
  });
}

export const config = {
  port: Number(process.env.PORT || 8099),
  dataDir: process.env.DATA_DIR || '/data',
  kids: parseKids(process.env.KIDS),          // WhatsApp linked-device source (optional)
  iphones: parseIphones(process.env.IPHONES),  // iPhone backup source
  ios: {
    scanTime: process.env.IOS_SCAN_TIME || '02:30',
    firstScanHours: Number(process.env.FIRST_SCAN_HOURS || 24),
    retries: Number(process.env.IOS_RETRIES || 4),
    summary: bool(process.env.IOS_SCAN_SUMMARY, true),
    python: process.env.PYTHON || '/opt/venv/bin/python',
    script: process.env.IOS_SCRIPT || new URL('../ios/kg_ios.py', import.meta.url).pathname,
  },
  authPass: process.env.AUTH_PASS || '',
  telegram: {
    token: process.env.TELEGRAM_BOT_TOKEN || '',
    chatId: process.env.TELEGRAM_CHAT_ID || '',
  },
  // Page feed (alerts, scan summaries). Kept on the data volume, trimmed by age and count.
  events: {
    keepDays: Number(process.env.EVENTS_KEEP_DAYS || 30),
    max: Number(process.env.EVENTS_MAX || 1000),
  },
  includeGroups: bool(process.env.INCLUDE_GROUPS, true),
  snippetChars: Number(process.env.SNIPPET_CHARS || 160),
  cooldownMin: Number(process.env.ALERT_COOLDOWN_MIN || 10),
  publicUrl: process.env.PUBLIC_URL || 'http://192.168.30.12:8100',
  // Option B (off by default): keep a full message log on disk.
  logMessages: bool(process.env.LOG_MESSAGES, false),
  // Optional AI second opinion (off by default). Only rule-flagged messages are sent.
  gemini: {
    enabled: bool(process.env.GEMINI_ENABLED, false),
    apiKey: process.env.GEMINI_API_KEY || '',
    model: process.env.GEMINI_MODEL || 'gemini-2.5-flash',
  },
};
