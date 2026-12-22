"""Split the lake at the frozen holdout start, and merge it back for promotion
(Phase 4E: IAM wall around the sealed holdout).

``split_lake`` writes two trees from one source lake:

* research: every bar, session and corporate action dated BEFORE holdout_start.
  This is what the research-lake bucket (and data/lake) holds afterwards.
* holdout: everything dated on or after holdout_start, plus the ingest manifest
  and quality reports (they describe the full range). This goes ONLY to the
  holdout bucket, readable by the promotion service account alone.

Dates use the same expression as the code seal (``CAST(ts AS DATE)`` in UTC,
``day``, ``ex_date``), so the IAM wall and the seal cut at the same place. File
names differ between the trees (``data.parquet`` vs ``holdout.parquet``,
``sessions.parquet`` vs ``sessions_holdout.parquet``) so a merged tree never
collides. Row counts are conserved per file (checked) and every written file is
listed with its SHA-256 in ``split_manifest.json`` in each tree, for checksum
verification after upload.

Holdout batches (owner, 4E): the holdout bucket holds ``batch-NNNN/`` trees,
each a ``split_lake`` holdout output with its own manifest. Holdout data
downloaded later becomes a NEW batch (new object names); no object is ever
overwritten (the retention policy forbids it anyway).

``merge_lakes`` rebuilds a full lake in a temporary directory for the promotion
job only (bars linked, sessions and actions concatenated, duplicates refused).
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Final

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from kestrel_lake.schemas import LakeError

__all__ = [
    "HOLDOUT_ACTIONS",
    "HOLDOUT_BARS",
    "HOLDOUT_SESSIONS",
    "SPLIT_MANIFEST",
    "holdout_batches",
    "merge_lakes",
    "post_holdout_files",
    "pre_holdout_files",
    "sha256_file",
    "split_lake",
    "verify_holdout",
    "verify_tree",
]

SPLIT_MANIFEST: Final = "split_manifest.json"
HOLDOUT_BARS: Final = "holdout.parquet"
HOLDOUT_SESSIONS: Final = "calendar/sessions_holdout.parquet"
HOLDOUT_ACTIONS: Final = "corporate_actions/actions_holdout.parquet"
SESSIONS: Final = "calendar/sessions.parquet"
ACTIONS: Final = "corporate_actions/actions.parquet"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _lit(p: Path) -> str:
    return "'" + str(p).replace("'", "''") + "'"


def _split_table(path: Path, expr: str, cutoff: date) -> tuple[pa.Table, pa.Table]:
    """(rows with expr < cutoff, rows with expr >= cutoff), original schema."""
    schema = pq.read_schema(path)
    con = duckdb.connect()
    try:
        con.execute("SET TimeZone = 'UTC'")
        src = f"read_parquet({_lit(path)}, hive_partitioning = false)"
        # cutoff is a date object (never caller text); isoformat is safe SQL.
        d = f"DATE '{cutoff.isoformat()}'"
        pre = con.sql(f"SELECT * FROM {src} WHERE {expr} < {d}").to_arrow_table()  # noqa: S608
        post = con.sql(f"SELECT * FROM {src} WHERE {expr} >= {d}").to_arrow_table()  # noqa: S608
        n = con.execute(f"SELECT count(*) FROM {src}").fetchone()  # noqa: S608
    finally:
        con.close()
    total = int(n[0]) if n else -1
    if pre.num_rows + post.num_rows != total:
        raise LakeError(f"{path}: rows not conserved (null dates?)")
    return pre.cast(schema), post.cast(schema)


def _write(table: pa.Table, path: Path, written: dict[str, Any], root: Path) -> None:
    if table.num_rows == 0:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, path, compression="zstd")
    written[str(path.relative_to(root))] = {"rows": table.num_rows, "sha256": sha256_file(path)}


def _copy(f: Path, dst: Path, rows: int, written: dict[str, Any], root: Path) -> None:
    if rows == 0:
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(f, dst)
    written[str(dst.relative_to(root))] = {"rows": rows, "sha256": sha256_file(dst)}


def _manifest(root: Path, files: dict[str, Any], side: str, cutoff: date) -> None:
    body = {"side": side, "holdout_start": cutoff.isoformat(), "files": dict(sorted(files.items()))}
    (root / SPLIT_MANIFEST).write_text(json.dumps(body, indent=1, sort_keys=True) + "\n")


def split_lake(src: Path, research_out: Path, holdout_out: Path, holdout_start: date) -> None:
    for out in (research_out, holdout_out):
        if out.exists() and any(out.iterdir()):
            raise LakeError(f"{out} is not empty")
    res: dict[str, Any] = {}
    hold: dict[str, Any] = {}
    bars = sorted(src.glob("bars_1m/symbol=*/year=*/*.parquet"))
    if not bars:
        raise LakeError(f"no bar partitions under {src}")
    for f in bars:
        rel = f.relative_to(src)
        pre, post = _split_table(f, "CAST(ts AS DATE)", holdout_start)
        if post.num_rows == 0:  # wholly before the holdout: keep the original bytes
            _copy(f, research_out / rel, pre.num_rows, res, research_out)
        elif pre.num_rows == 0:  # wholly inside the holdout
            _copy(f, holdout_out / rel.parent / HOLDOUT_BARS, post.num_rows, hold, holdout_out)
        else:
            _write(pre, research_out / rel, res, research_out)
            _write(post, holdout_out / rel.parent / HOLDOUT_BARS, hold, holdout_out)
    for name, expr, hname in ((SESSIONS, "day", HOLDOUT_SESSIONS),
                              (ACTIONS, "ex_date", HOLDOUT_ACTIONS)):  # fmt: skip
        if (src / name).exists():
            pre, post = _split_table(src / name, expr, holdout_start)
            _write(pre, research_out / name, res, research_out)
            _write(post, holdout_out / hname, hold, holdout_out)
    # Full-range metadata (ingest manifest, quality reports) is holdout-side only.
    for f in sorted(p for p in src.rglob("*") if p.is_file()):
        rel = f.relative_to(src)
        if rel.parts[0] in ("bars_1m", "calendar", "corporate_actions"):
            continue
        dst = holdout_out / "meta" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, dst)
        hold[str(dst.relative_to(holdout_out))] = {"rows": None, "sha256": sha256_file(dst)}
    _manifest(research_out, res, "research", holdout_start)
    _manifest(holdout_out, hold, "holdout", holdout_start)
    if post_holdout_files(research_out, holdout_start):
        raise LakeError("research tree still holds post-holdout rows")  # defense in depth


def verify_tree(root: Path) -> list[str]:
    """Problems with ``root`` against its split manifest (empty list = verified):
    every listed file present with its SHA-256, and no unlisted data file."""
    try:
        files: dict[str, Any] = json.loads((root / SPLIT_MANIFEST).read_text())["files"]
    except (OSError, ValueError, KeyError) as exc:
        return [f"manifest unreadable: {exc}"]
    problems = []
    for rel, meta in files.items():
        p = root / rel
        if not p.is_file():
            problems.append(f"missing {rel}")
        elif sha256_file(p) != meta["sha256"]:
            problems.append(f"checksum mismatch {rel}")
    listed = set(files) | {SPLIT_MANIFEST}
    for p in root.rglob("*"):
        if p.is_file() and str(p.relative_to(root)) not in listed:
            problems.append(f"unlisted {p.relative_to(root)}")
    return sorted(problems)


def post_holdout_files(root: Path, holdout_start: date) -> list[str]:
    """Files under ``root`` holding any row dated on or after ``holdout_start``."""
    return _files_with(root, holdout_start, ">=")


def pre_holdout_files(root: Path, holdout_start: date) -> list[str]:
    """Files under ``root`` holding any row dated BEFORE ``holdout_start``."""
    return _files_with(root, holdout_start, "<")


def _files_with(root: Path, cutoff: date, op: str) -> list[str]:
    if op not in (">=", "<"):
        raise ValueError(op)
    bad = []
    checks = [(f, "CAST(ts AS DATE)") for f in root.glob("bars_1m/symbol=*/year=*/*.parquet")]
    checks += [(f, "day") for f in root.glob("calendar/*.parquet")]
    checks += [(f, "ex_date") for f in root.glob("corporate_actions/*.parquet")]
    d = f"DATE '{cutoff.isoformat()}'"  # a date object we hold; safe SQL
    for f, expr in checks:
        con = duckdb.connect()
        try:
            con.execute("SET TimeZone = 'UTC'")
            n = con.execute(
                f"SELECT count(*) FROM read_parquet({_lit(f)}, hive_partitioning = false) "  # noqa: S608
                f"WHERE {expr} {op} {d}"
            ).fetchone()
        finally:
            con.close()
        if n and n[0]:
            bad.append(str(f.relative_to(root)))
    return sorted(bad)


def _policy_start() -> date:
    from kestrel_lake.holdout import load_policy  # noqa: PLC0415 - avoid import cycle

    return load_policy().holdout_start


def _policy_end() -> date:
    from kestrel_lake.holdout import load_policy  # noqa: PLC0415 - avoid import cycle

    return load_policy().holdout_end


BATCH_RE: Final = re.compile(r"^batch-\d{4}$")


def holdout_batches(holdout_root: Path) -> list[Path]:
    """The batch trees of a holdout root, oldest first (owner, 4E: a later holdout
    download is a NEW batch with its own objects and manifest; nothing in the
    bucket is ever overwritten). Anything else at the root is refused."""
    entries = sorted(holdout_root.iterdir()) if holdout_root.is_dir() else []
    bad = [e.name for e in entries if not (e.is_dir() and BATCH_RE.match(e.name))]
    if bad:
        raise LakeError(f"holdout root holds non-batch entries: {bad[:3]}")
    if not entries:
        raise LakeError(f"no holdout batches under {holdout_root}")
    return entries


def verify_holdout(holdout_root: Path) -> list[str]:
    """``verify_tree`` of every batch against its own split manifest."""
    try:
        batches = holdout_batches(holdout_root)
    except LakeError as exc:
        return [str(exc)]
    return [f"{b.name}: {p}" for b in batches for p in verify_tree(b)]


def merge_lakes(research_root: Path, holdout_root: Path, out: Path) -> Path:
    """A full lake in ``out`` (promotion only, in a temp dir): research bars plus
    every holdout batch's bars (renamed holdout-<batch>.parquet, hard-linked or
    copied), sessions and actions concatenated and sorted. Refuses collisions,
    batch rows before the holdout start, and duplicate bars or sessions."""
    if out.exists() and any(out.iterdir()):
        raise LakeError(f"{out} is not empty")
    batches = holdout_batches(holdout_root)
    start = _policy_start()
    for b in batches:
        early = pre_holdout_files(b, start)
        if early:  # a holdout batch may only hold rows on/after holdout_start
            raise LakeError(f"{b.name} holds rows before the holdout start: {early[:3]}")
        late = post_holdout_files(b, _policy_end() + timedelta(days=1))
        if late:  # owner, 5A.2: forward data never becomes holdout
            raise LakeError(f"{b.name} holds rows after the holdout end: {late[:3]}")
    for f, dst in _bar_links(research_root, batches, out):
        _link(f, dst, out)
    for name, hname, key in ((SESSIONS, HOLDOUT_SESSIONS, "day"),
                             (ACTIONS, HOLDOUT_ACTIONS, "ex_date")):  # fmt: skip
        _concat([research_root / name] + [b / hname for b in batches], out / name, key,
                unique=name == SESSIONS)  # fmt: skip
    dup = _duplicate_bar(out)
    if dup:
        raise LakeError(f"merged lake holds duplicate bars: {dup}")
    return out


def _bar_links(research_root: Path, batches: list[Path], out: Path) -> list[tuple[Path, Path]]:
    links = [(f, out / f.relative_to(research_root))
             for f in research_root.glob("bars_1m/symbol=*/year=*/*.parquet")]  # fmt: skip
    for b in batches:
        for f in b.glob("bars_1m/symbol=*/year=*/*.parquet"):
            if f.name != HOLDOUT_BARS:
                raise LakeError(f"unexpected bar file in {b.name}: {f.relative_to(b)}")
            links.append((f, out / f.relative_to(b).parent / f"holdout-{b.name}.parquet"))
    return links


def _link(f: Path, dst: Path, out: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():  # never overwrite (review): the trees must not collide
        raise LakeError(f"merge collision at {dst.relative_to(out)}")
    try:
        os.link(f, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:  # only a cross-device link falls back to copy
            raise
        shutil.copy2(f, dst)


def _concat(parts: list[Path], dst: Path, key: str, *, unique: bool) -> None:
    parts = [p for p in parts if p.exists()]
    if not parts:
        return
    schema = pq.read_schema(parts[0])
    table = pa.concat_tables([pq.read_table(p).cast(schema) for p in parts]).sort_by(key)
    if unique and len(set(table.column(key).to_pylist())) != table.num_rows:
        raise LakeError(f"merged {dst.name} holds a duplicate {key}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, dst, compression="zstd")


def _duplicate_bar(root: Path) -> str | None:
    con = duckdb.connect()
    try:
        con.execute("SET TimeZone = 'UTC'")
        files = sorted(str(f) for f in root.glob("bars_1m/symbol=*/year=*/*.parquet"))
        if not files:
            return None
        row = con.execute(
            "SELECT symbol, ts FROM read_parquet(?, hive_partitioning = true) "
            "GROUP BY symbol, ts HAVING count(*) > 1 LIMIT 1",
            [files],
        ).fetchone()
    finally:
        con.close()
    return None if row is None else f"{row[0]} {row[1]}"
