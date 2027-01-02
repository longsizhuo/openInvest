"""Exclude present-day optional data from historical committee runs."""
from __future__ import annotations

import os
from contextvars import ContextVar
from functools import wraps

_replay = ContextVar("openinvest_replay", default=False)


def is_replay() -> bool:
    return _replay.get() or "OPENINVEST_BACKTEST_ROOT" in os.environ


def isolate_replay(func):
    """All committee clocks are keyword-only. Keep nested invocations isolated."""
    @wraps(func)
    def run(*args, **kwargs):
        if not any(kwargs.get(k) is not None for k in
                   ("event_as_of", "_event_as_of", "research_as_of", "jawz_as_of")):
            return func(*args, **kwargs)
        token = _replay.set(True)
        try:
            return func(*args, **kwargs)
        finally:
            _replay.reset(token)
    return run
