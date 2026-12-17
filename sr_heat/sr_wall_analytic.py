"""偏向磁石の弧から出る SR が、下流の平らな壁 (y = 0 の断面の輪郭) に落とす線パワー密度の解析的な見積もり。

考え方 (局所座標、x は磁石の曲げの外向きを正、壁は x = −d(s) の側 (曲げの内側) とする):
  * 磁石の出口から φ 手前 (弧の上) で接線の向きに出た光は、出口から L 下流で
        x(L) = −(ρ φ^2 / 2 + φ L)
    にある (φ が小さい近似)。壁の深さ d(s) に当たる光の φ は  ρφ^2/2 + φL = d  を解いて
        φ(s) = (−L + sqrt(L^2 + 2 ρ d)) / ρ,   L = s − s_exit
  * 1 rad あたりの SR パワーは  P' = 88.5e3 E^4 I / (2π ρ)  [W/rad] (E [GeV], I [A], ρ [m])
  * 壁の線パワー密度は  dP/ds = P' |dφ/ds|。d(s) の傾き (マスクの斜面) も含めて数値微分する
  * 影:その光が出口から s までのあいだで、上流の壁 (マスクの先端など) より内側を通るかを光線ごとに調べる
  * 縦の広がり (±1/γ ほど) とビームの大きさは入れない。縦に一様な壁 (縁がまっすぐなマスク) を仮定する

    python sr_wall_analytic.py wall.wall3d --rho 79.994 --s-exit 2928.908 --E 4 --I 1 --side -x \\
        --from 2928.95 --to 2930.3 --at 2930.0741 --width 1.0
"""
import argparse, math, re
import numpy as np


def wall_profile(fn, lo, hi):
    """wall3d の &place の断面 (サブチェンバーは除く) から、y = 0 の −x と +x の壁の位置 [m] を読む。"""
    txt = open(fn).read(); shapes = {}
    for m in re.finditer(r'name\s*=\s*"([^"]+)"(.*?)\n/', txt, re.S):
        v = [[float(x) for x in l.split('=')[1].split(',')[:2]] for l in m.group(2).split('\n') if l.strip().startswith('v(')]
        shapes[m.group(1)] = np.array(v) if v else None
    S, XM, XP = [], [], []
    for m in re.finditer(r'&place section = ([\d.]+), "([^"]+)", "([^"]+)"', txt):
        s = float(m.group(1)); nm = m.group(3)
        if not (lo <= s <= hi) or ':' in nm or shapes.get(nm) is None or len(shapes[nm]) < 3: continue
        v = shapes[nm]; y0 = v[np.abs(v[:, 1]) < 1e-5][:, 0]
        if len(y0) < 2: continue
        S.append(s); XM.append(y0.min()); XP.append(y0.max())
    return np.array(S), np.array(XM), np.array(XP)


p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
p.add_argument('wall'); p.add_argument('--rho', type=float, required=True, help='偏向半径 [m]')
p.add_argument('--s-exit', type=float, required=True, help='磁石の出口の s [m]')
p.add_argument('--E', type=float, required=True, help='[GeV]'); p.add_argument('--I', type=float, default=1.0, help='[A]')
p.add_argument('--side', choices=['-x', '+x'], default='-x', help='光の当たる壁 (曲げの内側)。逆曲げで −x のとき -x')
p.add_argument('--from', dest='lo', type=float, required=True); p.add_argument('--to', dest='hi', type=float, required=True)
p.add_argument('--at', type=float, help='この s [m] の ±width/2 のパワーを出す'); p.add_argument('--width', type=float, default=1.0, help='[mm]')
p.add_argument('--out', help='s と dP/ds を書く json')
a = p.parse_args()
rho, s_exit = a.rho, a.s_exit
Prad = 88.5e3 * a.E ** 4 * a.I / (2 * math.pi * rho)
S, XM, XP = wall_profile(a.wall, s_exit, a.hi + 0.1)
dep = (lambda s: -np.interp(s, S, XM)) if a.side == '-x' else (lambda s: np.interp(s, S, XP))
phi_hit = lambda L, d: (-L + math.sqrt(L * L + 2 * rho * d)) / rho
ray = lambda ph, s: ph * ph * rho / 2 + ph * (np.asarray(s) - s_exit)        # 光の |x|


def lit(s):
    ph = phi_hit(s - s_exit, dep(s)); ss = np.linspace(s_exit, s, 4000)[:-1]
    return bool(np.all(ray(ph, ss) < dep(ss) - 1e-7)), ph


def dens(s, h=2e-5):
    ok, ph = lit(s)
    if not ok: return 0.0
    f = lambda x: phi_hit(x - s_exit, dep(x))
    return Prad * abs(f(s + h) - f(s - h)) / (2 * h)


print(f'P = {88.5e3 * a.E**4 * a.I / rho * 1e-3:.1f} kW per turn of bending (per 2π), {Prad:.0f} W/rad; Ec = {2.22 * a.E**3 / rho:.2f} keV')
grid = np.round(np.arange(max(a.lo, s_exit + 1e-3), a.hi, 0.0025), 4); P = [dens(s) for s in grid]
lt = np.array([x > 0 for x in P]); edges = grid[1:][lt[1:] != lt[:-1]]
print('lit / shadow changes at s =', ', '.join(f'{x:.4f}' for x in edges))
if a.at:
    ok, ph = lit(a.at); L = a.at - s_exit; d = dens(a.at)
    print(f's = {a.at}: light from {ph * 1e3:.2f} mrad before the exit, {rho * ph + L:.3f} m from the source; lit = {ok}')
    print(f'  dP/ds = {d:.1f} W/m; ±{a.width / 2:g} mm: {d * a.width * 1e-3:.3f} W; incidence angle {ph * 1e3:.1f} mrad '
          f'(a step of h [mm] facing the beam takes about dP/ds × h / angle)')
if a.out:
    import json; json.dump({'s': grid.tolist(), 'P': [round(x, 1) for x in P]}, open(a.out, 'w'))
