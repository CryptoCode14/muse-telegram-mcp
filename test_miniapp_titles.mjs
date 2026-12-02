// Unit tests for the Mini App side of the Telegram-thread title bug
// (2026-12-01): threadTitleOf must never show a relative time as (part
// of) a title, and a target persisted with a stale time suffix
// ("Telegram 14h") must still restore the live thread ("Telegram").
// Run: node --test test_miniapp_titles.mjs   (from the repo root)
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import vm from 'node:vm'

// app.js is a classic browser script with a module.exports guard — but
// the repo package.json is "type": "module", so require() would load it
// as ESM (module undefined, exports never set) and return {}. Run the
// source in a vm context with a CJS-style module object instead; the
// script's own top-level code only touches guarded window/document.
const appSrc = fs.readFileSync(new URL('./mcp/tg_miniapp/app.js', import.meta.url), 'utf8')
const sandbox = {
  module: { exports: {} },
  console,
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
}
sandbox.exports = sandbox.module.exports
sandbox.globalThis = sandbox
vm.createContext(sandbox)
vm.runInContext(appSrc, sandbox, { filename: 'app.js' })
const MiniApp = sandbox.module.exports

test('exports exist', () => {
  for (const name of ['stripRelativeTimeSuffix', 'sameThreadTitle', 'threadTitleOf', 'pickRestoreTarget', 'streamThreadMatches']) {
    assert.equal(typeof MiniApp[name], 'function', name)
  }
})

test('threadTitleOf shows the real name, never a time', () => {
  assert.equal(MiniApp.threadTitleOf({ title: 'Telegram' }), 'Telegram')
  assert.equal(MiniApp.threadTitleOf({ title: 'Telegram 14h' }), 'Telegram')
  assert.equal(MiniApp.threadTitleOf({ title: 'Project Alpha – Tasks 21h' }), 'Project Alpha – Tasks')
  assert.equal(MiniApp.threadTitleOf({ title: 'Main chat just now' }), 'Main chat')
  assert.equal(MiniApp.threadTitleOf({ title: 'Plan packing for graduation trip' }), 'Plan packing for graduation trip')
  assert.equal(MiniApp.threadTitleOf({ title: 'Party Dec 1' }), 'Party Dec 1')
})

test('missing name falls back to Untitled chat, never a time', () => {
  assert.equal(MiniApp.threadTitleOf({ title: '14h' }), 'Untitled chat')
  assert.equal(MiniApp.threadTitleOf({ title: 'just now' }), 'Untitled chat')
  // No title at all keeps the pre-existing generic fallback.
  assert.equal(MiniApp.threadTitleOf({ title: '' }), 'Chat')
  assert.equal(MiniApp.threadTitleOf(null), 'Chat')
})

test('prompt-derived titles are untouched by the strip', () => {
  // Adoption titles come from the prompt (max 60 chars); they must not
  // lose a trailing word that merely looks time-ish without a unit.
  assert.equal(MiniApp.stripRelativeTimeSuffix('Plan packing for graduation trip'), 'Plan packing for graduation trip')
  assert.equal(MiniApp.stripRelativeTimeSuffix('Trading 20 dollars into 1000'), 'Trading 20 dollars into 1000')
})

test('sameThreadTitle bridges stale suffixed targets', () => {
  assert.equal(MiniApp.sameThreadTitle('Telegram', 'Telegram 14h'), true)
  assert.equal(MiniApp.sameThreadTitle('Telegram 14h', 'Telegram'), true)
  assert.equal(MiniApp.sameThreadTitle('Telegram', 'Telegram'), true)
  assert.equal(MiniApp.sameThreadTitle('Telegram', 'Project Alpha – Tasks'), false)
  assert.equal(MiniApp.sameThreadTitle('14h', 'Telegram'), false)
  assert.equal(MiniApp.sameThreadTitle('', 'Telegram'), false)
})

test('pickRestoreTarget restores the live thread from a stale suffixed saved target', () => {
  const chats = [
    { title: 'Main chat', active: false, index: 0, id: null, url: null },
    { title: 'Project Alpha – Tasks', active: true, index: 1, id: null, url: null },
    { title: 'Telegram', active: false, index: 2, id: null, url: null },
  ]
  // The exact pre-fix failure: saved while the title read "Telegram 14h".
  // (Field-wise asserts, not deepEqual: pickRestoreTarget's object is
  // built inside the vm realm, so its prototype differs from this one.)
  const picked = MiniApp.pickRestoreTarget(null, { target: 'Telegram 14h', title: 'Telegram 14h' }, chats)
  assert.equal(picked.target, 'Telegram')
  assert.equal(picked.title, 'Telegram')
  // A stale suffixed deep link also resolves instead of falling through
  // to the active (wrong) thread.
  const viaLink = MiniApp.pickRestoreTarget('Telegram 14h', null, chats)
  assert.equal(viaLink.target, 'Telegram')
  assert.equal(viaLink.title, 'Telegram')
  // Unrelated stale targets still fall through to the active thread.
  const fallback = MiniApp.pickRestoreTarget(null, { target: 'Deleted thread xyz', title: 'Deleted thread xyz' }, chats)
  assert.equal(fallback.target, 'Project Alpha – Tasks')
  assert.equal(fallback.title, 'Project Alpha – Tasks')
})

test('streamThreadMatches joins a stream recorded under a stale suffixed title', () => {
  assert.equal(MiniApp.streamThreadMatches('Telegram 14h', 'Telegram', 'Telegram'), true)
  assert.equal(MiniApp.streamThreadMatches('Telegram', 'Telegram', 'Telegram'), true)
  assert.equal(MiniApp.streamThreadMatches('Other thread', 'Telegram', 'Telegram'), false)
  assert.equal(MiniApp.streamThreadMatches('', 'Telegram', 'Telegram'), true)
})
