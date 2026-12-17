"""SR が当たる壁 (ガスケットとフランジなど) の 3 次元の定常の熱伝導を、有限体積法で解く。

synrad3d の光子が最後に当たった位置とエネルギーをそのまま熱源にするので、SR の分布 (s と縦の向き) が入る。
形は「平らな壁の面から奥へ厚みのある直方体」で近似する (曲面や水路の形は近似)。

座標 (すべて mm):
  u : 壁に沿ってビームの向き。u = 0 が熱源の部品の上流の面 (--s-face)
  v : 縦 |y|。y = 0 で上下対称とし、y >= 0 の半分だけ解く
  w : 壁の面から奥 (外) への深さ
形:
  u = 0〜gasket の層:ガスケット (k_gasket)。その下流の面にガスケットと本体の接触 (h_contact)
  その先 u = length まで:本体 (k_body)、深さ depth。--neck u0,u1,厚さ で、u0〜u1 だけ厚さを薄くする (複数可)
  u = length の面の w = w0〜w1 が水路の壁 (h_water、--flow と --channel から Gnielinski で求めるか --h-water で与える)
  ほかの面は断熱 (上流の面へは熱が逃げない、と保守的にとる)
熱源:|x1| が壁の付近 (|x1| > |x_wall| − 20 mm、壁の側だけ) で u = 0〜length に当たった光子。
  出っ張りの面 (u = 0) に当たった光子は、その深さ (|x1| − (|x_wall| − protrusion)) のセルに入れる。

例 (LER の D02V1 の上流のガスケット、0.1 mm の出っ張り、Cu / Cr-Cu、7 mm 角の水路に 5 L/min):
    python wall_heat3d.py 'v9/gsk/off/s*/photons.npz' --s-face 2930.0736 --x-wall -110 --protrusion 0.1 \\
        --gasket 1 --k-gasket 390 --k-body 320 --h-contact 3e4 --length 55 --depth 25 --neck 35,50,7.5 \\
        --water 0.5,7.5 --flow 5 --channel 7,7 --out T.npz
"""
from __future__ import annotations
import argparse
import numpy as np
import scipy.sparse as sp
import scipy.sparse.linalg as sla
from photons import load
from water import film_coefficient


def edges(pts):
    """[(区間の終わり, 刻み)] からセルの境目を作る。"""
    e = [0.0]
    for xe, dx in pts:
        n = max(1, int(round((xe - e[-1]) / dx)))
        e += list(np.linspace(e[-1], xe, n + 1)[1:])
    return np.array(e)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('photons', help="photons.npz の glob (引用符で囲む)")
    p.add_argument('--I', type=float, default=1.0, help='ビーム電流 [A]')
    p.add_argument('--s-face', type=float, required=True, help='熱源の部品の上流の面の s [m] (u = 0)')
    p.add_argument('--x-wall', type=float, required=True, help='壁の x [mm] (−x の壁なら負)')
    p.add_argument('--protrusion', type=float, default=0.0, help='ガスケットの出っ張り [mm]')
    p.add_argument('--gasket', type=float, default=1.0, help='ガスケットの層の厚さ (u の向き) [mm]')
    p.add_argument('--k-gasket', type=float, default=390.0); p.add_argument('--k-body', type=float, default=320.0)
    p.add_argument('--h-contact', type=float, default=3e4, help='ガスケットと本体の接触 [W/m^2/K]')
    p.add_argument('--length', type=float, default=55.0, help='u = 0 から水路の壁まで [mm]')
    p.add_argument('--depth', type=float, default=25.0, help='本体の深さ [mm]')
    p.add_argument('--neck', action='append', default=[], help='u0,u1,厚さ [mm] (薄い所、複数可)')
    p.add_argument('--water', default='0.5,7.5', help='水路の壁の深さの範囲 w0,w1 [mm]')
    p.add_argument('--h-water', type=float, help='水の膜の熱伝達率 [W/m^2/K]')
    p.add_argument('--flow', type=float, help='流量 [L/min] (--h-water が無いとき)')
    p.add_argument('--channel', default='7,7', help='水路の断面 a,b [mm]')
    p.add_argument('--half-width', type=float, default=60.0, help='縦の計算範囲 |y| [mm]')
    p.add_argument('--cell', type=float, default=0.1, help='熱源の付近のセルの大きさ [mm] (0.05 で収束の確認)')
    p.add_argument('--out', help='温度の分布を保存する npz')
    a = p.parse_args()

    if a.h_water is None:
        if a.flow is None: p.error('--h-water か --flow が要る')
        ch = [float(x) for x in a.channel.split(',')]
        r = film_coefficient(a.flow, ch[0], ch[1] if len(ch) > 1 else None); hw = r['h']
        print(f"water: {a.flow} L/min, v = {r['v']:.2f} m/s, Re = {r['Re']:.0f}, h = {hw:.0f} W/m^2/K")
    else:
        hw = a.h_water
    c = a.cell; G0 = a.gasket; Lt = a.length
    necks = [tuple(float(x) for x in n.split(',')) for n in a.neck]
    w0, w1 = (float(x) for x in a.water.split(','))
    ubr = sorted({G0, Lt} | {n[0] for n in necks} | {n[1] for n in necks})
    upts = [(G0, c), (min(G0 + 2, ubr[1] if len(ubr) > 1 else Lt), max(c, 0.1)), (min(G0 + 9, Lt), 0.5)]
    for b in ubr[1:]:
        if b > upts[-1][0]: upts.append((b, 1.5))
    ue = edges(upts); ue = ue[ue <= Lt + 1e-9]
    ve = edges([(2, c), (6, max(c, 0.1) * 2.5), (15, 1), (a.half_width, 3)])
    we = edges([(1, c / 2 if c < 0.1 else c), (3, max(c, 0.1)), (max(7.5, w1), 0.5), (12, 1.5), (a.depth, 3)])
    uc, vc, wc = [(e[1:] + e[:-1]) / 2 for e in (ue, ve, we)]
    du, dv, dw = [np.diff(e) * 1e-3 for e in (ue, ve, we)]
    U, V, W = np.meshgrid(uc, vc, wc, indexing='ij')
    mat = W < a.depth
    for u0, u1, th in necks: mat &= ~((U > u0) & (U < u1) & (W > th))
    K = np.where(U < G0, a.k_gasket, a.k_body)
    idx = -np.ones(U.shape, int); idx[mat] = np.arange(mat.sum()); N = int(mat.sum())

    # 熱源
    d = load(a.photons, a.I)
    sgn = np.sign(a.x_wall); xw = abs(a.x_wall)
    u = (d['s1'] - a.s_face) * 1e3; ax1 = d['x1'] * 1e3 * sgn
    m = (ax1 > xw - 20) & (u >= -1e-3) & (u < Lt)
    dep = np.clip(ax1[m] - np.where(u[m] < G0, xw - a.protrusion, xw), 0, max(a.protrusion, 0))
    iu = np.clip(np.searchsorted(ue, u[m], 'right') - 1, 0, len(uc) - 1)
    iv = np.clip(np.searchsorted(ve, np.abs(d['y1'][m]) * 1e3, 'right') - 1, 0, len(vc) - 1)
    iw = np.clip(np.searchsorted(we, dep, 'right') - 1, 0, len(wc) - 1)
    Q = np.zeros(U.shape); np.add.at(Q, (iu, iv, iw), d['w'][m] / 2)     # y >= 0 の半分
    Ptot = d['w'][m].sum(); Pg = d['w'][m][u[m] < G0].sum()

    rows, cols, vals = [], [], []
    for axn in range(3):
        s0 = [slice(None)] * 3; s1 = [slice(None)] * 3; s0[axn] = slice(0, -1); s1[axn] = slice(1, None); s0, s1 = tuple(s0), tuple(s1)
        ok = mat[s0] & mat[s1]
        area = [dv[None, :, None] * dw[None, None, :], du[:, None, None] * dw[None, None, :], du[:, None, None] * dv[None, :, None]][axn]
        area = np.broadcast_to(area, U.shape)[s0]
        dd = np.broadcast_to([du, dv, dw][axn].reshape([-1 if i == axn else 1 for i in range(3)]), U.shape)
        R = dd[s0] / 2 / K[s0] + dd[s1] / 2 / K[s1]
        if axn == 0: R = R + np.where((U[s0] < G0) & (U[s1] > G0), 1 / a.h_contact, 0)
        G = (area / R)[ok]; i0 = idx[s0][ok]; i1 = idx[s1][ok]
        rows += [i0, i1, i0, i1]; cols += [i1, i0, i0, i1]; vals += [-G, -G, G, G]
    last = len(uc) - 1
    for j in range(len(vc)):
        for k in np.where((wc > w0) & (wc < w1))[0]:
            if mat[last, j, k]:
                i = idx[last, j, k]; G = dv[j] * dw[k] / (du[last] / 2 / a.k_body + 1 / hw)
                rows.append(np.array([i])); cols.append(np.array([i])); vals.append(np.array([G]))
    M = sp.csr_matrix((np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))), shape=(N, N))
    b = Q[mat]
    try:
        import pyamg
        x = pyamg.smoothed_aggregation_solver(M).solve(b, tol=1e-10, accel='cg')
    except ImportError:
        x = sla.spsolve(M.tocsc(), b)
    T = np.full(U.shape, np.nan); T[mat] = x

    print(f'{d["nseed"]} seeds, I = {a.I} A: SR on u = 0..{Lt:g} mm {Ptot:.2f} W (gasket layer {Pg:.3f} W); {N} cells')
    im = np.unravel_index(np.nanargmax(T), T.shape)
    print(f'  T max (above water) {T[im]:.2f} K at u = {uc[im[0]]:.2f}, |y| = {vc[im[1]]:.2f}, depth = {wc[im[2]]:.2f} mm')
    print(f'  gasket surface max {np.nanmax(T[uc < G0, 0, 0]):.2f} K; body surface max {np.nanmax(T[uc > G0, 0, 0]):.2f} K')
    for uu in [G0 / 2, G0 + 0.5, 5, 10, 20, Lt * 0.6, Lt - 0.5]:
        i = np.argmin(np.abs(uc - uu)); print(f'   u = {uc[i]:6.2f} mm: surface at y = 0 {T[i, 0, 0]:.2f} K')
    if a.out: np.savez(a.out, T=T, uc=uc, vc=vc, wc=wc, Q=Q, ue=ue, ve=ve, we=we)


if __name__ == '__main__':
    main()
