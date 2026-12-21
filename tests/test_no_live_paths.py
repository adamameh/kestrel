"""Repo guard: no live Alpaca trading host anywhere in shipped code or infra.

Hard rule 1: no live URLs before Phase 11. The paper host contains the live host
as a suffix, so we match the live host only when it is not prefixed by "paper-".
Test files are excluded because they use the live host as a rejection fixture.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCANNED_DIRS = ("packages", "services", "infra", ".github")
SCANNED_SUFFIXES = {".py", ".toml", ".tf", ".hcl", ".yml", ".yaml", ".json", ".md", ".example"}
LIVE_HOST = re.compile(r"(?<![\w.-])api\.alpaca\.markets", re.IGNORECASE)


def _files() -> list[Path]:
    out: list[Path] = []
    for d in SCANNED_DIRS:
        root = REPO / d
        if not root.exists():
            continue
        out.extend(
            p
            for p in root.rglob("*")
            if p.is_file()
            and p.suffix in SCANNED_SUFFIXES
            and ".terraform" not in p.parts
            and ".venv" not in p.parts
        )
    return out


def test_scanner_detects_live_host() -> None:
    assert LIVE_HOST.search("https://api.alpaca.markets/v2")
    assert not LIVE_HOST.search("https://paper-api.alpaca.markets/v2")


def test_no_live_broker_host_in_repo() -> None:
    files = _files()
    assert files, "scanner found no files; paths are wrong"
    offenders = [
        str(p.relative_to(REPO)) for p in files if LIVE_HOST.search(p.read_text(errors="ignore"))
    ]
    assert offenders == []
