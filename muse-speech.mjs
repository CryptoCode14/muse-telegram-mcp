/**
 * muse-speech.mjs
 * ------------------------------------------------------------------
 * Speech (text-to-speech) support for muse-telegram-mcp.
 *
 * Muse's voice tool generates a voice clip and attaches it to the chat
 * as an audio card. The driver sends the speech prompt, waits for the
 * audio card, clicks Play, and fetches the blob URL — the same mechanism
 * proven by the Telegram daemon's speak.mjs (Playwright Play-click ->
 * blob URL -> MP3), now integrated into the driver so it uses the same
 * browser session as chat instead of a second Chrome.
 *
 * Voice catalog: voices/catalog.csv, copied from dtthaison/muse-mcp
 * (MIT), which ships the catalog Muse gave on 2026-10-29: 1,202 voices,
 * 35 accents. Columns: name, gender (F/M/N), accent, tone, description.
 *
 * Speech prompt format (dtthaison's, proven on our VM):
 *   Generate a voice clip (text to speech) and attach it here in the
 *   chat as a single audio file.
 *   Voice: "<voice>" from your voice catalog.
 *   Speed: 100 (your voice tool's speed setting: 1 to 200, 100 is normal)
 *   Script (say exactly this, word for word; add nothing, leave nothing out):
 *   """<text>"""
 *
 * Muse's voice tool takes voice + language + speed only (1-200, 100
 * normal). No emotion/style/pitch settings. Scripts must be written as
 * spoken (numbers/dates in words, no links/emoji/markdown) — cleanForSpeech
 * strips those before sending.
 * ------------------------------------------------------------------
 */
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const CATALOG_PATH = path.join(__dirname, 'voices', 'catalog.csv')

export const AUDIO_CARD_SELECTOR = '[data-testid="hatch-chat-attachment-presentation-audio"]'
export const DEFAULT_VOICE = 'Helio'
export const DEFAULT_SPEED = 100
export const MAX_SPEECH_CHARS = 1500

let _voices = null

/** Parse a single CSV line (handles quoted fields with commas). */
function parseCsvLine(line) {
  const out = []
  let cur = ''
  let inQuotes = false
  for (let i = 0; i < line.length; i++) {
    const c = line[i]
    if (inQuotes) {
      if (c === '"') {
        if (line[i + 1] === '"') { cur += '"'; i++ }
        else inQuotes = false
      } else cur += c
    } else if (c === '"') inQuotes = true
    else if (c === ',') { out.push(cur); cur = '' }
    else cur += c
  }
  out.push(cur)
  return out.map((s) => s.trim())
}

/** Load the voice catalog (cached). Returns [{name, gender, accent, tone, description}]. */
export function loadVoices() {
  if (_voices) return _voices
  const raw = fs.readFileSync(CATALOG_PATH, 'utf8')
  const lines = raw.split(/\r?\n/).filter((l) => l.trim())
  const voices = []
  for (let i = 1; i < lines.length; i++) {
    const cols = parseCsvLine(lines[i])
    if (cols.length < 1 || !cols[0]) continue
    voices.push({
      name: cols[0] || '',
      gender: cols[1] || '',
      accent: cols[2] || '',
      tone: cols[3] || '',
      description: cols[4] || '',
    })
  }
  _voices = voices
  return _voices
}

/**
 * Search the voice catalog.
 * @param {object} q - {text?, gender?, accent?, tone?, limit?}
 *   text: every word must appear in name/accent/tone/description
 *   gender: female/F, male/M, neutral/N
 *   accent/tone: substring match
 *   limit: default 20, max 200
 */
export function searchVoices(q = {}) {
  const voices = loadVoices()
  const text = (q.text || '').toLowerCase().trim()
  const gender = (q.gender || '').toLowerCase().trim()
  const accent = (q.accent || '').toLowerCase().trim()
  const tone = (q.tone || '').toLowerCase().trim()
  const limit = Math.min(Math.max(Number(q.limit) || 20, 1), 200)

  const genderNorm = (g) => {
    if (!g) return ''
    if (/^(f|female|fem)$/i.test(g)) return 'F'
    if (/^(m|male)$/i.test(g)) return 'M'
    if (/^(n|neutral)$/i.test(g)) return 'N'
    return g.toUpperCase()
  }
  const g = genderNorm(gender)

  const words = text ? text.split(/\s+/).filter(Boolean) : []
  const matched = voices.filter((v) => {
    if (g && v.gender !== g) return false
    if (accent && !v.accent.toLowerCase().includes(accent)) return false
    if (tone && !v.tone.toLowerCase().includes(tone)) return false
    if (words.length) {
      const hay = `${v.name} ${v.accent} ${v.tone} ${v.description}`.toLowerCase()
      if (!words.every((w) => hay.includes(w))) return false
    }
    return true
  })
  return { voices: matched.slice(0, limit), count: matched.length, total: voices.length }
}

/** Build the speech prompt Muse's voice tool expects. */
export function buildSpeechPrompt(text, voice = DEFAULT_VOICE, speed = DEFAULT_SPEED) {
  const v = String(voice || DEFAULT_VOICE)
  const s = Math.min(Math.max(Number(speed) || DEFAULT_SPEED, 1), 200)
  return (
    'Generate a voice clip (text to speech) and attach it here in the chat as a single audio file.\n\n' +
    `Voice: "${v}" from your voice catalog.\n` +
    `Speed: ${s} (your voice tool's speed setting: 1 to 200, 100 is normal)\n\n` +
    'Script (say exactly this, word for word; add nothing, leave nothing out):\n' +
    '"""\n' +
    `${text}\n` +
    '"""'
  )
}

/**
 * Strip markdown/links/code/emoji so text reads well out loud.
 * Mirrors the Telegram daemon's clean_for_speech (Python).
 */
export function cleanForSpeech(text, maxChars = MAX_SPEECH_CHARS) {
  let t = text || ''
  t = t.replace(/```[\s\S]*?```/g, ' ')
  t = t.replace(/`([^`]*)`/g, '$1')
  t = t.replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
  t = t.replace(/\[([^\]]*)\]\([^)]*\)/g, '$1')
  t = t.replace(/https?:\/\/\S+/g, ' ')
  t = t.replace(/^#{1,6}\s*/gm, '')
  t = t.replace(/\*\*([^*]+)\*\*/g, '$1')
  t = t.replace(/__([^_]+)__/g, '$1')
  t = t.replace(/(?<!\w)\*([^*]+)\*(?!\w)/g, '$1')
  t = t.replace(/(?<!\w)_([^_]+)_(?!\w)/g, '$1')
  t = t.replace(/~~([^~]+)~~/g, '$1')
  t = t.replace(/^>\s*/gm, '')
  t = t.replace(/^\s*[-*+]\s+/gm, '')
  t = t.replace(/^\s*\d+\.\s+/gm, '')
  // Emoji and other non-speech symbols.
  t = t.replace(/[\u{1F000}-\u{1FAFF}\u2600-\u27BF\u2190-\u21FF\uFE0F]/gu, ' ')
  t = t.replace(/\s+/g, ' ').trim()
  if (t.length > maxChars) {
    const cut = t.slice(0, maxChars)
    const end = Math.max(cut.lastIndexOf('. '), cut.lastIndexOf('! '), cut.lastIndexOf('? '))
    t = end > maxChars / 2 ? cut.slice(0, end + 1) : cut.trimEnd() + '…'
  }
  return t
}

export default { loadVoices, searchVoices, buildSpeechPrompt, cleanForSpeech, AUDIO_CARD_SELECTOR, DEFAULT_VOICE, DEFAULT_SPEED }
