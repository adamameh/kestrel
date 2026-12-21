"""Seed explicit "not halted" kill-switch docs. YOU run this; it is never automatic.

    KESTREL_MODE=paper KESTREL_GCP_PROJECT_ID=<project> \\
        uv run python scripts/seed_kill_switches.py            # dry run: shows what it would do
    ... uv run python scripts/seed_kill_switches.py --apply    # writes missing docs only

Writes ``kill_switches/{scope} = {halted: false}`` for ``global`` and every team,
but ONLY where no doc exists (create-only). It never changes an existing doc, so
it can never un-halt anything. Use scripts/kill_switch.py to halt or resume.
Uses your Application Default Credentials (the control DB has no SA writers).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from kestrel_core.config import load_settings
from kestrel_core.kill_switch import GLOBAL_SCOPE
from kestrel_gcp.docstore import DocStore, FirestoreDocStore, check_id
from kestrel_gcp.stores import DEFAULT_TEAMS


def seed(  # noqa: PLR0913 - explicit CLI wiring
    docs: DocStore,
    teams: Sequence[str],
    *,
    apply: bool,
    actor: str,
    now: datetime,
    out: Callable[[str], object],
) -> int:
    scopes = [GLOBAL_SCOPE, *teams]
    for scope in scopes:
        path = f"kill_switches/{check_id(scope)}"
        current = docs.get(path, timeout=5.0)
        if current is not None:
            out(f"{scope}: exists (halted={current.get('halted')!r}); left unchanged")
            continue
        if not apply:
            out(f"{scope}: missing; would create halted=false (dry run)")
            continue
        doc = {"halted": False, "updated_by": actor, "updated_at": now.isoformat()}
        created = docs.create(path, doc, timeout=5.0)
        out(f"{scope}: {'created halted=false' if created else 'appeared concurrently; unchanged'}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", action="store_true", help="write (default is a dry run)")
    ap.add_argument("--teams", default=",".join(DEFAULT_TEAMS))
    ap.add_argument("--actor", default="owner:seed_kill_switches")
    args = ap.parse_args(argv)
    settings = load_settings()  # mode assertion: paper only
    if not settings.gcp_project_id:
        sys.stdout.write("set KESTREL_GCP_PROJECT_ID\n")
        return 2
    docs = FirestoreDocStore.connect(settings.gcp_project_id, settings.firestore_control_db)
    teams = [t.strip() for t in args.teams.split(",") if t.strip()]
    return seed(
        docs,
        teams,
        apply=args.apply,
        actor=args.actor,
        now=datetime.now(UTC),
        out=lambda s: sys.stdout.write(s + "\n"),
    )


if __name__ == "__main__":
    raise SystemExit(main())
