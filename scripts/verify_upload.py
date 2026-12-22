"""Verify an uploaded lake tree against its local split manifest (Phase 4E).
Read-only. YOU run this with your own ADC after each upload:

    uv run python scripts/verify_upload.py --tree data/lake_split/holdout \
        --bucket <project>-kestrel-holdout
    uv run python scripts/verify_upload.py --tree data/lake_split/research \
        --bucket <project>-kestrel-research-lake --prefix lake/ --noncurrent

Checks, for every file in the tree's split_manifest.json: the object exists, its
size matches, and its MD5 (GCS md5Hash) equals the local file's MD5 (and the
local file still matches its manifest SHA-256). Any object under the prefix that
is not in the manifest is reported, and so is any live object outside the
prefix (the whole bucket is listed). With --noncurrent, every noncurrent
(older) version anywhere in the bucket is listed with the exact command to delete it:
old versions of the research lake still hold holdout rows.
Exit 0 only if everything matches (and, with --noncurrent, none remain).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path

from google.cloud import storage  # type: ignore[attr-defined]  # no py.typed

from kestrel_lake.split import SPLIT_MANIFEST, verify_tree


def _md5_b64(path: Path) -> str:
    h = hashlib.md5()  # noqa: S324 - compared to GCS md5Hash, not used for security
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return base64.b64encode(h.digest()).decode()


def check(tree: Path, objects: dict[str, tuple[int, str | None]], prefix: str) -> list[str]:
    """Problems comparing ``tree`` to live ``objects`` (name -> (size, md5 b64))."""
    problems = [f"local: {p}" for p in verify_tree(tree)]
    files = json.loads((tree / SPLIT_MANIFEST).read_text())["files"]
    expected = {f"{prefix}{rel}": tree / rel for rel in [*files, SPLIT_MANIFEST]}
    for name, local in sorted(expected.items()):
        got = objects.get(name)
        if got is None:
            problems.append(f"missing object {name}")
        elif got[0] != local.stat().st_size or got[1] != _md5_b64(local):
            problems.append(f"checksum/size mismatch {name}")
    problems += [f"unexpected object {n}" for n in sorted(set(objects) - set(expected))]
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify an uploaded lake tree (read-only).")
    ap.add_argument("--tree", type=Path, required=True)
    ap.add_argument("--bucket", required=True)
    ap.add_argument("--prefix", default="")
    ap.add_argument("--noncurrent", action="store_true")
    ap.add_argument(
        "--other-prefixes-ok",
        action="store_true",
        help="holdout bucket: other batch-NNNN/ trees are expected",
    )
    args = ap.parse_args(argv)
    client = storage.Client()
    live: dict[str, tuple[int, str | None]] = {}
    old: list[tuple[str, int]] = []
    outside: list[str] = []
    # The WHOLE bucket is listed (infra review): a research grant covers every
    # object, so holdout data under another prefix must be caught too.
    for b in client.list_blobs(args.bucket, versions=args.noncurrent):
        if b.time_deleted is not None:
            old.append((b.name, int(b.generation)))
        elif b.name.startswith(args.prefix):
            live[b.name] = (int(b.size), b.md5_hash)
        else:
            outside.append(b.name)
    problems = check(args.tree, live, args.prefix)
    if not args.other_prefixes_ok:
        problems += [f"object outside {args.prefix or '/'}: {n}" for n in sorted(outside)]
    for p in problems:
        sys.stdout.write(p + "\n")
    if args.noncurrent and old:
        sys.stdout.write(f"{len(old)} noncurrent versions remain; delete them with:\n")
        for name, gen in old:
            url = f"gs://{args.bucket}/{name}#{gen}"
            sys.stdout.write("  " + shlex.join(["gcloud", "storage", "rm", url]) + "\n")
    ok = not problems and not (args.noncurrent and old)
    sys.stdout.write("VERIFIED\n" if ok else "NOT VERIFIED\n")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
