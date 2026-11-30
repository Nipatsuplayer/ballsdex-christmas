from __future__ import annotations

from datetime import datetime, time, timedelta, tzinfo
from datetime import timezone as dt_timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.utils import timezone

from bd_models.models import Ball, Player, Special

from . import config

HEX_COLOR_RE = RegexValidator(r"^#[0-9a-fA-F]{6}$", message="Use a colour like #C62828.")


class Event(models.Model):
    """One Christmas advent calendar event."""

    name = models.CharField(max_length=128, default="Christmas advent")
    description = models.TextField(blank=True, default="", help_text="Shown at the top of the /christmas panel.")
    emoji = models.CharField(max_length=32, default="\N{CHRISTMAS TREE}")
    accent_color = models.CharField(
        max_length=7,
        default="#C62828",
        validators=(HEX_COLOR_RE,),
        help_text="Accent colour used by the panel, in #RRGGBB format.",
    )

    enabled = models.BooleanField(default=False, help_text="Master switch. Tick this to start the event.")
    starts_at = models.DateTimeField(
        default=timezone.now, help_text="UTC start. Calendar events count days from this date in the timezone below."
    )
    timezone_name = models.CharField(
        max_length=64, default=config.SCHEDULE_TIMEZONE, help_text="IANA timezone used for calendar day boundaries."
    )
    day_length_seconds = models.PositiveIntegerField(
        default=config.DEFAULT_DAY_LENGTH_SECONDS,
        validators=(MinValueValidator(config.MIN_DAY_LENGTH_SECONDS), MaxValueValidator(config.MAX_DAY_LENGTH_SECONDS)),
        help_text="Length of one day in test mode. Ignored in normal calendar mode.",
    )
    test_mode = models.BooleanField(
        default=False, help_text="Use short days instead of real December dates. Intended for the test bot."
    )
    manual_day_offset = models.IntegerField(
        default=0,
        validators=(MinValueValidator(-config.TOTAL_DAYS), MaxValueValidator(config.TOTAL_DAYS)),
        help_text="Staff commands change this to skip or replay days. Normally leave it at 0.",
    )
    finalized_at = models.DateTimeField(null=True, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True, editable=False)

    assignments: models.QuerySet[Assignment]
    boosted_balls: models.QuerySet[BoostedBall]
    tiers: models.QuerySet[RewardTier]

    class Meta:
        ordering = ("-created_at", "-pk")
        verbose_name = "Christmas event"
        verbose_name_plural = "Christmas events"

    def __str__(self) -> str:
        return self.name

    def clean(self) -> None:
        if not config.MIN_DAY_LENGTH_SECONDS <= self.day_length_seconds <= config.MAX_DAY_LENGTH_SECONDS:
            raise ValidationError(
                {
                    "day_length_seconds": (
                        f"Day length must be between {config.MIN_DAY_LENGTH_SECONDS} and "
                        f"{config.MAX_DAY_LENGTH_SECONDS} seconds."
                    )
                }
            )
        if not -config.TOTAL_DAYS <= self.manual_day_offset <= config.TOTAL_DAYS:
            raise ValidationError({"manual_day_offset": "The day offset must be between -24 and 24."})
        if self.timezone_name:
            try:
                ZoneInfo(self.timezone_name)
            except (ZoneInfoNotFoundError, ValueError) as error:
                raise ValidationError(
                    {"timezone_name": "Use a valid IANA timezone, for example Europe/Helsinki."}
                ) from error

        if not self.enabled:
            return
        for other in Event.objects.filter(enabled=True).exclude(pk=self.pk):
            raise ValidationError({"enabled": f"The event {other.name!r} is already enabled. Disable it first."})

    @property
    def zone(self) -> tzinfo:
        try:
            return ZoneInfo(self.timezone_name)
        except (ZoneInfoNotFoundError, ValueError):
            return dt_timezone.utc

    @property
    def effective_day_length(self) -> int:
        return max(config.MIN_DAY_LENGTH_SECONDS, min(config.MAX_DAY_LENGTH_SECONDS, self.day_length_seconds))

    def natural_day(self, now: datetime | None = None) -> int | None:
        """The calendar/test day before the staff offset is applied."""
        now = now or timezone.now()
        if self.test_mode:
            elapsed = (now - self.starts_at).total_seconds()
            if elapsed < 0:
                return None
            return int(elapsed // self.effective_day_length) + 1

        start_date = self.starts_at.astimezone(self.zone).date()
        current_date = now.astimezone(self.zone).date()
        day = (current_date - start_date).days + 1
        if day < 1:
            return None
        return day

    def day_number(self, now: datetime | None = None) -> int | None:
        natural = self.natural_day(now)
        if natural is None:
            return None
        day = natural + self.manual_day_offset
        if 1 <= day <= config.TOTAL_DAYS:
            return day
        return None

    def day_bounds(self, day: int) -> tuple[datetime, datetime]:
        """UTC boundaries of a day number, including the staff offset."""
        actual_day = day - self.manual_day_offset
        if self.test_mode:
            start = self.starts_at + timedelta(seconds=(actual_day - 1) * self.effective_day_length)
            return start, start + timedelta(seconds=self.effective_day_length)

        local_date = self.starts_at.astimezone(self.zone).date() + timedelta(days=actual_day - 1)
        start = datetime.combine(local_date, time.min, tzinfo=self.zone).astimezone(dt_timezone.utc)
        return start, start + timedelta(days=1)

    @property
    def end_at(self) -> datetime:
        return self.day_bounds(config.TOTAL_DAYS)[1]

    def is_active(self, now: datetime | None = None) -> bool:
        if not self.enabled or self.finalized_at is not None:
            return False
        return self.day_number(now) is not None

    def next_boundary(self, now: datetime | None = None) -> datetime | None:
        if not self.enabled or self.finalized_at is not None:
            return None
        now = now or timezone.now()
        day = self.day_number(now)
        candidates: list[datetime] = []
        if day is not None:
            candidates.append(self.day_bounds(day)[1])
        if self.starts_at > now:
            candidates.append(self.starts_at)
        candidates.append(self.end_at)
        future = [value for value in candidates if value > now]
        return min(future) if future else None

    @property
    def status(self) -> str:
        now = timezone.now()
        if self.finalized_at is not None:
            return f"Finalized {self.finalized_at:%Y-%m-%d %H:%M} UTC"
        if not self.enabled:
            return "Disabled"
        day = self.day_number(now)
        if day is None:
            return f"Waiting to start (ends {self.end_at:%Y-%m-%d %H:%M} UTC)"
        mode = "test day" if self.test_mode else "day"
        return f"ACTIVE ({mode} {day}/{config.TOTAL_DAYS}, ends {self.end_at:%Y-%m-%d %H:%M} UTC)"


class GoalMode(models.TextChoices):
    AT_LEAST = "at_least", "At least (finish early)"
    AT_MOST = "at_most", "At most (pass at day end)"


class TaskType(models.TextChoices):
    CATCH_ANY = "catch_any", "Catch collectibles"
    CATCH_BALLS = "catch_balls", "Catch specific collectibles"
    CATCH_SPECIALS = "catch_specials", "Catch specials"
    CATCH_RARE = "catch_rare", "Catch rare collectibles"
    UNIQUE_SPECIES = "unique_species", "Catch unique species"
    TRADES = "trades", "Complete trades"
    DONATIONS = "donations", "Give collectibles"
    DROP = "drop", "Drop a collectible"
    ADD_FRIEND = "add_friend", "Add a new friend"
    COMMAND_USED = "command_used", "Use a command"


CATCH_TASK_TYPES = (
    TaskType.CATCH_ANY,
    TaskType.CATCH_BALLS,
    TaskType.CATCH_SPECIALS,
    TaskType.CATCH_RARE,
    TaskType.UNIQUE_SPECIES,
)


class Task(models.Model):
    """One entry in the event's task pool."""

    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="tasks")
    name = models.CharField(max_length=128)
    description = models.TextField(blank=True, default="")
    emoji = models.CharField(max_length=32, default="\N{WRAPPED PRESENT}")
    enabled = models.BooleanField(default=True)
    weight = models.PositiveSmallIntegerField(
        default=100, help_text="Relative chance of being picked. Higher values are more likely."
    )
    is_finale = models.BooleanField(
        default=False, help_text="The fixed day-24 task given to every player. Only one per event."
    )

    task_type = models.CharField(max_length=32, choices=TaskType.choices, default=TaskType.CATCH_ANY)
    goal_mode = models.CharField(max_length=16, choices=GoalMode.choices, default=GoalMode.AT_LEAST)
    target = models.PositiveBigIntegerField(default=1, help_text="Amount required, or maximum allowed for 'At most'.")
    max_rarity = models.FloatField(
        null=True, blank=True, help_text="Only count collectibles with a rarity weight at most this value."
    )
    balls = models.ManyToManyField(
        Ball, blank=True, related_name="+", help_text="Specific collectibles for catch/drop tasks."
    )
    specials = models.ManyToManyField(
        Special, blank=True, related_name="+", help_text="Specific specials for catch tasks."
    )
    guilds = models.ManyToManyField(
        "bd_models.GuildConfig", blank=True, related_name="+", help_text="Optional catch-server filter."
    )
    command_name = models.CharField(
        max_length=128, blank=True, default="", help_text="Command name for 'Use a command' tasks, e.g. balance."
    )

    event_id: int

    class Meta:
        ordering = ("pk",)
        verbose_name = "task"
        verbose_name_plural = "tasks"
        constraints = (
            models.UniqueConstraint(
                fields=("event", "is_finale"), condition=models.Q(is_finale=True), name="christmas_single_finale"
            ),
        )

    def __str__(self) -> str:
        return self.name

    @property
    def goal_label(self) -> str:
        if self.goal_mode == GoalMode.AT_MOST:
            return f"at most {self.target}"
        return f"at least {self.target}"

    def clean(self) -> None:
        if self.is_finale:
            if self.task_type != TaskType.CATCH_ANY:
                raise ValidationError({"task_type": "The finale must be a catch task."})
            if self.goal_mode != GoalMode.AT_MOST or self.target != 0:
                raise ValidationError({"target": "The finale must allow at most 0 catches."})
        elif self.target < 1:
            raise ValidationError({"target": "The target must be at least 1."})

        if self.task_type == TaskType.COMMAND_USED and not self.command_name.strip():
            raise ValidationError({"command_name": "Enter the command name to count."})
        if self.task_type == TaskType.CATCH_RARE and self.max_rarity is None:
            raise ValidationError({"max_rarity": "Set the maximum rarity for a rare-catch task."})
        if self.max_rarity is not None and self.max_rarity <= 0:
            raise ValidationError({"max_rarity": "The maximum rarity must be greater than zero."})
        if self.pk and self.task_type == TaskType.CATCH_BALLS and not self.balls.exists():
            raise ValidationError({"balls": "Select at least one collectible."})
        if self.pk and self.task_type == TaskType.CATCH_SPECIALS and not self.specials.exists():
            raise ValidationError({"specials": "Select at least one special."})
        if self.pk and self.guilds.exists() and self.task_type not in CATCH_TASK_TYPES:
            raise ValidationError({"guilds": "Server filters are only supported by catch tasks."})


class Assignment(models.Model):
    """The task one player received for one day."""

    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="assignments")
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="+")
    day = models.PositiveSmallIntegerField(validators=(MinValueValidator(1), MaxValueValidator(config.TOTAL_DAYS)))
    task = models.ForeignKey(Task, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    task_name = models.CharField(max_length=128, default="")
    task_description = models.TextField(blank=True, default="")
    task_emoji = models.CharField(max_length=32, default="\N{WRAPPED PRESENT}")
    task_type = models.CharField(max_length=32, choices=TaskType.choices, default=TaskType.CATCH_ANY)
    goal_mode = models.CharField(max_length=16, choices=GoalMode.choices, default=GoalMode.AT_LEAST)
    target = models.PositiveBigIntegerField(default=1)
    is_finale = models.BooleanField(default=False)
    criteria = models.JSONField(blank=True, default=dict)
    progress = models.PositiveBigIntegerField(default=0)
    completed_at = models.DateTimeField(null=True, blank=True)
    failed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, editable=False)

    player_id: int
    task_id: int | None

    class Meta:
        ordering = ("day", "pk")
        verbose_name = "assignment"
        verbose_name_plural = "assignments"
        constraints = (models.UniqueConstraint(fields=("event", "player", "day"), name="christmas_assignment_unique"),)
        indexes = (models.Index(fields=("event", "day")), models.Index(fields=("event", "player")))

    def __str__(self) -> str:
        return f"day {self.day}: player #{self.player_id} ({self.task_name})"

    @property
    def status(self) -> str:
        if self.task_id is None:
            return "Waiting for more tasks"
        if self.completed_at is not None:
            return "Complete"
        if self.failed_at is not None:
            return "Failed"
        if self.goal_mode == GoalMode.AT_MOST:
            return "Safe so far \N{MIDDLE DOT} completes at day end"
        return "In progress"

    @property
    def is_open(self) -> bool:
        return self.task_id is not None and self.completed_at is None and self.failed_at is None


class AssignmentSpecies(models.Model):
    """A distinct species already counted by an assignment."""

    assignment = models.ForeignKey(Assignment, on_delete=models.CASCADE, related_name="species")
    ball = models.ForeignKey(Ball, on_delete=models.CASCADE, related_name="+")

    assignment_id: int
    ball_id: int

    class Meta:
        verbose_name = "assignment species"
        verbose_name_plural = "assignment species"
        constraints = (models.UniqueConstraint(fields=("assignment", "ball"), name="christmas_species_unique"),)

    def __str__(self) -> str:
        return f"assignment #{self.assignment_id}: ball #{self.ball_id}"


class ActionType(models.TextChoices):
    CATCH = "catch", "Catch"
    TRADE = "trade", "Trade"
    DONATION = "donation", "Donation"
    DROP = "drop", "Drop"
    FRIEND = "friend", "Friend"
    COMMAND = "command", "Command"


class ChristmasAction(models.Model):
    """Append-only log of everything that could count toward a task."""

    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="actions")
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="+")
    assignment = models.ForeignKey(Assignment, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    day = models.PositiveSmallIntegerField(null=True, blank=True)

    action_type = models.CharField(max_length=16, choices=ActionType.choices)
    ball = models.ForeignKey(Ball, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    special = models.ForeignKey(Special, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    guild_id = models.BigIntegerField(null=True, blank=True)
    trade_id = models.BigIntegerField(null=True, blank=True)
    ball_instance_id = models.BigIntegerField(null=True, blank=True)
    command_name = models.CharField(max_length=128, blank=True, default="")
    quantity = models.PositiveIntegerField(default=1)
    dropped = models.BooleanField(default=False)
    violation = models.BooleanField(default=False)

    dedupe_key = models.CharField(max_length=160)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    player_id: int

    class Meta:
        ordering = ("created_at", "pk")
        verbose_name = "Christmas action"
        verbose_name_plural = "Christmas actions"
        constraints = (models.UniqueConstraint(fields=("event", "dedupe_key"), name="christmas_action_unique"),)
        indexes = (
            models.Index(fields=("event", "action_type", "created_at")),
            models.Index(fields=("event", "player")),
        )

    def __str__(self) -> str:
        return f"{self.action_type} by player #{self.player_id}"  # type: ignore[attr-defined]


class RewardType(models.TextChoices):
    MONEY = "money", "Money"
    GRANT_COLLECTIBLE = "grant_collectible", "Grant specific collectible(s)"
    GRANT_RANDOM_BALL = "grant_random_ball", "Grant random collectible"
    CUSTOM_TEXT = "custom_text", "Custom text"


class Reward(models.Model):
    """One prize inside a milestone tier."""

    name = models.CharField(max_length=128)
    description = models.TextField(blank=True, default="")
    emoji = models.CharField(max_length=32, default="\N{WRAPPED PRESENT}")
    reward_type = models.CharField(max_length=32, choices=RewardType.choices, default=RewardType.MONEY)

    money = models.PositiveBigIntegerField(default=0, help_text="Amount granted by a money reward.")
    ball = models.ForeignKey(
        Ball,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="Collectible granted by a specific grant.",
    )
    special = models.ForeignKey(Special, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    quantity = models.PositiveIntegerField(default=1, help_text="How many collectibles to grant.")
    attack_bonus = models.IntegerField(default=0, validators=(MaxValueValidator(config.MAX_REWARD_BONUS),))
    health_bonus = models.IntegerField(default=0, validators=(MaxValueValidator(config.MAX_REWARD_BONUS),))
    text = models.TextField(blank=True, default="", help_text="Text shown for a custom reward.")

    ball_id: int | None
    special_id: int | None

    class Meta:
        ordering = ("name", "pk")
        verbose_name = "reward"
        verbose_name_plural = "rewards"

    def __str__(self) -> str:
        return self.name

    @property
    def summary(self) -> str:
        if self.reward_type == RewardType.MONEY:
            return f"{self.money:,} money"
        if self.reward_type == RewardType.GRANT_COLLECTIBLE:
            ball = self.ball.country if self.ball else "collectible"
            return f"{self.quantity}x {ball}"
        if self.reward_type == RewardType.GRANT_RANDOM_BALL:
            return f"{self.quantity}x random collectible"
        return self.text or "custom reward"

    def clean(self) -> None:
        if self.reward_type == RewardType.MONEY and self.money < 1:
            raise ValidationError({"money": "Money rewards must grant at least 1."})
        if self.reward_type == RewardType.GRANT_COLLECTIBLE and self.ball_id is None:
            raise ValidationError({"ball": "Select the collectible to grant."})
        if self.reward_type in (RewardType.GRANT_COLLECTIBLE, RewardType.GRANT_RANDOM_BALL) and self.quantity < 1:
            raise ValidationError({"quantity": "Grant at least one collectible."})
        if self.reward_type == RewardType.CUSTOM_TEXT and not self.text.strip():
            raise ValidationError({"text": "Write the custom reward text."})


class RewardTier(models.Model):
    """A milestone unlocked by a number of completed tasks."""

    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="tiers")
    threshold = models.PositiveSmallIntegerField(
        validators=(MinValueValidator(1), MaxValueValidator(config.TOTAL_DAYS))
    )
    label = models.CharField(max_length=128, blank=True, default="")
    rewards = models.ManyToManyField(Reward, blank=True, related_name="tiers")

    event_id: int

    class Meta:
        ordering = ("threshold", "pk")
        verbose_name = "reward tier"
        verbose_name_plural = "reward tiers"
        constraints = (models.UniqueConstraint(fields=("event", "threshold"), name="christmas_tier_unique"),)

    def __str__(self) -> str:
        return f"{self.threshold} tasks"

    @property
    def summary(self) -> str:
        rewards = [reward.summary for reward in self.rewards.all()]
        return ", ".join(rewards) or "no rewards configured"


class RewardGrant(models.Model):
    """Idempotency record for a tier reward granted to a player."""

    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="grants")
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="+")
    tier = models.ForeignKey(RewardTier, on_delete=models.CASCADE, related_name="+")
    reward = models.ForeignKey(Reward, on_delete=models.CASCADE, related_name="+")
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    event_id: int
    player_id: int
    tier_id: int
    reward_id: int

    class Meta:
        ordering = ("-created_at",)
        verbose_name = "reward grant"
        verbose_name_plural = "reward grants"
        constraints = (
            models.UniqueConstraint(fields=("event", "player", "tier", "reward"), name="christmas_grant_unique"),
        )

    def __str__(self) -> str:
        return f"tier #{self.tier_id} reward #{self.reward_id} -> player #{self.player_id}"


class BoostedBall(models.Model):
    """A collectible with a higher spawn weight while the event is active."""

    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="boosted_balls")
    ball = models.ForeignKey(Ball, on_delete=models.CASCADE, related_name="+")
    multiplier = models.FloatField(
        default=3.0,
        validators=(MinValueValidator(1.0), MaxValueValidator(config.MAX_BOOST)),
        help_text="Spawn weight multiplier. 3 means three times as likely relative to other balls.",
    )

    event_id: int
    ball_id: int

    class Meta:
        ordering = ("ball__country", "pk")
        verbose_name = "boosted collectible"
        verbose_name_plural = "boosted collectibles"
        constraints = (models.UniqueConstraint(fields=("event", "ball"), name="christmas_boost_unique"),)

    def __str__(self) -> str:
        return f"{self.ball_id} x{self.multiplier:g}"

    @property
    def summary(self) -> str:
        return f"{self.ball.country if self.ball_id else self.ball_id} x{self.multiplier:g}"


__all__ = [
    "ActionType",
    "Assignment",
    "AssignmentSpecies",
    "BoostedBall",
    "CATCH_TASK_TYPES",
    "ChristmasAction",
    "Event",
    "GoalMode",
    "Reward",
    "RewardGrant",
    "RewardTier",
    "RewardType",
    "Task",
    "TaskType",
]
