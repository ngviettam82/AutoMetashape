# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Pure-Python 3x3 eigensolver, SVD, and exact Umeyama Sim(3) solver (zero third-party deps)."""

from __future__ import annotations

import math


def mat3_mul(a: list[list[float]], b: list[list[float]]) -> list[list[float]]:
    """Multiply two 3x3 row-major matrices."""
    return [[sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)] for i in range(3)]


def mat3_t(a: list[list[float]]) -> list[list[float]]:
    """Transpose a 3x3 matrix."""
    return [[a[j][i] for j in range(3)] for i in range(3)]


def mat3_vec(a: list[list[float]], v: list[float]) -> list[float]:
    """Multiply a 3x3 matrix by a 3-vector."""
    return [a[i][0] * v[0] + a[i][1] * v[1] + a[i][2] * v[2] for i in range(3)]


def mat3_det(a: list[list[float]]) -> float:
    """Compute the determinant of a 3x3 matrix."""
    return (
        a[0][0] * (a[1][1] * a[2][2] - a[1][2] * a[2][1])
        - a[0][1] * (a[1][0] * a[2][2] - a[1][2] * a[2][0])
        + a[0][2] * (a[1][0] * a[2][1] - a[1][1] * a[2][0])
    )


def jacobi_eig_sym3(sym: list[list[float]], max_iter: int = 50) -> tuple[list[float], list[list[float]]]:
    """Compute descending eigenvalues and column eigenvectors of a real 3x3 symmetric matrix."""
    if any(not math.isfinite(x) for row in sym for x in row):
        return [0.0, 0.0, 0.0], [[1.0 if i == j else 0.0 for j in range(3)] for i in range(3)]
    a = [row[:] for row in sym]
    v = [[1.0 if i == j else 0.0 for j in range(3)] for i in range(3)]

    for _ in range(max_iter):
        p, q = 0, 1
        max_off = abs(a[0][1])
        for i, j in ((0, 2), (1, 2)):
            if abs(a[i][j]) > max_off:
                max_off = abs(a[i][j])
                p, q = i, j
        max_diag = max(abs(a[0][0]), abs(a[1][1]), abs(a[2][2]), 1e-300)
        if max_off <= max_diag * 1e-15:
            break

        diff = a[q][q] - a[p][p]
        if abs(a[p][q]) < abs(diff) * 1e-36:
            t_val = a[p][q] / diff
        else:
            phi = diff / (2.0 * a[p][q])
            t_val = 1.0 / (abs(phi) + math.sqrt(phi * phi + 1.0))
            if phi < 0.0:
                t_val = -t_val
        c_val = 1.0 / math.sqrt(1.0 + t_val * t_val)
        s_val = t_val * c_val
        tau = s_val / (1.0 + c_val)

        apq = a[p][q]
        a[p][q] = 0.0
        a[q][p] = 0.0
        a[p][p] -= t_val * apq
        a[q][q] += t_val * apq
        for r in range(3):
            if r != p and r != q:
                arp = a[r][p]
                arq = a[r][q]
                a[r][p] = arp - s_val * (arq + tau * arp)
                a[p][r] = a[r][p]
                a[r][q] = arq + s_val * (arp - tau * arq)
                a[q][r] = a[r][q]
        for r in range(3):
            vrp = v[r][p]
            vrq = v[r][q]
            v[r][p] = vrp - s_val * (vrq + tau * vrp)
            v[r][q] = vrq + s_val * (vrp - tau * vrq)

    evals = [a[0][0], a[1][1], a[2][2]]
    order = sorted(range(3), key=lambda idx: evals[idx], reverse=True)
    evals_sorted = [evals[i] for i in order]
    v_sorted = [[v[row][i] for i in order] for row in range(3)]
    return evals_sorted, v_sorted


def svd3(mat: list[list[float]]) -> tuple[list[list[float]], list[float], list[list[float]]]:
    """Compute exact 3x3 SVD ``mat = U @ diag(S) @ Vt`` in pure Python."""
    if any(not math.isfinite(x) for row in mat for x in row):
        eye = [[1.0 if i == j else 0.0 for j in range(3)] for i in range(3)]
        return eye, [0.0, 0.0, 0.0], [row[:] for row in eye]
    scale_m = max((abs(x) for row in mat for x in row), default=0.0)
    if not math.isfinite(scale_m) or scale_m == 0.0:
        eye = [[1.0 if i == j else 0.0 for j in range(3)] for i in range(3)]
        return eye, [0.0, 0.0, 0.0], [row[:] for row in eye]

    mat_s = [[x / scale_m for x in row] for row in mat]
    ata = mat3_mul(mat3_t(mat_s), mat_s)
    evals, v_mat = jacobi_eig_sym3(ata)
    s_norm = [math.sqrt(max(ev, 0.0)) for ev in evals]

    s_eps = max(s_norm[0] * 1e-7, 1e-300)
    u_cols: list[list[float]] = []
    for k in range(3):
        v_col = [v_mat[r][k] for r in range(3)]
        if s_norm[k] > s_eps:
            mv = mat3_vec(mat_s, v_col)
            u_cols.append([x / s_norm[k] for x in mv])
        else:
            u_cols.append([0.0, 0.0, 0.0])

    def _norm(vec: list[float]) -> float:
        return math.sqrt(sum(x * x for x in vec))

    def _dot(v1: list[float], v2: list[float]) -> float:
        return sum(a * b for a, b in zip(v1, v2))

    def _cross(v1: list[float], v2: list[float]) -> list[float]:
        return [
            v1[1] * v2[2] - v1[2] * v2[1],
            v1[2] * v2[0] - v1[0] * v2[2],
            v1[0] * v2[1] - v1[1] * v2[0],
        ]

    for k in range(3):
        for j in range(k):
            proj = _dot(u_cols[k], u_cols[j])
            u_cols[k] = [u_cols[k][idx] - proj * u_cols[j][idx] for idx in range(3)]
        n_k = _norm(u_cols[k])
        if s_norm[k] > s_eps and n_k > 1e-7:
            u_cols[k] = [x / n_k for x in u_cols[k]]
            continue
        s_norm[k] = 0.0
        completed = False
        if k == 2:
            c2 = _cross(u_cols[0], u_cols[1])
            for j in range(2):
                proj = _dot(c2, u_cols[j])
                c2 = [c2[idx] - proj * u_cols[j][idx] for idx in range(3)]
            nc2 = _norm(c2)
            if nc2 > 1e-9:
                u_cols[2] = [x / nc2 for x in c2]
                completed = True
        if not completed:
            best_cand = [1.0, 0.0, 0.0]
            best_len = -1.0
            for axis in ([1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]):
                cand = axis[:]
                for j in range(k):
                    proj = _dot(cand, u_cols[j])
                    cand = [cand[idx] - proj * u_cols[j][idx] for idx in range(3)]
                clen = _norm(cand)
                if clen > best_len:
                    best_len = clen
                    best_cand = cand
            u_cols[k] = [x / max(best_len, 1e-12) for x in best_cand]

    u_mat = [[u_cols[col][row] for col in range(3)] for row in range(3)]
    vt_mat = mat3_t(v_mat)
    s_vals = [sv * scale_m for sv in s_norm]
    return u_mat, s_vals, vt_mat


def fit_sim3_umeyama_3d(
    src_pts: list[tuple[float, float, float]],
    dst_pts: list[tuple[float, float, float]],
    with_scale: bool = True,
) -> tuple[list[list[float]], float, float]:
    """Fit exact 4x4 Sim(3) transform ``dst ≈ T @ src`` in pure Python.

    Returns:
        Tuple of ``(T_4x4, scale, max_fit_error_m)``.
    """
    n = len(src_pts)
    if n < 3 or len(dst_pts) != n:
        raise ValueError("fit_sim3_umeyama_3d requires >= 3 paired 3D points")
    for sp, dp in zip(src_pts, dst_pts):
        if any(not math.isfinite(v) for v in (sp[0], sp[1], sp[2], dp[0], dp[1], dp[2])):
            raise ValueError("Non-finite coordinate in fit_sim3_umeyama_3d")

    mu_s = [sum(p[i] for p in src_pts) / n for i in range(3)]
    mu_d = [sum(p[i] for p in dst_pts) / n for i in range(3)]

    xc = [[p[i] - mu_s[i] for i in range(3)] for p in src_pts]
    yc = [[p[i] - mu_d[i] for i in range(3)] for p in dst_pts]

    cov = [[0.0, 0.0, 0.0] for _ in range(3)]
    var_s = 0.0
    for xs, yd in zip(xc, yc):
        var_s += xs[0] * xs[0] + xs[1] * xs[1] + xs[2] * xs[2]
        for i in range(3):
            for j in range(3):
                cov[i][j] += yd[i] * xs[j]
    var_s /= n
    for i in range(3):
        for j in range(3):
            cov[i][j] /= n

    if any(not math.isfinite(v) for row in cov for v in row):
        raise ValueError("Non-finite covariance matrix in fit_sim3_umeyama_3d")

    u_mat, s_vals, vt_mat = svd3(cov)
    sign = [1.0, 1.0, 1.0]
    if mat3_det(u_mat) * mat3_det(vt_mat) < 0.0:
        sign[2] = -1.0
    sign_mat = [[sign[0], 0.0, 0.0], [0.0, sign[1], 0.0], [0.0, 0.0, sign[2]]]
    rot = mat3_mul(mat3_mul(u_mat, sign_mat), vt_mat)

    if with_scale:
        if not math.isfinite(var_s) or var_s <= 0.0:
            raise ValueError("Degenerate zero-variance source point set in fit_sim3_umeyama_3d")
        scale = sum(s_vals[i] * sign[i] for i in range(3)) / var_s
    else:
        scale = 1.0

    r_mu_s = mat3_vec(rot, mu_s)
    trans = [mu_d[i] - scale * r_mu_s[i] for i in range(3)]
    if not math.isfinite(scale) or any(not math.isfinite(v) for v in trans):
        raise ValueError("Non-finite Sim(3) transform in fit_sim3_umeyama_3d")

    t_mat = [
        [scale * rot[0][0], scale * rot[0][1], scale * rot[0][2], trans[0]],
        [scale * rot[1][0], scale * rot[1][1], scale * rot[1][2], trans[1]],
        [scale * rot[2][0], scale * rot[2][1], scale * rot[2][2], trans[2]],
        [0.0, 0.0, 0.0, 1.0],
    ]

    max_err = 0.0
    for sp, dp in zip(src_pts, dst_pts):
        pred = [t_mat[i][0] * sp[0] + t_mat[i][1] * sp[1] + t_mat[i][2] * sp[2] + t_mat[i][3] for i in range(3)]
        err = math.hypot(pred[0] - dp[0], pred[1] - dp[1], pred[2] - dp[2])
        if not math.isfinite(err):
            raise ValueError("Non-finite residual error in fit_sim3_umeyama_3d")
        if err > max_err:
            max_err = err

    return t_mat, scale, max_err
