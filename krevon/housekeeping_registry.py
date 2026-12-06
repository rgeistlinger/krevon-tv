"""Housekeeping task registry — maps task_name → handler callable.

A handler is `Callable[[], dict]`. The dict it returns is treated as
the run-log payload; the agent records `len(json.dumps(payload))`-
ish summary into `last_run_log`. Handlers raise on real errors —
the agent catches + records status='error' + repr(exc) as the log.

Pattern for new tasks:
```python
# in some module that's imported at boot:
from krevon import housekeeping_registry as _hk
from krevon import housekeeping_io as _hk_io

def _orphan_sweep_handler() -> dict:
    from krevon.sequence_housekeeping import sweep_orphan_sequences
    return sweep_orphan_sequences(dry_run=False)

_hk.register("orphan_sequence_sweep", _orphan_sweep_handler)
_hk_io.upsert_task(
    "orphan_sequence_sweep",
    schedule_kind="daily_at",
    schedule_value="03:00",
    enabled=True,
)
```

Registration happens at module import / boot time. The agent looks
up handlers by name when firing — handlers can come and go across
deploys without breaking the persisted state. Unknown task_name
(row exists but no handler registered) is logged + skipped, not an
error.
"""

from __future__ import annotations

import logging
import threading
from typing import Callable, Optional

_l = logging.getLogger("Krevon.housekeeping_registry")

# Handler signature: takes no args, returns a dict the agent uses
# as the run-log payload. Raise to signal failure (agent catches
# and records status='error').
TaskHandler = Callable[[], dict]

_handlers: dict[str, TaskHandler] = {}
_lock = threading.Lock()


def register(task_name: str, handler: TaskHandler) -> None:
    """Register a handler for the given task_name. Last-registration
    wins so a reload (e.g. uvicorn --reload) doesn't fragment the
    registry."""
    with _lock:
        _handlers[task_name] = handler
    _l.info("housekeeping: registered handler for %s", task_name)


def get_handler(task_name: str) -> Optional[TaskHandler]:
    with _lock:
        return _handlers.get(task_name)


def all_registered() -> list[str]:
    with _lock:
        return sorted(_handlers.keys())
