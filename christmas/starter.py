from __future__ import annotations

from django.db import transaction

from . import config
from .models import Event, GoalMode, RewardTier, Task, TaskType

STARTER_TASKS: tuple[dict[str, object], ...] = (
    {
        "name": "Catch 5 collectibles",
        "description": "Catch any five collectibles during the day.",
        "emoji": "\N{DIRECT HIT}",
        "task_type": TaskType.CATCH_ANY,
        "goal_mode": GoalMode.AT_LEAST,
        "target": 5,
    },
    {
        "name": "Catch 10 or less collectibles",
        "description": "Stay at ten catches or fewer. The eleventh catch fails the task for that day.",
        "emoji": "\N{SNOWFLAKE}",
        "task_type": TaskType.CATCH_ANY,
        "goal_mode": GoalMode.AT_MOST,
        "target": 10,
    },
    {
        "name": "Trade once",
        "description": "Complete one trade with another player.",
        "emoji": "\N{LEFT RIGHT ARROW}",
        "task_type": TaskType.TRADES,
        "goal_mode": GoalMode.AT_LEAST,
        "target": 1,
    },
    {
        "name": "Drop one skin",
        "description": "Drop one of your collectibles into the wild.",
        "emoji": "\N{LABEL}",
        "task_type": TaskType.DROP,
        "goal_mode": GoalMode.AT_LEAST,
        "target": 1,
    },
    {
        "name": "Add new friend",
        "description": "Send a friend request that gets accepted.",
        "emoji": "\N{SPARKLES}",
        "task_type": TaskType.ADD_FRIEND,
        "goal_mode": GoalMode.AT_LEAST,
        "target": 1,
    },
)

FINALE_TASK: dict[str, object] = {
    "name": "A quiet Christmas Eve",
    "description": "Do not catch any collectibles today. Spend time with family :)",
    "emoji": "\N{CHRISTMAS TREE}",
    "task_type": TaskType.CATCH_ANY,
    "goal_mode": GoalMode.AT_MOST,
    "target": 0,
    "is_finale": True,
    "enabled": True,
    "weight": 1,
}

TIER_LABELS: dict[int, str] = {
    1: "First snowfall",
    5: "Five tasks",
    10: "Ten tasks",
    15: "Fifteen tasks",
    20: "Twenty tasks",
    22: "Nearly there",
    config.TOTAL_DAYS: "All tasks \N{CHRISTMAS TREE}",
}


def seed_starter_tasks(event: Event) -> tuple[int, int]:
    """Create the five starter tasks, the shared finale and the empty reward tiers."""
    tasks = 0
    tiers = 0
    with transaction.atomic():
        for defaults in STARTER_TASKS:
            _, created = Task.objects.get_or_create(event=event, name=str(defaults["name"]), defaults=dict(defaults))
            tasks += int(created)

        finale_defaults = dict(FINALE_TASK)
        finale_name = str(finale_defaults.pop("name"))
        _, final_created = Task.objects.update_or_create(
            event=event, is_finale=True, defaults={"name": finale_name, **finale_defaults}
        )
        tasks += int(final_created)

        for threshold, label in TIER_LABELS.items():
            _, created = RewardTier.objects.get_or_create(event=event, threshold=threshold, defaults={"label": label})
            tiers += int(created)
    return tasks, tiers
