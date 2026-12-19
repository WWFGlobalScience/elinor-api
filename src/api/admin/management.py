from django.contrib import admin
from modeltranslation.admin import TranslationAdmin
from .base import BaseAdmin, CountryListFilter, country_flag, linkify
from ..models.management import *
from ..utils import lock_or_404


class ManagementAreaZoneInline(admin.StackedInline):
    model = ManagementAreaZone
    extra = 0


@admin.register(ManagementArea)
class ManagementAreaAdmin(BaseAdmin, TranslationAdmin):
    list_display = [
        "name",
        "version_date",
        "governance_type",
        country_flag,
    ] + BaseAdmin.list_display
    search_fields = ["name", "governance_type__name"]
    list_filter = ("governance_type", CountryListFilter)
    filter_horizontal = ["regions", "stakeholder_groups", "support_sources"]
    inlines = [ManagementAreaZoneInline]

    def save_model(self, request, obj, form, change):
        if change:
            # The admin view is already in a transaction
            lock_or_404(self.model, obj.pk)
        super().save_model(request, obj, form, change)


@admin.register(ManagementAreaZone)
class ManagementAreaZoneAdmin(BaseAdmin, TranslationAdmin):
    list_display = ["name", "access_level"] + BaseAdmin.list_display
    search_fields = ["name"]
    list_filter = ("access_level",)
