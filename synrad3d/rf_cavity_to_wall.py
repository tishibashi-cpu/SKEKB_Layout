#!/usr/bin/env python3
"""
rf_cavity_to_wall.py — 加速空洞の真空領域の 3D モデル（STEP）から、空洞 1 台分の断面列を作る

STEP は真空領域の立体で、z がビーム軸、z = 0 が空洞の中心とする（ARES.stp・SCC.stp）。
z に垂直な面で切った断面を、空洞中心からの距離 [m] を s とする「相対」の断面列として
書き出す。差し込み台帳では "at_elements" で dispog の空洞の要素（長さ 0 の CAVI、
位置 = 空洞の中心）を指定し、その全台に同じ断面列を置く（synrad3d_wall.py が展開する）。

座標の対応: x_lattice = xsign * x_STEP、y = −y_STEP（下向き。SAD のラティスの座標）、
_yup 版（--y-axis up、図として見る版）は y = y_STEP。s = s_center + beam_direction * z。
いまの 2 つのモデルは軸対称なので、向きは結果に影響しない。

使い方:
  python rf_cavity_to_wall.py ARES.stp
  python rf_cavity_to_wall.py SCC.stp

出力: config/wall_profiles/<name>.json

必要なパッケージ: cadquery-ocp, shapely, numpy
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
from shapely.affinity import scale as shp_scale

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import step_to_wall as st            # noqa: E402
import step_duct_to_wall as sd       # noqa: E402  section_at, _rth
import plan_profile as pp            # noqa: E402
import synrad3d_wall as sw           # noqa: E402


def section_at(solids, z, half=500.0):
    """z [mm] で切った断面のうち軌道（原点）を含むもの。空洞のセルは半径 150 mm を超えるので、
    切る面の大きさ half を広く取る。"""
    from shapely.geometry import Point
    g = st.slice_plane(solids, (0.0, 0.0, z), (0.0, 0.0, 1.0), (1.0, 0.0, 0.0), half=half)
    for q in st._parts(g):
        if q.geom_type == "Polygon" and q.buffer(1e-6).contains(Point(0.0, 0.0)):
            return q
    return None


def sample(solids, lo, hi, coarse=10.0, fine=0.5, tol=0.02):
    """z ∈ [lo, hi] [mm] を切る。断面が変わる区間は fine で細かく切り、変わらない点は間引く。"""
    eps = 1e-3
    zs = sorted(set([lo, hi] + list(np.arange(lo + coarse, hi, coarse))))
    cut = lambda z: section_at(solids, min(max(z, lo + eps), hi - eps))
    secs = {z: cut(z) for z in zs}
    out = dict(secs)
    for a, b in zip(zs, zs[1:]):
        pa, pb = secs[a], secs[b]
        if pa is None or pb is None or np.max(np.abs(sd._rth(pa) - sd._rth(pb))) > tol:
            for z in np.arange(a + fine, b, fine):
                out[float(z)] = cut(float(z))
    items = sorted((z, p) for z, p in out.items() if p is not None)
    keep = [items[0]]
    for i in range(1, len(items) - 1):
        r_prev = sd._rth(keep[-1][1]); r = sd._rth(items[i][1]); r_next = sd._rth(items[i + 1][1])
        if np.max(np.abs(r - r_prev)) > tol or np.max(np.abs(r_next - r)) > tol:
            keep.append(items[i])
    keep.append(items[-1])
    return keep


def build(path, y_down, name=None, xsign=1.0):
    solids = st.load_solids(path)
    lo = min(s[1][2] for s in solids); hi = max(s[2][2] for s in solids)
    name = name or Path(path).stem
    ysign = -1.0 if y_down else 1.0
    secs = sample(solids, lo, hi)
    shapes, sections, by_geom = {}, [], {}
    for z, poly in secs:
        p = shp_scale(poly, xfact=xsign * 1e-3, yfact=ysign * 1e-3, origin=(0, 0))
        v, _sym = pp.poly_to_shape(np.array(p.exterior.coords)[:-1])
        key = json.dumps(v)
        if key not in by_geom:
            sid = f"{name}_{len(by_geom) + 1:03d}"
            sh = {"v": v}
            err = sw.validate_shape(sh) if hasattr(sw, "validate_shape") else []
            if err:
                raise SystemExit(f"{sid}: {err}")
            by_geom[key] = sid
            shapes[sid] = sh
        sections.append({"s": round(z * 1e-3, 6), "shape": by_geom[key], "z_mm": round(z, 3)})
    return {
        "_note": (f"rf_cavity_to_wall.py で {Path(path).name} から作った空洞 1 台分の断面列。"
                  "s は空洞中心からの距離 [m]（relative）。差し込み台帳の at_elements で"
                  "空洞の要素の位置に置く。y は " + ("下向き（SAD のラティスの座標）" if y_down else "上向き（_yup）")),
        "source": Path(path).name,
        "relative": True,
        "settings": {"z_range_mm": [round(lo, 3), round(hi, 3)], "y_axis": "down" if y_down else "up"},
        "sections": sections,
        "shapes": shapes,
    }


def _main(argv=None):
    p = argparse.ArgumentParser(description="加速空洞の STEP → 空洞 1 台分の断面列（相対 s）")
    p.add_argument("step")
    p.add_argument("--name", default=None)
    p.add_argument("--outdir", default=str(HERE / "config" / "wall_profiles"))
    p.add_argument("--y-axis", choices=["down", "up"], default="down",
                   help="wall の +y の向き。down（既定）が SAD のラティスの座標、up は図として見る版（_yup）")
    a = p.parse_args(argv)
    name = a.name or Path(a.step).stem
    out = Path(a.outdir); out.mkdir(parents=True, exist_ok=True)
    d = build(a.step, a.y_axis == "down", name)
    f = out / f"{name}{'_yup' if a.y_axis == 'up' else ''}.json"
    f.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    rs = [max(abs(x) for x, _ in sh["v"]) * 1e3 for sh in d["shapes"].values()]
    print(f"{f}: {len(d['sections'])} 断面（形状 {len(d['shapes'])} 種）、"
          f"z = {d['settings']['z_range_mm']} mm、半径 {min(rs):.1f}–{max(rs):.1f} mm")


if __name__ == "__main__":
    _main()
