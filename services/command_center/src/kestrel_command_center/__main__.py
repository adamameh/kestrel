"""Run the local prototype: ``uv run python -m kestrel_command_center``.

Bound to loopback only. There is deliberately no host option.
"""

from __future__ import annotations

from pathlib import Path

import uvicorn

HOST = "127.0.0.1"
PORT = 8765


def assert_loopback(host: str) -> None:
    if host != "127.0.0.1":
        raise SystemExit(f"refusing to bind to {host!r}: prototype is local-only (127.0.0.1)")


def main() -> None:
    assert_loopback(HOST)
    pkg_dir = Path(__file__).parent
    uvicorn.run(
        "kestrel_command_center.app:app",
        host=HOST,
        port=PORT,
        reload=True,
        reload_dirs=[str(pkg_dir)],
        reload_includes=["*.py", "*.html", "*.css", "*.js"],
    )


if __name__ == "__main__":
    main()
