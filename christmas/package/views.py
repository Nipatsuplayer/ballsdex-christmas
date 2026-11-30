from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING

import discord
from discord.ui import ActionRow, Button, Section, Separator, TextDisplay

from ballsdex.core.discord import Container, LayoutView

from .. import config, services
from ..formatting import parse_colour, progress_bar

if TYPE_CHECKING:
    from ..state import ChristmasState

log = logging.getLogger(config.LOGGER_NAME)


class ChristmasView(LayoutView):
    """The Christmas-themed player panel."""

    def __init__(self, state: "ChristmasState", player_id: int, data: services.PanelData):
        super().__init__(timeout=config.PANEL_LIFETIME)
        self.state = state
        self.player_id = player_id
        self.data = data
        self.page = 0
        self._expires_at = time.monotonic() + config.PANEL_LIFETIME

        self.container = Container()
        self.add_item(self.container)

        self.previous_button = Button(label="Back", emoji="\N{SNOWMAN}", style=discord.ButtonStyle.secondary)
        self.previous_button.callback = self._previous  # type: ignore[method-assign]
        self.refresh_button = Button(label="Refresh", style=discord.ButtonStyle.success, emoji="\N{CHRISTMAS TREE}")
        self.refresh_button.callback = self._refresh_panel  # type: ignore[method-assign]
        self.next_button = Button(label="Next", emoji="\N{PARTY POPPER}", style=discord.ButtonStyle.secondary)
        self.next_button.callback = self._next  # type: ignore[method-assign]

        self.header_title = TextDisplay("")
        self.header_body = TextDisplay("")
        self.header = Section(self.header_title, self.header_body, accessory=self.refresh_button)
        self.content = TextDisplay("")
        self.footer = TextDisplay("")
        self.controls = ActionRow(self.previous_button, self.next_button)

        self._build()
        self._refresh_task = asyncio.create_task(self._auto_refresh(), name="christmas-panel-refresh")

    @property
    def page_count(self) -> int:
        return 3

    def _header(self) -> list[str]:
        data = self.data
        lines = [f"-# \N{SNOWFLAKE} {data.status}"]
        if data.event.description:
            lines.append(f"\N{BELL} {data.event.description}")
        if data.opens_in is not None:
            lines.append(
                f"\N{CHRISTMAS TREE} **Calendar opens** "
                f"{discord.utils.format_dt(data.event.starts_at, style='R')} \N{SNOWFLAKE}"
            )
        if data.day is not None and data.deadline is not None:
            lines.append(
                f"\N{SNOWFLAKE} **Day {data.day}/{config.TOTAL_DAYS}** \N{MIDDLE DOT} ends "
                f"{discord.utils.format_dt(data.deadline, style='R')}"
            )
        progress = progress_bar(data.completed_count / config.TOTAL_DAYS * 100)
        lines.append(f"\N{CHRISTMAS TREE} `{progress}` **{data.completed_count}/{config.TOTAL_DAYS} tasks complete**")
        return lines

    def _task_page(self) -> list[str]:
        data = self.data
        assignment = data.assignment
        lines = ["## \N{WRAPPED PRESENT} Today's task \N{WRAPPED PRESENT}"]
        if data.opens_in is not None:
            lines.append(
                "\N{CHRISTMAS TREE} The advent calendar is still wrapped. "
                f"Come back {discord.utils.format_dt(data.event.starts_at, style='R')}!"
            )
            lines.append("\N{WRAPPED PRESENT} Your first task will appear here when the calendar opens.")
            return lines
        if assignment is None:
            lines.append("\N{HOURGLASS} No task is available for today yet.")
            return lines

        lines.append(f"{assignment.task_emoji} **{assignment.task_name}**")
        if assignment.task_description:
            lines.append(assignment.task_description)
        if assignment.is_finale:
            lines.append(
                "\N{WARNING SIGN} Any catch today fails this task. "
                "It completes automatically at the end of the day if you stay safe."
            )
        elif assignment.goal_mode == "at_most":
            lines.append(
                f"\N{WARNING SIGN} {services.assignment_progress_text(assignment)}. "
                "It completes automatically at the end of the day if you stay within the limit."
            )
        else:
            lines.append(
                f"`{progress_bar(services.assignment_percent(assignment))}` "
                f"{services.assignment_progress_text(assignment)}"
            )
        status_emoji = (
            "\N{WHITE HEAVY CHECK MARK}"
            if assignment.completed_at is not None
            else "\N{CROSS MARK}"
            if assignment.failed_at is not None
            else "\N{SPARKLES}"
        )
        lines.append(f"{status_emoji} Task status: **{assignment.status}**")
        if data.next_threshold is not None:
            lines.append(f"\N{BELL} Next reward milestone: **{data.next_threshold} tasks**")
        else:
            lines.append("\N{PARTY POPPER} You have unlocked every reward milestone.")
        return lines

    def _rewards_page(self) -> list[str]:
        data = self.data
        lines = ["## \N{SPARKLES} Reward milestones \N{SPARKLES}"]
        lines.append("\N{WRAPPED PRESENT} Rewards are delivered automatically when the event ends.")
        lines.append("")
        for tier in data.tiers:
            icon = "\N{WHITE HEAVY CHECK MARK}" if tier.unlocked else "\N{LOCK}"
            granted = " \N{PARTY POPPER}" if tier.granted else ""
            lines.append(f"{icon} **{tier.threshold} tasks** \N{MIDDLE DOT} {tier.label}{granted}")
            lines.append(f"-# {tier.summary}")
        return lines

    def _history_page(self) -> list[str]:
        data = self.data
        lines = ["## \N{SNOWFLAKE} Advent diary \N{SNOWFLAKE}"]
        lines.append("\N{SNOWMAN} Tasks from previous days and how you completed them.")
        lines.append("")
        if not data.history:
            lines.append("\N{HOURGLASS} No previous days yet. Check back tomorrow!")
            return lines
        for entry in data.history:
            icon = (
                "\N{WHITE HEAVY CHECK MARK}"
                if entry.completed
                else "\N{CROSS MARK}"
                if entry.failed
                else "\N{HOURGLASS}"
            )
            lines.append(
                f"{icon} `Day {entry.day:02}` {entry.emoji} **{entry.name}** "
                f"\N{MIDDLE DOT} {entry.progress} \N{MIDDLE DOT} {entry.status}"
            )
        lines.append("")
        lines.append(f"-# \N{CHRISTMAS TREE} Showing the last {len(data.history)} days")
        return lines

    def _build(self) -> None:
        self.page = max(0, min(self.page, self.page_count - 1))
        self.container.accent_colour = parse_colour(self.data.event.accent_color)
        self.container.clear_items()
        self.header_title.content = f"# \N{SNOWFLAKE} {self.data.event.emoji} {self.data.event.name} \N{SNOWFLAKE}"
        self.header_body.content = "\n".join(self._header())
        pages = (self._task_page, self._rewards_page, self._history_page)
        self.content.content = "\n".join(pages[self.page]())
        self.footer.content = (
            f"-# \N{CHRISTMAS TREE} Page {self.page + 1}/{self.page_count} "
            f"\N{MIDDLE DOT} \N{SNOWFLAKE} Refreshes every {config.PANEL_REFRESH_SECONDS}s"
        )
        self.container.add_item(self.header)
        self.container.add_item(Separator(visible=True, spacing=discord.SeparatorSpacing.small))
        self.container.add_item(self.content)
        self.container.add_item(Separator(visible=True, spacing=discord.SeparatorSpacing.small))
        self.container.add_item(self.footer)
        self.container.add_item(self.controls)
        self.previous_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.page_count - 1

    async def _reload(self) -> None:
        event = self.state.event
        if event is None:
            event = await services.get_panel_event()
        if event is None:
            return
        self.data = await services.get_panel_data(event, self.player_id)

    async def _handle_expired(self, interaction: discord.Interaction) -> None:
        self._disable()
        self.stop()
        with contextlib.suppress(discord.HTTPException, discord.InteractionResponded):
            await interaction.response.send_message(
                "\N{HOURGLASS} This panel has expired. Use /christmas to open a new one.", ephemeral=True
            )
        with contextlib.suppress(discord.HTTPException):
            if self.original_message is not None:
                await self.original_message.edit(view=self)

    async def _previous(self, interaction: discord.Interaction) -> None:
        if self._expired():
            await self._handle_expired(interaction)
            return
        if self.page <= 0:
            await interaction.response.defer()
            return
        self.page -= 1
        self._build()
        await interaction.response.edit_message(view=self)

    async def _next(self, interaction: discord.Interaction) -> None:
        if self._expired():
            await self._handle_expired(interaction)
            return
        if self.page >= self.page_count - 1:
            await interaction.response.defer()
            return
        self.page += 1
        self._build()
        await interaction.response.edit_message(view=self)

    async def _refresh_panel(self, interaction: discord.Interaction) -> None:
        if self._expired():
            await self._handle_expired(interaction)
            return
        await self._reload()
        self._build()
        await interaction.response.edit_message(view=self)

    def _expired(self) -> bool:
        return time.monotonic() >= self._expires_at

    def _disable(self) -> None:
        for item in self.walk_children():
            if hasattr(item, "disabled"):
                item.disabled = True  # type: ignore[attr-defined]

    async def _auto_refresh(self) -> None:
        try:
            while not self.is_finished():
                await asyncio.sleep(config.PANEL_REFRESH_SECONDS)
                if self.is_finished():
                    break
                if self._expired():
                    self._disable()
                    with contextlib.suppress(discord.HTTPException):
                        if self.original_message is not None:
                            await self.original_message.edit(view=self)
                    self.stop()
                    break
                if self.original_message is None:
                    continue
                await self._reload()
                self._build()
                try:
                    await self.original_message.edit(view=self)
                except discord.NotFound:
                    break
                except discord.HTTPException as error:
                    if error.status in (401, 403, 404):
                        self._disable()
                        self.stop()
                        break
                    log.debug("Could not refresh a Christmas panel.", exc_info=True)
        except asyncio.CancelledError:
            raise

    async def on_timeout(self) -> None:
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._refresh_task
            self._refresh_task = None
        try:
            await super().on_timeout()
        except discord.HTTPException as error:
            if error.status not in (401, 403, 404):
                log.debug("Could not disable a Christmas panel on timeout.", exc_info=True)


__all__ = ("ChristmasView",)
