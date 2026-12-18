import { config } from './config.js';

export async function telegram(text) {
  const { token, chatId } = config.telegram;
  if (!token || !chatId) {
    console.log('[alert:no-telegram]', text);
    return false;
  }
  try {
    const r = await fetch(`https://api.telegram.org/bot${token}/sendMessage`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ chat_id: chatId, text, disable_web_page_preview: true }),
    });
    if (!r.ok) console.error('[telegram]', r.status, await r.text());
    return r.ok;
  } catch (e) {
    console.error('[telegram]', e.message);
    return false;
  }
}

const ICON = { high: '🔴', medium: '🟠', low: '🟡' };

export function formatAlert({ kid, chatName, isGroup, fromMe, sender, text, result, ai, ts }) {
  const cats = result.hits.map((h) => h.label).join(', ');
  const who = fromMe ? `${kid.name} wrote` : `${sender || 'Someone'} wrote`;
  const snip = text.length > config.snippetChars ? text.slice(0, config.snippetChars) + '…' : text;
  const lines = [
    `${ICON[result.severity] || '⚪'} ${kid.name}: ${cats}`,
    `Chat: ${chatName}${isGroup ? ' (group)' : ''}`,
    `${who}: "${snip}"`,
  ];
  if (ts) lines.push(`Sent: ${new Date(ts * 1000).toLocaleString('en-GB', { timeZone: process.env.TZ || 'Asia/Jerusalem', dateStyle: 'short', timeStyle: 'short' })}`);
  if (ai) lines.push(`AI: ${ai.reason}`);
  return lines.join('\n');
}
