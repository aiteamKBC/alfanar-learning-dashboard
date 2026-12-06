import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { attachmentName, downloadExport, exportUrl } from '../src/api/exports.ts'

test('export URLs carry only the active selections', () => {
  assert.equal(exportUrl('learners/101/courses/9001/export', { activity_type: '', recorded_only: false, search: '' }),
    '/api/learners/101/courses/9001/export')
  assert.equal(exportUrl('learners/101/courses/9001/export', { activity_type: 'quiz', recorded_only: true, search: 'Quiz 7' }),
    '/api/learners/101/courses/9001/export?activity_type=quiz&recorded_only=1&search=Quiz+7')
  assert.equal(exportUrl('lectures/abc/export', { course: '83334', from: '2026-10-01', to: '', attendance: 'absent', search: 'a&b' }),
    '/api/lectures/abc/export?course=83334&from=2026-10-01&attendance=absent&search=a%26b')
})

test('download filename comes from the server attachment header', () => {
  assert.equal(attachmentName('attachment; filename="alfanar-lecture-planning-2026-10-01.xlsx"'), 'alfanar-lecture-planning-2026-10-01.xlsx')
  assert.equal(attachmentName(null), 'alfanar-export.xlsx')
  assert.equal(attachmentName('attachment; filename="../x/y.xlsx"'), '..-x-y.xlsx')
})

function fakeFetch(status: number, body: BodyInit, headers: Record<string, string> = {}) {
  const calls: { url: string; init?: RequestInit }[] = []
  const request = (async (url: string, init?: RequestInit) => {
    calls.push({ url, init })
    return new Response(body, { status, headers })
  }) as typeof fetch
  return { request, calls }
}

test('a successful export returns the workbook with the same-origin session', async () => {
  const { request, calls } = fakeFetch(200, 'PK-bytes', {
    'Content-Type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'Content-Disposition': 'attachment; filename="alfanar-learner-101-x.xlsx"',
  })
  const result = await downloadExport('learners/101/courses/9001/export', { activity_type: 'video' }, request)
  assert.equal(result.filename, 'alfanar-learner-101-x.xlsx')
  assert.equal(await result.blob.text(), 'PK-bytes')
  assert.equal(calls[0].url, '/api/learners/101/courses/9001/export?activity_type=video')
  assert.equal(calls[0].init?.credentials, 'same-origin')
  assert.equal(calls[0].init?.cache, 'no-store')
})

test('export failures surface a clear message and never download', async () => {
  const conflict = fakeFetch(409, JSON.stringify({ error: { status: 409, message: 'The selected lecture no longer matches the current module or date filters.' } }))
  await assert.rejects(downloadExport('lectures/x/export', {}, conflict.request), /no longer matches/)
  await assert.rejects(downloadExport('lectures/x/export', {}, fakeFetch(403, '{}').request), /cannot export/)
  await assert.rejects(downloadExport('lectures/x/export', {}, fakeFetch(400, JSON.stringify({ error: { message: 'Request failed' } })).request), /Unable to export/)
  const offline = (async () => { throw new TypeError('network') }) as typeof fetch
  await assert.rejects(downloadExport('lectures/x/export', {}, offline), /reach the dashboard server/)
})

test('Learner Details exports the displayed module with the matrix filters', () => {
  const view = readFileSync(new URL('../src/views/LearnerDetailView.vue', import.meta.url), 'utf8')
  assert.match(view, /<ActivityMatrix v-model:kind="activityKind" v-model:recorded-only="recordedOnly" v-model:search="activitySearch"/)
  assert.match(view, /activity_type: activityKind\.value, recorded_only: recordedOnly\.value, search: activitySearch\.value\.trim\(\)/)
  assert.match(view, /String\(m\.course\.course_id\) === moduleId\.value/)  // never a stale module mid-reload
  assert.match(view, /<ExportExcelButton[^>]*:disabled="!exportMatrix"/)
  const matrix = readFileSync(new URL('../src/components/matrix/ActivityMatrix.vue', import.meta.url), 'utf8')
  assert.match(matrix, /defineModel<Kind \| ''>\('kind'/)
})

test('Lectures exports the selected lecture with module, date, attendance and search filters', () => {
  const view = readFileSync(new URL('../src/views/LecturesView.vue', import.meta.url), 'utf8')
  assert.match(view, /:path="`lectures\/\$\{current\.id\}\/export`"/)
  assert.match(view, /course: course\.value, from: from\.value, to: to\.value,\s+attendance: participantAttendance\.value, search: participantSearch\.value\.trim\(\)/)
  assert.match(view, /current\.value\.id === activeId\.value/)
})
