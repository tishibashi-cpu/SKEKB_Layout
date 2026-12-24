"""ガスケットを両側のフランジで挟んだ所の 3 次元の定常の熱伝導を、有限体積法で解く (SR の光子を熱源にする)。

wall_heat3d.py は下流側のフランジだけを解く。こちらは上流側にも同じ形のフランジを鏡映しに置き、冷却する側を選べる。
熱はガスケットの両方の面から逃げる。

座標 (すべて mm):
  u : 壁に沿ってビームの向き。u = 0 がガスケットの上流の面 (--s-face)、u = gasket が下流の面
  v : 縦 |y|。y = 0 で上下対称とし、y >= 0 の半分だけ解く
  w : ガスケットの上面 (ビームに最も近い面) から奥への深さ。フランジの壁の面は w = protrusion
形 (フランジは両側で同じ。寸法はガスケットの面から外へ、深さはフランジの壁の面から測る):
  ガスケットの面から length まで、深さ depth。--neck d0,d1,厚さ で、d0〜d1 だけ薄くする (複数可)
  外の端の面の深さ --water w0,w1 が水路の壁。--cool both|up|down で水を流す側を選ぶ (up = 上流側)
  ガスケットの両面に接触の熱抵抗 1/--h-contact。ほかの面は断熱
熱源:--x-wall の側の壁に当たった光子。photons.npz の glob は複数書ける。
  1 つの glob の中はシードの平均、glob どうしは足し合わせる (光源の磁石を分けて流したとき)
  synrad3d.dat の s は 0.1 mm に丸められているので、±0.05 mm に散らす (--s-round)
  出っ張りの面に当たった熱は、深さの向きに一様にならす (光子の統計のむらを消す)。
  マスクの影が面の一部にかかるときは --face-as-hit で当たった深さのままにする

    python flange_pair_heat3d.py 'magnet1/off/s*/photons.npz' 'magnet2/off/s*/photons.npz' \\
        --s-face 2930.0736 --x-wall -110 --protrusion 0.5 --gasket 1 --k-gasket 390 --k-body 320 --h-contact 3e4 \\
        --length 54 --depth 25 --neck 34,49,7.5 --water 0.5,7.5 --flow 5 --channel 7,7 --cool both --out T.npz
"""
from __future__ import annotations
import argparse
import json
import numpy as np
import scipy.sparse as sp
import scipy.sparse.linalg as sla
from photons import load
from water import film_coefficient


def grow(L, c0, cmax, g=1.2):
    """0 から L まで、c0 から比 g で cmax まで粗くなるセルの境目。"""
    d = []; x = c0
    while sum(d) < L: d.append(min(x, cmax)); x *= g
    return np.r_[0, np.cumsum(d)] * L / sum(d)


def both(L, c0, cmax):
    """両端が細かいセルの境目。"""
    e = grow(L / 2, c0, cmax)
    return np.r_[e, L - e[-2::-1]]


def join(*seg):
    e = [0.0]
    for s in seg: e += list(e[-1] + s[1:])
    return np.array(e)


def solve_linear(M, b):
    try:
        import pyamg
        return pyamg.smoothed_aggregation_solver(M).solve(b, tol=1e-9, accel='cg')
    except ImportError:
        D = 1 / M.diagonal()
        x, info = sla.cg(M, b, rtol=1e-9, maxiter=20000, M=sp.diags(D))
        if info: raise SystemExit('conjugate gradient did not converge; install pyamg')
        return x


def solve(photons, a, hw):
    """a (引数) の形で解き、結果の辞書と温度の配列を返す。photons は load の辞書のリスト。"""
    h, c, G0 = a.protrusion, a.cell, a.gasket
    necks = [tuple(float(x) for x in n.split(',')) for n in a.neck]
    w0, w1 = (float(x) for x in a.water.split(','))
    if not 0 <= w0 < w1 <= a.depth: raise SystemExit('--water must lie within --depth')
    if any(not 0 <= n[0] < n[1] <= a.length or not 0 < n[2] <= a.depth for n in necks): raise SystemExit('--neck must lie within --length and --depth')
    # セル。形の境目 (薄い所、水路) は必ずセルの境目にする
    ub = sorted({a.length} | {x for n in necks for x in n[:2]} - {0.0}); wb = sorted({w0, w1, a.depth} | {n[2] for n in necks} - {0.0}); wb = [x for x in wb if x > 0]
    Lu, Lw = np.diff([0.0] + ub), np.diff([0.0] + wb)
    side = join(grow(Lu[0], c, 1.5), *[both(L, .3, 1.5) for L in Lu[1:]])
    ue = np.r_[-side[::-1], both(G0, c, .08)[1:], G0 + side[1:]]
    ve = join(np.linspace(0, 1, 1 + int(round(1 / max(c, .04)))), grow(a.half_width - 1, .05, 3))
    wl = join(both(Lw[0], c, .1), *[grow(L, .3, 3) if k == len(Lw) - 2 else both(L, .05, .8) for k, L in enumerate(Lw[1:])])
    we = join(both(h, c, .06), wl) if h > 0 else wl
    uc, vc, wc = [(e[1:] + e[:-1]) / 2 for e in (ue, ve, we)]
    du, dv, dw = [np.diff(e) * 1e-3 for e in (ue, ve, we)]
    U, V, W = np.meshgrid(uc, vc, wc, indexing='ij')
    X = np.where(U < 0, -U, U - G0); gk = (U > 0) & (U < G0)          # X:ガスケットの面から外への距離
    mat = gk | (W > h)
    for d0, d1, th in necks: mat &= gk | ~((X > d0) & (X < d1) & (W > h + th))
    K = np.where(gk, a.k_gasket, a.k_body)
    idx = -np.ones(U.shape, int); N = int(mat.sum()); idx[mat] = np.arange(N)

    # 熱源 (y >= 0 の半分)
    sgn, xw = np.sign(a.x_wall), abs(a.x_wall); D = []
    for d in photons:
        u = (d['s1'] - a.s_face) * 1e3; x = d['x1'] * 1e3 * sgn
        m = (x > xw - 20) & (u > -a.length) & (u < G0 + a.length)
        D.append(np.c_[u[m], np.abs(d['y1'][m]) * 1e3, x[m] - (xw - h), d['w'][m] / 2])
    u, y, dep, w = np.vstack(D).T
    if not len(u): raise SystemExit('no photons on the part: check --s-face and --x-wall')
    r = a.s_round / 2; uj = u + np.random.default_rng(1).uniform(-r, r, len(u)); tol = 1.5e-3      # synrad3d の x は 1 µm に丸められているので、境目はその中間に置く
    face = np.zeros(len(u), bool)
    if h > 0:                                   # 段の角:出っ張りの面 / 上面か、フランジの壁かを x で分ける
        e0, e1 = np.abs(u) < 1e-3, np.abs(u - G0) < 1e-3; wall = dep >= h - tol
        face = e0 & (dep > tol) & ~wall
        uj = np.where(e0, np.where(wall, -np.abs(uj), np.abs(uj)), uj)
        uj = np.where(e1, np.where(wall, G0 + np.abs(uj - G0), G0 - np.abs(uj - G0)), uj)
    uj = np.clip(uj, ue[0] + 1e-6, ue[-1] - 1e-6); ing = (uj > 0) & (uj < G0)
    cell = lambda e, x: np.clip(np.searchsorted(e, x, 'right') - 1, 0, len(e) - 2)
    z = np.where(ing, 0, h + 1e-9); uj[face] = 1e-9; z[face] = dep[face]
    Q = np.zeros(U.shape); q = np.ones(len(u), bool); i0 = int(np.argmin(np.abs(ue)))
    if h > 0 and not a.face_as_hit:
        fr = np.clip(np.minimum(we[1:], h) - we[:-1], 0, None) / h
        Q[i0] += np.histogram(np.clip(y[face], 0, ve[-1]), ve, weights=w[face])[0][:, None] * fr[None]; q = ~face
    np.add.at(Q, (cell(ue, uj[q]), cell(ve, y[q]), cell(we, z[q])), w[q])
    if abs(Q[mat].sum() / w.sum() - 1) > 1e-9: raise SystemExit('some of the heat fell outside the material')

    # 熱コンダクタンスの行列
    rows, cols, vals = [], [], []; DD = [du, dv, dw]
    B = [np.broadcast_to(DD[i].reshape([-1 if j == i else 1 for j in range(3)]), U.shape) for i in range(3)]
    for ax in range(3):
        s0 = [slice(None)] * 3; s1 = s0[:]; s0[ax] = slice(0, -1); s1[ax] = slice(1, None); s0, s1 = tuple(s0), tuple(s1)
        ok = mat[s0] & mat[s1]; area = np.prod([B[i][s0] for i in range(3) if i != ax], 0)
        R = B[ax][s0] / 2 / K[s0] + B[ax][s1] / 2 / K[s1]
        if ax == 0: R = R + np.where(gk[s0] != gk[s1], 1 / a.h_contact, 0)
        G = (area / R)[ok]; p, n = idx[s0][ok], idx[s1][ok]
        rows += [p, n, p, n]; cols += [n, p, p, n]; vals += [-G, -G, G, G]
    wm = (wc > h + w0) & (wc < h + w1); wat = {}
    for nm, k in (('up', 0), ('down', -1)):
        if a.cool in (nm, 'both'):
            on = mat[k][:, wm].ravel(); G = (dv[:, None] * dw[None] / (du[k] / 2 / a.k_body + 1 / hw))[:, wm].ravel()[on]
            i = idx[k][:, wm].ravel()[on]; wat[nm] = (G, i); rows.append(i); cols.append(i); vals.append(G)
    M = sp.csr_matrix((np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))), shape=(N, N))
    x = solve_linear(M, Q[mat]); T = np.full(U.shape, np.nan); T[mat] = x
    at = np.unravel_index(np.nanargmax(np.where(gk, T, np.nan)), T.shape); mx = lambda m: float(np.nanmax(np.where(m, T, np.nan)))
    res = dict(cells=N, P_up=2 * w[uj < 0].sum(), P_face=2 * w[face].sum(), P_top=2 * w[ing & ~face].sum(), P_down=2 * w[uj > G0].sum(),
               T_gasket=mx(gk), at_u=uc[at[0]], at_y=vc[at[1]], at_depth=wc[at[2]], T_up=mx((U < 0) & mat), T_down=mx((U > G0) & mat),
               **{'water_' + k: 2 * float((G * x[i]).sum()) for k, (G, i) in wat.items()})
    return {k: v if isinstance(v, int) else round(float(v), 4) for k, v in res.items()}, dict(T=T, uc=uc, vc=vc, wc=wc, ue=ue, ve=ve, we=we)


def parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('photons', nargs='+', help='photons.npz の glob (引用符で囲む、複数可:足し合わせる)')
    p.add_argument('--I', type=float, default=1.0, help='ビーム電流 [A]')
    p.add_argument('--s-face', type=float, required=True, help='ガスケットの上流の面の s [m] (u = 0)')
    p.add_argument('--x-wall', type=float, required=True, help='フランジの壁の x [mm] (−x の壁なら負)')
    p.add_argument('--protrusion', type=float, default=0.0, help='ガスケットの出っ張り [mm]')
    p.add_argument('--gasket', type=float, default=1.0, help='ガスケットの厚さ (u の向き) [mm]')
    p.add_argument('--k-gasket', type=float, default=390.0); p.add_argument('--k-body', type=float, default=320.0)
    p.add_argument('--h-contact', type=float, default=3e4, help='ガスケットとフランジの接触 (両面) [W/m^2/K]')
    p.add_argument('--length', type=float, default=54.0, help='ガスケットの面から水路の壁まで [mm]')
    p.add_argument('--depth', type=float, default=25.0, help='フランジの深さ [mm]')
    p.add_argument('--neck', action='append', default=[], help='d0,d1,厚さ [mm] (薄い所、両側に置く、複数可)')
    p.add_argument('--water', default='0.5,7.5', help='水路の壁の深さの範囲 w0,w1 [mm]')
    p.add_argument('--cool', choices=('both', 'up', 'down'), default='both', help='水を流す側 (up = 上流側)')
    p.add_argument('--h-water', type=float, help='水の膜の熱伝達率 [W/m^2/K]')
    p.add_argument('--flow', type=float, help='流量 [L/min] (--h-water が無いとき)')
    p.add_argument('--channel', default='7,7', help='水路の断面 a,b [mm]')
    p.add_argument('--half-width', type=float, default=60.0, help='縦の計算範囲 |y| [mm]')
    p.add_argument('--cell', type=float, default=0.025, help='角の付近のセルの大きさ [mm] (0.0125 で収束の確認)')
    p.add_argument('--s-round', type=float, default=0.1, help='synrad3d.dat の s の丸めの幅 [mm]')
    p.add_argument('--face-as-hit', action='store_true', help='出っ張りの面の熱を深さにならさない')
    p.add_argument('--out', help='温度の分布を保存する npz')
    return p


def main():
    p = parser(); a = p.parse_args()
    hw = a.h_water
    if hw is None:
        if a.flow is None: p.error('--h-water か --flow が要る')
        ch = [float(x) for x in a.channel.split(',')]; r = film_coefficient(a.flow, *ch[:2]); hw = r['h']
        print(f"water: {a.flow} L/min, v = {r['v']:.2f} m/s, Re = {r['Re']:.0f}, h = {hw:.0f} W/m^2/K")
    res, T = solve([load(g, a.I) for g in a.photons], a, hw)
    print(f"I = {a.I} A, {res['cells']} cells. SR: upstream flange {res['P_up']:.2f} W, gasket {res['P_face'] + res['P_top']:.3f} W (face {res['P_face']:.3f}), downstream flange {res['P_down']:.2f} W")
    print(f"  gasket max (above water) {res['T_gasket']:.2f} K at u = {res['at_u']:.3f}, |y| = {res['at_y']:.3f}, depth = {res['at_depth']:.3f} mm")
    print(f"  flange max: upstream {res['T_up']:.2f} K, downstream {res['T_down']:.2f} K")
    print('  heat to water: ' + ', '.join(f"{k[6:]} {v:.2f} W" for k, v in res.items() if k.startswith('water_')))
    print(json.dumps(res))
    if a.out: np.savez_compressed(a.out, **T)


if __name__ == '__main__':
    main()
