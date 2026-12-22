"""Split the local lake at the frozen holdout start (Phase 4E). Local only: no
cloud calls. YOU run this:

    uv run python scripts/split_holdout.py
    uv run python scripts/split_holdout.py --check data/lake   # 0 = no holdout rows left
    # writes data/lake_split/research  (pre-holdout: becomes data/lake and the research bucket)
    #        data/lake_split/holdout/batch-0001   (holdout: ONLY to the holdout bucket)

Both trees get a split_manifest.json with every file's SHA-256. Next steps are in
docs/RUNBOOK.md ("Phase 4E: move the holdout behind IAM").
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from kestrel_lake.holdout import load_policy
from kestrel_lake.split import post_holdout_files, split_lake, verify_tree

REPO = Path(__file__).resolve().parents[1]


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Split the lake at holdout_start.")
    ap.add_argument("--src", type=Path, default=REPO / "data" / "lake")
    ap.add_argument("--out", type=Path, default=REPO / "data" / "lake_split")
    ap.add_argument(
        "--batch",
        type=int,
        default=1,
        help="holdout batch number (a later download is a NEW batch)",
    )
    ap.add_argument("--check", type=Path, default=None,
                    help="only report files under this lake root holding holdout rows")  # fmt: skip
    args = ap.parse_args(argv)
    start = load_policy().holdout_start
    if args.check is not None:
        leaked = post_holdout_files(args.check, start)
        sys.stdout.write("\n".join(leaked) + "\n" if leaked else "")
        sys.stdout.write(f"{len(leaked)} files hold rows on/after {start}\n")
        return 1 if leaked else 0
    if not 1 <= args.batch <= 9999:
        sys.stdout.write("--batch must be 1..9999\n")
        return 2
    research, holdout = args.out / "research", args.out / "holdout" / f"batch-{args.batch:04d}"
    split_lake(args.src, research, holdout, start)
    problems = verify_tree(research) + verify_tree(holdout)
    leaked = post_holdout_files(research, start)
    if problems or leaked:
        sys.stdout.write(f"SPLIT FAILED: {problems + leaked}\n")
        return 1
    n_r = sum(1 for p in research.rglob("*") if p.is_file())
    n_h = sum(1 for p in holdout.rglob("*") if p.is_file())
    sys.stdout.write(f"holdout_start {start}: research {n_r} files, holdout {n_h} files; "
                     "both verified against their manifests\n")  # fmt: skip
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
