"""
Render one example of every email Elinor sends into a single self-contained HTML
page, written to stdout, for review outside the app (e.g. by Product):

    docker compose exec -T elinor_api python manage.py render_email_examples > emails.html

Each email goes through the real sending code (signals, utils/email.py, the
allauth adapter) inside a transaction that is always rolled back, with the
locmem email backend, so nothing is saved and nothing is sent. Links use the
production domains by default.
"""

import base64
import copy
import html
from pathlib import Path

from allauth.core.context import request_context
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.middleware import SessionMiddleware
from django.core import mail
from django.core.management.base import BaseCommand
from django.db import transaction
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from api.adapter import ElinorAccountAdapter
from api.models import Assessment, AssessmentFlag, Collaborator
from api.resources.authuser import FrontendURLPasswordResetForm
from api.utils.anonymize import anonymize_user
from api.utils.assessment import notify_assessment_checkout
from api.utils.email import email_assessment_admins, email_elinor_admins
from api.utils.test_assessments import delete_test_assessment

PROD_API_DOMAIN = "https://api.elinordata.org"
PROD_FRONTEND_DOMAIN = "https://elinordata.org"
LOGO = Path(__file__).resolve().parents[3] / "api" / "static" / "email" / "logo.png"


class Rollback(Exception):
    pass


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument(
            "--api-domain",
            default=PROD_API_DOMAIN,
            help=f"Default: {PROD_API_DOMAIN}",
        )
        parser.add_argument(
            "--frontend-domain",
            default=PROD_FRONTEND_DOMAIN,
            help=f"Default: {PROD_FRONTEND_DOMAIN}",
        )
        parser.add_argument(
            "--contact-email",
            default=settings.EMAIL_CONTACT or "contact@elinordata.org",
            help="Elinor contact address shown in emails (default: EMAIL_CONTACT)",
        )
        parser.add_argument(
            "--live-logo",
            action="store_true",
            help="Keep the deployed logo URL instead of embedding the logo; "
            "use once the logo is deployed to --api-domain",
        )

    def handle(self, *args, **options):
        self.examples = []

        with override_settings(
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
            API_DOMAIN=options["api_domain"],
            FRONTEND_DOMAIN=options["frontend_domain"],
            EMAIL_CONTACT=options["contact_email"],
        ):
            mail.outbox = []
            try:
                with transaction.atomic():
                    self.generate()
                    raise Rollback
            except Rollback:
                pass

        logo_url = f"{options['api_domain']}{settings.STATIC_URL}email/logo.png"
        logo_data = "data:image/png;base64," + base64.b64encode(LOGO.read_bytes()).decode()

        rows, sections = [], []
        for n, (label, recipient, msg) in enumerate(self.examples, start=1):
            assert msg.content_subtype == "html" and not getattr(
                msg, "alternatives", None
            ), f"{label} is not an HTML-only message"
            body = msg.body
            if not options["live_logo"]:
                body = body.replace(logo_url, logo_data)
            label, recipient, subject = (
                html.escape(label),
                html.escape(recipient),
                html.escape(msg.subject),
            )
            rows.append(
                f'<tr><td>{n}</td><td><a href="#email-{n}">{label}</a></td>'
                f"<td>{recipient}</td><td>{subject}</td></tr>"
            )
            sections.append(
                f'<section id="email-{n}"><h2>{n}. {label}</h2>'
                f"<p class=\"meta\"><strong>Sent to:</strong> {recipient}<br />"
                f"<strong>Subject:</strong> {subject}</p>"
                f'<iframe srcdoc="{html.escape(body, quote=True)}" '
                f'title="{label}" onload="fit(this)"></iframe>'
                f'<p><a href="#top">Back to list</a></p></section>'
            )

        self.stdout.write(
            PAGE.format(
                count=len(self.examples),
                rows="\n".join(rows),
                sections="\n".join(sections),
            ),
            ending="",
        )

    def capture(self, label, recipient, action):
        """Run `action` and record every email it sends under `label`."""
        start = len(mail.outbox)
        action()
        sent = mail.outbox[start:]
        if not sent:
            raise RuntimeError(f"No email sent for {label!r}")
        for msg in sent:
            self.examples.append((label, recipient, msg))

    def discard(self, action):
        action()
        mail.outbox = []

    def generate(self):
        User = get_user_model()
        admin = User.objects.create_user(
            "ana.admin.example",
            "ana.admin@example.org",
            first_name="Ana",
            last_name="Admin",
        )
        collaborator = User.objects.create_user(
            "carlos.collab.example",
            "carlos@example.org",
            first_name="Carlos",
            last_name="Collaborator",
        )
        flagger = User.objects.create_user(
            "fatima.example", "fatima@example.org", first_name="Fatima", last_name="Flagger"
        )

        assessment = Assessment.objects.create(
            name="Example Marine Reserve", person_responsible=admin, year=2026
        )
        self.discard(
            lambda: Collaborator.objects.create(
                assessment=assessment, user=admin, role=Collaborator.ADMIN
            )
        )

        # Collaborator added / role changed / removed. Each sends one email to the
        # collaborator and one to the assessment's other admins.
        collab = Collaborator(
            assessment=assessment, user=collaborator, role=Collaborator.CONTRIBUTOR
        )
        self.capture_pair(
            "Collaborator added", lambda: collab.save()
        )
        collab.role = Collaborator.ADMIN
        self.capture_pair("Collaborator role changed", lambda: collab.save())
        self.capture_pair("Collaborator removed", lambda: collab.delete())

        # Checkout / check-in
        checked_in = copy.copy(assessment)
        checked_out = copy.copy(assessment)
        checked_out.checkout = admin
        self.capture(
            "Assessment checked out",
            "Assessment admins",
            lambda: notify_assessment_checkout(checked_in, checked_out, admin),
        )
        self.capture(
            "Assessment checked in",
            "Assessment admins",
            lambda: notify_assessment_checkout(checked_out, checked_in, admin),
        )

        # Flag: one email each to Elinor admins, assessment admins, and the flagger
        start = len(self.examples)
        self.capture(
            "Assessment flagged",
            "",
            lambda: AssessmentFlag.objects.create(
                assessment=assessment,
                reporter=flagger,
                flag_type=AssessmentFlag.PERSONAL,
                explanation="The context section includes a community member's "
                "phone number.\nPlease remove it.",
            ),
        )
        for i, (to, recipient) in enumerate(
            [
                ("Elinor admins", "Elinor admins"),
                ("assessment admins", "Assessment admins"),
                ("the person who flagged", "Person who flagged"),
            ]
        ):
            label, _, msg = self.examples[start + i]
            self.examples[start + i] = (f"{label} (to {to})", recipient, msg)

        # Contact forms
        message = (
            "Hello,\n\nI'm working on an assessment for a nearby reserve and would "
            "like to compare notes on the governance section.\n\nThanks,\nFatima"
        )
        self.capture(
            "Contact form: Elinor admins",
            "Elinor admins",
            lambda: email_elinor_admins(
                subject="Question about governance attributes",
                message=message,
                name="Fatima Flagger",
                from_email=flagger.email,
            ),
        )
        self.capture(
            "Contact form: assessment admins",
            "Assessment admins",
            lambda: email_assessment_admins(
                subject="Question about Example Marine Reserve",
                message=message,
                name="Fatima Flagger",
                from_email=flagger.email,
                assessment=assessment,
            ),
        )

        # Account deletion: Tara is the only admin of one assessment (Carlos is
        # asked to take over) and a contributor on Ana's (Ana is notified).
        leaver = User.objects.create_user(
            "tara.example", "tara@example.org", first_name="Tara", last_name="Leaver"
        )
        orphan = Assessment.objects.create(
            name="Example Coastal Park", person_responsible=leaver, year=2025
        )

        def add_leaver_collaborations():
            Collaborator.objects.create(
                assessment=orphan, user=leaver, role=Collaborator.ADMIN
            )
            Collaborator.objects.create(
                assessment=orphan, user=collaborator, role=Collaborator.CONTRIBUTOR
            )
            Collaborator.objects.create(
                assessment=assessment, user=leaver, role=Collaborator.CONTRIBUTOR
            )

        self.discard(add_leaver_collaborations)

        def delete_account():
            # The emails are sent on commit, which never happens here
            with TestCase.captureOnCommitCallbacks(execute=True):
                anonymize_user(leaver)

        start = len(self.examples)
        self.capture("Account deleted", "", delete_account)
        # Sent in this order: the user, Elinor admins, then one per assessment
        # by name (Coastal Park, where Tara was the only admin, then Marine Reserve)
        relabel = [
            ("Account deleted (to the user)", "User who deleted their account"),
            ("Account deleted (to Elinor admins)", "Elinor admins"),
            (
                "Account deleted (to collaborators, when it leaves an assessment with no admin)",
                "Assessment collaborators",
            ),
            ("Account deleted (to assessment admins)", "Assessment admins"),
        ]
        assert len(self.examples) - start == len(relabel), "expected 4 account-deleted emails"
        for i, (label, recipient) in enumerate(relabel):
            self.examples[start + i] = (label, recipient, self.examples[start + i][2])

        # Test assessment deleted automatically (delete_test_assessments)
        test_assessment = Assessment.objects.create(
            name="Example Training Reserve",
            person_responsible=admin,
            year=2026,
            status=Assessment.TEST,
        )
        self.discard(
            lambda: Collaborator.objects.create(
                assessment=test_assessment, user=admin, role=Collaborator.ADMIN
            )
        )

        def delete_test():
            delete_test_assessment(
                test_assessment.pk, timezone.now(), lambda s: None, lambda s: None
            )

        self.capture("Test assessment deleted", "Assessment admins", delete_test)

        # allauth: signup email confirmation and password reset
        request = RequestFactory().post("/", HTTP_HOST=settings.API_DOMAIN.split("//")[-1])
        SessionMiddleware(lambda r: None).process_request(request)
        adapter = ElinorAccountAdapter(request)
        with request_context(request):
            self.capture(
                "Confirm email address (signup)",
                "New user",
                lambda: adapter.send_mail(
                    "account/email/email_confirmation_signup",
                    collaborator.email,
                    {"user": collaborator, "key": "MQ:1example:confirmation-key"},
                ),
            )
            form = FrontendURLPasswordResetForm(data={"email": collaborator.email})
            assert form.is_valid(), form.errors
            self.capture("Reset password", "User", lambda: form.save(request))

    def capture_pair(self, label, action):
        start = len(self.examples)
        self.capture(label, "", action)
        new = self.examples[start:]
        assert len(new) == 2, f"{label}: expected 2 emails, got {len(new)}"
        self.examples[start] = (f"{label} (to the collaborator)", "Collaborator", new[0][2])
        self.examples[start + 1] = (
            f"{label} (to assessment admins)",
            "Assessment admins",
            new[1][2],
        )


PAGE = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8" />
<title>Elinor email examples</title>
<style>
  body {{ font-family: Arial, sans-serif; margin: 40px; color: #333; }}
  table {{ border-collapse: collapse; }}
  th, td {{ text-align: left; padding: 6px 12px; border-bottom: 1px solid #ddd; }}
  a {{ color: #077496; }}
  section {{ margin-top: 60px; }}
  .meta {{ font-size: 14px; }}
  iframe {{ display: block; width: 700px; max-width: 100%; height: 900px; border: 1px solid #ccc; }}
  body.phone iframe {{ width: 375px; }}
  .toggle {{ margin: 20px 0; }}
</style>
<script>
  function fit(frame) {{
    try {{ frame.style.height = Math.ceil(frame.contentDocument.querySelector("table").getBoundingClientRect().height) + 2 + "px"; }}
    catch (e) {{}}
  }}
  function setPhone(on) {{
    document.body.classList.toggle("phone", on);
    document.querySelectorAll("iframe").forEach(function (f) {{
      f.style.height = "900px"; fit(f);
    }});
  }}
</script>
</head>
<body>
<h1 id="top">Elinor email examples</h1>
<p>One example of each of the {count} emails Elinor sends, rendered with sample data
and production links. Each email is shown below as recipients will see it.</p>
<label class="toggle"><input type="checkbox" onchange="setPhone(this.checked)" />
Show at phone width</label>
<table>
<tr><th>#</th><th>Email</th><th>Sent to</th><th>Subject line</th></tr>
{rows}
</table>
{sections}
</body>
</html>
"""
