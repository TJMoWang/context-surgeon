// node --test tests/web.test.mjs. Static fixtures only: no server, CLI, real profiles or model.
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { basename, dirname, join, resolve } from 'node:path'
import { test } from 'node:test'
import { pathToFileURL } from 'node:url'

const roots = [process.env.ProgramFiles, process.env['ProgramFiles(x86)'], process.env.LOCALAPPDATA]
const candidates = roots.filter(Boolean).flatMap(root => [
  join(root, 'Google', 'Chrome', 'Application', 'chrome.exe'),
  join(root, 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
])
const chrome = [process.env.CHROME_BIN, ...candidates].find(path => path && existsSync(path))
const source = readFileSync(new URL('../web/index.html', import.meta.url), 'utf8')

function mockApi() {
  const sessions = Array.from({ length: 1400 }, (_, n) => ({
    key: 'orca:' + n, source: 'orca', host: 'orca', harness: 'codex', harness_label: 'Orca · Codex',
    conv_id: 'mock-' + n, title: n + ' · 示例会话'.repeat(30), step_count: 320,
    capabilities: { fork: true, sync_orca: true, snapshot_create: true, snapshot_list: true },
  }))
  const turns = Array.from({ length: 320 }, (_, n) => ({
    turn_index: n + 1, turn_id: 'mock-' + n, user_text: '核对会话边界',
    assistant_text: '🐟示例 <img src=x onerror="alert(1)">', assistant_highlight_spans: [[1, 3, '标记']],
    thinking_preview: '模拟', thinking_highlight_spans: [[0, 1, '标记', '"><img src=x>']],
  }))
  const delay = ms => new Promise(resolve => setTimeout(resolve, ms))
  const state = window.mock = {
    delay, writes: 0, polls: 0, liveCalls: 0, live: {}, confirms: [], unexpected: [], reviews: [], deletedSnaps: [],
    snapshots: [
      { dir: 'C:\\mock\\snap1', source: 'antigravity', title: 'Disk Snap', created_at: '2027-01-02 10:00:00', label: 'manual', file_count: 2, total_size: 2048 },
      { kind: 'codex_branch', id: 'branch-1', title: 'Branch 1', created_at: '2027-01-02 10:01:00', model: 'mock', label: 'Codex 备份分支' },
    ],
    endpoint: 'http://127.0.0.1:8080/v1',
    config: () => ({ enabled: true, base_url: state.endpoint, max_turns_batch: 10 }),
    judge: null,
  }
  window.confirm = msg => { state.msg = msg; state.confirms.push(msg); return !!state.allow }
  // Deliberately ignore abort signals to exercise out-of-order completion.
  window.fetch = async (route, opts = {}) => {
    const url = new URL(route, 'https://mock.invalid')
    const key = url.searchParams.get('key')
    const body = JSON.parse(opts.body || '{}')
    const { keep_turns, mode, sync_orca } = body
    let result = {}
    switch (url.pathname) {
      case '/api/ping': break
      case '/api/live': state.liveCalls++; result = { live: state.live }; break
      case '/api/sessions': result = { sessions }; break
      case '/api/session':
        if (key === 'orca:1') await delay(40)
        result = { session: sessions.find(s => s.key === key), timeline: { turns }, health: { ok: true } }
        break
      case '/api/preview':
        if (keep_turns === 310) await delay(40)
        result = { preview: { keep_turns, mode, delete_turns: turns.length - keep_turns,
          total_turns: turns.length, expected_turn_ids: turns.map(t => t.turn_id),
          needs_orca_offline: mode === 'revert' && sync_orca, orca: { delete_items: 1 } } }
        break
      case '/api/judge/config':
        result = { config: await state.config(opts.signal) }
        break
      case '/api/judge/run':
        state.reviews.push(body)
        if (state.judge) { result = await state.judge(body, opts.signal); break }
        await delay(40)
        result = { results: { [body.turn_indices?.[0] ?? 1]: { ok: true, suspect: true, reason: 'mock' } } }
        break
      case '/api/execute': state.writes++; result = { job_id: 'mock' }; break
      case '/api/job':
        state.polls++
        result = { ok: false, phase: 'error', logs: ['mock failure'] }
        break
      case '/api/snapshots': result = { snapshots: state.snapshots }; break
      case '/api/snapshot/delete': {
        state.deletedSnaps.push(body.snapshot_dir)
        state.snapshots = state.snapshots.filter(s => s.dir !== body.snapshot_dir)
        result = { ok: true, deleted: true, freed_bytes: 2048 }
        break
      }
      default: state.unexpected.push(route); throw Error('Blocked ' + route)
    }
    return { ok: true, json: async () => ({ ok: true, ...result }) }
  }
}

async function checkWeb() {
  const $ = selector => document.querySelector(selector)
  const check = (ok, message) => { if (!ok) throw Error(message) }
  const key = k => document.body.dispatchEvent(new KeyboardEvent('keydown', { key: k, bubbles: true }))
  const { delay } = window.mock
  await delay(10)
  check(document.querySelectorAll('.session-item').length === 1400, 'session list')
  $('[data-key="orca:0"]').click()
  await delay(10)
  $('[data-judge]').click()
  await delay(10)
  check(window.mock.msg?.includes(window.mock.endpoint) && window.mock.reviews.length === 0, 'review confirmation or cancellation')
  window.mock.allow = true
  $('[data-judge]').click()
  await delay(10)
  window.mock.allow = false
  check(window.mock.reviews.length === 1 && window.mock.reviews[0].confirmed_base_url === window.mock.endpoint, 'confirmed review endpoint')
  $('[data-key="orca:1"]').click()
  $('[data-key="orca:2"]').click()
  await delay(100)
  check($('#shTitle').textContent.startsWith('2') && !$('.semantic-hits'), 'stale response')
  check($('.turn-assistant mark')?.textContent === '示例' && !$('.turn-card img'), 'Unicode or escaping')
  const details = $('details')
  details.open = true
  $('[data-cut="310"]').click()
  $('[data-cut="319"][data-mode="fork"]').click()
  await delay(100)
  check($('.turn-card.anchor')?.dataset.turn === '319' && details.isConnected && details.open, 'preview race')
  $('#btnExecuteCut').click()
  await delay(10)
  check(window.mock.msg.includes('同步裁切'), 'fork preview reused for revert')
  for (const theme of ['dark', 'light']) {
    check(document.documentElement.dataset.theme === theme, 'theme')
    for (const el of document.querySelectorAll('.app,header,aside,main,.session-header,.action-bar,#turnsWrap,.turn-card:last-child')) {
      check(el.scrollWidth <= el.clientWidth + 1, 'overflow ' + el.className + ' at ' + innerWidth)
    }
    $('#btnTheme').click()
  }
  window.mock.allow = true
  $('#btnExecuteCut').click()
  $('#btnExecuteCut').click()
  await delay(1000)
  check(window.mock.writes === 1 && window.mock.polls === 1 && $('#jobLogs').textContent === 'mock failure', 'job lifecycle')
  check($('.app').inert, 'dialog focus')
  key('Escape')
  key('/')
  check(document.activeElement === $('#searchInput'), 'keyboard focus')
  check(!window.mock.unexpected.length, 'unexpected API call')
  return innerWidth
}

async function checkBatch() {
  const $ = selector => document.querySelector(selector)
  const check = (ok, message) => { if (!ok) throw Error(message) }
  const state = window.mock
  const tick = () => state.delay(10)
  const batch = $('#btnAiBatch'), idle = batch.textContent
  const calls = []
  state.config = () => ({ enabled: true, base_url: state.endpoint, max_turns_batch: 2 })
  state.judge = (body, signal) => new Promise(resolve => {
    const i = body.turn_indices[0]
    calls.push({ ...body, signal, finish: (suspect, error) => resolve({
      ok: true,
      results: { [i]: error ? { ok: false, error } : { ok: true, suspect, reason: 'hit ' + i } },
      errors: error ? [{ turn_index: i, error }] : [],
    }) })
  })
  const sessions = [
    { key: 'orca:0', title: '0', step_count: 13 },
    { key: 'orca:3', title: '3', step_count: 13 },
  ]
  const turns = [10, 11, 12, 13].map(turn_index => ({
    turn_index, turn_id: 't' + turn_index, user_text: 'u',
    assistant_text: turn_index === 11 ? '' : 'reply ' + turn_index,
    thinking_preview: 'mock thought',
  }))
  const baseFetch = window.fetch
  window.fetch = (route, opts) => {
    const url = new URL(route, 'https://mock.invalid')
    if (url.pathname === '/api/sessions') return Promise.resolve({ ok: true, json: async () => ({ ok: true, sessions }) })
    if (url.pathname === '/api/session') return Promise.resolve({
      ok: true, json: async () => ({ ok: true, session: sessions.find(s => s.key === url.searchParams.get('key')), timeline: { turns }, health: { ok: true } }),
    })
    return baseFetch(route, opts)
  }

  await tick()
  $('[data-key="orca:0"]').click()
  await tick()
  // Cancel on OSS confirmation dialog -> zero requests sent
  state.allow = false
  batch.click()
  await tick()
  check(state.confirms.length === 1 && state.confirms[0].includes(state.endpoint) && calls.length === 0, 'batch confirm cancellation')

  // Allow once -> sequential batch runs with ONE confirm and confirmed_base_url on each call
  state.allow = true
  batch.click()
  await tick()
  check(state.confirms.length === 2 && calls.length === 1 && String(calls[0].turn_indices) === '12' && calls[0].confirmed_base_url === state.endpoint, 'sequential batch start')
  check(batch.textContent.includes('(0/2)') && $('[data-judge="10"]').disabled, 'progress & disabled single')
  const think = $('[data-turn="12"] details.think')
  think.open = true
  calls[0].finish(true)
  await tick()
  check(calls.length === 2 && String(calls[1].turn_indices) === '13' && calls[1].confirmed_base_url === state.endpoint && state.confirms.length === 2, 'single confirm for whole batch')
  check(batch.textContent.includes('(1/2)') && $('[data-turn="12"]').textContent.includes('hit 12') && think.open, 'incremental highlight keeps state')
  batch.click()
  await tick()
  check(calls[1].signal.aborted && batch.textContent === idle && $('#toast').textContent.includes('保留已完成的 1 轮'), 'stop keeps completed turn')
  calls[1].finish(true)
  await tick()
  check(!$('[data-turn="13"]')?.textContent.includes('hit 13'), 'aborted late response ignored')

  // Switch session mid-flight cancels old batch without polluting target session
  batch.click()
  await tick()
  $('[data-key="orca:3"]').click()
  await tick()
  check(calls[2].signal.aborted && batch.textContent === idle, 'session switch aborts')
  $('#btnOnlySafety').click()
  batch.click()
  await tick()
  calls[2].finish(true)
  calls[3].finish(true)
  await tick()
  check($('.turn-card')?.dataset.turn === '12' && batch.textContent.includes('(1/2)'), 'live filtered hits')
  calls[4].finish(false)
  await tick()
  check(calls.length === 5 && calls[4].key === 'orca:3' && String(calls[4].turn_indices) === '13', 'sequential completion')
  check(batch.textContent === idle && $('#toast').textContent.includes('检出 1 轮'), 'batch summary')
  $('[data-key="orca:0"]').click()
  await tick()
  check($('.turn-card')?.dataset.turn === '12' && !$('[data-turn="13"]'), 'no stale cache after returning')

  let started = 0
  state.config = () => ({ enabled: true, base_url: state.endpoint })
  for (const error of ['连接 AI 复检端点失败（URLError）', 'HTTP 401', 'HTTP 404']) {
    const before = started
    state.judge = async ({ turn_indices: [i], confirmed_base_url }) => {
      started++
      check(i === 10 && confirmed_base_url === state.endpoint, 'default limit & confirmed_base_url')
      return { ok: true, results: { [i]: { ok: false, error } }, errors: [{ turn_index: i, error }] }
    }
    batch.click()
    await tick()
    check(started === before + 1 && batch.textContent === idle && $('#toast').textContent.includes(error), 'fail fast ' + error)
  }
  let configSignal, releaseConfig
  state.config = signal => new Promise(resolve => { configSignal = signal; releaseConfig = resolve })
  batch.click()
  batch.click()
  releaseConfig({ enabled: true, base_url: state.endpoint, max_turns_batch: 10 })
  await tick()
  check(configSignal.aborted && started === 3 && batch.textContent === idle, 'cancel config lookup')

  state.config = () => ({ enabled: false })
  batch.click()
  await tick()
  check(started === 3 && batch.textContent === idle && $('#toast').textContent.includes('配置并启用'), 'disabled config')

  const visibility = hidden => {
    Object.defineProperty(document, 'hidden', { configurable: true, value: hidden })
    document.dispatchEvent(new Event('visibilitychange'))
  }
  const before = state.liveCalls
  visibility(true)
  await state.delay(6100)
  check(state.liveCalls === before, 'skip polling in hidden document')
  state.live = { unknown: true }
  visibility(false)
  check(state.liveCalls === before + 1, 'refresh on visibility')
  await tick()
  check($('#lblOrca').textContent.includes('状态未知'), 'failed process query must not imply exit')
  state.live = { orca: true, orca_count: 2 }
  await state.delay(6100)
  check(state.liveCalls === before + 2 && $('#lblOrca').textContent.includes('(2)') && !state.unexpected.length,
    'resume one polling timer')

  // Snapshot modal deletion: button only on disk snapshot rows, confirmed delete refreshes list
  $('#btnSnapshots').click()
  await tick()
  const delBtns = document.querySelectorAll('button[data-delete-snap]')
  check(delBtns.length === 1 && delBtns[0].dataset.deleteSnap === 'C:\\mock\\snap1', 'delete button only on disk snapshot')
  state.allow = false
  delBtns[0].click()
  await tick()
  check(state.deletedSnaps.length === 0, 'cancel delete keeps snapshot')
  state.allow = true
  delBtns[0].click()
  await tick()
  check(state.deletedSnaps.length === 1 && state.deletedSnaps[0] === 'C:\\mock\\snap1', 'confirmed delete sent')
  check(document.querySelectorAll('button[data-delete-snap]').length === 0 && $('#toast').textContent.includes('已删除快照'), 'modal refreshed and toast shown')
  $('#closeSnapModal').click()

  // Standalone Codex linked to Orca: info note does not show warning banner, one-click switch jumps to Orca · Codex
  const prevFetch = window.fetch
  const soloCodex = {
    key: 'codex:0', source: 'codex', host: 'standalone', harness: 'codex', harness_label: 'Codex',
    conv_id: 'mock-c0', title: 'Solo Codex', step_count: 1, linked_keys: ['orca:0'],
    capabilities: { health: true, fork: true, sync_orca: false, snapshot_create: true, snapshot_list: true },
  }
  const hostCodex = {
    key: 'orca:0', source: 'orca', host: 'orca', harness: 'codex', harness_label: 'Orca · Codex',
    conv_id: 'mock-c0', title: 'Hosted Codex', step_count: 1, linked_keys: ['codex:0'],
    capabilities: { health: true, fork: true, sync_orca: true, snapshot_create: true, snapshot_list: true },
  }
  window.fetch = async (route, opts) => {
    const u = new URL(route, 'https://mock.invalid')
    if (u.pathname === '/api/sessions') return { ok: true, json: async () => ({ ok: true, sessions: [soloCodex, hostCodex] }) }
    if (u.pathname === '/api/session' && u.searchParams.get('key') === 'codex:0') {
      return { ok: true, json: async () => ({
        ok: true, session: soloCodex, timeline: { turns: turns.slice(0, 1) },
        health: { ok: true, issues: [{ level: 'info', code: 'orca_linked', message: '已关联 Orca' }], stats: {} },
      }) }
    }
    if (u.pathname === '/api/session' && u.searchParams.get('key') === 'orca:0') {
      return { ok: true, json: async () => ({
        ok: true, session: hostCodex, timeline: { turns: turns.slice(0, 1) },
        health: { ok: true, issues: [], stats: {} },
      }) }
    }
    return prevFetch(route, opts)
  }
  $('#btnRefresh').click()
  await tick()
  $('[data-src="codex"]').click()
  await tick()
  $('[data-key="codex:0"]').click()
  await tick()
  check(!$('#healthBannerArea').textContent.trim(), 'info orca_linked must not show warning banner')
  check($('#btnSwitchLinked').style.display === 'inline-flex', 'switch button visible on linked standalone Codex')
  check($('.session-header').scrollWidth <= $('.session-header').clientWidth + 1, 'no header overflow with switch button at ' + innerWidth)
  $('#btnHealth').click()
  await tick()
  check($('#healthModalBody .banner.ok') && $('#healthModalBody .banner.info'), 'health modal shows ok and info banners')
  const modalSwitch = $('#healthModalBody [data-switch-linked="orca:0"]')
  check(Boolean(modalSwitch), 'health modal offers one-click Orca sync switch')
  modalSwitch.click()
  await tick()
  check(!$('#healthModal').classList.contains('visible'), 'health modal closed after switching')
  check($('#shBadge').textContent === 'Orca · Codex' && $('#btnSwitchLinked').style.display === 'none', 'switched to Orca sync view')
  return innerWidth
}

function runWebTest(checkPage, budget = 5000) {
  const dir = mkdtempSync(join(tmpdir(), 'surgeon-web-'))
  try {
    const page = source.replace(/<link [^>]+>/g, '')
      .replace('<head>', '<head><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; script-src \'nonce-mock\'; connect-src \'none\'">')
      .replace('<script>', () => '<script nonce="mock">(' + mockApi + ')();</script><script nonce="mock">')
      .replace('</body>', () => '<script nonce="mock">(' + checkPage + ')().then(value => parent.postMessage({value},"*"), e => parent.postMessage({error:String(e)},"*"))</script></body>')
    const html = join(dir, 'mock.html')
    writeFileSync(html, '<!doctype html><meta charset="utf-8"><title>pending</title><body><script>' +
      'const results=[]; addEventListener("message", ({data})=>{ if(data.error) document.title=data.error;' +
      'if(data.value) results.push(data.value);if(results.length===2) document.title=JSON.stringify(results.sort((a,b)=>a-b)) });' +
      'for(const width of [390,1366]){ const frame=document.createElement("iframe"); frame.width=width; frame.height=844;' +
      'frame.srcdoc=' + JSON.stringify(page).replaceAll('<', '\\u003c') + ';document.body.append(frame) }</script>')
    const args = ['--headless', '--no-first-run', '--disable-default-apps', '--disable-sync',
      '--disable-background-networking', '--disable-extensions', '--no-default-browser-check',
      '--host-resolver-rules=MAP * ~NOTFOUND', '--proxy-server=127.0.0.1:1', '--proxy-bypass-list=<-loopback>',
      '--user-data-dir=' + join(dir, 'profile'), '--window-size=1850,940', '--virtual-time-budget=' + budget,
      '--dump-dom', pathToFileURL(html).href]
    const { status, stdout, stderr } = spawnSync(chrome, args, { cwd: dir, windowsHide: true, timeout: 30000, encoding: 'utf8' })
    assert.equal(status, 0, stderr)
    assert.equal(stdout.match(/<title>(.*?)<\/title>/)?.[1], '[390,1366]')
  } finally {
    assert.equal(dirname(resolve(dir)), resolve(tmpdir()))
    assert.match(basename(dir), /^surgeon-web-[a-z0-9]{6}$/i)
    rmSync(dir, { recursive: true, force: true, maxRetries: 5 })
  }
}

test('offline web UI, asynchronous previews and job errors', { skip: !chrome && 'Set CHROME_BIN to a Chromium executable to run this test' }, () => runWebTest(checkWeb))
test('offline incremental AI review, cancellation, session isolation and live polling',
  { skip: !chrome && 'Set CHROME_BIN to a Chromium executable to run this test' }, () => runWebTest(checkBatch, 15000))
