/**
 * 结论评审 ↔ 报告分发的前端领域助手。
 * 与后端 app/services/scope.py 的精确匹配规则保持同一套词段边界逻辑，
 * 仅用于界面预显；最终范围判定一律以服务端回执为准。
 */
import type { EntryRow } from '@/data/types'

const VERSION_FIELDS = ['报告版次', '版次', '报告版本', '结论版本', '版本']
const EXP_FIELDS = ['实验编码']

export function normVersion(value: unknown): string {
  const text = String(value ?? '').trim()
  if (!text) return ''
  const match = text.match(/^(?:r|v|ver|rev)?[.\-_]?0*(\d+)$/i)
  return match ? `R${Number(match[1])}` : text.toUpperCase()
}

function firstField(row: EntryRow, keys: string[]): string {
  for (const key of keys) {
    const value = row[key]
    if (value !== null && value !== undefined && String(value).trim()) return String(value).trim()
  }
  return ''
}

/** 从报告编码里按完整词段找版次（E1-R2 → R2）。 */
export function versionOf(row: EntryRow): string {
  const explicit = normVersion(firstField(row, VERSION_FIELDS))
  if (explicit) return explicit
  const code = String(row['报告编码'] ?? '')
  const token = code
    .split(/[^A-Za-z0-9一-鿿]+/)
    .find((part) => /^(?:r|v|ver|rev)[.\-_]?\d+$/i.test(part))
  return token ? normVersion(token) : ''
}

export function expOf(row: EntryRow): string {
  const explicit = firstField(row, EXP_FIELDS)
  if (explicit) return explicit
  const code = String(row['报告编码'] ?? '')
  const token = code
    .split(/[^A-Za-z0-9一-鿿]+/)
    .find((part) => /^[A-Za-z]{1,6}\d+$/.test(part) && !/^(?:r|v)\d+$/i.test(part))
  return token ?? ''
}

export function targetReportCode(row: EntryRow): string {
  const code = String(row['报告编码'] ?? '').trim()
  if (code) return code
  const exp = expOf(row)
  const version = versionOf(row)
  return exp && version ? `${exp}-${version}` : exp || '未指定报告'
}

export type BucketKey = 'delivered' | 'continuable' | 'paused'

export function bucketOf(row: EntryRow): { key: BucketKey; label: string } {
  const group = String(row['状态分组'] ?? row.bucket ?? '')
  const status = String(row.status ?? '')
  if (group === '已送达' || status === '已送达' || row['送达回执']) {
    return { key: 'delivered', label: '已经送达' }
  }
  if (group === '已暂停' || status === '已暂停' || status === '已停止') {
    return { key: 'paused', label: '已暂停' }
  }
  return { key: 'continuable', label: '尚可继续' }
}
