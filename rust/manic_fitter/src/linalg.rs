//! Small dense linear algebra routines for variable projection and TRF.
//!
//! Matrices are stored row-major: element `(i, j)` of an `(m, n)` matrix is at
//! `i * n + j`. Dimensions here are small (`dim <= 6` for Gram systems,
//! `n <= 15` for Jacobian SVDs), so simple allocation-light routines are fast
//! and exact.

/// Dot product of `v` with each column of the column-major `cols` (length `m`).
///
/// Up to four sums run side by side, because one ordered sum waits on every
/// addition. Each still adds its rows in order, as a plain loop would.
pub fn dot_columns(v: &[f64], cols: &[f64], m: usize, out: &mut [f64]) {
    for (cols, out) in cols.chunks(4 * m).zip(out.chunks_mut(4)) {
        match out.len() {
            1 => dot_block::<1>(v, cols, m, out),
            2 => dot_block::<2>(v, cols, m, out),
            3 => dot_block::<3>(v, cols, m, out),
            _ => dot_block::<4>(v, cols, m, out),
        }
    }
}

#[inline]
fn dot_block<const N: usize>(v: &[f64], cols: &[f64], m: usize, out: &mut [f64]) {
    let v = &v[..m];
    let cols: [&[f64]; N] = std::array::from_fn(|j| &cols[j * m..(j + 1) * m]);
    let mut acc = [0.0; N];
    for i in 0..m {
        for j in 0..N {
            acc[j] += v[i] * cols[j][i];
        }
    }
    out.copy_from_slice(&acc);
}

/// `y += a x`.
pub fn add_scaled(y: &mut [f64], a: f64, x: &[f64]) {
    for (yi, xi) in y.iter_mut().zip(x) {
        *yi += a * xi;
    }
}

/// Apply `H = I - tau v v^T` to each column of the column-major `cols`.
fn reflect_columns(v: &[f64], tau: f64, cols: &mut [f64], m: usize, dots: &mut [f64]) {
    let dots = &mut dots[..cols.len() / m];
    dot_columns(v, cols, m, dots);
    for (col, dot) in cols.chunks_exact_mut(m).zip(dots) {
        let scale = tau * *dot;
        add_scaled(col, -scale, v);
    }
}

/// Columns `p < q` of a column-major matrix with `n` rows.
fn column_pair(cols: &mut [f64], p: usize, q: usize, n: usize) -> (&mut [f64], &mut [f64]) {
    let (left, right) = cols.split_at_mut(q * n);
    (&mut left[p * n..(p + 1) * n], &mut right[..n])
}

fn rotate(p: &mut [f64], q: &mut [f64], c: f64, s: f64) {
    for (x, y) in p.iter_mut().zip(q) {
        (*x, *y) = (c * *x - s * *y, s * *x + c * *y);
    }
}

/// Solve `A X = B` in place using Gaussian elimination with partial pivoting.
///
/// `a` is `dim x dim` row-major, `b` is `dim x nrhs` row-major.
/// Returns `false` if a singular/non-finite pivot is encountered.
pub fn solve_linear_system(a: &mut [f64], b: &mut [f64], dim: usize, nrhs: usize) -> bool {
    for k in 0..dim {
        // Partial pivoting on column k.
        let mut pivot_row = k;
        let mut pivot_abs = a[k * dim + k].abs();
        for i in (k + 1)..dim {
            let v = a[i * dim + k].abs();
            if v > pivot_abs {
                pivot_abs = v;
                pivot_row = i;
            }
        }
        if !pivot_abs.is_finite() || pivot_abs == 0.0 {
            return false;
        }
        if pivot_row != k {
            for j in k..dim {
                a.swap(k * dim + j, pivot_row * dim + j);
            }
            for j in 0..nrhs {
                b.swap(k * nrhs + j, pivot_row * nrhs + j);
            }
        }
        let pivot = a[k * dim + k];
        for i in (k + 1)..dim {
            let factor = a[i * dim + k] / pivot;
            if factor == 0.0 {
                continue;
            }
            a[i * dim + k] = 0.0;
            for j in (k + 1)..dim {
                a[i * dim + j] -= factor * a[k * dim + j];
            }
            let (above, below) = b.split_at_mut(i * nrhs);
            add_scaled(&mut below[..nrhs], -factor, &above[k * nrhs..(k + 1) * nrhs]);
        }
    }

    // Back-substitution.
    for k in (0..dim).rev() {
        let diag = a[k * dim + k];
        if !diag.is_finite() || diag == 0.0 {
            return false;
        }
        let (above, below) = b.split_at_mut((k + 1) * nrhs);
        let row_k = &mut above[k * nrhs..];
        for (col, solved) in ((k + 1)..dim).zip(below.chunks_exact(nrhs)) {
            add_scaled(row_k, -a[k * dim + col], solved);
        }
        for v in row_k {
            *v /= diag;
        }
    }
    true
}

/// Thin SVD `A = U diag(s) V^T` for `m x n` row-major `A` with `m >= n`.
///
/// Uses Householder QR (`A = Q R`) followed by one-sided Jacobi SVD on the
/// tiny `n x n` upper-triangular factor `R`. Returns `(U, s, V)` where:
/// - `U` is `m x n` column-major with orthonormal columns,
/// - `s` is length `n` sorted in descending order (`s[0] >= ... >= s[n-1] >= 0`),
/// - `V` is `n x n` row-major (NOT transposed, matching `V = VT.T` in SciPy's TRF).
pub fn thin_svd(a: &[f64], m: usize, n: usize) -> Option<(Vec<f64>, Vec<f64>, Vec<f64>)> {
    if n == 0 || m < n {
        return None;
    }

    // Step 1: Householder QR factorization of A (m x n).
    // Store working matrix column-major `qr_cols[col][row]` for cache-friendly inner loops.
    let mut qr = vec![0.0; m * n];
    for i in 0..m {
        for j in 0..n {
            qr[j * m + i] = a[i * n + j];
        }
    }
    let mut taus = vec![0.0; n];
    let mut dots = vec![0.0; n];
    let mut r_mat = vec![0.0; n * n]; // row-major n x n

    for k in 0..n {
        let col = &mut qr[k * m..(k + 1) * m];
        let mut norm_sq = 0.0;
        for &v in &col[k..m] {
            norm_sq += v * v;
        }
        let norm = norm_sq.sqrt();
        if !norm.is_finite() {
            return None;
        }
        if norm == 0.0 {
            taus[k] = 0.0;
            r_mat[k * n + k] = 0.0;
            for j in (k + 1)..n {
                r_mat[k * n + j] = qr[j * m + k];
            }
            continue;
        }
        let x0 = col[k];
        let alpha = if x0 >= 0.0 { -norm } else { norm };
        let v0 = x0 - alpha;
        // Scale Householder vector v so v[0] = 1.
        let mut v_tail_sq = 0.0;
        for val in &mut col[(k + 1)..m] {
            *val /= v0;
            v_tail_sq += (*val) * (*val);
        }
        // The entries above row k are already in R. Zeroed, they leave H_k full length.
        col[..k].fill(0.0);
        col[k] = 1.0;
        let tau = 2.0 / (1.0 + v_tail_sq);
        taus[k] = tau;
        r_mat[k * n + k] = alpha;

        // Apply H_k = I - tau v v^T to remaining columns j = k+1 .. n.
        let (left, right) = qr.split_at_mut((k + 1) * m);
        reflect_columns(&left[k * m..], tau, right, m, &mut dots);
        for j in (k + 1)..n {
            r_mat[k * n + j] = right[(j - k - 1) * m + k];
        }
    }

    // Form thin Q (m x n) stored column-major `q_cols[col * m + row]`.
    let mut q_cols = vec![0.0; m * n];
    for j in 0..n {
        q_cols[j * m + j] = 1.0;
    }
    for k in (0..n).rev() {
        let tau = taus[k];
        if tau == 0.0 {
            continue;
        }
        reflect_columns(&qr[k * m..(k + 1) * m], tau, &mut q_cols[k * m..], m, &mut dots);
    }

    // Step 2: One-sided Jacobi SVD on R (n x n).
    // Work with columns of W = R * V (initially R) and V (initially I).
    let mut w_cols = vec![0.0; n * n]; // col-major: col j is w_cols[j*n..(j+1)*n]
    for i in 0..n {
        for j in 0..n {
            w_cols[j * n + i] = r_mat[i * n + j];
        }
    }
    let mut v_cols = vec![0.0; n * n]; // col-major: col j is v_cols[j*n..(j+1)*n]
    for j in 0..n {
        v_cols[j * n + j] = 1.0;
    }

    let max_sweeps = 60;
    // Inner products of length n carry O(n * eps) roundoff, so a 1*eps
    // cutoff can spin forever on an already-orthogonalized pair.
    let tol = (n.max(4) as f64) * f64::EPSILON;
    let mut jacobi_converged = false;
    for _sweep in 0..max_sweeps {
        let mut converged = true;
        for p in 0..n {
            for q in (p + 1)..n {
                let mut a_pp = 0.0;
                let mut a_qq = 0.0;
                let mut a_pq = 0.0;
                let (wp_col, wq_col) = column_pair(&mut w_cols, p, q, n);
                for (&wp, &wq) in wp_col.iter().zip(wq_col.iter()) {
                    a_pp += wp * wp;
                    a_qq += wq * wq;
                    a_pq += wp * wq;
                }
                if a_pq.abs() <= tol * (a_pp * a_qq).sqrt() {
                    continue;
                }
                converged = false;
                let zeta = (a_qq - a_pp) / (2.0 * a_pq);
                let t = if zeta >= 0.0 {
                    1.0 / (zeta + (1.0 + zeta * zeta).sqrt())
                } else {
                    -1.0 / (-zeta + (1.0 + zeta * zeta).sqrt())
                };
                let c = 1.0 / (1.0 + t * t).sqrt();
                let s_rot = c * t;

                rotate(wp_col, wq_col, c, s_rot);
                let (vp_col, vq_col) = column_pair(&mut v_cols, p, q, n);
                rotate(vp_col, vq_col, c, s_rot);
            }
        }
        if converged {
            jacobi_converged = true;
            break;
        }
    }
    if !jacobi_converged {
        return None;
    }

    // Extract singular values and normalize columns of W into U_R.
    let mut s_vals = vec![0.0; n];
    for j in 0..n {
        let mut norm_sq = 0.0;
        for i in 0..n {
            let val = w_cols[j * n + i];
            norm_sq += val * val;
        }
        let sigma = norm_sq.sqrt();
        if !sigma.is_finite() {
            return None;
        }
        s_vals[j] = sigma;
        if sigma > 0.0 {
            let inv = 1.0 / sigma;
            for i in 0..n {
                w_cols[j * n + i] *= inv;
            }
        }
    }

    // Sort singular values descending.
    let mut order: Vec<usize> = (0..n).collect();
    order.sort_by(|&i, &j| {
        s_vals[j]
            .partial_cmp(&s_vals[i])
            .unwrap_or(std::cmp::Ordering::Equal)
    });

    let mut s_sorted = vec![0.0; n];
    let mut u_r_cols = vec![0.0; n * n];
    let mut v_row_major = vec![0.0; n * n];
    for (new_j, &old_j) in order.iter().enumerate() {
        s_sorted[new_j] = s_vals[old_j];
        for i in 0..n {
            u_r_cols[new_j * n + i] = w_cols[old_j * n + i];
            v_row_major[i * n + new_j] = v_cols[old_j * n + i];
        }
    }

    // Zero singular values leave their U_R column zero; solve_lsq_trust_region
    // multiplies uf[j] by s[j] = 0 so null-space U columns never enter the step.
    // Multiply U = Q * U_R (m x n).
    let mut u_cols = vec![0.0; m * n];
    for j in 0..n {
        let ur_col = &u_r_cols[j * n..(j + 1) * n];
        for k in 0..n {
            let coef = ur_col[k];
            if coef == 0.0 {
                continue;
            }
            let q_col = &q_cols[k * m..(k + 1) * m];
            add_scaled(&mut u_cols[j * m..(j + 1) * m], coef, q_col);
        }
    }

    Some((u_cols, s_sorted, v_row_major))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn solve_3x3_system() {
        let mut a = vec![2.0, 1.0, -1.0, -3.0, -1.0, 2.0, -2.0, 1.0, 2.0];
        let mut b = vec![8.0, -11.0, -3.0];
        assert!(solve_linear_system(&mut a, &mut b, 3, 1));
        assert!((b[0] - 2.0).abs() < 1e-12);
        assert!((b[1] - 3.0).abs() < 1e-12);
        assert!((b[2] - (-1.0)).abs() < 1e-12);
    }

    #[test]
    fn thin_svd_reconstructs_rectangular_and_rank_deficient() {
        let m = 6;
        let n = 3;
        let a = vec![
            1.0, 2.0, 3.0,
            4.0, 5.0, 6.0,
            7.0, 8.0, 10.0,
            2.0, 1.0, 0.5,
            -1.0, 3.0, 2.0,
            0.5, -2.0, 4.0,
        ];
        let (u, s, v) = thin_svd(&a, m, n).expect("svd");
        assert!(s[0] >= s[1] && s[1] >= s[2] && s[2] > 0.0);
        // Reconstruct U diag(s) V^T and compare with A.
        for i in 0..m {
            for j in 0..n {
                let mut acc = 0.0;
                for k in 0..n {
                    acc += u[k * m + i] * s[k] * v[j * n + k];
                }
                assert!((acc - a[i * n + j]).abs() < 1e-12);
            }
        }
        // Rank-deficient matrix (col 2 = col 0 + col 1).
        let rank_def = vec![
            1.0, 2.0, 3.0,
            4.0, 5.0, 9.0,
            7.0, 8.0, 15.0,
            2.0, 1.0, 3.0,
        ];
        let (u2, s2, v2) = thin_svd(&rank_def, 4, 3).expect("rank-def svd");
        assert!(s2[2] < 1e-12);
        for i in 0..4 {
            for j in 0..3 {
                let mut acc = 0.0;
                for k in 0..3 {
                    acc += u2[k * 4 + i] * s2[k] * v2[j * 3 + k];
                }
                assert!((acc - rank_def[i * 3 + j]).abs() < 1e-12);
            }
        }
    }

    #[test]
    fn thin_svd_handles_zero_leading_and_middle_columns() {
        // Zero leading column: [[0, 1], [0, 0], [0, 0]]
        let a = vec![0.0, 1.0, 0.0, 0.0, 0.0, 0.0];
        let (u, s, v) = thin_svd(&a, 3, 2).expect("zero leading col");
        assert!((s[0] - 1.0).abs() < 1e-12);
        assert!(s[1].abs() < 1e-12);
        for i in 0..3 {
            for j in 0..2 {
                let acc: f64 = (0..2).map(|k| u[k * 3 + i] * s[k] * v[j * 2 + k]).sum();
                assert!((acc - a[i * 2 + j]).abs() < 1e-12);
            }
        }

        // Zero middle column in 4x3 matrix.
        let b = vec![
            1.0, 0.0, 2.0,
            0.0, 0.0, 3.0,
            4.0, 0.0, -1.0,
            2.0, 0.0, 5.0,
        ];
        let (u2, s2, v2) = thin_svd(&b, 4, 3).expect("zero middle col");
        assert!(s2[2].abs() < 1e-12);
        for i in 0..4 {
            for j in 0..3 {
                let acc: f64 = (0..3).map(|k| u2[k * 4 + i] * s2[k] * v2[j * 3 + k]).sum();
                assert!((acc - b[i * 3 + j]).abs() < 1e-12);
            }
        }
    }
}
