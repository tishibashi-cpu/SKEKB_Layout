"""薄い円筒 (段差など) の端面に SR が当たるときの温度。周方向と軸方向の 2 次元の熱伝導を Fourier 級数で解く。

形:半径 R、厚さ t、長さ L の薄い円筒。z = 0 の端面に SR が入り、z = L で厚い本体 (温度 0 とみなす) へ逃げる。
周方向の SR の分布は、synrad3d の光子が s_a < s1 < s_b で当たった位置の方位角から作る (縦の分布が入る)。
円筒の側面からは熱が逃げないとする。本体から水までの温度差は別に足す (water.py などで)。

例 (HER、BPM ベローズの φ21 → φ20 の段差、Cr-Cu k = 320、0.5 mm 厚、15 mm):
    python thin_shell_edge.py 'prod2/her_on_corr/s*/photons.npz' --s 0.5765,0.5795 --R 10.25 --t 0.5 --L 15 --k 320
"""
import argparse
import numpy as np
from photons import load

p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
p.add_argument('photons'); p.add_argument('--I', type=float, default=1.0)
p.add_argument('--s', required=True, help='端面の s の範囲 s_a,s_b [m] (格子の s)')
p.add_argument('--R', type=float, required=True, help='円筒の平均半径 [mm]'); p.add_argument('--t', type=float, required=True, help='厚さ [mm]')
p.add_argument('--L', type=float, required=True, help='本体までの長さ [mm]'); p.add_argument('--k', type=float, required=True, help='熱伝導率 [W/m/K]')
p.add_argument('--out', help='周方向の分布と温度を保存する npz')
a = p.parse_args()
sa, sb = (float(x) for x in a.s.split(','))
R, t, L, k = a.R * 1e-3, a.t * 1e-3, a.L * 1e-3, a.k
d = load(a.photons, a.I); m = (d['s1'] > sa) & (d['s1'] < sb)
phi = np.arctan2(d['y1'][m], d['x1'][m]); w = d['w'][m]
pk = np.angle(np.sum(w * np.exp(1j * phi)))                   # 当たる向きの中心
Lc = 2 * np.pi * R; N = 8192; du = Lc / N
q = np.histogram(((phi - pk) % (2 * np.pi)) * R, np.arange(N + 1) * du, weights=w)[0] / du     # W/m (端の周に沿って)
P = q.sum() * du; Q = np.fft.rfft(q) / N; kn = 2 * np.pi * np.arange(len(Q)) / Lc


def T(z):
    g = np.empty(len(Q)); g[0] = (L - z) / (k * t); an = kn[1:]
    g[1:] = (np.exp(-an * z) - np.exp(-an * (2 * L - z))) / (1 + np.exp(-2 * an * L)) / (k * t * an)
    return np.fft.irfft(Q * g * N, N)


u = (np.arange(N) * du + Lc / 2) % Lc - Lc / 2; o = np.argsort(u)
T0 = T(0.0); dang = np.degrees(np.abs((phi - pk + np.pi) % (2 * np.pi) - np.pi))
print(f'{d["nseed"]} seeds, I = {a.I} A: P on the face {P:.3f} W, centred at {np.degrees(pk):.1f} deg (atan2(y1, x1))')
for f in (50, 80, 95):
    oo = np.argsort(dang); cw = np.cumsum(w[oo]); print(f'  {f}% of P within ±{dang[oo][np.searchsorted(cw, f / 100 * cw[-1])]:.1f} deg')
print(f'  edge (z = 0): max ΔT {T0.max():.1f} K above the body; the same P spread evenly: {P / Lc * L / (k * t):.2f} K')
print('  ΔT at the hit azimuth vs z [mm]: ' + ' '.join(f'{z:g}:{T(z * 1e-3).max():.1f}' for z in (0, 0.5, 1, 2, 5, 10)))
print('  ΔT at the edge vs azimuth [deg]: ' + ' '.join(f'{g}:{np.interp(np.radians(g) * R, u[o], T0[o]):.1f}' for g in (0, 5, 10, 20, 45, 90, 180)))
if a.out: np.savez(a.out, u=u[o], T0=T0[o], q=q, P=P)
