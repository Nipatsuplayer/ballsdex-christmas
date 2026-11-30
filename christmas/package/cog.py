from __future__ import annotations

import asyncio
import contextlib
import logging
import weakref
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
from discord import app_commands
from discord.ext import commands
from django.db import DatabaseError
from django.db.models.signals import post_save
from django.utils import timezone

from bd_models.models import Friendship, Player

from .. import boost, config, services
from ..models import ActionType, Event
from ..state import ChristmasState

if TYPE_CHECKING:
    from ballsdex.core.bot import BallsDexBot
    from ballsdex.core.events import BallCaughtEvent, BallGivenEvent, BallSpawnedEvent, TradeCompletedEvent

log = logging.getLogger(config.LOGGER_NAME)

_bot_ref: weakref.ReferenceType["BallsDexBot"] | None = None


def _when(moment: datetime) -> str:
    stamp = f"{moment:%Y-%m-%d %H:%M} UTC"
    if not config.SCHEDULE_TIMEZONE:
        return stamp
    try:
        local = moment.astimezone(ZoneInfo(config.SCHEDULE_TIMEZONE))
    except (ZoneInfoNotFoundError, ValueError):
        return stamp
    return f"{stamp} ({local:%Y-%m-%d %H:%M %Z})"


async def _friendship_saved(sender, instance: Friendship, created: bool, **kwargs) -> None:
    if not created or _bot_ref is None:
        return
    bot = _bot_ref()
    if bot is None:
        return
    cog = bot.get_cog("Christmas")
    state: ChristmasState | None = getattr(cog, "state", None)
    if state is None or state.event is None or not state.active:
        return
    await services.record_action(
        state.event,
        services.Action(
            action_type=ActionType.FRIEND,
            player_id=instance.player1_id,
            other_player_id=instance.player2_id,
            dedupe_key=f"friend:{instance.pk}",
        ),
    )


class Christmas(commands.Cog):
    """Automatic Christmas advent calendar."""

    def __init__(self, bot: "BallsDexBot"):
        self.bot = bot
        self.state = ChristmasState(bot)
        self._task: asyncio.Task | None = None
        self._db_error_logged = False
        self._last_event_id: int | None = None
        self._last_day: int | None = None
        self._mode: str | None = None
        global _bot_ref
        _bot_ref = weakref.ref(bot)

    async def cog_load(self) -> None:
        post_save.connect(
            _friendship_saved, sender=Friendship, dispatch_uid="ballsdex-christmas.friendship", weak=False
        )
        self._task = asyncio.create_task(self._run(), name="christmas-advent")
        log.info("Christmas advent package loaded, waiting for the admin panel settings.")

    async def cog_unload(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        post_save.disconnect(sender=Friendship, dispatch_uid="ballsdex-christmas.friendship")
        self._deactivate()
        global _bot_ref
        _bot_ref = None

    async def _run(self) -> None:
        while True:
            try:
                delay = await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Error in the Christmas advent task.")
                delay = float(config.SETTINGS_POLL_INTERVAL)
            await asyncio.sleep(delay)

    async def _tick(self) -> float:
        try:
            event = await Event.objects.filter(enabled=True).order_by("-created_at", "-pk").afirst()
        except DatabaseError:
            if not self._db_error_logged:
                log.error(
                    "Cannot read the Christmas event settings, did you run "
                    "'uv run python admin_panel/manage.py migrate christmas'?",
                    exc_info=True,
                )
                self._db_error_logged = True
            return float(config.SETTINGS_POLL_INTERVAL)
        self._db_error_logged = False

        if event is None:
            self._deactivate()
            self._set_mode("no event")
            return float(config.SETTINGS_POLL_INTERVAL)
        if event.finalized_at is not None:
            await self.state.load(event)
            boost.uninstall(self.state)
            self._set_mode("finished", event)
            return float(config.SETTINGS_POLL_INTERVAL)

        now = timezone.now()
        natural = event.natural_day(now)
        if natural is not None and natural > config.TOTAL_DAYS:
            await self._finish(event)
            return float(config.SETTINGS_POLL_INTERVAL)

        await self.state.load(event)
        day = event.day_number(now)
        if day is None:
            boost.uninstall(self.state)
            self._set_mode("scheduled" if natural is None else "outside the event", event)
            boundary = event.next_boundary(now)
            return max(
                0.5, min(float(config.SETTINGS_POLL_INTERVAL), (boundary - now).total_seconds() if boundary else 1e9)
            )

        await services.settle_past_days(event, day, now)
        if day == config.TOTAL_DAYS:
            await services.ensure_finale_assignments(event)

        if self._last_event_id != event.pk or self._last_day != day:
            self._last_event_id = event.pk
            self._last_day = day
            log.info(
                "Christmas event %r is ACTIVE on day %s/%s. It ends %s.",
                event.name,
                day,
                config.TOTAL_DAYS,
                _when(event.end_at),
            )
        self._set_mode("active", event)

        if self.state.boost_weights:
            boost.ensure(self.state)
        else:
            boost.uninstall(self.state)

        boundary = event.next_boundary(now)
        delays = [float(config.SETTINGS_POLL_INTERVAL)]
        if boundary is not None:
            delays.append(max(0.5, (boundary - now).total_seconds()))
        return max(0.5, min(delays))

    async def _finish(self, event: Event) -> None:
        changed = await services.finalize_event(event, bot=self.bot)
        boost.uninstall(self.state)
        self.state.clear()
        self._last_event_id = None
        self._last_day = None
        if changed:
            log.info("Christmas event %r finished; rewards were granted.", event.name)
        self._set_mode("finished", event)

    def _deactivate(self) -> None:
        boost.uninstall(self.state)
        self.state.clear()
        self._last_event_id = None
        self._last_day = None

    def _set_mode(self, mode: str, event: Event | None = None) -> None:
        if mode == self._mode:
            return
        self._mode = mode
        if mode == "no event":
            log.info("No enabled Christmas event was found; the advent calendar is idle.")
        elif mode == "finished" and event is not None:
            log.info("Christmas event %r is finished.", event.name)
        elif mode == "scheduled" and event is not None:
            log.info("Christmas event %r is scheduled to start at %s.", event.name, _when(event.starts_at))
        elif mode == "outside the event" and event is not None:
            log.info("Christmas event %r is enabled but outside its scheduled days.", event.name)

    @commands.Cog.listener()
    async def on_ballsdex_ball_spawned(self, event: "BallSpawnedEvent") -> None:
        christmas = self.state.event
        if christmas is None or not self.state.active or not event.dropped:
            return
        instance = event.view.ballinstance
        dropper_id = getattr(event.view, "og_id", None)
        if instance is None or dropper_id is None:
            return
        player = await Player.objects.aget_or_none(discord_id=dropper_id)
        if player is None:
            return
        await services.record_action(
            christmas,
            services.Action(
                action_type=ActionType.DROP,
                player_id=player.pk,
                ball_id=instance.ball_id,
                ball_instance_id=instance.pk,
                dropped=True,
                dedupe_key=f"drop:{instance.pk}:{christmas.day_number()}",
            ),
        )

    @commands.Cog.listener()
    async def on_ballsdex_ball_caught(self, event: "BallCaughtEvent") -> None:
        christmas = self.state.event
        if christmas is None or not self.state.active:
            return
        instance = event.ball_instance
        await services.record_action(
            christmas,
            services.Action(
                action_type=ActionType.CATCH,
                player_id=event.player.pk,
                ball_id=instance.ball_id,
                special_id=instance.special_id,
                guild_id=event.guild.id if event.guild else None,
                ball_instance_id=instance.pk,
                dropped=event.dropped,
                dedupe_key=f"catch:{instance.pk}",
            ),
        )

    @commands.Cog.listener()
    async def on_ballsdex_trade_completed(self, event: "TradeCompletedEvent") -> None:
        christmas = self.state.event
        if christmas is None or not self.state.active:
            return
        for player, suffix in ((event.trader1.player, "first"), (event.trader2.player, "second")):
            await services.record_action(
                christmas,
                services.Action(
                    action_type=ActionType.TRADE,
                    player_id=player.pk,
                    other_player_id=(event.trader2.player.pk if suffix == "first" else event.trader1.player.pk),
                    trade_id=event.trade.pk,
                    dedupe_key=f"trade:{event.trade.pk}:{suffix}",
                ),
            )

    @commands.Cog.listener()
    async def on_ballsdex_ball_given(self, event: "BallGivenEvent") -> None:
        christmas = self.state.event
        if christmas is None or not self.state.active or not event.ball_instances:
            return
        first = event.ball_instances[0]
        await services.record_action(
            christmas,
            services.Action(
                action_type=ActionType.DONATION,
                player_id=event.sender.pk,
                other_player_id=event.recipient.pk,
                ball_id=first.ball_id,
                special_id=first.special_id,
                trade_id=event.trade.pk,
                quantity=max(1, len(event.ball_instances)),
                dedupe_key=f"given:{event.trade.pk}",
            ),
        )

    @commands.Cog.listener()
    async def on_command_completion(self, ctx: commands.Context["BallsDexBot"]) -> None:
        christmas = self.state.event
        if christmas is None or not self.state.active or ctx.command is None:
            return
        full_name = f"{ctx.command.full_parent_name} {ctx.command.name}".strip()
        player = await Player.objects.aget_or_none(discord_id=ctx.author.id)
        if player is None:
            return
        invocation_id = (
            ctx.interaction.id if ctx.interaction is not None else (ctx.message.id if ctx.message is not None else 0)
        )
        await services.record_action(
            christmas,
            services.Action(
                action_type=ActionType.COMMAND,
                player_id=player.pk,
                command_name=full_name,
                dedupe_key=f"command:{invocation_id}",
            ),
        )

    @commands.Cog.listener()
    async def on_app_command_completion(
        self, interaction: discord.Interaction["BallsDexBot"], command: app_commands.Command
    ) -> None:
        christmas = self.state.event
        if christmas is None or not self.state.active:
            return
        player = await Player.objects.aget_or_none(discord_id=interaction.user.id)
        if player is None:
            return
        await services.record_action(
            christmas,
            services.Action(
                action_type=ActionType.COMMAND,
                player_id=player.pk,
                command_name=command.qualified_name,
                dedupe_key=f"command:{interaction.id}",
            ),
        )


__all__ = ("Christmas",)
