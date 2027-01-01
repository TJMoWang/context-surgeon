import { execFile, execFileSync, spawn } from 'node:child_process'
import { existsSync, readdirSync, readFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { openNativeFocus } from './lib/native-focus.mjs'

const __dirname = dirname(fileURLToPath(import.meta.url))
const RUNTIME_CONFIG_PATH = join(homedir(), '.context-surgeon', 'runtime.json')
const DEFAULT_PORT = 18765

let stopWorker = null

function readRuntimeConfig() {
  try {
    if (!existsSync(RUNTIME_CONFIG_PATH)) return {}
    const parsed = JSON.parse(readFileSync(RUNTIME_CONFIG_PATH, 'utf8').replace(/^\uFEFF/, ''))
    return parsed && typeof parsed === 'object' ? parsed : {}
  } catch {
    return {}
  }
}

function isRealPython(p) {
  if (!p || typeof p !== 'string') return false
  if (p.toLowerCase().includes('windowsapps')) return false
  return existsSync(p)
}

function findPythonOnPath() {
  const cmd = process.platform === 'win32' ? 'where.exe' : 'which'
  const names = process.platform === 'win32' ? ['python3', 'python'] : ['python3', 'python']
  for (const name of names) {
    try {
      const out = execFileSync(cmd, [name], { encoding: 'utf8', windowsHide: true, timeout: 3000 })
      const lines = out.split(/\r?\n/).map(s => s.trim()).filter(Boolean)
      for (const line of lines) {
        if (isRealPython(line)) return line
      }
    } catch {
      // Ignore missing command
    }
  }
  return ''
}

function resolvePython() {
  const envPy = process.env.CONTEXT_SURGEON_PYTHON || ''
  if (isRealPython(envPy)) return envPy

  const cfg = readRuntimeConfig()
  if (isRealPython(cfg.python_exe)) return cfg.python_exe

  const pathPy = findPythonOnPath()
  if (pathPy) return pathPy

  if (process.platform === 'win32') {
    const local = process.env.LOCALAPPDATA || ''
    const pf = process.env.ProgramFiles || ''
    const candidates = []
    if (local) {
      candidates.push(join(local, 'Python', 'bin', 'python.exe'))
      const progPy = join(local, 'Programs', 'Python')
      if (existsSync(progPy)) {
        try {
          for (const d of readdirSync(progPy).filter(n => /^Python3/i.test(n)).sort().reverse()) {
            candidates.push(join(progPy, d, 'python.exe'))
          }
        } catch { /* ignore */ }
      }
    }
    if (pf && existsSync(pf)) {
      try {
        for (const d of readdirSync(pf).filter(n => /^Python3/i.test(n)).sort().reverse()) {
          candidates.push(join(pf, d, 'python.exe'))
        }
      } catch { /* ignore */ }
    }
    for (const c of candidates) {
      if (isRealPython(c)) return c
    }
  }
  return process.platform === 'win32' ? 'python' : 'python3'
}

function resolveEngineRoot() {
  const envRoot = process.env.CONTEXT_SURGEON_ROOT || ''
  if (envRoot && existsSync(join(envRoot, 'cli.py'))) return resolve(envRoot)

  const siblingRoot = resolve(__dirname, '..')
  if (existsSync(join(siblingRoot, 'cli.py'))) return siblingRoot

  const cfg = readRuntimeConfig()
  if (cfg.engine_root && existsSync(join(cfg.engine_root, 'cli.py'))) {
    return resolve(cfg.engine_root)
  }

  throw new Error('未找到 Context Surgeon 主程序目录。请先运行一次桌面端启动器以自动登记路径，或设置环境变量 CONTEXT_SURGEON_ROOT。')
}

function runCli(args, timeoutMs = 45000) {
  const engineRoot = resolveEngineRoot()
  const cliPath = join(engineRoot, 'cli.py')
  const py = resolvePython()
  return new Promise((resolvePromise, rejectPromise) => {
    execFile(
      py,
      [cliPath, ...args],
      { cwd: engineRoot, timeout: timeoutMs, maxBuffer: 25 * 1024 * 1024, windowsHide: true, encoding: 'utf8' },
      (err, stdout) => {
        const text = (stdout || '').trim()
        if (text) {
          try {
            const parsed = JSON.parse(text)
            // Structured CLI errors (e.g. thread_in_use) also carry a nonzero exit code.
            if (!err || parsed?.ok === false) return resolvePromise(parsed)
          } catch {
            return rejectPromise(new Error('主程序返回的数据格式异常，请检查版本并刷新。'))
          }
        }
        // Neither raw CLI output nor command lines belong in the panel.
        rejectPromise(new Error('没有收到主程序的有效结果，请刷新核对后再操作。'))
      }
    )
  })
}

async function isServerAlive(port) {
  try {
    const res = await fetch(`http://127.0.0.1:${port}/api/ping`, { redirect: 'error', signal: AbortSignal.timeout(500) })
    if (!res.ok) return false
    const data = await res.json()
    return data?.app === 'context-surgeon'
  } catch {
    return false
  }
}

async function ensureWebConsole(query = '') {
  const engineRoot = resolveEngineRoot()
  const serverPath = join(engineRoot, 'server.py')
  const port = DEFAULT_PORT
  const py = resolvePython()
  let alive = await isServerAlive(port)
  const qs = query ? `?${query.replace(/^\?/, '')}` : ''
  const url = `http://127.0.0.1:${port}/${qs}`
  if (!alive) {
    const child = spawn(py, [serverPath, '--port', String(port), '--no-open'], {
      cwd: engineRoot,
      detached: true,
      stdio: 'ignore',
      windowsHide: true
    })
    child.unref()
    for (let i = 0; i < 10; i++) {
      await new Promise(r => setTimeout(r, 150))
      alive = await isServerAlive(port)
      if (alive) break
    }
    if (!alive) throw new Error('无法确认本机 18765 端口运行的是 Context Surgeon，已取消打开页面。')
  }
  if (process.platform === 'win32') {
    const opener = spawn(py, ['-c', 'import os, sys; os.startfile(sys.argv[1])', url], {
      detached: true,
      stdio: 'ignore',
      windowsHide: true
    })
    opener.unref()
  } else {
    const openCmd = process.platform === 'darwin' ? 'open' : 'xdg-open'
    const opener = spawn(openCmd, [url], {
      detached: true,
      stdio: 'ignore'
    })
    opener.unref()
  }
  return { ok: true, url }
}

export default async function activate(orca) {
  const focus = await openNativeFocus()
  let active = true
  stopWorker?.()
  stopWorker = () => {
    active = false
    try { focus?.close() } catch { /* ignore */ }
  }

  async function getActiveOrcaKey() {
    try {
      const ws = focus?.activeWorkspace()
      if (!ws?.id) return null
      const chatId = focus.activeChatId(ws.id)
      return chatId ? `orca:${chatId}` : null
    } catch {
      return null
    }
  }

  orca.panels.handle('listSessions', async (input) => {
    const args = input?.refresh ? ['list-sessions', '--refresh'] : ['list-sessions']
    const data = await runCli(args)
    const activeKey = await getActiveOrcaKey()
    return { ...data, activeKey }
  })

  orca.panels.handle('getDetail', async (input) => {
    const key = input?.key || (await getActiveOrcaKey())
    if (!key) return { ok: true, session: null, timeline: { turns: [] }, health: { ok: true, issues: [] }, snapshots: [] }
    return runCli(['detail', '--key', String(key)])
  })

  orca.panels.handle('preview', async (input) => {
    const key = String(input.key || '')
    const args = ['preview', '--key', key]
    if (input.keepTurns !== undefined) args.push('--keep-turns', String(input.keepTurns))
    else args.push('--keep-max-step', String(input.keepMaxStep))
    if (input.mode) args.push('--mode', String(input.mode))
    if (input.syncOrca === false) args.push('--no-sync-orca')
    return runCli(args)
  })

  orca.panels.handle('getHealth', async (input) => {
    return runCli(['health', '--key', String(input?.key || '')])
  })

  orca.panels.handle('openNative', async (input) => {
    return runCli(['open-native', '--key', String(input?.key || '')])
  })

  orca.panels.handle('judgeConfig', async () => {
    const data = await runCli(['judge-config'])
    if (!data?.ok) return data
    const { enabled, base_url } = data.config
    return { ok: true, config: { enabled, base_url } }
  })

  orca.panels.handle('judgeRun', async (input) => {
    const index = input?.turnIndex
    if (!input?.key || !Number.isSafeInteger(index) || index < 1 || !input.confirmedBaseUrl) {
      throw new Error('请先选择一轮并确认复检地址。')
    }
    const endpoint = new URL(input.confirmedBaseUrl)
    if (!['https:', 'http:'].includes(endpoint.protocol) || endpoint.username || endpoint.password || endpoint.search || endpoint.hash) {
      throw new Error('请在网页版设置不含凭据、查询参数或片段的复检地址。')
    }
    const payload = {
      key: input.key,
      turn_indices: [index],
      max_turns: 1,
      confirmed_base_url: input.confirmedBaseUrl
    }
    return runCli(['judge-run', '--payload-json', JSON.stringify(payload)], 180000)
  })

  orca.panels.handle('codexExecute', async (input) => {
    if (input?.mode !== 'revert' || !Array.isArray(input.expectedTurnIds) || !input.expectedTurnIds.length) {
      throw new Error('请重新预览后再截断会话。')
    }
    const payload = {
      id: input.id || '',
      keep_turns: input.keepTurns,
      mode: 'revert',
      make_backup: input.makeBackup ?? false,
      expected_turn_ids: input.expectedTurnIds
    }
    return runCli(['codex-execute', '--payload-json', JSON.stringify(payload)], 95000)
  })

  orca.panels.handle('codexOpen', async (input) => {
    return runCli(['codex-open', '--id', String(input.id || '')])
  })

  orca.panels.handle('createSnapshot', async (input) => {
    return runCli(['create-snapshot', '--key', String(input.key), '--label', String(input.label || 'orca-manual')])
  })

  orca.panels.handle('openWebConsole', async (input) => {
    const q = input?.key ? `key=${encodeURIComponent(String(input.key))}` : ''
    return ensureWebConsole(q)
  })

  orca.panels.handle('executeJob', async (input) => {
    // Never expose the local CLI's arbitrary restore-directory option to the panel.
    if (!['truncate', 'clean_zombies', 'codex_orca_truncate'].includes(input?.action)) {
      throw new Error('该操作不支持从侧边栏执行。')
    }
    const payload = {
      action: input.action,
      key: input.key || '',
      keep_max_step: input.keepMaxStep,
      keep_turns: input.keepTurns,
      make_backup: input.makeBackup ?? false,
      expected_turn_ids: input.expectedTurnIds || [],
      sync_orca: input.syncOrca ?? true,
      close_mode: input.closeMode ?? 'manual',
      auto_restart: input.autoRestart ?? true
    }
    const qKey = payload.key ? `key=${encodeURIComponent(payload.key)}&` : ''
    const res = await runCli(['launch-job', '--payload-json', JSON.stringify(payload)])
    if (res?.ok && res?.job_id) {
      try {
        await ensureWebConsole(`${qKey}job=${encodeURIComponent(res.job_id)}`)
      } catch {
        // The detached job already started. A failed monitor must not invite a second submission.
        res.warning = '任务已启动，但进度页未能打开。请勿重复提交，请在网页版核对进度。'
      }
      orca.host.call('notifications.show', {
        title: '上下文手术台',
        body: res.warning || '任务已启动，请在浏览器查看进度。'
      }).catch(() => {})
    }
    return res
  })

  orca.commands.register('contextSurgeon.openWebConsole', async () => {
    const key = await getActiveOrcaKey()
    return ensureWebConsole(key ? `key=${encodeURIComponent(key)}` : '')
  })

  orca.events.on('agent.status.changed', () => {
    if (!active) return
  })
  orca.events.on('workspace.changed', () => {
    if (!active) return
  })
}

export function deactivate() {
  stopWorker?.()
  stopWorker = null
}
