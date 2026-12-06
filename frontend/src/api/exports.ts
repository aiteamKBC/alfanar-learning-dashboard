/** Authenticated Excel downloads of what a page currently shows (generated on the server). */

export type ExportParams = Record<string, string | number | boolean | null | undefined>

export function exportUrl(path: string, params: ExportParams = {}): string {
  const query = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === null || value === undefined || value === '' || value === false) continue
    query.set(key, value === true ? '1' : String(value))
  }
  const text = query.toString()
  return `/api/${path}${text ? `?${text}` : ''}`
}

export function attachmentName(disposition: string | null, fallback = 'alfanar-export.xlsx'): string {
  const match = disposition?.match(/filename\*?=(?:UTF-8'')?"?([^";]+)"?/i)
  const name = match ? decodeURIComponent(match[1]).replace(/[\\/:*?"<>|]+/g, '-') : ''
  return name || fallback
}

const MESSAGES: Record<number, string> = {
  401: 'Your session has ended. Refresh the page and sign in again.',
  403: 'Your account cannot export this data. Refresh the page and sign in again.',
  404: 'This selection is no longer available. Refresh the page and try again.',
  503: 'A data source is currently unavailable. Please try again shortly.',
}

export async function downloadExport(path: string, params: ExportParams = {}, request: typeof fetch = fetch) {
  let response: Response
  try {
    response = await request(exportUrl(path, params), {
      credentials: 'same-origin', cache: 'no-store',
      headers: { Accept: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet, application/json' },
    })
  } catch {
    throw new Error('Unable to reach the dashboard server. Check that the backend is running.')
  }
  if (!response.ok) {
    const body = await response.json().catch(() => null)
    const server = body?.error?.message
    throw new Error(MESSAGES[response.status] ?? (server && server !== 'Request failed' ? server : 'Unable to export. Please try again.'))
  }
  return { blob: await response.blob(), filename: attachmentName(response.headers.get('Content-Disposition')) }
}

export function saveBlob(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}
