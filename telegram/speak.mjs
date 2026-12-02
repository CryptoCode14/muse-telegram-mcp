// speak.mjs — generate a Muse voice clip via headless Chrome and save it as an MP3.
// Usage: node speak.mjs --text "words to speak" --voice Helio --out /tmp/clip.mp3
//   --profile <path>   Chrome profile dir (or CHROME_PROFILE env var) — already logged in.
//   --chrome <path>    Chrome executable (or CHROME_PATH env var).
// Flow: new chat -> send speech prompt -> wait for audio card -> click Play -> fetch blob -> save MP3.
import { chromium } from 'playwright-core';
import fs from 'node:fs';
import path from 'node:path';

const PROFILE = arg('--profile', process.env.CHROME_PROFILE || '');
const CHROME = arg('--chrome', process.env.CHROME_PATH || '');
const sleep = (ms) => new Promise(r => setTimeout(r, ms));

function arg(name, def) {
  const i = process.argv.indexOf(name);
  return i >= 0 && process.argv[i + 1] ? process.argv[i + 1] : def;
}

async function main() {
  const text = arg('--text', '');
  const voice = arg('--voice', 'Helio');
  const out = arg('--out', '/tmp/speak.mp3');
  if (!text.trim()) { console.error('ERROR: --text is empty'); process.exit(2); }
  if (!PROFILE) { console.error('ERROR: set --profile or CHROME_PROFILE (Chrome profile dir)'); process.exit(2); }
  if (!CHROME) { console.error('ERROR: set --chrome or CHROME_PATH (Chrome executable)'); process.exit(2); }

  const prompt = `Generate a voice clip (text to speech) and attach it here in the chat as a single audio file.\n\nVoice: "${voice}" from your voice catalog.\nSpeed: 100 (your voice tool's speed setting: 1 to 200, 100 is normal)\n\nScript (say exactly this, word for word; add nothing, leave nothing out):\n"""\n${text}\n"""`;

  console.log('launching chrome...');
  const browser = await chromium.launchPersistentContext(PROFILE, {
    executablePath: CHROME,
    headless: true,
    args: ['--no-sandbox', '--mute-audio', '--disable-dev-shm-usage'],
  });
  const page = browser.pages()[0] || await browser.newPage();
  try {
    console.log('opening new chat...');
    await page.goto('https://muse.ai/thread/new', { waitUntil: 'domcontentloaded', timeout: 60000 });
    await page.waitForSelector('[data-lexical-editor="true"], [data-hatch-composer-root] textarea, [data-hatch-composer-root] [contenteditable="true"]', { timeout: 60000 });
    await sleep(1500);

    const editor = page.locator('[data-lexical-editor="true"], [data-hatch-composer-root] textarea, [data-hatch-composer-root] [contenteditable="true"]').first();
    await editor.click();
    await page.keyboard.press('Control+A').catch(() => {});
    await page.keyboard.press('Delete').catch(() => {});
    await page.keyboard.insertText(prompt);
    await sleep(300);
    await page.keyboard.press('Enter');
    console.log('prompt sent, waiting for audio card...');

    // Wait for the audio player card to appear (Muse generating the clip).
    await page.waitForSelector('[data-testid="hatch-chat-attachment-presentation-audio"]', { timeout: 180000 });
    console.log('audio card found');
    await sleep(2000);

    const card = page.locator('[data-testid="hatch-chat-attachment-presentation-audio"]').first();
    const playBtn = card.locator('button').first();
    const btnCount = await card.locator('button').count();
    if (!btnCount) throw new Error('no Play button in audio card');
    console.log('clicking Play...');
    await playBtn.click({ timeout: 10000 });

    let blobUrl = null;
    for (let i = 0; i < 30; i++) {
      await sleep(2000);
      blobUrl = await page.evaluate(() => {
        const a = [...document.querySelectorAll('audio')].find(x => (x.currentSrc || x.src || '').startsWith('blob:'));
        return a ? (a.currentSrc || a.src) : null;
      });
      if (blobUrl) break;
    }
    if (!blobUrl) throw new Error('no audio blob URL after 60s');

    console.log('fetching blob...');
    const b64 = await page.evaluate(async (u) => {
      const r = await fetch(u);
      const b = await r.arrayBuffer();
      const bytes = new Uint8Array(b);
      let bin = '';
      for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
      return btoa(bin);
    }, blobUrl);
    fs.mkdirSync(path.dirname(out), { recursive: true });
    fs.writeFileSync(out, Buffer.from(b64, 'base64'));
    const size = fs.statSync(out).size;
    console.log('SAVED', out, 'bytes:', size);
    if (size < 1000) throw new Error('MP3 suspiciously small: ' + size);
    console.log('OK');
  } finally {
    await browser.close().catch(() => {});
  }
}

main().catch(e => { console.error('FATAL:', e.message.slice(0, 400)); process.exit(1); });
