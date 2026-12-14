"""The three permission tiers shared by the sandbox and the terminal scanner."""
from __future__ import annotations

from enum import Enum


class Tier(str, Enum):
    GREEN = "green"    # auto-run: reads, listings, `git status`
    YELLOW = "yellow"  # logged auto-run: create/edit inside the sandbox
    RED = "red"        # always ask: deletes, outside-sandbox access, admin, push, webhooks

    @property
    def rank(self) -> int:
        return {"green": 0, "yellow": 1, "red": 2}[self.value]

    @staticmethod
    def highest(*tiers: "Tier") -> "Tier":
        return max(tiers, key=lambda t: t.rank, default=Tier.GREEN)
