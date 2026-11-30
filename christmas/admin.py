from __future__ import annotations

from asgiref.sync import async_to_sync
from django import forms
from django.contrib import admin, messages

from .models import (
    CATCH_TASK_TYPES,
    Assignment,
    AssignmentSpecies,
    BoostedBall,
    ChristmasAction,
    Event,
    Reward,
    RewardGrant,
    RewardTier,
    Task,
    TaskType,
)
from .services import finalize_event
from .starter import seed_starter_tasks

_CASCADE_DELETE_FLAG = "_christmas_allow_cascade_delete"


class CascadeDeleteAdmin(admin.ModelAdmin):
    """Allow related read-only rows to be removed when their parent is deleted."""

    def get_deleted_objects(self, objs, request):
        setattr(request, _CASCADE_DELETE_FLAG, True)
        try:
            return super().get_deleted_objects(objs, request)
        finally:
            delattr(request, _CASCADE_DELETE_FLAG)


class TaskAdminForm(forms.ModelForm):
    class Meta:
        model = Task
        fields = "__all__"

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("is_finale"):
            if cleaned.get("task_type") != TaskType.CATCH_ANY:
                self.add_error("task_type", "The finale must be a catch task.")
            if cleaned.get("goal_mode") != "at_most" or cleaned.get("target") != 0:
                self.add_error("target", "The finale must allow at most 0 catches.")
        if cleaned.get("task_type") == TaskType.CATCH_RARE and cleaned.get("max_rarity") is None:
            self.add_error("max_rarity", "Set the maximum rarity for a rare-catch task.")
        if cleaned.get("guilds") and cleaned.get("task_type") not in CATCH_TASK_TYPES:
            self.add_error("guilds", "Server filters are only supported by catch tasks.")
        return cleaned


class TaskInline(admin.StackedInline):
    model = Task
    form = TaskAdminForm
    extra = 0
    show_change_link = True
    fields = (
        "name",
        "description",
        "emoji",
        "enabled",
        "weight",
        "is_finale",
        "task_type",
        "goal_mode",
        "target",
        "max_rarity",
        "balls",
        "command_name",
    )
    filter_horizontal = ("balls",)


class BoostedBallInline(admin.TabularInline):
    model = BoostedBall
    extra = 0
    fields = ("ball", "multiplier")


class RewardTierInline(admin.TabularInline):
    model = RewardTier
    extra = 0
    fields = ("threshold", "label", "rewards")


@admin.register(Event)
class EventAdmin(CascadeDeleteAdmin):
    list_display = ("name", "status", "enabled", "starts_at", "test_mode", "manual_day_offset")
    list_filter = ("enabled", "test_mode")
    search_fields = ("name", "description")
    readonly_fields = ("status", "finalized_at", "created_at")
    inlines = (TaskInline, BoostedBallInline, RewardTierInline)
    actions = ("seed_starter", "finalize_now")
    fieldsets = (
        (
            "Event",
            {"fields": ("name", "description", "emoji", "accent_color", "enabled", "starts_at", "timezone_name")},
        ),
        (
            "Schedule",
            {
                "description": (
                    "Normal events use calendar days starting on the local date of starts_at. "
                    "Test mode uses day_length_seconds instead. Only one event may be enabled at a time."
                ),
                "fields": ("test_mode", "day_length_seconds", "manual_day_offset", "status"),
            },
        ),
        ("Audit", {"classes": ("collapse",), "fields": ("finalized_at", "created_at")}),
    )

    @admin.display(description="Status")
    def status(self, obj: Event) -> str:
        return obj.status

    @admin.action(description="Seed the 5 starter tasks, finale and reward tiers")
    def seed_starter(self, request, queryset):
        created = 0
        for event in queryset:
            tasks, tiers = seed_starter_tasks(event)
            created += tasks + tiers
        self.message_user(request, f"Created {created} missing row(s).", messages.SUCCESS)

    @admin.action(description="Finalize now and grant rewards")
    def finalize_now(self, request, queryset):
        for event in queryset:
            async_to_sync(finalize_event)(event)
        self.message_user(request, "Finalized the selected event(s).", messages.SUCCESS)


@admin.register(Task)
class TaskAdmin(admin.ModelAdmin):
    form = TaskAdminForm
    list_display = ("name", "event", "task_type", "goal_mode", "target", "is_finale", "enabled", "weight")
    list_filter = ("event", "task_type", "goal_mode", "is_finale", "enabled")
    search_fields = ("name", "description", "event__name")
    filter_horizontal = ("balls", "specials", "guilds")


@admin.register(Reward)
class RewardAdmin(CascadeDeleteAdmin):
    list_display = ("name", "reward_type", "summary", "money", "ball")
    list_filter = ("reward_type",)
    search_fields = ("name", "description", "text")
    readonly_fields = ("summary",)

    @admin.display(description="Summary")
    def summary(self, obj: Reward) -> str:
        return obj.summary


@admin.register(RewardTier)
class RewardTierAdmin(CascadeDeleteAdmin):
    list_display = ("threshold", "label", "event", "summary")
    list_filter = ("event", "threshold")
    filter_horizontal = ("rewards",)
    readonly_fields = ("summary",)

    @admin.display(description="Summary")
    def summary(self, obj: RewardTier) -> str:
        return obj.summary


@admin.register(BoostedBall)
class BoostedBallAdmin(admin.ModelAdmin):
    list_display = ("ball", "multiplier", "event")
    list_filter = ("event",)
    search_fields = ("ball__country",)


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return bool(getattr(request, _CASCADE_DELETE_FLAG, False))


@admin.register(Assignment)
class AssignmentAdmin(ReadOnlyAdmin):
    list_display = ("day", "player", "task_name", "goal_mode", "progress", "target", "completed_at", "failed_at")
    list_filter = ("event", "day", "goal_mode", "is_finale")
    search_fields = ("player__discord_id", "task_name")
    readonly_fields = tuple(field.name for field in Assignment._meta.fields) + ("criteria",)


@admin.register(ChristmasAction)
class ChristmasActionAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "event", "action_type", "player", "day", "violation")
    list_filter = ("event", "action_type", "violation")
    search_fields = ("dedupe_key", "player__discord_id")
    date_hierarchy = "created_at"
    readonly_fields = tuple(field.name for field in ChristmasAction._meta.fields)


@admin.register(AssignmentSpecies)
class AssignmentSpeciesAdmin(ReadOnlyAdmin):
    list_display = ("assignment", "ball")
    list_filter = ("assignment__event",)


@admin.register(RewardGrant)
class RewardGrantAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "event", "player", "tier", "reward")
    list_filter = ("event", "tier")
    search_fields = ("player__discord_id", "reward__name")
    readonly_fields = tuple(field.name for field in RewardGrant._meta.fields)
