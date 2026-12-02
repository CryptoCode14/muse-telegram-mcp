// Unit tests for the Telegram-thread title bug (2026-12-01):
// a volatile last-active relative time ("Telegram 14h") was glued onto
// thread titles by the sidebar-row cleaner, and a saved target with the
// stale suffix then matched nothing ("cannot chat cannot be found").
// Run: node --test test_thread_titles.mjs   (from the repo root)
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { cleanThreadTitle, stripRelativeTimeSuffix, RELATIVE_TIME_SUFFIX_RE } from './muse-driver.mjs'

test('real name survives untouched', () => {
  assert.equal(cleanThreadTitle('Telegram'), 'Telegram')
  assert.equal(cleanThreadTitle('Main chat'), 'Main chat')
  assert.equal(cleanThreadTitle('WhatsApp Channel conversation, view only'), 'WhatsApp Channel conversation, view only')
  assert.equal(cleanThreadTitle('Plan packing for graduation trip'), 'Plan packing for graduation trip')
})

test('relative-time suffix is stripped from the title', () => {
  // Exact strings seen live on 2026-12-01 (sidebar).
  assert.equal(cleanThreadTitle('Telegram 14h'), 'Telegram')
  assert.equal(cleanThreadTitle('Project Alpha – Tasks 21h'), 'Project Alpha – Tasks')
  assert.equal(cleanThreadTitle('Main chat just now'), 'Main chat')
  // Raw row innerText: title and time on separate lines, collapsed first.
  assert.equal(cleanThreadTitle('Telegram\n14h'), 'Telegram')
  assert.equal(cleanThreadTitle('Telegram\n\n  14h  '), 'Telegram')
})

test('every relative-time unit is stripped', () => {
  for (const suffix of ['30s', '5m', '45min', '2h', '3hrs', '2d', '1w', '2wks', '3mo', '1y', '2:30 PM', '11:05 am']) {
    assert.equal(cleanThreadTitle(`Some thread ${suffix}`), 'Some thread', suffix)
  }
  assert.equal(stripRelativeTimeSuffix('Telegram 14h'), 'Telegram')
  assert.equal(stripRelativeTimeSuffix('Telegram  14h'), 'Telegram')
  assert.equal(stripRelativeTimeSuffix('Telegram'), 'Telegram')
})

test('noise suffixes still stripped, time exposed by noise strip is stripped too', () => {
  assert.equal(cleanThreadTitle('Title More thread actions'), 'Title')
  assert.equal(cleanThreadTitle('Title Unread updates'), 'Title')
  assert.equal(cleanThreadTitle('Title 14h Unread updates'), 'Title')
})

test('a title that is only a time becomes empty (never a title)', () => {
  assert.equal(cleanThreadTitle('14h'), '')
  assert.equal(cleanThreadTitle('just now'), '')
})

test('lookalikes that are NOT relative times are kept', () => {
  // Digits without a time unit, and bare dates, are real title text.
  assert.equal(cleanThreadTitle('Trading 20 dollars into 1000'), 'Trading 20 dollars into 1000')
  assert.equal(cleanThreadTitle('Party Dec 1'), 'Party Dec 1')
  assert.equal(cleanThreadTitle('Meeting notes'), 'Meeting notes')
  assert.equal(cleanThreadTitle('Run 5k'), 'Run 5k')
})

test('inlined page-context chain carries the same time strip (drift guard)', () => {
  // _readThreadRows cannot see module scope, so the regex is duplicated
  // there. If this count drops below 2, one copy lost the time strip
  // and polluted titles can leak again.
  const src = fs.readFileSync(new URL('./muse-driver.mjs', import.meta.url), 'utf8')
  const hits = src.split('just now|').length - 1
  assert.ok(hits >= 2, `expected time-strip regex in 2 places, found ${hits}`)
  assert.ok(RELATIVE_TIME_SUFFIX_RE instanceof RegExp)
})
