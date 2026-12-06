"""Run MAE's Copilot connection check from a terminal and print its step-by-step trace.

The token comes from COPILOT_GITHUB_TOKEN or is asked for without echo. It is never
printed; the trace shows only its type, length and a short fingerprint. Nothing is
stored in the project: the check log goes to a temporary folder.

    uv run --frozen python scripts/check_connection.py
"""

import asyncio
import getpass
import logging
import os
import sys
import tempfile
from pathlib import Path


def main():
    os.environ.setdefault("MAE_DATA_DIR", str(Path(tempfile.mkdtemp(prefix="mae-check-")) / "data"))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.adapters.inbound.desktop.desktop_runtime import drop_foreign_github_environment
    from app.adapters.outbound.copilot.connection_trace import remember_dropped_environment

    token = os.environ.get("COPILOT_GITHUB_TOKEN", "").strip()
    # Same environment as the desktop app: other GitHub tools' hosts and tokens are
    # dropped (this also removes COPILOT_GITHUB_TOKEN, so it was read first).
    remember_dropped_environment(
        [n for n in drop_foreign_github_environment() if n.upper() != "COPILOT_GITHUB_TOKEN"]
    )
    if not token:
        token = getpass.getpass("GitHub-Token einfügen (bleibt unsichtbar), dann Enter: ").strip()
        if not token:
            print("Kein Token eingegeben.")
            return 1
    os.environ["COPILOT_GITHUB_TOKEN"] = token
    # The trace is printed below; the log would only repeat it.
    logging.basicConfig(level=logging.ERROR)
    from app.adapters.outbound.copilot.copilot_adapter import check_connection

    print("Prüfe die Verbindung … (bis zu einer Minute)")
    result = asyncio.run(check_connection("terminal"))
    print()
    print((result.get("trace") or {}).get("text") or result["message"])
    return 0 if result["connected"] else 2


if __name__ == "__main__":
    sys.exit(main())
