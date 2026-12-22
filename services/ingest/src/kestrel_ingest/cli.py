"""Operator CLI for the research lake: ``uv run python -m kestrel_ingest <command>``.

Commands that touch Alpaca need ``KESTREL_MODE=paper`` and
``KESTREL_GCP_PROJECT_ID``; they read ONLY the alpaca-data-* secrets, into
memory, using your Application Default Credentials. Nothing prints a key.

  probe              ~5 requests: SIP vs IEX historical bars, calendar, splits
  estimate           offline: planned chunks and an upper-bound request count
  download           fetch bars + calendar + corporate actions (request-capped)
  calendar           fetch Alpaca sessions for a date range into a JSON file
  report             offline: per-symbol data-quality reports
  sync-command       print the gcloud command that copies the lake to GCS
"""

from __future__ import annotations

import argparse
import json
import logging
import shlex
import shutil
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Final

from kestrel_core.config import load_settings
from kestrel_ingest.alpaca_calendar import fetch_sessions
from kestrel_ingest.alpaca_http import (
    STOCK_BARS_URL,
    AlpacaHTTPError,
    ReadOnlyAlpacaClient,
    RequestBudgetExceeded,
)
from kestrel_ingest.corporate_actions import fetch_corporate_actions
from kestrel_ingest.credentials import load_data_credentials
from kestrel_ingest.downloader import (
    DEFAULT_SYMBOLS,
    EARLIEST,
    estimate_requests,
    last_complete_day,
    plan_chunks,
    run_download,
)
from kestrel_ingest.lake import DEFAULT_ROOT, Manifest
from kestrel_ingest.quality import write_reports
from kestrel_lake.forward import destination_problem
from kestrel_lake.holdout import load_policy
from kestrel_lake.split import post_holdout_files

__all__ = ["main"]

DEFAULT_MAX_REQUESTS: Final = 1000
BUCKET_SUFFIX: Final = "-kestrel-research-lake"


def _out(msg: str) -> None:
    sys.stdout.write(msg + "\n")


def _client(max_requests: int | None) -> ReadOnlyAlpacaClient:
    settings = load_settings()  # mode assertion: refuses anything but paper
    if not settings.gcp_project_id:
        raise SystemExit("set KESTREL_GCP_PROJECT_ID")
    creds = load_data_credentials(settings.gcp_project_id)
    return ReadOnlyAlpacaClient(creds, max_requests=max_requests)


def _git_sha() -> str | None:
    git = shutil.which("git")
    if git is None:
        return None
    try:
        res = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True, timeout=5
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return res.stdout.strip() or None


def _symbols(text: str) -> list[str]:
    syms = [s.strip().upper() for s in text.split(",") if s.strip()]
    if not syms or not all(s.isalnum() for s in syms):
        raise SystemExit("symbols must be comma-separated alphanumerics")
    return syms


def _bars_probe(client: ReadOnlyAlpacaClient, feed: str, start: str, end: str) -> bool:
    params: dict[str, str | int] = {
        "symbols": "QQQ",
        "timeframe": "1Min",
        "start": start,
        "end": end,
        "limit": 10,
        "adjustment": "raw",
        "feed": feed,
    }
    try:
        body = client.get_json(STOCK_BARS_URL, params)
    except AlpacaHTTPError as exc:
        _out(f"  feed={feed} {start}..{end}: REFUSED status={exc.status} ({exc})")
        return False
    by_sym = body.get("bars") if isinstance(body, dict) else None
    bars = by_sym.get("QQQ") if isinstance(by_sym, dict) else None
    if not isinstance(bars, list):
        bars = []
    first = bars[0].get("t", "?") if bars and isinstance(bars[0], dict) else "none"
    _out(f"  feed={feed} {start}..{end}: OK, {len(bars)} bars, first t={first}")
    return bool(bars)


def cmd_probe(_: argparse.Namespace) -> int:
    with _client(max_requests=8) as client:
        _out("Historical bars (QQQ 1Min):")
        old_sip = _bars_probe(client, "sip", "2016-01-04T14:30:00Z", "2016-01-04T14:39:00Z")
        now = datetime.now(UTC)
        recent_start = (now - timedelta(days=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent_end = (now - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent_sip = _bars_probe(client, "sip", recent_start, recent_end)
        if not old_sip:
            _bars_probe(client, "iex", "2016-01-04T14:30:00Z", "2016-01-04T14:39:00Z")
        _out("Calendar 2016-11 (expect no 2016-11-24, early close 2016-11-25 13:00):")
        for s in fetch_sessions(client, date(2016, 11, 21), date(2016, 11, 28)):
            _out(f"  {s.day} {s.open:%H:%M}-{s.close:%H:%M}")
        _out("Corporate actions TLT 2024 (expect monthly cash dividends):")
        for a in fetch_corporate_actions(client, ["TLT"], date(2024, 1, 1), date(2024, 12, 31)):
            rate = (
                a["cash_rate"]
                if a["type"] == "cash_dividend"
                else f"{a['old_rate']}->{a['new_rate']}"
            )
            _out(f"  {a['type']} ex={a['ex_date']} {rate}")
        _out(f"requests used: {client.request_count}")
        _out(f"verdict: historical SIP {'AVAILABLE' if old_sip and recent_sip else 'NOT proven'}")
    return 0


def _plan(args: argparse.Namespace) -> tuple[list[str], date, date, int, int]:
    syms = _symbols(args.symbols)
    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end) if args.end else last_complete_day(datetime.now(UTC))
    manifest = Manifest.load_or_new(args.root, args.feed)
    chunks, _skipped = plan_chunks(manifest, syms, start, end)
    est = estimate_requests(chunks, start, end, actions=not args.no_actions)
    return syms, start, end, len(chunks), est


def cmd_estimate(args: argparse.Namespace) -> int:
    syms, start, end, n, est = _plan(args)
    _out(f"symbols={','.join(syms)} range={start}..{end} feed={args.feed}")
    _out(f"chunks to fetch: {n}; upper-bound requests: {est} (at most 200/min on Basic)")
    _out("note: the current year is always re-fetched from Jan 1 (counted above)")
    return 0


def cmd_download(args: argparse.Namespace) -> int:
    syms, start, end, n, est = _plan(args)
    problem = destination_problem(args.root, start, end)
    if problem is not None:
        _out(f"REFUSED: {problem}")
        return 2
    _out(f"chunks to fetch: {n}; upper-bound requests: {est}; cap: {args.max_requests}")
    if est > args.max_requests:
        _out(
            f"refusing: estimate {est} exceeds --max-requests {args.max_requests}. "
            "Re-run with a higher --max-requests once approved."
        )
        return 2
    with _client(max_requests=args.max_requests) as client:
        try:
            s = run_download(
                client,
                args.root,
                symbols=syms,
                start=start,
                end=end,
                feed=args.feed,
                now=lambda: datetime.now(UTC),
                git_sha=_git_sha(),
                with_actions=not args.no_actions,
            )
        except RequestBudgetExceeded as exc:
            _out(f"stopped: {exc}. Completed chunks are saved; re-run to resume.")
            return 3
    _out(
        f"done: {len(s.chunks_done)} chunks, {len(s.chunks_skipped)} skipped, "
        f"{s.stats.kept} bars kept, {s.stats.dropped_outside_session} extended-hours dropped, "
        f"{s.stats.dropped_closed_day} closed-day dropped, {s.actions} corporate actions, "
        f"{s.requests} requests"
    )
    for d, info in sorted(s.stats.closed_days.items()):
        _out(
            f"  closed-day bars {d}: {info['bars']} bars, volume {info['volume']}, "
            f"{info['first']}-{info['last']} ET"
        )
    return 0


def cmd_calendar(args: argparse.Namespace) -> int:
    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    with _client(max_requests=3) as client:
        sessions = fetch_sessions(client, start, end)
    body = {
        "source": "alpaca GET /v2/calendar",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "sessions": [
            {"date": s.day.isoformat(), "open": f"{s.open:%H:%M}", "close": f"{s.close:%H:%M}"}
            for s in sessions
        ],
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(body, indent=1) + "\n")
    _out(f"wrote {len(sessions)} sessions to {args.out}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    for r in write_reports(args.root, _symbols(args.symbols)):
        _out(
            f"{r['symbol']}: rows={r['rows']} zero_vol={r.get('zero_volume_bars')} "
            f"flat={r.get('flat_ohlc_bars')} missing_sessions={r.get('sessions_without_bars')} "
            f"missing_minutes={r.get('missing_session_minutes')}"
        )
    _out(f"reports in {args.root / 'reports'}")
    return 0


def cmd_sync_command(args: argparse.Namespace) -> int:
    # 4E: the research bucket must never receive holdout data again. Refuse a
    # root holding any row on/after holdout_start (split it first: RUNBOOK).
    start = load_policy().holdout_start
    leaked = post_holdout_files(args.root, start)
    # Full-range metadata describes the holdout period too (review): never synced.
    leaked += [p for p in ("manifest.json", "reports") if (args.root / p).exists()]
    if leaked:
        _out(f"REFUSED: {args.root} holds data on/after the holdout start {start} "
             f"({len(leaked)} files, e.g. {leaked[0]}). "
             "Split it first (RUNBOOK, Phase 4E).")  # fmt: skip
        return 2
    bucket = f"gs://{args.project}{BUCKET_SUFFIX}/lake"
    src = str(args.root.resolve())
    # No --delete-unmatched-destination-objects: the sync never removes objects.
    cmd = ["gcloud", "storage", "rsync", "--recursive", src, bucket]
    _out("Run this yourself (it uploads; it never deletes):")
    _out("  " + shlex.join(cmd))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="kestrel_ingest", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("probe").set_defaults(fn=cmd_probe)

    def lake_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--root", type=Path, default=DEFAULT_ROOT)
        sp.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
        sp.add_argument("--start", default=EARLIEST.isoformat())
        sp.add_argument("--end", default=None, help="default: yesterday (New York)")
        sp.add_argument("--feed", choices=("sip", "iex"), default="sip")
        sp.add_argument("--no-actions", action="store_true", help="skip corporate actions")

    est = sub.add_parser("estimate")
    lake_args(est)
    est.set_defaults(fn=cmd_estimate)

    dl = sub.add_parser("download")
    lake_args(dl)
    dl.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS)
    dl.set_defaults(fn=cmd_download)

    cal = sub.add_parser("calendar")
    cal.add_argument("--start", required=True)
    cal.add_argument("--end", required=True)
    cal.add_argument("--out", type=Path, required=True)
    cal.set_defaults(fn=cmd_calendar)

    rep = sub.add_parser("report")
    rep.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    rep.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    rep.set_defaults(fn=cmd_report)

    sync = sub.add_parser("sync-command")
    sync.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    sync.add_argument("--project", required=True)
    sync.set_defaults(fn=cmd_sync_command)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    for noisy in ("httpx2", "httpcore2"):  # request lines with query strings
        logging.getLogger(noisy).setLevel(logging.WARNING)
    args = build_parser().parse_args(argv)
    rc: int = args.fn(args)
    return rc
