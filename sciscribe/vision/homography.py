"""8-DoF planar homography: normalised DLT, Gauss-Newton refinement, reprojection check.

Pure Python by default (tiny 8x8 / 9x9 systems); uses NumPy's SVD when
NumPy is importable.  Matrices are 3x3 nested lists, H maps src -> dst.
"""
from __future__ import annotations

import math
from typing import Sequence

Pt = tuple[float, float]
Mat = list[list[float]]

try:  # optional acceleration / cross-check
    import numpy as _np  # type: ignore
except ImportError:  # pragma: no cover - exercised on machines without numpy
    _np = None


def solve_linear(A: list[list[float]], b: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting (square, non-singular)."""
    n = len(A)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for c in range(n):
        piv = max(range(c, n), key=lambda r: abs(M[r][c]))
        if abs(M[piv][c]) < 1e-14:
            raise ValueError("singular system (degenerate point configuration)")
        M[c], M[piv] = M[piv], M[c]
        inv = 1.0 / M[c][c]
        for r in range(c + 1, n):
            f = M[r][c] * inv
            if f:
                Mr, Mc = M[r], M[c]
                for k in range(c, n + 1):
                    Mr[k] -= f * Mc[k]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        x[r] = (M[r][n] - sum(M[r][k] * x[k] for k in range(r + 1, n))) / M[r][r]
    return x


def matmul(A: Mat, B: Mat) -> Mat:
    return [[sum(A[i][k] * B[k][j] for k in range(3)) for j in range(3)] for i in range(3)]


def inv3(H: Mat) -> Mat:
    a, b, c = H[0]
    d, e, f = H[1]
    g, h, i = H[2]
    det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
    if abs(det) < 1e-18:
        raise ValueError("singular homography")
    return [[(e * i - f * h) / det, (c * h - b * i) / det, (b * f - c * e) / det],
            [(f * g - d * i) / det, (a * i - c * g) / det, (c * d - a * f) / det],
            [(d * h - e * g) / det, (b * g - a * h) / det, (a * e - b * d) / det]]


def apply(H: Mat, p: Pt) -> Pt:
    x, y = p
    w = H[2][0] * x + H[2][1] * y + H[2][2]
    return ((H[0][0] * x + H[0][1] * y + H[0][2]) / w, (H[1][0] * x + H[1][1] * y + H[1][2]) / w)


def normalise_h(H: Mat) -> Mat:
    s = H[2][2] if abs(H[2][2]) > 1e-12 else 1.0
    return [[v / s for v in row] for row in H]


def _norm_transform(pts: Sequence[Pt]) -> Mat:
    n = len(pts)
    cx = sum(p[0] for p in pts) / n
    cy = sum(p[1] for p in pts) / n
    md = sum(math.hypot(p[0] - cx, p[1] - cy) for p in pts) / n or 1.0
    s = math.sqrt(2) / md
    return [[s, 0, -s * cx], [0, s, -s * cy], [0, 0, 1]]


def find_homography(src: Sequence[Pt], dst: Sequence[Pt], refine: bool = True) -> Mat:
    """Least-squares homography with Hartley normalisation (>= 4 correspondences)."""
    if len(src) != len(dst) or len(src) < 4:
        raise ValueError("need >= 4 point correspondences")
    Ts, Td = _norm_transform(src), _norm_transform(dst)
    s2 = [apply(Ts, p) for p in src]
    d2 = [apply(Td, p) for p in dst]
    if _np is not None:
        rows = []
        for (x, y), (u, v) in zip(s2, d2):
            rows.append([-x, -y, -1, 0, 0, 0, u * x, u * y, u])
            rows.append([0, 0, 0, -x, -y, -1, v * x, v * y, v])
        _, _, vt = _np.linalg.svd(_np.array(rows, dtype=float))
        h = vt[-1]
        Hn = [[float(h[0]), float(h[1]), float(h[2])], [float(h[3]), float(h[4]), float(h[5])],
              [float(h[6]), float(h[7]), float(h[8])]]
    else:
        AtA = [[0.0] * 8 for _ in range(8)]
        Atb = [0.0] * 8
        for (x, y), (u, v) in zip(s2, d2):
            for row, rhs in (([x, y, 1, 0, 0, 0, -u * x, -u * y], u), ([0, 0, 0, x, y, 1, -v * x, -v * y], v)):
                for i in range(8):
                    ri = row[i]
                    if ri:
                        Atb[i] += ri * rhs
                        for j in range(8):
                            AtA[i][j] += ri * row[j]
        h = solve_linear(AtA, Atb)
        Hn = [[h[0], h[1], h[2]], [h[3], h[4], h[5]], [h[6], h[7], 1.0]]
    H = normalise_h(matmul(inv3(Td), matmul(Hn, Ts)))
    if refine and len(src) > 4:
        H = refine_homography(H, src, dst)
    return H


def refine_homography(H: Mat, src: Sequence[Pt], dst: Sequence[Pt], iters: int = 8) -> Mat:
    """Gauss-Newton on the geometric (dst-space) reprojection error."""
    h = [H[0][0], H[0][1], H[0][2], H[1][0], H[1][1], H[1][2], H[2][0], H[2][1]]
    for _ in range(iters):
        JtJ = [[0.0] * 8 for _ in range(8)]
        Jtr = [0.0] * 8
        for (x, y), (u, v) in zip(src, dst):
            w = h[6] * x + h[7] * y + 1.0
            px = (h[0] * x + h[1] * y + h[2]) / w
            py = (h[3] * x + h[4] * y + h[5]) / w
            rx, ry = u - px, v - py
            jx = [x / w, y / w, 1 / w, 0, 0, 0, -px * x / w, -px * y / w]
            jy = [0, 0, 0, x / w, y / w, 1 / w, -py * x / w, -py * y / w]
            for i in range(8):
                Jtr[i] += jx[i] * rx + jy[i] * ry
                for j in range(8):
                    JtJ[i][j] += jx[i] * jx[j] + jy[i] * jy[j]
        for i in range(8):
            JtJ[i][i] *= 1.0 + 1e-9
        try:
            dh = solve_linear(JtJ, Jtr)
        except ValueError:
            break
        h = [a + b for a, b in zip(h, dh)]
        if max(abs(v) for v in dh) < 1e-12:
            break
    return [[h[0], h[1], h[2]], [h[3], h[4], h[5]], [h[6], h[7], 1.0]]


def reprojection_errors(H: Mat, src: Sequence[Pt], dst: Sequence[Pt]) -> list[float]:
    return [math.hypot(q[0] - r[0], q[1] - r[1]) for q, r in zip((apply(H, p) for p in src), dst)]


def rms(values: Sequence[float]) -> float:
    return math.sqrt(sum(v * v for v in values) / len(values)) if values else 0.0
