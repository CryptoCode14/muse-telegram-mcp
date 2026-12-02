/**
 * Dummy-only unit tests for the Secure Store delete/count driver methods.
 * No browser: only import-time wiring, pure helpers, and input validation
 * (validation throws before requirePage is ever reached). The live
 * delete/count behaviour is proven by the E2E re-run, not here.
 * Run: node test_secure_store_delete.mjs
 */
import { strict as assert } from 'node:assert'
import { SELECTORS, driver, displaySiteFor } from './muse-driver.mjs'

// Selector present (verified live 2026-11-30, entry detail view).
assert.equal(
  SELECTORS.secureStoreDelete,
  'button[data-pel-click="settings_secure_storage_delete_click"]',
)
assert.equal(
  SELECTORS.secureStoreEntrySite,
  '[data-slot="secure-storage-website-identity"]',
)

// Pure helper: scheme-stripped display form (verified live 2026-11-30).
assert.equal(displaySiteFor('https://example.invalid'), 'example.invalid')
assert.equal(displaySiteFor('https://example.invalid/'), 'example.invalid')
assert.equal(displaySiteFor('http://example.invalid/a/'), 'example.invalid/a')
assert.equal(displaySiteFor('example.invalid'), 'example.invalid')
assert.equal(displaySiteFor(''), '')

// Methods wired on the driver singleton.
assert.equal(typeof driver.deleteSecureStore, 'function')
assert.equal(typeof driver.countSecureStoreEntries, 'function')
assert.equal(typeof driver._openSecureStoreTab, 'function')

// Validation throws before any browser work (no page launched).
await assert.rejects(
  () => driver.deleteSecureStore({}),
  /site and username are both required/,
)
await assert.rejects(
  () => driver.deleteSecureStore({ site: 'https://example.invalid' }),
  /site and username are both required/,
)
await assert.rejects(
  () => driver.deleteSecureStore({ username: 'dummy-user' }),
  /site and username are both required/,
)
await assert.rejects(
  () => driver.countSecureStoreEntries({}),
  /site is required/,
)
await assert.rejects(
  () => driver.countSecureStoreEntries({ site: '   ' }),
  /site is required/,
)

console.log('test_secure_store_delete: all assertions passed')
