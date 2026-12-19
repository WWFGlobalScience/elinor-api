from django.core.exceptions import ObjectDoesNotExist
from rest_framework import permissions, serializers
from rest_framework.exceptions import PermissionDenied
from .models.assessment import Assessment, Collaborator
from .utils import get_m2m_fields


def get_assessment_or_none(obj):
    assessment = None
    if hasattr(obj, "assessment_lookup"):
        assessment = obj
        if obj.assessment_lookup != "":
            try:
                assessment = getattr(obj, obj.assessment_lookup)
            except ObjectDoesNotExist:
                return None
    return assessment


def get_collaborator(assessment, user):
    try:
        return Collaborator.objects.get(assessment=assessment, user=user)
    except Collaborator.DoesNotExist:
        raise PermissionDenied(f"User {user} is not part of assessment {assessment}.")


def check_test_status_change(user, assessment, new_status):
    """
    Test assessments are deleted automatically, so only admins may change the
    status to or from Test. Pass `assessment` read under a row lock: the status
    checked must be the one being changed.
    """
    if new_status is None or new_status == assessment.status:
        return
    if Assessment.TEST not in (new_status, assessment.status):
        return
    if user.is_superuser or assessment.collaborators.admins().filter(user=user).exists():
        return
    raise PermissionDenied(
        "Only assessment admins can change an assessment's status to or from Test."
    )


class DefaultPermission(permissions.BasePermission):
    def has_permission(self, request, view):
        return False


class ReadOnly(permissions.BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return request.method in permissions.SAFE_METHODS or user.is_superuser


class AuthenticatedAndReadOnly(permissions.BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return user.is_authenticated and (
            request.method in permissions.SAFE_METHODS or user.is_superuser
        )


class ReadOnlyOrAuthenticatedCreate(permissions.BasePermission):
    def has_permission(self, request, view):
        if request.method in permissions.SAFE_METHODS:
            return True

        user = request.user
        return user.is_authenticated and (request.method == "POST" or user.is_superuser)


class AssessmentReadOnlyOrAuthenticatedUserPermission(permissions.BasePermission):
    PUBLISHED_MODIFIABLE_FIELDS = [
        "data_policy",
        "strengths_explanation",
        "needs_explanation",
        "context",
    ]

    def user_assessment_permissions(self, request, serializer, obj, user):
        assessment = get_assessment_or_none(obj)
        if assessment:
            # If existing assessment is already checked out by another user, 403
            if assessment.checkout is not None and assessment.checkout != user:
                raise PermissionDenied(
                    f"Assessment {assessment} is checked out by {assessment.checkout}."
                )

            user_collaborator = get_collaborator(assessment, user)
            if user_collaborator.is_admin:
                if not assessment.is_finalized:
                    return True
                elif serializer:
                    # Assessment is finalized - admins can only modify specific fields, no DELETE
                    if not (
                        set(serializer.validated_data.keys()).issubset(
                            self.PUBLISHED_MODIFIABLE_FIELDS
                        )
                        and request.method != "DELETE"
                    ):
                        modifiable_fields = ", ".join(self.PUBLISHED_MODIFIABLE_FIELDS)
                        raise PermissionDenied(
                            f"Assessment {assessment} is finalized. Only these fields can be modified: {modifiable_fields}."
                        )
                    return True
                # No serializer - falls through to end (allows admin DELETE on finalized assessments)
            elif user_collaborator.is_collector:
                if assessment.is_finalized:
                    raise PermissionDenied(
                        f"Assessment {assessment} is finalized. Collectors cannot modify finalized assessments."
                    )
                if request.method == "DELETE":
                    raise PermissionDenied(
                        "Collectors do not have permission to delete assessment resources."
                    )
                return True
            else:
                raise PermissionDenied(
                    f"Observers can't modify assessment {assessment} or its resources."
                )

        if not user.is_authenticated:
            raise PermissionDenied("Authentication required to modify this resource.")
        return True

    def has_permission(self, request, view):
        user = request.user
        if request.method in permissions.SAFE_METHODS or user.is_superuser:
            return True

        if request.method == "POST" and view.basename != "assessment":
            model_class = view.get_queryset().model
            m2m_fields = get_m2m_fields(model_class)
            # Strip out m2m fields that are likely used in PrimaryKeyExpandedField
            # GET representations inappropriate for model instantiation
            non_m2m_data = {
                k: v for k, v in request.data.items() if k not in m2m_fields
            }
            serializer = view.get_serializer(data=non_m2m_data)
            serializer.is_valid(raise_exception=True)
            obj = model_class(**serializer.validated_data)
            # check perms for the assessment related to proposed new obj
            return self.user_assessment_permissions(request, serializer, obj, user)

        if not user.is_authenticated:
            raise PermissionDenied("Authentication required.")
        return True

    def has_object_permission(self, request, view, obj):
        user = request.user
        if request.method in permissions.SAFE_METHODS or user.is_superuser:
            return True

        serializer = None
        if request.method in ("PUT", "PATCH"):
            partial = request.method == "PATCH"
            serializer = view.get_serializer(obj, data=request.data, partial=partial)
            serializer.is_valid(raise_exception=True)
            # Only the current assessment's permissions are checked, so a record
            # can't be moved to another assessment (e.g. into a test one, to
            # have it deleted)
            lookup = getattr(obj, "assessment_lookup", "")
            if lookup in serializer.validated_data and serializer.validated_data[
                lookup
            ] != getattr(obj, lookup):
                raise PermissionDenied("A record can't be moved to another assessment.")
        return self.user_assessment_permissions(request, serializer, obj, user)


class CollaboratorReadOnlyOrAuthenticatedUserPermission(permissions.BasePermission):
    def has_permission(self, request, view):
        user = request.user
        if request.method in permissions.SAFE_METHODS or user.is_superuser:
            return True

        if request.method == "POST":
            assessment_id = request.data.get("assessment")
            try:
                assessment = Assessment.objects.get(pk=assessment_id)
            except Assessment.DoesNotExist:
                raise serializers.ValidationError(
                    {"assessment": "Missing assessment id"}
                )
            user_collaborator = get_collaborator(assessment, user)
            if not user_collaborator.is_admin:
                raise PermissionDenied(
                    f"Only admins can add collaborators to assessment {assessment}."
                )
            return True
        if not user.is_authenticated:
            raise PermissionDenied("Authentication required.")
        return True

    def has_object_permission(self, request, view, obj):
        user = request.user
        if request.method in permissions.SAFE_METHODS or user.is_superuser:
            return True

        user_collaborator = get_collaborator(obj.assessment, user)
        if not user_collaborator.is_admin:
            raise PermissionDenied(
                f"Only admins can modify or delete collaborators for assessment {obj.assessment}."
            )
        return True
