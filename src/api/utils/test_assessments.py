"""
Automatic deletion of test assessments. Test assessments from before the
MARK_TEST event existed have none; updated_on stands in, which is never earlier
than the real switch, so nothing is deleted early.
"""

from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from ..models import Assessment, AssessmentChange, ManagementArea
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
    Returns whether it was deleted. Don't call inside another transaction: the
    files and email assume the delete has committed.
    """
    with transaction.atomic():
        # Re-check under the lock: it may have changed since it was listed.
        # Two queries: Postgres won't lock rows of an aggregate query.
        list(Assessment.objects.select_for_update().filter(pk=pk).values("pk"))
        if not eligible_test_assessments(cutoff).filter(pk=pk).exists():
            out(f"Assessment {pk}: no longer eligible, skipped")
            return False
        # Lock the MA too, so an edit can't replace its files after build_plan
        # lists them (MA updates lock this row and get a 404 once it's gone)
        list(
            ManagementArea.objects.select_for_update()
            .filter(assessment__pk=pk)
            .values("pk")
        )

        plan = build_plan([pk])
        notice = deletion_notice(plan["assessments"][0])
        paths = files_to_delete(plan)
        totals = delete_planned(plan)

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
    except Exception as e:
        err(
            f"  failed to email admins of deleted assessment {pk} "
            f"{notice['name']!r} ({notice['year']}, created "
            f"{notice['created_on']:%Y-%m-%d}) at "
            f"{', '.join(notice['recipients'])}: {e!r}"
        )
    return True
