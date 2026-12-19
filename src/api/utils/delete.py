"""
Permanent deletion of assessments with their management areas, cascaded rows and
S3 files. Used by the delete_assessments (manual, bulk) and delete_test_assessments
(scheduled) management commands.
"""

from collections import Counter, defaultdict
from contextlib import contextmanager

from django.core.files.storage import default_storage
from django.db.models import Count, Q
from django.db.models.signals import post_delete

from .. import signals
from ..models import Assessment, Collaborator, Document, ManagementArea

# Receivers that must not run during these deletes: collaborator-removal emails, and
# file deletes that would happen inside the transaction (files are deleted on commit
# instead, and only when no kept record uses them).
SUPPRESSED_RECEIVERS = [
    (signals.notify_collaborator_deleted, Collaborator),
    (signals.delete_ap_files, Assessment),
    (signals.delete_ma_files, ManagementArea),
]


@contextmanager
def _suppressed_delete_receivers():
    disconnected = []
    try:
        for receiver, sender in SUPPRESSED_RECEIVERS:
            if not post_delete.disconnect(receiver, sender=sender):
                raise RuntimeError(f"Could not disconnect {receiver.__name__}")
            disconnected.append((receiver, sender))
        yield
    finally:
        for receiver, sender in disconnected:
            post_delete.connect(receiver, sender=sender)


def build_plan(ids, include_orphans=False, orphans_created_before=None):
    """
    Work out everything deleting assessments `ids` touches: their MAs, optionally MAs
    with no assessment, links on kept MAs that will be emptied, and files.
    """
    assessments = list(
        Assessment.objects.filter(pk__in=ids)
        .select_related(
            "management_area",
            "organization",
            "person_responsible",
            "created_by",
            "checkout",
        )
        .prefetch_related("collaborators__user")
        .annotate(
            n_answers=Count("survey_answer_likerts", distinct=True),
            n_flags=Count("assessment_flags", distinct=True),
            n_changes=Count("assessment_changes", distinct=True),
        )
        .order_by("pk")
    )

    listed_mas = {a.management_area_id for a in assessments if a.management_area_id}
    orphans = set()
    if include_orphans:
        qs = ManagementArea.objects.filter(assessment__isnull=True)
        if orphans_created_before:
            qs = qs.filter(created_on__date__lt=orphans_created_before)
        orphans = set(qs.values_list("pk", flat=True))

    links = list(
        ManagementArea.objects.filter(
            Q(parent__isnull=False) | Q(containedby__isnull=False)
        ).values_list("pk", "parent_id", "containedby_id")
    )

    # Orphans referenced by any kept MA are kept; repeat until stable, since keeping
    # an orphan may in turn keep the orphans it refers to.
    delete_mas = listed_mas | orphans
    kept_orphan_refs = defaultdict(set)
    changed = True
    while changed:
        changed = False
        for pk, parent_id, containedby_id in links:
            if pk in delete_mas:
                continue
            for target in (parent_id, containedby_id):
                if target in orphans and target in delete_mas:
                    delete_mas.discard(target)
                    changed = True
                if target in orphans:
                    kept_orphan_refs[target].add(pk)

    # Kept MAs pointing at a deleted MA: Django sets these links to null on delete
    nulled_links = []
    for pk, parent_id, containedby_id in links:
        if pk in delete_mas:
            continue
        for field, target in (("parent", parent_id), ("containedby", containedby_id)):
            if target in delete_mas:
                nulled_links.append((pk, field, target))

    return {
        "assessments": assessments,
        "listed_mas": listed_mas,
        "orphans": orphans,
        "delete_mas": delete_mas,
        "kept_orphan_refs": kept_orphan_refs,
        "nulled_links": nulled_links,
        "files": collect_files(assessments, delete_mas),
    }


def collect_files(assessments, delete_mas):
    """
    [(field, object id, path, kept records sharing the path)]. A file is only
    deleted when the last value is empty.
    """
    files = []
    for a in assessments:
        if a.management_plan_file:
            files.append(
                ("Assessment.management_plan_file", a.pk, a.management_plan_file.name)
            )
    for ma in ManagementArea.objects.filter(pk__in=delete_mas).only(
        "pk", "import_file", "map_image"
    ):
        for field in ("import_file", "map_image"):
            f = getattr(ma, field)
            if f:
                files.append((f"ManagementArea.{field}", ma.pk, f.name))

    assessment_ids = [a.pk for a in assessments]
    result = []
    for field, pk, path in files:
        shared = [
            f"Assessment {x}"
            for x in Assessment.objects.filter(management_plan_file=path)
            .exclude(pk__in=assessment_ids)
            .values_list("pk", flat=True)
        ]
        shared += [
            f"ManagementArea {x}"
            for x in ManagementArea.objects.filter(
                Q(import_file=path) | Q(map_image=path)
            )
            .exclude(pk__in=delete_mas)
            .values_list("pk", flat=True)
        ]
        shared += [
            f"Document {x}"
            for x in Document.objects.filter(file=path).values_list("pk", flat=True)
        ]
        result.append((field, pk, path, ", ".join(shared)))
    return result


def files_to_delete(plan):
    return [path for _, _, path, shared in plan["files"] if not shared]


def delete_planned(plan):
    """
    Delete the plan's assessments and MAs. Call inside a transaction; delete the
    files with delete_files() once it has committed. Returns {model label: rows}.
    """
    with _suppressed_delete_receivers():
        _, a_counts = Assessment.objects.filter(
            pk__in=[a.pk for a in plan["assessments"]]
        ).delete()
        _, ma_counts = ManagementArea.objects.filter(
            pk__in=plan["delete_mas"]
        ).delete()
    totals = Counter(a_counts)
    totals.update(ma_counts)
    return dict(totals)


def delete_files(paths, out, err):
    """Delete storage files, reporting with `out`/`err`; returns the paths that failed."""
    failed = []
    for path in paths:
        try:
            if default_storage.exists(path):
                default_storage.delete(path)
                out(f"  deleted file {path}")
            else:
                out(f"  file not found (skipped) {path}")
        except Exception as e:  # keep going; the DB change is already committed
            failed.append(path)
            err(f"  failed to delete file {path}: {e}")
    return failed
