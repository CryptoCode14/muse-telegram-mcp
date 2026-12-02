/**
 * muse-approvals.mjs
 * ------------------------------------------------------------------
 * Approval handling for muse-telegram-mcp.
 *
 * When Muse wants to act on the owner's behalf (send a message, make a
 * purchase, book something), it shows an inline approval card in the
 * chat and waits. The owner must click Approve or Deny. The driver
 * exposes that card so the approval can be answered from Telegram
 * instead of in the browser.
 *
 * Selectors and button labels from dtthaison/muse-mcp (verified against
 * the live site 2026-10-29):
 *   approval card: [data-testid="hatch-inline-approval-card"]
 *   newest card with an enabled button is the pending one.
 *
 * WORDING (2026-11-30 fix — owner feedback: approvals get stuck on wording).
 * The Muse card does NOT always say "Approve / Always approve / Deny".
 * Observed variants:
 *   once:   "Approve", "Approve once", "Allow", "Allow once",
 *           "Allow for this task", "Approve for this task", "Confirm",
 *           "Yes", "Continue"
 *   always: "Always approve", "Always allow", "Always",
 *           "Always allow for this task", "Allow always", "Approve always"
 *   deny:   "Deny", "Decline", "Reject", "Don't allow", "Do not allow",
 *           "Never allow"
 *   review: "Review" — a GATEWAY, not a decision. Some cards show ONLY
 *           Review (plus maybe Deny); clicking Review reveals the
 *           Allow once / Always allow buttons. Nothing in the old chain
 *           ever clicked Review, so those approvals sat stuck forever
 *           while every surface told the owner to "open the Muse Web UI".
 *
 * Rules (enforced identically in the driver, the Python APIs and the
 * Mini App — see shim_decide.normalize_decision):
 *   - canonical decisions: approve_once | approve_always | deny.
 *   - "review" is never a decision: it opens the review step, then the
 *     pending decision is still resolved to a canonical decision.
 *   - a once decision NEVER clicks an always button, and an always
 *     decision NEVER clicks a one-time button.
 *
 * decideApprovalInPage is the ONE implementation of the button search.
 * It is self-contained (only its argument + the page `document`) so the
 * driver can pass it straight to Playwright's page.evaluate, and the
 * pure helpers below delegate to it with an explicit label list so the
 * same logic is unit-testable in Node with a fake document.
 * ------------------------------------------------------------------
 */

export const APPROVAL_CARD_SELECTOR = '[data-testid="hatch-inline-approval-card"]'
export const APPROVAL_STACK_SELECTOR = '[data-hatch-composer-approval-stack]'

// Back-compat regexes (kept: other code imports them). They describe the
// single-word core only; the real matching is classifyApprovalButton,
// which also covers "Allow once", "Always approve", "Review", etc.
export const DENY_LABELS = /^(deny|decline|reject|don.t allow)$/i
export const APPROVE_LABELS = /^(approve|allow|confirm|yes|continue)$/i

/**
 * Decide what to do with the buttons on one approval card, in the page.
 *
 * arg: { sel, approve, always, mode, labels? }
 *   sel    — card selector (APPROVAL_CARD_SELECTOR)
 *   approve, always — the owner's decision: {approve,always} booleans
 *     always=true  -> want an "always" button only
 *     approve=true -> want a one-time ("once") button only
 *     both false   -> want a "deny" button only
 *   mode   — 'card' (buttons inside approval cards, newest first),
 *            'anywhere' (enabled buttons inside approval cards,
 *            [role="dialog"]s and the composer approval stack only —
 *            page chrome is never a decision, never clicked, never
 *            reported; used after Review opens a dialog),
 *            'review' (click the Review gateway button itself),
 *            'probe' (do not click; report what would happen — used by
 *            the pure helpers / tests).
 *
 * APPROVAL CONTENT (2026-12-01 cards fix — owner: "I need to see what
 * I'm approving or denying ... 'a task needs your review' doesn't tell
 * me squat"). The card's innerText is NOT always the request:
 *   - single-action cards (e.g. a bot's file upload) DO carry the full
 *     request in the card text: title + description + file/size.
 *   - grouped review cards ("25 tasks need review" + Review) carry
 *     ONLY the summary. The 25 items live behind the Review gateway, in
 *     the dialog Review opens ("Bot wants to look up information
 *     online. This is for the scheduled task 'Event Hook:a2a Intake'.").
 *     Nothing ever read that dialog, so every surface downstream
 *     (daemon note, Web App form token, Mini App card) showed the bare
 *     summary.
 *   readApprovalDetailsInPage() is the ONE reader for that content: it
 *   reads the card + stack, and when the card is Review-only it clicks
 *   Review, scrapes the revealed dialog, and best-effort closes it.
 *   It NEVER clicks a decision button. summarizeApprovalCard() derives
 *   { title, details } from a card without clicking: details = card
 *   text when the card has decision buttons, else null (unknown until
 *   the probe runs). deriveApprovalTitle() picks the most informative
 *   line ("X wants to ..." beats the "Allow X to ...?" question).
 *   labels — optional explicit label list; when given, the DOM is not
 *            touched (pure / test path).
 *
 * Returns { status, labels, index, kind }:
 *   clicked        — a decision button was clicked (index/kind set)
 *   review         — no decision button, but a Review button exists
 *                    (index = the Review button, not yet clicked)
 *   review-clicked — mode 'review': the Review button was clicked
 *   nocard         — no approval card on the page (card mode only)
 *   nobutton       — card(s) present, no decision and no Review button
 *   labels         — every enabled button label seen (for the error text)
 */
export function decideApprovalInPage(arg) {
  const a = arg || {}
  const approve = !!a.approve
  const always = !!a.always
  const mode = a.mode || 'card'
  const want = always ? 'always' : approve ? 'once' : 'deny'

  // --- label normalisation + classification (self-contained) ---
  const norm = (s) =>
    String(s == null ? '' : s)
      .replace(/[‘’]/g, "'")
      .toLowerCase()
      .replace(/[_-]+/g, ' ')
      .replace(/[^a-z0-9' ]+/g, ' ')
      .replace(/\s+/g, ' ')
      .trim()
  const wordsOf = (t) => (t ? t.split(' ') : [])
  const classify = (raw) => {
    const t = norm(raw)
    if (!t) return null
    const words = wordsOf(t)
    const first = words[0]
    const has = (w) => words.indexOf(w) !== -1
    // Review gateway (also "Details" — an expander, never a decision).
    if (
      first === 'review' ||
      t === 'details' ||
      t === 'view details' ||
      t === 'show details' ||
      t === 'see details' ||
      t === 'more details'
    ) {
      return 'review'
    }
    // Deny.
    if (
      first === 'deny' ||
      first === 'decline' ||
      first === 'reject' ||
      first === 'refuse' ||
      t === "don't allow" ||
      t === 'dont allow' ||
      t === 'do not allow' ||
      t === 'never allow' ||
      t === "don't approve" ||
      t === 'do not approve' ||
      t === 'never approve' ||
      t === 'no' ||
      t === 'no thanks' ||
      t === 'not now' ||
      t.indexOf("don't allow") === 0 ||
      t.indexOf('do not allow') === 0 ||
      t.indexOf('never allow') === 0
    ) {
      return 'deny'
    }
    // Always: the word always/forever plus an allow/approve verb, or a
    // bare "Always".
    if ((has('always') || has('forever')) && (has('allow') || has('approve'))) {
      return 'always'
    }
    if (t === 'always') return 'always'
    // Once: an approve/allow/confirm/yes/continue verb up front (covers
    // "Approve", "Allow once", "Allow for this task", "Approve once",
    // "Confirm", "Yes", "Continue"), or a bare once-phrase.
    if (
      first === 'approve' ||
      first === 'allow' ||
      first === 'confirm' ||
      first === 'yes' ||
      first === 'continue' ||
      first === 'ok' ||
      t === 'once' ||
      t === 'just once' ||
      t === 'this once' ||
      t === 'one time'
    ) {
      return 'once'
    }
    // Multi-line button (2026-12-01 cards fix): Muse sometimes renders
    // a descriptive button whose action word sits on its LAST line
    // ("Bot wants to look up information online.\nAllow once"). The
    // whole-label checks above fail on those (first word "bot"); the
    // last line is the action. Single-line labels never reach here.
    const lines = String(raw == null ? '' : raw)
      .split(/\r?\n/)
      .map((l) => l.trim())
      .filter(Boolean)
    if (lines.length > 1) {
      const last = classify(lines[lines.length - 1])
      if (last) return last
    }
    return null
  }
  const pick = (labels) => {
    const classes = labels.map(classify)
    const hit = classes.indexOf(want)
    if (hit !== -1) return { action: 'click', index: hit, kind: want }
    const rev = classes.indexOf('review')
    if (rev !== -1) return { action: 'review', index: rev, kind: 'review' }
    return null
  }

  // --- collect candidate buttons ---
  const enabled = (b) =>
    b && !b.disabled && b.getAttribute('aria-disabled') !== 'true'
  const labelOf = (b) => {
    const s = b.innerText != null ? b.innerText : b.textContent || ''
    // Keep line breaks: classify() falls back to a multi-line button's
    // LAST line, and the details probe reads dialog text line by line.
    // Horizontal whitespace is still collapsed per line.
    return String(s)
      .split(/\r?\n/)
      .map((l) => l.replace(/[ \t]+/g, ' ').trim())
      .filter(Boolean)
      .join('\n')
  }
  let labels = null
  let buttons = null // parallel to labels; null on the pure path
  if (Array.isArray(a.labels)) {
    labels = a.labels.map((l) => String(l == null ? '' : l))
    buttons = null
  } else if (mode === 'anywhere') {
    // Card + dialog + approval-stack buttons ONLY (2026-12-01 cards
    // fix, extended 2026-12-01 follow-up). The old code collected
    // every enabled button on the page, so a failed decide reported the
    // whole page chrome as "its buttons are: Main chat, Channels,
    // WhatsApp Channel conversation, ..." — that garbage is what the owner
    // saw on the card. Page chrome is never a decision and must never
    // be clicked or reported; the Review dialog's buttons live in a
    // [role="dialog"], which is still covered here.
    //
    // Rank 2 is the composer approval stack: it lists each queued
    // task's permission as a row ("Allow Bot to connect to
    // example-host over SSH for Event Hook:a2a Intake?"). The merge
    // dropped those rows from the 409 detail when 'anywhere' was
    // scoped to card+dialog, and parse_review_labels lost the
    // permission cores — the stored always-allow then could not match
    // and the bot's queue stalled at 25 with a blocked DM (2026-12-01
    // 15:55). Stack rows are approval UI, not page chrome; they sort
    // AFTER card/dialog buttons, so the button the driver clicks
    // ("Allow once" in the dialog) is unchanged.
    const stackSel = a.stackSel || '[data-hatch-composer-approval-stack]'
    const all = Array.from(document.querySelectorAll('button,[role=button]')).filter(enabled)
    const rank = (b) => {
      try {
        if (b.closest && b.closest(a.sel)) return 0
      } catch (e) { /* fake DOMs may not implement closest */ }
      try {
        if (b.closest && b.closest('[role="dialog"]')) return 1
      } catch (e) { /* ignore */ }
      try {
        if (b.closest && b.closest(stackSel)) return 2
      } catch (e) { /* ignore */ }
      return 3
    }
    const scoped = all.filter((b) => rank(b) < 3)
    scoped.sort((x, y) => rank(x) - rank(y))
    // Permission rows ("Allow X to ...?") that live outside the card,
    // dialog and stack — e.g. the per-run approval button in the thread
    // — are reported too, AFTER the card/dialog/stack buttons, so the
    // button the driver clicks ("Allow once") is unchanged. Only the
    // permission-question shape matches, so page chrome ("Main chat",
    // "Channels") stays excluded. These rows are the permission cores
    // parse_review_labels needs: without them the 409 detail parsed to
    // cores={} and the stored always-allow could not match (the bot
    // 2026-12-01 15:55). Over-inclusion is fail-closed: extra rows only
    // add tasks/cores the record must cover, so a match gets stricter,
    // never looser.
    const isPermRow = (b) => {
      const t = labelOf(b).trim()
      return /^allow\b/i.test(t) && /\?\s*$/.test(t)
    }
    const permRows = all.filter((b) => rank(b) === 3 && isPermRow(b))
    buttons = scoped.concat(permRows)
    labels = buttons.map(labelOf)
  } else {
    const cards = Array.from(document.querySelectorAll(a.sel)).reverse()
    if (!cards.length) return { status: 'nocard', labels: [], index: -1, kind: null }
    buttons = []
    labels = []
    for (const card of cards) {
      const btns = Array.from(card.querySelectorAll('button,[role=button]')).filter(enabled)
      for (const b of btns) {
        buttons.push(b)
        labels.push(labelOf(b))
      }
    }
  }

  // --- decide ---
  const found = pick(labels)
  if (mode === 'probe') {
    if (!found) return { status: 'nobutton', labels, index: -1, kind: null }
    return { status: found.action === 'click' ? 'would-click' : 'review', labels, index: found.index, kind: found.kind }
  }
  if (mode === 'review') {
    if (found && found.action === 'review' && buttons) {
      buttons[found.index].click()
      return { status: 'review-clicked', labels, index: found.index, kind: 'review' }
    }
    if (found && found.action === 'click' && buttons) {
      buttons[found.index].click()
      return { status: 'clicked', labels, index: found.index, kind: found.kind }
    }
    return { status: 'nobutton', labels, index: -1, kind: null }
  }
  if (!found) return { status: 'nobutton', labels, index: -1, kind: null }
  if (found.action === 'review') {
    return { status: 'review', labels, index: found.index, kind: 'review' }
  }
  if (buttons) buttons[found.index].click()
  return { status: 'clicked', labels, index: found.index, kind: found.kind }
}

/** Normalise one button label the same way the page function does. */
export function normalizeApprovalLabel(label) {
  return String(label == null ? '' : label)
    .replace(/[‘’]/g, "'")
    .toLowerCase()
    .replace(/[_-]+/g, ' ')
    .replace(/[^a-z0-9' ]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
}

/**
 * Classify one button label: 'once' | 'always' | 'deny' | 'review' | null.
 * Single source of truth for the taxonomy; delegates to the page
 * function on the pure (labels) path so tests and the driver agree.
 */
export function classifyApprovalButton(label) {
  // Probe once per want: the probe reports 'would-click' only for the
  // kind it was asked for, and 'review' for a Review button under any
  // want — so three probes recover the full classification.
  const probes = [
    { approve: true, always: true }, // want 'always'
    { approve: true, always: false }, // want 'once'
    { approve: false, always: false }, // want 'deny'
  ]
  for (const p of probes) {
    const r = decideApprovalInPage({
      sel: APPROVAL_CARD_SELECTOR,
      approve: p.approve,
      always: p.always,
      mode: 'probe',
      labels: [label],
    })
    if (r.status === 'would-click') return r.kind
    if (r.status === 'review') return 'review'
  }
  return null
}

/**
 * Pick a button from a label list for a decision.
 * Returns { action: 'click'|'review', index, kind } or null.
 * `approve`/`always` mirror the shim decide booleans.
 */
export function pickApprovalButton(labels, approve, always) {
  const r = decideApprovalInPage({
    sel: APPROVAL_CARD_SELECTOR,
    approve: !!approve,
    always: !!always,
    mode: 'probe',
    labels: Array.isArray(labels) ? labels : [],
  })
  if (r.status === 'would-click') return { action: 'click', index: r.index, kind: r.kind }
  if (r.status === 'review') return { action: 'review', index: r.index, kind: 'review' }
  return null
}

/**
 * Derive the card title: the one line that says what is being asked.
 * Prefers the "X wants to ..." sentence (who + what), then the
 * "Allow X to ...?" question, then the first line. Capped at 160 chars
 * so a title stays a title. Pure; never invents content.
 */
export function deriveApprovalTitle(text) {
  const lines = String(text == null ? '' : text)
    .split(/\r?\n/)
    .map((l) => l.replace(/\s+/g, ' ').trim())
    .filter(Boolean)
  if (!lines.length) return ''
  const cap = (s) => (s.length > 160 ? s.slice(0, 157).trimEnd() + '…' : s)
  const wants = lines.find((l) => /\bwants to\b/i.test(l))
  if (wants) return cap(wants)
  const allow = lines.find((l) => /^allow\b/i.test(l))
  if (allow) return cap(allow)
  return cap(lines[0])
}

/**
 * Strip trailing button-label lines from scraped approval text
 * ("See details", "Allow once", "Deny", "Review", ...). The dialog
 * Muse reveals behind Review mixes the request text with its buttons;
 * the buttons are not content. Pure.
 */
export function stripApprovalButtonLines(text) {
  const lines = String(text == null ? '' : text)
    .split(/\r?\n/)
    .map((l) => l.trim())
  // Drop trailing blank lines, then trailing button labels (and any
  // blank lines between them). Interior blank lines are kept, so
  // paragraph breaks in the request text survive.
  while (lines.length && !lines[lines.length - 1]) lines.pop()
  while (lines.length) {
    const last = lines[lines.length - 1]
    if (!last) { lines.pop(); continue }
    // A trailing "Allow X to ...?" line is a permission row (content),
    // not a decision button: the revealed text lists each queued task's
    // permission as a question, and stripping it hid the scope the
    // always-allow matcher needs (2026-12-01: the probe returned
    // details null because the only extra stack line was the permission
    // row and it was stripped here as a button).
    if (/\?\s*$/.test(last)) break
    if (classifyApprovalButton(last)) lines.pop()
    else break
  }
  return lines.join('\n')
}

/**
 * Summarise a card WITHOUT clicking anything. Returns
 * { title, details, needsReview }:
 *   - card with decision buttons: details = the card text itself (the
 *     full request is already on the card).
 *   - Review-only card: details = null — the content is behind Review
 *     and genuinely unknown until readApprovalDetailsInPage() runs.
 *   - no card text: title '', details null.
 * Pure; safe to call on every poll.
 */
export function summarizeApprovalCard(cardText, buttons) {
  const text = String(cardText == null ? '' : cardText).trim()
  const labels = Array.isArray(buttons) ? buttons : []
  const kinds = labels.map(classifyApprovalButton)
  const hasDecision = kinds.some((k) => k === 'once' || k === 'always' || k === 'deny')
  return {
    title: deriveApprovalTitle(text),
    details: hasDecision && text ? text : null,
    needsReview: !hasDecision && kinds.indexOf('review') !== -1,
  }
}

/**
 * Read the FULL approval content in the page, including what hides
 * behind the Review gateway. Self-contained (only its argument + the
 * page `document`) so the driver can pass it straight to Playwright's
 * page.evaluate — it must not reference module scope.
 *
 * NEVER clicks a decision button. When the newest card is Review-only
 * ("N tasks need review") the content is usually NOT behind its Review
 * button: the individual task card sits above it in the same thread,
 * already expanded with its full request — read that sibling card
 * first (no click). Only when no sibling per-task card exists does it
 * click Review, scrape the revealed dialog (or the card if it expanded
 * in place), then best-effort close the dialog (Close button, else an
 * Escape keydown). A dialog left open is not fatal: the decide path
 * searches cards + dialogs, so the approval stays decidable; the
 * result reports dialogClosed so callers know.
 *
 * Returns { cardText, buttons, stackText, dialogText, reviewClicked,
 * dialogClosed }. dialogText is the raw revealed text (buttons
 * included); the driver strips button lines + derives title/details.
 */
export async function readApprovalDetailsInPage(arg) {
  const a = arg || {}
  const sel = a.sel || '[data-testid="hatch-inline-approval-card"]'
  const stackSel = a.stackSel || '[data-hatch-composer-approval-stack]'
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
  const enabled = (b) =>
    b && !b.disabled && b.getAttribute('aria-disabled') !== 'true'
  const labelOf = (b) => {
    const s = b.innerText != null ? b.innerText : b.textContent || ''
    return String(s)
      .split(/\r?\n/)
      .map((l) => l.replace(/[ \t]+/g, ' ').trim())
      .filter(Boolean)
      .join('\n')
  }
  // Minimal local classifier (self-contained: cannot import the module
  // one). Mirrors the taxonomy: review gateway vs decision verbs.
  const kindOf = (raw) => {
    const t = String(raw == null ? '' : raw)
      .replace(/[‘’]/g, "'")
      .toLowerCase()
      .replace(/[_-]+/g, ' ')
      .replace(/[^a-z0-9' \n]+/g, ' ')
      .replace(/[ \t]+/g, ' ')
      .trim()
    if (!t) return null
    const lines = t.split('\n').map((l) => l.trim()).filter(Boolean)
    const last = lines.length ? lines[lines.length - 1] : t
    const first = t.split(' ')[0]
    const lastFirst = last.split(' ')[0]
    const isReview = (s, f) =>
      f === 'review' || s === 'details' || s === 'view details' ||
      s === 'show details' || s === 'see details' || s === 'more details'
    if (isReview(t, first) || isReview(last, lastFirst)) return 'review'
    const words = t.split(' ')
    const has = (w) => words.indexOf(w) !== -1
    if (
      first === 'deny' || first === 'decline' || first === 'reject' ||
      first === 'refuse' || lastFirst === 'deny' || lastFirst === 'decline'
    ) return 'deny'
    if ((has('always') || has('forever')) && (has('allow') || has('approve'))) return 'always'
    if (t === 'always' || last === 'always') return 'always'
    if (
      first === 'approve' || first === 'allow' || first === 'confirm' ||
      first === 'yes' || first === 'continue' || first === 'ok' ||
      lastFirst === 'approve' || lastFirst === 'allow'
    ) return 'once'
    return null
  }

  const cards = Array.from(document.querySelectorAll(sel)).reverse()
  let card = null
  for (const c of cards) {
    const hasEnabled = Array.from(c.querySelectorAll('button,[role=button]')).some(enabled)
    if (hasEnabled) { card = c; break }
  }
  if (!card) {
    return { cardText: null, buttons: [], stackText: null, dialogText: null, reviewClicked: false, dialogClosed: false }
  }
  const cardText = (card.innerText || '').trim() || null
  const buttons = Array.from(card.querySelectorAll('button,[role=button]')).filter(enabled).map(labelOf)
  let stackText = null
  try {
    const st = document.querySelector(stackSel)
    if (st) stackText = (st.innerText || '').trim() || null
  } catch (e) { /* stack is best-effort */ }

  const kinds = buttons.map(kindOf)
  const hasDecision = kinds.some((k) => k === 'once' || k === 'always' || k === 'deny')
  const reviewIdx = kinds.indexOf('review')
  if (hasDecision || reviewIdx === -1) {
    // Full request is already on the card, or there is no Review
    // gateway to open: nothing to probe, never click anything.
    return { cardText, buttons, stackText, dialogText: null, reviewClicked: false, dialogClosed: false }
  }

  // Review-only card: the content is usually NOT behind this card's
  // Review gateway at all. A live DOM survey (2026-12-01) showed
  // TWO cards: the grouped summary ("N tasks need review" + Review)
  // and, above it in the same thread, the individual task card already
  // expanded with its full request ("Allow Bot to connect to ...?
  // Bot wants to ..."). The summary's Review button does nothing
  // observable when clicked (no dialog ever opens, card text never
  // grows), so clicking it and polling for a dialog returns null.
  // Read the newest sibling per-task card instead; only fall back to
  // clicking Review when no sibling card exists (another rendering
  // may genuinely hide its content behind a dialog).
  for (const sib of cards) {
    if (sib === card) continue
    const sibText = (sib.innerText || '').trim() || null
    if (!sibText || sibText === cardText) continue
    const sibKinds = Array.from(sib.querySelectorAll('button,[role=button]'))
      .filter(enabled).map(labelOf).map(kindOf)
    const sibHasDecision = sibKinds.some((k) => k === 'once' || k === 'always' || k === 'deny')
    if (sibHasDecision) {
      return { cardText, buttons, stackText, dialogText: sibText, reviewClicked: false, dialogClosed: true }
    }
  }

  // No sibling per-task card: open the gateway and read what it reveals.
  const cardBtns = Array.from(card.querySelectorAll('button,[role=button]')).filter(enabled)
  cardBtns[reviewIdx].click()
  // Re-query the card fresh on every poll: clicking Review re-renders
  // the card in place (React replaces the node), so the `card` handle
  // captured above goes stale and its innerText never grows — the probe
  // then reported dialogText null even though the reveal had happened
  // (2026-12-01: reviewClicked true, details null, twice).
  const freshCardText = () => {
    try {
      const cards = Array.from(document.querySelectorAll(sel)).reverse()
      for (const c of cards) {
        const hasEnabled = Array.from(c.querySelectorAll('button,[role=button]')).some(enabled)
        if (hasEnabled) return (c.innerText || '').trim() || null
      }
    } catch (e) { /* ignore */ }
    return null
  }
  // Poll budget covers a slow reveal: the decide path polls 8x700ms
  // (5.6s), so the fallback probe polls 12x500ms (6s) before giving
  // up on a dialog that never appears.
  let dialogText = null
  for (let i = 0; i < 12; i++) {
    await sleep(500)
    let dlg = null
    try { dlg = document.querySelector('[role="dialog"]') } catch (e) { /* ignore */ }
    if (dlg) {
      dialogText = (dlg.innerText || '').trim() || null
      if (dialogText) break
    }
    // Or the card expanded in place: its text grew past the summary.
    const now = freshCardText()
    if (now && cardText && now !== cardText) { dialogText = now; break }
  }

  // Best-effort close: a Close/Done/Back button in the dialog, else
  // Escape. If neither works the dialog stays open — decidable, and
  // dialogClosed: false says so honestly.
  let dialogClosed = false
  try {
    const dlg = document.querySelector('[role="dialog"]')
    if (!dlg) {
      dialogClosed = true
    } else {
      const closer = Array.from(dlg.querySelectorAll('button,[role=button]'))
        .filter(enabled)
        .find((b) => /^(close|done|back|×|✕)$/i.test(labelOf(b)))
      if (closer) {
        closer.click()
        await sleep(400)
        dialogClosed = !document.querySelector('[role="dialog"]')
      } else {
        document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
        await sleep(400)
        dialogClosed = !document.querySelector('[role="dialog"]')
      }
    }
  } catch (e) { /* close is best-effort */ }

  return { cardText, buttons, stackText, dialogText, reviewClicked: true, dialogClosed }
}

export default {
  APPROVAL_CARD_SELECTOR,
  APPROVAL_STACK_SELECTOR,
  DENY_LABELS,
  APPROVE_LABELS,
  decideApprovalInPage,
  normalizeApprovalLabel,
  classifyApprovalButton,
  pickApprovalButton,
  deriveApprovalTitle,
  stripApprovalButtonLines,
  summarizeApprovalCard,
  readApprovalDetailsInPage,
}
