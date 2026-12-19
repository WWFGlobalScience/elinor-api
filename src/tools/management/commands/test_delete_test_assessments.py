"""
Diagnostic for the automatic deletion of test assessments (delete_test_assessments).
Creates throwaway users, assessments and management areas, sets status through
the real API so the MARK_TEST events are logged as in production, backdates
them, runs the real command and checks what was deleted, kept and emailed.
Everything runs in a transaction that is always rolled back, with the locmem
email backend and a fake file storage, so nothing is saved, sent or deleted.

    docker compose exec elinor_api python manage.py test_delete_test_assessments
"""

from datetime import timedelta
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from api.models import (
    Assessment,
    AssessmentChange,
    Collaborator,
    ManagementArea,
    ManagementAreaZone,
    Profile,
    SurveyAnswerLikert,
    SurveyQuestionLikert,
)
from api.utils import test_assessments as test_assessments_module
from api.utils.test_assessments import delete_test_assessment, test_assessment_cutoff

User = get_user_model()


class Rollback(Exception):
    pass


class FakeStorage:
    def __init__(self):
        self.deleted = []

    def exists(self, path):
        return True

    def delete(self, path):
        self.deleted.append(path)


class Command(BaseCommand):
    help = __doc__

    def handle(self, *args, **options):
        self.failures = 0
        with override_settings(
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
            ALLOWED_HOSTS=["*"],
            # Scenarios are backdated 30 days
            TEST_ASSESSMENT_RETENTION_DAYS=14,
        ):
            mail.outbox = []
            try:
                with transaction.atomic():
                    self.run()
                    raise Rollback
            except Rollback:
                pass
        if self.failures:
            raise CommandError(f"{self.failures} check(s) failed")
        self.stdout.write(self.style.SUCCESS("All checks passed (rolled back)"))

    # ---------- helpers ----------

    def expect(self, label, ok, detail=""):
        if ok:
            self.stdout.write(f"  PASS  {label}")
        else:
            self.failures += 1
            self.stdout.write(self.style.ERROR(f"  FAIL  {label} {detail}"))

    def api(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def api_create(self, user, name, status):
        r = self.api(user).post(
            "/v2/assessments/", {"name": name, "year": 2026, "status": status}, format="json"
        )
        assert r.status_code == 201, (r.status_code, r.data)
        return Assessment.objects.get(pk=r.data["id"])

    def api_status(self, user, assessment, status):
        r = self.api(user).patch(
            f"/v2/assessments/{assessment.pk}/", {"status": status}, format="json"
        )
        assert r.status_code == 200, (r.status_code, r.data)

    def orm_create(self, name, status=Assessment.TEST, ma=None):
        """Like a test assessment from before MARK_TEST existed: no event."""
        return Assessment.objects.create(
            name=name, person_responsible=self.adm, year=2026, status=status,
            management_area=ma,
        )

    def add_collaborators(self, assessment):
        for user, role in (
            (self.adm, Collaborator.ADMIN),
            (self.inactive, Collaborator.ADMIN),
            (self.anonymized, Collaborator.ADMIN),
            (self.contributor, Collaborator.CONTRIBUTOR),
        ):
            Collaborator.objects.get_or_create(
                assessment=assessment, user=user, defaults={"role": role}
            )

    def backdate(self, assessment, updated=True):
        fields = {"created_on": self.old}
        if updated:
            fields["updated_on"] = self.old
        Assessment.objects.filter(pk=assessment.pk).update(**fields)
        AssessmentChange.objects.filter(assessment=assessment).update(event_on=self.old)

    def exists(self, assessment):
        return Assessment.objects.filter(pk=assessment.pk).exists()

    def has_mark_test(self, assessment):
        return AssessmentChange.objects.filter(
            assessment=assessment, event_type=AssessmentChange.MARK_TEST
        ).exists()

    def emails_for(self, name):
        return [m for m in mail.outbox if m.subject.endswith(f"deleted: {name}")]

    def call(self, *args):
        out, err = StringIO(), StringIO()
        call_command("delete_test_assessments", *args, stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    # ---------- scenarios ----------

    def run(self):
        self.old = timezone.now() - timedelta(days=30)
        # Only this run's assessments are test
        Assessment.objects.filter(status=Assessment.TEST).update(
            status=Assessment.NOT_FINALIZED
        )

        def user(username, **kwargs):
            return User.objects.create_user(username, f"{username}@example.org", **kwargs)

        self.adm = user("zz_test_adm")
        self.inactive = user("zz_test_inactive", is_active=False)
        self.anonymized = user("zz_test_anonymized")
        Profile.objects.filter(user=self.anonymized).update(anonymized_on=timezone.now())
        self.contributor = user("zz_test_contributor")
        self.observer = user("zz_test_observer")

        # Management areas: the test MA has a zone, a file of its own and a file
        # it shares with a kept MA; two kept MAs point at it
        test_ma = ManagementArea.objects.create(name="zz test MA", recognition_level=[])
        ManagementAreaZone.objects.create(name="zz zone", management_area=test_ma)
        kept_child = ManagementArea.objects.create(
            name="zz kept MA (parent)", recognition_level=[], parent=test_ma
        )
        kept_inside = ManagementArea.objects.create(
            name="zz kept MA (containedby)", recognition_level=[], containedby=test_ma
        )
        ManagementArea.objects.filter(pk=test_ma.pk).update(
            import_file="ManagementArea/zz/own.zip", map_image="shared/zz.png"
        )
        ManagementArea.objects.filter(pk=kept_child.pk).update(map_image="shared/zz.png")

        # Should be deleted
        legacy = self.orm_create("zz legacy", ma=test_ma)
        Assessment.objects.filter(pk=legacy.pk).update(
            management_plan_file="Assessment/zz/plan.pdf"
        )
        created_test = self.api_create(self.adm, "zz created as test", Assessment.TEST)
        no_admin = self.orm_create("zz no reachable admin")
        # Should be kept
        switched = self.api_create(self.adm, "zz switched recently", Assessment.NOT_FINALIZED)
        reverted = self.orm_create("zz reverted")
        remarked = self.api_create(self.adm, "zz reverted and re-marked", Assessment.TEST)
        edited = self.orm_create("zz legacy edited recently")
        new = self.orm_create("zz new")
        not_test = self.orm_create("zz not test", status=Assessment.NOT_FINALIZED)

        for a in (legacy, created_test, switched, reverted, remarked, edited, new, not_test):
            self.add_collaborators(a)
        Collaborator.objects.create(
            assessment=no_admin, user=self.inactive, role=Collaborator.ADMIN
        )
        Collaborator.objects.create(
            assessment=no_admin, user=self.contributor, role=Collaborator.CONTRIBUTOR
        )

        for a in (legacy, created_test, no_admin, switched, reverted, remarked, not_test):
            self.backdate(a)
        self.backdate(edited, updated=False)

        self.stdout.write("Event logging")
        self.expect("API create as test logs MARK_TEST", self.has_mark_test(created_test))
        self.expect(
            "API create as not test logs nothing", not self.has_mark_test(switched)
        )
        self.api_status(self.adm, switched, Assessment.TEST)
        self.expect("API switch to test logs MARK_TEST", self.has_mark_test(switched))
        self.api_status(self.adm, reverted, Assessment.NOT_FINALIZED)
        self.expect(
            "API revert from test logs UNMARK_TEST",
            AssessmentChange.objects.filter(
                assessment=reverted, event_type=AssessmentChange.UNMARK_TEST
            ).exists(),
        )
        self.api_status(self.adm, not_test, Assessment.TEST)
        self.api_status(self.adm, not_test, Assessment.NOT_FINALIZED)
        self.expect(
            "API revert from test to not finalized never logs re-open",
            not AssessmentChange.objects.filter(
                assessment=not_test, event_type=AssessmentChange.UNSUBMIT
            ).exists(),
        )
        self.stdout.write("Only admins change status to or from test")
        for a in (not_test, new):
            Collaborator.objects.create(
                assessment=a, user=self.observer, role=Collaborator.OBSERVER
            )
        for who in ("contributor", "observer"):
            for label, a, status in (
                (f"{who} can't mark test", not_test, Assessment.TEST),
                (f"{who} can't unmark test", new, Assessment.NOT_FINALIZED),
            ):
                r = self.api(getattr(self, who)).patch(
                    f"/v2/assessments/{a.pk}/", {"status": status}, format="json"
                )
                a.refresh_from_db()
                self.expect(
                    label, r.status_code == 403 and a.status != status, r.status_code
                )
        r = self.api(self.observer).patch(
            f"/v2/assessments/{new.pk}/", {"name": "zz by observer"}, format="json"
        )
        new.refresh_from_db()
        self.expect(
            "observer can't edit anything else either",
            r.status_code == 403 and new.name == "zz new", r.status_code,
        )
        r = self.api(self.observer).get(f"/v2/assessments/{new.pk}/")
        self.expect("observer can still read", r.status_code == 200, r.status_code)
        r = self.api(self.contributor).patch(
            f"/v2/assessments/{new.pk}/", {"name": "zz new"}, format="json"
        )
        self.expect("contributor can still edit a test assessment", r.status_code == 200, r.status_code)
        r = self.api(self.contributor).patch(
            f"/v2/assessments/{new.pk}/", {"status": Assessment.TEST}, format="json"
        )
        self.expect("contributor can send the unchanged test status", r.status_code == 200, r.status_code)

        question = SurveyQuestionLikert.objects.first()
        answer = SurveyAnswerLikert.objects.create(
            assessment=not_test, question=question, choice=1
        )
        r = self.api(self.contributor).patch(
            f"/v2/surveyanswerlikerts/{answer.pk}/",
            {"assessment": new.pk},
            format="json",
        )
        answer.refresh_from_db()
        self.expect(
            "contributor can't move an answer into a test assessment",
            r.status_code == 403 and answer.assessment_id == not_test.pk,
            r.status_code,
        )

        self.api_status(self.adm, remarked, Assessment.NOT_FINALIZED)
        self.api_status(self.adm, remarked, Assessment.TEST)
        # The API saves bumped updated_on; put it back so only the events count
        for a in (switched, reverted, remarked):
            Assessment.objects.filter(pk=a.pk).update(updated_on=self.old)

        # Hard-deleting a user keeps their events, so an older MARK_TEST can't
        # take over from theirs
        marker = User.objects.create_user("zz_test_marker", "zz_test_marker@example.org")
        event = AssessmentChange.objects.create(
            assessment=new, user=marker, event_type=AssessmentChange.MARK_TEST
        )
        marker.delete()
        self.expect(
            "hard-deleting a user keeps their events",
            AssessmentChange.objects.filter(pk=event.pk, user=None).exists(),
        )
        event.delete()

        self.stdout.write("Dry run and cron gate")
        out, _ = self.call("--dry-run")
        self.expect("dry run lists 3 assessments", " 3 test assessments" in out, out)
        self.expect("dry run deletes nothing", self.exists(legacy))
        self.expect(
            "dry run warns about kept MA links",
            f"kept MA {kept_child.pk} will lose its parent link" in out
            and f"kept MA {kept_inside.pk} will lose its containedby link" in out,
            out,
        )
        with override_settings(ENVIRONMENT="dev"):
            out, _ = self.call("--cron")
        self.expect("--cron off prod does nothing", "Skipping" in out and self.exists(legacy))
        with override_settings(ENVIRONMENT="dev"):
            out, _ = self.call("--cron", "--dry-run")
        self.expect("--cron --dry-run off prod does nothing", "Skipping" in out, out)
        with override_settings(ENVIRONMENT="dev"):
            for args in (
                [],  # off prod without --force
                ["--ids", str(new.pk), "--days", "0"],  # same
                ["--days", "0", "--force"],
                ["--cron", "--ids", str(new.pk)],
                ["--cron", "--force"],
            ):
                label = f"'{' '.join(args)}' refused off prod"
                try:
                    self.call(*args)
                    self.expect(label, False)
                except CommandError:
                    self.expect(label, True)
        self.expect("refused runs delete nothing", self.exists(legacy) and self.exists(new))

        with override_settings(ENVIRONMENT="prod"), mock.patch(
            "tools.management.commands.delete_test_assessments.get_connection",
            side_effect=OSError("connection refused"),
        ):
            try:
                self.call("--cron")
                refused = False
            except CommandError:
                refused = True
        self.expect("mail server unreachable: nothing deleted", refused and self.exists(legacy))

        self.stdout.write("Scheduled run")
        mail.outbox = []
        storage = FakeStorage()
        with override_settings(ENVIRONMENT="prod"), mock.patch(
            "api.utils.delete.default_storage", storage
        ):
            out, err = self.call("--cron")
        self.expect("no errors", not err, err)
        for a in (legacy, created_test, no_admin):
            self.expect(f"deleted: {a.name}", not self.exists(a))
        for a in (switched, reverted, remarked, edited, new, not_test):
            self.expect(f"kept: {a.name}", self.exists(a))

        self.expect(
            "test MA and its zone deleted",
            not ManagementArea.objects.filter(pk=test_ma.pk).exists()
            and not ManagementAreaZone.objects.filter(management_area_id=test_ma.pk).exists(),
        )
        kept_child.refresh_from_db()
        kept_inside.refresh_from_db()
        self.expect(
            "kept MAs survive with links emptied",
            kept_child.parent_id is None and kept_inside.containedby_id is None,
        )
        self.expect(
            "unshared files deleted, shared file kept",
            sorted(storage.deleted)
            == ["Assessment/zz/plan.pdf", "ManagementArea/zz/own.zip"],
            storage.deleted,
        )
        self.expect(
            "users untouched",
            User.objects.filter(
                pk__in=[self.adm.pk, self.inactive.pk, self.contributor.pk]
            ).count() == 3,
        )

        legacy_mail = self.emails_for(legacy.name)
        self.expect(
            "one email, to the reachable admin only",
            len(legacy_mail) == 1 and legacy_mail[0].to == [self.adm.email],
            [m.to for m in legacy_mail],
        )
        self.expect("no email without a reachable admin", not self.emails_for(no_admin.name))
        self.expect(
            "no 'removed as collaborator' emails",
            not [m for m in mail.outbox if "Removed as collaborator" in m.subject],
            [m.subject for m in mail.outbox],
        )
        self.expect(
            "only deletion emails sent",
            len(mail.outbox) == 2,
            [m.subject for m in mail.outbox],
        )

        self.stdout.write("Edge cases")
        # Reverted between listing and deleting: the re-check skips it
        cutoff = test_assessment_cutoff()
        Assessment.objects.filter(pk=reverted.pk).update(status=Assessment.TEST)
        self.api_status(self.adm, reverted, Assessment.NOT_FINALIZED)
        deleted = delete_test_assessment(
            reverted.pk, cutoff, lambda s: None, lambda s: None
        )
        self.expect("reverted after listing: skipped", not deleted and self.exists(reverted))

        # An email failure doesn't undo the delete, and ADMINS are alerted
        mail.outbox = []
        failed = False
        with override_settings(ADMINS=[("ops", "ops@example.org"), ("unset", "")]), (
            mock.patch.object(
                test_assessments_module,
                "email_test_assessment_deleted",
                side_effect=RuntimeError("SMTP down"),
            )
        ):
            try:
                self.call("--ids", str(new.pk), "--days", "0", "--force")
            except CommandError:
                failed = True
        alerts = [m for m in mail.outbox if m.to == ["ops@example.org"]]
        self.expect(
            "email failure: still deleted, command fails, ADMINS alerted",
            failed and not self.exists(new) and len(alerts) == 1
            and "SMTP down" in alerts[0].body
            and "'zz new'" in alerts[0].body and self.adm.email in alerts[0].body,
            [(m.to, m.subject) for m in mail.outbox],
        )

        # An edit committed while another save waits for the lock isn't undone
        from api.resources import assessment as assessment_resources
        real_lock = assessment_resources.lock_or_404

        def edit_then_lock(model, pk):
            Assessment.objects.filter(pk=pk).update(context="zz concurrent edit")
            return real_lock(model, pk)

        with mock.patch.object(assessment_resources, "lock_or_404", edit_then_lock):
            r = self.api(self.adm).patch(
                f"/v2/assessments/{switched.pk}/", {"name": switched.name}, format="json"
            )
        switched.refresh_from_db()
        self.expect(
            "overlapping save keeps the other edit",
            r.status_code == 200 and switched.context == "zz concurrent edit",
            (r.status_code, switched.context),
        )

        # A save of a management area that was deleted meanwhile is refused, not
        # re-inserted: simulate by deleting it after the view has loaded it
        ma = ManagementArea.objects.create(name="zz MA saved during delete", recognition_level=[])
        self.add_collaborators(self.orm_create("zz MA owner", ma=ma))
        from api.resources.management import ManagementAreaViewSet
        real = ManagementAreaViewSet.perform_update

        def delete_then_update(view, serializer):
            Assessment.objects.filter(management_area=ma).delete()
            ManagementArea.objects.filter(pk=ma.pk).delete()
            real(view, serializer)

        with mock.patch.object(ManagementAreaViewSet, "perform_update", delete_then_update):
            r = self.api(self.adm).patch(
                f"/v2/managementareas/{ma.pk}/", {"name": "zz renamed"}, format="json"
            )
        self.expect(
            "MA saved after its delete: 404, not re-inserted",
            r.status_code == 404 and not ManagementArea.objects.filter(pk=ma.pk).exists(),
            r.status_code,
        )

        # Manual end-to-end form used on dev
        out, _ = self.call("--ids", str(edited.pk), "--days", "0", "--force")
        self.expect("--ids X --days 0 --force deletes X off prod", not self.exists(edited), out)
        self.expect("--ids leaves others alone", self.exists(switched) and self.exists(remarked))
