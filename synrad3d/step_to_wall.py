#!/usr/bin/env python3
"""
step_to_wall.py — IR の真空部分の 3D モデル（STEP）から Synrad3D の断面列を作る

CST などで書き出した「真空領域の立体」をビーム軸に垂直な面で切り、各 s の開口を
そのまま shape_def にする。結果は config/wall_profiles/IR_<RING>_step.json に書き、
synrad3d_wall.py の差し込み台帳から {"sections_file": ...} で読み込む。

座標の対応（SuperKEKB IR のモデル IR_modified_11_vacuum.stp の場合）:
  CAD x … SAD / Bmad の全体座標の -x（180° 回転。CAD の X 軸は全体座標の x 軸と平行）
  CAD y … 水平方向 x（+y がリングの外側 = 両リングとも wall file の +x）
  CAD z … 垂直方向（上向き）。wall の +y は CAD の -z（下向き。SAD のラティスの右手系）
  ラティスの s は両リングとも CAD の -x 向きに増える。SAD は粒子を正電荷として
  扱うので、HER は「s の正の向きに進む陽電子」として書かれており、実際の電子は
  s の負の向き（CAD の +x 向き）に進む。LER の陽電子は s の正の向き（CAD の -x 向き）。
  実機の上流は LER が CAD の +x 側（s < 0）、HER が CAD の -x 側（s > 0）。

基準軌道（wall の座標の軸）:
  Bmad ラティスでは IP の sad_geo = 1 により、ソレノイド区間（IP ± 4 m）の基準軌道は
  IP でのビームの向きに伸びる直線になる（区間の端の patch で外側の座標系に戻す）。
  その向きは全体座標の x 軸に対し LER -33.000 mrad、HER +50.000 mrad
  （dispog の OChi1）。CAD の X 軸を全体座標の x 軸と平行とみなし、この直線に垂直な
  面で切る。閉軌道のずれ（LER は ±4 m で約 3 mm）は Synrad3D の追跡で入る。

IP:
  CAD の x に垂直な面で 50 mm おきに切り、|x| >= 600 mm の各パイプ断面の中心を
  直線で当てはめる（傾きが負のパイプが LER、正のパイプが HER）。2 本の直線の
  交点を IP とする（IP チェンバの中心軸と入射・出射の 4 本のパイプの中心線も
  0.05 mm 以内でこの点を通る）。垂直方向は CAD z = 0 をビーム面とする。
  --pipe-axis を付けると、基準軌道の代わりに当てはめたパイプ軸に沿って切る（旧方式）。

断面列の作り方:
  1. 軸に垂直な面で s を粗く（既定 5 mm）切り、ビーム軸を含む連結領域を取る
  2. 隣り合う 2 断面の中点を切り、r(θ) が直線補間から tol 以上ずれていれば
     区間を半分に割る（最小 0.25 mm）。段差やリッジの山・谷はこれで拾える
  3. r(θ) の直線補間で再現できる中間断面を落とす（Synrad3D の補間と同じ考え方）
  4. 残った断面を shape_def にする。楕円（円）で表せるものは中心を r0 にした
     1 頂点の楕円、それ以外は多角形（星形でなければ r(θ) の最小値で近似）

必要なパッケージ: cadquery-ocp（OpenCascade）, shapely, numpy, ezdxf（dxf_to_wall 用）

使い方:
  python step_to_wall.py IR_modified_11_vacuum.stp --ring ler
  python step_to_wall.py IR_modified_11_vacuum.stp --ring her --tol 0.02
  python step_to_wall.py IR_modified_11_vacuum.stp --axes-only   # 軸の当てはめだけ表示
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np
from shapely import set_precision
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import linemerge, unary_union

from OCP.STEPControl import STEPControl_Reader
from OCP.TopExp import TopExp_Explorer
from OCP.TopAbs import TopAbs_SOLID, TopAbs_EDGE, TopAbs_FACE, TopAbs_WIRE
from OCP.TopoDS import TopoDS
from OCP.gp import gp_Ax3, gp_Pln, gp_Pnt, gp_Dir
from OCP.BRepAlgoAPI import BRepAlgoAPI_Common, BRepAlgoAPI_Section
from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
from OCP.BRep import BRep_Tool
from OCP.BRepAdaptor import BRepAdaptor_Curve
from OCP.BRepMesh import BRepMesh_IncrementalMesh
from OCP.TopLoc import TopLoc_Location
from OCP.GCPnts import GCPnts_QuasiUniformDeflection
from OCP.Bnd import Bnd_Box
from OCP.BRepBndLib import BRepBndLib

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import dxf_to_wall as dw  # noqa: E402  validate / simplify を共用

# リングごとの約束（CAD 上の傾きの符号と進行方向）
# slope_sign: CAD 上のパイプの傾きの符号、s_dir: ラティスの s が増える CAD x の向き、
# ref_angle: IP での基準軌道の向き（全体座標の x 軸に対して。dispog の OChi1）
RINGS = {
    "ler": {"slope_sign": -1, "s_dir": -1, "ref_angle_rad": -0.033, "tag": "P"},
    "her": {"slope_sign": +1, "s_dir": -1, "ref_angle_rad": +0.050, "tag": "E"},
}
N_THETA = 180          # r(θ) 比較の角度点数
DEFLECTION = 0.01      # 曲線を折れ線にするときの許容差 [mm]


# --------------------------------------------------------------------------
# STEP の読み込みと平面での切断
# --------------------------------------------------------------------------


def load_solids(path):
    r = STEPControl_Reader()
    if r.ReadFile(str(path)).name != "IFSelect_RetDone":
        raise ValueError(f"STEP を読めません: {path}")
    r.TransferRoots()
    sh = r.OneShape()
    ex = TopExp_Explorer(sh, TopAbs_SOLID)
    out = []
    while ex.More():
        s = TopoDS.Solid(ex.Current())
        b = Bnd_Box()
        BRepBndLib.Add_s(s, b)
        lo, hi = b.CornerMin(), b.CornerMax()
        out.append((s, np.array([lo.X(), lo.Y(), lo.Z()]), np.array([hi.X(), hi.Y(), hi.Z()])))
        ex.Next()
    if not out:
        raise ValueError("STEP に立体（SOLID）がありません")
    return out


def _edge_pts(e):
    d = GCPnts_QuasiUniformDeflection(BRepAdaptor_Curve(e), DEFLECTION)
    return [(d.Value(i).X(), d.Value(i).Y(), d.Value(i).Z()) for i in range(1, d.NbPoints() + 1)]


MAX_GAP = 1.0          # 交線のすき間をつなぐ上限 [mm]
GAP_STATS = {"closed": 0, "max": 0.0}


def _chain_loops(segs):
    """
    交線の折れ線をつないで閉ループにする。端点が一致しないところ（曲面の交線が
    欠けたところ）は、MAX_GAP 以内なら直線で閉じる。φ10 mm の管で 0.6 mm の弦の
    ずれは 0.01 mm 程度。
    """
    segs = [np.asarray(s, float) for s in segs if len(s) >= 2]
    loops = []
    used = [False] * len(segs)
    for i0 in range(len(segs)):
        if used[i0]:
            continue
        used[i0] = True
        cur = [segs[i0]]
        while True:
            head, tail = cur[0][0], cur[-1][-1]
            if np.linalg.norm(tail - head) < 1e-6 and sum(len(c) for c in cur) > 3:
                break
            best, bd, rev = None, np.linalg.norm(tail - head), False
            if sum(len(c) for c in cur) <= 3:
                bd = np.inf                      # 1 本目だけでは閉じない
            for j, s in enumerate(segs):
                if used[j]:
                    continue
                d0, d1 = np.linalg.norm(s[0] - tail), np.linalg.norm(s[-1] - tail)
                if d0 < bd:
                    best, bd, rev = j, d0, False
                if d1 < bd:
                    best, bd, rev = j, d1, True
            if best is None:                     # 始点に戻るのがいちばん近い → 閉じる
                gap = np.linalg.norm(tail - head)
                if gap > MAX_GAP:
                    cur = None
                elif gap > 1e-4:
                    GAP_STATS["closed"] += 1
                    GAP_STATS["max"] = max(GAP_STATS["max"], gap)
                break
            if bd > 1e-4:
                GAP_STATS["closed"] += 1
                GAP_STATS["max"] = max(GAP_STATS["max"], bd)
            used[best] = True
            cur.append(segs[best][::-1] if rev else segs[best])
        if cur:
            pts = np.vstack(cur)
            if len(pts) >= 3:
                loops.append(pts)
    return loops


def _faces_common(s, o, n, u, v, half):
    """面と立体の共通部分（BRepAlgoAPI_Common）→ shapely 多角形のリスト。"""
    face = BRepBuilderAPI_MakeFace(gp_Pln(gp_Ax3(gp_Pnt(*o), gp_Dir(*n), gp_Dir(*u))),
                                   -half, half, -half, half).Face()
    out = []
    fx = TopExp_Explorer(BRepAlgoAPI_Common(face, s).Shape(), TopAbs_FACE)
    while fx.More():
        f = TopoDS.Face(fx.Current())
        wx = TopExp_Explorer(f, TopAbs_WIRE)
        rings = []
        while wx.More():
            segs = []
            ex = TopExp_Explorer(wx.Current(), TopAbs_EDGE)
            while ex.More():
                P = np.array(_edge_pts(TopoDS.Edge(ex.Current()))) - o
                if len(P) >= 2:
                    segs.append(np.c_[P @ u, P @ v])
                ex.Next()
            rings += _chain_loops(segs)
            wx.Next()
        if rings:
            rings.sort(key=lambda r: -Polygon(r).area)
            pg = Polygon(rings[0], rings[1:]).buffer(0)
            if pg.area > 1e-6:
                out.append(pg)
        fx.Next()
    return out


def _faces_section(s, o, n, u, v):
    """面と立体の交線（BRepAlgoAPI_Section）をつないだ閉ループ → shapely 多角形のリスト。"""
    sec = BRepAlgoAPI_Section(s, gp_Pln(gp_Pnt(*o), gp_Dir(*n)))
    sec.Build()
    if not sec.IsDone():
        return []
    segs = []
    ex = TopExp_Explorer(sec.Shape(), TopAbs_EDGE)
    while ex.More():
        P = np.array(_edge_pts(TopoDS.Edge(ex.Current()))) - o
        if len(P) >= 2:
            segs.append(np.c_[P @ u, P @ v])
        ex.Next()
    polys = sorted((Polygon(l).buffer(0) for l in _chain_loops(segs)), key=lambda p: -p.area)
    polys = [p for p in polys if p.area > 1e-6]
    out = []                                  # 入れ子（穴）は同じ立体の中だけで差し引く
    for pg in polys:
        for i, q in enumerate(out):
            if q.contains(pg.representative_point()):
                out[i] = q.difference(pg)
                break
        else:
            out.append(pg)
    return out


MESH_TOL = 0.005       # 三角形に分けるときの許容差 [mm]
_MESHES = {}
REPAIRED = {"section": [], "mesh": []}      # 一部が抜けて切り直した断面の位置（CAD）


def _mesh(s):
    """立体の表面の三角形 (n, 3, 3) [mm]。面どうしは縁の点を共有するので、面の交線が
    欠けている壊れた立体でも閉じる。"""
    if id(s) not in _MESHES:
        BRepMesh_IncrementalMesh(s, MESH_TOL, False, 0.05, True)
        out = []
        ex = TopExp_Explorer(s, TopAbs_FACE)
        while ex.More():
            loc = TopLoc_Location()
            t = BRep_Tool.Triangulation_s(TopoDS.Face(ex.Current()), loc)
            if t is not None:
                mv = loc.Transformation()
                p = [t.Node(i).Transformed(mv) for i in range(1, t.NbNodes() + 1)]
                p = np.array([[q.X(), q.Y(), q.Z()] for q in p])
                k = np.array([t.Triangle(i).Get() for i in range(1, t.NbTriangles() + 1)]) - 1
                out.append(p[k])
            ex.Next()
        _MESHES[id(s)] = np.concatenate(out)
    return _MESHES[id(s)]


def _faces_mesh(s, o, n, u, v):
    """三角形に分けた立体の断面 → shapely 多角形のリスト。"""
    q = (_mesh(s) - o) @ np.array([u, v, n]).T
    above = q[:, :, 2] > 0
    q, above = (w[above.any(axis=1) & ~above.all(axis=1)] for w in (q, above))
    segs = []
    for t, up in zip(q, above):
        segs.append([t[a, :2] + (t[b, :2] - t[a, :2]) * t[a, 2] / (t[a, 2] - t[b, 2])
                     for a, b in ((0, 1), (1, 2), (2, 0)) if up[a] != up[b]])
    if not segs:
        return []
    lines = linemerge(set_precision(unary_union([LineString(g) for g in segs]), 1e-4))
    loops = _chain_loops([np.array(g.coords) for g in getattr(lines, "geoms", [lines])
                          if g.length > 0])
    polys = sorted((Polygon(g).buffer(0) for g in loops), key=lambda p: -p.area)
    out = []
    for pg in (p for p in polys if p.area > 1e-6):
        for i, w in enumerate(out):
            if w.contains(pg.representative_point()):
                out[i] = w.difference(pg)
                break
        else:
            out.append(pg)
    return out


def slice_plane(solids, origin, normal, u, half=150.0):
    """
    origin を通り normal に垂直な面で切る。面内座標 (u, v = normal × u) [mm] の
    shapely 図形を返す（立体ごとの断面の和集合）。

    まず面と立体の共通部分（BRepAlgoAPI_Common）を取る。Common はリッジのような曲面や
    壊れた立体で失敗し、断面の一部だけが何も言わずに抜けることがある。そこで三角形に
    分けた立体の断面と面積を比べ、足りないときは交線（BRepAlgoAPI_Section）をつないだ
    もの、それも足りなければ三角形の断面を使う。Section は面が立体の平らな端面と重なると
    崩れるので、はじめからは使わない。
    """
    o = np.asarray(origin, float)
    n = np.asarray(normal, float); n = n / np.linalg.norm(n)
    u = np.asarray(u, float); u = u - n * (u @ n); u = u / np.linalg.norm(u)
    v = np.cross(n, u)
    polys, fixed = [], False
    for s, lo, hi in solids:
        corners = np.array([[a, b, c] for a in (lo[0], hi[0]) for b in (lo[1], hi[1])
                            for c in (lo[2], hi[2])])
        dist = (corners - o) @ n
        if dist.min() > 1e-6 or dist.max() < -1e-6:
            continue
        got = _faces_common(s, o, n, u, v, half)
        ref = _faces_mesh(s, o, n, u, v)
        if _short(got, ref):
            part = bool(got)                  # 一部だけ抜けていた（空なら抜けたと分かる）
            got = _faces_section(s, o, n, u, v)
            how = "section"
            if _short(got, ref) or _short(ref, got):
                got, how = ref, "mesh"
            if part or how == "mesh":
                REPAIRED[how].append(tuple(o))
            fixed = True
        polys += got
    if not polys:
        return None
    if fixed:                                 # 突き合わせの立体の間にできる丸めのすき間を閉じる
        polys = [p.buffer(1e-3, join_style="mitre") for p in polys]
        return unary_union(polys).buffer(-1e-3, join_style="mitre")
    return unary_union(polys)


def _short(a, b):
    """断面 a の面積が b より明らかに小さいか（0.2 mm² と 0.5% の大きいほうを超える）。"""
    a, b = (sum(p.area for p in q) for q in (a, b))
    return b - a > max(0.2, 0.005 * b)


def _parts(g):
    if g is None:
        return []
    return list(g.geoms) if g.geom_type in ("MultiPolygon", "GeometryCollection") else [g]


# --------------------------------------------------------------------------
# ビーム軸の当てはめ
# --------------------------------------------------------------------------


def fit_axes(solids, x_min_abs=600.0, step=50.0):
    """
    CAD x に垂直な面で切ってパイプ中心を集め、LER / HER の軸を当てはめる。
    戻り値 {"ip": [x, y, z], "ler": {"angle":…}, "her": {…}, ...}（mm, rad）。
    """
    lo = min(s[1][0] for s in solids); hi = max(s[2][0] for s in solids)
    y_mid = float(np.mean([(s[1][1] + s[2][1]) / 2 for s in solids]))
    pts = []
    for x in np.arange(math.ceil(lo / step) * step + step + 0.37, hi - step / 2, step):
        if abs(x) < x_min_abs:
            continue
        g = slice_plane(solids, (x, y_mid, 0.0), (1, 0, 0), (0, 1, 0), half=600)
        for p in _parts(g):
            if p.area < 50.0:                 # 端面の切れ端などは使わない
                continue
            c = p.centroid
            pts.append((x, c.x + y_mid, c.y))
    pts = np.array(pts)
    # 各断面で y の小さい方 / 大きい方に分け、x の符号ごとに組み直して 2 本の直線にする
    lines = {}
    for name, cfg in RINGS.items():
        sel = []
        for x in np.unique(pts[:, 0]):
            row = pts[pts[:, 0] == x]
            if len(row) < 2:
                continue
            row = row[np.argsort(row[:, 1])]
            # LER（傾き負）は +x で -y 側、-x で +y 側。HER はその逆
            want_low = (x > 0) == (cfg["slope_sign"] < 0)
            sel.append(row[0] if want_low else row[-1])
        sel = np.array(sel)
        for _ in range(3):                    # 外れ点（3 mm 超）を除いて当てはめ直す
            k, c = np.polyfit(sel[:, 0], sel[:, 1], 1)
            res = sel[:, 1] - (k * sel[:, 0] + c)
            if abs(res).max() <= 3.0:
                break
            sel, res = sel[abs(res) <= 3.0], res[abs(res) <= 3.0]
        lines[name] = {"k": float(k), "c": float(c), "n": int(len(sel)),
                       "resid_max_mm": float(abs(res).max()),
                       "z_center_mm": {"x<0": float(sel[sel[:, 0] < 0, 2].mean()),
                                       "x>0": float(sel[sel[:, 0] > 0, 2].mean())}}
    a, b = lines["ler"], lines["her"]
    xi = (b["c"] - a["c"]) / (a["k"] - b["k"])
    yi = a["k"] * xi + a["c"]
    out = {"ip_cad_mm": [xi, yi, 0.0]}
    for name in RINGS:
        L = lines[name]
        out[name] = {"angle_rad": math.atan(L["k"]), "fit_points": L["n"],
                     "resid_max_mm": L["resid_max_mm"], "pipe_z_center_mm": L["z_center_mm"]}
    out["crossing_angle_rad"] = out["her"]["angle_rad"] - out["ler"]["angle_rad"]
    return out


# --------------------------------------------------------------------------
# リングの座標系での断面
# --------------------------------------------------------------------------


class RingFrame:
    """CAD → wall 座標（s: IP からラティスの s の向きに [mm]、x: CAD +y 側、y: CAD z）。"""

    def __init__(self, axes, ring, use_pipe_axis=False, cad_rotation=0.0):
        cfg = RINGS[ring]
        if use_pipe_axis:
            ang = axes[ring]["angle_rad"]
        else:
            # 基準軌道。CAD は全体座標を 180° + cad_rotation 回したもの（傾きは π で不変）
            ang = cfg["ref_angle_rad"] - cad_rotation
        self.angle = ang
        self.ip = np.array(axes["ip_cad_mm"], float)
        d = np.array([math.cos(ang), math.sin(ang), 0.0])
        self.t = cfg["s_dir"] * d                          # ラティスの s が増える向き
        self.u = np.array([-math.sin(ang), math.cos(ang), 0.0])  # 水平、CAD +y 側 = 外側
        if self.u[1] < 0:
            self.u = -self.u

    def origin(self, s_mm):
        return self.ip + s_mm * self.t

    def section(self, solids, s_mm, half=150.0):
        """s [mm] の断面のうち、ビーム軸を含む連結領域（無ければ最も近いもの）。"""
        # 面内座標は (u, v)。v = t × u が上向きになるよう、t の向きに応じて u を選ぶ
        n = self.t
        u = self.u
        v = np.cross(n, u)
        flip = v[2] < 0                    # v が下向きなら y を反転して返す
        g = slice_plane(solids, self.origin(s_mm), n, u, half)
        parts = _parts(g)
        if not parts:
            return None
        p0 = Point(0, 0)
        inside = [p for p in parts if p.contains(p0)]
        if not inside:
            return None
        main = inside[0]
        if flip:
            from shapely.affinity import scale
            main = scale(main, 1.0, -1.0, origin=(0, 0))
        return main


def r_theta(poly, n=N_THETA, center=(0.0, 0.0)):
    """center から見た最初の壁までの距離 r(θ) [mm]（θ = 0..2π を n 点）。"""
    cx, cy = center
    ext = np.asarray(poly.exterior.coords)[:-1] - (cx, cy)
    x1, y1 = ext[:, 0], ext[:, 1]
    x2, y2 = np.roll(x1, -1), np.roll(y1, -1)
    ex, ey = x2 - x1, y2 - y1
    out = np.empty(n)
    for i, a in enumerate(np.linspace(0, 2 * math.pi, n, endpoint=False)):
        dx, dy = math.cos(a), math.sin(a)
        den = dx * ey - dy * ex
        with np.errstate(divide="ignore", invalid="ignore"):
            t = (x1 * ey - y1 * ex) / den
            w = (x1 * dy - y1 * dx) / den
        ok = (np.abs(den) > 1e-15) & (t > 1e-9) & (w >= -1e-9) & (w <= 1 + 1e-9)
        out[i] = t[ok].min() if ok.any() else np.nan
    return out


# --------------------------------------------------------------------------
# s 方向のサンプリングと間引き
# --------------------------------------------------------------------------


def _dev(a, b):
    d = np.abs(np.asarray(a) - np.asarray(b))
    return float(np.inf) if np.isnan(d).all() else float(np.nanmax(d))


def sample(solids, frame, s_lo, s_hi, coarse=5.0, fine=0.25, tol=0.02, log=None):
    """適応サンプリング。戻り値 [(s_mm, polygon, r(θ))]（s 昇順）。"""
    cache, missing = {}, []
    for q in REPAIRED.values():
        q.clear()

    def get(s):
        s = round(s, 4)
        if s not in cache:
            p = frame.section(solids, s)
            if p is None:
                # 立体の継ぎ目ちょうどで空になることがあるので、わずかにずらす
                for ds in (0.02, -0.02, 0.05, -0.05):
                    q = frame.section(solids, s + ds)
                    if q is not None:
                        p = q
                        break
            if p is None:
                missing.append(s)
            cache[s] = (p, r_theta(p) if p is not None else None)
        return cache[s]

    grid = list(np.arange(s_lo, s_hi + 1e-9, coarse))
    if s_lo < 0 < s_hi:                      # IP（s = 0）を必ず切る
        grid = sorted(set(grid) | {0.0})
    for s in grid:
        get(s)

    def refine(a, b, depth=0):
        pa, ra = get(a); pb, rb = get(b)
        if ra is None or rb is None:
            return
        if b - a <= fine:
            return
        m = (a + b) / 2
        pm, rm = get(m)
        if rm is None:
            return
        if _dev(rm, (ra + rb) / 2) > tol:
            refine(a, m, depth + 1)
            refine(m, b, depth + 1)

    for i, (a, b) in enumerate(zip(grid, grid[1:])):
        refine(a, b)
        if log and i % 100 == 0:
            log(f"  s = {a:8.1f} mm まで（断面 {len(cache)} 個）")
    for how, name in (("section", "交線をつないで"), ("mesh", "三角形に分けて")):
        at = sorted({round(float((np.array(o) - frame.ip) @ frame.t), 1) for o in REPAIRED[how]})
        if at and log:
            log(f"{name}切り直した断面 {len(at)} 個: s = " + ", ".join(map(str, at)) + " mm")
    if missing and log:
        log("警告: 切れなかった断面があります。前後の断面を直線でつなぐので、形を確かめてください: s = "
            + ", ".join(f"{s:.1f}" for s in sorted(missing)[:20]) + " mm")
    out = [(s, p, r) for s, (p, r) in sorted(cache.items()) if p is not None]
    return out


def thin(samples, tol=0.02):
    """r(θ) の直線補間で再現できる中間断面を落とす（両端と折れ点を残す）。"""
    keep = [0]
    i = 0
    n = len(samples)
    must = {k for k, x in enumerate(samples) if abs(x[0]) < 1e-9}   # IP（s = 0）は必ず残す
    while i < n - 1:
        j = i + 1
        while j + 1 < n:
            s_i, r_i = samples[i][0], samples[i][2]
            s_j, r_j = samples[j + 1][0], samples[j + 1][2]
            ok = True
            for k in range(i + 1, j + 1):
                w = (samples[k][0] - s_i) / (s_j - s_i)
                if _dev(samples[k][2], (1 - w) * r_i + w * r_j) > tol:
                    ok = False
                    break
            if not ok or j in must:
                break
            j += 1
        keep.append(j)
        i = j
    return [samples[k] for k in keep]


# --------------------------------------------------------------------------
# 断面 → shape_def
# --------------------------------------------------------------------------


def _ellipse_fit(poly, tol):
    x0, y0, x1, y1 = poly.bounds
    cx, cy, a, b = (x0 + x1) / 2, (y0 + y1) / 2, (x1 - x0) / 2, (y1 - y0) / 2
    if not poly.contains(Point(cx, cy)):
        return None
    th = np.linspace(0, 2 * math.pi, N_THETA, endpoint=False)
    r_e = a * b / np.sqrt((b * np.cos(th)) ** 2 + (a * np.sin(th)) ** 2)
    r_p = r_theta(poly, center=(cx, cy))
    if np.nanmax(np.abs(r_p - r_e)) <= tol:
        return cx, cy, a, b
    return None


def _vertex_candidates(v, tol):
    """頂点列 v [m] を ≤ MAX_VERTEX に間引いた候補を順に出す。"""
    w, _ = dw.simplify(v, tol=tol / 2000, closed=True)
    yield w
    ring = Polygon([(p[0], p[1]) for p in v]).buffer(0)
    if ring.geom_type != "Polygon" or ring.is_empty:
        return
    step = tol / 2000
    for _ in range(14):                      # 円弧へのまとめ込みを使わず直線だけで間引く
        q = list(ring.simplify(step).exterior.coords)[:-1]
        if len(q) >= 3:
            if Polygon(q).exterior.is_ccw is False:
                q = q[::-1]
            yield dw._rotate_to_start([[x, y, 0.0] for x, y in q])
        step *= 1.6


def _dev_of(w, poly):
    """頂点規則を満たさなければ None。満たせば Bmad の規則で戻した形と元の断面の r(θ) の最大差 [mm]。"""
    if not (3 <= len(w) <= dw.MAX_VERTEX) or dw.validate(w):
        return None
    try:
        back = Polygon([(x * 1000, y * 1000) for x, y in _sw()._shape_polygon(
            {"r0": [0.0, 0.0], "v": w}, step_deg=1.0)])
    except Exception:
        return None
    d = np.abs(r_theta(back) - r_theta(poly))
    return float(d.max()) if np.isfinite(d).all() else None


_SW = None


def _sw():
    """synrad3d_wall（Bmad の頂点規則で形を戻す _shape_polygon を使う）。"""
    global _SW
    if _SW is None:
        sys.path.insert(0, str(_HERE.parent))
        import synrad3d_wall as m
        _SW = m
    return _SW


def to_shape(poly, tol=0.02):
    """shapely 多角形 [mm] → (shape dict [m], 説明)。"""
    e = _ellipse_fit(poly, tol)
    if e is not None:
        cx, cy, a, b = (round(x, 4) for x in e)
        return ({"r0": [cx / 1000, cy / 1000], "v": [[0.0, 0.0, a / 1000, b / 1000]]},
                "circle" if abs(a - b) < tol else "ellipse")
    # 多角形。ビーム軸（原点）を r0 にする。候補のうち元の断面に最も近いものを使う
    best = None                               # (ずれ, 頂点, 種別)
    ext = list(Polygon(poly.exterior).simplify(tol / 4).exterior.coords)[:-1]
    if Polygon(ext).exterior.is_ccw is False:
        ext = ext[::-1]
    v = dw._rotate_to_start([[x / 1000, y / 1000, 0.0] for x, y in ext])
    if not dw.validate(v):
        for w in _vertex_candidates(v, tol):
            d = _dev_of(w, poly)
            if d is not None and (best is None or d < best[0]):
                best = (d, w, "polygon")
            if best and best[0] <= 3 * tol:
                break
    if best is None or best[0] > 3 * tol:
        # 星形でない（または間引けない）→ 原点から見た r(θ) の最小値で近似
        th = np.linspace(0, 2 * math.pi, 720, endpoint=False)
        r = r_theta(poly, n=720)
        v = [[ri * math.cos(t) / 1000, ri * math.sin(t) / 1000, 0.0]
             for ri, t in zip(r, th) if np.isfinite(ri)]
        for w in _vertex_candidates(v, tol):
            d = _dev_of(w, poly)
            if d is not None and (best is None or d < best[0]):
                best = (d, w, "envelope")
            if best and best[0] <= 3 * tol:
                break
    if best is None:
        raise ValueError("断面を shape_def にできませんでした")
    d, w, kind = best
    return ({"r0": [0.0, 0.0], "v": [[round(c, 7) for c in p] for p in w], "_dev_mm": round(d, 3)},
            kind)


def _key(sh):
    return json.dumps(sh, sort_keys=True)


def build(step_path, ring, s_lo=None, s_hi=None, coarse=5.0, fine=0.25, tol=0.02,
          margin=30.0, log=print, cache=None, use_pipe_axis=False, cad_rotation=0.0):
    solids = load_solids(step_path)
    log(f"立体 {len(solids)} 個を読み込みました")
    axes = fit_axes(solids)
    fr = RingFrame(axes, ring, use_pipe_axis, cad_rotation)
    pipe = axes[ring]["angle_rad"]
    axes[ring]["slice_angle_rad"] = fr.angle
    axes[ring]["slice_axis"] = "pipe" if use_pipe_axis else "reference orbit"
    log(f"{ring.upper()}: {'パイプ軸' if use_pipe_axis else '基準軌道'}（CAD x に対し "
        f"{fr.angle * 1e3:+.3f} mrad）に垂直に切ります。パイプ軸は {pipe * 1e3:+.3f} mrad、"
        f"差 {(pipe - fr.angle) * 1e3:+.3f} mrad")
    # 範囲: 軸上で立体のある範囲（端の margin [mm] を除く）
    if s_lo is None or s_hi is None:
        corners = np.array([c for _, lo, hi in solids for c in (lo, hi)])
        proj = (corners - fr.ip) @ fr.t
        s_lo = proj.min() + margin if s_lo is None else s_lo
        s_hi = proj.max() - margin if s_hi is None else s_hi
    log(f"{ring.upper()}: s = {s_lo:.1f} .. {s_hi:.1f} mm を切ります")
    cache = Path(cache) if cache else None
    if cache and cache.exists():
        import pickle
        samp = pickle.loads(cache.read_bytes())
        log(f"切断結果をキャッシュから読みました: {cache}")
    else:
        samp = sample(solids, fr, s_lo, s_hi, coarse, fine, tol, log)
        if cache:
            import pickle
            cache.write_bytes(pickle.dumps(samp))
    kept = thin(samp, tol)
    log(f"断面 {len(samp)} 個を切り、{len(kept)} 個に間引きました")

    shapes, names, secs, kinds = {}, {}, [], {}
    tag = RINGS[ring]["tag"]
    from shapely.affinity import scale        # wall の +y は CAD の -z（下向き）
    kept = [(s, scale(poly, 1.0, -1.0, origin=(0, 0)), r) for s, poly, r in kept]
    for s, poly, _r in kept:
        sh, kind = to_shape(poly, tol)
        k = _key(sh)
        if k not in names:
            names[k] = f"IR{tag}_{len(names) + 1:03d}"
            shapes[names[k]] = dict(sh, _kind=kind)
            kinds[kind] = kinds.get(kind, 0) + 1
        secs.append({"s": round(s / 1000, 7), "shape": names[k]})
    worst = max(((sh.get("_dev_mm", 0.0), n) for n, sh in shapes.items()), default=(0.0, ""))
    bad = {n: dw.validate(sh["v"]) for n, sh in shapes.items()
           if len(sh["v"]) > 1 and dw.validate(sh["v"])}
    big = [n for n, sh in shapes.items() if len(sh["v"]) > dw.MAX_VERTEX]
    return {
        "_note": "step_to_wall.py で STEP から作った IR の断面列。s は IP からラティスの s の向きに測った距離 [m]。断面は基準軌道（IP を通る直線）に垂直で、x, y は基準軌道からの距離。",
        "source": Path(step_path).name,
        "ring": ring.upper(),
        "axes": axes,
        "settings": {"coarse_mm": coarse, "fine_mm": fine, "tol_mm": tol,
                     "y_axis": "CAD -z（下向き）"},
        "sections": secs,
        "shapes": shapes,
    }, {"samples": len(samp), "kept": len(kept), "shapes": len(shapes), "kinds": kinds,
        "invalid": bad, "too_many_vertices": big, "worst": worst}


def main(argv=None):
    p = argparse.ArgumentParser(description="STEP（真空領域の立体）→ Synrad3D の IR 断面列")
    p.add_argument("step")
    p.add_argument("--ring", choices=["ler", "her"])
    p.add_argument("-o", "--output", help="出力 JSON（既定 config/wall_profiles/IR_<RING>_step.json）")
    p.add_argument("--tol", type=float, default=0.02, help="形状と補間の許容差 [mm]（既定 0.02）")
    p.add_argument("--coarse", type=float, default=5.0, help="粗いサンプリング間隔 [mm]（既定 5）")
    p.add_argument("--fine", type=float, default=0.25, help="細分の最小間隔 [mm]（既定 0.25）")
    p.add_argument("--s-range", nargs=2, type=float, metavar=("LO", "HI"),
                   help="切る範囲 [mm]（IP からの距離。既定は立体のある範囲）")
    p.add_argument("--cache", help="切断結果のキャッシュ（pickle）。あれば切断を省く")
    p.add_argument("--pipe-axis", action="store_true",
                   help="基準軌道ではなく、当てはめたパイプ軸に垂直に切る（旧方式）")
    p.add_argument("--cad-rotation", type=float, default=0.0,
                   help="CAD の X 軸と全体座標の x 軸のなす角 [mrad]（既定 0）")
    p.add_argument("--axes-only", action="store_true", help="ビーム軸の当てはめ結果だけ表示")
    a = p.parse_args(argv)

    if a.axes_only:
        axes = fit_axes(load_solids(a.step))
        print(json.dumps(axes, indent=2, ensure_ascii=False))
        return 0
    if not a.ring:
        p.error("--ring を指定してください")
    lo, hi = (a.s_range if a.s_range else (None, None))
    data, st = build(a.step, a.ring, lo, hi, a.coarse, a.fine, a.tol, cache=a.cache,
                     use_pipe_axis=a.pipe_axis, cad_rotation=a.cad_rotation / 1000)
    out = Path(a.output) if a.output else (_HERE / "config" / "wall_profiles"
                                           / f"IR_{a.ring.upper()}_step.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    ax = data["axes"]
    print(f"IP（CAD）: ({ax['ip_cad_mm'][0]:.2f}, {ax['ip_cad_mm'][1]:.2f}) mm、"
          f"交差角 {ax['crossing_angle_rad'] * 1e3:.2f} mrad")
    print(f"{a.ring.upper()} パイプ軸: CAD x に対し {ax[a.ring]['angle_rad'] * 1e3:+.3f} mrad"
          f"（直線からのずれ最大 {ax[a.ring]['resid_max_mm']:.2f} mm）、切った軸: "
          f"{ax[a.ring]['slice_axis']} {ax[a.ring]['slice_angle_rad'] * 1e3:+.3f} mrad")
    print(f"断面 {st['samples']} → {st['kept']} 個、shape {st['shapes']} 種 {st['kinds']}")
    print(f"元の断面とのずれ（r(θ)）の最大: {st['worst'][0]:.3f} mm（{st['worst'][1]}）")
    if st["invalid"]:
        print("頂点規則に違反: " + ", ".join(st["invalid"]))
    if st["too_many_vertices"]:
        print("頂点が多すぎる: " + ", ".join(st["too_many_vertices"]))
    print(f"出力: {out}")
    return 1 if (st["invalid"] or st["too_many_vertices"]) else 0


if __name__ == "__main__":
    sys.exit(main())
