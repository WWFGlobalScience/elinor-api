"""
Diagnostic for account deletion (POST /rest-auth/user/anonymize/). Creates
throwaway users and assessments, exercises the real endpoint and related ones,
and checks the results. Everything runs in a transaction that is always rolled
back, with the locmem email backend, so nothing is saved and nothing is sent.

    docker compose exec elinor_api python manage.py test_anonymize_user
"""

from unittest import mock

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.mail.backends.locmem import EmailBackend as LocmemBackend
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient

from api.models import Assessment, AssessmentFlag, Collaborator, Organization
from api.utils import anonymize as anonymize_module
from api.utils import email as email_module
from api.utils.anonymize import ANONYMIZED_EMAIL, anonymize_user
from api.resources.base import SelfSerializer
from api.utils.assessment import notify_assessment_checkout

User = get_user_model()
PASSWORD = "correct-horse-battery-staple-42"
CONTACT = "contact@example.org"


class Rollback(Exception):
    pass


class Command(BaseCommand):
    help = __doc__

    def handle(self, *args, **options):
        self.failures = 0
        with override_settings(
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
            EMAIL_CONTACT=CONTACT,
            ALLOWED_HOSTS=["*"],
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

    def expect(self, label, ok, detail=""):
        if ok:
            self.stdout.write(f"  PASS  {label}")
        else:
            self.failures += 1
            self.stdout.write(self.style.ERROR(f"  FAIL  {label} {detail}"))

    def make_user(self, username, **kwargs):
        user = User.objects.create_user(
            username, f"{username}@example.org", PASSWORD, **kwargs
        )
        EmailAddress.objects.create(
            user=user, email=user.email, primary=True, verified=True
        )
        return user

    def client(self, user=None):
        client = APIClient()
        if user:
            token, _ = Token.objects.get_or_create(user=user)
            client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        return client

    def run(self):
        org = Organization.objects.create(name="Anonymize test org")
        target = self.make_user("anon.target.test", first_name="Tara", last_name="Target")
        target.profile.affiliation = org
        target.profile.save()
        staff = self.make_user("anon.staff.test", is_staff=True)
        admin = self.make_user("anon.admin.test", first_name="Ada", last_name="Admin")
        contrib = self.make_user("anon.contrib.test", first_name="Cy", last_name="Contrib")

        # sole: target is the only admin. shared: target contributes, admin is admin.
        sole = Assessment.objects.create(
            name="Anon test sole-admin", person_responsible=target, year=2026
        )
        shared = Assessment.objects.create(
            name="Anon test shared", person_responsible=admin, year=2026
        )
        other = Assessment.objects.create(
            name="Anon test other", person_responsible=admin, year=2026
        )
        for assessment, user, role in [
            (sole, target, Collaborator.ADMIN),
            (sole, contrib, Collaborator.CONTRIBUTOR),
            (shared, admin, Collaborator.ADMIN),
            (shared, target, Collaborator.CONTRIBUTOR),
            (other, admin, Collaborator.ADMIN),
        ]:
            Collaborator.objects.create(assessment=assessment, user=user, role=role)
        Assessment.objects.filter(pk=sole.pk).update(checkout=target)

        # gone_coadmin: target's co-admin already deleted their account, so
        # target is effectively the sole admin
        gone = self.make_user("anon.gone.test", is_active=False)
        gone.profile.anonymized_on = timezone.now()
        gone.profile.save()
        gone_coadmin = Assessment.objects.create(
            name="Anon test gone co-admin", person_responsible=gone, year=2026
        )
        for user, role in [
            (gone, Collaborator.ADMIN),
            (target, Collaborator.ADMIN),
            (contrib, Collaborator.OBSERVER),
        ]:
            Collaborator.objects.create(assessment=gone_coadmin, user=user, role=role)

        session = SessionStore()
        session["_auth_user_id"] = str(target.pk)
        session.create()

        target_client = self.client(target)
        old_token = target_client._credentials["HTTP_AUTHORIZATION"]
        old_email, old_username = target.email, target.username
        collaborator_count = Collaborator.objects.filter(user=target).count()
        url = "/rest-auth/user/anonymize/"
        mail.outbox = []

        self.stdout.write("Endpoint")
        r = self.client().post(url, {"password": PASSWORD}, format="json")
        self.expect("unauthenticated -> 401", r.status_code == 401, r.status_code)
        r = self.client(staff).post(url, {"password": PASSWORD}, format="json")
        self.expect("staff -> 403", r.status_code == 403, r.status_code)
        r = target_client.post(url, {}, format="json")
        self.expect("missing password -> 400", r.status_code == 400, r.status_code)
        r = target_client.post(url, {"password": "wrong"}, format="json")
        self.expect("wrong password -> 400", r.status_code == 400, r.status_code)
        r = target_client.post(url, [], format="json")
        self.expect("non-object JSON body -> 400", r.status_code == 400, r.status_code)
        stale_target = User.objects.get(pk=target.pk)

        with TestCase.captureOnCommitCallbacks(execute=True):
            r = target_client.post(url, {"password": PASSWORD}, format="json")
        self.expect("correct password -> 200", r.status_code == 200, r.status_code)
        self.expect(
            "response lists sole-admin assessment",
            r.json()
            == {
                "sole_admin_assessments": [
                    {"id": gone_coadmin.pk, "name": gone_coadmin.name},
                    {"id": sole.pk, "name": sole.name},
                ]
            },
            r.json(),
        )

        self.stdout.write("User and related rows")
        target.refresh_from_db()
        profile = target.profile
        profile.refresh_from_db()
        self.stdout.write(f"  (now {target.username} / {target.get_full_name()})")
        self.expect(
            "username is adjective_animal",
            target.username != old_username
            and target.username == f"{target.first_name}_{target.last_name}".lower(),
            target.username,
        )
        self.expect(
            "email is catchall",
            target.email == ANONYMIZED_EMAIL.format(pk=target.pk),
            target.email,
        )
        self.expect("password unusable", not target.has_usable_password())
        self.expect("inactive", not target.is_active)
        self.expect("last_login cleared", target.last_login is None)
        self.expect("anonymized_on set", profile.anonymized_on is not None)
        self.expect("affiliation cleared", profile.affiliation is None)
        self.expect(
            "EmailAddress rows deleted",
            not EmailAddress.objects.filter(user=target).exists(),
        )
        self.expect("tokens deleted", not Token.objects.filter(user=target).exists())
        self.expect(
            "session deleted",
            not Session.objects.filter(pk=session.session_key).exists(),
        )
        sole.refresh_from_db()
        self.expect("checkout cleared", sole.checkout_id is None)
        self.expect(
            "collaborator rows kept",
            Collaborator.objects.filter(user=target).count() == collaborator_count,
        )

        self.stdout.write("Emails")
        sent = {(tuple(m.to), m.subject): m for m in mail.outbox}
        for m in mail.outbox:
            self.stdout.write(f"  ({m.to}: {m.subject})")
        self.expect(
            "5 emails, no collaborator-change emails",
            len(mail.outbox) == 5,
            len(mail.outbox),
        )
        self.expect(
            "no email to the already-deleted co-admin",
            not any(gone.email in m.to for m in mail.outbox),
        )

        def sent_to(to):
            return [m for (t, _), m in sent.items() if t == (to,)]

        [m] = sent_to(CONTACT) or [None]
        self.expect(
            "Elinor admins: real name, sole-admin assessments",
            m is not None
            and "Tara Target" in m.body
            and sole.name in m.body
            and gone_coadmin.name in m.body,
        )
        subjects = sorted(m.subject for m in sent_to(contrib.email))
        self.expect(
            "sole-admin assessments: remaining collaborators asked",
            subjects
            == sorted(f"[Elinor] {a.name} needs a new admin" for a in (sole, gone_coadmin)),
            subjects,
        )
        self.expect(
            "collaborator email doesn't reveal the anonymous name",
            all(target.get_full_name() not in m.body for m in sent_to(contrib.email)),
        )
        [m] = sent_to(admin.email) or [None]
        self.expect(
            "shared assessment: other admin notified",
            m is not None and shared.name in m.subject,
        )
        [m] = sent_to(old_email) or [None]
        self.expect(
            "user confirmation at original address",
            m is not None and "Tara" in m.body and target.get_full_name() in m.body,
        )

        self.stdout.write("Access afterwards")
        mail.outbox = []
        old = APIClient()
        old.credentials(HTTP_AUTHORIZATION=old_token)
        r = old.get("/rest-auth/user/")
        self.expect("old token -> 401", r.status_code == 401, r.status_code)
        for login in (old_username, old_email, target.username):
            r = self.client().post(
                "/rest-auth/login/", {"username": login, "password": PASSWORD}, format="json"
            )
            self.expect(f"login as {login} fails", r.status_code == 400, r.status_code)
        for email in (old_email, target.email):
            self.client().post("/rest-auth/password/reset/", {"email": email}, format="json")
        self.expect("password reset sends nothing", len(mail.outbox) == 0, len(mail.outbox))

        self.stdout.write("Other users' view")
        admin_client = self.client(admin)
        r = admin_client.get("/v2/users/", {"search": target.username})
        self.expect("hidden from user search", r.json().get("count") == 0, r.json().get("count"))
        r = admin_client.get(f"/v2/users/{target.pk}/")
        self.expect(
            "retrievable by id, is_anonymized=true",
            r.status_code == 200 and r.json().get("is_anonymized") is True,
            r.status_code,
        )
        r = admin_client.get(f"/v2/users/{admin.pk}/")
        self.expect("others is_anonymized=false", r.json().get("is_anonymized") is False)
        r = admin_client.post(
            "/v2/collaborators/",
            {"assessment": other.pk, "user": target.pk, "role": Collaborator.OBSERVER},
            format="json",
        )
        self.expect(
            "can't be added as collaborator",
            r.status_code == 400 and "user" in r.json(),
            (r.status_code, r.json()),
        )
        r = admin_client.patch(
            f"/v2/assessments/{other.pk}/", {"person_responsible": target.pk}, format="json"
        )
        self.expect(
            "can't become person_responsible",
            r.status_code == 400 and "person_responsible" in r.json(),
            (r.status_code, r.json()),
        )
        su = User.objects.create_superuser("anon.su.test", "anon.su.test@example.org", PASSWORD)
        web = Client()
        web.force_login(su)
        for path in ("/admin/auth/user/", "/admin/auth/user/?profile__anonymized_on__isempty=0"):
            r = web.get(path)
            self.expect(f"admin {path} -> 200", r.status_code == 200, r.status_code)
        self.expect(
            "admin filter shows the anonymized user",
            target.username in r.content.decode() and admin.username not in r.content.decode(),
        )
        r = web.get(f"/admin/auth/user/{target.pk}/change/")
        self.expect("admin change page -> 200", r.status_code == 200, r.status_code)

        r = self.client(contrib).patch(
            f"/v2/assessments/{sole.pk}/",
            {"person_responsible": target.pk, "name": "Anon test sole-admin renamed"},
            format="json",
        )
        self.expect(
            "existing person_responsible can stay",
            r.status_code == 200,
            (r.status_code, r.content[:300]),
        )

        self.after_deletion(target, admin, contrib, gone, sole, shared, stale_target)
        self.robustness(admin)

    def after_deletion(self, target, admin, contrib, gone, sole, shared, stale_target):
        """Deleted accounts keep their collaborator rows: nothing should treat them
        as working admins or email their catchall address."""
        self.stdout.write("Deleted collaborators afterwards")
        mail.outbox = []

        both = Assessment.objects.create(
            name="Anon test deleted + live admin", person_responsible=admin, year=2026
        )
        live = Collaborator.objects.create(
            assessment=both, user=admin, role=Collaborator.ADMIN
        )
        deleted = Collaborator.objects.create(
            assessment=both, user=gone, role=Collaborator.ADMIN
        )
        mail.outbox = []
        admin_client = self.client(admin)
        r = admin_client.patch(
            f"/v2/collaborators/{live.pk}/", {"role": Collaborator.CONTRIBUTOR}, format="json"
        )
        self.expect(
            "last working admin can't step down (deleted co-admin doesn't count)",
            r.status_code == 400,
            r.status_code,
        )
        r = admin_client.delete(f"/v2/collaborators/{live.pk}/")
        self.expect("last working admin can't leave", r.status_code == 400, r.status_code)

        r = admin_client.delete(f"/v2/collaborators/{deleted.pk}/")
        self.expect("deleted admin's row can be removed", r.status_code == 204, r.status_code)
        r = admin_client.patch(
            f"/v2/collaborators/{Collaborator.objects.get(assessment=shared, user=target).pk}/",
            {"role": Collaborator.OBSERVER},
            format="json",
        )
        self.expect("deleted collaborator's role can change", r.status_code == 200, r.status_code)
        self.expect(
            "admins told about those changes without the catchall address",
            len(mail.outbox) == 2
            and all(m.to == [admin.email] for m in mail.outbox)
            and not any("catchall-" in m.body for m in mail.outbox),
            [(m.to, m.subject) for m in mail.outbox],
        )

        # sole's only admin is the deleted target
        mail.outbox = []
        email_module.email_assessment_admins(
            subject="Hello",
            message="Is anyone there?",
            name="Visitor",
            from_email="visitor@example.org",
            assessment=sole,
        )
        [m] = mail.outbox or [None]
        self.expect(
            "contact form with no working admin goes to Elinor admins",
            m is not None and m.to == [CONTACT] and "has no admin" in m.body,
            [(m.to, m.subject) for m in mail.outbox],
        )

        mail.outbox = []
        checked_out = Assessment.objects.get(pk=sole.pk)
        checked_out.checkout = contrib
        notify_assessment_checkout(sole, checked_out, contrib)
        self.expect("checkout with no working admin sends nothing", mail.outbox == [])

        mail.outbox = []
        AssessmentFlag.objects.create(
            assessment=sole,
            reporter=contrib,
            flag_type=AssessmentFlag.INACCURATE,
            explanation="Test flag",
        )
        self.expect(
            "flag emails skip the deleted admin",
            sorted(m.to[0] for m in mail.outbox) == sorted([CONTACT, contrib.email]),
            [m.to for m in mail.outbox],
        )

        # Contact request with no assessment (e.g. id 0) sends nothing
        mail.outbox = []
        email_module.email_assessment_admins(
            subject="Hello",
            message="Hi",
            name="Visitor",
            from_email="visitor@example.org",
            assessment=None,
        )
        self.expect("contact request without an assessment sends nothing", mail.outbox == [])

        self.stdout.write("Stale writes can't restore a deleted account")
        serializer = SelfSerializer(
            stale_target, data={"first_name": "Restored"}, partial=True
        )
        serializer.is_valid(raise_exception=True)
        try:
            serializer.save()
            refused = False
        except PermissionDenied:
            refused = True
        target.refresh_from_db()
        self.expect(
            "profile update from a pre-deletion request refused",
            refused and target.first_name != "Restored" and not target.is_active,
        )

        su = User.objects.get(username="anon.su.test")
        web = Client()
        web.force_login(su)
        change_url = f"/admin/auth/user/{target.pk}/change/"
        r = web.post(
            change_url,
            {
                "username": "anon.target.test",
                "email": "anon.target.test@example.org",
                "is_active": "on",
                "date_joined_0": "2026-01-01",
                "date_joined_1": "00:00:00",
                "profile-TOTAL_FORMS": "1",
                "profile-INITIAL_FORMS": "1",
            },
        )
        target.refresh_from_db()
        self.expect(
            "admin change form refuses to save a deleted account",
            r.status_code == 403 and not target.is_active,
            r.status_code,
        )
        r = web.get(change_url)
        self.expect("admin still shows it read-only", r.status_code == 200, r.status_code)
        r = web.post(
            f"/admin/auth/user/{target.pk}/password/",
            {"password1": "Restored-pw-123", "password2": "Restored-pw-123",
             "usable_password": "true"},
        )
        target.refresh_from_db()
        self.expect(
            "admin password change refused for a deleted account",
            r.status_code == 403 and not target.has_usable_password(),
            r.status_code,
        )

        # A request authenticated just before the deletion: its user object
        # is stale and still looks active
        Collaborator.objects.create(assessment=both, user=gone, role=Collaborator.ADMIN)
        stale_gone = User.objects.get(pk=gone.pk)
        stale_gone.is_active = True
        stale_client = APIClient()
        stale_client.force_authenticate(stale_gone)
        r = stale_client.patch(
            f"/v2/assessments/{both.pk}/", {"name": "Restored name"}, format="json"
        )
        both.refresh_from_db()
        self.expect(
            "assessment edit from a pre-deletion request refused",
            r.status_code == 403 and both.name != "Restored name",
            r.status_code,
        )

        self.stdout.write("Verification emails")
        mail.outbox = []
        r = self.client().post(
            "/rest-auth/registration/resend-verification-email/",
            {"email": target.email},
            format="json",
        )
        self.expect(
            "resend verification to a deleted account's catchall -> 404, no email",
            r.status_code == 404
            and mail.outbox == []
            and not EmailAddress.objects.filter(user=target).exists(),
            r.status_code,
        )

        self.stdout.write("Deleting users in admin")
        plain = self.make_user("anon.plain.test")
        Collaborator.objects.create(
            assessment=shared, user=plain, role=Collaborator.CONTRIBUTOR
        )
        r = web.post(f"/admin/auth/user/{plain.pk}/delete/", {"post": "yes"})
        self.expect(
            "deleting a collaborator's account in admin works",
            r.status_code == 302 and not User.objects.filter(pk=plain.pk).exists(),
            r.status_code,
        )

        # Names are user input; a line break must not break the email
        mail.outbox = []
        email_module.elinor_email(
            "Reef A\nReef B",
            "emails/notify_assessment_admins.html",
            [admin.email],
            context={"message": "m", "assessment": shared},
            raise_on_failure=True,
        )
        self.expect(
            "line break in a subject is flattened",
            [m.subject for m in mail.outbox] == ["[Elinor] Reef A Reef B"],
            [m.subject for m in mail.outbox],
        )

    def robustness(self, admin):
        self.stdout.write("Robustness")
        # Throttle: password guessing with a stolen token
        guesser = self.make_user("anon.guesser.test")
        client = self.client(guesser)
        codes = [
            client.post(
                "/rest-auth/user/anonymize/", {"password": "wrong"}, format="json"
            ).status_code
            for _ in range(6)
        ]
        self.expect("6th attempt in an hour -> 429", codes == [400] * 5 + [429], codes)

        # One failing email doesn't stop the others
        leaver = self.make_user("anon.leaver.test", first_name="Lee", last_name="Leaver")
        Collaborator.objects.create(
            assessment=Assessment.objects.create(
                name="Anon test leaver", person_responsible=admin, year=2026
            ),
            user=leaver,
            role=Collaborator.CONTRIBUTOR,
        )
        real_send = email_module.elinor_email

        def failing_send(subject, *args, **kwargs):
            if subject == "Your account has been deleted":
                raise TypeError("simulated template error")
            return real_send(subject, *args, **kwargs)

        # A name collision with another account at save time is retried
        taken = User.objects.get(username="anon.guesser.test")
        names = iter(
            [(taken.username, "Taken", "Name"), ("fresh_name_test", "Fresh", "Name")]
        )
        class CloseFails(LocmemBackend):
            def close(self):
                raise OSError("simulated close failure")

        mail.outbox = []
        with (
            mock.patch.object(email_module, "get_connection", lambda: CloseFails()),
            mock.patch.object(email_module, "elinor_email", failing_send),
            mock.patch.object(
                anonymize_module, "_anonymous_identity", lambda _: next(names)
            ),
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            anonymize_user(leaver)
        leaver.refresh_from_db()
        self.expect(
            "username collision retried",
            leaver.username == "fresh_name_test",
            leaver.username,
        )
        self.expect(
            "Elinor-admin email still sent after the user's email failed"
            " and closing the connection failed",
            [m.to for m in mail.outbox] == [[CONTACT]],
            [m.to for m in mail.outbox],
        )
        su = User.objects.get(username="anon.su.test")
        web = Client()
        web.force_login(su)
        r = web.post(f"/admin/auth/user/{leaver.pk}/delete/", {"post": "yes"})
        self.expect(
            "deleting an anonymized account with collaborations in admin works",
            r.status_code == 302 and not User.objects.filter(pk=leaver.pk).exists(),
            r.status_code,
        )

