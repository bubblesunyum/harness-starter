#!/usr/bin/env node
// Exercise the template page's pull button by running its real script in node's vm.
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import vm from 'node:vm'

const page = readFileSync(new URL('../template/dashboard/index.html', import.meta.url), 'utf8')

// Structure: a static button beside #runs (never inside its rerendered
// markup), hidden until the live script reveals it, and a status note with
// its own dismiss control under the header.
assert.match(page, /<button[^>]*id="pullBtn"[^>]*hidden/)
assert.match(page, /<button[^>]*id="pullBtn"[^>]*><i><\/i>/)
// The button names the autostash contract: stash, rebase, reapply, and
// what each kind of conflict does.
const pullBtnTag = page.match(/<button[^>]*id="pullBtn"[^>]*>/)[0]
assert.match(pullBtnTag, /stash/i)
assert.match(pullBtnTag, /rebase/i)
assert.match(pullBtnTag, /reapply/i)
assert.match(page, /<div[^>]*id="pullNote"[^>]*role="status"/)
assert.match(page, /<span id="pullText"><\/span>/)
assert.match(page, /id="pullDismiss"[^>]*aria-label="dismiss pull result"/)
assert.match(page, /\.runs button\[hidden\]\s*\{\s*display:\s*none/)
assert.match(page, /header,\s*\.backlog,\s*\.board,\s*\.harness,\s*#pullNote/)
assert.match(page, /white-space:\s*pre-wrap/)
const runsAssign = page.indexOf("$('runs').innerHTML")
assert.ok(runsAssign > page.indexOf('id="pullBtn"'), 'pull button stays out of the rerendered runs markup')
const polling = page.indexOf('Below the polling line')
assert.ok(polling > 0 && page.indexOf("$('pullBtn').hidden = false", polling) > polling)
assert.ok(page.indexOf('id="pullNote"') < page.indexOf('id="backlog"'))
// The note's text is set as text, never markup, and only the dismiss
// control clears it — selecting git's output must not dismiss it.
const live = page.slice(polling)
assert.ok(live.includes("$('pullDismiss').addEventListener('click', clearPullNote)"))
assert.ok(!/pullNote'\)\.addEventListener\('click'/.test(live), 'clicks on the note must not dismiss it')

// The note state lives above the polling line so the frozen artifact keeps
// it; the live block never redefines draw.
assert.ok(!page.includes('drawBeforePull'), 'no draw monkeypatch')
const noteComment = page.indexOf('/* ---- pull note ---')
const pollingComment = page.indexOf('/* ---- polling ---')
assert.ok(noteComment > 0 && pollingComment > noteComment)
const noteSource = page.slice(noteComment, pollingComment)
assert.ok(noteSource.includes('function showPullNote(text, project, root, ok)'))
assert.ok(noteSource.includes('function drawPullNote(d)'))
assert.ok(noteSource.includes('d.root'), 'the note is keyed on root, not the display name')
const drawDef = page.indexOf('function draw(d) {')
assert.ok(drawDef > pollingComment, 'draw is defined after the note state it uses')
const drawEnd = page.indexOf('/* Monotonic draw generation', drawDef)
assert.ok(drawEnd > drawDef)
assert.ok(page.slice(drawDef, drawEnd).includes('drawPullNote(d)'), 'draw repaints the pull note like the other drawX')
assert.ok(live.includes('r.summary'), 'success shows the server summary')
assert.ok(live.includes('r.root'), 'results carry the checkout root')
// Layout: edge to edge with the column (no horizontal padding), 16px below
// like the header.
// A `margin` shorthand here would undo the column's margin-inline: auto.
assert.doesNotMatch(page.match(/#pullNote \{\s*display[^}]*\}/)[0], /(padding|margin):/)
assert.match(page, /#pullNote \{\s*display[^}]*margin-bottom:\s*16px/)

const liveStart = page.indexOf("      $('pullBtn').hidden = false", polling)
const liveEnd = page.indexOf('\n      tick()', liveStart)
assert.ok(liveStart > 0 && liveEnd > liveStart)
const liveSource = page.slice(liveStart, liveEnd)
// Outdated helpers live below the polling line with the live script, so the
// frozen artifact (everything up to the polling line) carries no outdated
// claim. The pull press and the pulse share the one isOutdated helper, and
// the missing-key case has its own needsRestartToPull; one
// noteOutdatedPull shows the note on both outdated paths.
const outdatedStart = page.indexOf('/* ---- outdated board')
const outdatedEnd = page.indexOf('/* A dropped poll', outdatedStart)
assert.ok(outdatedStart > 0 && outdatedEnd > outdatedStart)
const outdatedSource = page.slice(outdatedStart, outdatedEnd)
assert.ok(outdatedSource.includes('function isOutdated(d)'))
assert.ok(outdatedSource.includes('function needsRestartToPull(d)'))
assert.ok(outdatedSource.includes('function noteOutdatedPull(btn, project, root)'))
assert.ok(liveSource.includes("needsRestartToPull(lastLedger)"), 'the no-POST path uses the missing-key helper')
assert.ok(liveSource.includes("await noteOutdatedPull(btn, '', '')"), 'the no-POST path shares the outdated note')
assert.ok(liveSource.includes('await noteOutdatedPull(btn, r.project, r.root)'), 'a rootless reply shares the outdated note')
// The poll awaits the outdated tip but never lets a slow /identity write
// after a newer draw: the generation guard drops the late write.
assert.ok(page.includes('const html = await outdatedTip()'), 'the tip resolves inside the poll')
assert.ok(page.includes('tipGen !== drawGen'), 'a late tip never lands after a newer draw')
assert.ok(!page.slice(0, page.indexOf('/* ---- polling ---')).includes('outdated'),
  'the frozen artifact must not claim to be outdated')

function makeEl() {
  const classes = new Set()
  const el = {
    hidden: true,
    disabled: false,
    textContent: '',
    classList: {
      add(...c) { c.forEach((x) => classes.add(x)) },
      remove(...c) { c.forEach((x) => classes.delete(x)) },
      toggle(c, force) {
        if (force === undefined) {
          if (classes.has(c)) { classes.delete(c); return false }
          classes.add(c); return true
        }
        if (force) { classes.add(c); return true }
        classes.delete(c); return false
      },
      contains(c) { return classes.has(c) },
    },
    listeners: {},
    addEventListener(t, fn) { (el.listeners[t] ??= []).push(fn) },
    fire(t, ...args) { for (const fn of el.listeners[t] ?? []) fn(...args) },
  }
  return el
}

function setup() {
  const nodes = {}
  const $ = (id) => (nodes[id] ??= makeEl())
  $('pullLabel').textContent = 'pull'
  $('pullBtn')
  $('pullNote')
  $('pullText')
  $('pullDismiss')
  const fetches = []
  let pending = null
  const timers = new Map()
  let nextTimer = 1
  let identityCalls = 0
  let identityRoot = '/a'
  let identityShouldFail = false
  const ctx = vm.createContext({
    $,
    location: {port: '7123'},
    esc: (s) => String(s).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;'),
    lastLedger: null,
    fetch(url, opts) {
      fetches.push({url, opts})
      if (url === 'identity') {
        identityCalls++
        if (identityShouldFail) return Promise.reject(new Error('no identity'))
        return Promise.resolve({json: async () => ({root: identityRoot, pid: 1, token: 't'})})
      }
      assert.equal(url, 'worktree/pull')
      return pending()
    },
    setTimeout(fn, ms) { const id = nextTimer++; timers.set(id, {fn, ms}); return id },
    clearTimeout(id) { timers.delete(id) },
  })
  vm.runInContext(noteSource, ctx)
  vm.runInContext(outdatedSource, ctx)
  vm.runInContext(liveSource, ctx)
  const flush = async () => { for (let i = 0; i < 30; i++) await new Promise((r) => setImmediate(r)) }
  const respond = (resolve, payload) => resolve({json: async () => payload})
  return {nodes, $, ctx, fetches, timers, flush, respond,
    get pending() { return pending }, set pending(v) { pending = v },
    get identityCalls() { return identityCalls },
    set identityRoot(v) { identityRoot = v },
    set identityShouldFail(v) { identityShouldFail = v }}
}

const noteText = (s) => s.nodes.pullText.textContent
const noteVisible = (s) => !s.nodes.pullNote.hidden
const A = {project: 'A', root: '/a'}
const B = {project: 'B', root: '/b'}

// The button is revealed by the live script only.
{
  const s = setup()
  assert.equal(s.nodes.pullBtn.hidden, false)
}

// A press goes busy at once and clears the previous note.
{
  const s = setup()
  s.nodes.pullNote.hidden = false
  s.nodes.pullText.textContent = 'old news'
  let resolve
  s.pending = () => new Promise((r) => { resolve = r })
  s.nodes.pullBtn.fire('click')
  assert.equal(s.nodes.pullNote.hidden, true, 'a press clears the previous note at once')
  assert.equal(s.nodes.pullBtn.disabled, true)
  assert.equal(s.nodes.pullLabel.textContent, 'pulling…')
  assert.ok(s.nodes.pullBtn.classList.contains('running'))
  s.respond(resolve, {ok: true, project: 'A', root: '/a', output: 'ok', summary: 'already up to date'})
  await s.flush()
  assert.equal(s.nodes.pullBtn.disabled, false)
  assert.equal(s.nodes.pullLabel.textContent, 'pull')
}

// A failure shows git's text in full and survives repaints of the same root.
{
  const s = setup()
  s.ctx.drawPullNote(A)
  let resolve
  s.pending = () => new Promise((r) => { resolve = r })
  s.nodes.pullBtn.fire('click')
  s.respond(resolve, {ok: false, project: 'A', root: '/a', error: 'CONFLICT (content): boom\nsecond line'})
  await s.flush()
  assert.ok(noteVisible(s))
  assert.equal(noteText(s), 'CONFLICT (content): boom\nsecond line')
  assert.ok(s.nodes.pullNote.classList.contains('pull-fail'))
  s.ctx.drawPullNote(A)
  s.ctx.drawPullNote(A)
  assert.ok(noteVisible(s), 'a failure persists across repaints')
  assert.equal(noteText(s), 'CONFLICT (content): boom\nsecond line')
}

// A failure for A shown while viewing A gains the "A: " prefix on a switch
// to B, loses it on the way back — and a same-named B never fools it.
{
  const s = setup()
  s.ctx.drawPullNote(A)
  let resolve
  s.pending = () => new Promise((r) => { resolve = r })
  s.nodes.pullBtn.fire('click')
  s.respond(resolve, {ok: false, project: 'A', root: '/a', error: 'CONFLICT (content): boom'})
  await s.flush()
  assert.equal(noteText(s), 'CONFLICT (content): boom')
  s.ctx.drawPullNote(B)
  assert.ok(noteVisible(s))
  assert.equal(noteText(s), 'A: CONFLICT (content): boom')
  s.ctx.drawPullNote(B)
  assert.equal(noteText(s), 'A: CONFLICT (content): boom', 'a failure survives polling after a switch')
  s.ctx.drawPullNote(A)
  assert.equal(noteText(s), 'CONFLICT (content): boom', 'switching back drops the prefix')
  s.ctx.drawPullNote({project: 'A', root: '/b'})
  assert.equal(noteText(s), 'A: CONFLICT (content): boom', 'same display name, other root: still prefixed')
  s.nodes.pullDismiss.fire('click')
  assert.equal(s.nodes.pullNote.hidden, true, 'the dismiss control clears the note')
}

// A result arriving after a switch names its checkout at once.
{
  const s = setup()
  s.ctx.drawPullNote(A)
  let resolve
  s.pending = () => new Promise((r) => { resolve = r })
  s.nodes.pullBtn.fire('click')
  s.ctx.drawPullNote(B)
  s.respond(resolve, {ok: false, project: 'A', root: '/a', error: 'CONFLICT (content): boom'})
  await s.flush()
  assert.ok(noteVisible(s))
  assert.equal(noteText(s), 'A: CONFLICT (content): boom')
}

// A switch clears a success naming a checkout no longer on screen, and
// resets the button's dot with it.
{
  const s = setup()
  s.ctx.drawPullNote(A)
  let resolve
  s.pending = () => new Promise((r) => { resolve = r })
  s.nodes.pullBtn.fire('click')
  s.respond(resolve, {ok: true, project: 'A', root: '/a', output: 'first\nlast line', summary: 'pulled 1 commit'})
  await s.flush()
  assert.ok(noteVisible(s))
  assert.equal(noteText(s), 'pulled 1 commit', 'success shows the summary, not git’s last line')
  assert.ok(s.nodes.pullBtn.classList.contains('ok'))
  s.ctx.drawPullNote(B)
  assert.equal(s.nodes.pullNote.hidden, true, 'a switch clears a success from another checkout')
  assert.ok(!s.nodes.pullBtn.classList.contains('ok'), 'the button dot resets on a switch')
}

// A failure's dot resets on a switch too, while the (prefixed) note stays.
{
  const s = setup()
  s.ctx.drawPullNote(A)
  let resolve
  s.pending = () => new Promise((r) => { resolve = r })
  s.nodes.pullBtn.fire('click')
  s.respond(resolve, {ok: false, project: 'A', root: '/a', error: 'boom'})
  await s.flush()
  assert.ok(s.nodes.pullBtn.classList.contains('failed'))
  s.ctx.drawPullNote(B)
  assert.ok(!s.nodes.pullBtn.classList.contains('failed'), 'the failure dot resets on a switch')
  assert.equal(noteText(s), 'A: boom')
}

// Without a summary the page falls back to git's last line, as before.
{
  const s = setup()
  s.ctx.drawPullNote(A)
  let resolve
  s.pending = () => new Promise((r) => { resolve = r })
  s.nodes.pullBtn.fire('click')
  s.respond(resolve, {ok: true, project: 'A', root: '/a', output: 'Updating 1..2\nFast-forward'})
  await s.flush()
  assert.equal(noteText(s), 'Fast-forward')
}

// A success clears itself on its timer.
{
  const s = setup()
  s.ctx.drawPullNote(A)
  let resolve
  s.pending = () => new Promise((r) => { resolve = r })
  s.nodes.pullBtn.fire('click')
  s.respond(resolve, {ok: true, project: 'A', root: '/a', output: 'Updating 1..2\nFast-forward', summary: 'pulled 1 commit'})
  await s.flush()
  assert.ok(noteVisible(s))
  assert.equal(s.timers.size, 1)
  const [{fn, ms}] = [...s.timers.values()]
  assert.equal(ms, 6000)
  fn()
  assert.equal(s.nodes.pullNote.hidden, true, 'a success clears itself')
}

// Outdated: a missing server key means old code that can't pull yet, so a
// press never POSTs worktree/pull and names the restart instead. Merely stale
// still POSTs. An old server's reply without a root field reads the same way,
// never as the raw error.
{
  // One small helper decides outdated: missing key or stale true.
  assert.equal(vm.runInContext('isOutdated({})', setup().ctx), true)
  assert.equal(vm.runInContext('isOutdated({server: {stale: true}})', setup().ctx), true)
  assert.equal(vm.runInContext('isOutdated({server: {stale: false}})', setup().ctx), false)
  // The missing-key case alone decides the restart: stale still pulls.
  assert.equal(vm.runInContext('needsRestartToPull({})', setup().ctx), true)
  assert.equal(vm.runInContext('needsRestartToPull({server: {stale: true}})', setup().ctx), false)
  assert.equal(vm.runInContext('needsRestartToPull({server: {stale: false}})', setup().ctx), false)
  assert.equal(vm.runInContext('needsRestartToPull(null)', setup().ctx), false)
}
{
  const s = setup()
  s.ctx.lastLedger = {root: '/a', project: 'A'}
  s.ctx.drawPullNote({root: '/a', project: 'A'})
  s.nodes.pullBtn.fire('click')
  await s.flush()
  assert.ok(!s.fetches.some((f) => f.url === 'worktree/pull'), 'a missing key never POSTs a pull')
  assert.ok(noteVisible(s))
  assert.match(noteText(s), /running old code that can't pull yet/)
  assert.match(noteText(s), /if \[ -e scripts\/harness \]; then scripts\/harness dashboard --port 7123; else scripts\/h dashboard --port 7123; fi/)
}
{
  // Merely stale still POSTs: the running code may well support it.
  const s = setup()
  s.ctx.lastLedger = {root: '/a', project: 'A', server: {stale: true}}
  s.ctx.drawPullNote({root: '/a', project: 'A'})
  let resolve
  s.pending = () => new Promise((r) => { resolve = r })
  s.nodes.pullBtn.fire('click')
  await Promise.resolve()
  assert.ok(s.fetches.some((f) => f.url === 'worktree/pull'), 'a stale board still POSTs')
  s.respond(resolve, {ok: true, project: 'A', root: '/a', output: 'ok', summary: 'already up to date'})
  await s.flush()
  assert.equal(noteText(s), 'already up to date')
}
{
  // A reply without a root field is an old server: the same outdated note,
  // never the raw error.
  const s = setup()
  s.ctx.lastLedger = {root: '/a', project: 'A', server: {stale: true}}
  s.ctx.drawPullNote({root: '/a', project: 'A'})
  let resolve
  s.pending = () => new Promise((r) => { resolve = r })
  s.nodes.pullBtn.fire('click')
  s.respond(resolve, {ok: false, error: 'not a pending change'})
  await s.flush()
  assert.ok(noteVisible(s))
  assert.match(noteText(s), /running old code that can't pull yet/)
  assert.doesNotMatch(noteText(s), /not a pending change/)
}
{
  // Quoting: a root with a space and a single quote is shell-quoted.
  const quoting = setup()
  quoting.identityRoot = "/tmp/a b'c"
  quoting.ctx.lastLedger = {root: '/a', project: 'A'}
  quoting.ctx.drawPullNote({root: '/a', project: 'A'})
  quoting.nodes.pullBtn.fire('click')
  await quoting.flush()
  assert.ok(quoting.identityCalls === 1)
  assert.ok(noteText(quoting).includes('/tmp/a b'))
  assert.ok(noteText(quoting).includes("'\\''"), 'a single quote is shell-escaped')
}

{
  // A not-ok reply after a landed pull (reapply clash) still reads as a
  // failure: the note persists across repaints and gains the prefix away
  // from its checkout, like any other failure.
  const s = setup()
  s.ctx.drawPullNote(A)
  let resolve
  s.pending = () => new Promise((r) => { resolve = r })
  s.nodes.pullBtn.fire('click')
  const err = 'pulled 2 commits, but your uncommitted changes clashed in file.txt.\n' +
    "A copy is safe in git's stash.\n" +
    'Resolve the marked files then `git stash drop`,\n' +
    'or `git reset --hard` then `git stash pop` to retry.'
  s.respond(resolve, {ok: false, project: 'A', root: '/a', error: err})
  await s.flush()
  assert.ok(noteVisible(s), 'a landed-but-clashed pull shows its note')
  assert.equal(noteText(s), err)
  assert.ok(s.nodes.pullNote.classList.contains('pull-fail'), 'a landed not-ok reads as failure')
  assert.ok(s.nodes.pullBtn.classList.contains('failed'))
  s.ctx.drawPullNote(A)
  s.ctx.drawPullNote(A)
  assert.ok(noteVisible(s), 'a reapply failure persists across repaints')
  s.ctx.drawPullNote(B)
  assert.equal(noteText(s), `A: ${err}`, 'a reapply failure prefixes away from its checkout')
  s.ctx.drawPullNote(A)
  assert.equal(noteText(s), err, 'switching back drops the prefix')
}

{
  // A dirty success carries the edits-back summary and still self-clears.
  const s = setup()
  s.ctx.drawPullNote(A)
  let resolve
  s.pending = () => new Promise((r) => { resolve = r })
  s.nodes.pullBtn.fire('click')
  s.respond(resolve, {ok: true, project: 'A', root: '/a', output: 'ok',
    summary: 'pulled 2 commits, your uncommitted changes are back'})
  await s.flush()
  assert.ok(noteVisible(s))
  assert.equal(noteText(s), 'pulled 2 commits, your uncommitted changes are back')
  assert.ok(s.nodes.pullBtn.classList.contains('ok'))
  assert.equal(s.timers.size, 1)
  const [{fn}] = [...s.timers.values()]
  fn()
  assert.equal(s.nodes.pullNote.hidden, true, 'a dirty success still clears itself')
}

console.log('dashboard pull page: reveal, busy, failure persistence, switch prefixes, button reset, summary and self-clear passed')
console.log('dashboard pull outdated: missing key blocks the POST, stale still pulls, rootless replies and quoting passed')
