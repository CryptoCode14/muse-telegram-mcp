/**
 * muse-media.mjs
 * ------------------------------------------------------------------
 * Image / video generation support for muse-telegram-mcp.
 *
 * Muse's image/video tools generate media and attach it to the chat as
 * a presentation card. The driver sends the prompt in a new thread,
 * waits for the media card, and downloads the file — the same
 * mechanism dtthaison/muse-mcp uses (their selectors, verified against
 * the live site 2026-10-29):
 *
 *   image card: [data-testid="hatch-chat-attachment-presentation-image"] img
 *   video card: [data-testid="hatch-chat-attachment-presentation-video"] video
 *   any media:  [data-testid^="hatch-chat-attachment-presentation-"]
 *
 * Muse has no size, style, seed, or negative-prompt setting for image
 * or video: ratio, style, and exclusions are words in the prompt.
 * Image takes about a minute; video can take several minutes.
 *
 * Video is EXPERIMENTAL and behind a feature flag: Muse blocks AI video
 * for some accounts/regions, and it may then make a substitute (e.g. an
 * animated still). Set MUSE_ENABLE_VIDEO=1 to allow it. The driver
 * refuses video generation unless the flag is set, so an unavailable
 * feature fails clearly instead of being guessed.
 * ------------------------------------------------------------------
 */

export const IMAGE_CARD_SELECTOR = '[data-testid="hatch-chat-attachment-presentation-image"] img'
export const VIDEO_CARD_SELECTOR = '[data-testid="hatch-chat-attachment-presentation-video"] video'
export const MEDIA_CARD_SELECTOR = '[data-testid^="hatch-chat-attachment-presentation-"]'

export const VIDEO_ENABLED = process.env.MUSE_ENABLE_VIDEO === '1'

/** Image magic bytes, for validating a download is really an image. */
export function detectImageType(buf) {
  if (!buf || buf.length < 4) return null
  if (buf[0] === 0xff && buf[1] === 0xd8 && buf[2] === 0xff) return { mime: 'image/jpeg', ext: '.jpg' }
  if (buf[0] === 0x89 && buf[1] === 0x50 && buf[2] === 0x4e && buf[3] === 0x47) return { mime: 'image/png', ext: '.png' }
  if (buf[0] === 0x52 && buf[1] === 0x49 && buf[2] === 0x46 && buf[3] === 0x46 && buf[8] === 0x57 && buf[9] === 0x45 && buf[10] === 0x42 && buf[11] === 0x50) return { mime: 'image/webp', ext: '.webp' }
  if (buf[0] === 0x47 && buf[1] === 0x49 && buf[2] === 0x46) return { mime: 'image/gif', ext: '.gif' }
  return null
}

/** Video magic bytes, for validating a download is really a video. */
export function detectVideoType(buf) {
  if (!buf || buf.length < 12) return null
  // MP4: bytes 4-7 are "ftyp".
  if (buf[4] === 0x66 && buf[5] === 0x74 && buf[6] === 0x79 && buf[7] === 0x70) return { mime: 'video/mp4', ext: '.mp4' }
  // WebM: EBML header 1A 45 DF A3.
  if (buf[0] === 0x1a && buf[1] === 0x45 && buf[2] === 0xdf && buf[3] === 0xa3) return { mime: 'video/webm', ext: '.webm' }
  return null
}

export default { IMAGE_CARD_SELECTOR, VIDEO_CARD_SELECTOR, MEDIA_CARD_SELECTOR, VIDEO_ENABLED, detectImageType, detectVideoType }
