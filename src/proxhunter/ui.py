# -*- coding: utf-8 -*-
"""rich HUD: live progress bar + counters for the running check.

``stats`` is a plain dict shared with the app (mutated by the checker's
callbacks on the event-loop thread):

    {"done": int, "live": int, "dead": int, "started": monotonic,
     "proto_live": {proto: n}, "proto_order": [protos]}
"""

from __future__ import annotations

import asyncio
import time
from typing import Dict

from rich.console import Group
from rich.live import Live
from rich.progress import (BarColumn, Progress, TaskProgressColumn, TextColumn,
                           TimeRemainingColumn)
from rich.table import Table

from .controller import PAUSED, RUNNING, STOPPING

_STATE_STYLE = {
    RUNNING: "bold green",
    PAUSED: "bold yellow",
    STOPPING: "bold red",
    "DONE": "bold cyan",
}


def new_stats(total_protos: list) -> Dict:
    return {
        "done": 0, "live": 0, "dead": 0,
        "started": time.monotonic(),
        "proto_live": {p: 0 for p in total_protos},
        "proto_done": {p: 0 for p in total_protos},
        "proto_order": list(total_protos),
    }


class Hud:
    def __init__(self, controller, stats: Dict, total: int, console=None):
        self.controller = controller
        self.stats = stats
        self.total = total
        self.progress = Progress(
            TextColumn("[bold cyan]checking "),
            BarColumn(bar_width=None),
            TaskProgressColumn(),
            TextColumn("[dim]{task.completed}/{task.total}"),
            TimeRemainingColumn(),
            expand=True,
        )
        self.task_id = self.progress.add_task("", total=total)
        self._console = console

    def render(self):
        s, c = self.stats, self.controller
        elapsed = max(0.001, time.monotonic() - s["started"])
        rate = s["done"] / elapsed
        eta = (self.total - s["done"]) / rate if rate > 0 and self.total else 0.0
        style = _STATE_STYLE.get(c.state, "white")

        grid = Table.grid(padding=(0, 2))
        grid.add_row("  state", f"[{style}]{c.state}[/{style}]"
                     + (f"  [dim](paused {c.total_paused_s + self._current_pause():.0f}s total)[/dim]"
                        if c.state == PAUSED else ""))
        grid.add_row("  live", f"[green]{s['live']}[/green]"
                     f"  [dim]{'  '.join(f'{p}: {s['proto_live'][p]}' for p in s['proto_order'])}[/dim]")
        grid.add_row("  dead", f"[red]{s['dead']}[/red]")
        grid.add_row("  rate", f"{rate:.0f} checks/s    eta [dim]{eta:.0f}s[/dim]")
        grid.add_row("  keys", "[dim]P pause/resume   S stop[/dim]")
        return Group(self.progress, grid)

    def _current_pause(self) -> float:
        return time.monotonic() - self.controller.paused_at if self.controller.paused_at else 0.0

    async def serve(self) -> None:
        """Run the HUD until the run finishes or the controller stops."""
        with Live(self.render(), refresh_per_second=4, console=self._console) as live:
            while not self.controller.stop_event.is_set() and self.stats["done"] < self.total:
                self.progress.update(self.task_id, completed=self.stats["done"])
                live.update(self.render())
                await asyncio.sleep(0.25)
            self.progress.update(self.task_id, completed=min(self.stats["done"], self.total))
            self.controller.state = self.controller.state if self.controller.stop_event.is_set() else "DONE"
            live.update(self.render())
