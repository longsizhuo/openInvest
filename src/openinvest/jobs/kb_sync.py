"""Daily OKF Knowledge Base Wiki compilation + qmd index sync job."""
from __future__ import annotations

import logging
from typing import Any, Dict

from openinvest.services.kb_export import export_kb, lint_kb, sync_qmd_index
from openinvest.utils.advisory import is_advisory_mode

log = logging.getLogger(__name__)


def run() -> Dict[str, Any]:
    """Compile openInvest memory/ledger into ``memory/kb/``, lint, and sync qmd index."""
    if is_advisory_mode():
        log.info("kb_sync skipped in advisory mode")
        return {"status": "skipped", "reason": "advisory_mode"}

    exported = export_kb()
    linted = lint_kb()
    synced = sync_qmd_index(embed=False)
    return {
        "status": "ok",
        "export": exported,
        "lint": linted,
        "qmd_sync": synced,
    }


__all__ = ["run"]
