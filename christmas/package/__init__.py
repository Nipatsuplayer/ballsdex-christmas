from typing import TYPE_CHECKING

from .cog import Christmas
from .commands import ChristmasCommands

if TYPE_CHECKING:
    from ballsdex.core.bot import BallsDexBot

__all__ = ("Christmas", "ChristmasCommands", "setup")


async def setup(bot: "BallsDexBot") -> None:
    await bot.add_cog(Christmas(bot))
    await bot.add_cog(ChristmasCommands(bot))
