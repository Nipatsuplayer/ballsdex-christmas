from __future__ import annotations

import asyncio
import atexit
import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[4]
sys.path[:0] = [str(ROOT), str(ROOT / "admin_panel")]

EXTRA_TOML = """
[[ballsdex.packages]]
location = "{location}"
path = "christmas"
enabled = true
editable = true
""".format(location=ROOT / "extra" / "ballsdex-christmas")
_temp = tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False)
_temp.write(EXTRA_TOML)
_temp.close()
atexit.register(lambda: os.unlink(_temp.name))

_db_fd, _db_path = tempfile.mkstemp(prefix="ballsdex-christmas-", suffix=".sqlite3", dir="/tmp/opencode")
os.close(_db_fd)
os.unlink(_db_path)
atexit.register(lambda: os.unlink(_db_path) if os.path.exists(_db_path) else None)

os.environ["DJANGO_SETTINGS_MODULE"] = "admin_panel.settings"
os.environ["BALLSDEXBOT_DB_URL"] = f"sqlite:///{_db_path}"
os.environ["BALLSDEXBOT_EXTRA_TOML"] = _temp.name

import discord  # noqa: E402
import django  # noqa: E402
from asgiref.sync import sync_to_async  # noqa: E402

django.setup()

from christmas import admin as christmas_admin  # noqa: E402
from christmas import config, services  # noqa: E402
from christmas.models import (  # noqa: E402
    ActionType,
    Assignment,
    Event,
    GoalMode,
    Reward,
    RewardGrant,
    RewardTier,
    RewardType,
    Task,
    TaskType,
)
from christmas.state import ChristmasState  # noqa: E402
from django.contrib import admin as django_admin  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.db import connection  # noqa: E402
from django.test import RequestFactory  # noqa: E402
from django.utils import timezone  # noqa: E402

from bd_models.models import Ball, BallInstance, Player, Regime, balls  # noqa: E402
from settings.models import Settings as BotSettings  # noqa: E402
from settings.models import load_settings  # noqa: E402

_failures: list[str] = []
_checks = 0


def check(condition: bool, message: str) -> None:
    global _checks
    _checks += 1
    if not condition:
        _failures.append(message)


async def make_ball(name: str, rarity: float = 1.0) -> Ball:
    regime, _ = await Regime.objects.aget_or_create(name="Test regime", defaults={"background": "regime.png"})
    ball, _ = await Ball.objects.aget_or_create(
        country=name,
        defaults={
            "health": 1,
            "attack": 1,
            "rarity": rarity,
            "emoji_id": 1,
            "wild_card": "wild.png",
            "collection_card": "card.png",
            "credits": "test",
            "capacity_name": "Test",
            "capacity_description": "Test",
            "regime": regime,
        },
    )
    balls[ball.pk] = ball
    return ball


async def check_seed() -> None:
    event = await Event.objects.acreate(
        name="Seed event", starts_at=timezone.now(), test_mode=True, day_length_seconds=60
    )
    tasks, tiers = await services.seed(event)
    check(tasks == 6, f"expected 6 seeded tasks, got {tasks}")
    check(tiers == len(config.REWARD_THRESHOLDS), f"expected {len(config.REWARD_THRESHOLDS)} tiers, got {tiers}")
    finale = await Task.objects.filter(event=event, is_finale=True).afirst()
    check(finale is not None and finale.target == 0, "finale task must allow at most 0 catches")
    check(finale is not None and finale.enabled, "finale task must be enabled")
    check(await Task.objects.filter(event=event, is_finale=False).acount() == 5, "expected 5 normal starter tasks")

    await Task.objects.filter(event=event, is_finale=True).aupdate(enabled=False)
    await services.seed(event)
    finale = await Task.objects.filter(event=event, is_finale=True).afirst()
    check(finale is not None and finale.enabled, "seeding did not re-enable a disabled finale")


async def check_progress() -> None:
    now = timezone.now()
    event = await Event.objects.acreate(
        name="Progress event", starts_at=now, test_mode=True, day_length_seconds=60, enabled=True
    )
    ball = await make_ball("Progressland")
    task = await Task.objects.acreate(
        event=event, name="Catch five", task_type=TaskType.CATCH_ANY, goal_mode=GoalMode.AT_LEAST, target=5
    )
    player = await Player.objects.acreate(discord_id=1001)
    assignment: Assignment | None = None

    for index in range(5):
        assignment = await services.record_action(
            event,
            services.Action(
                action_type=ActionType.CATCH, player_id=player.pk, ball_id=ball.pk, dedupe_key=f"progress-catch:{index}"
            ),
            now,
        )
    check(assignment is not None and assignment.completed_at is not None, "five catches did not complete the task")
    check(assignment is not None and assignment.progress == 5, "catch progress was not counted")

    repeat = await services.record_action(
        event,
        services.Action(
            action_type=ActionType.CATCH, player_id=player.pk, ball_id=ball.pk, dedupe_key="progress-catch:0"
        ),
        now,
    )
    check(repeat is not None and repeat.progress == 5, "duplicate action changed progress")
    check(
        assignment is not None and (assignment.pk == task.pk or assignment.task_id == task.pk),
        "wrong task was assigned",
    )


async def check_finale() -> None:
    now = timezone.now()
    start = now - timedelta(seconds=(config.TOTAL_DAYS - 1) * 60 + 30)
    event = await Event.objects.acreate(
        name="Finale event", starts_at=start, test_mode=True, day_length_seconds=60, enabled=True
    )
    ball = await make_ball("Finaleland")
    await Task.objects.acreate(
        event=event,
        name="No catches",
        is_finale=True,
        task_type=TaskType.CATCH_ANY,
        goal_mode=GoalMode.AT_MOST,
        target=0,
    )
    failed_player = await Player.objects.acreate(discord_id=2001)
    safe_player = await Player.objects.acreate(discord_id=2002)

    check(event.day_number(now) == config.TOTAL_DAYS, "finale event is not on day 24")
    failed = await services.record_action(
        event,
        services.Action(
            action_type=ActionType.CATCH, player_id=failed_player.pk, ball_id=ball.pk, dedupe_key="finale-catch"
        ),
        now,
    )
    check(failed is not None and failed.failed_at is not None, "a catch did not fail the finale")
    safe = await services.ensure_assignment(event, safe_player.pk, now)
    check(safe is not None and safe.is_finale, "safe player did not get the finale")
    await services.settle_day(event, config.TOTAL_DAYS, now)
    if safe is None:
        return
    await safe.arefresh_from_db()
    check(safe.completed_at is not None, "safe player did not complete the finale at day end")


async def check_finalize() -> None:
    now = timezone.now()
    event = await Event.objects.acreate(
        name="Reward event", starts_at=now, test_mode=True, day_length_seconds=60, enabled=True
    )
    task = await Task.objects.acreate(
        event=event, name="One catch", task_type=TaskType.CATCH_ANY, goal_mode=GoalMode.AT_LEAST, target=1
    )
    reward = await Reward.objects.acreate(name="Money", reward_type=RewardType.MONEY, money=1234)
    tier = await RewardTier.objects.acreate(event=event, threshold=1, label="One task")
    await tier.rewards.aadd(reward)
    player = await Player.objects.acreate(discord_id=3001, money=10)

    await services.force_complete(event, player.pk, now)
    changed = await services.finalize_event(event, now)
    await player.arefresh_from_db()
    check(changed, "finalize_event did not finalize")
    check(player.money == 1244, f"money reward was not granted: {player.money}")
    check(
        await Assignment.objects.filter(event=event, player=player, task=task).aexists(),
        "completed assignment was not kept",
    )
    check(not await services.finalize_event(event, now), "finalize_event was not idempotent")


async def check_reward_multiple_collectibles() -> None:
    now = timezone.now()
    event = await Event.objects.acreate(
        name="Reward collection event", starts_at=now, test_mode=True, day_length_seconds=60, enabled=True
    )
    await sync_to_async(Task.objects.create)(
        event=event, name="One catch", task_type=TaskType.CATCH_ANY, goal_mode=GoalMode.AT_LEAST, target=1
    )
    reward = await Reward.objects.acreate(name="Random reward", reward_type=RewardType.GRANT_RANDOM_BALL, quantity=10)
    tier = await sync_to_async(RewardTier.objects.create)(event=event, threshold=1, label="First present")
    await tier.rewards.aadd(reward)
    player = await Player.objects.acreate(discord_id=9001)
    await make_ball("Random collectible 0")
    await make_ball("Random collectible 1")
    await make_ball("Random collectible 2")
    await make_ball("Random collectible 3")
    await make_ball("Random collectible 4")
    await make_ball("Random collectible 5")
    await make_ball("Random collectible 6")
    await make_ball("Random collectible 7")
    await make_ball("Random collectible 8")
    await make_ball("Random collectible 9")

    await services.force_complete(event, player.pk, now)
    changed = await services.finalize_event(event, now)
    check(changed, "finalize_event did not finalize the random reward event")

    instances = [instance async for instance in BallInstance.objects.filter(player_id=player.pk).all()]
    check(len(instances) == 10, f"expected 10 random collectibles, got {len(instances)}")
    check(len({instance.ball_id for instance in instances}) == 10, "random collectibles were not distinct")


async def check_finalize_dms() -> None:
    class FakeUser:
        def __init__(self) -> None:
            self.messages: list[dict[str, object]] = []

        async def send(self, **kwargs: object) -> None:
            self.messages.append(kwargs)

    class FakeBot:
        def __init__(self, users: dict[int, FakeUser]) -> None:
            self.users = users

        def get_user(self, discord_id: int) -> FakeUser | None:
            return self.users.get(discord_id)

        async def fetch_user(self, discord_id: int) -> None:
            return None

    now = timezone.now()
    event = await Event.objects.acreate(
        name="DM event", starts_at=now, test_mode=True, day_length_seconds=60, enabled=True
    )
    task = await Task.objects.acreate(
        event=event, name="One catch", task_type=TaskType.CATCH_ANY, goal_mode=GoalMode.AT_LEAST, target=1
    )
    reward = await Reward.objects.acreate(name="Money", reward_type=RewardType.MONEY, money=77)
    tier = await RewardTier.objects.acreate(event=event, threshold=1, label="First present")
    await tier.rewards.aadd(reward)
    winner = await Player.objects.acreate(discord_id=7001, money=1)
    missing = await Player.objects.acreate(discord_id=7003, money=1)
    await Player.objects.acreate(discord_id=7002, money=1)

    await services.force_complete(event, winner.pk, now)
    await services.force_complete(event, missing.pk, now)
    await services.finalize_event(event, now)

    user = FakeUser()
    bot = cast(Any, FakeBot({winner.discord_id: user}))
    previous_delay = config.DM_SEND_DELAY
    config.DM_SEND_DELAY = 0
    try:
        sent, failed = await services.send_finalize_dms(bot, event)
    finally:
        config.DM_SEND_DELAY = previous_delay

    check((sent, failed) == (1, 1), f"unexpected DM result: {(sent, failed)}")
    check(len(user.messages) == 1, "winner did not receive a DM")
    raw_embed = user.messages[0]["embed"]
    check(isinstance(raw_embed, discord.Embed), "DM was not an embed")
    embed = cast(discord.Embed, raw_embed)
    fields = "\n".join(str(field.value) for field in embed.fields)
    check("1/24" in str(embed.description), "DM did not include task stats")
    check("77 money" in fields, "DM did not include reward summary")
    check(await RewardGrant.objects.filter(event=event, player=winner).aexists(), "winner did not get a grant")
    check(task is not None, "test task was not created")


async def check_admin_cascade_delete() -> None:
    now = timezone.now()
    event = await Event.objects.acreate(name="Admin event", starts_at=now)
    reward = await Reward.objects.acreate(name="Admin money", reward_type=RewardType.MONEY, money=5)
    tier = await RewardTier.objects.acreate(event=event, threshold=1)
    player = await Player.objects.acreate(discord_id=8001)
    await RewardGrant.objects.acreate(event=event, player=player, tier=tier, reward=reward)

    request = cast(Any, RequestFactory().get("/admin/"))
    request.user = SimpleNamespace(is_active=True, is_staff=True, is_superuser=True, has_perm=lambda permission: True)

    grant_admin = christmas_admin.RewardGrantAdmin(RewardGrant, django_admin.site)
    check(not grant_admin.has_delete_permission(request), "grants should not be manually deletable")

    tier_admin = christmas_admin.RewardTierAdmin(RewardTier, django_admin.site)
    _, _model_counts, perms_needed, protected = await sync_to_async(tier_admin.get_deleted_objects)(
        cast(Any, [tier]), request
    )
    check(not protected, "reward tier deletion should not be protected")
    check("reward grant" not in perms_needed, f"cascade delete still needs reward grant permission: {perms_needed}")
    check(not hasattr(request, christmas_admin._CASCADE_DELETE_FLAG), "cascade flag was not cleaned up")
    check(not grant_admin.has_delete_permission(request), "cascade flag leaked to manual grant deletion")


async def check_panel() -> None:
    from christmas.package.views import ChristmasView

    event = await Event.objects.acreate(name="Panel event", starts_at=timezone.now() + timedelta(days=1), enabled=True)
    ball = await make_ball("Panelland")
    reward = await Reward.objects.acreate(
        name="Collectible", reward_type=RewardType.GRANT_COLLECTIBLE, ball=ball, quantity=1
    )
    tier = await RewardTier.objects.acreate(event=event, threshold=1)
    await tier.rewards.aadd(reward)
    player = await Player.objects.acreate(discord_id=4001)

    data = await services.get_panel_data(event, player.pk)
    check(len(data.tiers) == 1, "expected one panel tier")
    check(data.tiers[0].summary == "1x Panelland", f"unexpected panel reward summary: {data.tiers[0].summary}")
    check(not data.history, "expected no panel history before the event starts")
    check(data.opens_in is not None, "expected a countdown before the event starts")
    check(data.day is None, "scheduled event should not have a day yet")
    check("opens soon" in data.status.lower(), f"unexpected pre-start status: {data.status}")

    panel_event = await services.get_panel_event()
    check(panel_event is not None and panel_event.pk == event.pk, "scheduled event was not returned by panel lookup")

    state = ChristmasState(cast(Any, None))
    await state.load(event)
    check(state.event_id == event.pk, "scheduled event was not loaded into state")
    check(not state.active, "scheduled event should not be active")

    view = ChristmasView(cast(Any, None), player.pk, data)
    if view._refresh_task is not None:
        view._refresh_task.cancel()
    view.stop()
    check("Calendar opens" in view.header_body.content, "panel header did not show the countdown")
    check("still wrapped" in view.content.content, "panel task page did not show the pre-start message")


async def check_history() -> None:
    now = timezone.now()
    event = await Event.objects.acreate(
        name="History event", starts_at=now, test_mode=True, day_length_seconds=60, enabled=True
    )
    task = await Task.objects.acreate(
        event=event, name="Catch three", task_type=TaskType.CATCH_ANY, goal_mode=GoalMode.AT_LEAST, target=3
    )
    player = await Player.objects.acreate(discord_id=5001)
    await Assignment.objects.acreate(
        event=event,
        player_id=player.pk,
        day=1,
        task=task,
        task_name=task.name,
        task_emoji=task.emoji,
        task_type=task.task_type,
        goal_mode=task.goal_mode,
        target=task.target,
        criteria=await services.build_criteria(task),
        progress=3,
        completed_at=now,
    )

    later = now + timedelta(seconds=60)
    data = await services.get_panel_data(event, player.pk, later)
    check(event.day_number(later) == 2, "history event is not on day two")
    check(len(data.history) == 1, f"expected one past day in panel history, got {len(data.history)}")
    check(data.history[0].day == 1 and data.history[0].completed, "past day completion was not recorded")
    check(data.history[0].progress == "3/3", f"unexpected past day progress: {data.history[0].progress}")


async def check_command_task() -> None:
    from christmas.package.cog import Christmas

    now = timezone.now()
    event = await Event.objects.acreate(
        name="Command event", starts_at=now, test_mode=True, day_length_seconds=60, enabled=True
    )
    task = await Task.objects.acreate(
        event=event,
        name="Use about",
        task_type=TaskType.COMMAND_USED,
        goal_mode=GoalMode.AT_LEAST,
        target=1,
        command_name="about",
    )
    player = await Player.objects.acreate(discord_id=6001)
    assignment = await services.record_action(
        event,
        services.Action(
            action_type=ActionType.COMMAND, player_id=player.pk, command_name="about", dedupe_key="command:6001"
        ),
        now,
    )
    check(assignment is not None and assignment.completed_at is not None, "using /about did not complete the task")
    check(assignment is not None and assignment.task_id == task.pk, "wrong task was assigned for the command check")
    check(hasattr(Christmas, "on_app_command_completion"), "missing app command completion listener")


async def check_boost() -> None:
    from christmas import boost

    now = timezone.now()
    event = await Event.objects.acreate(
        name="Boost event", starts_at=now, test_mode=True, day_length_seconds=60, enabled=True
    )
    ball = await make_ball("Boostland", rarity=1.0)
    await event.boosted_balls.acreate(ball=ball, multiplier=4.0)
    state = ChristmasState(None)
    state.event = event
    state.boost_weights = await services.boost_map(event)

    weights = state.boost_weights
    check(weights == {ball.pk: 4.0}, f"unexpected boost map: {weights}")
    original = boost._current_function()
    boost.install(state)
    check(boost.is_installed(state), "boost wrapper was not installed")
    installed = boost._current_function()
    check(installed is not original, "boost wrapper did not replace get_random")
    boost.uninstall(state)
    check(not boost.is_installed(state), "boost wrapper was not uninstalled")
    check(boost._current_function() is original, "original get_random was not restored")


def prepare() -> None:
    with connection.cursor() as cursor:
        cursor.execute("ATTACH DATABASE ':memory:' AS information_schema")
        cursor.execute("CREATE TABLE information_schema.tables (table_schema TEXT, table_name TEXT)")
    call_command("migrate", verbosity=0, interactive=False)
    call_command("migrate", "christmas", verbosity=0, interactive=False)
    if not BotSettings.objects.exists():
        BotSettings.objects.create()
    load_settings()


async def main() -> None:
    await check_seed()
    await check_progress()
    await check_finale()
    await check_finalize()
    await check_reward_multiple_collectibles()
    await check_finalize_dms()
    await check_admin_cascade_delete()
    await check_panel()
    await check_history()
    await check_command_task()
    await check_boost()
    if _failures:
        print(f"FAILED {len(_failures)}/{_checks} checks:")
        for failure in _failures:
            print(f"- {failure}")
        raise SystemExit(1)
    print(f"OK: {_checks} checks passed")


if __name__ == "__main__":
    prepare()
    asyncio.run(main())
