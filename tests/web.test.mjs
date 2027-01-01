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
  const state = window.mock = { delay, writes: 0, polls: 0, unexpected: [], reviews: [], endpoint: 'http://127.0.0.1:8080/v1' }
  window.confirm = msg => { state.msg = msg; return !!state.allow }
  // Deliberately ignore abort signals to exercise out-of-order completion.
  window.fetch = async (route, opts = {}) => {
    const url = new URL(route, 'https://mock.invalid')
    const key = url.searchParams.get('key')
    const { keep_turns, mode, sync_orca } = JSON.parse(opts.body || '{}')
    let result = {}
    switch (url.pathname) {
      case '/api/ping': case '/api/live': break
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
        result = { config: { enabled: true, base_url: state.endpoint, max_turns_batch: 10 } }
        break
      case '/api/judge/run':
        state.reviews.push(JSON.parse(opts.body))
        await delay(40)
        result = { results: { 1: { ok: true, suspect: true, reason: 'mock' } } }
        break
      case '/api/execute': state.writes++; result = { job_id: 'mock' }; break
      case '/api/job':
        state.polls++
        result = { ok: false, phase: 'error', logs: ['mock failure'] }
        break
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

test('offline web UI, asynchronous previews and job errors', { skip: !chrome && 'Set CHROME_BIN to a Chromium executable to run this test' }, () => {
  const dir = mkdtempSync(join(tmpdir(), 'surgeon-web-'))
  try {
    const page = source.replace(/<link [^>]+>/g, '')
      .replace('<head>', '<head><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; script-src \'nonce-mock\'; connect-src \'none\'">')
      .replace('<script>', () => '<script nonce="mock">(' + mockApi + ')();</script><script nonce="mock">')
      .replace('</body>', () => '<script nonce="mock">(' + checkWeb + ')().then(value => parent.postMessage({value},"*"), e => parent.postMessage({error:String(e)},"*"))</script></body>')
    const html = join(dir, 'mock.html')
    writeFileSync(html, '<!doctype html><meta charset="utf-8"><title>pending</title><body><script>' +
      'const results=[]; addEventListener("message", ({data})=>{ if(data.error) document.title=data.error;' +
      'if(data.value) results.push(data.value);if(results.length===2) document.title=JSON.stringify(results.sort((a,b)=>a-b)) });' +
      'for(const width of [390,1366]){ const frame=document.createElement("iframe"); frame.width=width; frame.height=844;' +
      'frame.srcdoc=' + JSON.stringify(page).replaceAll('<', '\\u003c') + ';document.body.append(frame) }</script>')
    const args = ['--headless', '--no-first-run', '--disable-default-apps', '--disable-sync',
      '--disable-background-networking', '--disable-extensions', '--no-default-browser-check',
      '--host-resolver-rules=MAP * ~NOTFOUND', '--proxy-server=127.0.0.1:1', '--proxy-bypass-list=<-loopback>',
      '--user-data-dir=' + join(dir, 'profile'), '--window-size=1850,940', '--virtual-time-budget=5000',
      '--dump-dom', pathToFileURL(html).href]
    const { status, stdout, stderr } = spawnSync(chrome, args, { cwd: dir, windowsHide: true, timeout: 30000, encoding: 'utf8' })
    assert.equal(status, 0, stderr)
    assert.equal(stdout.match(/<title>(.*?)<\/title>/)?.[1], '[390,1366]')
  } finally {
    assert.equal(dirname(resolve(dir)), resolve(tmpdir()))
    assert.match(basename(dir), /^surgeon-web-[a-z0-9]{6}$/i)
    rmSync(dir, { recursive: true, force: true, maxRetries: 5 })
  }
})
