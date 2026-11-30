from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from django.db import DatabaseError

from . import config, services
from .models import Event, Task

if TYPE_CHECKING:
    from ballsdex.core.bot import BallsDexBot

log = logging.getLogger(config.LOGGER_NAME)


class ChristmasState:
    """In-memory snapshot of the configured event, used by listeners and the panel."""

    def __init__(self, bot: "BallsDexBot | None"):
        self.bot = bot
        self.event: Event | None = None
        self.task_count = 0
        self.finale_ready = False
        self.boost_weights: dict[int, float] = {}
        self.lock = asyncio.Lock()
        self.patch_token: object | None = None
        self.patch_installed = False
        self.boost_original = None
        self._db_error_logged = False

    @property
    def active(self) -> bool:
        return self.event is not None and self.event.is_active()

    @property
    def event_id(self) -> int | None:
        return self.event.pk if self.event else None

    def clear(self) -> None:
        self.event = None
        self.task_count = 0
        self.finale_ready = False
        self.boost_weights = {}

    async def load(self, event: Event) -> None:
        async with self.lock:
            try:
                self.task_count = await Task.objects.filter(event=event, enabled=True, is_finale=False).acount()
                self.finale_ready = await Task.objects.filter(event=event, enabled=True, is_finale=True).aexists()
                self.boost_weights = await services.boost_map(event)
            except DatabaseError:
                if not self._db_error_logged:
                    log.exception("Could not load the Christmas event settings, are the migrations applied?")
                    self._db_error_logged = True
                return
            self._db_error_logged = False
            self.event = event
            log.debug(
                "Loaded Christmas event %r with %s pool task(s), finale=%s.",
                event.name,
                self.task_count,
                self.finale_ready,
            )
