#!/usr/bin/env python3
"""
step_duct_to_wall.py — 1 本のビームパイプの真空領域の 3D モデル（STEP）から、そのパイプの
断面列を作る（入射部のパイプなど、図面や Duct_Table では表せない形のもの）

STEP は真空領域の立体で、STEP の z がビームの進む向き（z = 0 が上流端のフランジ面）、
y が上向きとする。z に垂直な面で切った断面をそのまま wall の断面にする。

入射部のパイプ（DSFi5802aP, DSFai4150aE）は、レーストラック型の蓄積ビームチャネルの横に
入射ビームチャネルの小部屋があり、上流端から 10 mm までは両者の間に壁があって、その後は
合流している。壁のある区間の断面は 2 つに分かれるので、軌道を含む方（蓄積ビーム
チャネル）だけを使う（Synrad3D の wall は 1 つのつながった開口しか表せない）。

座標の対応（--ring で決まる。STEP が右手系で +y が上向きのとき）:
  ラティスの座標は右手系で +x がリング外側、s はラティスの s。このとき +y は下向き。
  LER（ビームは +s 向き）: x_lattice = −x_STEP、s = s_up + z
  HER（ビームは −s 向き）: x_lattice = +x_STEP、s = s_up − z
  y = −y_STEP（下向き）。_yup 版（--y-axis up）は y = y_STEP（上向き。図として見るだけの左手系）
  どちらのパイプも、入射ビームチャネルはリング内側（−x）になる。

出力は step_to_wall.py の IR と同じ形式の断面列（config/wall_profiles/<name>.json）。
差し込み台帳の "sections_file" で読み込む。s は IP からの距離（正）なので、そのまま置かれる。

使い方:
  python step_duct_to_wall.py DSFi5802aP.stp --ring ler --s-up 1601.7775
  python step_duct_to_wall.py DSFai4150aE.stp --ring her --s-up 1423.9044

  --s-up は上流端のフランジ面の s [m]（AutoCAD の図面のブロックの端から取った値）。

必要なパッケージ: cadquery-ocp, shapely, numpy
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np
from shapely.geometry import Point
from shapely.affinity import scale as shp_scale

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import step_to_wall as st          # noqa: E402  STEP の読み込みと切断
import plan_profile as pp          # noqa: E402  多角形 → shape_def
import synrad3d_wall as sw         # noqa: E402  validate_shape


def section_at(solids, z):
    """z [mm] で切った断面のうち、軌道（原点）を含むもの（STEP 座標 [mm]）。"""
    g = st.slice_plane(solids, (0.0, 0.0, z), (0.0, 0.0, 1.0), (1.0, 0.0, 0.0))
    parts = [p for p in st._parts(g) if p.geom_type == "Polygon"]
    for p in parts:
        if p.buffer(1e-6).contains(Point(0.0, 0.0)):
            return p
    return None


def _rth(poly):
    return pp._ray_r(np.array(poly.exterior.coords)[:-1], ANG)


ANG = np.linspace(0, 2 * math.pi, 720, endpoint=False)


def sample(solids, length, coarse=50.0, fine=1.0, tol=0.02):
    """断面が変わるところを細かく、変わらないところを粗く切る。戻り値 [(z, 断面)]。"""
    zs = sorted(set([0.0, length] + list(np.arange(coarse, length, coarse))))
    secs = {z: section_at(solids, min(max(z, 1e-3), length - 1e-3)) for z in zs}
    out = dict(secs)
    for a, b in zip(zs, zs[1:]):
        pa, pb = secs[a], secs[b]
        if pa is None or pb is None:
            continue
        if np.max(np.abs(_rth(pa) - _rth(pb))) <= tol:
            continue
        for z in np.arange(a + fine, b, fine):
            out[float(z)] = section_at(solids, float(z))
    # 変化しない点を間引く（前後の断面と同じなら落とす）
    items = sorted((z, p) for z, p in out.items() if p is not None)
    keep = [items[0]]
    for i in range(1, len(items) - 1):
        r_prev = _rth(keep[-1][1]); r = _rth(items[i][1]); r_next = _rth(items[i + 1][1])
        if np.max(np.abs(r - r_prev)) > tol or np.max(np.abs(r_next - r)) > tol:
            keep.append(items[i])
    keep.append(items[-1])
    return keep


def build(path, ring, s_up, y_down, name=None, sep_wall_mm=None):
    solids = st.load_solids(path)
    lo = min(s[1][2] for s in solids); hi = max(s[2][2] for s in solids)
    length = hi - lo
    name = name or Path(path).stem
    ring = ring.upper()
    xsign = -1.0 if ring == "LER" else 1.0
    zsign = 1.0 if ring == "LER" else -1.0
    ysign = -1.0 if y_down else 1.0
    secs = sample(solids, length)
    # 合流の段（壁の終わり）は前後に断面を置いて段にする
    zs = [z for z, _ in secs]
    shapes, sections = {}, []
    names_by_geom = {}
    for z, poly in secs:
        p = shp_scale(poly, xfact=xsign * 1e-3, yfact=ysign * 1e-3, origin=(0, 0))
        P = np.array(p.exterior.coords)[:-1]
        v, _sym = pp.poly_to_shape(P)
        key = json.dumps(v)
        if key not in names_by_geom:
            sid = f"{name}_{len(names_by_geom) + 1:03d}"
            sh = {"v": v}
            err = sw.validate_shape(sh)
            if err:
                raise ValueError(f"{sid}: {err}")
            names_by_geom[key] = sid
            shapes[sid] = sh
        sections.append({"s": round(s_up + zsign * z / 1000.0, 7), "shape": names_by_geom[key],
                         "z_mm": round(z, 3)})
    sections.sort(key=lambda r: r["s"])
    return {
        "_note": (f"step_duct_to_wall.py で {Path(path).name}（真空領域の 3D モデル）から作った "
                  f"{name} の断面列。s はラティスの s [m]（上流端のフランジ面 s = {s_up}、"
                  f"ビームは {'+' if zsign > 0 else '−'}s 向き）。x はラティスの x（+ がリング外側）、"
                  f"y は {'下向き（ラティスの右手系）' if y_down else '上向き'}。"
                  "壁で分かれている区間は軌道を含む蓄積ビームチャネルだけ。"),
        "source": Path(path).name, "ring": ring,
        "settings": {"s_up_m": s_up, "length_mm": round(length, 3),
                     "x_lattice": "−x_STEP" if xsign < 0 else "+x_STEP",
                     "y_axis": "down" if y_down else "up"},
        "sections": sections, "shapes": shapes,
    }


def _main(argv=None):
    p = argparse.ArgumentParser(description="1 本のパイプの STEP → 断面列")
    p.add_argument("step")
    p.add_argument("--ring", required=True, choices=["ler", "her", "LER", "HER"])
    p.add_argument("--s-up", type=float, required=True, help="上流端のフランジ面の s [m]")
    p.add_argument("--name", default=None)
    p.add_argument("--outdir", default=str(HERE / "config" / "wall_profiles"))
    p.add_argument("--y-axis", choices=["down", "up"], default="down",
                   help="wall の +y の向き。down（既定）が SAD のラティスの座標、up は図として見る版（_yup）")
    a = p.parse_args(argv)
    name = a.name or Path(a.step).stem
    res = build(a.step, a.ring, a.s_up, a.y_axis == "down", name)
    out = Path(a.outdir) / f"{name}{'_yup' if a.y_axis == 'up' else ''}.json"
    out.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    s = [r["s"] for r in res["sections"]]
    print(f"{out.name}: 断面 {len(s)} 個（形状 {len(res['shapes'])} 種）、"
          f"s = {min(s):.4f} … {max(s):.4f}")


if __name__ == "__main__":
    _main()
