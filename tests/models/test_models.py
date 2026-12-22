"""The model interface: point in time, versioned, and equal to arch's own numbers."""

from __future__ import annotations

import ast
import math
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from pathlib import Path

import numpy as np
import pytest
from arch import arch_model
from tests.models.sims import simulate

from kestrel_models import MODELS, DailySeries, FitError, Fitted
from kestrel_validation.ladder import walk

PKG = Path(__file__).resolve().parents[2] / "packages/kestrel_models/src/kestrel_models"
S = simulate(3, "gjr", 900)


@pytest.mark.parametrize("name", sorted(MODELS))
def test_forecast_ignores_everything_after_t(name: str) -> None:
    m = MODELS[name]
    cut = 700
    wild = replace(
        S, ret=S.ret[:cut] + tuple(9.0 for _ in S.ret[cut:]),
        rv=S.rv[:cut] + tuple(81.0 for _ in S.rv[cut:]),
    )  # fmt: skip
    a, b = m.fit(S.slice(0, cut)), m.fit(wild.slice(0, cut))
    assert a == b
    assert m.forecast(a, S.slice(100, cut)) == m.forecast(b, wild.slice(100, cut))
    # Those slices are equal by construction; the walk decides which slices are used.
    x, y = walk(name, S, 600, 50), walk(name, wild, 600, 50)
    k = cut - 600
    assert x.forecasts[: k + 1] == y.forecasts[: k + 1]
    if name not in ("coin_flip", "constant_var"):
        assert x.forecasts[k + 1 :] != y.forecasts[k + 1 :]


@pytest.mark.parametrize("name", sorted(MODELS))
def test_version_is_stable_and_changes_with_data(name: str) -> None:
    m = MODELS[name]
    a = m.fit(S.slice(0, 700))
    assert a.version == m.fit(S.slice(0, 700)).version
    assert a.version != m.fit(S.slice(0, 701)).version
    assert Fitted.model_validate_json(a.model_dump_json()).version == a.version
    libs = {**a.libraries, "arch": "0.0.0"}
    assert a.model_copy(update={"libraries": libs}).version != a.version


@pytest.mark.parametrize(
    ("name", "vol", "o"),
    [("garch11", "garch", 0), ("gjr_garch", "garch", 1), ("egarch", "egarch", 1)],
)
def test_recursion_matches_arch(name: str, vol: str, o: int) -> None:
    m = MODELS[name]
    f = m.fit(S)
    am = arch_model(np.array(S.ret), mean="zero", vol=vol, p=1, o=o, q=1, rescale=False)  # type: ignore[arg-type]
    res = am.fit(disp="off")
    theirs = float(np.asarray(res.forecast(horizon=1).variance)[-1, 0])
    assert m.forecast(f, S) == pytest.approx(theirs, rel=1e-4)


def test_misuse_is_refused() -> None:
    g, r = MODELS["garch11"], MODELS["rolling_std"]
    f = g.fit(S.slice(0, 700))
    with pytest.raises(FitError, match="after the forecast time"):
        g.forecast(f, S.slice(0, 600))
    with pytest.raises(FitError, match="given to"):
        r.forecast(f, S)
    with pytest.raises(FitError, match="used on"):
        g.forecast(f, replace(S, symbol="QQQ"))
    with pytest.raises(FitError, match="needs"):
        g.forecast(f, S.slice(690, 700))
    with pytest.raises(FitError, match="needs"):
        g.fit(S.slice(0, 100))


def test_series_rejects_bad_values() -> None:
    d = (date(2020, 1, 2), date(2020, 1, 3))
    bads: tuple[Callable[[], DailySeries], ...] = (
        lambda: DailySeries("Q", d[::-1], (0.0, 0.0), (1.0, 1.0)),
        lambda: DailySeries("Q", d, (0.0, math.nan), (1.0, 1.0)),
        lambda: DailySeries("Q", d, (0.0, 0.0), (1.0, 0.0)),
        lambda: DailySeries("Q", d, (0.0,), (1.0, 1.0)),
    )
    for bad in bads:
        with pytest.raises(ValueError, match=r"increase|finite|> 0|equal length"):
            bad()


def test_package_has_no_network_llm_broker_or_cloud() -> None:
    allowed = {"arch", "numpy", "pydantic", "kestrel_core", "kestrel_models"}
    stdlib = {
        "__future__",
        "abc",
        "collections",
        "contextlib",
        "dataclasses",
        "datetime",
        "hashlib",
        "importlib",
        "itertools",
        "json",
        "math",
        "typing",
        "warnings",
    }
    files = sorted(PKG.glob("*.py"))
    assert len(files) >= 5
    for p in files:
        for node in ast.walk(ast.parse(p.read_text())):
            mods: list[str] = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [node.module or ""]
            assert {m.split(".")[0] for m in mods} <= allowed | stdlib, p.name
