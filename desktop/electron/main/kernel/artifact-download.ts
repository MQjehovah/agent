import { copyFile, stat, writeFile } from 'node:fs/promises'
import { resolveWithin } from './pathsafe'

/**
 * 产物下载(保存到本地)纯逻辑: 不 import electron, 便于离线单测。
 * 在线: 主进程带 agent JWT 拉取 /api/workspace/my/file; 离线: 从会话工作区复制。
 */

export interface AgentDownloadTarget {
  /** agent 服务地址(设置页 agentUrl) */
  baseUrl: string
  /** agent JWT(主进程身份, 渲染层不持有) */
  token: string
}

/** 保存对话框默认文件名: 取相对路径 basename, 替换 Windows 非法字符/控制字符, 去尾部点与空格 */
export function artifactSaveName(relPath: string): string {
  const base = String(relPath ?? '').split(/[\\/]/).pop() ?? ''
  const cleaned = base
    .replace(/[\\/:*?"<>|\u0000-\u001f\u007f]/g, '_')
    .replace(/[. ]+$/g, '')
    .trim()
  return cleaned || '文件'
}

/** 保存离线产物到目标位置(限定在会话工作区内) */
export async function copyLocalArtifact(workspace: string, relPath: string, destination: string): Promise<void> {
  const target = resolveWithin(workspace, relPath)
  const info = await stat(target).catch(() => null)
  if (!info?.isFile()) throw new Error('文件不存在')
  await copyFile(target, destination)
}

/** 保存在线产物到目标位置(不限制预览类型/大小) */
export async function downloadAgentArtifact(
  relPath: string,
  destination: string,
  target: AgentDownloadTarget,
  fetchImpl: typeof fetch = fetch
): Promise<void> {
  const base = target.baseUrl.replace(/\/+$/, '')
  const res = await fetchImpl(`${base}/api/workspace/my/file?path=${encodeURIComponent(relPath)}`, {
    headers: { authorization: `Bearer ${target.token}` }
  })
  if (!res.ok) {
    const text = await res.text().catch(() => '')
    let reason = `下载失败(HTTP ${res.status})`
    try {
      const parsed = JSON.parse(text) as { error?: string }
      if (parsed?.error) reason = String(parsed.error)
    } catch {
      // 保留默认原因
    }
    throw new Error(reason)
  }
  const buf = Buffer.from(await res.arrayBuffer())
  await writeFile(destination, buf)
}
