"""冷却水の膜の熱伝達率 (矩形または円形の水路、Gnielinski の式)。

    python water.py --flow 5 --a 7 --b 7          # 7 mm 角、5 L/min
"""
from __future__ import annotations
import argparse
import math


def film_coefficient(flow_lpm: float, a_mm: float, b_mm: float | None = None, T_C: float = 30.0) -> dict:
    """flow_lpm [L/min] の水が a x b [mm] の矩形 (b を省くと直径 a の円) の水路を流れるときの h [W/m^2/K]。
    水の物性は T_C 付近の値 (30 ℃: ν = 0.80e-6 m^2/s, k = 0.615 W/m/K, Pr = 5.4)。"""
    nu, k, Pr = 0.80e-6, 0.615, 5.4
    if T_C < 25:
        nu, k, Pr = 0.95e-6, 0.60, 6.6
    if b_mm is None:
        A = math.pi * (a_mm * 1e-3) ** 2 / 4; D = a_mm * 1e-3
    else:
        A = a_mm * b_mm * 1e-6; D = 2 * a_mm * b_mm / (a_mm + b_mm) * 1e-3
    Q = flow_lpm / 60000.0; v = Q / A; Re = v * D / nu
    if Re < 2300:
        Nu = 3.66
    else:
        f = (0.79 * math.log(Re) - 1.64) ** -2
        Nu = (f / 8) * (Re - 1000) * Pr / (1 + 12.7 * math.sqrt(f / 8) * (Pr ** (2 / 3) - 1))
    return dict(v=v, Re=Re, Nu=Nu, h=Nu * k / D, D_h=D, bulk_K_per_W=1 / (Q * 1000 * 4180))


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--flow', type=float, required=True, help='流量 [L/min]')
    p.add_argument('--a', type=float, required=True, help='水路の幅 (円なら直径) [mm]')
    p.add_argument('--b', type=float, help='水路の高さ [mm] (省くと円)')
    a = p.parse_args()
    r = film_coefficient(a.flow, a.a, a.b)
    print(f"v = {r['v']:.2f} m/s, Re = {r['Re']:.0f}, Nu = {r['Nu']:.1f}, h = {r['h']:.0f} W/m^2/K, "
          f"水の温度上昇 {r['bulk_K_per_W']*1e3:.2f} mK/W")
