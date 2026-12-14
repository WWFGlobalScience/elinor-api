import logging

from allauth.account.adapter import DefaultAccountAdapter
from django.template import TemplateDoesNotExist
from django.template.loader import get_template, render_to_string

from .utils.email import (
    EmailSendFailed,
    base_email_context,
    html_email_message,
    send_with_retry,
)

logger = logging.getLogger(__name__)


class ElinorAccountAdapter(DefaultAccountAdapter):
    def send_mail(self, template_prefix, email, context):
        """
        All allauth mail (password reset, signup/resend verification, email change)
        comes through here. Retry once on a transient SMTP rejection; otherwise
        raise EmailSendFailed (503) instead of letting SMTPException become a 500.
        """
        parent_send_mail = super().send_mail
        send_with_retry(
            lambda: parent_send_mail(template_prefix, email, context),
            template_prefix,
        )

    def render_mail(self, template_prefix, email, context, headers=None):
        """
        Render only `<prefix>_message.html`, like the rest of Elinor's email.
        The default implementation also looks for `<prefix>_message.txt`, and
        would fall back to the plain-text templates allauth ships (which link
        to allauth's own URLs rather than the frontend) and send multipart.
        The subject still comes from `<prefix>_subject.txt`.
        """
        html_template = f"{template_prefix}_message.html"
        try:
            get_template(html_template)
        except TemplateDoesNotExist:
            # An allauth email Elinor hasn't designed (none are expected with the
            # current settings): send allauth's plain-text default, not a 500.
            logger.warning("No %s; sending allauth's default email", html_template)
            return super().render_mail(template_prefix, email, context, headers)

        to = [email] if isinstance(email, str) else email
        subject = render_to_string(f"{template_prefix}_subject.txt", context)
        subject = self.format_email_subject(" ".join(subject.splitlines()).strip())
        context = {**base_email_context(), **context}
        request = context.get("request")
        body = render_to_string(html_template, context, request).strip()
        return html_email_message(
            subject, body, from_email=self.get_from_email(), to=to, headers=headers
        )

    def send_confirmation_mail(self, request, emailconfirmation, signup):
        """
        At signup the user, profile and EmailAddress rows are already saved by the
        time the verification email is sent, so failing the request would report
        "registration failed" for an account that exists. Log and carry on; the
        user can request a new verification email via resend-verification-email.
        """
        try:
            super().send_confirmation_mail(request, emailconfirmation, signup)
        except EmailSendFailed:
            if not signup:
                raise
            logger.error(
                "Signup verification email not sent for user %s; "
                "user must use resend-verification-email",
                emailconfirmation.email_address.user_id,
            )
