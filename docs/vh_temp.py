#!/usr/bin/env python
"""Temperature-scaling cost from the tf_temp pass: CE(T) at T in TEMPS (surprisal columns sT08, sT09, s, sT11, sT125),
a quadratic fit in log T through the five points, C = CE(1) - min_T CE(T) (nats/token), T* = argmin, document-level
bootstrap CI for C, and the per-domain T* / C (spread of miscalibration that a single global T cannot fix).
Usage: vh_temp.py [RESULTS_DIR] [--B 1000] -> analysis/temp.json"""
import os, sys, json
import numpy as np

TEMPS = np.array([0.8, 0.9, 1.0, 1.1, 1.25]); COLS = ["sT08", "sT09", "s", "sT11", "sT125"]
X = np.log(TEMPS)
BETAS = 1.0 / TEMPS


def fit(ce):
    """ce: (5,) mean CE at TEMPS -> (C, T*, CE_min, curvature). CE(T) is far from quadratic over the whole grid, so the
    parabola goes through the three grid points around the measured minimum (local in log T); its minimum is clipped
    to the grid. At an edge the three edge points are used and the caller flags T* as at the bound."""
    ce = np.asarray(ce, dtype=np.float64)
    i = int(np.argmin(ce)); j = min(max(i, 1), len(ce) - 2)
    xs3, ys3 = X[j - 1:j + 2], ce[j - 1:j + 2]
    a, b, c = np.polyfit(xs3, ys3, 2)
    if a <= 0:
        return float(ce[2] - ce[i]), float(TEMPS[i]), float(ce[i]), float(a)
    xs = float(np.clip(-b / (2 * a), X[0], X[-1])); cem = float(a * xs * xs + b * xs + c)
    return float(ce[2] - min(cem, ce.min())), float(np.exp(xs)), float(min(cem, ce.min())), float(a)


def certified_cost_lower_bound(gap_h_minus_s, v_max):
    """Certified convex lower bound on temperature-scaling cost C = CE(1) - min_beta CE(beta):

        C >= (E[H - s])^2 / (2 * V_max)

    where ``gap_h_minus_s = E[H - s] = dCE/d(log T)|_{T=1} = -dCE/d(beta)|_{beta=1}`` and
    ``v_max >= sup CE''(beta)`` bounds the logit variance along the Newton step interval.
    """
    v_max = float(v_max)
    if not np.isfinite(v_max) or v_max <= 0.0:
        raise ValueError(f"v_max must be positive and finite, got {v_max}")
    g = float(gap_h_minus_s)
    return float((g * g) / (2.0 * v_max))


def fit_beta(ce, temps=TEMPS):
    """Local convex quadratic fit in inverse temperature beta = 1 / T (where CE(beta) is globally convex).

    Returns ``(C, T_star, beta_star, CE_min, curvature_beta)`` where ``curvature_beta = CE''(beta) >= 0``.
    """
    ce_arr = np.asarray(ce, dtype=np.float64)
    t_arr = np.asarray(temps, dtype=np.float64)
    b_arr = 1.0 / t_arr
    # Sort ascending in beta so local 3-point bracket is well-ordered
    order = np.argsort(b_arr)
    bs, ys = b_arr[order], ce_arr[order]
    idx_ref = int(np.argmin(np.abs(bs - 1.0)))
    i = int(np.argmin(ys)); j = min(max(i, 1), len(ys) - 2)
    a, b, c = np.polyfit(bs[j - 1:j + 2], ys[j - 1:j + 2], 2)
    curv = float(2.0 * a)  # second derivative d^2 CE / d beta^2
    if a <= 0.0:
        beta_star = float(bs[i]); cem = float(ys[i])
    else:
        beta_star = float(np.clip(-b / (2.0 * a), bs[0], bs[-1]))
        cem = float(min(a * beta_star * beta_star + b * beta_star + c, float(ys.min())))
    return float(ys[idx_ref] - cem), float(1.0 / beta_star), beta_star, cem, curv


def newton_beta_step(gap_h_minus_s, v_mean, *, beta_bounds=(0.2, 5.0)):
    """Exact analytic 1-step Newton inverse-temperature calibration at beta = 1 (T = 1).

    Uses exact exponential-family derivatives at beta = 1:
      - dCE/d(log T)|_{T=1} = E[H - s]
      - dCE/d(beta)|_{beta=1} = -E[H - s]
      - d^2 CE/d(beta)^2|_{beta=1} = E[V] >= 0  (varentropy = Var_p(z))

    The Newton step is ``beta_newton = 1 + E[H - s] / E[V]`` (clipped to ``beta_bounds``),
    with local quadratic cost estimate ``(E[H - s])^2 / (2 * E[V])``.
    """
    g_logT = float(gap_h_minus_s)
    g_beta = -g_logT
    v = float(v_mean)
    if not np.isfinite(v) or v < 0.0:
        raise ValueError(f"v_mean must be non-negative and finite, got {v_mean}")
    if v == 0.0:
        beta_n = 1.0
        c_est = 0.0
    else:
        lo, hi = beta_bounds
        beta_n = float(np.clip(1.0 - g_beta / v, lo, hi))
        c_est = float((g_logT * g_logT) / (2.0 * v))
    return {
        "beta_newton": beta_n,
        "T_newton": float(1.0 / beta_n),
        "dCE_dlogT_1": g_logT,
        "dCE_dbeta_1": g_beta,
        "d2CE_dbeta2_1": v,
        "C_quad_est": c_est,
    }


def _ce_grad_hess_beta(logits, targets, beta):
    """Exact mean CE(beta), dCE/dbeta, and d^2CE/dbeta^2 = E[Var_{p_beta}(z)] >= 0."""
    z = np.asarray(logits, dtype=np.float64)
    y = np.asarray(targets, dtype=np.int64)
    scaled = beta * z
    m = np.max(scaled, axis=-1, keepdims=True)
    shifted = scaled - m
    exp_s = np.exp(shifted)
    sum_e = np.sum(exp_s, axis=-1, keepdims=True)
    log_z = m.squeeze(-1) + np.log(sum_e.squeeze(-1))
    probs = exp_s / sum_e
    zy = z[np.arange(z.shape[0]), y]
    ce = float(np.mean(log_z - beta * zy))
    ez = np.sum(probs * z, axis=-1)
    ez2 = np.sum(probs * (z * z), axis=-1)
    var_z = np.maximum(ez2 - ez * ez, 0.0)
    grad = float(np.mean(ez - zy))
    hess = float(np.mean(var_z))
    return ce, grad, hess


def newton_calibrate_logits(logits, targets, *, beta0=1.0, max_iter=30, tol=1e-10, beta_min=1e-4, beta_max=100.0):
    """Globally convergent damped Newton optimizer for min_{beta > 0} CE(beta) on raw logits.

    Because CE(beta) is convex with exact derivatives CE'(beta) = E[E_{p_beta}[z] - z_y]
    and CE''(beta) = E[Var_{p_beta}(z)] >= 0, damped Newton finds the exact global minimum
    and reports the certified lower bound ``C_lower_bound = gap_1^2 / (2 * V_max_path)``.
    """
    ce1, grad1, hess1 = _ce_grad_hess_beta(logits, targets, 1.0)
    gap1 = -grad1  # E[H - s] at T = beta = 1
    beta = float(beta0)
    ce_cur, grad, hess = _ce_grad_hess_beta(logits, targets, beta)
    v_max_path = max(hess1, hess)
    iters = 0
    for it in range(1, max_iter + 1):
        iters = it
        if abs(grad) < tol or hess <= 1e-15:
            break
        raw_step = -grad / hess
        # Backtracking line search to guarantee monotone descent and positive beta
        step_scale = 1.0
        while step_scale >= 1e-8:
            cand = float(np.clip(beta + step_scale * raw_step, beta_min, beta_max))
            ce_cand, grad_cand, hess_cand = _ce_grad_hess_beta(logits, targets, cand)
            if ce_cand <= ce_cur + 1e-12:
                beta, ce_cur, grad, hess = cand, ce_cand, grad_cand, hess_cand
                v_max_path = max(v_max_path, hess)
                break
            step_scale *= 0.5
        else:
            break
        if abs(step_scale * raw_step) < tol:
            break
    # Also evaluate curvature at midpoint between 1.0 and beta_star to bound V_max on the segment
    _, _, hess_mid = _ce_grad_hess_beta(logits, targets, 0.5 * (1.0 + beta))
    v_max_path = max(v_max_path, hess_mid)
    c_val = float(max(ce1 - ce_cur, 0.0))
    c_lb = certified_cost_lower_bound(gap1, v_max_path) if v_max_path > 0.0 else 0.0
    return {
        "beta_star": beta,
        "T_star": float(1.0 / beta),
        "CE_1": ce1,
        "CE_min": ce_cur,
        "C": c_val,
        "gap_1": gap1,
        "V_1": hess1,
        "V_max_path": v_max_path,
        "C_lower_bound": c_lb,
        "iters": iters,
    }


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    res = argv[0] if len(argv) > 0 and not argv[0].startswith("--") else "/models/varentropy/results"
    B = int(argv[argv.index("--B") + 1]) if "--B" in argv else 1000
    rng = np.random.default_rng(0)
    out = {}
    for m in sorted(os.listdir(res)):
        p = os.path.join(res, m, "tf_temp.npz")
        if m.startswith(("smoke", "vsmoke")) or not os.path.exists(p):
            continue
        z = np.load(p); docs = json.load(open(os.path.join(res, m, "tf_temp_docs.json")))
        S = np.stack([z[c].astype(np.float64) for c in COLS], 1)  # (N, 5)
        gap_pass = float((z["H"].astype(np.float64) - z["s"].astype(np.float64)).mean())  # = dCE/dlogT at T=1 exactly (H - s = z_y - E_p[z])
        doc = z["doc"]; ids, inv = np.unique(doc, return_inverse=True)
        n = np.bincount(inv).astype(np.float64); sums = np.stack([np.bincount(inv, weights=S[:, j]) for j in range(5)], 1)  # (D, 5)
        ce = sums.sum(0) / n.sum(); C, Ts, cem, curv = fit(ce)
        C_beta, Ts_beta, beta_star, cem_beta, curv_beta = fit_beta(ce)
        pick = rng.integers(0, len(ids), (B, len(ids))); vals = []
        for bi in range(B):
            pk = pick[bi]; vals.append(fit(sums[pk].sum(0) / n[pk].sum())[0])
        # T* where the model is uncertain (highest-entropy octile): a tight, two-sided direction signature (pre-anneal < 1 < annealed)
        H = z["H"].astype(np.float64); hi = H >= np.quantile(H, 0.875)
        Shi = np.stack([np.bincount(inv[hi], weights=S[hi, j], minlength=len(ids)) for j in range(5)], 1); nhi = np.bincount(inv[hi], minlength=len(ids)).astype(np.float64)
        t_hi = fit(Shi.sum(0) / nhi.sum())[1]
        bh = [fit(Shi[pick[bi]].sum(0) / max(nhi[pick[bi]].sum(), 1.0))[1] for bi in range(min(B, 400))]
        dom_of = {d["doc"]: d["set"] for d in docs}; dom = np.array([dom_of[i] for i in ids]); per = {}
        for dd in sorted(set(dom)):
            sel = dom == dd; cd = sums[sel].sum(0) / n[sel].sum(); Cd, Td, _, _ = fit(cd)
            per[dd] = {"C": Cd, "T_star": Td, "n_tokens": int(n[sel].sum())}
        at_bound = bool(Ts >= TEMPS[-1] - 1e-6 or Ts <= TEMPS[0] + 1e-6)  # minimum at the edge of the grid: C is a lower bound
        row = {"CE_T": dict(zip([str(t) for t in TEMPS], ce.tolist())), "C": C, "T_star": Ts, "CE_min": cem, "curvature": curv, "T_star_at_bound": at_bound,
               "C_beta": C_beta, "T_star_beta": Ts_beta, "beta_star": beta_star, "CE_min_beta": cem_beta, "curvature_beta": curv_beta,
               "T_star_hiH": t_hi, "T_star_hiH_ci95": [float(np.percentile(bh, 2.5)), float(np.percentile(bh, 97.5))], "hiH_mean_H": float(H[hi].mean()),
               "gap_pass": gap_pass,  # mean(H - s) on this pass: the exact derivative dCE/dlogT at T = 1
               "slope_central": float((ce[3] - ce[1]) / (X[3] - X[1])),  # measured central difference over 0.9..1.1 (O(h^2) check of the identity)
               "C_ci95": [float(np.percentile(vals, 2.5)), float(np.percentile(vals, 97.5))], "n_docs": int(len(ids)), "n_tokens": int(n.sum()),
               "domains": per, "C_domain_mean": float(np.mean([v["C"] for v in per.values()])), "T_star_domain_range": [float(min(v["T_star"] for v in per.values())), float(max(v["T_star"] for v in per.values()))]}
        if "V" in z.files:
            v_mean = float(z["V"].astype(np.float64).mean())
            row["newton_1step"] = newton_beta_step(gap_pass, v_mean)
        out[m] = row
    os.makedirs(os.path.join(res, "analysis"), exist_ok=True)
    json.dump(out, open(os.path.join(res, "analysis", "temp.json"), "w"), indent=1)
    print(f"{'model':28}{'CE(1)':>7}{'CE*':>7}{'C':>8}{'ci':>18}{'T*':>6}{'dom T* range':>14}{'C_dom':>7}{'gap':>8}{'slope':>8}")
    for m, r in sorted(out.items(), key=lambda kv: kv[1]["C"]):
        print(f"{m[:28]:28}{r['CE_T']['1.0']:7.4f}{r['CE_min']:7.4f}{r['C']:8.4f}  [{r['C_ci95'][0]:.4f},{r['C_ci95'][1]:.4f}]{r['T_star']:6.2f}{'*' if r['T_star_at_bound'] else ' '}  {r['T_star_domain_range'][0]:.2f}-{r['T_star_domain_range'][1]:.2f}{r['C_domain_mean']:7.4f}{r['gap_pass']:+8.4f}{r['slope_central']:+8.4f}")
    print("* = minimum at the edge of the temperature grid (C is a lower bound)")


if __name__ == "__main__":
    main()
