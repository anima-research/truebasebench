"""Unit tests for docs/vh_pit.py and docs/vh_temp.py fixes and convex calibration helpers."""

from __future__ import annotations

import math
from pathlib import Path
import sys
import unittest

import numpy as np

DOCS_DIR = Path(__file__).resolve().parents[1] / "docs"
if str(DOCS_DIR) not in sys.path:
    sys.path.insert(0, str(DOCS_DIR))

import vh_pit  # noqa: E402
import vh_temp  # noqa: E402


class TestVhPit(unittest.TestCase):
    def test_right_continuous_ecdf_at_duplicate_endpoints(self):
        # Duplicate 0.0 and 1.0 endpoints where np.interp gave wrong ECDF values
        u = np.array([0.0, 0.0, 0.5, 1.0, 1.0], dtype=np.float64)
        cov = vh_pit.coverage(u)
        self.assertAlmostEqual(cov[0], 0.4, places=12)  # P(u <= 0.0) = 2/5
        idx_025 = int(np.argmin(np.abs(vh_pit.Q - 0.25)))
        idx_050 = int(np.argmin(np.abs(vh_pit.Q - 0.50)))
        idx_075 = int(np.argmin(np.abs(vh_pit.Q - 0.75)))
        self.assertAlmostEqual(cov[idx_025], 0.4, places=12)  # step function, not linear interp
        self.assertAlmostEqual(cov[idx_050], 0.6, places=12)  # P(u <= 0.5) = 3/5
        self.assertAlmostEqual(cov[idx_075], 0.6, places=12)
        self.assertAlmostEqual(cov[-1], 1.0, places=12)

    def test_weighted_coverage_right_continuous(self):
        u = np.array([0.0, 0.0, 0.5, 1.0], dtype=np.float64)
        w = np.array([1.0, 3.0, 2.0, 4.0], dtype=np.float64)
        cov = vh_pit.coverage(u, w=w)
        self.assertAlmostEqual(cov[0], 0.4, places=12)  # (1+3)/10
        idx_050 = int(np.argmin(np.abs(vh_pit.Q - 0.50)))
        self.assertAlmostEqual(cov[idx_050], 0.6, places=12)  # (1+3+2)/10
        self.assertAlmostEqual(cov[-1], 1.0, places=12)

    def test_ks_exact_and_numpy2_trapezoid_stats(self):
        rng = np.random.default_rng(42)
        u = rng.beta(1.5, 2.5, size=250)
        st = vh_pit.stats(u)
        self.assertTrue(math.isfinite(st["signed_area"]))
        # Continuous supremum KS must be >= grid-sampled KS
        self.assertGreaterEqual(st["KS_exact"], st["KS"] - 1e-12)
        # Verify exact analytical value on hand-computable sample [0.1, 0.4, 0.9]
        # i/n - u: [1/3-0.1, 2/3-0.4, 1-0.9] = [0.2333..., 0.2666..., 0.1]
        # u - (i-1)/n: [0.1, 0.4-1/3, 0.9-2/3] = [0.1, 0.0666..., 0.2333...]
        self.assertAlmostEqual(vh_pit.ks_exact([0.1, 0.4, 0.9]), 2.0 / 3.0 - 0.4, places=12)
        # Cross-check against scipy if available
        try:
            from scipy import stats as sp_stats
            ref = float(sp_stats.kstest(u, "uniform").statistic)
            self.assertAlmostEqual(st["KS_exact"], ref, places=12)
        except ImportError:
            pass

    def test_dkw_band(self):
        self.assertAlmostEqual(vh_pit.dkw_band(1000, 0.05), math.sqrt(math.log(40.0) / 2000.0), places=12)
        with self.assertRaises(ValueError):
            vh_pit.dkw_band(0, 0.05)
        with self.assertRaises(ValueError):
            vh_pit.dkw_band(100, 1.0)


class TestVhTemp(unittest.TestCase):
    def _synthetic_logits_and_targets(self, beta_true=0.75, n=400, v=16, seed=7):
        rng = np.random.default_rng(seed)
        logits = rng.normal(0.0, 2.0, size=(n, v))
        # True distribution is softmax(beta_true * logits)
        scaled = beta_true * logits
        scaled -= scaled.max(axis=-1, keepdims=True)
        probs = np.exp(scaled)
        probs /= probs.sum(axis=-1, keepdims=True)
        cdf = np.cumsum(probs, axis=-1)
        u = rng.random(n)[:, None]
        targets = (u > cdf).sum(axis=-1)
        targets = np.clip(targets, 0, v - 1)
        return logits, targets

    def test_analytic_derivatives_and_newton_convex_calibration(self):
        # Interior optimum: beta_true = 0.88 -> T_true ~= 1.136, strictly inside TEMPS=[0.8, 1.25]
        logits, targets = self._synthetic_logits_and_targets(beta_true=0.88, n=600)

        # Check exact analytic derivatives at beta = 1 against central finite differences
        ce1, g1, h1 = vh_temp._ce_grad_hess_beta(logits, targets, 1.0)
        eps = 1e-5
        ce_p, g_p, _ = vh_temp._ce_grad_hess_beta(logits, targets, 1.0 + eps)
        ce_m, g_m, _ = vh_temp._ce_grad_hess_beta(logits, targets, 1.0 - eps)
        self.assertAlmostEqual(g1, (ce_p - ce_m) / (2 * eps), places=6)
        self.assertAlmostEqual(h1, (g_p - g_m) / (2 * eps), places=5)
        self.assertGreaterEqual(h1, 0.0)

        # Check gap = E[H - s] == -dCE/dbeta|_{beta=1}
        res = vh_temp.newton_calibrate_logits(logits, targets)
        self.assertAlmostEqual(res["gap_1"], -g1, places=12)
        # Overconfident model (true beta=0.88 < 1) -> optimal beta* < 1, T* > 1
        self.assertLess(res["beta_star"], 1.0)
        self.assertGreater(res["T_star"], 1.0)
        # Verify optimality: gradient at beta_star is ~0
        _, g_opt, _ = vh_temp._ce_grad_hess_beta(logits, targets, res["beta_star"])
        self.assertLess(abs(g_opt), 1e-8)
        # Certified lower bound C >= (E[H - s])^2 / (2 * V_max) must hold
        self.assertGreaterEqual(res["C"] + 1e-12, res["C_lower_bound"])
        self.assertGreater(res["C_lower_bound"], 0.0)

        # Compare fit_beta on the 5-point temperature grid against exact Newton optimum
        ce_grid = np.array([vh_temp._ce_grad_hess_beta(logits, targets, 1.0 / t)[0] for t in vh_temp.TEMPS])
        c_b, t_b, beta_b, ce_min_b, curv_b = vh_temp.fit_beta(ce_grid)
        self.assertGreater(curv_b, 0.0)
        self.assertGreaterEqual(c_b, 0.0)
        self.assertAlmostEqual(t_b, res["T_star"], delta=0.01)
        self.assertAlmostEqual(beta_b, res["beta_star"], delta=0.01)
        self.assertAlmostEqual(c_b, res["C"], delta=1e-4)

        # Out-of-grid optimum (beta_true = 0.72 -> T* > 1.25) clips cleanly at grid bound 1.25
        logits_hi, targets_hi = self._synthetic_logits_and_targets(beta_true=0.72, n=600)
        ce_grid_hi = np.array([vh_temp._ce_grad_hess_beta(logits_hi, targets_hi, 1.0 / t)[0] for t in vh_temp.TEMPS])
        _, t_clipped, _, _, _ = vh_temp.fit_beta(ce_grid_hi)
        self.assertAlmostEqual(t_clipped, 1.25, places=12)

    def test_newton_beta_step_and_certified_lower_bound(self):
        # Overconfident (gap = E[H - s] < 0) -> beta < 1, T > 1
        ov = vh_temp.newton_beta_step(-0.2, 2.0)
        self.assertAlmostEqual(ov["beta_newton"], 0.9, places=12)
        self.assertAlmostEqual(ov["T_newton"], 1.0 / 0.9, places=12)
        self.assertAlmostEqual(ov["C_quad_est"], 0.04 / 4.0, places=12)

        # Underconfident (gap > 0) -> beta > 1, T < 1
        un = vh_temp.newton_beta_step(0.2, 2.0)
        self.assertAlmostEqual(un["beta_newton"], 1.1, places=12)
        self.assertAlmostEqual(un["T_newton"], 1.0 / 1.1, places=12)

        # Certified lower bound validation
        self.assertAlmostEqual(vh_temp.certified_cost_lower_bound(-0.3, 4.5), 0.09 / 9.0, places=12)
        with self.assertRaises(ValueError):
            vh_temp.certified_cost_lower_bound(-0.1, 0.0)


if __name__ == "__main__":
    unittest.main()
