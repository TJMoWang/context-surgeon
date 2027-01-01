// Run with node --test tests/panel.test.mjs. Only an isolated static page is loaded.
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { basename, dirname, join, resolve } from 'node:path'
import { test } from 'node:test'
import { pathToFileURL } from 'node:url'

const chrome = process.env.CHROME_BIN || [
  process.env.ProgramFiles, process.env['ProgramFiles(x86)'], process.env.LOCALAPPDATA
].filter(Boolean).flatMap(root => [
  join(root, 'Google', 'Chrome', 'Application', 'chrome.exe'),
  join(root, 'Microsoft', 'Edge', 'Application', 'msedge.exe')
]).find(existsSync)
const source = readFileSync(new URL('../orca-plugin/panel/index.html', import.meta.url), 'utf8')

// This host runs inside the offline page. There is no worker, network transport or database.
function mockHost() {
  const turns = Array.from({ length: 300 }, (_, n) => ({
    turn_index: n + 1, user_step_idx: n * 2, last_step_idx: 2 * n + 1,
    user_text: '请在这里保留这一轮对话',
    assistant_text: '🌐测试回复 ' + '无空格的很长一段话'.repeat(n % 4 ? 5 : 20),
    assistant_highlight_spans: [[1, 3, '高亮']],
    thinking_preview: '示例 <img src=x onerror=alert(1)>',
    thinking_highlight_spans: [[0, 2, '示例', '" onclick="alert(1)']],
    safety_suspect: n % 5 === 0, safety_reason: '示例标签', safety_severity: 'soft',
  }))
  const sessions = ['a', 'b', 'c'].map((key, n) => ({
    key, title: '示例项目 · 这是一场很长的讨论 '.repeat(8),
    source: n === 0 ? 'codex' : 'orca', harness: n === 1 ? 'agy' : 'codex',
    harness_label: ['Codex', 'Orca · AGY', 'Orca · Codex'][n], conv_id: key,
    step_count: n === 1 ? 600 : 300, max_step_idx: 599,
    capabilities: { snapshot_create: true, semantic_judge: true, offline_required: n !== 0 }
  }))
  const detail = key => ({ session: sessions.find(s => s.key === key), timeline: { turns }, health: { ok: true } })
  const preview = (step, offline = false) => ({ preview: {
    keep_turns: step, delete_turns: 300 - step, expected_turn_ids: ['synthetic'],
    needs_orca_offline: offline, boundary_assistant_preview: '示例回复',
    keep_max_step: step, keep_step_count: step + 1, delete_steps: 599 - step,
    delete_gen_metadata: 1, delete_executor_metadata: 2
  } })
  const calls = []
  const api = {
    listSessions: () => ({ sessions, activeKey: 'a' }),
    getDetail: ({ key }) => detail(key),
    judgeConfig: () => ({ config: { enabled: true, base_url: 'https://example.invalid/v1' } }),
    preview: ({ key, keepTurns, keepMaxStep }) => preview(keepTurns ?? keepMaxStep, key === 'c'),
  }
  window.confirm = () => true
  window.orca = { host: { async call(method, { name, input }) {
    if (method !== 'plugin.request' || !Object.hasOwn(api, name)) throw new Error('Unmocked ' + name)
    calls.push({ name, input })
    return { output: await api[name](input) }
  } } }
  window.fixture = { calls, api, detail, preview }
}

async function checkPanel() {
  const { calls, api, detail, preview } = window.fixture
  const $ = s => document.querySelector(s)
  const check = (ok, message) => { if (!ok) throw new Error(message) }
  const switchTo = key => {
    $('#sessionSelect').value = key
    $('#sessionSelect').dispatchEvent(new Event('change'))
  }
  const hotkey = key => document.dispatchEvent(new KeyboardEvent('keydown', { key }))
  const tick = () => new Promise(resolve => setTimeout(resolve, 10))
  const fits = () => {
    for (const e of document.querySelectorAll('.shell, .topbar, .list, .footer, .turn:nth-last-child(2), .turn-head, .actions')) {
      check(e.scrollWidth <= e.clientWidth + 1, 'overflow: ' + e.className + ' at ' + innerWidth)
    }
  }

  await tick()
  check(document.querySelectorAll('.turn').length === 300, 'timeline did not load')
  check($('.turn-a mark')?.textContent === '测试', 'Unicode offset')
  check(!$('.turn img, .turn [onclick]'), 'unsafe HTML')
  const render = api.getDetail
  const staleList = Promise.withResolvers()
  const list = api.listSessions
  api.listSessions = () => staleList.promise
  $('#btnRefresh').click()
  api.listSessions = list
  $('#btnRefresh').click()
  await tick()
  staleList.resolve({ sessions: [] })
  await tick()
  check($('#sessionSelect').value === 'a' && $('.turn'), 'stale list replaced current')
  hotkey('/')
  check(document.activeElement === $('#sessionSelect'), 'selector shortcut')
  $('#btnSafetyOnly').click()
  check(document.querySelectorAll('.turn:not([hidden])').length === 60, 'filter')
  $('#btnSafetyOnly').click()
  const delayed = Promise.withResolvers()
  api.getDetail = ({ key }) => key === 'b' ? delayed.promise : detail(key)
  const staleJudge = Promise.withResolvers()
  api.judgeRun = () => staleJudge.promise
  let prompt = ''
  window.confirm = msg => { prompt = msg; return false }
  $('[data-judge]').click()
  await tick()
  check(prompt.includes('example.invalid/v1') && prompt.includes('提问、回复') && prompt.includes('思考摘录'), 'incomplete disclosure')
  check(!calls.some(c => c.name === 'judgeRun'), 'cancelled review submitted')
  const oldConfig = api.judgeConfig
  api.judgeConfig = () => ({ config: { enabled: false } })
  window.confirm = msg => { prompt = msg; return true }
  $('[data-judge]').click()
  await tick()
  check(!calls.some(c => c.name === 'judgeRun'), 'disabled review submitted')
  api.judgeConfig = oldConfig
  $('[data-judge]').click()
  await tick()
  const review = calls.filter(c => c.name === 'judgeRun')
  check(review.length === 1 && review[0].input.turnIndex === 1 &&
    review[0].input.confirmedBaseUrl === 'https://example.invalid/v1', 'wrong review target')
  switchTo('b')
  check($('#btnSnap').disabled && !$('#cleanZ'), 'old actions left enabled')
  switchTo('c')
  await tick()
  delayed.resolve(detail('b'))
  staleJudge.resolve({ results: { 1: { ok: true, suspect: true, reason: 'stale' } } })
  await tick()
  check($('#metaText').textContent.includes('Orca · Codex') && !$('.semantic-hits'), 'stale response')
  const slow = Promise.withResolvers()
  const originalPreview = api.preview
  api.preview = input => input.keepTurns === 2 ? slow.promise : originalPreview(input)
  const opened = $('details')
  opened.open = true
  $('[data-cut="2"]').click()
  $('[data-cut="3"]').click()
  await tick()
  slow.resolve(preview(2))
  await tick()
  check($('#cutTitle').textContent.includes('保留前 3 轮'), 'stale preview replaced current')
  check(opened.isConnected && opened.open, 'card rebuilt on selection')
  fits()
  hotkey('Escape')
  check($('#btnApply').disabled && !$('#cutFooter').classList.contains('visible'), 'preview not cancelled')
  const late = Promise.withResolvers()
  api.preview = () => late.promise
  $('[data-cut="1"]').click()
  hotkey('Escape')
  late.resolve(preview(1))
  await tick()
  check($('#btnApply').disabled, 'cancelled preview re-enabled')
  api.preview = () => preview(21)
  $('[data-cut="1"]').click()
  await tick()
  check($('#btnApply').disabled && $('#cutTitle').classList.contains('error'), 'mismatched preview')
  api.preview = originalPreview
  const job = Promise.withResolvers()
  api.executeJob = () => job.promise
  $('[data-cut="299"]').click()
  await tick()
  $('#btnApply').click()
  $('#btnApply').click()
  const jobs = calls.filter(c => c.name === 'executeJob')
  check(jobs.length === 1 && jobs[0].input.action === 'codex_orca_truncate' && jobs[0].input.syncOrca, 'duplicate or wrong write')
  check(prompt.includes('强制结束') && prompt.includes('其他会话') && prompt.includes('默认不建 Codex'), 'missing offline warning')
  job.resolve({ ok: true, job_id: 'fake' })
  await tick()
  check($('#btnApply').disabled && !$('#sessionSelect').disabled, 'job controls not reset')
  api.getDetail = render
  switchTo('a')
  await tick()
  api.codexExecute = () => ({ ok: false, code: 'thread_in_use' })
  $('[data-cut="2"]').click()
  await tick()
  $('#btnApply').click()
  await tick()
  check($('#toast').textContent.includes('归档接管'), 'Codex lock guidance')
  const write = calls.find(c => c.name === 'codexExecute').input
  check(write.id === 'a' && write.keepTurns === 2 && !write.makeBackup && write.mode === 'revert'
    && write.expectedTurnIds[0] === 'synthetic', 'Codex payload')
  api.getDetail = () => ({ ok: false, error: '<img src=x>' })
  switchTo('b')
  await tick()
  check($('#btnSnap').disabled && $('#btnApply').disabled && !$('.list img'), 'unsafe error reset')
  api.getDetail = render
  switchTo('c')
  await tick()
  switchTo('b')
  await tick()
  $('[data-cut="597"]').click()
  await tick()
  fits()
  check($('#cutTitle').textContent.includes('保留 598 步'), 'step preview')
  return [innerWidth, matchMedia('(prefers-color-scheme: dark)').matches]
}

const page = source
  .replace('<head>', `<head><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'none'">`)
  .replace('<script>', `<script>(${mockHost})();</script><script>`)
  .replace('</body>', `<script>(${checkPanel})().then(
    value => parent.postMessage({value}, '*'),
    err => parent.postMessage({error: String(err)}, '*')
  )</script></body>`)

for (const dark of [false, true]) {
  test(`isolated panel at two widths (${dark ? 'dark' : 'light'})`, { skip: !chrome && 'Set CHROME_BIN to run the browser tests' }, () => {
    const dir = mkdtempSync(join(tmpdir(), 'surgeon-panel-'))
    try {
      const html = join(dir, 'mock.html')
      writeFileSync(html, `<!doctype html><meta charset="utf-8"><title>pending</title>
        <style>body{margin:0;display:flex;gap:12px}iframe{border:0;height:800px;flex:none}</style>
        <body><script>
        const results = []
        addEventListener('message', ({data}) => {
          if (data.error) document.title = data.error
          if (data.value) results.push(data.value)
          if (results.length === 2) document.title = JSON.stringify(results.sort())
        })
        for (const w of [244, 550]) {
          const frame = document.createElement('iframe')
          frame.width = w
          frame.srcdoc = ${JSON.stringify(page).replaceAll('<', '\\u003c')}
          document.body.append(frame)
        }
        </script>`)
      const args = ['--headless', '--no-first-run', '--disable-default-apps', '--disable-sync',
        '--disable-background-networking', '--disable-extensions', '--no-default-browser-check',
        '--host-resolver-rules=MAP * ~NOTFOUND', '--proxy-server=127.0.0.1:1', '--proxy-bypass-list=<-loopback>',
        '--user-data-dir=' + join(dir, 'profile'), '--window-size=850,880', '--virtual-time-budget=5000',
        '--dump-dom', ...(dark ? ['--force-dark-mode'] : []), pathToFileURL(html).href]
      const { status, stdout, stderr } = spawnSync(chrome, args, { cwd: dir, windowsHide: true, timeout: 30000, encoding: 'utf8' })
      assert.equal(status, 0, stderr)
      assert.equal(stdout.match(/<title>(.*?)<\/title>/)?.[1], JSON.stringify([[244, dark], [550, dark]]))
    } finally {
      assert.equal(dirname(resolve(dir)), resolve(tmpdir()))
      assert.match(basename(dir), /^surgeon-panel-[a-z0-9]{6}$/i)
      rmSync(dir, { recursive: true, force: true, maxRetries: 5 })
    }
  })
}
