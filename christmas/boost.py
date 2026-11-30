"""Temporary spawn-weight patch for the Christmas boosted collectibles."""

from __future__ import annotations

import logging
import random
from typing import TYPE_CHECKING, Any

from ballsdex.packages.countryballs.countryball import BallSpawnView
from bd_models.models import balls

from . import config

if TYPE_CHECKING:
    from ballsdex.core.bot import BallsDexBot

    from .state import ChristmasState

log = logging.getLogger(config.LOGGER_NAME)


def _function(value: Any) -> Any:
    return getattr(value, "__func__", value)


def _find_our_wrapper(func: Any, token: object | None) -> Any | None:
    seen: set[int] = set()
    while func is not None and id(func) not in seen:
        seen.add(id(func))
        if token is not None and getattr(func, "_christmas_token", None) is token:
            return func
        nxt = getattr(func, "_christmas_original", None) or getattr(func, "_anniversary_original", None)
        if nxt is None:
            return None
        func = _function(nxt)
    return None


def _current_function() -> Any:
    return _function(BallSpawnView.__dict__["get_random"])


def _strip_christmas_wrappers(func: Any) -> Any:
    seen: set[int] = set()
    while id(func) not in seen:
        seen.add(id(func))
        original = getattr(func, "_christmas_original", None)
        if original is None:
            return func
        func = _function(original)
    return func


def is_installed(state: "ChristmasState") -> bool:
    if not state.patch_installed:
        return False
    return _find_our_wrapper(_current_function(), state.patch_token) is not None


async def pick_boosted(bot: "BallsDexBot", weights: dict[int, float]) -> BallSpawnView:
    population = [ball for ball in balls.values() if ball.enabled]
    if not population:
        raise RuntimeError("No collectible to spawn")

    values: list[float] = []
    for ball in population:
        weight = max(0.0, float(ball.rarity))
        if ball.pk in weights:
            weight *= max(1.0, weights[ball.pk])
        values.append(weight)
    if not any(values):
        log.warning("All collectibles have a rarity of 0, ignoring the Christmas spawn boost.")
        return BallSpawnView(bot, random.choice(population))
    return BallSpawnView(bot, random.choices(population=population, weights=values, k=1)[0])


def install(state: "ChristmasState") -> None:
    if is_installed(state):
        return

    original = _strip_christmas_wrappers(_current_function())
    token = object()

    async def get_random(cls, bot):
        if state.patch_token is token and state.active and state.boost_weights:
            return await pick_boosted(bot, state.boost_weights)
        return await original(cls, bot)

    setattr(get_random, "_christmas_token", token)
    setattr(get_random, "_christmas_original", original)
    BallSpawnView.get_random = classmethod(get_random)  # type: ignore[assignment]
    state.boost_original = original
    state.patch_token = token
    state.patch_installed = True
    log.info("Christmas spawn boost installed for %s collectible(s).", len(state.boost_weights))


def uninstall(state: "ChristmasState") -> None:
    if not state.patch_installed:
        return

    token = state.patch_token
    current = _current_function()
    state.patch_token = None
    if _find_our_wrapper(current, token) is current or getattr(current, "_christmas_token", None) is token:
        if state.boost_original is not None:
            setattr(BallSpawnView, "get_random", classmethod(state.boost_original))
    state.patch_installed = False
    state.boost_original = None
    log.info("Christmas spawn boost removed.")


def ensure(state: "ChristmasState") -> None:
    if not state.patch_installed or not is_installed(state):
        install(state)
