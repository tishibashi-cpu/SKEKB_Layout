#!/usr/bin/env python3
"""HER ウィグラー部のダクトの断面列を、図面の寸法から作る（wall_profiles/HER_wiggler_ducts.json）。

    python3 wiggler_ducts_to_wall.py

平面図（plan_profile）からは正しく取れない所だけを扱う。z は下流端のフランジ面からの距離 [mm]。
断面は f90x220_St（φ90 の円と ±7 mm の溝、首の丸み R16）を半幅 X で縦に切ったもの。
差し込み台帳の "at_ducts" で、ダクト名の一致するすべての場所に置く。
"""
import json
import math
from pathlib import Path

OUT = Path(__file__).resolve().parent / "config" / "wall_profiles" / "HER_wiggler_ducts.json"
R = lambda x: round(x / 1e3, 7)


def neck(X):
    """f90x220_St を半幅 X [mm] で切った 1/4 の頂点 [m]（41.68 < X <= 110）"""
    head = [[R(X), 0.0]]
    if X > 56.5:
        head += [[R(X), 0.007], [0.0565, 0.007]]
    else:                                   # 首の丸み（中心 56.5, 23、R16）の途中で切る
        head += [[R(X), R(23.0 - math.sqrt(256.0 - (X - 56.5) ** 2))]]
    return head + [[0.04168, 0.01697, -0.016], [0.0, 0.045, 0.045]]


def race(w, h, X):
    """上下の平らな部分の半幅 w、半高 h、半幅 X [mm]（角は楕円の 1/4）"""
    pts = [[R(X), 0.0]]
    for i in range(1, 24):
        t = 0.5 * math.pi * i / 23
        pts.append([R(w + (X - w) * math.cos(t)), R(h * math.sin(t))])
    return pts + ([[0.0, R(h)]] if w > 0 else [])


def dsw3530():
    """下流端の SR マスク：頂点（半幅 105 mm）から 515 mm で上流へなだらかに開く（左右同じ）"""
    rows = [(54.0, "f90x220_St"), (55.0, 109.9), (60.0, 105.0), (70.0, 105.0), (585.0, 109.95),
            (586.0, "f90x220_St")]
    return [(z, x if isinstance(x, str) else neck(x)) for z, x in rows]


def dtwgk3400():
    """104x50 から f90x220_St へのテーパー。d = 上流端のフランジ面からの距離 [mm]、全長 3400 mm"""
    half = lambda d: 80.1 - 0.01239 * (d - 150.0)
    rows = [(0.0, "f90x220_St"), (56.0, "f90x220_St"), (57.0, neck(110.0)), (87.0, neck(80.9))]
    rows += [(float(d), neck(half(d))) for d in list(range(150, 2851, 150)) + [2885]]
    rows += [(2903.0, race(0.0, 45.0, 45.8))]
    rows += [(2903.0 + 25.0 * i, race(2.0 * i, 45.0 - 2.0 * i, 45.8)) for i in range(1, 11)]
    rows += [(3260.0, race(23.5, 25.0, 48.9)), (3367.0, "104x50"), (3400.0, "104x50")]
    return [(3400.0 - d, v) for d, v in reversed(rows)]


def main():
    out = {"_note": "wiggler_ducts_to_wall.py で図面の寸法から作った断面列。z_mm は下流端のフランジ面からの距離。"
                    "shapes に無い shape は断面コード。左右・上下対称",
           "ring": "HER", "settings": {"y_axis": "down"}, "shapes": {}, "ducts": {}}
    for key, length, rows in (("DSW3530", 3530.0, dsw3530()), ("DTWgk3400", 3400.0, dtwgk3400())):
        secs = []
        for i, (z, v) in enumerate(rows):
            sid = v if isinstance(v, str) else f"{key}_{i:02d}"
            if not isinstance(v, str):
                out["shapes"][sid] = {"v": v}
            secs.append({"z_mm": z, "shape": sid})
        out["ducts"][key] = {"length_mm": length, "sections": secs}
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(OUT, {k: len(d["sections"]) for k, d in out["ducts"].items()})


if __name__ == "__main__":
    main()
