"""Application context: settings, database, clock, channel, model adapter, budget."""
from __future__ import annotations

from .adapters.channel import LocalSink
from .adapters.clock import build_clock
from .agent.budget import BudgetGuard
from .agent.model_client import LiveModel, ReplayModel, RulesModel
from .config import Settings, settings_or_default
from .db import Database


class AppContext:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or settings_or_default()
        self.db = Database(self.settings)
        self.clock = build_clock(self.settings, self.db.Session)
        self.channel = LocalSink(self.clock)
        self.budget = BudgetGuard(self.db.Session, self.settings.max_external_cost_usd_per_day)
        if self.settings.model_mode == "replay":
            self.model = ReplayModel(self.settings.replay_file, self.settings.base_dir)
        elif self.settings.model_mode == "live":
            self.model = LiveModel(self.settings, self.budget)
        else:
            self.model = RulesModel()

    def close(self) -> None:
        self.db.dispose()
