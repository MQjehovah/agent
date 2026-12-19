import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { tmpdir } from 'node:os'
import {
  artifactSaveName,
  copyLocalArtifact,
  downloadAgentArtifact
} from '../../electron/main/kernel/artifact-download'

/**
 * 产物下载纯逻辑: 默认文件名消毒 / 离线复制(工作区越界防护) / 在线下载(鉴权与错误透传)。
 */

function makeTemp(): string {
  return mkdtempSync(join(tmpdir(), 'dashboard-artifact-'))
}

test('artifact-download: 默认文件名取 basename 并消毒非法字符/尾点', () => {
  assert.equal(artifactSaveName('reports/季度 汇总.xlsx'), '季度 汇总.xlsx')
  assert.equal(artifactSaveName('a\\b/c:d*e?f"g<h>i|j.txt'), 'c_d_e_f_g_h_i_j.txt')
  assert.equal(artifactSaveName('dir/draft.'), 'draft')
  assert.equal(artifactSaveName(''), '文件')
})

test('artifact-download: 离线产物复制到目标位置', async () => {
  const dir = makeTemp()
  try {
    const workspace = join(dir, 'ws')
    const destination = join(dir, 'report.txt')
    mkdirSync(join(workspace, 'reports'), { recursive: true })
    writeFileSync(join(workspace, 'reports', 'report.txt'), '季报内容')
    await copyLocalArtifact(workspace, 'reports/report.txt', destination)
    assert.equal(readFileSync(destination, 'utf-8'), '季报内容')
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('artifact-download: 离线产物越界路径与不存在文件被拒绝', async () => {
  const dir = makeTemp()
  try {
    const workspace = join(dir, 'ws')
    mkdirSync(workspace, { recursive: true })
    writeFileSync(join(dir, 'secret.txt'), 'secret')
    await assert.rejects(() => copyLocalArtifact(workspace, '../secret.txt', join(dir, 'out.txt')))
    await assert.rejects(() => copyLocalArtifact(workspace, 'missing.txt', join(dir, 'out.txt')), /文件不存在/)
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('artifact-download: 在线产物带 token 拉取并写入目标文件', async () => {
  const dir = makeTemp()
  try {
    const destination = join(dir, 'report.md')
    const calls: { url: string; auth?: string }[] = []
    const fakeFetch = (async (url: string | URL, init?: RequestInit) => {
      const headers = (init?.headers ?? {}) as Record<string, string>
      calls.push({ url: String(url), auth: headers.authorization })
      return new Response('在线报告', { status: 200 })
    }) as unknown as typeof fetch

    await downloadAgentArtifact(
      'reports/季度 报告.md',
      destination,
      { baseUrl: 'http://127.0.0.1:8090/', token: 'jwt' },
      fakeFetch
    )
    assert.equal(readFileSync(destination, 'utf-8'), '在线报告')
    assert.equal(calls.length, 1)
    assert.equal(
      calls[0].url,
      'http://127.0.0.1:8090/api/workspace/my/file?path=reports%2F%E5%AD%A3%E5%BA%A6%20%E6%8A%A5%E5%91%8A.md'
    )
    assert.equal(calls[0].auth, 'Bearer jwt')
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('artifact-download: 在线产物接口报错时透传服务端原因', async () => {
  const dir = makeTemp()
  try {
    const fakeFetch = (async () =>
      new Response(JSON.stringify({ error: '文件不存在' }), {
        status: 404,
        headers: { 'content-type': 'application/json' }
      })) as unknown as typeof fetch

    await assert.rejects(
      () => downloadAgentArtifact('missing.txt', join(dir, 'out.txt'), { baseUrl: 'http://x', token: 't' }, fakeFetch),
      /文件不存在/
    )
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
