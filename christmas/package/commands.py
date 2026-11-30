from __future__ import annotations

import logging
from typing import TYPE_CHECKING, cast

import discord
from discord.ext import commands

from ballsdex.core.utils.checks import get_user_for_check, is_staff
from bd_models.models import GuildConfig, Player

from .. import config, services
from .views import ChristmasView

if TYPE_CHECKING:
    from ballsdex.core.bot import BallsDexBot
    from users.models import User

    from ..state import ChristmasState

log = logging.getLogger(config.LOGGER_NAME)

EVENT_COG = "Christmas"
NO_EVENT = (
    "No Christmas event is configured yet. An administrator can create one in the "
    "Django admin panel under **Christmas event**."
)
NOT_ACTIVE = "The Christmas event is not active on a valid day right now."


async def is_bot_staff(bot: "BallsDexBot", user: discord.abc.User) -> bool:
    staff: "bool | User" = await get_user_for_check(bot, user)
    return staff is True or (staff is not False and staff.is_staff)


class ChristmasCommands(commands.Cog):
    """Player panel and staff test controls for the Christmas advent calendar."""

    def __init__(self, bot: "BallsDexBot"):
        self.bot = bot

    async def cog_load(self) -> None:
        guilds = [
            discord.Object(id=guild_id)
            async for guild_id in GuildConfig.objects.filter(admin_command_synced=True).values_list(
                "guild_id", flat=True
            )
        ]
        for guild in guilds:
            try:
                registered = await self.bot.tree.fetch_commands(guild=guild)
                if not any(command.name == "christmas" for command in registered):
                    continue
                await self.bot.tree.sync(guild=guild)
            except discord.HTTPException:
                log.exception("Could not clean up legacy Christmas slash commands in guild %s.", guild.id)

    @property
    def state(self) -> "ChristmasState | None":
        return cast("ChristmasState | None", getattr(self.bot.get_cog(EVENT_COG), "state", None))

    async def _event(self, ctx: commands.Context["BallsDexBot"], *, active: bool = False):
        state = self.state
        event = state.event if state is not None else None
        if event is None:
            event = await services.get_panel_event()
        if state is None or event is None:
            await ctx.send(NO_EVENT, ephemeral=ctx.interaction is not None)
            return None, None
        if active and not event.is_active():
            await ctx.send(NOT_ACTIVE, ephemeral=True)
            return None, None
        return state, event

    async def _player(self, user: discord.abc.User) -> Player | None:
        return await Player.objects.aget_or_none(discord_id=user.id)

    async def _admin_allowed(self, ctx: commands.Context["BallsDexBot"]) -> bool:
        if ctx.guild is None:
            await ctx.send("\N{HOURGLASS} Christmas admin commands can only be used in a server.", ephemeral=True)
            return False
        if not await is_staff().predicate(ctx):
            await ctx.send("\N{LOCK} You need bot staff permissions to use Christmas admin commands.", ephemeral=True)
            return False
        return True

    @commands.hybrid_group(name="christmas")
    async def christmas(self, ctx: commands.Context["BallsDexBot"]) -> None:
        """Show your Christmas advent calendar."""
        await self._panel(ctx)

    christmas.invoke_without_command = True

    @christmas.command(name="panel")
    async def christmas_panel(self, ctx: commands.Context["BallsDexBot"]) -> None:
        """Show your Christmas advent calendar."""
        await self._panel(ctx)

    async def _panel(self, ctx: commands.Context["BallsDexBot"]) -> None:
        if ctx.interaction is not None:
            await ctx.defer(ephemeral=True)
        else:
            await ctx.defer()
        state, event = await self._event(ctx)
        if state is None or event is None:
            return
        player = await self._player(ctx.author)
        if player is None:
            await ctx.send("You do not have a BallsDex profile yet.", ephemeral=True)
            return
        data = await services.get_panel_data(event, player.pk)
        view = ChristmasView(state, player.pk, data)
        view.restrict_author(ctx.author.id)
        message = await ctx.send(view=view, ephemeral=ctx.interaction is not None)
        view.original_message = message

    @christmas.command(name="setup", with_app_command=False)
    async def christmas_setup(self, ctx: commands.Context["BallsDexBot"]) -> None:
        """Create the starter tasks, finale and reward tiers if they are missing."""
        if not await self._admin_allowed(ctx):
            return
        await self._setup(ctx)

    async def _setup(self, ctx: commands.Context["BallsDexBot"]) -> None:
        state, event = await self._event(ctx)
        if event is None or state is None:
            return
        tasks, tiers = await services.seed(event)
        await state.load(event)
        await ctx.send(
            f"Seeded {tasks} task(s) and {tiers} reward tier(s). "
            "Edit them in the Django admin panel to configure rewards and weights.",
            ephemeral=True,
        )

    @christmas.command(name="day", with_app_command=False)
    async def christmas_day(self, ctx: commands.Context["BallsDexBot"], day: int) -> None:
        """Jump to a specific advent day, 1 through 24."""
        if not await self._admin_allowed(ctx):
            return
        await self._day(ctx, day)

    async def _day(self, ctx: commands.Context["BallsDexBot"], day: int) -> None:
        state, event = await self._event(ctx)
        if event is None or state is None:
            return
        if not 1 <= day <= config.TOTAL_DAYS:
            await ctx.send(f"Choose a day between 1 and {config.TOTAL_DAYS}.", ephemeral=True)
            return
        await services.set_day(event, day)
        await state.load(event)
        await ctx.send(f"Christmas event is now on day {day}.", ephemeral=True)

    @christmas.command(name="next", with_app_command=False)
    async def christmas_next(self, ctx: commands.Context["BallsDexBot"]) -> None:
        """Advance the event by one day."""
        if not await self._admin_allowed(ctx):
            return
        await self._next(ctx)

    async def _next(self, ctx: commands.Context["BallsDexBot"]) -> None:
        state, event = await self._event(ctx)
        if event is None or state is None:
            return
        offset = await services.advance_day(event, 1)
        await state.load(event)
        await ctx.send(f"Day offset is now {offset:+d}.", ephemeral=True)

    @christmas.command(name="complete", with_app_command=False)
    async def christmas_complete(
        self, ctx: commands.Context["BallsDexBot"], target: discord.User | None = None
    ) -> None:
        """Force-complete the current task for a player."""
        if not await self._admin_allowed(ctx):
            return
        await self._complete(ctx, target)

    async def _complete(self, ctx: commands.Context["BallsDexBot"], target: discord.User | None) -> None:
        state, event = await self._event(ctx, active=True)
        if event is None or state is None:
            return
        user = target or ctx.author
        player = await self._player(user)
        if player is None:
            await ctx.send("That user does not have a BallsDex profile.", ephemeral=True)
            return
        assignment = await services.force_complete(event, player.pk)
        if assignment is None or assignment.task_id is None:
            await ctx.send("There is no task to complete for that player today.", ephemeral=True)
            return
        await ctx.send(f"Completed day {assignment.day} for {user.mention}.", ephemeral=True)

    @christmas.command(name="fail", with_app_command=False)
    async def christmas_fail(self, ctx: commands.Context["BallsDexBot"], target: discord.User | None = None) -> None:
        """Force-fail the current task for a player."""
        if not await self._admin_allowed(ctx):
            return
        await self._fail(ctx, target)

    async def _fail(self, ctx: commands.Context["BallsDexBot"], target: discord.User | None) -> None:
        state, event = await self._event(ctx, active=True)
        if event is None or state is None:
            return
        user = target or ctx.author
        player = await self._player(user)
        if player is None:
            await ctx.send("That user does not have a BallsDex profile.", ephemeral=True)
            return
        assignment = await services.force_fail(event, player.pk)
        if assignment is None or assignment.task_id is None:
            await ctx.send("There is no task to fail for that player today.", ephemeral=True)
            return
        await ctx.send(f"Failed day {assignment.day} for {user.mention}.", ephemeral=True)

    @christmas.command(name="reset", with_app_command=False)
    async def christmas_reset(self, ctx: commands.Context["BallsDexBot"], target: discord.User | None = None) -> None:
        """Delete a player's Christmas assignments and rewards."""
        if not await self._admin_allowed(ctx):
            return
        await self._reset(ctx, target)

    async def _reset(self, ctx: commands.Context["BallsDexBot"], target: discord.User | None) -> None:
        state, event = await self._event(ctx)
        if event is None or state is None:
            return
        user = target or ctx.author
        player = await self._player(user)
        if player is None:
            await ctx.send("That user does not have a BallsDex profile.", ephemeral=True)
            return
        await services.reset_user(event, player.pk)
        await ctx.send(f"Reset {user.mention}'s Christmas progress.", ephemeral=True)

    @christmas.command(name="finalize", with_app_command=False)
    async def christmas_finalize(self, ctx: commands.Context["BallsDexBot"]) -> None:
        """End the event now and grant all unlocked reward tiers."""
        if not await self._admin_allowed(ctx):
            return
        await self._finalize(ctx)

    async def _finalize(self, ctx: commands.Context["BallsDexBot"]) -> None:
        state, event = await self._event(ctx)
        if event is None or state is None:
            return
        if event.finalized_at is not None:
            await ctx.send("This Christmas event is already finalized.", ephemeral=True)
            return
        await ctx.defer(ephemeral=True)
        changed = await services.finalize_event(event, bot=self.bot)
        if changed:
            state.clear()
        await ctx.send(
            "Christmas event finalized and rewards granted." if changed else "Nothing was finalized.", ephemeral=True
        )


__all__ = ("ChristmasCommands", "is_bot_staff")
