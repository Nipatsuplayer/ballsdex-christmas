from __future__ import annotations

import discord


def progress_bar(percent: float, length: int = 10) -> str:
    filled = max(0, min(length, round(length * percent / 100)))
    return "\N{FULL BLOCK}" * filled + "\N{LIGHT SHADE}" * (length - filled)


def parse_colour(value: str) -> discord.Colour:
    try:
        return discord.Colour.from_str(value)
    except ValueError:
        return discord.Colour.from_str("#C62828")
