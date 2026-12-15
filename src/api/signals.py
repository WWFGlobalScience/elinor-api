from django import urls
from django.conf import settings
from django.core.files.storage import default_storage
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from .utils.email import (
    assessment_admin_emails,
    email_elinor_admins_flag,
    email_assessment_admins_flag,
    email_assessment_flagger,
    notify_collaborator_change,
    notify_assessment_admins_collaborator_change,
)
from .models import (
    Assessment,
    AssessmentFlag,
    Collaborator,
    Document,
    ManagementArea,
    Profile,
)


@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def create_or_update_user_profile(sender, instance, created, **kwargs):
    profile, created = Profile.objects.get_or_create(user=instance)
    profile.save()


def move_model_file(instance, filefield):
    file = getattr(instance, filefield)
    model = type(instance).__name__
    if not file:
        return
    oldpath = file.name
    newpath = f"{model}/{str(instance.pk)}/{oldpath.split('/')[-1]}"
    if newpath != oldpath and default_storage.exists(oldpath):
        default_storage.save(newpath, file)
        default_storage.delete(oldpath)
        file.name = newpath
        instance.save()


def delete_model_file(instance, filefield):
    file = getattr(instance, filefield)
    if not file:
        return
    path = file.name
    if default_storage.exists(path):
        default_storage.delete(path)


@receiver(post_save, sender=Assessment)
def move_ap_files(sender, instance, created, **kwargs):
    move_model_file(instance, "management_plan_file")


@receiver(post_save, sender=Document)
def move_doc_files(sender, instance, created, **kwargs):
    move_model_file(instance, "file")


@receiver(post_save, sender=ManagementArea)
def move_ma_files(sender, instance, created, **kwargs):
    move_model_file(instance, "import_file")
    move_model_file(instance, "map_image")


@receiver(post_delete, sender=Assessment)
def delete_ap_files(sender, instance, **kwargs):
    delete_model_file(instance, "management_plan_file")


@receiver(post_delete, sender=Document)
def delete_doc_files(sender, instance, **kwargs):
    delete_model_file(instance, "file")


@receiver(post_delete, sender=ManagementArea)
def delete_ma_files(sender, instance, **kwargs):
    delete_model_file(instance, "import_file")
    delete_model_file(instance, "map_image")


@receiver(post_save, sender=AssessmentFlag)
def notify_assessment_flagged(sender, instance, created, **kwargs):
    if created:
        reverse_str = f"admin:api_assessment_change"
        url = urls.reverse(reverse_str, args=[instance.assessment.pk])
        admin_link = f"{settings.API_DOMAIN}{url}"
        admin_emails = assessment_admin_emails(instance.assessment)

        email_elinor_admins_flag(instance, admin_link)
        email_assessment_admins_flag(instance, admin_emails)
        email_assessment_flagger(instance)


@receiver(pre_save, sender=Collaborator)
def store_old_collaborator_role(sender, instance, **kwargs):
    """Store the old role before save so we can detect changes in post_save."""
    if instance.pk:
        try:
            old_instance = Collaborator.objects.get(pk=instance.pk)
            instance._old_role = old_instance.role
        except Collaborator.DoesNotExist:
            instance._old_role = None
    else:
        instance._old_role = None


def collaborator_label(user):
    """Name and email for admin notifications; a deleted account's email is a catchall."""
    if Profile.user_is_anonymized(user):
        return user.get_full_name()
    return f"{user.get_full_name()} ({user.email})"


@receiver(post_save, sender=Collaborator)
def notify_collaborator_saved(sender, instance, created, **kwargs):
    assessment = instance.assessment
    user = instance.user
    user_label = collaborator_label(user)
    role_name = instance.get_role_display()

    if created:
        subject = f"Added as collaborator to {assessment.name}"
        message = f"You have been added as a collaborator ({role_name}) to the assessment {assessment.name}."
        admin_message = f"A collaborator has been added to your assessment.\n\nThe user {user_label} has been added with the role {role_name}."
    else:
        # Only notify if the role actually changed
        old_role = getattr(instance, '_old_role', None)
        if old_role is None or old_role == instance.role:
            return  # No change to role, skip notification

        subject = f"Collaborator role updated for {assessment.name}"
        message = f"Your collaborator role for the assessment {assessment.name} has been updated to {role_name}."
        admin_message = f"A collaborator role has been updated for your assessment.\n\nThe role of user {user_label} has been updated to {role_name}."

    notify_collaborator_change(
        subject=subject,
        message=message,
        assessment=assessment,
        user=user,
    )

    notify_assessment_admins_collaborator_change(
        subject=subject,
        message=admin_message,
        assessment=assessment,
        user=user,
    )


@receiver(post_delete, sender=Collaborator)
def notify_collaborator_deleted(sender, instance, **kwargs):
    assessment = instance.assessment
    user = instance.user
    user_label = collaborator_label(user)

    subject = f"Removed as collaborator from {assessment.name}"
    message = f"You have been removed as a collaborator from the assessment {assessment.name}."
    admin_message = f"A collaborator has been removed from your assessment.\n\nThe user {user_label} has been removed."

    notify_collaborator_change(
        subject=subject,
        message=message,
        assessment=assessment,
        user=user,
        link=False,
    )

    notify_assessment_admins_collaborator_change(
        subject=subject,
        message=admin_message,
        assessment=assessment,
        user=user,
        link=False,
    )
