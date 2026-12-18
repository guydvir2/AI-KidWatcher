import { config } from './config.js';

/**
 * Optional second opinion on a rule-flagged message. Returns {risky, reason} or null on failure.
 * Fails open: if Gemini is down, the caller still sends the rule alert.
 */
export async function geminiCheck({ text, context, hits }) {
  const { enabled, apiKey, model } = config.gemini;
  if (!enabled || !apiKey) return null;
  const prompt = [
    'You help a parent keep a child safe on WhatsApp. The child knows about this.',
    'Keyword rules flagged the LAST message. Decide if it is a real risk (self-harm, grooming,',
    'meeting a stranger, bullying, drugs, scams) or a false alarm (joke, game, song, normal talk).',
    'Messages may be in Hebrew or English.',
    `Rule hits: ${hits.map((h) => h.label).join(', ')}`,
    'Recent messages, oldest first:',
    ...context.map((m) => `- ${m}`),
    `LAST: ${text}`,
    'Reply only JSON: {"risky": true|false, "reason": "<max 15 words, English>"}',
  ].join('\n');
  try {
    const r = await fetch(
      `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent`,
      {
        method: 'POST',
        headers: { 'content-type': 'application/json', 'x-goog-api-key': apiKey },
        body: JSON.stringify({
          contents: [{ parts: [{ text: prompt }] }],
          generationConfig: { responseMimeType: 'application/json', temperature: 0 },
        }),
        signal: AbortSignal.timeout(15000),
      },
    );
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const j = await r.json();
    const out = JSON.parse(j.candidates?.[0]?.content?.parts?.[0]?.text || '{}');
    return { risky: out.risky !== false, reason: String(out.reason || '').slice(0, 120) };
  } catch (e) {
    console.error('[gemini]', e.message);
    return null;
  }
}
