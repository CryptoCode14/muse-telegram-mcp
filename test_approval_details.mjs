// test_approval_details.mjs — review-card CONTENT tests (2026-12-01).
// Run: node --test test_approval_details.mjs
// Covers muse-approvals.mjs (deriveApprovalTitle, stripApprovalButtonLines,
// summarizeApprovalCard, readApprovalDetailsInPage with a fake DOM, the
// multi-line last-line classify, and the 'anywhere' page-chrome exclusion)
// and app.js summarizeApprovalForCard. No browser, no network, no live shim.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  decideApprovalInPage,
  classifyApprovalButton,
  deriveApprovalTitle,
  stripApprovalButtonLines,
  summarizeApprovalCard,
  readApprovalDetailsInPage,
  APPROVAL_CARD_SELECTOR,
} from './muse-approvals.mjs'

// ---------------------------------------------------------------- fake DOM
function fakeButton(label, opts = {}) {
  const b = {
    innerText: label,
    textContent: label,
    disabled: !!opts.disabled,
    _aria: opts.ariaDisabled || null,
    getAttribute(n) { return n === 'aria-disabled' ? b._aria : null },
    clicked: false,
    click() { b.clicked = true; if (opts.onClick) opts.onClick(b) },
    closest(sel) {
      if (opts.scope === 'card' && String(sel).includes('hatch-inline-approval-card')) return {}
      if (opts.scope === 'dialog' && String(sel).includes('dialog')) return {}
      if (opts.scope === 'stack' && String(sel).includes('approval-stack')) return {}
      return null
    },
  }
  return b
}
function fakeCard(buttons, text) {
  return {
    innerText: text != null ? text : buttons.map((b) => b.innerText).join('\n'),
    querySelectorAll: () => buttons,
  }
}

// Stateful fake document for the details probe: clicking Review opens a
// dialog; dispatching Escape closes it (like the real React dialog).
function probeDoc({ cardButtons, cardText, dialogText, stackText }) {
  let dialog = null
  const doc = {
    _dialogOpened: 0,
    _escapeSeen: 0,
    querySelector(sel) {
      if (String(sel).includes('dialog')) return dialog
      if (String(sel).includes('approval-stack')) {
        return stackText ? { innerText: stackText } : null
      }
      return null
    },
    querySelectorAll(sel) {
      if (String(sel).includes('hatch-inline-approval-card')) return [card]
      if (sel === 'button,[role=button]') {
        return [...cardButtons, ...(dialog ? dialog._buttons : [])]
      }
      return []
    },
    dispatchEvent(ev) {
      if (ev && ev.key === 'Escape') {
        doc._escapeSeen += 1
        dialog = null // the dialog's Escape handler closes it
        return true
      }
      return false
    },
  }
  const card = fakeCard(cardButtons, cardText)
  // Rebind: the card object is created after doc references it above via
  // closure over `card` — querySelectorAll closes over the same binding.
  doc.querySelectorAll = (sel) => {
    if (String(sel).includes('hatch-inline-approval-card')) return [card]
    if (sel === 'button,[role=button]') {
      return [...cardButtons, ...(dialog ? dialog._buttons : [])]
    }
    return []
  }
  return { doc, card, openDialog() { dialog = { innerText: dialogText, _buttons: [], querySelectorAll: () => [] }; doc._dialogOpened += 1 } }
}

async function withDoc(doc, fn) {
  const prevDoc = globalThis.document
  const prevKE = globalThis.KeyboardEvent
  globalThis.document = doc
  globalThis.KeyboardEvent = class KeyboardEvent {
    constructor(type, init = {}) { this.type = type; this.key = init.key || '' }
  }
  try { return await fn() } finally {
    globalThis.document = prevDoc
    globalThis.KeyboardEvent = prevKE
  }
}

// ---------------------------------------------------------------- title
test('deriveApprovalTitle: prefers the "X wants to ..." sentence', () => {
  assert.equal(
    deriveApprovalTitle('Allow Bot to upload this file and create a public link?\n\nBot wants to upload formwork-halo-preview.jpg to storage so you can open it in a browser via a shareable link.\nAllow\nDeny'),
    'Bot wants to upload formwork-halo-preview.jpg to storage so you can open it in a browser via a shareable link.',
  )
  assert.equal(
    deriveApprovalTitle("Bot wants to look up information online.\nThis is for the scheduled task 'Event Hook:a2a Intake'."),
    'Bot wants to look up information online.',
  )
})

test('deriveApprovalTitle: allow-question, then first line; empty stays empty', () => {
  assert.equal(deriveApprovalTitle('Allow Bot to access web.telegram.org?\n\nAllow this browser task to access this sensitive site.'), 'Allow Bot to access web.telegram.org?')
  assert.equal(deriveApprovalTitle('25 tasks need review\n\nReview'), '25 tasks need review')
  assert.equal(deriveApprovalTitle(''), '')
  assert.equal(deriveApprovalTitle(null), '')
})

test('deriveApprovalTitle: caps a runaway line at 160 chars', () => {
  const long = 'Bot wants to ' + 'x'.repeat(300)
  const t = deriveApprovalTitle(long)
  assert.ok(t.length <= 161)
  assert.ok(t.endsWith('…'))
})

// ---------------------------------------------------------------- strip
test('stripApprovalButtonLines: drops trailing button labels only', () => {
  assert.equal(
    stripApprovalButtonLines("Bot wants to look up information online.\nThis is for the scheduled task 'Event Hook:a2a Intake'.\nSee details\nAllow once\nDeny"),
    "Bot wants to look up information online.\nThis is for the scheduled task 'Event Hook:a2a Intake'.",
  )
  assert.equal(
    stripApprovalButtonLines('Allow Bot to upload this file?\n\nBot wants to upload a.jpg.\nAllow\nDeny'),
    'Allow Bot to upload this file?\n\nBot wants to upload a.jpg.',
  )
  // No trailing buttons: untouched.
  assert.equal(stripApprovalButtonLines('Just some text.\nMore text.'), 'Just some text.\nMore text.')
})

// ---------------------------------------------------------------- summary
test('summarizeApprovalCard: decision card carries its own details', () => {
  const s = summarizeApprovalCard(
    'Allow Bot to upload this file and create a public link?\n\nBot wants to upload a.jpg to Muse storage.\nAllow\nDeny',
    ['Allow', 'Deny'],
  )
  assert.equal(s.details, 'Allow Bot to upload this file and create a public link?\n\nBot wants to upload a.jpg to Muse storage.\nAllow\nDeny')
  assert.equal(s.needsReview, false)
  assert.equal(s.title, 'Bot wants to upload a.jpg to Muse storage.')
})

test('summarizeApprovalCard: Review-only card has NO details until probed', () => {
  const s = summarizeApprovalCard('25 tasks need review\n\nReview', ['Review'])
  assert.equal(s.details, null)
  assert.equal(s.needsReview, true)
  assert.equal(s.title, '25 tasks need review')
})

test('summarizeApprovalCard: no card, no title, no details', () => {
  assert.deepEqual(summarizeApprovalCard(null, []), { title: '', details: null, needsReview: false })
})

// ---------------------------------------------------------------- classify
test('classify: multi-line button classifies on its last line', () => {
  assert.equal(classifyApprovalButton('Bot wants to look up information online.\nAllow once'), 'once')
  assert.equal(classifyApprovalButton("Bot wants to look up information online.\nThis is for the scheduled task 'Event Hook:a2a Intake'."), null)
  assert.equal(classifyApprovalButton('Something\nDeny'), 'deny')
  assert.equal(classifyApprovalButton('Something\nSee details'), 'review')
})

// ---------------------------------------------------------------- anywhere
test('decideApprovalInPage anywhere: page chrome is never clicked or reported', () => {
  const allowOnce = fakeButton('Allow once', { scope: 'card' })
  const mainChat = fakeButton('Main chat')
  const channels = fakeButton('Channels')
  const connect = fakeButton('Allow Bot to connect to...')
  const all = [allowOnce, mainChat, channels, connect]
  withDoc({
    querySelectorAll(sel) {
      if (String(sel).includes('hatch-inline-approval-card')) return [fakeCard([allowOnce])]
      if (sel === 'button,[role=button]') return all
      return []
    },
  }, () => {
    const r = decideApprovalInPage({ sel: APPROVAL_CARD_SELECTOR, approve: true, always: false, mode: 'anywhere' })
    assert.equal(r.status, 'clicked')
    assert.equal(allowOnce.clicked, true)
    assert.equal(mainChat.clicked, false)
    assert.ok(!r.labels.includes('Main chat'))
    assert.ok(!r.labels.includes('Channels'))
    assert.ok(!r.labels.includes('Allow Bot to connect to...'))
  })
})

test('decideApprovalInPage anywhere: no card/dialog match means nobutton, not a page click', () => {
  const mainChat = fakeButton('Main chat')
  withDoc({
    querySelectorAll(sel) {
      if (String(sel).includes('hatch-inline-approval-card')) return []
      if (sel === 'button,[role=button]') return [mainChat]
      return []
    },
  }, () => {
    const r = decideApprovalInPage({ sel: APPROVAL_CARD_SELECTOR, approve: true, always: false, mode: 'anywhere' })
    assert.equal(r.status, 'nobutton')
    assert.deepEqual(r.labels, [])
    assert.equal(mainChat.clicked, false)
  })
})

// ---------------------------------------------------------------- probe
test('readApprovalDetailsInPage: Review-only card reveals the dialog, never decides', async () => {
  const review = fakeButton('Review', { scope: 'card' })
  const allowOnce = fakeButton('Allow once', { scope: 'dialog' })
  const deny = fakeButton('Deny', { scope: 'dialog' })
  const dialogText = "Bot wants to look up information online.\nThis is for the scheduled task 'Event Hook:a2a Intake'.\nSee details\nAllow once\nDeny"
  const { doc, openDialog } = probeDoc({
    cardButtons: [review],
    cardText: '25 tasks need review\n\nReview',
    dialogText,
  })
  review.click = () => { review.clicked = true; openDialog() }
  // dialog buttons exist once open; wire them into the fake dialog
  const r = await withDoc(doc, () =>
    readApprovalDetailsInPage({ sel: APPROVAL_CARD_SELECTOR, stackSel: '[data-hatch-composer-approval-stack]' }))
  assert.equal(r.cardText, '25 tasks need review\n\nReview')
  assert.equal(r.reviewClicked, true)
  assert.ok(r.dialogText && r.dialogText.includes("Bot wants to look up information online."))
  assert.ok(r.dialogText.includes("scheduled task 'Event Hook:a2a Intake'"))
  assert.equal(r.dialogClosed, true)
  assert.equal(allowOnce.clicked, false)
  assert.equal(deny.clicked, false)
})

test('readApprovalDetailsInPage: decision card is never clicked', async () => {
  const allowOnce = fakeButton('Allow once', { scope: 'card' })
  const deny = fakeButton('Deny', { scope: 'card' })
  const { doc } = probeDoc({
    cardButtons: [allowOnce, deny],
    cardText: 'Allow Bot to upload a.jpg?\n\nBot wants to upload a.jpg.\nAllow\nDeny',
  })
  const r = await withDoc(doc, () =>
    readApprovalDetailsInPage({ sel: APPROVAL_CARD_SELECTOR, stackSel: '[data-hatch-composer-approval-stack]' }))
  assert.equal(r.reviewClicked, false)
  assert.equal(r.dialogText, null)
  assert.equal(allowOnce.clicked, false)
  assert.equal(deny.clicked, false)
})

test('readApprovalDetailsInPage: no card, no probe', async () => {
  const { doc } = probeDoc({ cardButtons: [], cardText: null })
  // Empty card list: override the doc to return no cards at all.
  doc.querySelectorAll = (sel) => []
  const r = await withDoc(doc, () =>
    readApprovalDetailsInPage({ sel: APPROVAL_CARD_SELECTOR, stackSel: '[data-hatch-composer-approval-stack]' }))
  assert.equal(r.cardText, null)
  assert.equal(r.reviewClicked, false)
  assert.deepEqual(r.buttons, [])
})


// ---------------------------------------------------------------- app.js loader
// app.js is a classic browser bundle: no ESM exports, it publishes
// window.MiniApp. Load it in a vm sandbox with a stub window so the
// tests can reach its pure helpers (e.g. summarizeApprovalForCard).
function loadMiniAppExports() {
  const appPath = path.join(path.dirname(fileURLToPath(import.meta.url)),
    'mcp', 'tg_miniapp', 'app.js')
  const code = readFileSync(appPath, 'utf8')
  const sandbox = { window: { addEventListener() {} }, console }
  vm.createContext(sandbox)
  vm.runInContext(code, sandbox, { filename: appPath })
  return sandbox.window.MiniApp
}

// ---------------------------------------------------------------- app.js
test('app.js summarizeApprovalForCard: Bot grouped card', async () => {
  const { summarizeApprovalForCard } = loadMiniAppExports()
  const s = summarizeApprovalForCard({
    approval: '25 tasks need review\n\nReview',
    title: 'Bot wants to look up information online.',
    details: "Bot wants to look up information online.\nThis is for the scheduled task 'Event Hook:a2a Intake'.\nAllow once\nDeny",
    buttons: ['Review'],
  })
  assert.equal(s.title, 'Bot wants to look up information online.')
  assert.ok(s.preview.includes('Bot wants to look up information online.'))
  assert.ok(s.full.includes("Event Hook:a2a Intake"))
  assert.equal(s.needsExpand, true)
  assert.equal(s.hasDetails, true)
  assert.equal(s.alwaysAvailable, false) // grouped review: no Always option
  assert.equal(s.isReviewSummary, false)
})

test('app.js summarizeApprovalForCard: Bot single-action card', async () => {
  const { summarizeApprovalForCard } = loadMiniAppExports()
  const s = summarizeApprovalForCard({
    approval: 'Allow Bot to upload this file and create a public link?\n\nBot wants to upload a.jpg to Muse storage.\nAllow\nDeny',
    title: 'Bot wants to upload a.jpg to Muse storage.',
    details: 'Allow Bot to upload this file and create a public link?\n\nBot wants to upload a.jpg to Muse storage.\nAllow\nDeny',
    buttons: ['Allow', 'Deny'],
  })
  assert.equal(s.title, 'Bot wants to upload a.jpg to Muse storage.')
  assert.equal(s.hasDetails, true)
  assert.equal(s.alwaysAvailable, false) // Allow/Deny only, no Always on this card
})

test('app.js summarizeApprovalForCard: old server shape never disables buttons; missing details is honest', async () => {
  const { summarizeApprovalForCard } = loadMiniAppExports()
  const old = summarizeApprovalForCard({ approval: '25 tasks need review\n\nReview' })
  assert.equal(old.alwaysAvailable, true) // no button list: assume available
  assert.equal(old.isReviewSummary, true)
  assert.equal(old.hasDetails, false)
})

// ---------------------------------------------------------------- Bot follow-up (2026-12-01)
// The merged driver stopped reporting the stack permission row, so the
// live 409 detail parsed to (tasks, cores={}) and the stored
// always-allow could not match — queue stalled at 25 with a blocked DM
// at 15:55 while the bot drained. And the details probe returned null
// twice (reviewClicked true, dialogClosed true) on the same card.
test('stripApprovalButtonLines: keeps trailing "Allow X to ...?" permission rows', () => {
  assert.equal(
    stripApprovalButtonLines("Bot wants to contact a remote server.\nThis is for the scheduled task 'Event Hook:a2a Intake'.\nAllow Bot to connect to example-host over SSH for Event Hook:a2a Intake?\nSee details\nAllow once\nDeny"),
    "Bot wants to contact a remote server.\nThis is for the scheduled task 'Event Hook:a2a Intake'.\nAllow Bot to connect to example-host over SSH for Event Hook:a2a Intake?",
  )
  // A permission row is content even when it is the ONLY trailing line.
  assert.equal(
    stripApprovalButtonLines('25 tasks need review\nAllow Bot to connect to example-host over SSH for Event Hook:a2a Intake?'),
    '25 tasks need review\nAllow Bot to connect to example-host over SSH for Event Hook:a2a Intake?',
  )
  // Plain decision buttons are still stripped.
  assert.equal(
    stripApprovalButtonLines("Bot wants to look up information online.\nSee details\nAllow once\nDeny"),
    'Bot wants to look up information online.',
  )
})

test('decideApprovalInPage anywhere: stack permission rows are reported, after dialog, never clicked first', () => {
  const allowOnce = fakeButton('Allow once', { scope: 'dialog' })
  const stackRow = fakeButton('Allow Bot to connect to example-host over SSH for Event Hook:a2a Intake?', { scope: 'stack' })
  const mainChat = fakeButton('Main chat')
  const all = [allowOnce, stackRow, mainChat]
  withDoc({
    querySelectorAll(sel) {
      if (String(sel).includes('hatch-inline-approval-card')) return [fakeCard([allowOnce])]
      if (sel === 'button,[role=button]') return all
      return []
    },
  }, () => {
    const r = decideApprovalInPage({ sel: APPROVAL_CARD_SELECTOR, approve: true, always: false, mode: 'anywhere' })
    // The dialog's "Allow once" is clicked (first once button); the
    // stack row is only REPORTED, in the labels, after the dialog's.
    assert.equal(r.status, 'clicked')
    assert.equal(allowOnce.clicked, true)
    assert.equal(stackRow.clicked, false)
    assert.ok(r.labels.includes('Allow Bot to connect to example-host over SSH for Event Hook:a2a Intake?'))
    assert.ok(r.labels.indexOf('Allow once') < r.labels.indexOf('Allow Bot to connect to example-host over SSH for Event Hook:a2a Intake?'))
    assert.ok(!r.labels.includes('Main chat'))
  })
})

test('decideApprovalInPage anywhere: always-probe reports stack rows but clicks nothing', () => {
  const stackRow = fakeButton('Allow Bot to connect to example-host over SSH for Event Hook:a2a Intake?', { scope: 'stack' })
  const review = fakeButton('Review', { scope: 'card' })
  withDoc({
    querySelectorAll(sel) {
      if (String(sel).includes('hatch-inline-approval-card')) return [fakeCard([review])]
      if (sel === 'button,[role=button]') return [review, stackRow]
      return []
    },
  }, () => {
    const r = decideApprovalInPage({ sel: APPROVAL_CARD_SELECTOR, approve: true, always: true, mode: 'anywhere' })
    assert.equal(r.status, 'review')
    assert.equal(stackRow.clicked, false)
    assert.ok(r.labels.includes('Allow Bot to connect to example-host over SSH for Event Hook:a2a Intake?'))
  })
})

test('readApprovalDetailsInPage: card node replaced on Review click (in-place re-render) still reveals text', async () => {
  // Live 2026-12-01: the probe clicked Review, found no dialog
  // and reported dialogText null — the card re-renders in place, so
  // the captured card handle goes stale. The probe must re-query.
  const review = fakeButton('Review', { scope: 'card' })
  let expanded = false
  const cardV1 = fakeCard([review], '25 tasks need review\n\nReview')
  const cardV2 = fakeCard([review], "Bot wants to contact a remote server.\nThis is for the scheduled task 'Event Hook:a2a Intake'.\nSee details\nAllow once\nDeny")
  review.click = () => { review.clicked = true; expanded = true }
  const doc = {
    querySelector(sel) { return null },
    querySelectorAll(sel) {
      if (String(sel).includes('hatch-inline-approval-card')) return [expanded ? cardV2 : cardV1]
      return []
    },
    dispatchEvent() { return false },
  }
  const r = await withDoc(doc, () =>
    readApprovalDetailsInPage({ sel: APPROVAL_CARD_SELECTOR, stackSel: '[data-hatch-composer-approval-stack]' }))
  assert.equal(r.reviewClicked, true)
  assert.ok(r.dialogText && r.dialogText.includes('Bot wants to contact a remote server.'))
  assert.ok(r.dialogText.includes("scheduled task 'Event Hook:a2a Intake'"))
})

test('readApprovalDetailsInPage: late reveal (after the old 4s budget) is still caught', async () => {
  // Live 2026-12-01: the decide path (8x700ms polls) saw the
  // revealed buttons, but the probe (8x500ms) gave up first and
  // returned details null. The probe now polls 12x500ms.
  const review = fakeButton('Review', { scope: 'card' })
  const dialogText = "Bot wants to contact a remote server.\nThis is for the scheduled task 'Event Hook:a2a Intake'.\nSee details\nAllow once\nDeny"
  const { doc, openDialog } = probeDoc({
    cardButtons: [review],
    cardText: '25 tasks need review\n\nReview',
    dialogText,
  })
  review.click = () => { review.clicked = true }
  // Open the dialog only once the probe has polled for it 9 times —
  // past the old 8-poll budget.
  let polls = 0
  const origQS = doc.querySelector.bind(doc)
  doc.querySelector = (sel) => {
    if (String(sel).includes('dialog')) {
      polls += 1
      if (polls === 9) openDialog()
    }
    return origQS(sel)
  }
  const r = await withDoc(doc, () =>
    readApprovalDetailsInPage({ sel: APPROVAL_CARD_SELECTOR, stackSel: '[data-hatch-composer-approval-stack]' }))
  assert.equal(r.reviewClicked, true)
  assert.ok(r.dialogText && r.dialogText.includes('Bot wants to contact a remote server.'))
})

test('readApprovalDetailsInPage: grouped summary reads the sibling per-task card, never clicks Review', async () => {
  // Live 2026-12-01 DOM survey: TWO cards — the grouped summary
  // ("N tasks need review" + Review) and, above it, the individual task
  // card already expanded with its full request. The summary's Review
  // button does nothing (no dialog ever opens), so the probe must read
  // the sibling card instead of clicking Review and polling a dialog.
  const perTaskText = 'Allow Bot to connect to example-host over SSH for Event Hook:a2a Intake?\nBot wants to contact a network destination. This is for the scheduled task \u201cEvent Hook:a2a Intake\u201d.\nSee details\nAllow once\nDeny'
  const allowOnce = fakeButton('Allow once', { scope: 'card' })
  const deny = fakeButton('Deny', { scope: 'card' })
  const review = fakeButton('Review', { scope: 'card' })
  const perTaskCard = fakeCard([allowOnce, deny], perTaskText)
  const summaryCard = fakeCard([review], '4 tasks need review\n\nReview')
  let reviewClicks = 0
  review.click = () => { reviewClicks += 1 }
  const doc = {
    querySelector(sel) { return null },
    querySelectorAll(sel) {
      // DOM order: per-task card above the summary card.
      if (String(sel).includes('hatch-inline-approval-card')) return [perTaskCard, summaryCard]
      return []
    },
    dispatchEvent() { return false },
  }
  const r = await withDoc(doc, () =>
    readApprovalDetailsInPage({ sel: APPROVAL_CARD_SELECTOR, stackSel: '[data-hatch-composer-approval-stack]' }))
  assert.equal(r.cardText, '4 tasks need review\n\nReview')
  assert.equal(r.reviewClicked, false)
  assert.equal(reviewClicks, 0)
  assert.ok(r.dialogText && r.dialogText.includes('Allow Bot to connect to example-host over SSH for Event Hook:a2a Intake?'))
  assert.ok(r.dialogText.includes("scheduled task \u201cEvent Hook:a2a Intake\u201d"))
  assert.equal(allowOnce.clicked, false)
  assert.equal(deny.clicked, false)
})

test('decideApprovalInPage anywhere: permission-shaped rows outside card/dialog are reported last, chrome still excluded', () => {
  const allowOnce = fakeButton('Allow once', { scope: 'dialog' })
  const permRow = fakeButton('Allow Bot to connect to example-host over SSH for Event Hook:a2a Intake?')
  const mainChat = fakeButton('Main chat')
  const channels = fakeButton('Channels')
  const all = [allowOnce, permRow, mainChat, channels]
  withDoc({
    querySelectorAll(sel) {
      if (String(sel).includes('hatch-inline-approval-card')) return [fakeCard([allowOnce])]
      if (sel === 'button,[role=button]') return all
      return []
    },
  }, () => {
    const r = decideApprovalInPage({ sel: APPROVAL_CARD_SELECTOR, approve: true, always: false, mode: 'anywhere' })
    assert.equal(r.status, 'clicked')
    assert.equal(allowOnce.clicked, true)
    assert.equal(permRow.clicked, false)
    assert.ok(r.labels.includes('Allow Bot to connect to example-host over SSH for Event Hook:a2a Intake?'))
    assert.ok(r.labels.indexOf('Allow once') < r.labels.indexOf('Allow Bot to connect to example-host over SSH for Event Hook:a2a Intake?'))
    assert.ok(!r.labels.includes('Main chat'))
    assert.ok(!r.labels.includes('Channels'))
  })
})
