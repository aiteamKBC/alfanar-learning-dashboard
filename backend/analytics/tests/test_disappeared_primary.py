"""Synthetic: an owner-approved merge whose primary original leaves the LMS source.

Production case: an active group's primary (source ID 743) is absent from the current
Google export while other members remain. Sync must keep loading legitimate source
changes, and the owner's group, primary choice and original evidence must be unchanged.
"""
import copy

from django.contrib.auth import get_user_model
from django.test import TestCase

from analytics import identity
from analytics.identity_evidence import projected_matrix
from analytics.importer.service import run_sync
from analytics.importer.sources import SourcePayload
from analytics.lectures.library import canonical_ids
from analytics.models import (Enrollment, IdentityGroup, IdentityOperation, Learner, LearnerIdentity,
                              OriginalLearner, QuizAttempt, Submission)
from .fixtures import _student, build_tables


def without(tables, uid):
    """The same source with every row of one LMS account removed (headers kept)."""
    out = {}
    for title, rows in tables.items():
        out[title] = [rows[0]] + [r for r in rows[1:] if not (r and r[0] is not None and int(float(r[0])) == uid)]
    return out


class DisappearedPrimaryTests(TestCase):
    def setUp(self):
        self.tables = build_tables()
        self.owner = get_user_model().objects.create_user(username='owner_review')
        self.sync()
        p = identity.preview(self.owner, {'kind': 'merge', 'learner_ids': [101, 102], 'primary_id': 101})
        identity.confirm(self.owner, p['token'])
        self.group = IdentityGroup.objects.get(active=True)
        self.operations = IdentityOperation.objects.count()

    def sync(self, tables=None):
        tables = self.tables if tables is None else tables
        return run_sync('excel', fetcher=lambda: SourcePayload('excel', 'synthetic', copy.deepcopy(tables)))

    def assert_owner_decision_unchanged(self):
        self.assertEqual(list(IdentityGroup.objects.filter(active=True).values_list('pk', 'primary_source_id')),
                         [(self.group.pk, 101)])
        self.assertEqual(set(OriginalLearner.objects.filter(group=self.group).values_list('source_id', flat=True)),
                         {101, 102})
        self.assertFalse(OriginalLearner.objects.filter(archived=True).exists())
        self.assertEqual(IdentityOperation.objects.count(), self.operations)  # nothing automatic

    def test_sync_succeeds_and_keeps_merge_when_primary_leaves_source(self):
        source = without(self.tables, 101)
        # A legitimate new source enrolment arriving in the same sync (like learner 744's APLM row).
        source['Al Fanar Students'].append(_student(103, 9001, 25.0))
        run = self.sync(source)
        self.assertEqual(run.status, 'success', run.errors)

        self.assert_owner_decision_unchanged()
        self.assertFalse(OriginalLearner.objects.get(pk=101).in_source)
        # The approved primary stays the displayed learner, with its own original identity.
        self.assertEqual(set(Learner.objects.values_list('source_id', flat=True)), {101, 103})
        primary = Learner.objects.get(source_id=101)
        self.assertEqual((primary.name, primary.email), ('Test Learner One', 'learner101@example.invalid'))
        # Remaining members' source enrolments and activity still load under the primary.
        self.assertEqual(set(Enrollment.objects.filter(learner__source_id=101).values_list('course__source_id', flat=True)), {9001})
        self.assertEqual(QuizAttempt.objects.filter(enrollment__learner__source_id=101, source_learner_id=102).count(), 2)
        self.assertTrue(Submission.objects.filter(enrollment__learner__source_id=101).exists())
        # The new enrolment synchronised.
        self.assertTrue(Enrollment.objects.filter(learner__source_id=103, course__source_id=9001).exists())
        # The primary's identity row and email alias are retained for attendance and the library.
        self.assertEqual(LearnerIdentity.objects.get(source_id=101).canonical_source_id, 101)
        self.assertEqual(LearnerIdentity.objects.get(source_id=101).email, 'learner101@example.invalid')
        self.assertEqual(canonical_ids()[101], 101)
        # The primary's own stored attendance still counts for the merged learner.
        rows = [dict(id=1, session_id=7, learner_source_id=101, attended=True, presence_seconds=None)]
        self.assertTrue(projected_matrix(rows)[(101, 7)]['attended'])

    def test_primary_returning_to_source_restores_normal_projection(self):
        expected = identity.projection(identity.state().snapshot).fingerprint()
        self.assertEqual(self.sync(without(self.tables, 101)).status, 'success')
        self.assertEqual(self.sync().status, 'success')
        self.assertTrue(OriginalLearner.objects.get(pk=101).in_source)
        self.assertEqual(identity.projection(identity.state().snapshot).fingerprint(), expected)
        self.assert_owner_decision_unchanged()

    def test_owner_can_still_unmerge_group_with_absent_primary(self):
        self.assertEqual(self.sync(without(self.tables, 101)).status, 'success')
        p = identity.preview(self.owner, {'kind': 'unmerge', 'learner_ids': [101]})
        identity.confirm(self.owner, p['token'])
        # Undone by the owner: the absent original no longer displays; the member stands alone.
        self.assertEqual(set(Learner.objects.values_list('source_id', flat=True)), {102, 103})
        self.assertFalse(LearnerIdentity.objects.filter(source_id=101).exists())

    def test_whole_group_leaving_source_still_blocks_and_preserves_dataset(self):
        before = set(Learner.objects.values_list('source_id', flat=True))
        run = self.sync(without(without(self.tables, 101), 102))
        self.assertEqual(run.status, 'failed')
        self.assertIn('Every original identity in an approved merge', run.errors[0])
        self.assertEqual(set(Learner.objects.values_list('source_id', flat=True)), before)
        self.assertTrue(OriginalLearner.objects.get(pk=101).in_source)  # rolled back
        self.assert_owner_decision_unchanged()

    def test_unmerged_learner_leaving_source_is_unchanged_behaviour(self):
        self.assertEqual(self.sync(without(self.tables, 103)).status, 'success')
        self.assertEqual(set(Learner.objects.values_list('source_id', flat=True)), {101})
        self.assertFalse(LearnerIdentity.objects.filter(source_id=103).exists())
        rows = [dict(id=1, session_id=7, learner_source_id=103, attended=True, presence_seconds=None)]
        self.assertEqual(projected_matrix(rows), {})
        self.assert_owner_decision_unchanged()
