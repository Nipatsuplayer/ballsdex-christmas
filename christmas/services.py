from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from asgiref.sync import sync_to_async
from django.db import IntegrityError, transaction
from django.db.models import Count, F
from django.utils import timezone

from bd_models.models import Ball, BallInstance, Player

from . import config
from .formatting import parse_colour
from .models import (
    CATCH_TASK_TYPES,
    ActionType,
    Assignment,
    AssignmentSpecies,
    BoostedBall,
    ChristmasAction,
    Event,
    GoalMode,
    Reward,
    RewardGrant,
    RewardTier,
    RewardType,
    Task,
    TaskType,
)
from .starter import seed_starter_tasks

if TYPE_CHECKING:
    from ballsdex.core.bot import BallsDexBot

log = logging.getLogger(config.LOGGER_NAME)

_finalize_locks: dict[int, asyncio.Lock] = {}
_dm_tasks: set[asyncio.Task[None]] = set()


@dataclass(frozen=True)
class Criteria:
    name: str
    description: str
    emoji: str
    task_type: str
    goal_mode: str
    target: int
    is_finale: bool = False
    ball_ids: frozenset[int] = field(default_factory=frozenset)
    special_ids: frozenset[int] = field(default_factory=frozenset)
    guild_ids: frozenset[int] = field(default_factory=frozenset)
    rarity_ball_ids: frozenset[int] = field(default_factory=frozenset)
    max_rarity: float | None = None
    command_name: str = ""
    allow_dropped: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Criteria:
        return cls(
            name=str(data.get("name", "Daily task")),
            description=str(data.get("description", "")),
            emoji=str(data.get("emoji", "\N{WRAPPED PRESENT}")),
            task_type=str(data.get("task_type", TaskType.CATCH_ANY)),
            goal_mode=str(data.get("goal_mode", GoalMode.AT_LEAST)),
            target=int(data.get("target", 1)),
            is_finale=bool(data.get("is_finale", False)),
            ball_ids=frozenset(int(value) for value in data.get("ball_ids", ())),
            special_ids=frozenset(int(value) for value in data.get("special_ids", ())),
            guild_ids=frozenset(int(value) for value in data.get("guild_ids", ())),
            rarity_ball_ids=frozenset(int(value) for value in data.get("rarity_ball_ids", ())),
            max_rarity=data.get("max_rarity"),
            command_name=str(data.get("command_name", "")),
            allow_dropped=bool(data.get("allow_dropped", False)),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "emoji": self.emoji,
            "task_type": self.task_type,
            "goal_mode": self.goal_mode,
            "target": self.target,
            "is_finale": self.is_finale,
            "ball_ids": sorted(self.ball_ids),
            "special_ids": sorted(self.special_ids),
            "guild_ids": sorted(self.guild_ids),
            "rarity_ball_ids": sorted(self.rarity_ball_ids),
            "max_rarity": self.max_rarity,
            "command_name": self.command_name,
            "allow_dropped": self.allow_dropped,
        }


@dataclass(frozen=True)
class Action:
    action_type: str
    player_id: int
    dedupe_key: str
    other_player_id: int | None = None
    ball_id: int | None = None
    special_id: int | None = None
    guild_id: int | None = None
    trade_id: int | None = None
    ball_instance_id: int | None = None
    command_name: str = ""
    quantity: int = 1
    dropped: bool = False


@dataclass(frozen=True)
class TierInfo:
    threshold: int
    label: str
    summary: str
    unlocked: bool
    granted: bool
    reward_count: int


@dataclass(frozen=True)
class DayHistory:
    day: int
    emoji: str
    name: str
    progress: str
    status: str
    completed: bool
    failed: bool


@dataclass(frozen=True)
class PanelData:
    event: Event
    day: int | None
    assignment: Assignment | None
    completed_count: int
    tiers: tuple[TierInfo, ...]
    next_threshold: int | None
    history: tuple[DayHistory, ...]
    opens_in: timedelta | None
    now: datetime

    @property
    def deadline(self):
        if self.day is None:
            return None
        return self.event.day_bounds(self.day)[1]

    @property
    def status(self) -> str:
        if self.event.finalized_at is not None:
            return "Event finished \N{CHRISTMAS TREE}"
        if self.opens_in is not None:
            return "Calendar opens soon \N{SNOWFLAKE} \N{CHRISTMAS TREE}"
        if self.day is None:
            return "The event has not started or has already ended."
        if self.assignment is None:
            return "No task available for today."
        return self.assignment.status


def matches(criteria: Criteria, action: Action) -> bool:
    """Whether one logged action counts toward a task with this criteria."""
    if action.action_type == ActionType.CATCH:
        if criteria.task_type not in CATCH_TASK_TYPES:
            return False
        if action.dropped and not criteria.allow_dropped:
            return False
        if criteria.guild_ids and (action.guild_id is None or action.guild_id not in criteria.guild_ids):
            return False
        if criteria.max_rarity is not None:
            if action.ball_id is None:
                return False
            if criteria.rarity_ball_ids and action.ball_id not in criteria.rarity_ball_ids:
                return False
        if criteria.task_type == TaskType.CATCH_RARE:
            return action.ball_id is not None and (
                not criteria.rarity_ball_ids or action.ball_id in criteria.rarity_ball_ids
            )
        if criteria.task_type == TaskType.CATCH_BALLS:
            return action.ball_id is not None and action.ball_id in criteria.ball_ids
        if criteria.task_type == TaskType.CATCH_SPECIALS:
            return action.special_id is not None and action.special_id in criteria.special_ids
        return action.ball_id is not None

    if action.action_type == ActionType.TRADE:
        return criteria.task_type == TaskType.TRADES
    if action.action_type == ActionType.DONATION:
        return criteria.task_type == TaskType.DONATIONS
    if action.action_type == ActionType.DROP:
        return criteria.task_type == TaskType.DROP and (not criteria.ball_ids or action.ball_id in criteria.ball_ids)
    if action.action_type == ActionType.FRIEND:
        return criteria.task_type == TaskType.ADD_FRIEND
    if action.action_type == ActionType.COMMAND:
        if criteria.task_type != TaskType.COMMAND_USED:
            return False
        expected = criteria.command_name.lower()
        actual = action.command_name.lower()
        return expected in {actual, actual.removeprefix("/")}
    return False


async def get_active_event() -> Event | None:
    return await Event.objects.filter(enabled=True, finalized_at__isnull=True).order_by("-created_at", "-pk").afirst()


async def get_panel_event() -> Event | None:
    event = await get_active_event()
    if event is not None:
        return event
    return await Event.objects.filter(enabled=True).order_by("-created_at", "-pk").afirst()


async def build_criteria(task: Task) -> dict[str, Any]:
    rarity_ball_ids: list[int] = []
    if task.max_rarity is not None:
        rarity_ball_ids = [
            ball_id async for ball_id in Ball.objects.filter(rarity__lte=task.max_rarity).values_list("pk", flat=True)
        ]
    criteria = Criteria(
        name=task.name,
        description=task.description,
        emoji=task.emoji,
        task_type=task.task_type,
        goal_mode=task.goal_mode,
        target=task.target,
        is_finale=task.is_finale,
        ball_ids=frozenset([ball_id async for ball_id in task.balls.values_list("pk", flat=True)]),
        special_ids=frozenset([special_id async for special_id in task.specials.values_list("pk", flat=True)]),
        guild_ids=frozenset([guild_id async for guild_id in task.guilds.values_list("guild_id", flat=True)]),
        rarity_ball_ids=frozenset(rarity_ball_ids),
        max_rarity=task.max_rarity,
        command_name=task.command_name,
        allow_dropped=task.task_type in CATCH_TASK_TYPES,
    )
    return criteria.as_dict()


def waiting_criteria() -> dict[str, Any]:
    return Criteria(
        name="Waiting for more tasks",
        description="Add more tasks to the event pool in the admin panel.",
        emoji="\N{HOURGLASS}",
        task_type=TaskType.CATCH_ANY,
        goal_mode=GoalMode.AT_LEAST,
        target=1,
    ).as_dict()


def criteria_from_assignment(assignment: Assignment) -> Criteria:
    return Criteria.from_dict(assignment.criteria)


async def _pick_task(event: Event, player_id: int, day: int) -> Task | None:
    if day == config.TOTAL_DAYS:
        return await Task.objects.filter(event=event, is_finale=True, enabled=True).afirst()

    used_ids = [
        task_id
        async for task_id in Assignment.objects.filter(event=event, player_id=player_id, task_id__isnull=False)
        .distinct()
        .values_list("task_id", flat=True)
    ]
    candidates = [
        task async for task in Task.objects.filter(event=event, enabled=True, is_finale=False).exclude(pk__in=used_ids)
    ]
    if not candidates:
        return None
    weights = [max(1, task.weight) for task in candidates]
    return random.choices(candidates, weights=weights, k=1)[0]


async def ensure_assignment(event: Event, player_id: int, now=None) -> Assignment | None:
    """Get or lazily create the player's assignment for the current day."""
    day = event.day_number(now)
    if day is None:
        return None

    try:
        assignment, created = await Assignment.objects.aget_or_create(
            event=event, player_id=player_id, day=day, defaults={"criteria": waiting_criteria()}
        )
    except IntegrityError:
        assignment = await Assignment.objects.aget(event=event, player_id=player_id, day=day)
        created = False

    if created or assignment.task_id is None:
        task = await _pick_task(event, player_id, day)
        if task is None:
            if assignment.task_name != "Waiting for more tasks":
                await Assignment.objects.filter(pk=assignment.pk).aupdate(
                    task=None,
                    task_name="Waiting for more tasks",
                    task_description="Add more tasks to the event pool in the admin panel.",
                    task_emoji="\N{HOURGLASS}",
                    task_type=TaskType.CATCH_ANY,
                    goal_mode=GoalMode.AT_LEAST,
                    target=1,
                    is_finale=False,
                    criteria=waiting_criteria(),
                )
                await assignment.arefresh_from_db()
            log.warning("No unused task available for player %s on day %s of event %s.", player_id, day, event.pk)
            return assignment

        criteria = await build_criteria(task)
        await Assignment.objects.filter(pk=assignment.pk).aupdate(
            task=task,
            task_name=task.name,
            task_description=task.description,
            task_emoji=task.emoji,
            task_type=task.task_type,
            goal_mode=task.goal_mode,
            target=task.target,
            is_finale=task.is_finale,
            criteria=criteria,
        )
        await assignment.arefresh_from_db()
    return assignment


async def ensure_finale_assignments(event: Event) -> int:
    """Give every known player the shared day-24 task."""
    task = await Task.objects.filter(event=event, is_finale=True, enabled=True).afirst()
    if task is None:
        log.error("Christmas event %s has no enabled finale task, day 24 cannot be assigned.", event.pk)
        return 0

    criteria = await build_criteria(task)
    player_ids = [player_id async for player_id in Player.objects.values_list("pk", flat=True)]
    rows = [
        Assignment(
            event_id=event.pk,
            player_id=player_id,
            day=config.TOTAL_DAYS,
            task=task,
            task_name=task.name,
            task_description=task.description,
            task_emoji=task.emoji,
            task_type=task.task_type,
            goal_mode=task.goal_mode,
            target=task.target,
            is_finale=True,
            criteria=criteria,
        )
        for player_id in player_ids
    ]
    await Assignment.objects.abulk_create(rows, ignore_conflicts=True, batch_size=config.GRANT_BATCH_SIZE)
    updated = await Assignment.objects.filter(event=event, day=config.TOTAL_DAYS).aupdate(
        task=task,
        task_name=task.name,
        task_description=task.description,
        task_emoji=task.emoji,
        task_type=task.task_type,
        goal_mode=task.goal_mode,
        target=task.target,
        is_finale=True,
        criteria=criteria,
    )
    return updated


async def _increment(assignment: Assignment, criteria: Criteria, action: Action) -> int:
    if criteria.task_type == TaskType.UNIQUE_SPECIES:
        if action.ball_id is None:
            return 0
        _, created = await AssignmentSpecies.objects.aget_or_create(assignment_id=assignment.pk, ball_id=action.ball_id)
        return 1 if created else 0
    if action.action_type in (ActionType.TRADE, ActionType.FRIEND, ActionType.DROP, ActionType.COMMAND):
        return 1
    return max(1, action.quantity)


async def record_action(event: Event, action: Action, now=None) -> Assignment | None:
    """Store an action once, then update the matching daily assignment."""
    now = now or timezone.now()
    day = event.day_number(now)
    if day is None:
        return None

    assignment = await ensure_assignment(event, action.player_id, now)
    if assignment is None or not assignment.is_open:
        return assignment

    criteria = criteria_from_assignment(assignment)
    defaults: dict[str, Any] = {
        "assignment_id": assignment.pk,
        "day": day,
        "action_type": action.action_type,
        "player_id": action.player_id,
        "ball_id": action.ball_id,
        "special_id": action.special_id,
        "guild_id": action.guild_id,
        "trade_id": action.trade_id,
        "ball_instance_id": action.ball_instance_id,
        "command_name": action.command_name,
        "quantity": action.quantity,
        "dropped": action.dropped,
    }
    try:
        row, created = await ChristmasAction.objects.aget_or_create(
            event=event, dedupe_key=action.dedupe_key, defaults=defaults
        )
    except IntegrityError:
        return await Assignment.objects.filter(pk=assignment.pk).afirst()
    if not created or not matches(criteria, action):
        return assignment

    increment = await _increment(assignment, criteria, action)
    if increment <= 0:
        return assignment

    progress = assignment.progress + increment
    fields: dict[str, Any] = {"progress": progress}
    if criteria.goal_mode == GoalMode.AT_LEAST and progress >= criteria.target:
        fields["completed_at"] = now
    if criteria.goal_mode == GoalMode.AT_MOST and progress > criteria.target:
        fields["failed_at"] = now
        await ChristmasAction.objects.filter(pk=row.pk).aupdate(violation=True)
        assignment.failed_at = now
    await Assignment.objects.filter(pk=assignment.pk).aupdate(**fields)
    assignment.progress = progress
    if "completed_at" in fields:
        assignment.completed_at = now
    return assignment


async def settle_day(event: Event, day: int, now=None) -> int:
    """Complete every still-safe 'at most' assignment once the day is over."""
    now = now or timezone.now()
    return await Assignment.objects.filter(
        event=event,
        day=day,
        goal_mode=GoalMode.AT_MOST,
        task_id__isnull=False,
        completed_at__isnull=True,
        failed_at__isnull=True,
    ).aupdate(completed_at=now)


async def settle_past_days(event: Event, current_day: int | None, now=None) -> None:
    if current_day is None:
        return
    for day in range(1, current_day):
        await settle_day(event, day, now)


async def advance_day(event: Event, amount: int = 1) -> int:
    event.manual_day_offset += amount
    event.manual_day_offset = max(-config.TOTAL_DAYS, min(config.TOTAL_DAYS, event.manual_day_offset))
    await event.asave(update_fields=("manual_day_offset",))
    return event.manual_day_offset


async def set_day(event: Event, target: int, now=None) -> int:
    natural = event.natural_day(now) or 1
    event.manual_day_offset = max(-config.TOTAL_DAYS, min(config.TOTAL_DAYS, target - natural))
    await event.asave(update_fields=("manual_day_offset",))
    return event.manual_day_offset


async def force_complete(event: Event, player_id: int, now=None) -> Assignment | None:
    now = now or timezone.now()
    assignment = await ensure_assignment(event, player_id, now)
    if assignment is None or assignment.task_id is None:
        return assignment
    await Assignment.objects.filter(pk=assignment.pk).aupdate(completed_at=now, failed_at=None)
    assignment.completed_at = now
    assignment.failed_at = None
    return assignment


async def force_fail(event: Event, player_id: int, now=None) -> Assignment | None:
    now = now or timezone.now()
    assignment = await ensure_assignment(event, player_id, now)
    if assignment is None or assignment.task_id is None:
        return assignment
    await Assignment.objects.filter(pk=assignment.pk).aupdate(failed_at=now, completed_at=None)
    assignment.failed_at = now
    assignment.completed_at = None
    return assignment


async def reset_user(event: Event, player_id: int) -> None:
    assignment_ids = [
        assignment_id
        async for assignment_id in Assignment.objects.filter(event=event, player_id=player_id).values_list(
            "pk", flat=True
        )
    ]
    await AssignmentSpecies.objects.filter(assignment_id__in=assignment_ids).adelete()
    await ChristmasAction.objects.filter(event=event, player_id=player_id).adelete()
    await RewardGrant.objects.filter(event=event, player_id=player_id).adelete()
    await Assignment.objects.filter(event=event, player_id=player_id).adelete()


def _make_instance(reward: Reward, player_id: int, ball_id: int) -> BallInstance:
    return BallInstance(
        ball_id=ball_id,
        special_id=reward.special_id,
        player_id=player_id,
        attack_bonus=reward.attack_bonus,
        health_bonus=reward.health_bonus,
        spawned_time=None,
        server_id=None,
    )


def _grant_tier_sync(event_id: int, tier_id: int, player_ids: list[int]) -> int:
    tier = RewardTier.objects.get(pk=tier_id)
    rewards = list(tier.rewards.all())
    candidates: list[Ball] = []
    if any(reward.reward_type == RewardType.GRANT_RANDOM_BALL for reward in rewards):
        candidates = list(Ball.objects.filter(enabled=True, rarity__gt=0))

    granted = 0
    instances: list[BallInstance] = []
    with transaction.atomic():
        for player_id in player_ids:
            for reward in rewards:
                _, created = RewardGrant.objects.get_or_create(
                    event_id=event_id, player_id=player_id, tier_id=tier_id, reward_id=reward.pk
                )
                if not created:
                    continue
                granted += 1
                if reward.reward_type == RewardType.MONEY:
                    Player.objects.filter(pk=player_id).update(money=F("money") + reward.money)
                elif reward.reward_type == RewardType.GRANT_COLLECTIBLE and reward.ball_id is not None:
                    for _ in range(max(1, reward.quantity)):
                        instances.append(_make_instance(reward, player_id, reward.ball_id))
                elif reward.reward_type == RewardType.GRANT_RANDOM_BALL and candidates:
                    quantity = max(1, reward.quantity)
                    balls = random.sample(candidates, min(len(candidates), quantity))
                    for ball in balls:
                        instances.append(_make_instance(reward, player_id, ball.pk))
        if instances:
            BallInstance.objects.bulk_create(instances, batch_size=config.GRANT_BATCH_SIZE)
    return granted


async def finalize_event(event: Event, now=None, *, bot: "BallsDexBot | None" = None) -> bool:
    """Settle the finale, grant every unlocked tier and mark the event finalized."""
    lock = _finalize_locks.setdefault(event.pk, asyncio.Lock())
    async with lock:
        now = now or timezone.now()
        current = await Event.objects.filter(pk=event.pk).afirst()
        if current is None or current.finalized_at is not None:
            return False

        await settle_day(current, config.TOTAL_DAYS, now)
        counts: dict[int, int] = {
            player_id: total
            async for player_id, total in Assignment.objects.filter(event=current, completed_at__isnull=False)
            .values("player_id")
            .annotate(total=Count("player_id"))
            .values_list("player_id", "total")
        }
        tiers = [tier async for tier in current.tiers.prefetch_related("rewards").order_by("threshold")]
        for tier in tiers:
            player_ids = [player_id for player_id, total in counts.items() if total >= tier.threshold]
            if not player_ids:
                continue
            try:
                await sync_to_async(_grant_tier_sync)(current.pk, tier.pk, player_ids)
            except Exception:
                log.exception("Could not grant Christmas reward tier %s.", tier.pk)

        updated = await Event.objects.filter(pk=current.pk, finalized_at__isnull=True).aupdate(finalized_at=now)
        event.finalized_at = now
        current.finalized_at = now
        changed = bool(updated)
        if changed and bot is not None:
            schedule_finalize_dms(bot, current)
        return changed


def schedule_finalize_dms(bot: "BallsDexBot", event: Event) -> asyncio.Task[None]:
    task = asyncio.create_task(_finalize_dms_task(bot, event), name=f"christmas-finalize-dms-{event.pk}")
    _dm_tasks.add(task)
    task.add_done_callback(_dm_tasks.discard)
    return task


async def _finalize_dms_task(bot: "BallsDexBot", event: Event) -> None:
    try:
        sent, failed = await send_finalize_dms(bot, event)
        log.info("Christmas finalization DMs sent to %s player(s), %s failed.", sent, failed)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Could not send Christmas finalization DMs for event %s.", event.pk)


def _finalize_embed(
    event: Event, tiers: list[RewardTier], completed: int, rewards: list[str], rank: int, recipients: int
) -> discord.Embed:
    unlocked = [tier for tier in tiers if completed >= tier.threshold]
    percent = min(100.0, completed / config.TOTAL_DAYS * 100)
    embed = discord.Embed(
        title=f"\N{CHRISTMAS TREE} {event.name} has ended!",
        description=f"You finished with **{completed}/{config.TOTAL_DAYS}** tasks complete \N{SNOWFLAKE}",
        colour=parse_colour(event.accent_color),
    )
    stats = [
        f"\N{CHRISTMAS TREE} Completion: **{percent:.0f}%**",
        f"\N{WRAPPED PRESENT} Milestones unlocked: **{len(unlocked)}/{len(tiers)}**",
        f"\N{SPARKLES} Rank among winners: **#{rank} of {recipients}**",
    ]
    if unlocked:
        best = unlocked[-1]
        best_label = best.label or f"{best.threshold} tasks"
        stats.append(f"\N{BELL} Best milestone: **{best_label}**")
    embed.add_field(name="\N{SNOWMAN} Your stats", value="\n".join(stats), inline=False)
    reward_lines = rewards or ["No reward grants were recorded for your milestones."]
    embed.add_field(name="\N{WRAPPED PRESENT} What you received", value="\n".join(reward_lines)[:1024], inline=False)
    embed.set_footer(text="Thanks for playing the Skindex advent calendar!")
    return embed


async def _send_dm_with_retry(user: Any, embed: discord.Embed) -> bool:
    for attempt in range(config.DM_MAX_RETRIES):
        try:
            await user.send(embed=embed)
            return True
        except discord.Forbidden:
            log.warning("Christmas results DM to user %s was blocked.", user.id)
            return False
        except discord.HTTPException as error:
            if error.status == 429 and attempt + 1 < config.DM_MAX_RETRIES:
                await asyncio.sleep(config.DM_RETRY_DELAY * (attempt + 1))
                continue
            log.warning("Could not DM Christmas results to user %s (status %s).", user.id, error.status, exc_info=True)
            return False
    return False


async def send_finalize_dms(bot: "BallsDexBot", event: Event) -> tuple[int, int]:
    """DM every player who unlocked at least one reward milestone."""
    tiers = [tier async for tier in event.tiers.order_by("threshold")]
    if not tiers:
        log.warning("Christmas event %s has no reward milestones, skipping finalization DMs.", event.pk)
        return 0, 0

    minimum = tiers[0].threshold
    counts: dict[int, int] = {
        player_id: total
        async for player_id, total in Assignment.objects.filter(event=event, completed_at__isnull=False)
        .values("player_id")
        .annotate(total=Count("player_id"))
        .values_list("player_id", "total")
    }
    eligible = {player_id: total for player_id, total in counts.items() if total >= minimum}
    if not eligible:
        return 0, 0

    discord_ids = {
        player_id: discord_id
        async for player_id, discord_id in Player.objects.filter(pk__in=eligible.keys()).values_list("pk", "discord_id")
    }
    rewards: dict[int, list[str]] = {player_id: [] for player_id in eligible}
    grant_query = (
        RewardGrant.objects.filter(event=event, player_id__in=eligible.keys())
        .select_related("tier", "reward__ball")
        .order_by("tier__threshold", "reward__pk")
    )
    async for grant in grant_query:
        label = grant.tier.label or f"{grant.tier.threshold} tasks"
        rewards.setdefault(grant.player_id, []).append(f"{label}: {grant.reward.summary}")

    ranks: dict[int, int] = {}
    for rank, total in enumerate(sorted(eligible.values(), reverse=True), start=1):
        ranks.setdefault(total, rank)

    sent = failed = 0
    player_ids = list(discord_ids)
    recipients = len(player_ids)
    for index, player_id in enumerate(player_ids):
        discord_id = discord_ids[player_id]
        user = bot.get_user(discord_id)
        if user is None:
            try:
                user = await bot.fetch_user(discord_id)
            except discord.NotFound:
                failed += 1
                log.warning("Could not DM Christmas results to Discord user %s: user not found.", discord_id)
                continue
            except discord.HTTPException:
                failed += 1
                log.warning("Could not look up Discord user %s for Christmas results.", discord_id, exc_info=True)
                continue
            if user is None:
                failed += 1
                log.warning("Could not DM Christmas results to Discord user %s: user not found.", discord_id)
                continue

        completed = eligible[player_id]
        embed = _finalize_embed(event, tiers, completed, rewards.get(player_id, []), ranks[completed], recipients)
        if await _send_dm_with_retry(user, embed):
            sent += 1
        else:
            failed += 1
        if index + 1 < recipients:
            await asyncio.sleep(config.DM_SEND_DELAY)
    return sent, failed


def _reward_summary(rewards: list[Reward]) -> str:
    return ", ".join(reward.summary for reward in rewards) or "no rewards configured"


def _history_entry(assignment: Assignment) -> DayHistory:
    criteria = criteria_from_assignment(assignment)
    progress = "no catches allowed" if criteria.is_finale else f"{assignment.progress:,}/{criteria.target:,}"
    return DayHistory(
        day=assignment.day,
        emoji=assignment.task_emoji or "\N{WRAPPED PRESENT}",
        name=assignment.task_name or "Daily task",
        progress=progress,
        status=assignment.status,
        completed=assignment.completed_at is not None,
        failed=assignment.failed_at is not None,
    )


async def get_panel_data(event: Event, player_id: int, now: datetime | None = None) -> PanelData:
    now = now or timezone.now()
    day = event.day_number(now)
    assignment = await ensure_assignment(event, player_id, now) if day is not None else None
    completed_count = await Assignment.objects.filter(
        event=event, player_id=player_id, completed_at__isnull=False
    ).acount()
    granted_thresholds = set(
        await sync_to_async(
            lambda: list(
                RewardGrant.objects.filter(event_id=event.pk, player_id=player_id).values_list(
                    "tier__threshold", flat=True
                )
            )
        )()
    )
    tiers: list[TierInfo] = []
    async for tier in event.tiers.prefetch_related("rewards__ball").order_by("threshold"):
        rewards = [reward async for reward in tier.rewards.all()]
        tiers.append(
            TierInfo(
                threshold=tier.threshold,
                label=tier.label or f"{tier.threshold} tasks",
                summary=await sync_to_async(_reward_summary)(rewards),
                unlocked=completed_count >= tier.threshold,
                granted=tier.threshold in granted_thresholds,
                reward_count=len(rewards),
            )
        )
    next_threshold = next((tier.threshold for tier in tiers if tier.threshold > completed_count), None)
    assignments = Assignment.objects.filter(event=event, player_id=player_id)
    if day is not None:
        assignments = assignments.filter(day__lt=day)
    history = [
        _history_entry(assignment) async for assignment in assignments.order_by("-day")[: config.PANEL_HISTORY_LIMIT]
    ]
    return PanelData(
        event=event,
        day=day,
        assignment=assignment,
        completed_count=completed_count,
        tiers=tuple(tiers),
        next_threshold=next_threshold,
        history=tuple(history),
        opens_in=event.starts_at - now if day is None and event.starts_at > now else None,
        now=now,
    )


def assignment_progress_text(assignment: Assignment) -> str:
    criteria = criteria_from_assignment(assignment)
    if criteria.is_finale:
        return "Any catch today fails this task."
    if criteria.goal_mode == GoalMode.AT_MOST:
        return f"{assignment.progress:,}/{criteria.target:,} \N{MIDDLE DOT} stay at or below the limit"
    return f"{assignment.progress:,}/{criteria.target:,}"


def assignment_percent(assignment: Assignment) -> float:
    criteria = criteria_from_assignment(assignment)
    if criteria.target <= 0:
        return 0.0
    return min(100.0, assignment.progress / criteria.target * 100)


async def boost_map(event: Event | None) -> dict[int, float]:
    if event is None:
        return {}
    return {
        ball_id: multiplier
        async for ball_id, multiplier in BoostedBall.objects.filter(event=event).values_list("ball_id", "multiplier")
    }


async def seed(event: Event) -> tuple[int, int]:
    return await sync_to_async(seed_starter_tasks)(event)


__all__ = [
    "Action",
    "Criteria",
    "DayHistory",
    "PanelData",
    "TierInfo",
    "advance_day",
    "assignment_percent",
    "assignment_progress_text",
    "boost_map",
    "build_criteria",
    "criteria_from_assignment",
    "ensure_assignment",
    "ensure_finale_assignments",
    "finalize_event",
    "force_complete",
    "force_fail",
    "get_active_event",
    "get_panel_data",
    "get_panel_event",
    "matches",
    "record_action",
    "reset_user",
    "schedule_finalize_dms",
    "seed",
    "send_finalize_dms",
    "set_day",
    "settle_day",
    "settle_past_days",
]
