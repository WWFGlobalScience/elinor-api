"""
Automatic deletion of test assessments (status TEST). An assessment is deleted
settings.TEST_ASSESSMENT_RETENTION_DAYS after it was created or last marked as
test, whichever is later, together with its management area, cascaded rows and
files. Its admins are emailed once the delete is committed.

When it was marked as test comes from the MARK_TEST AssessmentChange event. Test
assessments from before that event existed have none; for them updated_on stands
in, which is never earlier than the real switch, so nothing is deleted early.
"""

from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from ..models import Assessment, AssessmentChange
from .delete import build_plan, delete_files, delete_planned, files_to_delete
from .email import assessment_admin_emails, email_test_assessment_deleted


def test_assessment_cutoff(now=None, days=None):
    now = now or timezone.now()
    if days is None:
        days = settings.TEST_ASSESSMENT_RETENTION_DAYS
    return now - timedelta(days=days)


def eligible_test_assessments(cutoff):
    marked_test_on = Max(
        "assessment_changes__event_on",
        filter=Q(assessment_changes__event_type=AssessmentChange.MARK_TEST),
    )
    return (
        Assessment.objects.filter(status=Assessment.TEST, created_on__lte=cutoff)
        .annotate(marked_test_on=marked_test_on)
        .filter(
            Q(marked_test_on__lte=cutoff)
            | Q(marked_test_on__isnull=True, updated_on__lte=cutoff)
        )
    )


def deletion_notice(assessment):
    """What the email needs, captured before the assessment is gone."""
    ma = assessment.management_area
    return {
        "name": assessment.name,
        "year": assessment.year,
        "management_area": ma.name if ma else None,
        "created_on": assessment.created_on,
        "recipients": assessment_admin_emails(assessment),
    }


def delete_test_assessment(pk, cutoff, out, err):
    """
    Delete one test assessment in its own transaction, if it is still eligible,
    then delete its files and email its admins. Must not be called inside another
    transaction in real use: the email goes out once this one has committed.
    Returns whether it was deleted.
    """
    with transaction.atomic():
        # Lock the row, then re-check: it may have been edited (e.g. no longer
        # test) since it was listed. Two queries: Postgres won't lock rows of
        # an aggregate query.
        list(Assessment.objects.select_for_update().filter(pk=pk).values("pk"))
        if not eligible_test_assessments(cutoff).filter(pk=pk).exists():
            out(f"Assessment {pk}: no longer eligible, skipped")
            return False

        plan = build_plan([pk])
        notice = deletion_notice(plan["assessments"][0])
        paths = files_to_delete(plan)
        totals = delete_planned(plan)

    # Committed
    out(
        f"Assessment {pk} {notice['name']!r} deleted: "
        + ", ".join(f"{model} {n}" for model, n in sorted(totals.items()))
        + f"; kept MA links emptied: {len(plan['nulled_links'])}"
    )
    delete_files(paths, out, err)
    if not notice["recipients"]:
        out("  no reachable admin; no email sent")
        return True
    try:
        email_test_assessment_deleted(notice)
        out(f"  emailed {', '.join(notice['recipients'])}")
    except Exception as e:  # the delete stands; report and move on
        err(f"  failed to email admins of assessment {pk}: {e!r}")
    return True
