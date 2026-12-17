#!/usr/bin/env python3
"""
plan_to_wall.py — AutoCAD の平面図（DXF）から、水平方向の内壁プロファイル x±(s) を取り出す

AutoCAD の図面（リング全周にダクトブロックを配置したもの）を DXF で書き出し、
dispog の軌道に沿って「ビーム軸から ±x 方向に最初に当たる線」を拾う。
外径・冷却水路・フランジ外周などは内壁より外にあるので自然に除外される。
結果は config/wall_profiles/plan_<RING>.json に書き、synrad3d_wall.py の
差し込み台帳の "plan_profile" から読み込む（SR マスク・テーパーの反映）。

座標:
  図面 (X, Y) [mm] = (-1000*OGx, -1000*OGy)（skekb_layout の scale_mm_per_m = -1000）
  s [m]  … dispog の s。偏向部は OChi1 の変化から円弧で補間する
  x [mm] … 軌道からの水平距離。+x がリング外側（wall file と同じ）
  dispog の OG は閉軌道の幾何なので、シケインのバンプ区間では x は閉軌道からの距離。
  シケイン・IR・コリメータなど差し込み台帳の区間は synrad3d_wall 側で使わない。

拾う線（--layers で変更可）:
  {ler,her}ordered … 発注図ベースの平面図
  {ler,her}duct    … ダクトの平面図（HER の多く）
  {ler,her}dim     … SR マスクの三角形がこの画層に描かれている
  JSON の各区間には、線の出どころのブロック名と画層（ordered / duct / dim）が入る。
  "blocks" には、図面のダクトブロックごとの s 範囲（両端＝フランジ面）が入る
  "chamfers" には、短い斜めの線（SR マスクの頂点の下流側の面取りなど）が入る
  "dim_lines" には、dim 画層（SR マスク）の線がすべて入る（ほかの線に隠れたマスク用）
  （synrad3d_wall がダクトの位置に使う）。
  ブロック内の画層 0 の図形は、挿入したブロック参照の画層として扱う（AutoCAD と同じ）。

除外するもの:
  - CIRCLE / ELLIPSE（ボルト穴・ポート）、TEXT・寸法など
  - 線種が実線でないもの（中心線・隠れ線・想像線）
  - 軌道から --max-dist（既定 300 mm）より遠い図形（ブロック内の側面図・断面図）
  - 軌道に対して --max-angle（既定 60°）より立っている線（フランジ面・段の面）。
    段の位置は前後の線の端で決まる
  - 軌道から --min-dist（既定 15 mm）以内に入る図形（中心線・軌道の弦・ビームを横切る線）。
    内壁は軌道に近づかないので、図形ごと使わない
  - s 方向の広がりが --min-len（既定 0.1 m）より短い図形（BPM 電極・ボルト・枠など）

使い方:
  python plan_to_wall.py SKEKB_Layout_2025c.dxf --ler ../sler_1802_60_1.dispog \\
         --her ../sher_5781_60_1.dispog
  # DXF の読み込みに 1〜2 分かかるので、線分を .npz にキャッシュする（--cache）

必要なパッケージ: ezdxf, numpy, scipy
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import math
import re
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import skekb_layout as sk  # noqa: E402

CONTINUOUS = {"CONTINUOUS", ""}
DEFAULT_LAYERS = ("ordered", "duct", "dim")


# --------------------------------------------------------------------------
# 軌道（dispog → 図面座標の細かい折れ線）
# --------------------------------------------------------------------------

def build_orbit(dispog: str | Path, step_m: float = 0.05):
    """dispog の軌道を図面座標 [mm] の折れ線にする。偏向部は OChi1 の変化を含み角とする
    円弧（両端の点を厳密に通す）。戻り値 S [m], X [mm], Y [mm]。"""
    scale = sk.SETTINGS["coordinate"]["scale_mm_per_m"]
    els = sorted(sk.parse_dispog(dispog), key=lambda e: (e.s, e.index))
    pts = []
    for e in els:
        if pts and e.s - pts[-1][0] < 1e-9:
            continue
        pts.append((e.s, scale * e.ogx, scale * e.ogy, e.chi1))
    S, X, Y = [], [], []
    for (s0, x0, y0, c0), (s1, x1, y1, c1) in zip(pts, pts[1:]):
        ds = s1 - s0
        dchi = math.radians(((c1 - c0) + 180.0) % 360.0 - 180.0)
        chord = math.hypot(x1 - x0, y1 - y0)
        arc = abs(dchi) > 1e-9 and chord > 0
        if arc:
            R = chord / (2 * math.sin(dchi / 2))          # 符号付き
            hs = math.atan2(y1 - y0, x1 - x0) - dchi / 2   # 入口の向き
        m = max(1, int(math.ceil(ds / step_m)))
        for k in range(m):
            t = k / m
            if arc:
                a = t * dchi
                x = x0 + R * (math.sin(hs + a) - math.sin(hs))
                y = y0 - R * (math.cos(hs + a) - math.cos(hs))
            else:
                x, y = x0 + t * (x1 - x0), y0 + t * (y1 - y0)
            S.append(s0 + t * ds); X.append(x); Y.append(y)
    S.append(pts[-1][0]); X.append(pts[-1][1]); Y.append(pts[-1][2])
    return np.array(S), np.array(X), np.array(Y)


class OrbitProjector:
    """図面上の点を (s [m], x [mm]) に投影する。+x はリング外側。"""

    def __init__(self, S, X, Y):
        from scipy.spatial import cKDTree
        self.S, self.X, self.Y = S, X, Y
        self.tree = cKDTree(np.c_[X, Y])
        area = 0.5 * np.sum(X[:-1] * Y[1:] - X[1:] * Y[:-1])
        # 反時計回りなら左が内側 → 外側(+x)は右
        self.sign = -1.0 if area > 0 else 1.0

    def project(self, px, py):
        n = len(self.S)
        _, i = self.tree.query(np.c_[px, py])
        best_d2 = np.full(len(px), np.inf)
        s_out = np.zeros(len(px)); x_out = np.zeros(len(px))
        for j in (np.clip(i - 1, 0, n - 2), np.clip(i, 0, n - 2)):
            ax, ay = self.X[j], self.Y[j]
            bx, by = self.X[j + 1], self.Y[j + 1]
            tx, ty = bx - ax, by - ay
            L2 = tx * tx + ty * ty
            L2 = np.where(L2 > 0, L2, 1.0)
            u = np.clip(((px - ax) * tx + (py - ay) * ty) / L2, 0.0, 1.0)
            qx, qy = ax + u * tx, ay + u * ty
            d2 = (px - qx) ** 2 + (py - qy) ** 2
            L = np.sqrt(L2)
            cross = (tx * (py - ay) - ty * (px - ax)) / L
            better = d2 < best_d2
            best_d2 = np.where(better, d2, best_d2)
            s_out = np.where(better, self.S[j] + u * (self.S[j + 1] - self.S[j]), s_out)
            x_out = np.where(better, self.sign * cross, x_out)
        return s_out, x_out, np.sqrt(best_d2)


# --------------------------------------------------------------------------
# DXF → 線分（図面座標）
# --------------------------------------------------------------------------

def _transform(M, segs):
    """ezdxf の Matrix44（行ベクトル規約）で線分 (N,4) を変換する。"""
    A = np.array(list(M.rows()))
    def tr(xy):
        return xy[:, 0:1] * A[0, :2] + xy[:, 1:2] * A[1, :2] + A[3, :2]
    return np.c_[tr(segs[:, 0:2]), tr(segs[:, 2:4]), segs[:, 4:]]  # 4 列目以降はそのまま


def _layer_index(layer: str, ring: str, suffixes) -> int:
    """拾う画層なら suffixes の中の番号、拾わない画層なら -1。"""
    for k, suf in enumerate(suffixes):
        if layer.lower() == f"{ring.lower()}{suf}":
            return k
    return -1


def _flatten_block(doc, name, parent_layer, ring, suffixes, cache, depth=0):
    """ブロック定義の図形を、ブロック座標の線分列 (N,6) にする（ネストは展開）。
    5 列目は図形の番号（ブロック内で一意。短い図形の除外に使う）、6 列目は画層の番号
    （suffixes の中の位置）。"""
    from ezdxf import path as zpath
    key = (name, parent_layer)
    if key in cache:
        return cache[key]
    segs = []
    nid = 0
    for e in doc.blocks[name]:
        t = e.dxftype()
        layer = e.dxf.get("layer", "0")
        eff_layer = parent_layer if layer == "0" else layer
        if t == "INSERT":
            if depth > 8:
                continue
            sub = _flatten_block(doc, e.dxf.name, eff_layer, ring, suffixes, cache, depth + 1)
            if len(sub):
                t5 = _transform(e.matrix44(), sub)
                t5[:, 4] += nid
                nid = int(t5[:, 4].max()) + 1
                segs.append(t5)
            continue
        if t not in ("LINE", "LWPOLYLINE", "POLYLINE", "ARC", "SPLINE"):
            continue
        li = _layer_index(eff_layer, ring, suffixes)
        if li < 0:
            continue
        lt = e.dxf.get("linetype", "BYLAYER")
        if lt.upper() == "BYLAYER":
            lay = doc.layers.get(eff_layer) if doc.layers.has_entry(eff_layer) else None
            lt = lay.dxf.get("linetype", "Continuous") if lay else "Continuous"
        if lt.upper() not in CONTINUOUS and lt.upper() != "BYBLOCK":
            continue
        try:
            pts = np.array([(q.x, q.y) for q in zpath.make_path(e).flattening(0.02)])
        except Exception:
            continue
        if len(pts) >= 2:
            segs.append(np.c_[pts[:-1], pts[1:], np.full(len(pts) - 1, nid),
                              np.full(len(pts) - 1, li)])
            nid += 1
    out = np.vstack(segs) if segs else np.zeros((0, 6))
    cache[key] = out
    return out


_RE_HLABEL = re.compile(r"^\s*H\s*(\d+(?:\.\d+)?)", re.I)


def _block_labels(doc, name, cache, depth=0):
    """ブロック内の「H##」の記入（SR マスクの高さ）を (x, y, 文字列, 画層) で返す。"""
    if name in cache:
        return cache[name]
    out = []
    for e in doc.blocks[name]:
        t = e.dxftype()
        if t == "INSERT" and depth < 8:
            sub = _block_labels(doc, e.dxf.name, cache, depth + 1)
            if sub:
                M = e.matrix44()
                for x, y, txt, lay in sub:
                    v = M.transform((x, y, 0))
                    out.append((v.x, v.y, txt, lay))
            continue
        if t == "TEXT":
            txt = e.dxf.text
        elif t == "MTEXT":
            txt = e.plain_text()
        else:
            continue
        if _RE_HLABEL.match(txt or ""):
            p = e.dxf.insert
            out.append((p.x, p.y, txt.strip(), e.dxf.layer))
    cache[name] = out
    return out


def _block_dims(doc, name, cache, depth=0):
    """ブロック内の長さ寸法（DIMENSION）を (x2, y2, x3, y3, 値, 画層) で返す。
    SR マスクの位置（フランジからの距離）と長さの寸法を拾うため。"""
    if name in cache:
        return cache[name]
    out = []
    for e in doc.blocks[name]:
        t = e.dxftype()
        if t == "INSERT" and depth < 8:
            sub = _block_dims(doc, e.dxf.name, cache, depth + 1)
            if sub:
                M = e.matrix44()
                for x2, y2, x3, y3, v, lay in sub:
                    a = M.transform((x2, y2, 0)); b = M.transform((x3, y3, 0))
                    out.append((a.x, a.y, b.x, b.y, v, lay))
            continue
        if t != "DIMENSION":
            continue
        p2, p3 = e.dxf.get("defpoint2"), e.dxf.get("defpoint3")
        if p2 is None or p3 is None:
            continue
        try:
            v = e.get_measurement()
            v = float(v) if isinstance(v, (int, float)) else None
        except Exception:
            v = None
        if v is None:
            continue
        out.append((p2.x, p2.y, p3.x, p3.y, v, e.dxf.layer))
    cache[name] = out
    return out


def extract_segments(dxf_path, rings=("LER", "HER"), suffixes=DEFAULT_LAYERS):
    """図面のダクトブロック（画層 {ler,her}duct の INSERT）を展開し、リングごとに
    線分 (N,7) [x0, y0, x1, y1 (mm, 図面座標), 図形番号, 画層番号, 挿入番号] と
    ブロック名の一覧を返す。"""
    import ezdxf
    t0 = time.time()
    doc = ezdxf.readfile(str(dxf_path))
    print(f"DXF 読み込み {time.time() - t0:.0f} s", file=sys.stderr)
    out = {}
    for ring in rings:
        cache = {}
        segs, names, base = [], [], 0
        labels, lcache, dims, dcache = [], {}, [], {}
        for e in doc.modelspace().query("INSERT"):
            if e.dxf.layer.lower() != f"{ring.lower()}duct":
                continue
            loc = _flatten_block(doc, e.dxf.name, e.dxf.layer, ring, suffixes, cache)
            names.append(e.dxf.name)
            M = e.matrix44()
            for x, y, txt, lay in _block_labels(doc, e.dxf.name, lcache):
                v = M.transform((x, y, 0))
                labels.append((v.x, v.y, txt, lay, len(names) - 1))
            for x2, y2, x3, y3, val, lay in _block_dims(doc, e.dxf.name, dcache):
                a_ = M.transform((x2, y2, 0)); b_ = M.transform((x3, y3, 0))
                dims.append((a_.x, a_.y, b_.x, b_.y, val, lay, len(names) - 1))
            if not len(loc):
                continue
            g = _transform(e.matrix44(), loc)
            g[:, 4] += base
            base = int(g[:, 4].max()) + 1
            segs.append(np.c_[g, np.full(len(g), len(names) - 1)])
        out[ring] = (np.vstack(segs) if segs else np.zeros((0, 7)), names, labels, dims)
        print(f"{ring}: ダクトブロック {len(names)} 個, 線分 {len(out[ring][0])}",
              file=sys.stderr)
    return out


# --------------------------------------------------------------------------
# 線分 → x±(s)
# --------------------------------------------------------------------------

def wall_profile(segs, proj: OrbitProjector, circumference, grid_m=0.002,
                 piece_mm=50.0, max_dist=300.0, min_dist=15.0, max_angle_deg=60.0,
                 min_len_m=0.1, short_ok=None, short_min_m=0.03, dim_idx=-1):
    """各 s 格子点で、+x 側・−x 側それぞれ軌道に最も近い線の x [mm] と、その線を含む
    ブロック参照の番号を返す（無ければ NaN / -1）。

    s 方向の広がりが min_len_m より短い図形（BPM の電極・ボルト・ラベル枠など）は使わない。
    short_ok（挿入番号 → bool の配列）が真のブロックの図形は、短くても使う（アボート窓の
    斜面など、実際に短い区間で形が変わる所）。ただし short_min_m 未満の図形（フランジの外形・
    ボルトなど）と、画層番号 dim_idx の図形（寸法線）は除く。"""
    # 長い線は軌道の曲がりに沿うよう細かく割る（50 mm で曲率半径 15 m でもずれ 0.02 mm）
    L = np.hypot(segs[:, 2] - segs[:, 0], segs[:, 3] - segs[:, 1])
    n = np.maximum(1, np.ceil(L / piece_mm)).astype(int)
    idx = np.repeat(np.arange(len(segs)), n)
    k = np.concatenate([np.arange(m) for m in n]) if len(n) else np.zeros(0, int)
    t0 = k / n[idx]; t1 = (k + 1) / n[idx]
    a = segs[idx]
    ent = a[:, 4].astype(np.int64)
    # 出どころ = 挿入番号 * 16 + 画層番号（区間の区切りと報告に使う）
    insn = a[:, 6].astype(np.int64) * 16 + a[:, 5].astype(np.int64)
    x0 = a[:, 0] + t0 * (a[:, 2] - a[:, 0]); y0 = a[:, 1] + t0 * (a[:, 3] - a[:, 1])
    x1 = a[:, 0] + t1 * (a[:, 2] - a[:, 0]); y1 = a[:, 1] + t1 * (a[:, 3] - a[:, 1])

    sa, da, ra = proj.project(x0, y0)
    sb, db, rb = proj.project(x1, y1)
    keep = (ra < max_dist) & (rb < max_dist)
    # リングの継ぎ目（s = C → 0）をまたぐ断片は捨てる
    keep &= np.abs(sb - sa) < 0.5
    # 図形ごとの判定（軌道の近くにある部分だけで測る）
    #   - s 方向の広がりが min_len_m 未満 → BPM 電極・ボルトなどの小物
    #   - 軌道から min_dist 以内に入る → 中心線・軌道の弦・ビームを横切る線（フランジ面など）
    #     内壁は軌道に近づかないので、その図形ごと使わない
    if keep.any():
        e = ent[keep]
        ne = e.max() + 1
        lo = np.full(ne, np.inf); hi = np.full(ne, -np.inf); near = np.full(ne, np.inf)
        np.minimum.at(lo, e, np.minimum(sa[keep], sb[keep]))
        np.maximum.at(hi, e, np.maximum(sa[keep], sb[keep]))
        np.minimum.at(near, e, np.minimum(np.abs(da[keep]), np.abs(db[keep])))
        long_ = (hi - lo) >= min_len_m
        if short_ok is not None:
            ins_e = np.full(ne, -1, np.int64)
            ins_e[e] = (insn[keep] // 16)
            lay_e = np.full(ne, -1, np.int64)
            lay_e[e] = (insn[keep] % 16)
            long_ |= (ins_e >= 0) & short_ok[np.clip(ins_e, 0, len(short_ok) - 1)] \
                & ((hi - lo) >= short_min_m) & (lay_e != dim_idx)
        good = long_ & (near > min_dist)
        # 軌道をまたぐ断片（両端の x の符号が違う）も軌道に近づく
        cross = np.zeros(ne, bool)
        np.logical_or.at(cross, e, np.sign(da[keep]) != np.sign(db[keep]))
        good &= ~cross
        keep[keep] = good[e]
    sa, da, sb, db, insn = sa[keep], da[keep], sb[keep], db[keep], insn[keep]
    sw = sb < sa
    sa, sb = np.where(sw, sb, sa), np.where(sw, sa, sb)
    da, db = np.where(sw, db, da), np.where(sw, da, db)
    # 軌道に対して立っている線（フランジ面など）を除く
    ang = np.degrees(np.arctan2(np.abs(db - da), (sb - sa) * 1000.0))
    ok = ang < max_angle_deg
    sa, da, sb, db, insn = sa[ok], da[ok], sb[ok], db[ok], insn[ok]

    ng = int(math.ceil(circumference / grid_m)) + 1
    g0 = np.ceil(sa / grid_m - 1e-9).astype(int)
    g1 = np.floor(sb / grid_m + 1e-9).astype(int)
    cnt = np.maximum(g1 - g0 + 1, 0)
    ii = np.repeat(np.arange(len(sa)), cnt)
    gg = np.concatenate([np.arange(p, p + c) for p, c in zip(g0, cnt)]) if len(cnt) else \
        np.zeros(0, int)
    span = np.where(sb - sa > 0, sb - sa, 1.0)
    d = da[ii] + (gg * grid_m - sa[ii]) / span[ii] * (db[ii] - da[ii])
    gg = np.clip(gg, 0, ng - 1)

    out = []
    for side in (+1, -1):
        m = side * d > min_dist
        gs, ds_, ins_ = gg[m], side * d[m], insn[ii][m]
        o = np.lexsort((ds_, gs))
        gs, ds_, ins_ = gs[o], ds_[o], ins_[o]
        first = np.r_[True, gs[1:] != gs[:-1]]
        val = np.full(ng, np.nan); who = np.full(ng, -1)
        val[gs[first]] = side * ds_[first]; who[gs[first]] = ins_[first]
        out += [val, who]
    s = np.arange(ng) * grid_m
    return s, out[0], out[2], out[1], out[3]


def _dp(s, x, tol):
    """Douglas–Peucker（s [m], x [mm]）。残す添字を返す。"""
    keep = np.zeros(len(s), bool); keep[0] = keep[-1] = True
    stack = [(0, len(s) - 1)]
    while stack:
        i, j = stack.pop()
        if j <= i + 1:
            continue
        xi = x[i] + (s[i + 1:j] - s[i]) / (s[j] - s[i]) * (x[j] - x[i])
        e = np.abs(x[i + 1:j] - xi)
        k = int(np.argmax(e))
        if e[k] > tol:
            keep[i + 1 + k] = True
            stack += [(i, i + 1 + k), (i + 1 + k, j)]
    return np.nonzero(keep)[0]


def simplify_runs(s, x, who=None, names=None, layers=(), tol_mm=0.1, jump_mm=1.0):
    """NaN・段（隣の格子点との差 > jump_mm）・線の出どころ（ブロックと画層）が変わる所で
    区切った連続区間ごとに間引く。
    戻り値: [{"block": 名前, "layer": 画層の接尾辞, "pts": [[s, x], ...]}, ...]。"""
    runs = []
    valid = np.isfinite(x)
    if who is None:
        who = np.zeros(len(s), int)
    i, n = 0, len(s)
    while i < n:
        if not valid[i]:
            i += 1; continue
        j = i
        def cont(j):
            """j と j+1 がつながるか。差が jump_mm 以下、または急な直線の途中（前後の
            差と同じ傾き）ならつながる（アボート窓の 45° の斜面など）"""
            d = x[j + 1] - x[j]
            if abs(d) <= jump_mm:
                return True
            prev = j > i and abs((x[j] - x[j - 1]) - d) <= 0.5
            nxt = j + 2 < n and valid[j + 2] and who[j + 2] == who[i] \
                and abs((x[j + 2] - x[j + 1]) - d) <= 0.5
            return prev or nxt
        while j + 1 < n and valid[j + 1] and who[j + 1] == who[i] and cont(j):
            j += 1
        if j > i:
            k = _dp(s[i:j + 1], x[i:j + 1], tol_mm) + i
            w = int(who[i])
            runs.append({"block": str(names[w // 16]) if names is not None and w >= 0 else "",
                         "layer": layers[w % 16] if w >= 0 and w % 16 < len(layers) else "",
                         "pts": [[round(float(s[q]), 5), round(float(x[q]), 2)] for q in k]})
        i = j + 1
    return runs


def chamfers(segs, proj, names, suffixes, max_dist=300.0, min_dist=15.0,
             len_mm=(8.0, 100.0), ang_deg=(20.0, 75.0), layers=("ordered", "dim")):
    """SR マスクの頂点の下流側などにある、短い斜めの線（面取り）の一覧。
    wall_profile は 0.1 m より短い線を使わないので、ここで別に拾う。plan_profile が
    マスクの頂点から内壁へ戻る形に使う。戻り値: [{"block", "s0", "x0", "s1", "x1"}]
    （s [m]、x [mm]、s0 < s1）。"""
    if not len(segs):
        return []
    lay_ok = np.array([i < len(suffixes) and suffixes[i] in layers for i in range(16)])
    lay = segs[:, 5].astype(int)
    m = lay_ok[np.clip(lay, 0, 15)]
    sg = segs[m]
    if not len(sg):
        return []
    sa, xa, ra = proj.project(sg[:, 0], sg[:, 1])
    sb, xb, rb = proj.project(sg[:, 2], sg[:, 3])
    ds = np.abs(sb - sa) * 1000.0
    dx = np.abs(xb - xa)
    ang = np.degrees(np.arctan2(dx, ds))
    ok = (ra < max_dist) & (rb < max_dist) & (np.sign(xa) == np.sign(xb)) \
        & (np.minimum(np.abs(xa), np.abs(xb)) > min_dist) \
        & (ds >= len_mm[0]) & (ds <= len_mm[1]) & (ang >= ang_deg[0]) & (ang <= ang_deg[1])
    out = []
    for i in np.nonzero(ok)[0]:
        p0, p1 = (sa[i], xa[i]), (sb[i], xb[i])
        if p1[0] < p0[0]:
            p0, p1 = p1, p0
        out.append({"block": str(names[int(sg[i, 6])]), "s0": round(float(p0[0]), 5),
                    "x0": round(float(p0[1]), 2), "s1": round(float(p1[0]), 5),
                    "x1": round(float(p1[1]), 2)})
    out.sort(key=lambda q: q["s0"])
    return out


def layer_lines(segs, proj, names, suffixes, layer="dim", max_dist=300.0, min_dist=15.0,
                max_len_m=2.0):
    """画層 layer（既定 dim = SR マスクの画層）の線をすべて (s, x) にした一覧。
    「最初に当たる線」はほかの線（外側の構造の箱など）に隠れたマスクを拾えないので、
    plan_profile が記入（H##）のあるマスクの形をここから探す。
    戻り値: [{"block", "s0", "x0", "s1", "x1"}]（s [m]、x [mm]、s0 <= s1）。"""
    if not len(segs) or layer not in suffixes:
        return []
    li = list(suffixes).index(layer)
    sg = segs[segs[:, 5].astype(int) == li]
    if not len(sg):
        return []
    sa, xa, ra = proj.project(sg[:, 0], sg[:, 1])
    sb, xb, rb = proj.project(sg[:, 2], sg[:, 3])
    ok = (ra < max_dist) & (rb < max_dist) & (np.sign(xa) == np.sign(xb)) \
        & (np.minimum(np.abs(xa), np.abs(xb)) > min_dist) & (np.abs(sb - sa) < max_len_m) \
        & (np.abs(sb - sa) > 1e-4)
    out = []
    for i in np.nonzero(ok)[0]:
        p0, p1 = (sa[i], xa[i]), (sb[i], xb[i])
        if p1[0] < p0[0]:
            p0, p1 = p1, p0
        out.append({"block": str(names[int(sg[i, 6])]), "s0": round(float(p0[0]), 5),
                    "x0": round(float(p0[1]), 2), "s1": round(float(p1[0]), 5),
                    "x1": round(float(p1[1]), 2)})
    out.sort(key=lambda q: q["s0"])
    return out


def block_extents(segs, proj, max_dist):
    """ブロック参照ごとの、軌道近くの図形が占める s の範囲 {挿入番号: (s_lo, s_hi)}。
    ダクトの両端（フランジ面）の位置として使う。"""
    if not len(segs):
        return {}
    mx = (segs[:, 0] + segs[:, 2]) / 2; my = (segs[:, 1] + segs[:, 3]) / 2
    ss, _x, rr = proj.project(mx, my)
    ins = segs[:, 6].astype(int)
    ok = rr < max_dist
    ins, ss = ins[ok], ss[ok]
    o = np.argsort(ins, kind="stable"); ins, ss = ins[o], ss[o]
    u, st = np.unique(ins, return_index=True)
    en = np.r_[st[1:], len(ins)]
    out = {}
    for a, b, e in zip(u, st, en):
        lo, hi = float(ss[b:e].min()), float(ss[b:e].max())
        if hi - lo < 30.0:                       # リングの継ぎ目をまたぐものは除く
            out[int(a)] = (lo, hi)
    return out


def project_labels(labels, dims, names, proj, extents, max_dist):
    """「H##」の記入を (s, x) に投影する。x の符号でマスクの側の目安になる
    （文字の位置なので、軌道の近くに書かれたものは側が分からない）。
    記入を含むブロックの s 範囲（両端＝フランジ面）と、同じブロックの長さ寸法のうち
    s 方向のもの（両端の s と値）も付ける。"""
    out = []
    if not labels:
        return out
    px = np.array([l[0] for l in labels]); py = np.array([l[1] for l in labels])
    s, x, r = proj.project(px, py)
    dim_by_ins = {}
    if dims:
        dx = np.array([[d[0], d[1], d[2], d[3]] for d in dims])
        s2, x2, r2 = proj.project(dx[:, 0], dx[:, 1])
        s3, x3, r3 = proj.project(dx[:, 2], dx[:, 3])
        for d, a, b, ra, rb in zip(dims, s2, s3, r2, r3):
            # s 方向の寸法（両端の s の差が値と合う）だけ
            if ra > max_dist or rb > max_dist or abs(abs(b - a) * 1000 - d[4]) > 1.0:
                continue
            dim_by_ins.setdefault(int(d[6]), []).append(
                [round(float(min(a, b)), 4), round(float(max(a, b)), 4), round(float(d[4]), 2)])
    for (lx, ly, txt, lay, ins), si, xi, ri in zip(labels, s, x, r):
        if ri > max_dist:
            continue
        m = _RE_HLABEL.match(txt)
        q = {"s": round(float(si), 4), "x": round(float(xi), 1),
             "H": float(m.group(1)), "text": txt.replace("\n", " "),
             "block": str(names[ins]), "layer": lay, "ins": int(ins)}
        if int(ins) in extents:
            q["block_s"] = [round(extents[int(ins)][0], 4), round(extents[int(ins)][1], 4)]
            q["dims"] = [d for d in dim_by_ins.get(int(ins), [])
                         if abs(d[0] - si) < 0.6 or abs(d[1] - si) < 0.6]
        out.append(q)
    return sorted(out, key=lambda q: q["s"])


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _main(argv=None):
    p = argparse.ArgumentParser(description="AutoCAD 平面図 DXF → 水平方向の内壁プロファイル")
    p.add_argument("dxf", help="図面全体を書き出した DXF（AutoCAD 2018 DXF など）")
    p.add_argument("--ler", help="LER の dispog")
    p.add_argument("--her", help="HER の dispog")
    p.add_argument("--cache", default=None,
                   help="線分のキャッシュ .npz（あれば DXF を読まずに使う）")
    p.add_argument("--outdir", default=str(HERE / "config" / "wall_profiles"))
    p.add_argument("--layers", default=",".join(DEFAULT_LAYERS),
                   help="拾う画層の接尾辞（ler/her の後ろ）。既定 ordered,duct,dim")
    p.add_argument("--grid", type=float, default=0.002, help="s の格子 [m]（既定 2 mm）")
    p.add_argument("--max-dist", type=float, default=300.0)
    p.add_argument("--min-dist", type=float, default=15.0)
    p.add_argument("--max-angle", type=float, default=60.0)
    p.add_argument("--min-len", type=float, default=0.1,
                   help="s 方向の広がりがこれより短い図形を使わない [m]（既定 0.1）")
    p.add_argument("--short-ok", default="DSAabt*,DSFabt*",
                   help="--min-len より短くても使うブロック（, 区切り、* ? 可。既定はアボート窓）")
    p.add_argument("--tol", type=float, default=0.1, help="間引きの許容差 [mm]")
    p.add_argument("--save-grid", action="store_true",
                   help="格子のままの x±(s) も plan_<RING>_grid.npz に保存する（確認用）")
    a = p.parse_args(argv)

    rings = {r: f for r, f in (("LER", a.ler), ("HER", a.her)) if f}
    if not rings:
        p.error("--ler か --her の dispog を指定してください")
    suffixes = tuple(x.strip() for x in a.layers.split(",") if x.strip())

    cache = Path(a.cache) if a.cache else None
    if cache and cache.exists():
        z = np.load(cache)
        segs = {r: (z[f"{r}_segs"], list(z[f"{r}_names"]),
                    json.loads(str(z[f"{r}_labels"])) if f"{r}_labels" in z else [],
                    json.loads(str(z[f"{r}_dims"])) if f"{r}_dims" in z else [])
                for r in rings}
    else:
        segs = extract_segments(a.dxf, tuple(rings), suffixes)
        if cache:
            np.savez_compressed(cache, **{f"{r}_segs": v[0] for r, v in segs.items()},
                                **{f"{r}_names": np.array(v[1]) for r, v in segs.items()},
                                **{f"{r}_labels": np.array(json.dumps(v[2])) for r, v in segs.items()},
                                **{f"{r}_dims": np.array(json.dumps(v[3])) for r, v in segs.items()})

    outdir = Path(a.outdir); outdir.mkdir(parents=True, exist_ok=True)
    C = sk.SETTINGS["geometry"]["ring_circumference_m"]
    for ring, dispog in rings.items():
        S, X, Y = build_orbit(dispog)
        proj = OrbitProjector(S, X, Y)
        ext = block_extents(segs[ring][0], proj, a.max_dist)
        pats = [q.strip() for q in a.short_ok.split(",") if q.strip()]
        short_ok = np.array([any(fnmatch.fnmatch(str(nm), q) for q in pats)
                             for nm in segs[ring][1]], bool)
        s, xp, xm, wp, wm = wall_profile(segs[ring][0], proj, C, a.grid,
                                         max_dist=a.max_dist, min_dist=a.min_dist,
                                         max_angle_deg=a.max_angle, min_len_m=a.min_len,
                                         short_ok=short_ok,
                                         dim_idx=next((i for i, x in enumerate(suffixes)
                                                       if x == "dim"), -1))
        res = {
            "_source": f"{Path(a.dxf).name} の平面図から plan_to_wall.py で抽出",
            "ring": ring, "dispog": Path(dispog).name, "units": {"s": "m", "x": "mm"},
            "params": {"layers": list(suffixes), "grid_m": a.grid, "max_dist_mm": a.max_dist,
                       "min_dist_mm": a.min_dist, "max_angle_deg": a.max_angle,
                       "min_len_m": a.min_len, "short_ok": pats,
                       "tol_mm": a.tol},
            "labels": project_labels(segs[ring][2], segs[ring][3], segs[ring][1], proj,
                                     ext, a.max_dist * 3),
            "blocks": [{"name": str(segs[ring][1][i]), "s_lo": round(lo, 5), "s_hi": round(hi, 5)}
                       for i, (lo, hi) in sorted(ext.items(), key=lambda kv: kv[1][0])],
            "chamfers": chamfers(segs[ring][0], proj, segs[ring][1], suffixes, a.max_dist,
                                 a.min_dist),
            "dim_lines": layer_lines(segs[ring][0], proj, segs[ring][1], suffixes, "dim",
                                     a.max_dist, a.min_dist),
            "plus": simplify_runs(s, xp, wp, segs[ring][1], suffixes, a.tol),
            "minus": simplify_runs(s, xm, wm, segs[ring][1], suffixes, a.tol),
        }
        out = outdir / f"plan_{ring}.json"
        out.write_text(json.dumps(res, ensure_ascii=False, separators=(",", ":")),
                       encoding="utf-8")
        cov_p = np.isfinite(xp).mean() * 100; cov_m = np.isfinite(xm).mean() * 100
        npts = sum(len(r["pts"]) for r in res["plus"] + res["minus"])
        print(f"{ring}: +x 側 {cov_p:.0f}% / −x 側 {cov_m:.0f}% の s で線あり, "
              f"{npts} 点 → {out}")
        if a.save_grid:
            np.savez_compressed(outdir / f"plan_{ring}_grid.npz", s=s, plus=xp, minus=xm,
                                who_plus=wp, who_minus=wm, names=np.array(segs[ring][1]))


if __name__ == "__main__":
    _main()
