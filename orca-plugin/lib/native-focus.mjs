import { join, resolve } from 'node:path'
import { homedir } from 'node:os'

// Read-only helper mirroring orca-cot-zh-fast's native active chat lookup.
export async function openNativeFocus(dataDir = process.env.ORCA_USER_DATA_PATH || (process.platform === 'win32' ? join(process.env.APPDATA || homedir(), 'orca') : null)) {
  if (!dataDir) return null
  try {
    const { DatabaseSync } = await import('node:sqlite')
    const profile = new DatabaseSync(join(dataDir, 'profiles', 'local-default', 'profile-state.db'), { readOnly: true })
    const part = profile.prepare("SELECT payload FROM profile_state_document_parts WHERE domain='workspaceSession' AND part_key=?")
    const readPart = (...key) => JSON.parse(part.get(JSON.stringify(key))?.payload || 'null')
    const samePath = (a, b) => {
      if (!a || !b) return false
      const ra = resolve(a)
      const rb = resolve(b)
      return process.platform === 'win32' ? ra.toLowerCase() === rb.toLowerCase() : ra === rb
    }
    const resolveWorktreeId = (workspaceId, workspacePath = null) => {
      if (workspaceId && Array.isArray(readPart('unifiedTabs', workspaceId))) return workspaceId
      const stripped = typeof workspaceId === 'string' ? workspaceId.replace(/^worktree:/, '') : null
      if (stripped && stripped !== workspaceId && Array.isArray(readPart('unifiedTabs', stripped))) return stripped
      if (workspacePath) {
        const activeId = readPart('activeWorktreeId')
        const idx = typeof activeId === 'string' ? activeId.indexOf('::') : -1
        if (idx >= 0 && samePath(activeId.slice(idx + 2), workspacePath) && Array.isArray(readPart('unifiedTabs', activeId))) {
          return activeId
        }
      }
      return workspaceId
    }
    return {
      close() { profile.close() },
      activeWorkspace() {
        if (readPart('activeWorkspaceExecutionHostId') !== 'local') return null
        const id = readPart('activeWorktreeId')
        return id ? { id } : null
      },
      activeChatId(workspaceId, workspacePath = null) {
        const wid = resolveWorktreeId(workspaceId, workspacePath)
        const groupId = readPart('activeGroupIdByWorktree', wid)
        const tabs = readPart('unifiedTabs', wid)
        if (!Array.isArray(tabs)) return null
        const group = readPart('tabGroups', wid)?.find(g => g.id === groupId)
        const active = tabs.find(t => t.id === group?.activeTabId && t.contentType === 'agent-session' && t.executionHostId === 'local')
        return active?.entityId || null
      }
    }
  } catch {
    return null
  }
}
