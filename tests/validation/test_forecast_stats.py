"""Losses and comparison tests against known answers."""

from __future__ import annotations

import math

import numpy as np
import pytest

from kestrel_validation.forecast_stats import (
    brier,
    clark_west,
    diebold_mariano,
    hac_wald_screen,
    holm,
    log_loss,
    qlike,
)


def test_losses() -> None:
    assert brier(0.7, True) == pytest.approx(0.09)
    assert log_loss(0.25, False) == pytest.approx(-math.log(0.75))
    assert qlike(2.0, 2.0) == 0
    assert qlike(1.0, 2.0) > qlike(4.0, 2.0) > 0  # under-forecasting risk costs more
    with pytest.raises(ValueError, match="positive"):
        qlike(0.0, 1.0)


def test_diebold_mariano_direction_and_ties() -> None:
    r = np.random.default_rng(0)
    good, bad = r.normal(1.0, 0.1, 300).tolist(), r.normal(1.1, 0.1, 300).tolist()
    assert diebold_mariano(bad, good).p < 0.001
    assert diebold_mariano(good, bad).p > 0.999
    assert diebold_mariano(good, good).p == 1.0
    with pytest.raises(ValueError, match="observations"):
        diebold_mariano(good[:20], bad[:20])
    with pytest.raises(ValueError, match="non-finite"):
        diebold_mariano([math.nan, *good[1:]], bad)


def test_hac_error_is_wider_when_losses_are_autocorrelated() -> None:
    r = np.random.default_rng(1)
    e, x = r.standard_normal(2000), [0.0]
    for v in e:
        x.append(0.8 * x[-1] + float(v))
    plain = np.mean(x) / (np.std(x, ddof=1) / math.sqrt(len(x)))
    assert abs(diebold_mariano(x, [0.0] * len(x)).t) < 0.7 * abs(plain)


def test_clark_west_finds_a_small_nested_effect() -> None:
    r = np.random.default_rng(2)
    x = r.standard_normal((1500, 2))
    y = 0.15 * x + r.standard_normal((1500, 2))
    zero = np.zeros_like(x)
    assert clark_west(y.tolist(), zero.tolist(), (0.15 * x).tolist()).p < 0.01
    noise = r.standard_normal((1500, 2)) * 0.15
    assert clark_west(y.tolist(), zero.tolist(), noise.tolist()).p > 0.05


def test_holm() -> None:
    assert holm([0.01, 0.04, 0.03], 0.05) == [True, False, False]
    assert holm([0.01, 0.02, 0.03], 0.05) == [True, True, True]
    assert holm([math.nan], 0.05) == [False]
    assert holm([], 0.05) == []


def test_hac_wald_screen() -> None:
    r = np.random.default_rng(3)
    known, new = r.standard_normal((600, 1)), r.standard_normal((600, 2))
    y = known[:, 0] + r.standard_normal(600)
    assert hac_wald_screen(y.tolist(), known.tolist(), new.tolist()) > 0.05
    y2 = y + 0.3 * new[:, 0]
    assert hac_wald_screen(y2.tolist(), known.tolist(), new.tolist()) < 0.001
    with pytest.raises(ValueError, match="linear combination"):
        hac_wald_screen(y.tolist(), known.tolist(), (2 * known).tolist())
