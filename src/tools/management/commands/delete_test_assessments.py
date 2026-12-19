import traceback

from django.conf import settings
from django.core.mail import get_connection, send_mail
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from api.utils import parse_ids
from api.utils.delete import build_plan
from api.utils.email import assessment_admin_emails
from api.utils.test_assessments import (
    delete_test_assessment,
    eligible_test_assessments,
    test_assessment_cutoff,
)


class Command(BaseCommand):
    help = (
        "Permanently delete test assessments "
        f"{settings.TEST_ASSESSMENT_RETENTION_DAYS} days after they were created or "
        "marked as test, whichever is later, with their management areas, cascaded rows "
        "and files, and email their admins. Run daily by supervisor with --cron."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List what would be deleted; make no changes and send no email",
        )
        parser.add_argument(
            "--cron",
            action="store_true",
            help="Scheduled run: does nothing unless ENV is prod",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Required to delete outside prod (ENV is not prod)",
        )
        parser.add_argument(
            "--ids",
            help="Comma-separated assessment IDs: only consider these (they must still "
            "be eligible). For manual runs and end-to-end testing.",
        )
        parser.add_argument(
            "--days",
            type=int,
            help="Override TEST_ASSESSMENT_RETENTION_DAYS "
            f"({settings.TEST_ASSESSMENT_RETENTION_DAYS}); requires --ids. E.g. "
            "--ids 123 --days 0 --force deletes test assessment 123 now, for testing "
            "on dev.",
        )

    def handle(self, *args, **options):
        now = timezone.now()
        only_ids = None
        if options["ids"]:
            try:
                only_ids = parse_ids(options["ids"])
            except ValueError as e:
                raise CommandError(f"Invalid --ids: {e}")
        if options["days"] is not None:
            if not only_ids:
                # Never a shorter retention for everything: dev data is a prod copy
                raise CommandError("--days requires --ids")
            if options["days"] < 0:
                raise CommandError("--days must be 0 or more")
        if options["cron"] and (
            only_ids or options["days"] is not None or options["force"]
        ):
            raise CommandError("--cron can't be combined with --ids, --days or --force")

        if settings.ENVIRONMENT != "prod" and not options["dry_run"]:
            if options["cron"]:
                self.stdout.write(f"{now:%Y-%m-%d %H:%M} Skipping: ENV is not prod")
                return
            if not options["force"]:
                raise CommandError(
                    f"ENV is {settings.ENVIRONMENT}, not prod: pass --force to delete "
                    "here, or use --dry-run"
                )

        # No lock needed against a second run (another container, or a manual run
        # during the scheduled one): each delete locks the assessment row and
        # re-checks it, so the second run finds it gone and skips it.
        self.run(now, options["dry_run"], only_ids, options["days"])

    def run(self, now, dry_run, only_ids, days):
        cutoff = test_assessment_cutoff(now, days)
        eligible = eligible_test_assessments(cutoff)
        if only_ids is not None:
            eligible = eligible.filter(pk__in=only_ids)
        ids = list(eligible.order_by("pk").values_list("pk", flat=True))
        self.stdout.write(
            f"{now:%Y-%m-%d %H:%M} {len(ids)} test assessments created and marked "
            f"as test on or before {cutoff:%Y-%m-%d %H:%M}"
        )
        if only_ids is not None and set(ids) != only_ids:
            self.stdout.write(
                self.style.WARNING(
                    f"  not eligible (skipped): {sorted(only_ids - set(ids))}"
                )
            )
        if not ids:
            return

        if dry_run:
            self.describe(build_plan(ids))
            self.stdout.write(self.style.WARNING("Dry run: nothing deleted"))
            return

        problems = []

        def err(message):
            self.stderr.write(message)
            problems.append(message)

        # Admins must be told about each delete, so if the mail server can't be
        # reached, delete nothing and let the next run try again. Each email
        # then gets its own SMTP session: one shared session can go stale
        # between deletes, and an email lost after its delete has committed is
        # never resent.
        try:
            with get_connection():
                pass
        except Exception as e:
            raise CommandError(f"Mail server unreachable, nothing deleted: {e!r}")

        for pk in ids:
            try:
                delete_test_assessment(pk, cutoff, self.stdout.write, err)
            except Exception:
                err(f"Assessment {pk}: delete failed\n{traceback.format_exc()}")

        if problems:
            self.alert_admins(problems)
            raise CommandError(f"{len(problems)} problem(s); see above")
        self.stdout.write(self.style.SUCCESS("Done"))

    def alert_admins(self, problems):
        """
        Nobody watches the scheduled run's log, so failures go to ADMINS. Not
        mail_admins(): SERVER_EMAIL is unset (it would send from root@localhost),
        and an empty ADMINS env var leaves a blank address in settings.ADMINS.
        """
        recipients = [email for _, email in settings.ADMINS if email]
        if not recipients:
            self.stderr.write("ADMINS is not set; no failure alert sent")
            return
        try:
            send_mail(
                f"[Elinor {settings.ENVIRONMENT}] delete_test_assessments problems",
                "\n\n".join(problems),
                settings.DEFAULT_FROM_EMAIL,
                recipients,
            )
        except Exception as e:
            self.stderr.write(f"Failed to alert ADMINS: {e!r}")

    def describe(self, plan):
        for a in plan["assessments"]:
            admins = assessment_admin_emails(a)
            self.stdout.write(
                f"  {a.pk} {a.name!r} ({a.year}), created {a.created_on:%Y-%m-%d}, "
                f"MA {a.management_area_id}, answers {a.n_answers}, "
                f"emails: {', '.join(admins) or 'none (no reachable admin)'}"
            )
        for kept, field, target in plan["nulled_links"]:
            self.stdout.write(
                self.style.WARNING(
                    f"  kept MA {kept} will lose its {field} link to deleted MA {target}"
                )
            )
        for field, pk, path, shared in plan["files"]:
            action = f"keep (used by {shared})" if shared else "delete"
            self.stdout.write(f"  file {path} ({field} {pk}): {action}")
