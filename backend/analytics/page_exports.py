"""On-demand Excel copies of the tables shown on the Learner Details and Lectures pages.

Read-only: every value comes from the payload the page itself renders (``module_matrix``/ARM
``matrix`` and lecture ``detail``). Nothing is recalculated, stored or written back; filters are
applied exactly as the page applies them. Each worksheet is one plain table with the same rows,
column names, order and missing-value wording as the dashboard table it copies.

* Learner Details: ``Attendance`` (the Live Sessions table, never activity-filtered) and
  ``Materials`` (the Learning Activity Matrix, with its type / Recorded only / search filters).
* Lectures: ``Learners`` (the selected lecture's Learner participation table, with its filters).
"""
import datetime as dt
import io
import math
import re
import unicodedata
from zoneinfo import ZoneInfo

from django.http import HttpResponse
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

XLSX_MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
LECTURE_TZ = ZoneInfo('Africa/Cairo')  # the Lectures page displays times in Cairo time

# Missing-value wording, as each table displays it.
NOT_AVAILABLE = 'Not Available'        # Live Sessions (attendance) table
LECTURE_NOT_AVAILABLE = 'Not available'  # Lectures participation table
NO_RECORD = 'No record'
DASH = '—'                             # Learning Activity Matrix

DATE = 'dd mmm yyyy'
CLOCK = 'hh:mm:ss'
LECTURE_CLOCK = 'hh:mm'
DURATION = '[h]:mm:ss'
PERCENT = '0.0"%"'
SESSION = '"Session "0'
# Lectures page durations: "12m 5s" under an hour, "1h 2m 5s" from an hour.
LECTURE_DURATION = '[<0.0416666666666667]m"m "s"s";[h]"h "m"m "s"s"'

FONT_NAME = 'Arial'
INK, INK_2, INK_3 = '0E1A2E', '46526A', '6B7489'
LINE, LINE_STRONG, HEADER_FILL = 'E7E5DF', 'D6D3CB', 'F1F0EB'
TONES = {  # (fill, text) as the page's status pills
    'good': ('E3F4EA', '166534'), 'brand': ('DFF5F1', '0F766E'), 'warn': ('FEF3D6', '8A5A00'),
    'bad': ('FDECEC', 'B42318'), 'neutral': ('F3F2EE', INK_3),
}

KIND_LABELS = {'quiz': 'Quiz', 'video': 'Video', 'pdf': 'PDF', 'audio': 'Audio', 'reading': 'Reading',
               'assignment': 'Assignment'}
LESSON_KINDS = ('video', 'audio', 'pdf', 'reading')  # matrix column order
# Live Sessions table wording and colours.
SESSION_STATUS = {'attended': 'Attended', 'brief': 'Brief join', 'absent': 'Recorded absent',
                  'unavailable': 'Not Available', 'not_recorded': 'Not recorded', 'review': 'Review'}
SESSION_TONE = {'attended': 'good', 'brief': 'warn', 'unavailable': 'warn', 'absent': 'neutral',
                'not_recorded': 'neutral', 'review': 'neutral'}
# Lectures page wording ("Not available" evidence is displayed, and filtered, as Absent).
LECTURE_DISPLAY = {'present': 'Present', 'absent': 'Absent', 'not_available': 'Absent', 'review': 'Short visit'}
LECTURE_TONE = {'present': 'brand', 'absent': 'bad', 'not_available': 'bad', 'review': 'warn'}
SPEAKING_BASIS = {'verified_identity': 'Verified identity', 'meeting_name': 'Transcript estimate'}


# --- value conversion ----------------------------------------------------------------------

def _parse(value):
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if len(text) == 10:
            return dt.date.fromisoformat(text)
        return dt.datetime.fromisoformat(text.replace('Z', '+00:00'))
    return value


def as_utc(value):
    """Native Excel datetime in UTC (Excel cannot store timezone offsets)."""
    value = _parse(value)
    if value is None or (isinstance(value, dt.date) and not isinstance(value, dt.datetime)):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc).replace(tzinfo=None)


def as_local(value, tz=LECTURE_TZ):
    value = _parse(value)
    if value is None or (isinstance(value, dt.date) and not isinstance(value, dt.datetime)):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(tz).replace(tzinfo=None)


def as_date(value):
    value = _parse(value)
    if isinstance(value, dt.datetime):
        return as_utc(value).date()
    return value


def duration(seconds):
    return None if seconds is None else seconds / 86400


def slug(text, limit=40):
    text = unicodedata.normalize('NFKD', str(text or '')).encode('ascii', 'ignore').decode()
    return re.sub(r'[^A-Za-z0-9]+', '-', text).strip('-').lower()[:limit].strip('-') or 'unknown'


def short_duration(seconds):
    """utils/format.ts duration(): '1h 2m', '2m 5s', '5s'."""
    if seconds is None:
        return DASH
    seconds = int(seconds)
    h, m, s = seconds // 3600, seconds % 3600 // 60, seconds % 60
    return f'{h}h {m}m' if h else (f'{m}m {s}s' if m else f'{s}s')


def pill(status):
    """StatusPill wording and tone."""
    s = (status or '').strip().lower()
    if s in ('passed', 'success', 'recorded', 'submitted'):
        return s.capitalize(), 'good'
    if s == 'failed':
        return 'Failed', 'bad'
    if s in ('pending', 'running'):
        return s.capitalize(), 'warn'
    if s == 'draft':
        return 'Draft', 'neutral'
    if not s:
        return NO_RECORD, 'neutral'
    return s, 'neutral'


def _literal(text):
    """Text safe inside a quoted number-format literal."""
    return str(text).replace('"', "'")


# --- table writing -------------------------------------------------------------------------

def font(bold=False, color=INK, size=10):
    return Font(name=FONT_NAME, size=size, bold=bold, color=color)


class Cell:
    """A value, its Excel number format, the label shown when it is missing, a pill tone, a text colour."""
    __slots__ = ('value', 'fmt', 'missing', 'tone', 'color')

    def __init__(self, value, fmt=None, missing='', tone=None, color=None):
        self.value, self.fmt, self.missing, self.tone, self.color = value, fmt, missing, tone, color


def _lines(text, width):
    """Rough number of wrapped lines for text in a column of the given character width."""
    if not isinstance(text, str) or not text:
        return 1
    capacity = max((width - 1) * 1.1, 1)  # Arial 10pt; capitals are wider
    return sum(max(1, math.ceil(len(part) * (1.3 if part.isupper() else 1.0) / capacity))
               for part in text.split('\n'))


class Table:
    """One worksheet holding one table: a header row, then one row per dashboard row."""

    def __init__(self, workbook, title, columns):
        """columns: [(header, width, align, wrap)]."""
        self.sheet = workbook.create_sheet(title)
        # Room for each header beside its filter button.
        self.columns = [(h, max(w, len(h) * 1.1 + 4), a, wr) for h, w, a, wr in columns]
        self.row = 1
        line = Side(style='thin', color=LINE_STRONG)
        for index, (header, width, align, _) in enumerate(self.columns, 1):
            self.sheet.column_dimensions[get_column_letter(index)].width = width
            cell = self.sheet.cell(1, index, header)
            cell.data_type = 's'
            cell.font = font(True, INK_2)
            cell.fill = PatternFill('solid', fgColor=HEADER_FILL)
            cell.border = Border(bottom=line)
            cell.alignment = Alignment(horizontal=align, vertical='center', wrap_text=False)
        self.sheet.row_dimensions[1].height = 22
        self.sheet.freeze_panes = 'A2'
        self.sheet.print_title_rows = '1:1'

    def add(self, values):
        self.row += 1
        line = Side(style='thin', color=LINE)
        lines = 1
        for index, ((_, width, align, wrap), item) in enumerate(zip(self.columns, values), 1):
            if not isinstance(item, Cell):
                item = Cell(item)
            cell = self.sheet.cell(self.row, index)
            if item.value is None:
                cell.value = item.missing or None
                cell.font = font(color=INK_3)
            else:
                cell.value = item.value
                cell.font = font(color=item.color or INK)
                if item.fmt:
                    cell.number_format = item.fmt
                if item.tone:
                    fill, color = TONES[item.tone]
                    cell.fill = PatternFill('solid', fgColor=fill)
                    cell.font = font(True, color)
            if isinstance(cell.value, str):
                cell.data_type = 's'  # names/titles are untrusted text: never formulas
            cell.border = Border(bottom=line)
            cell.alignment = Alignment(horizontal=align, vertical='center', wrap_text=wrap)
            if wrap:
                lines = max(lines, _lines(cell.value, width))
        self.sheet.row_dimensions[self.row].height = max(18, 13 * lines + 5)

    def empty(self, text):
        """The dashboard's empty-state wording, in place of rows."""
        self.row += 1
        cell = self.sheet.cell(self.row, 1, text)
        cell.data_type = 's'
        cell.font = font(color=INK_3)
        cell.alignment = Alignment(vertical='center')
        self.sheet.row_dimensions[self.row].height = 22

    def close(self, has_rows):
        if has_rows:
            self.sheet.auto_filter.ref = f'A1:{get_column_letter(len(self.columns))}{self.row}'
        setup = self.sheet.page_setup
        setup.orientation, setup.paperSize = 'landscape', self.sheet.PAPERSIZE_A4
        setup.fitToWidth, setup.fitToHeight = 1, 0
        self.sheet.sheet_properties.pageSetUpPr.fitToPage = True
        margins = self.sheet.page_margins
        margins.left = margins.right = 0.4
        margins.top = margins.bottom = 0.5
        self.sheet.oddFooter.right.text = 'Page &P of &N'
        self.sheet.oddFooter.right.size, self.sheet.oddFooter.right.font = 8, FONT_NAME


def xlsx_response(workbook, filename):
    output = io.BytesIO()
    workbook.save(output)
    response = HttpResponse(output.getvalue(), content_type=XLSX_MIME)
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def _workbook(title):
    workbook = Workbook()
    workbook.remove(workbook.active)
    workbook.properties.title = title
    workbook.properties.creator = 'Alfanar Learning Dashboard'
    return workbook


L, C = 'left', 'center'


# --- Learner Details: Attendance ------------------------------------------------------------

def _session_note(session):
    """The evidence line the Live Sessions table shows under the attendance pill."""
    rec = session.get('reconciliation') or {}
    if rec.get('corrected'):
        return 'Verified Teams' + (' · Matrix: absent' if rec.get('matrix_status') == 'absent' else '')
    if rec.get('needs_review'):
        return 'Review'
    if rec.get('reason_code') == 'short_timing_unknown':
        return f"Below {rec.get('minimum_minutes')} min"
    return None


def _clock(value, session_date):
    """Live Sessions timeOnly(): the UTC clock time, prefixed with the day when it is another day."""
    moment = as_utc(value)
    if moment is None:
        return Cell(None, missing=NOT_AVAILABLE)
    other_day = session_date is not None and moment.date() != as_date(session_date)
    return Cell(moment, f'dd mmm {CLOCK}' if other_day else CLOCK)


ATTENDANCE_COLUMNS = [('Session', 12, L, False), ('Date (UTC)', 14, L, False), ('Attendance', 30, L, True),
                      ('First Join (UTC)', 17, L, False), ('Last Leave (UTC)', 17, L, False),
                      ('Total Attended Duration', 24, L, False), ('Learners attended', 12, C, False)]


def _attendance_sheet(workbook, attendance):
    table = Table(workbook, 'Attendance', ATTENDANCE_COLUMNS)
    sessions = attendance.get('sessions') or []
    for s in sessions:
        t = s['timing']
        label = SESSION_STATUS.get(s['status'], s['status'])
        note = _session_note(s)
        visits = t.get('visits') or 0
        table.add([
            Cell(s['number'], SESSION),
            Cell(as_date(s.get('date')), DATE, DASH),
            Cell(f'{label} · {note}' if note else label, tone=SESSION_TONE.get(s['status'])),
            _clock(t.get('first_join'), s.get('date')),
            _clock(t.get('last_leave'), s.get('date')),
            Cell(duration(t.get('duration_seconds')),
                 DURATION + (f'" ({visits} visits)"' if visits > 1 else ''), NOT_AVAILABLE),
            Cell(s.get('learners_attended')),
        ])
    if not sessions:
        table.empty(f"Attendance: Not Available. {attendance.get('reason') or ''}".strip())
    table.close(bool(sessions))


# --- Learner Details: Materials -------------------------------------------------------------

def matrix_rows(matrix, activity_type=None, recorded_only=False, search=''):
    """The Learning Activity Matrix filter (type pill, 'Recorded only', 'Find activity'), unchanged."""
    term = (search or '').strip().lower()
    return [r for r in matrix['rows']
            if (not activity_type or r['kind'] == activity_type)
            and (not recorded_only or r['recorded'])
            and (not term or term in str(r['title']).lower() or term in str(r['activity_id']))]


def _material_kinds(matrix, rows, activity_type):
    """Column groups: the kinds in the exported rows, so a filtered export has no empty groups."""
    if rows:
        return {r['kind'] for r in rows}
    if activity_type:
        return {activity_type}
    return set(matrix.get('kinds') or (r['kind'] for r in matrix['rows']))


def _quiz_cells(r):
    quiz = r.get('quiz')
    if quiz:
        result, tone = pill(quiz.get('latest_status'))
        return [Cell(quiz.get('attempts'), missing=DASH), Cell(quiz.get('latest_score'), PERCENT, DASH),
                Cell(quiz.get('best_score'), PERCENT, DASH), Cell(result, tone=tone)]
    if r['kind'] == 'quiz':
        return [Cell(None, missing=DASH), None, None, None]
    return [None] * 4


def _lesson_cell(r, kind):
    if r['kind'] != kind:
        return None
    return Cell('Completed', tone='good') if r.get('lesson') else Cell(None, missing=NO_RECORD)


def _assignment_cells(r):
    if r['kind'] != 'assignment':
        return [None, None]
    assignment = r.get('assignment')
    status, tone = pill(assignment.get('status') if assignment else '')
    grade = None if not assignment else ('Not graded' if assignment.get('grade') is None else assignment['grade'])
    return [Cell(status, tone=tone), grade]


def _evidence_cell(r):
    """The matrix Evidence column: when the LMS recorded the item (UTC date), with the lesson span."""
    lesson, quiz, assignment = r.get('lesson'), r.get('quiz'), r.get('assignment')
    if lesson:
        span = short_duration(lesson.get('recorded_seconds'))
        started = as_date(lesson.get('started_at'))
        return Cell(started, f'{DATE}" · {_literal(span)}"') if started else Cell(f'{DASH} · {span}')
    if quiz and quiz.get('history'):
        return Cell(as_date(quiz['history'][-1].get('created_at')), DATE, DASH)
    if assignment:
        return Cell(as_date(assignment.get('updated_at')), DATE, DASH)
    return None


def _materials_sheet(workbook, matrix, rows, activity_type):
    kinds = _material_kinds(matrix, rows, activity_type)
    lessons = [k for k in LESSON_KINDS if k in kinds]
    columns = [('Learning activity', 54, L, True), ('Type', 11, L, False), ('Item ID', 10, C, False),
               ('Status', 13, L, False)]
    if 'quiz' in kinds:
        columns += [('Attempts', 10, C, False), ('Latest score', 12, C, False), ('Best score', 11, C, False),
                    ('Result', 12, L, False)]
    columns += [(KIND_LABELS[k], 12, L, False) for k in lessons]
    if 'assignment' in kinds:
        columns += [('Submission', 13, L, False), ('Grade', 11, C, False)]
    columns += [('Evidence', 24, L, False)]

    table = Table(workbook, 'Materials', columns)
    for r in rows:
        grey = None if r['recorded'] else INK_3  # the page greys unrecorded items
        recorded, tone = pill('recorded' if r['recorded'] else '')
        values = [Cell(r['title'], color=grey), Cell(r.get('kind_label') or KIND_LABELS.get(r['kind'], r['kind'])),
                  Cell(r['activity_id']), Cell(recorded, tone=tone)]
        if 'quiz' in kinds:
            values += _quiz_cells(r)
        values += [_lesson_cell(r, k) for k in lessons]
        if 'assignment' in kinds:
            values += _assignment_cells(r)
        values.append(_evidence_cell(r))
        table.add(values)
    if not rows:
        table.empty('No activities recorded for this module.' if not matrix['rows']
                    else 'No activities match the current selection.')
    table.close(bool(rows))


def learner_export(detail, matrix, activity_type=None, recorded_only=False, search=''):
    learner = matrix.get('learner') or detail['learner']
    course = matrix['course']
    rows = matrix_rows(matrix, activity_type, recorded_only, search)
    workbook = _workbook(f"{learner['name']} · {course['title']}")
    _attendance_sheet(workbook, matrix['attendance'])
    _materials_sheet(workbook, matrix, rows, activity_type)
    filename = (f"alfanar-learner-{learner['learner_id']}-{slug(learner['name'], 30)}-{slug(course['title'], 40)}"
                f"-{activity_type or 'all'}-activities-{timezone.now():%Y%m%d}.xlsx")
    return xlsx_response(workbook, filename)


# --- Lectures ---------------------------------------------------------------------------

def lecture_participants(detail, attendance=None, search=''):
    """The Learner participation table filter (Attendance select + 'Find a learner'), unchanged."""
    term = (search or '').strip().lower()
    return [p for p in detail['participants']
            if (not attendance or LECTURE_DISPLAY.get(p['attendance'], p['attendance']).lower() == attendance)
            and (not term or term in f"{p['name']} {p['learner_id']} {p.get('email') or ''}".lower())]


def _lecture_duration(seconds, suffix=''):
    """lectureDuration(): whole seconds, '<1s' below one second, 'Not available' when missing."""
    if seconds is None:
        return Cell(None, missing=LECTURE_NOT_AVAILABLE)
    if 0 < seconds < 1:
        return Cell('<1s' + suffix)
    fmt = LECTURE_DURATION if not suffix else ';'.join(f'{part}"{_literal(suffix)}"'
                                                       for part in LECTURE_DURATION.split(';'))
    return Cell(round(seconds) / 86400, fmt)


def _speaking_basis(p):
    if p.get('speaking_seconds') is None:
        return ''
    if p.get('speaking_partial'):
        return ' · Partial transcript estimate'
    return ' · ' + SPEAKING_BASIS.get(p.get('speaking_match'), 'Verified identity')


LECTURE_COLUMNS = [('Learner', 34, L, True), ('Learner ID', 11, C, False), ('Attendance', 13, L, False),
                   ('First join', 11, C, False), ('Last leave', 11, C, False), ('In lecture', 14, L, False),
                   ('Speaking', 34, L, False)]


def lecture_export(detail, filters):
    rows = lecture_participants(detail, filters.get('attendance'), filters.get('search'))
    workbook = _workbook(f"{detail['course']} · lecture learners")
    table = Table(workbook, 'Learners', LECTURE_COLUMNS)
    for p in rows:
        table.add([
            Cell(p['name']), Cell(p['learner_id']),
            Cell(LECTURE_DISPLAY.get(p['attendance'], p['attendance']), tone=LECTURE_TONE.get(p['attendance'])),
            Cell(as_local(p.get('first_join')), LECTURE_CLOCK, LECTURE_NOT_AVAILABLE),
            Cell(as_local(p.get('last_leave')), LECTURE_CLOCK, LECTURE_NOT_AVAILABLE),
            _lecture_duration(p.get('duration_seconds')),
            _lecture_duration(p.get('speaking_seconds'), _speaking_basis(p)),
        ])
    if not rows:
        table.empty('Learner participation is unavailable until the module and meeting are verified.'
                    if detail.get('course_id') is None else 'No learners match the selected attendance or search.')
    table.close(bool(rows))

    date = as_date(detail.get('date'))
    parts = ['alfanar-lecture', slug(detail['course'], 40), f'{date:%Y-%m-%d}' if date else 'undated']
    if filters.get('attendance'):
        parts.append(filters['attendance'])
    if (filters.get('search') or '').strip():
        parts.append('search')
    return xlsx_response(workbook, '-'.join(parts) + '.xlsx')
