import logging
import smtplib
import time
from django.conf import settings
from django.core.mail import EmailMessage, get_connection
from django.template.loader import render_to_string
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException
from ..models import Collaborator, Profile

logger = logging.getLogger(__name__)

# One retry after this delay. Runs inside the request on a sync gunicorn worker
# (4 workers, 300s timeout), so keep it short; longer back-off belongs in a queue.
TRANSIENT_RETRY_DELAY = 5  # seconds


class EmailSendFailed(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = (
        "We couldn't send the email right now. Please try again in a few minutes."
    )
    default_code = "email_send_failed"


def _is_transient(e):
    """
    True only for temporary (4xx) failures where the server explicitly did not
    accept the message, so resending can't produce a duplicate. Deliberately
    excludes a bare SMTPResponseException and SMTPServerDisconnected, either of
    which can occur after the message was accepted.
    """
    if isinstance(e, smtplib.SMTPRecipientsRefused):
        return bool(e.recipients) and all(
            400 <= code < 500 for code, _ in e.recipients.values()
        )
    if isinstance(
        e, (smtplib.SMTPDataError, smtplib.SMTPSenderRefused, smtplib.SMTPConnectError)
    ):
        return 400 <= e.smtp_code < 500
    return False


def send_with_retry(send, description):
    """
    Call `send()`, retrying once after TRANSIENT_RETRY_DELAY if the SMTP server
    temporarily rejects the message (e.g. Gmail's "451 4.3.0 temporarily rejected").
    Any remaining SMTP or connection failure is logged and raised as EmailSendFailed.
    """
    try:
        try:
            send()
        except smtplib.SMTPException as e:
            if not _is_transient(e):
                raise
            logger.warning(
                "Transient SMTP error sending %r (%r); retrying once", description, e
            )
            time.sleep(TRANSIENT_RETRY_DELAY)
            send()
    except (smtplib.SMTPException, OSError) as e:
        logger.exception("Failed to send email %r", description)
        raise EmailSendFailed() from e


def base_email_context():
    """Context every email template (ours and allauth's) can rely on."""
    return {
        "frontend_domain": settings.FRONTEND_DOMAIN,
        "api_domain": settings.API_DOMAIN,
        "elinor_contact": settings.EMAIL_CONTACT,
        "logo_url": f"{settings.API_DOMAIN}{settings.STATIC_URL}email/logo.png",
        "timestamp": timezone.now().strftime("%Y-%m-%d %H:%M"),
    }


def assessment_url(assessment):
    return f"{settings.FRONTEND_DOMAIN}/assessments/{assessment.pk}"


def html_email_message(subject, html_content, **kwargs):
    """Elinor emails are HTML-only: no text/plain alternative."""
    msg = EmailMessage(subject, html_content, **kwargs)
    msg.content_subtype = "html"
    return msg


def elinor_email(
    subject,
    template,
    to,
    context=None,
    from_email=None,
    reply_to=None,
    raise_on_failure=False,
    connection=None,
):
    """
    Send an Elinor email. Most callers send notifications as a side effect of a
    successful write, so by default a send failure is logged and swallowed rather
    than failing the request; pass raise_on_failure=True when the email is the
    point of the request. Pass an open `connection` to send several emails over
    one SMTP session.
    """
    # Names in subjects are user input; a line break would make Django refuse
    # the header (BadHeaderError)
    _subject = " ".join(f"[Elinor] {subject}".split())
    context = {**base_email_context(), **(context or {})}
    html_content = render_to_string(template, context=context)
    from_email = from_email or settings.DEFAULT_FROM_EMAIL
    reply_to = reply_to or [settings.DEFAULT_FROM_EMAIL]

    msg = html_email_message(
        _subject,
        html_content,
        to=to,
        from_email=from_email,
        reply_to=reply_to,
        connection=connection,
    )
    try:
        send_with_retry(msg.send, _subject)
    except EmailSendFailed:
        if raise_on_failure:
            raise


def close_quietly(connection):
    """Close an SMTP connection, e.g. a possibly broken one after a failed send;
    the next send reopens it. Logs rather than raises."""
    try:
        connection.close()
    except Exception:
        logger.exception("Couldn't close the SMTP connection")


def assessment_admin_emails(assessment, exclude_user=None):
    """
    Email addresses of the assessment's working admins. Admins whose accounts were
    deleted (anonymized) or deactivated are left out: their address is a catchall.
    """
    admins = (
        Collaborator.objects.filter(assessment=assessment)
        .admins()
        .reachable()
        .select_related("user")
    )
    if exclude_user is not None:
        admins = admins.exclude(user=exclude_user)
    return [admin.user.email for admin in admins]


def email_elinor_admins(**kwargs):
    template = "emails/contact_elinor_admins.html"
    from_email = kwargs["from_email"]
    context = {
        "message": kwargs["message"],
        "name": kwargs["name"],
        "from_email": from_email,
    }

    elinor_email(
        kwargs["subject"],
        template,
        [settings.EMAIL_CONTACT],
        context=context,
        reply_to=[from_email],
        raise_on_failure=kwargs.get("raise_on_failure", False),
    )


def email_assessment_admins(**kwargs):
    template = "emails/contact_assessment_admins.html"
    from_email = kwargs["from_email"]
    assessment = kwargs["assessment"]
    context = {
        "message": kwargs["message"],
        "name": kwargs["name"],
        "from_email": from_email,
        "assessment": assessment,
    }
    admin_emails = assessment_admin_emails(assessment)
    if not admin_emails and assessment is not None:
        # Nobody can receive it (e.g. the only admin deleted their account), so
        # Elinor admins get it instead of the sender's message going nowhere.
        admin_emails = [settings.EMAIL_CONTACT]
        context["no_admin"] = True

    elinor_email(
        kwargs["subject"],
        template,
        admin_emails,
        context=context,
        reply_to=[from_email],
        raise_on_failure=kwargs.get("raise_on_failure", False),
    )


def notify_assessment_admins(**kwargs):
    template = "emails/notify_assessment_admins.html"
    assessment = kwargs["assessment"]
    context = {
        "message": kwargs["message"],
        "assessment": assessment,
    }
    admin_emails = assessment_admin_emails(assessment)
    if not admin_emails:
        return

    elinor_email(
        kwargs["subject"],
        template,
        admin_emails,
        context=context,
    )


def email_elinor_admins_flag(assessmentflag, admin_link):
    template = "emails/flag_elinor_admins.html"
    subject = f"Assessment flagged: {assessmentflag.assessment.name}"
    context = {"assessmentflag": assessmentflag, "admin_link": admin_link}

    elinor_email(
        subject,
        template,
        [settings.EMAIL_CONTACT],
        context=context,
    )


def email_assessment_admins_flag(assessmentflag, admin_emails):
    if not admin_emails:
        return
    template = "emails/flag_assessment_admins.html"
    subject = f"Assessment flagged: {assessmentflag.assessment.name}"
    context = {
        "assessmentflag": assessmentflag,
        "assessment_url": assessment_url(assessmentflag.assessment),
    }

    elinor_email(
        subject,
        template,
        admin_emails,
        context=context,
    )


def email_assessment_flagger(assessmentflag):
    template = "emails/flag_assessment_flagger.html"
    subject = f"Assessment flagged: {assessmentflag.assessment.name}"
    context = {"assessmentflag": assessmentflag}

    elinor_email(
        subject,
        template,
        [assessmentflag.reporter.email],
        context=context,
    )


def notify_collaborator_change(**kwargs):
    template = "emails/notify_collaborator_change.html"
    assessment = kwargs["assessment"]
    user = kwargs["user"]
    context = {
        "message": kwargs["message"],
        "assessment": assessment,
        # No link for removals: the user may no longer have access, or the
        # assessment may be being deleted.
        "assessment_url": (
            assessment_url(assessment) if kwargs.get("link", True) else None
        ),
        "user": user,
    }
    if Profile.user_is_anonymized(user):
        # Their address is a catchall; they asked not to hear from us again
        return

    elinor_email(
        kwargs["subject"],
        template,
        [user.email],
        context=context,
    )


def notify_assessment_admins_collaborator_change(**kwargs):
    template = "emails/notify_assessment_admins_collaborator_change.html"
    assessment = kwargs["assessment"]
    user = kwargs["user"]
    context = {
        "message": kwargs["message"],
        "assessment": assessment,
        # No link for removals: the user may no longer have access, or the
        # assessment may be being deleted.
        "assessment_url": (
            assessment_url(assessment) if kwargs.get("link", True) else None
        ),
        "user": user,
        # A deleted account's address is a meaningless catchall
        "user_email": None if Profile.user_is_anonymized(user) else user.email,
    }
    # Exclude the affected user to avoid duplicate emails (they get their own notification)
    admin_emails = assessment_admin_emails(assessment, exclude_user=user)

    if admin_emails:
        elinor_email(
            kwargs["subject"],
            template,
            admin_emails,
            context=context,
        )


def email_test_assessment_deleted(notice):
    """
    Tell a deleted test assessment's admins it is gone. `notice` is built by
    api.utils.test_assessments before the delete, since the assessment and its
    collaborators no longer exist. Raises EmailSendFailed on failure.
    """
    elinor_email(
        f"Test assessment deleted: {notice['name']}",
        "emails/deleted_test_assessment_admins.html",
        notice["recipients"],
        context={
            "assessment": notice,
            "retention_days": settings.TEST_ASSESSMENT_RETENTION_DAYS,
        },
        raise_on_failure=True,
    )


def email_anonymization(snapshot):
    """
    Notify everyone concerned that a user deleted (anonymized) their account.
    `snapshot` is built by api.utils.anonymize before the user's details were
    replaced, so these emails use the real name, never the User object.
    """
    context = {
        "name": snapshot["name"],
        "username": snapshot["username"],
        "user_id": snapshot["user_id"],
        "anonymous_name": snapshot["anonymous_name"],
        "assessments": snapshot["assessments"],
        "needs_admin": [a for a in snapshot["assessments"] if a["sole_admin"]],
    }

    # One SMTP session for all of them: a user on many assessments means many
    # emails, all sent before the response returns
    connection = get_connection()
    try:
        connection.open()
    except Exception:
        logger.exception("Couldn't open an SMTP connection; sending one by one")
        connection = None

    def send(*args, **kwargs):
        # Each email on its own: one failure (template error, unset
        # EMAIL_CONTACT...) must not stop the others
        try:
            elinor_email(*args, raise_on_failure=True, connection=connection, **kwargs)
        except Exception:
            logger.exception("Failed to send account-deleted email %r", args[0])
            if connection is not None:
                close_quietly(connection)

    try:
        _send_anonymization_emails(snapshot, context, send)
    finally:
        if connection is not None:
            close_quietly(connection)


def _send_anonymization_emails(snapshot, context, send):
    # The user's own confirmation first, so it goes out even if the request
    # is cut short while the rest are sent
    send(
        "Your account has been deleted",
        "emails/anonymized_user.html",
        [snapshot["email"]],
        context=context,
    )

    send(
        "User account deleted",
        "emails/anonymized_elinor_admins.html",
        [settings.EMAIL_CONTACT],
        context=context,
    )

    for assessment in snapshot["assessments"]:
        if not assessment["recipients"]:
            continue
        subject = (
            f"{assessment['name']} needs a new admin"
            if assessment["sole_admin"]
            else f"Collaborator account deleted for {assessment['name']}"
        )
        send(
            subject,
            "emails/anonymized_assessment_collaborators.html",
            assessment["recipients"],
            context={
                **context,
                "assessment": assessment,
                "assessment_url": (
                    f"{settings.FRONTEND_DOMAIN}/assessments/{assessment['id']}"
                ),
            },
        )
