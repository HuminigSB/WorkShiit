from django.contrib import admin

from .models import Absence, Company, DailyWorkload, Job, TimeEntry


class JobInline(admin.TabularInline):
    model = Job
    extra = 0
    fields = ("user", "role", "status", "role_title", "start_date", "end_date")
    readonly_fields = ("start_date",)
    autocomplete_fields = ("user",)
    show_change_link = True


@admin.register(Company)
class CompanyAdmin(admin.ModelAdmin):
    list_display = (
        "name", "cnpj", "audit_email", "require_location", "require_photo", "invite_code", "created_by", "created_at",
    )
    list_filter = ("require_location", "require_photo", "allow_manual_time", "allow_employee_delete")
    search_fields = ("name", "cnpj", "invite_code")
    readonly_fields = ("invite_code", "created_at")
    autocomplete_fields = ("created_by",)
    inlines = [JobInline]


@admin.register(Job)
class JobAdmin(admin.ModelAdmin):
    list_display = ("user", "company", "role", "status", "role_title", "weekly_hours", "start_date", "end_date")
    list_filter = ("status", "role", "company")
    search_fields = ("user__username", "user__email", "user__first_name", "company__name")
    autocomplete_fields = ("user", "company")
    readonly_fields = ("start_date",)
    fieldsets = (
        (None, {"fields": ("user", "company", "role", "status", "role_title", "hourly_rate")}),
        ("Carga horária (minutos por dia)", {"fields": Job.WEEKDAY_FIELDS}),
        ("Período", {"fields": ("start_date", "end_date")}),
    )

    @admin.display(description="horas/semana")
    def weekly_hours(self, obj):
        return f"{obj.weekly_minutes / 60:g}h"


@admin.register(TimeEntry)
class TimeEntryAdmin(admin.ModelAdmin):
    """Punches are immutable: read-only in the admin."""

    list_display = (
        "timestamp", "recorded_at", "is_manual_time", "is_cancelled", "entry_type", "job",
        "latitude", "longitude", "has_photo", "short_hash",
    )
    list_filter = ("entry_type", "is_manual_time", "is_cancelled", "job__company")
    search_fields = ("job__user__username", "job__company__name", "audit_hash")
    date_hierarchy = "timestamp"
    list_select_related = ("job__user", "job__company")
    readonly_fields = [f.name for f in TimeEntry._meta.fields] + ["hash_valid"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(boolean=True, description="foto")
    def has_photo(self, obj):
        return bool(obj.photo)

    @admin.display(description="hash")
    def short_hash(self, obj):
        return f"{obj.audit_hash[:12]}…" if obj.audit_hash else "-"

    @admin.display(boolean=True, description="hash confere")
    def hash_valid(self, obj):
        return obj.verify_audit_hash()


@admin.register(Absence)
class AbsenceAdmin(admin.ModelAdmin):
    list_display = ("job", "absence_type", "start_date", "end_date", "is_full_day", "start_time", "end_time", "deduct_from_bank")
    list_filter = ("absence_type", "is_full_day", "deduct_from_bank", "job__company")
    search_fields = ("job__user__username", "job__company__name", "notes")
    date_hierarchy = "start_date"
    list_select_related = ("job__user", "job__company")
    autocomplete_fields = ("job",)
    readonly_fields = ("created_by", "created_at")


@admin.register(DailyWorkload)
class DailyWorkloadAdmin(admin.ModelAdmin):
    list_display = ("date", "job", "expected_minutes", "captured_at")
    list_filter = ("job__company",)
    date_hierarchy = "date"
    search_fields = ("job__user__username", "job__company__name")
    autocomplete_fields = ("job",)
    readonly_fields = ("captured_at",)
