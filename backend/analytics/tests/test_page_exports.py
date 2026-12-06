"""Excel exports of the Learner Details and Lectures pages (synthetic data only; read-only)."""
import datetime as dt
import io
import json
import shutil
import tempfile
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from openpyxl import load_workbook

from analytics import page_exports
from analytics.attendance.importer import run_attendance_import
from analytics.database_transfer import manifest
from analytics.importer.service import run_sync
from analytics.lectures.importer import import_source
from analytics.lms_live import ARM_COURSE_ID, ARM_LEARNER_ID_OFFSET
from analytics.models import (Activity, Course, DashboardAccess, Enrollment, LessonRecord, Learner, LearnerIdentity,
                              QuizAttempt, QuizResult, SessionAttendance, Submission)
from lecture_library.models import LectureCapture, LectureLearner

from . import test_arm_lms, test_lecture_library
from .fixtures import write_workbook
from .teams_fixtures import write_teams_workbook

XLSX = page_exports.XLSX_MIME
ACADEMIC = [Course, Learner, Enrollment, LearnerIdentity, Activity, LessonRecord, QuizResult, QuizAttempt,
            Submission, SessionAttendance]


def table(sheet):
    """Header -> value dicts for every data row of a single-table sheet (no empty-state row)."""
    rows = list(sheet.iter_rows(values_only=True))
    header = rows[0]
    return [dict(zip(header, r)) for r in rows[1:] if any(v is not None for v in r[1:])]


def headers(sheet):
    return [c.value for c in sheet[1]]


def message(sheet):
    """The empty-state wording written under the header when a table has no rows."""
    rows = list(sheet.iter_rows(values_only=True))
    return rows[1][0] if len(rows) > 1 and all(v is None for v in rows[1][1:]) else None


def seconds(value):
    """Duration cells are native Excel durations; openpyxl returns them as timedelta (or, for the
    Lectures page's 'Xm Ys' format, as a time of day under 24 hours)."""
    if isinstance(value, dt.time):
        return value.hour * 3600 + value.minute * 60 + value.second + value.microsecond / 1e6
    return value.total_seconds() if isinstance(value, dt.timedelta) else value


def materials(book):
    return table(book['Materials'])


def attendance(book):
    return table(book['Attendance'])


def participation(book):
    return table(book['Learners'])


def assert_plain(test, book):
    """Plain tables: no merged banners, frozen header, every value under a header."""
    for sheet in book.worksheets:
        test.assertEqual(list(sheet.merged_cells.ranges), [])
        test.assertEqual(sheet.freeze_panes, 'A2')
        test.assertTrue(all(headers(sheet)))
        test.assertEqual(sheet.max_column, len(headers(sheet)))


class ExportAssertions:
    def download(self, url, params=None, status=200):
        response = self.client.get(url, params or {})
        self.assertEqual(response.status_code, status, response.content[:300])
        if status != 200:
            return response
        self.assertEqual(response['Content-Type'], XLSX)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertRegex(response['Content-Disposition'], r'^attachment; filename="[a-z0-9.-]+\.xlsx"$')
        self.assertTrue(response.content.startswith(b'PK'))  # a real zip/xlsx container
        book = load_workbook(io.BytesIO(response.content))
        book.filename = response['Content-Disposition'].split('"')[1]
        return book


# --- Learner Details -------------------------------------------------------------------------

NO_ALIASES = Path(tempfile.gettempdir()) / 'alfanar-page-export-tests-no-such-dir' / 'aliases.csv'


@override_settings(TEAMS_ALIASES_PATH=NO_ALIASES, TEAMS_MIN_ATTENDANCE_MINUTES=10, TEAMS_MIN_LEARNERS_FOR_DELIVERED=2)
class LearnerExportTests(ExportAssertions, TestCase):
    """Existing modules with Teams attendance evidence (synthetic LMS workbook + Teams workbook)."""

    def setUp(self):
        # Same order as the existing attendance API tests: LMS sync, then the Teams import.
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        run_sync("excel", path=str(write_workbook(tmp / "lms.xlsx")))
        run = run_attendance_import(write_teams_workbook(tmp / "teams.xlsx"))
        self.assertEqual(run.status, "success", run.errors)
        self.user = User.objects.create_user("viewer")
        DashboardAccess.objects.create(user=self.user)
        self.client.force_login(self.user)

    def matrix(self, learner=101, course=9001):
        return self.client.get(f'/api/learners/{learner}/courses/{course}/matrix').json()

    def export(self, learner=101, course=9001, **params):
        return self.download(f'/api/learners/{learner}/courses/{course}/export', params)

    def test_all_activities_match_matrix_in_two_tables(self):
        matrix = self.matrix()
        book = self.export()
        self.assertEqual(book.sheetnames, ['Attendance', 'Materials'])
        assert_plain(self, book)
        rows = materials(book)
        self.assertEqual([(r['Item ID'], r['Learning activity']) for r in rows],
                         [(r['activity_id'], r['title']) for r in matrix['rows']])  # matrix order, no duplicates
        for row in rows:
            self.assertIn(row['Status'], {'Recorded', 'No record'})
        head = headers(book['Materials'])
        self.assertEqual(head[:4], ['Learning activity', 'Type', 'Item ID', 'Status'])
        self.assertEqual(head[-1], 'Evidence')
        for kind in matrix['kinds']:
            self.assertIn('Attempts' if kind == 'quiz' else 'Submission' if kind == 'assignment'
                          else page_exports.KIND_LABELS[kind], head)
        self.assertEqual(headers(book['Attendance']), ['Session', 'Date (UTC)', 'Attendance', 'First Join (UTC)',
                                                       'Last Leave (UTC)', 'Total Attended Duration', 'Learners attended'])
        self.assertIsNotNone(book['Materials'].auto_filter.ref)
        self.assertIn('101', book.filename)
        self.assertIn('all-activities', book.filename)

    def test_quiz_values_are_the_matrix_values(self):
        matrix = self.matrix()
        quiz = next(r for r in matrix['rows'] if r['kind'] == 'quiz' and r['quiz'])
        book = self.export(activity_type='quiz')
        row = next(r for r in materials(book) if r['Item ID'] == quiz['activity_id'])
        self.assertEqual((row['Attempts'], row['Latest score'], row['Best score'], row['Result']),
                         (quiz['quiz']['attempts'], quiz['quiz']['latest_score'], quiz['quiz']['best_score'],
                          page_exports.pill(quiz['quiz']['latest_status'])[0]))
        last = page_exports.as_date(quiz['quiz']['history'][-1]['created_at'])
        self.assertEqual(row['Evidence'], dt.datetime(last.year, last.month, last.day))

    def test_quiz_only_filters_activities_but_never_attendance(self):
        matrix = self.matrix()
        full = self.export()
        book = self.export(activity_type='quiz')
        self.assertEqual(book.sheetnames, ['Attendance', 'Materials'])
        rows = materials(book)
        self.assertTrue(rows)
        self.assertEqual({r['Type'] for r in rows}, {'Quiz'})
        self.assertEqual(len(rows), sum(1 for r in matrix['rows'] if r['kind'] == 'quiz'))
        head = headers(book['Materials'])
        for absent in ('Video', 'PDF', 'Reading', 'Audio', 'Submission', 'Grade'):
            self.assertNotIn(absent, head)  # no empty columns for other activity types
        # Attendance: identical to the unfiltered export and to the page's Live Sessions rows.
        self.assertTrue(matrix['attendance']['sessions'])
        self.assertEqual(attendance(book), attendance(full))
        self.assertEqual(len(attendance(book)), len(matrix['attendance']['sessions']))
        self.assertIn('-quiz-activities-', book.filename)

    def test_every_other_activity_filter(self):
        matrix = self.matrix()
        sessions = len(matrix['attendance']['sessions'])
        for kind, label in (('video', 'Video'), ('pdf', 'PDF'), ('reading', 'Reading'), ('audio', 'Audio'),
                            ('assignment', 'Assignment')):
            with self.subTest(kind=kind):
                book = self.export(activity_type=kind)
                self.assertEqual(book.sheetnames, ['Attendance', 'Materials'])
                rows = materials(book)
                expected = [r['activity_id'] for r in matrix['rows'] if r['kind'] == kind]
                self.assertEqual([r['Item ID'] for r in rows], expected)
                self.assertTrue(all(r['Type'] == label for r in rows))
                self.assertEqual(len(attendance(book)), sessions)
                head = headers(book['Materials'])
                self.assertNotIn('Attempts', head)
                self.assertEqual('Submission' in head, kind == 'assignment')
                if kind != 'assignment':
                    self.assertIn(label, head)

    def test_recorded_only_and_activity_search_match_matrix_toolbar(self):
        matrix = self.matrix()
        rows = materials(self.export(recorded_only='1'))
        self.assertEqual([r['Item ID'] for r in rows], [r['activity_id'] for r in matrix['rows'] if r['recorded']])
        self.assertEqual({r['Status'] for r in rows}, {'Recorded'})
        target = matrix['rows'][0]
        rows = materials(self.export(search=f"  {target['title'].upper()}  "))
        self.assertIn(target['activity_id'], [r['Item ID'] for r in rows])
        self.assertTrue(all(target['title'].lower() in r['Learning activity'].lower()
                            or target['title'].lower() in str(r['Item ID']) for r in rows))
        by_id = materials(self.export(search=str(target['activity_id'])))
        self.assertIn(target['activity_id'], [r['Item ID'] for r in by_id])
        none = self.export(search='no-such-activity-zzz')
        self.assertEqual(none.sheetnames, ['Attendance', 'Materials'])
        self.assertEqual(materials(none), [])
        self.assertEqual(message(none['Materials']), 'No activities match the current selection.')
        self.assertEqual(len(attendance(none)), len(matrix['attendance']['sessions']))

    def test_attendance_evidence_equals_live_sessions(self):
        sessions = self.matrix()['attendance']['sessions']
        book = self.export(activity_type='pdf')
        rows = attendance(book)
        self.assertEqual([r['Session'] for r in rows], [s['number'] for s in sessions])
        for row, session in zip(rows, sessions):
            self.assertTrue(row['Attendance'].startswith(page_exports.SESSION_STATUS[session['status']]))
            self.assertEqual(row['Learners attended'], session['learners_attended'])
            for column, key in (('First Join (UTC)', 'first_join'), ('Last Leave (UTC)', 'last_leave')):
                value = session['timing'][key]
                self.assertEqual(row[column], page_exports.NOT_AVAILABLE if value is None else page_exports.as_utc(value))
            cell = row['Total Attended Duration']
            if session['timing']['duration_seconds'] is None:
                self.assertEqual(cell, page_exports.NOT_AVAILABLE)
            else:
                self.assertAlmostEqual(seconds(cell), session['timing']['duration_seconds'], places=3)
        self.assertEqual(book['Attendance']['A2'].number_format, page_exports.SESSION)

    def test_different_modules_for_the_same_learner_never_mix(self):
        first, second = self.export(course=9001), self.export(course=9002)
        m1, m2 = self.matrix(course=9001), self.matrix(course=9002)
        self.assertNotEqual(m1['course']['title'], m2['course']['title'])
        self.assertEqual({r['Item ID'] for r in materials(first)}, {r['activity_id'] for r in m1['rows']})
        self.assertEqual({r['Item ID'] for r in materials(second)}, {r['activity_id'] for r in m2['rows']})
        self.assertEqual(len(attendance(second)), len(m2['attendance']['sessions']))
        self.assertNotEqual(first.filename, second.filename)

    def test_missing_lms_activity_records_are_no_record_not_failures(self):
        matrix = self.matrix()
        missing = [r for r in matrix['rows'] if not r['recorded']]
        self.assertTrue(missing)
        rows = {r['Item ID']: r for r in materials(self.export())}
        for item in missing:
            row = rows[item['activity_id']]
            self.assertNotIn('Failed', row.values())
            self.assertEqual(row['Status'], 'No record')
            if item['kind'] == 'quiz':
                self.assertEqual((row['Attempts'], row['Latest score'], row['Result']), (page_exports.DASH, None, None))
            elif item['kind'] == 'assignment':
                self.assertEqual((row['Submission'], row['Grade']), ('No record', None))
            else:
                self.assertEqual(row[page_exports.KIND_LABELS[item['kind']]], 'No record')

    def test_module_without_activities_keeps_attendance(self):
        matrix = self.matrix(course=9002)
        self.assertEqual(matrix['rows'], [])
        book = self.export(course=9002)
        self.assertEqual(book.sheetnames, ['Attendance', 'Materials'])
        self.assertEqual(materials(book), [])
        self.assertEqual(message(book['Materials']), 'No activities recorded for this module.')
        self.assertEqual(len(attendance(book)), len(matrix['attendance']['sessions']))

    def test_missing_attendance_evidence_is_not_available_not_absent(self):
        SessionAttendance.objects.filter(learner_source_id=102).delete()
        matrix = self.matrix(learner=102)
        self.assertEqual(matrix['attendance']['sessions'], [])
        book = self.export(learner=102, activity_type='quiz')
        sheet = book['Attendance']
        self.assertEqual(attendance(book), [])
        self.assertTrue(message(sheet).startswith('Attendance: Not Available.'))
        self.assertIn(matrix['attendance']['reason'], message(sheet))
        self.assertNotIn('Recorded absent', [c.value for row in sheet.iter_rows() for c in row])

    def test_validation_auth_and_scope(self):
        self.download('/api/learners/101/courses/9001/export', {'activity_type': 'everything'}, status=400)
        self.download('/api/learners/103/courses/9001/export', status=404)  # not enrolled in that module
        self.download('/api/learners/999999/courses/9001/export', status=404)
        self.client.logout()
        self.assertIn(self.client.get('/api/learners/101/courses/9001/export').status_code, (401, 403))
        stranger = User.objects.create_user("no-dashboard-access")
        self.client.force_login(stranger)
        self.assertEqual(self.client.get('/api/learners/101/courses/9001/export').status_code, 403)

    def test_export_reads_only_and_leaves_matrix_unchanged(self):
        before, matrix = manifest('default', ACADEMIC), self.matrix()
        for kind in (None, 'quiz', 'video'):
            self.export(**({'activity_type': kind} if kind else {}))
        self.assertEqual(manifest('default', ACADEMIC), before)
        self.assertEqual(self.matrix(), matrix)


class LearnerWorkbookUnitTests(TestCase):
    """Payload-level cases that are awkward to build through the importers."""

    def payload(self, name='Synthetic learner'):
        session = {'number': 1, 'date': '2026-11-23', 'starts_at': '2026-11-23T10:00:00Z', 'ends_at': '2026-11-23T12:00:00Z',
                   'subject': 'S', 'learners_attended': 3, 'status': 'brief', 'reconciliation': None,
                   'timing': {'available': True, 'first_join': '2026-11-23T10:00:00Z', 'last_leave': '2026-11-23T10:00:40Z',
                              'duration_seconds': 40, 'visits': 2}}
        absent = {**session, 'number': 2, 'status': 'absent',
                  'timing': {'available': False, 'first_join': None, 'last_leave': None, 'duration_seconds': None, 'visits': None}}
        rows = [{'activity_id': 1, 'kind': 'quiz', 'kind_label': 'Quiz', 'title': '=HYPERLINK("http://x")', 'recorded': True,
                 'quiz': {'questions': None, 'attempts': 1, 'latest_attempt': 1, 'latest_score': None, 'latest_status': '',
                          'best_score': None, 'ever_passed': None,
                          'history': [{'attempt': 1, 'score': None, 'status': '', 'created_at': '2026-11-20T09:00:00+02:00'}]}},
                {'activity_id': 2, 'kind': 'quiz', 'kind_label': 'Quiz', 'title': 'Unattempted', 'recorded': False,
                 'quiz': None, 'quiz_questions': 8}]
        matrix = {'learner': {'learner_id': 7, 'name': name},
                  'course': {'course_id': 9, 'title': 'Module Nine', 'progress_pct': None},
                  'attendance': {'delivered': 2, 'measured': 1, 'attended': 0, 'pct': 0.0, 'sessions': [session, absent]},
                  'rows': rows, 'footer': {'activities': {'known': 2, 'recorded': 1}}, 'kinds': ['quiz']}
        detail = {'learner': {'learner_id': 7, 'name': name}, 'courses': []}
        return detail, matrix

    def build(self, **kwargs):
        detail, matrix = self.payload(**kwargs)
        response = page_exports.learner_export(detail, matrix)
        return load_workbook(io.BytesIO(response.content)), response

    def test_untrusted_text_is_literal_and_missing_values_are_labelled(self):
        book, response = self.build(name='+cmd|calc & co')
        self.assertEqual(book.sheetnames, ['Attendance', 'Materials'])
        assert_plain(self, book)
        sheet = book['Materials']
        injected = [c for row in sheet.iter_rows() for c in row if c.value == '=HYPERLINK("http://x")']
        self.assertEqual(len(injected), 1)
        self.assertEqual(injected[0].data_type, 's')
        rows = materials(book)
        self.assertEqual((rows[0]['Status'], rows[0]['Attempts'], rows[0]['Latest score'], rows[0]['Result']),
                         ('Recorded', 1, page_exports.DASH, 'No record'))
        self.assertEqual((rows[1]['Status'], rows[1]['Attempts'], rows[1]['Latest score']),
                         ('No record', page_exports.DASH, None))
        # The aware attempt timestamp is converted to its UTC date, not shifted or dropped.
        self.assertEqual(rows[0]['Evidence'], dt.datetime(2026, 11, 20))
        self.assertIsNone(rows[1]['Evidence'])
        self.assertEqual(headers(sheet), ['Learning activity', 'Type', 'Item ID', 'Status', 'Attempts', 'Latest score',
                                          'Best score', 'Result', 'Evidence'])
        self.assertIn('filename="alfanar-learner-7-cmd-calc-co-module-nine-all-activities-', response['Content-Disposition'])

    def test_short_absent_and_unknown_attendance_stay_distinct(self):
        book, _ = self.build()
        rows = attendance(book)
        self.assertEqual([r['Attendance'] for r in rows], ['Brief join', 'Recorded absent'])
        self.assertAlmostEqual(seconds(rows[0]['Total Attended Duration']), 40)
        self.assertEqual(rows[1]['Total Attended Duration'], page_exports.NOT_AVAILABLE)
        self.assertEqual(rows[1]['First Join (UTC)'], page_exports.NOT_AVAILABLE)
        self.assertEqual(rows[0]['First Join (UTC)'], dt.datetime(2026, 11, 23, 10, 0))
        self.assertEqual(rows[0]['Date (UTC)'], dt.datetime(2026, 11, 23))
        sheet = book['Attendance']
        self.assertEqual(sheet['F2'].number_format, page_exports.DURATION + '" (2 visits)"')  # as "(2 visits)" on the page
        self.assertEqual(sheet['D2'].number_format, page_exports.CLOCK)
        brief = sheet['C2']
        self.assertEqual(brief.fill.fgColor.rgb[-6:], page_exports.TONES['warn'][0])

    def test_reconciliation_notes_and_next_day_times(self):
        detail, matrix = self.payload()
        first, second = matrix['attendance']['sessions']
        first.update(status='attended', reconciliation={'corrected': True, 'matrix_status': 'absent'})
        first['timing']['last_leave'] = '2026-11-24T00:10:00Z'
        second['reconciliation'] = {'reason_code': 'short_timing_unknown', 'minimum_minutes': 10}
        book = load_workbook(io.BytesIO(page_exports.learner_export(detail, matrix).content))
        rows = attendance(book)
        self.assertEqual([r['Attendance'] for r in rows],
                         ['Attended · Verified Teams · Matrix: absent', 'Recorded absent · Below 10 min'])
        self.assertEqual(book['Attendance']['E2'].number_format, 'dd mmm hh:mm:ss')

    def test_filtered_materials_keep_only_relevant_columns(self):
        detail, matrix = self.payload()
        matrix['rows'] += [
            {'activity_id': 3, 'kind': 'video', 'kind_label': 'Video', 'title': 'Watch', 'recorded': True,
             'lesson': {'started_at': '2026-11-21T08:00:00Z', 'ended_at': None, 'recorded_seconds': 125,
                        'time_source': 'start_end_difference'}},
            {'activity_id': 4, 'kind': 'assignment', 'kind_label': 'Assignment', 'title': 'Essay', 'recorded': True,
             'assignment': {'status': 'submitted', 'grade': None, 'submissions': 1, 'has_submitted': True,
                            'updated_at': '2026-11-22T08:00:00Z'}}]
        matrix['kinds'] = ['quiz', 'video', 'assignment']
        build = lambda kind: load_workbook(io.BytesIO(page_exports.learner_export(detail, matrix, kind).content))
        everything = build(None)
        self.assertEqual(headers(everything['Materials']),
                         ['Learning activity', 'Type', 'Item ID', 'Status', 'Attempts', 'Latest score', 'Best score',
                          'Result', 'Video', 'Submission', 'Grade', 'Evidence'])
        video = build('video')['Materials']
        self.assertEqual(headers(video), ['Learning activity', 'Type', 'Item ID', 'Status', 'Video', 'Evidence'])
        self.assertEqual(video['E2'].value, 'Completed')
        self.assertEqual(video['F2'].value, dt.datetime(2026, 11, 21))
        self.assertEqual(video['F2'].number_format, 'dd mmm yyyy" · 2m 5s"')  # as "21 Nov 2026 · 2m 5s"
        row = materials(build('assignment'))[0]
        self.assertEqual((row['Submission'], row['Grade'], row['Evidence']),
                         ('Submitted', 'Not graded', dt.datetime(2026, 11, 22)))
        audio = build('audio')
        self.assertEqual(headers(audio['Materials']), ['Learning activity', 'Type', 'Item ID', 'Status', 'Audio', 'Evidence'])
        self.assertEqual(message(audio['Materials']), 'No activities match the current selection.')

# --- Advanced Research Methods (live LMS module, synthetic snapshot) -------------------------

class ArmExportTests(ExportAssertions, test_arm_lms.ApiTestBase):
    databases = {'default', 'lecture_library'}

    def setUp(self):
        super().setUp()
        for patch in (mock.patch('analytics.api.views.configured', return_value=True),
                      mock.patch('analytics.api.views.load_snapshot', side_effect=test_arm_lms.snapshot)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_arm_learner_export_with_unavailable_quiz_data(self):
        learner = ARM_LEARNER_ID_OFFSET + 501
        url = f'/api/learners/{learner}/courses/{ARM_COURSE_ID}/export'
        book = self.download(url)
        self.assertEqual(book.sheetnames, ['Attendance', 'Materials'])
        rows = materials(book)
        self.assertEqual([r['Type'] for r in rows], ['Video', 'Video', 'Assignment'])
        self.assertEqual((rows[2]['Submission'], rows[2]['Grade']), ('Draft', 'Not graded'))
        sessions = attendance(book)
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]['Attendance'], 'Attended')
        self.assertAlmostEqual(seconds(sessions[0]['Total Attended Duration']), 6700, places=3)
        # No quizzes exist for this module: the quiz table is empty but attendance is still complete.
        quiz = self.download(url, {'activity_type': 'quiz'})
        self.assertEqual(quiz.sheetnames, ['Attendance', 'Materials'])
        self.assertEqual(materials(quiz), [])
        self.assertEqual(message(quiz['Materials']), 'No activities match the current selection.')
        self.assertEqual(attendance(quiz), sessions)

    def test_arm_lecture_export_filters(self):
        lecture = self.client.get(f'/api/lectures?course={ARM_COURSE_ID}').json()['results'][0]
        url = f"/api/lectures/{lecture['id']}/export"
        book = self.download(url, {'course': ARM_COURSE_ID})
        self.assertEqual(book.sheetnames, ['Learners'])
        self.assertEqual(sorted(r['Attendance'] for r in participation(book)), ['Absent', 'Present'])
        present = participation(self.download(url, {'course': ARM_COURSE_ID, 'attendance': 'present'}))
        self.assertEqual([r['Attendance'] for r in present], ['Present'])
        absent = participation(self.download(url, {'attendance': 'absent'}))
        self.assertEqual([r['Attendance'] for r in absent], ['Absent'])
        self.download(url, {'course': 9001}, status=409)

# --- Lectures -------------------------------------------------------------------------------

class LectureExportTests(ExportAssertions, TestCase):
    """Reuses the lecture-library synthetic evidence builder (without re-running its tests)."""
    databases = {'default', 'lecture_library'}
    record = test_lecture_library.LectureLibraryTests.record
    source = test_lecture_library.LectureLibraryTests.source

    def setUp(self):
        test_lecture_library.LectureLibraryTests.setUp(self)
        for i in (5, 6):
            self.add(self.course, 100 + i, f"Current learner {i}", f"learner{i}@example.invalid", self.roster)
        self.risk = [self.other]
        for i in range(1, 5):
            self.add(self.other_course, 900 + i, f"Risk learner {i}", f"risk{i}@example.invalid", self.risk)
        self.load(self.multi_source())
        self.lectures = {(x.course_source_id, x.session_date.isoformat()): str(x.pk)
                         for x in LectureCapture.objects.filter(active=True)}

    @staticmethod
    def add(course, source_id, name, email, roster):
        learner = Learner.objects.create(source_id=source_id, name=name, email=email)
        LearnerIdentity.objects.create(source_id=source_id, canonical_source_id=source_id, email=email, name=name)
        Enrollment.objects.create(course=course, learner=learner)
        roster.append(learner)

    def load(self, source):
        self.path.write_text(json.dumps(source), encoding="utf8")
        return import_source(self.path, subject_courses={"Risk": 121642})

    def report(self, source, key, subject, start, end, rows):
        meeting, report_id = key.split('|')
        source['previous']['attendance']['reports'].append(
            {"subject": subject, "meeting_id": meeting, "organizer_id": "owner", "report_id": report_id,
             "start": start, "end": end, "expected": len(rows)})
        source['attendance_records'][key] = rows

    def multi_source(self):
        source = self.source()
        r = self.roster
        # Lecture 1 (83334, 1 Oct): learners 0-2, 5, 6 present; 3 short visit; 4 no record.
        rows = [self.record(x.email, f"identity-{x.source_id}") for x in r[:3] + r[5:]]
        rows.append(self.record(r[3].email, "identity-103", end="2026-10-01T10:05:00+00:00"))
        source['attendance_records']['meeting|report'] = rows
        source['previous']['attendance']['reports'][0]['expected'] = len(rows)
        # Lecture 2 (83334, 8 Oct): everyone except learner 6.
        a, b = "2026-10-08T10:00:00+00:00", "2026-10-08T12:00:00+00:00"
        self.report(source, 'meeting|report-2', self.subject, a, b,
                    [self.record(x.email, f"identity-{x.source_id}", a, b) for x in r[:6]])
        # Lecture 3 (121642, 2 Oct): the other module's learners.
        a, b = "2026-10-02T10:00:00+00:00", "2026-10-02T12:00:00+00:00"
        self.report(source, 'risk-meeting|risk-report', "Risk", a, b,
                    [self.record(x.email, f"risk-{x.source_id}", a, b) for x in self.risk])
        return source

    def export(self, key=(83334, '2026-10-01'), status=200, **params):
        return self.download(f'/api/lectures/{self.lectures[key]}/export', params, status)

    def detail(self, key=(83334, '2026-10-01')):
        return self.client.get(f'/api/lectures/{self.lectures[key]}').json()

    def test_fixture_has_three_lectures_in_two_modules(self):
        self.assertEqual(set(self.lectures), {(83334, '2026-10-01'), (83334, '2026-10-08'), (121642, '2026-10-02')})

    def test_all_attendance_exports_exactly_the_selected_lecture(self):
        detail = self.detail()
        book = self.export()
        self.assertEqual(book.sheetnames, ['Learners'])
        assert_plain(self, book)
        sheet = book['Learners']
        self.assertEqual(headers(sheet), ['Learner', 'Learner ID', 'Attendance', 'First join', 'Last leave',
                                          'In lecture', 'Speaking'])
        rows = participation(book)
        self.assertEqual([r['Learner ID'] for r in rows], [p['learner_id'] for p in detail['participants']])
        self.assertEqual([r['Learner'] for r in rows], [p['name'] for p in detail['participants']])
        status = {r['Learner ID']: r['Attendance'] for r in rows}
        self.assertEqual((status[100], status[103], status[104]), ('Present', 'Short visit', 'Absent'))
        missing = next(r for r in rows if r['Learner ID'] == 104)
        for column in ('First join', 'Last leave', 'In lecture', 'Speaking'):
            self.assertEqual(missing[column], page_exports.LECTURE_NOT_AVAILABLE)
        present = next(r for r in rows if r['Learner ID'] == 100)
        self.assertEqual(present['First join'], dt.datetime(2026, 10, 1, 13, 0))  # 10:00 UTC, Cairo +3
        self.assertAlmostEqual(seconds(present['In lecture']), 7200)
        self.assertEqual(sheet['D2'].number_format, page_exports.LECTURE_CLOCK)
        self.assertEqual(sheet.auto_filter.ref, f'A1:G{len(rows) + 1}')
        self.assertIn('-2026-10-01', book.filename)

    def test_different_selected_lectures_and_modules(self):
        second = participation(self.export((83334, '2026-10-08')))
        self.assertEqual({r['Learner ID']: r['Attendance'] for r in second}[106], 'Absent')
        risk = self.export((121642, '2026-10-02'))
        rows = participation(risk)
        self.assertEqual({r['Learner ID'] for r in rows}, {900, 901, 902, 903, 904})
        self.assertFalse({r['Learner ID'] for r in rows} & {x.source_id for x in self.roster})
        self.assertIn('2026-10-02', risk.filename)

    def test_present_and_absent_filters(self):
        present = participation(self.export(attendance='present'))
        self.assertEqual([r['Learner ID'] for r in present], [100, 101, 102, 105, 106])
        self.assertEqual({r['Attendance'] for r in present}, {'Present'})
        absent = self.export(attendance='absent')
        self.assertEqual(absent.sheetnames, ['Learners'])
        self.assertEqual([(r['Learner ID'], r['Attendance']) for r in participation(absent)], [(104, 'Absent')])
        self.assertIn('-absent', absent.filename)
        self.export(attendance='review', status=400)

    def test_learner_search_and_combined_filters(self):
        detail = self.detail()
        by_name = participation(self.export(search='  current LEARNER 3 '))
        self.assertEqual([r['Learner ID'] for r in by_name], [103])
        by_id = participation(self.export(search='105'))
        self.assertEqual([r['Learner ID'] for r in by_id], [105])
        by_email = participation(self.export(search='learner2@example'))
        self.assertEqual([r['Learner ID'] for r in by_email], [102])
        combined = self.export(course=83334, **{'from': '2026-09-30', 'to': '2026-10-01'}, attendance='present', search='learner')
        self.assertEqual([r['Learner ID'] for r in participation(combined)],
                         [p['learner_id'] for p in detail['participants'] if p['attendance'] == 'present'])
        empty = self.export(attendance='absent', search='Current learner 0')
        sheet = empty['Learners']
        self.assertEqual(participation(empty), [])
        self.assertEqual(message(sheet), 'No learners match the selected attendance or search.')
        self.assertIsNone(sheet.auto_filter.ref)
        values = [str(c.value).lower() for row in sheet.iter_rows() for c in row if c.value is not None]
        self.assertFalse([v for v in values if '@example' in v])  # email addresses are never exported

    def test_module_and_date_filters_must_contain_the_selected_lecture(self):
        self.export(course=83334, **{'from': '2026-10-01', 'to': '2026-10-01'})
        self.export(course=121642, status=409)
        self.export(**{'from': '2026-10-02'}, status=409)
        self.export(**{'to': '2026-09-30'}, status=409)
        self.export(**{'from': 'not-a-date'}, status=400)

    def test_missing_participation_and_speaking_evidence(self):
        LectureLearner.objects.filter(learner_source_id=101).delete()
        rows = {r['Learner ID']: r for r in participation(self.export())}
        self.assertEqual(rows[101]['Attendance'], 'Absent')
        self.assertEqual(rows[101]['In lecture'], page_exports.LECTURE_NOT_AVAILABLE)
        self.assertEqual(rows[100]['Speaking'], page_exports.LECTURE_NOT_AVAILABLE)

    def test_auth_unknown_lecture_and_read_only(self):
        before = (manifest('default', ACADEMIC), LectureLearner.objects.count(), LectureCapture.objects.count())
        self.export()
        self.assertEqual((manifest('default', ACADEMIC), LectureLearner.objects.count(), LectureCapture.objects.count()), before)
        self.download('/api/lectures/00000000-0000-0000-0000-000000000000/export', status=404)
        self.client.logout()
        self.assertIn(self.client.get(f"/api/lectures/{self.lectures[(83334, '2026-10-01')]}/export").status_code, (401, 403))


class LectureWorkbookUnitTests(TestCase):
    """Speaking-time and duration display cases that the synthetic lecture evidence does not produce."""

    def test_speaking_basis_and_durations_match_the_page(self):
        base = {'email': 'x@example.invalid', 'first_join': '2026-10-01T10:00:00Z', 'last_leave': '2026-10-01T11:00:00Z'}
        participants = [
            {**base, 'name': 'Verified', 'learner_id': 1, 'attendance': 'present', 'duration_seconds': 3725.4,
             'speaking_seconds': 45.4, 'speaking_match': 'verified_identity', 'speaking_partial': False},
            {**base, 'name': 'Estimated', 'learner_id': 2, 'attendance': 'present', 'duration_seconds': 600,
             'speaking_seconds': 0.4, 'speaking_match': 'meeting_name', 'speaking_partial': False},
            {**base, 'name': 'Partial', 'learner_id': 3, 'attendance': 'review', 'duration_seconds': 300,
             'speaking_seconds': 30, 'speaking_match': 'meeting_name', 'speaking_partial': True},
        ]
        detail = {'course': 'Module', 'course_id': 1, 'date': '2026-10-01', 'participants': participants}
        sheet = load_workbook(io.BytesIO(page_exports.lecture_export(detail, {}).content))['Learners']
        rows = table(sheet)
        self.assertAlmostEqual(seconds(rows[0]['In lecture']), 3725)  # whole seconds, as "1h 2m 5s"
        self.assertEqual(sheet['F2'].number_format, page_exports.LECTURE_DURATION)
        self.assertAlmostEqual(seconds(rows[0]['Speaking']), 45)
        self.assertIn('" · Verified identity"', sheet['G2'].number_format)
        self.assertEqual(rows[1]['Speaking'], '<1s · Transcript estimate')
        self.assertIn('" · Partial transcript estimate"', sheet['G4'].number_format)
        self.assertEqual([r['Attendance'] for r in rows], ['Present', 'Present', 'Short visit'])
