"""
plan_profile.py — AutoCAD 平面図の内壁プロファイル（plan_to_wall.py の出力）を
wall file の断面列に反映する（synrad3d_wall.build_sections から呼ぶ）

考え方
------
plan_<RING>.json は s ごとに「軌道から ±x 方向に最初に当たる線」の x を持つ。
これを各側（+x / −x）で今の wall の水平方向の端 w(s) と比べ、次のところだけ断面を作り直す。

* 狭める（SR マスク・絞り）: CAD の線が w より内側にある
      w − c ≥ min_clip_mm（既定 3 mm）になる区間があれば、その前後で
      w − c ≥ hysteresis_mm（既定 0.3 mm）の範囲まで広げて採用する。
      断面は今の断面を縦の線 x = c で切り取った形（マスクは上下全高にわたる前提）。
      図面に内壁が描かれておらず外側の線しか無いところでは c > w なので何もしない
      （＝「今の wall と CAD の狭い方」）。
* 広げる（テーパー）: Duct_Table のテーパーで、今の wall がダクト全長にわたって A → B を
      直線補間している区間に限り、CAD の線が w より外側でも、両端の断面の広い方
      を超えない範囲なら採用する（テーパーの始まり・終わりの位置を図面に合わせる）。
      断面はその側の半分を x 方向に伸ばした形。
* 両端とも段の区間は使わない（require_gradual、既定 true。広げる向きも同じ）: 実機の構造はインピーダンス・
      熱負荷の観点から s 方向に徐々に変える。区間の両端とも今の wall から gradual_mm
      （既定 1 mm）以上いきなり狭まっている線は、ダクトの上に描かれた部品などとみなす。
      SR マスクは上流側がなめらか（フランジ側だけが段）なので残る。不採用の区間も
      _plan.csv に kind = rejected_step で出す。
* 簡略に描かれたマスク: 両端とも段でも、近く（label_ds_m 以内、同じ側）に SR マスクの
      記入「H##」があり、頂点の位置が合う（label_tol_mm 以内）ものは SR マスクとみなす。
      頂点は、括弧の数字（軌道からマスク表面までの距離。例 H17(93) の 93）があればそれ、
      無ければ wall − H（H は内面からの高さ）。下流端を頂点とし、上流側に図面の線が階段状に
      続いていれば（段ごとに広がっていく間、最大 mask_chain_m）頂点を通る直線をそれに
      合わせて今の wall まで延ばす。階段が無ければ長方形の上流端から頂点まで直線で結ぶ。
      ビームの向きは beam_direction（LER は +1 = s の正の向き、HER は −1）。
* 描かれたマスク: dim 画層（マスクの画層）の線で、範囲内に同じ側の H## の記入があるものは、
      両端が段でもマスクの図としてそのまま使う（記入が並ぶ長いマスクなど）。
* 記入だけのマスク（labels_only_masks）: 図面に線が無く「H##」の記入だけがあるマスクは、
      記入を含むブロックの下流端（フランジ面）を基準に、末次さんの図の形を H に比例させて
      作る。フランジから g 手前に高さ 0.65H の面 → 45° で頂点 H → そこから上流へ、長さ L
      （続く寸法 t があれば L + t）の端の内壁まで 1 本の直線で下りる（上流側に段は付けない）。
      g・L は同じブロックの長さ寸法から探し（例 DQA1992uP: 55, 170、続く 20 は上流端の
      斜面）、無ければ 55 / 170 mm。側は記入の位置、決まらなければ
      label_default_side（既定 +x）。側面図・RF の記入と H0 は使わない。
* まとめる: 0.25 m（cluster_m）以下のすき間で分かれ、両側の値の差が 15 mm（cluster_mm）
      以下の区間は 1 つの構造として段の判定をする（テーパーで絞って平らな区間を経て
      テーパーで戻る構造など）。構造の途中の線は使わず、最初の区間（絞るテーパー）の
      最も狭い点と最後の区間（広げるテーパー）の最も狭い点を直線で結ぶ。
* テーパーの端: テーパー区間で、図面の線がその区間の端の幅（広げるなら広い側、狭める
      なら狭い側）に達した状態で始まる／終わるときは、区間の始まり／終わりまでその幅を
      保つ（今の wall の途中の幅へ戻って V 字やスパイクになるのを防ぐ）。
* 段の構造の例外（step_blocks）: アボート窓（LER DSAabt*、HER DSFabt*）のように実際に
      段になっている構造のブロックは、両端とも段でも使う。今の wall より広い線も
      （テーパー区間でなくても、step_max_mm まで）使う。
* つなぎ目: フランジ・ガスケットのところは線が無い（立った線は使わないため）ので、
      bridge_m（既定 0.1 m）以下の欠けで両側の値の差が bridge_mm（既定 2 mm）以下なら
      両側の値で埋める（テーパーとテーパーのつなぎ目で今の wall に戻るのを防ぐ）。
* 使わない: c < min_frac × w の線（中心線などの取りこぼし）、差し込み台帳の区間
      （IR・コリメータ・シケインなど。guard を含む）、exclude に当たる線、
      r0 ≠ 0 やサブチェンバ付きの断面のところ。

断面の置き方
------------
採用した区間 [a, b] ごとに、CAD の折れ線の節点（許容差 tol_mm で間引き）と区間内の
もとの断面の位置に、作り直した断面を置く。区間のすぐ外（a − δ, b + δ, δ = 1 mm）には
もとの断面（テーパー途中なら補間した形）を置き、そこから外は今の wall のまま。
フランジ側の端は段になる（マスクの垂直面）。

作った断面は多角形（直線の頂点のみ）。上下対称なら上半分だけを書き、Bmad に展開させる。
形状名は頂点から作るハッシュ（PL_xxxxxxxx）で、同じ形は 1 つにまとまる。
"""

from __future__ import annotations

import fnmatch
import hashlib
import re
import json
import math
from bisect import bisect_right
from pathlib import Path

import numpy as np

from plan_to_wall import _dp

DEFAULTS = {
    "min_clip_mm": 3.0,
    "hysteresis_mm": 0.3,
    "min_frac": 0.4,
    "taper_widen": True,
    "tol_mm": 0.1,
    "grid_m": 0.002,
    "edge_gap_m": 0.001,
    "min_run_m": 0.01,
    "require_gradual": True,
    "gradual_mm": 1.0,
    "cluster_m": 0.25,
    "cluster_mm": 15.0,
    "label_ds_m": 0.5,
    "label_side_mm": 20.0,
    "label_tol_mm": 2.0,
    "label_same_block": True,
    "mask_max_slope": 15.0 / 170.0,
    "mask_len_from_rect": True,
    "hidden_min_span_m": 0.05,
    "mask_chain_m": 5.0,
    "labels_only_masks": True,
    "step_blocks": [],
    "step_max_mm": 150.0,
    "label_default_side": "+",
    "mask_gap_mm": 55.0,
    "mask_len_mm": 170.0,
    "dim_tol_mm": 3.0,
    "dim_gap_mm": [10.0, 150.0],
    "dim_len_mm": [60.0, 350.0],
    "dim_tail_mm": 60.0,
    "bridge_m": 0.1,
    "bridge_mm": 2.0,
}


# --------------------------------------------------------------------------
# 多角形の道具
# --------------------------------------------------------------------------

def _ray_r(poly, ang):
    """原点からの各方向 ang [rad] について、多角形 poly (N,2) の境界までの距離。"""
    poly = np.asarray(poly, float)
    d = np.hypot(*(np.roll(poly, -1, axis=0) - poly).T)
    poly = poly[d > 1e-10] if (d > 1e-10).sum() >= 3 else poly
    p1 = poly; p2 = np.roll(poly, -1, axis=0)
    e = p2 - p1
    c, s = np.cos(ang)[:, None], np.sin(ang)[:, None]
    den = c * e[None, :, 1] - s * e[None, :, 0]
    with np.errstate(divide="ignore", invalid="ignore"):
        t = (p1[None, :, 0] * e[None, :, 1] - p1[None, :, 1] * e[None, :, 0]) / den
        u = (p1[None, :, 0] * s - p1[None, :, 1] * c) / den
    ok = (np.abs(den) > 1e-24) & (u >= -1e-9) & (u <= 1 + 1e-9) & (t > 0)
    t = np.where(ok, t, np.inf)
    return t.min(axis=1)


def _angles(poly):
    return np.mod(np.arctan2(poly[:, 1], poly[:, 0]), 2 * math.pi)


_UNIFORM = np.linspace(0, 2 * math.pi, 720, endpoint=False)


def _interp_poly(pa, pb, t):
    """2 つの星形多角形の r(θ) を線形補間した多角形（Synrad3D の補間と同じ）。"""
    ang = np.unique(np.r_[_UNIFORM, _angles(pa), _angles(pb)])
    r = (1 - t) * _ray_r(pa, ang) + t * _ray_r(pb, ang)
    return np.c_[r * np.cos(ang), r * np.sin(ang)]


def _adjust(poly, xp, xm):
    """+x 側を xp、−x 側を xm（負）に合わせる。内側なら切り取り、外側なら伸ばす [m]。"""
    from shapely.geometry import Polygon, box
    P = np.array(poly, float)
    if xp is not None and xp > P[:, 0].max():
        k = xp / P[:, 0].max()
        P[:, 0] = np.where(P[:, 0] > 0, P[:, 0] * k, P[:, 0])
    if xm is not None and xm < P[:, 0].min():
        k = xm / P[:, 0].min()
        P[:, 0] = np.where(P[:, 0] < 0, P[:, 0] * k, P[:, 0])
    hi = xp if (xp is not None and xp < P[:, 0].max()) else None
    lo = xm if (xm is not None and xm > P[:, 0].min()) else None
    if hi is None and lo is None:
        return P
    g = Polygon(P).buffer(0)
    g = g.intersection(box(lo if lo is not None else -10, -10, hi if hi is not None else 10, 10))
    if g.geom_type != "Polygon":
        g = max(g.geoms, key=lambda q: q.area)
    return np.array(g.exterior.coords)[:-1]


def _dp_closed(P, tol):
    """閉じた多角形の Douglas–Peucker（θ=0 の点から始まる前提で開いた折れ線として扱う）。"""
    Q = np.vstack([P, P[:1]])
    keep = np.zeros(len(Q), bool); keep[0] = keep[-1] = True
    stack = [(0, len(Q) - 1)]
    while stack:
        i, j = stack.pop()
        if j <= i + 1:
            continue
        a, b = Q[i], Q[j]
        d = b - a
        L = math.hypot(*d)
        seg = Q[i + 1:j] - a
        if L < 1e-15:
            e = np.hypot(seg[:, 0], seg[:, 1])
        else:
            e = np.abs(seg[:, 0] * d[1] - seg[:, 1] * d[0]) / L
        k = int(np.argmax(e))
        if e[k] > tol:
            keep[i + 1 + k] = True
            stack += [(i, i + 1 + k), (i + 1 + k, j)]
    return Q[:-1][keep[:-1]]


def poly_to_shape(P, tol_m=3e-5, max_vertices=99):
    """星形の多角形 → shape_def の頂点リスト（上下対称なら上半分）と対称かどうか。
    円弧は多角形で近似されているので、頂点は許容差 tol_m（既定 0.03 mm）で間引く。
    99 個（Synrad3D の上限）に収まらなければ許容差を倍々にする（POLY_TOL_MAX に記録）。"""
    global POLY_TOL_MAX
    P = np.asarray(P, float)
    # θ = 0 と θ = π の境界点を必ず入れ、θ の昇順に並べ直す
    r0, rpi = _ray_r(P, np.array([0.0, math.pi]))
    ang = _angles(P)
    pts = sorted([(a, x, y) for a, (x, y) in zip(ang, P)
                  if a > 1e-12 and abs(a - math.pi) > 1e-12], key=lambda q: q[0])
    upper = [(x, y) for a, x, y in pts if a < math.pi]
    lower = [(x, y) for a, x, y in pts if a > math.pi]
    full = np.array([(r0, 0.0)] + upper + [(-rpi, 0.0)] + lower)
    # 上下対称の判定（r(θ) と r(−θ) を比べる）
    th = np.linspace(0.01, math.pi - 0.01, 181)
    sym = np.max(np.abs(_ray_r(full, th) - _ray_r(full, -th))) < 1e-7
    tol = tol_m
    for _ in range(12):
        Q = _dp_closed(full, tol)
        if sym:
            ia = [i for i, (x, y) in enumerate(Q) if y >= -1e-12]
            Q = Q[ia]
            # 0..π の範囲（θ=0 の点から θ=π の点まで）
            ipi = int(np.argmin(np.abs(np.arctan2(Q[:, 1], Q[:, 0]) - math.pi)))
            Q = Q[: ipi + 1]
            Q[0, 1] = 0.0
            # θ = π の点（−x 側の軸上の点）は間引きで落ちることがある（縦にまっすぐ切った
            # 縁の途中の点だから）。そのとき最後の点の y を 0 にすると、縁の角が軸上へ
            # 動いて縁が V 字になる。角は残し、軸上の点を足す
            if abs(Q[-1, 1]) > 1e-9:
                Q = np.vstack([Q, [-rpi, 0.0]])
            else:
                Q[-1, 1] = 0.0
        if len(Q) <= max_vertices:
            break
        tol *= 2
    POLY_TOL_MAX = max(POLY_TOL_MAX, tol)
    return [[round(float(x), 7), round(float(y), 7)] for x, y in Q], sym


POLY_TOL_MAX = 0.0


def _shape_name(v):
    h = hashlib.md5(json.dumps(v).encode()).hexdigest()[:8]
    return f"PL_{h}"


# --------------------------------------------------------------------------
# 本体
# --------------------------------------------------------------------------

def _grid_profile(runs, s, exclude):
    """JSON の区間列 → 格子上の |x| [mm]（無ければ NaN）と、出どころ（block, layer）。"""
    val = np.full(len(s), np.nan)
    src = np.full(len(s), -1)
    names = []
    h = s[1] - s[0]
    for r in runs:
        pts = np.array(r["pts"], float)
        ax = np.abs(pts[:, 1])
        if any(fnmatch.fnmatch(r.get("block", ""), ex.get("block", "*"))
               and fnmatch.fnmatch(r.get("layer", ""), ex.get("layer", "*"))
               and (("x_mm" not in ex) or (ax.min() >= ex["x_mm"][0] and ax.max() <= ex["x_mm"][1]))
               for ex in exclude):
            continue
        i0 = int(math.ceil(pts[0, 0] / h - 1e-9)); i1 = int(math.floor(pts[-1, 0] / h + 1e-9))
        if i1 < i0:
            continue
        ss = s[i0:i1 + 1]
        val[i0:i1 + 1] = np.interp(ss, pts[:, 0], ax)
        names.append((r.get("block", ""), r.get("layer", "")))
        src[i0:i1 + 1] = len(names) - 1
    return val, src, names


def _bridge(c, h, max_len_m, max_diff_mm):
    """短い欠け（フランジ・ガスケットのつなぎ目で線が無いところ）を両側の値で埋める。
    長さ max_len_m 以下で、両側の値の差が max_diff_mm 以下のときだけ。"""
    c = c.copy()
    nan = ~np.isfinite(c)
    for i0, i1 in _runs(nan):
        if i0 == 0 or i1 == len(c) - 1 or (i1 - i0 + 1) * h > max_len_m:
            continue
        a, b = c[i0 - 1], c[i1 + 1]
        if abs(a - b) <= max_diff_mm:
            c[i0:i1 + 1] = np.linspace(a, b, i1 - i0 + 3)[1:-1]
    return c


_RE_DIST = re.compile(r"\(d?(\d+(?:\.\d+)?)\)", re.I)


def _label_dist(lb, wall=None):
    """記入の括弧の数字（軌道からマスク表面までの距離 [mm]、末次さんによる）。
    HER の (d47) などの d 付きも同じ意味（HER アーク部の標準断面 104x50 での、軌道から
    マスク表面までの距離。H と足すと半幅 52 mm）。(2Gr) などは冷却水路の系統数で形に
    関係しない。H より小さいもの（H35(3) の 3。(3Gr) の書き損ないと思われる）は使わない。"""
    for m in _RE_DIST.finditer(lb.get("text", "")):
        v = float(m.group(1))
        if v > lb["H"]:
            return v
    # H が今の内壁の幅以上（H65(45) など。H は広い側の断面から測った高さ）のときは、
    # H より小さい括弧の数字も頂点の距離として使う
    if wall is not None and np.isfinite(wall) and lb["H"] >= wall - 1.0:
        for m in _RE_DIST.finditer(lb.get("text", "")):
            v = float(m.group(1))
            if 0 < v < wall:
                return v
    return None


def _mask_dims(lb, flange, beam_dir, P):
    """記入を含むブロックの長さ寸法から、フランジ→マスク下流端の距離 g、マスクの長さ L、
    上流端の斜面 t [mm] を探す（例 DQA1992uP: 55, 170, 20）。無ければ既定値。"""
    if lb.get("gLt"):                       # 差し込み台帳で指定（extra_labels）
        g, L, t = (list(lb["gLt"]) + [0.0])[:3]
        return float(g), float(L), float(t), f"指定 {g:g}/{L:g}/{t:g}"
    dims = lb.get("dims") or []
    tol = P["dim_tol_mm"] / 1e3

    def near(x, y):
        return abs(x - y) <= tol

    def upstream_from(p):
        """位置 p から上流へ延びる寸法 [(値, 上流端)]。"""
        out = []
        for a, b, v in dims:
            if beam_dir > 0 and near(b, p):
                out.append((v, a))
            elif beam_dir < 0 and near(a, p):
                out.append((v, b))
        return out

    g = [(v, e) for v, e in upstream_from(flange) if P["dim_gap_mm"][0] <= v <= P["dim_gap_mm"][1]]
    for gv, ge in sorted(g):
        L = [(v, e) for v, e in upstream_from(ge) if P["dim_len_mm"][0] <= v <= P["dim_len_mm"][1]]
        if not L:
            continue
        Lv, Le = min(L)
        t = [v for v, e in upstream_from(Le) if v <= P["dim_tail_mm"]]
        return gv, Lv, (min(t) if t else 0.0), f"{gv:g}/{Lv:g}" + (f"/{min(t):g}" if t else "")
    return P["mask_gap_mm"], P["mask_len_mm"], 0.0, "既定"


def _mask_template(z, H, g, L, t):
    """記入だけのマスクの高さ [mm]（z: フランジから上流への距離 [mm]）。
    末次さんの図の形を H に比例させたもの: フランジから g 手前に高さ 0.65H の面 → 45° で
    頂点 H → そこから上流へ、内壁（g + L、寸法 t があれば g + L + t）まで直線で下りる。
    上流側は内壁から頂点まで 1 本の斜面で、段は付けない。"""
    hb = 0.65 * H
    zc = g + 0.35 * H                      # 45° の面取りの終わり（頂点）
    ze = g + L + max(t, 0.0)               # 斜面の上流端（内壁）
    out = np.zeros_like(z, dtype=float)
    m = (z >= g) & (z < zc)
    out[m] = hb + (z[m] - g)               # 45°
    m = (z >= zc) & (z <= ze)
    out[m] = H * (ze - z[m]) / max(ze - zc, 1e-9)
    return out


def _runs(mask):
    idx = np.nonzero(mask)[0]
    if not len(idx):
        return []
    cut = np.nonzero(np.diff(idx) > 1)[0]
    starts = np.r_[idx[0], idx[cut + 1]]
    ends = np.r_[idx[cut], idx[-1]]
    return list(zip(starts, ends))


def apply_plan_profile(sections, cfg, ring, shape_of, shape_polygon, validate,
                       spans, config_dirs, circumference):
    """
    sections: [(s, shape_id, label)]（s 昇順）
    cfg: 差し込み台帳の "plan_profile"
    shape_of(sid) -> shape dict（無ければ None）
    shape_polygon(shape) -> [(x, y)]（絶対座標 [m]）
    validate(shape) -> [エラー]
    spans: [(s0, s1, 名前)] CAD を使わない区間（差し込み台帳の範囲）
    戻り値: (新しい sections, 追加した shape 辞書 {sid: shape}, notes, report 行)
    """
    P = dict(DEFAULTS); P.update({k: v for k, v in cfg.items() if not k.startswith("_")})
    path = None
    for d in config_dirs:
        if (Path(d) / cfg["file"]).exists():
            path = Path(d) / cfg["file"]; break
    if path is None:
        return sections, {}, [f"plan_profile: {cfg['file']} が見つかりません"], []
    data = json.loads(path.read_text(encoding="utf-8"))
    exclude = [e for e in (P.get("exclude") or []) if isinstance(e, dict)]

    h = float(P["grid_m"])
    s = np.arange(int(math.ceil(circumference / h)) + 1) * h

    # 断面ごとの多角形と左右の端 [m]
    poly_cache, unsupported = {}, set()

    def poly(sid):
        if sid in poly_cache:
            return poly_cache[sid]
        sh = shape_of(sid)
        p = None
        if sh is not None and not sh.get("absolute_vertices") and not sh.get("subchamber") \
                and not sh.get("overlays") and not any(sh.get("r0", [0, 0])):
            try:
                p = np.array(shape_polygon(sh), float)
            except Exception:
                p = None
        if p is None:
            unsupported.add(sid)
        poly_cache[sid] = p
        return p

    S = np.array([r[0] for r in sections]); sids = [r[1] for r in sections]
    ext_p = np.array([poly(i)[:, 0].max() * 1e3 if poly(i) is not None else np.nan for i in sids])
    ext_m = np.array([-poly(i)[:, 0].min() * 1e3 if poly(i) is not None else np.nan for i in sids])

    # 格子上の今の wall の端（区間内は直線補間）、テーパー区間、その両端の広い方
    j = np.clip(np.searchsorted(S, s, side="right") - 1, 0, len(S) - 2)
    t = np.clip((s - S[j]) / np.where(S[j + 1] > S[j], S[j + 1] - S[j], 1.0), 0, 1)
    same = np.array([a == b for a, b in zip(sids[:-1], sids[1:])])
    taper = ~same[j] & ((S[j + 1] - S[j]) > 0.05)
    bad = np.array([(a in unsupported) or (b in unsupported) for a, b in zip(sids[:-1], sids[1:])])
    blocked = bad[j] | (s < S[0]) | (s > S[-1])
    for a0, a1, _n in spans:
        blocked |= (s >= a0) & (s <= a1)

    notes, report = [], []
    target = {}
    labels = list(data.get("labels", []))
    # 図面に記入の無い（または図面から取らないブロックの）マスクを差し込み台帳で足す
    for xl in P.get("extra_labels") or []:
        if isinstance(xl, dict) and "H" in xl and "block_s" in xl:
            labels.append(dict(xl, manual=True, text=xl.get("text", f"H{xl['H']:g}"),
                               x=float(xl.get("x", -40.0 if xl.get("side") == "-" else 40.0)),
                               s=float(xl.get("s", 0.5 * sum(xl["block_s"]))),
                               block=xl.get("block", "manual")))
    blocks_all = data.get("blocks", [])
    chamfers_all = data.get("chamfers", [])
    dim_all = data.get("dim_lines", [])

    def block_span(name, s0):
        """ブロック name のうち s0 を含む（近い）ものの (s_lo, s_hi)。無ければ None。"""
        best = None
        for b in blocks_all:
            if b["name"] != name:
                continue
            d = max(b["s_lo"] - s0, s0 - b["s_hi"], 0.0)
            if d < 0.05 and (best is None or d < best[0]):
                best = (d, b["s_lo"], b["s_hi"])
        return best[1:] if best else None

    beam_dir = int(P.get("beam_direction", 1 if ring.upper() == "LER" else -1))
    for side, key, ext in (("+", "plus", ext_p), ("-", "minus", ext_m)):
        w = (1 - t) * ext[j] + t * ext[j + 1]
        W = np.maximum(ext[j], ext[j + 1])
        Wmin = np.minimum(ext[j], ext[j + 1])
        c, src, names = _grid_profile(data.get(key, []), s, exclude)
        c = _bridge(c, h, P["bridge_m"], P["bridge_mm"])
        c_raw = c.copy()        # 図面の「最初に当たる線」（このあと書き換える前のもの）
        # step_blocks（アボート部のチェンバ）の線は、今の wall より広くても、
        # min_frac より狭くても使う（アボート窓は今の wall の 4 割より細く、反対側は
        # Duct_Table の断面より広がっている。広げるのは step_max_mm まで）
        stepblk = np.zeros(len(s), bool)
        if P["step_blocks"]:
            hit = np.array([any(fnmatch.fnmatch(b, pat) for pat in P["step_blocks"])
                            for b, _l in names] + [False])
            stepblk = hit[np.where(src >= 0, src, len(names))]
        ok = np.isfinite(c) & np.isfinite(w) & ~blocked & ((c >= P["min_frac"] * w) | stepblk)
        nar = ok & (w - c >= P["hysteresis_mm"])
        wid = ok & (c - w >= P["hysteresis_mm"]) & bool(P["taper_widen"]) & (
            (taper & (c <= W + 0.5)) | (stepblk & (c <= P["step_max_mm"])))
        strong_n = ok & (w - c >= P["min_clip_mm"])
        strong_w = wid & (c - w >= P["min_clip_mm"])
        act = np.zeros(len(s), bool)
        dev = np.abs(w - c)
        def rep(kind, i0, i1, k):
            blk, lay = names[src[k]] if src[k] >= 0 else ("", "")
            report.append({"ring": ring, "side": side, "kind": kind,
                           "s_start": round(float(s[i0]), 4), "s_end": round(float(s[i1]), 4),
                           "length_m": round(float((i1 - i0) * h), 3),
                           "x_cad_mm": round(float(c[k]), 2), "x_wall_mm": round(float(w[k]), 2),
                           "delta_mm": round(float(c[k] - w[k]), 2),
                           "block": blk, "layer": lay})
            return blk

        used_mask = np.zeros(len(s), bool)

        def fill_accept(i0, i1, weak):
            gfill = ~np.isfinite(c[i0:i1 + 1]) | ~weak[i0:i1 + 1]
            if gfill.any():                            # つないだすき間を直線で埋める
                idx = np.arange(i0, i1 + 1)
                good = ~gfill
                c[i0:i1 + 1] = np.interp(idx, idx[good], c[i0:i1 + 1][good])
            act[i0:i1 + 1] = True

        def label_for(i0, i1):
            """区間の近くにある、頂点の位置が合う「H##」の記入と、その頂点の |x| [mm]
            （無ければ None）。頂点は (NN) があれば軌道からの距離 NN、無ければ wall − H。"""
            cmin = float(np.nanmin(c[i0:i1 + 1]))
            k = i0 + int(np.nanargmin(c[i0:i1 + 1]))
            blk_run = names[src[k]][0] if src[k] >= 0 else ""
            for lb in labels:
                # 記入は同じダクトブロックのものだけ（隣のブロックのマスクの記入と取り違えない）
                if P["label_same_block"] and blk_run and lb.get("block") and lb["block"] != blk_run:
                    continue
                if lb["s"] < s[i0] - P["label_ds_m"] or lb["s"] > s[i1] + P["label_ds_m"]:
                    continue
                if abs(lb["x"]) >= P["label_side_mm"] and (lb["x"] > 0) != (side == "+"):
                    continue
                d = _label_dist(lb, float(w[k]))
                tip = d if d is not None else float(w[k]) - lb["H"]
                if abs(tip - cmin) <= P["label_tol_mm"]:
                    return lb, tip
            return None

        def mask_ramp(i0, i1, tip):
            """簡略に描かれたマスク [i0, i1] を、下流端の頂点 tip から上流へ延びる斜面にする。
            上流側に図面の線が階段状に続いていれば（段ごとに広がっていく間）、頂点を通る
            直線をその線に合わせ、今の wall に届くまで延ばす。階段が無ければ長方形の上流端
            から頂点まで直線で結ぶ。"""
            step = -beam_dir                       # 上流へ進む向き（格子の添字）
            # 頂点 = 下流端から上流へ見て、最初に頂点の値（±1 mm）になる点
            idn = i1 if beam_dir > 0 else i0
            while (i0 <= idn <= i1) and not (np.isfinite(c[idn]) and c[idn] <= tip + 1.0):
                idn += step
            if not (i0 <= idn <= i1):
                idn = i1 if beam_dir > 0 else i0
            maxn = int(P["mask_chain_m"] / h)
            gapn = int(P["cluster_m"] / h)
            # マスクのあるダクトブロック: 斜面はその上流端（フランジ）より先へ延ばさない
            blk_m = names[src[idn]][0] if src[idn] >= 0 else ""
            span_m = block_span(blk_m, float(s[idn])) if blk_m else None
            s_up = None if span_m is None else (span_m[0] if beam_dir > 0 else span_m[1])
            in_blk = (lambda q: True) if s_up is None else \
                (lambda q: (s[q] - s_up) * beam_dir >= -1e-9)
            d_list, c_list = [], []
            prev_mean, cur, last, j = None, [], idn, idn
            while 0 <= j < len(s) and abs(j - idn) <= maxn and not blocked[j] and in_blk(j):
                ok_pt = np.isfinite(c[j]) and c[j] < w[j] - P["hysteresis_mm"] \
                    and c[j] >= tip - 1.0
                if ok_pt:
                    if cur and abs(j - last) > 1:          # すき間の後の新しい段
                        m = float(np.mean([q for q in cur]))
                        if prev_mean is not None and m <= prev_mean + 0.5:
                            cur = []; break
                        prev_mean = m
                        d_list += cur_d; c_list += cur
                        cur = []
                    if not cur:
                        cur_d = []
                    cur.append(float(c[j])); cur_d.append(abs(j - idn) * h)
                    last = j
                elif abs(j - last) > gapn:
                    break
                j += step
            if cur:
                m = float(np.mean(cur))
                if prev_mean is None or m > prev_mean + 0.5:
                    d_list += cur_d; c_list += cur
            d_arr = np.array(d_list); c_arr = np.array(c_list) - tip
            kslope = float(np.sum(d_arr * c_arr) / np.sum(d_arr ** 2)) if len(d_arr) > 5 else 0.0
            extent = float(d_arr.max()) if len(d_arr) else 0.0
            wd = float(w[idn])
            L = (wd - tip) / kslope if kslope > 1e-6 else np.inf
            if not np.isfinite(L) or extent < 0.5 or L > 2 * extent:
                L = abs((i0 if beam_dir > 0 else i1) - idn) * h   # 階段が無い: 長方形の長さ
            if s_up is not None:
                # 斜面がブロックの上流端を越えるなら、上流端（フランジの境目）から頂点まで
                # 直線で結ぶ。上流端より上流（ベローズ・隣のダクト）は今の wall のまま
                L = min(L, abs(float(s[idn]) - s_up))
            # 頂点の値は区間の下流端まで保つ（頂点の位置は長方形の下流端）
            iend = i1 if beam_dir > 0 else i0
            if iend != idn:
                lo_, hi_ = min(iend, idn), max(iend, idn)
                c[lo_:hi_ + 1] = tip
                act[lo_:hi_ + 1] = True
            n = int(round(L / h))
            idx = idn + step * np.arange(n + 1)
            idx = idx[(idx >= 0) & (idx < len(s))]
            vals = tip + (wd - tip) * np.abs(idx - idn) * h / max(L, h)
            vals = np.minimum(vals, w[idx])
            c[idx] = vals
            act[idx] = True
            lo_i, hi_i = int(min(idx.min(), iend)), int(max(idx.max(), iend))
            # 頂点の下流側: 図面に頂点から内壁へ戻る斜めの線（面取り）があれば、それに沿って
            # 戻す（無ければ今までどおり段）
            sgn = 1.0 if side == "+" else -1.0
            best = None
            for q in chamfers_all:
                if blk_m and q["block"] != blk_m:
                    continue
                for (sa_, xa_), (sb_, xb_) in (((q["s0"], q["x0"]), (q["s1"], q["x1"])),
                                               ((q["s1"], q["x1"]), (q["s0"], q["x0"]))):
                    if xa_ * sgn <= 0 or xb_ * sgn <= 0:
                        continue
                    if not (min(s[i0], s[iend]) - 0.015 <= sa_ <= max(s[i1], s[iend]) + 0.015) \
                            or abs(abs(xa_) - tip) > 3.0:
                        continue
                    if (sb_ - sa_) * beam_dir <= 0 or abs(xb_) <= tip + 1.0:
                        continue
                    dd = abs(sa_ - s[iend])
                    if best is None or dd < best[0]:
                        best = (dd, sa_, abs(xa_), sb_, abs(xb_))
            if best is not None:
                _d, sa_, xa_, sb_, xb_ = best
                k_a = int(round((sa_ - s[0]) / h)); k_b = int(round((sb_ - s[0]) / h))
                dstep = 1 if k_b > k_a else -1
                # 頂点は面取りの始まりまで。そこから面取りに沿って内壁へ戻す（頂点を
                # 長方形の下流端まで延ばした分は、面取りの区間で上書きする）
                q0 = min(iend, k_a) if dstep > 0 else max(iend, k_a)
                for q in range(q0, k_b + dstep, dstep):
                    if not (0 <= q < len(s)) or blocked[q]:
                        break
                    if (q - k_a) * dstep <= 0:
                        val = tip
                    else:
                        val = xa_ + (xb_ - xa_) * (s[q] - sa_) / (sb_ - sa_)
                    c[q] = min(val, w[q])
                    act[q] = True
                    lo_i, hi_i = min(lo_i, q), max(hi_i, q)
                # 面取りより下流に残った、延ばした頂点の値はもとの wall に戻す
                q = k_b + dstep
                while 0 <= q < len(s) and act[q] and abs(c[q] - tip) < 0.01 and (q - iend) * dstep <= 0:
                    act[q] = False; c[q] = w[q]
                    q += dstep
            return lo_i, hi_i

        for kind, weak, strong in (("narrow", nar, strong_n), ("widen", wid, strong_w)):
            cand = [(i0, i1) for i0, i1 in _runs(weak)
                    if strong[i0:i1 + 1].any() and (i1 - i0) * h >= P["min_run_m"]]
            if kind == "widen":
                gap_m, gap_mm = P["bridge_m"], P["bridge_mm"]
            else:
                # SR マスクの記入（H##）と深さが合う区間は、両端とも段でも SR マスクとみなす
                # （図面で長方形に簡略に描かれている）。上流端から下流端の頂点まで直線で
                # 狭まり、下流端で段になる形に置き換える。まとめる処理には入れない
                rest = []
                for i0, i1 in cand:
                    both_step = dev[i0] > P["gradual_mm"] and dev[i1] > P["gradual_mm"]
                    found = label_for(i0, i1) if both_step else None
                    if found is None:
                        # dim 画層（マスクの画層）に描かれ、範囲内に同じ側の H## の記入が
                        # あるものは、両端が段でもマスクの図としてそのまま使う
                        # （ウィグラー部の、記入が並ぶ長いマスクなど）
                        kk = i0 + int(np.argmax(np.nan_to_num(dev[i0:i1 + 1])))
                        lay_ = names[src[kk]][1] if src[kk] >= 0 else ""
                        lbs_ = [lb for lb in labels
                                if s[i0] - 0.05 <= lb["s"] <= s[i1] + 0.05 and lb.get("H", 0) > 0
                                and (abs(lb["x"]) < P["label_side_mm"]
                                     or (lb["x"] > 0) == (side == "+"))]
                        if both_step and lay_ == "dim" and lbs_:
                            fill_accept(i0, i1, weak)
                            # 線の形はそのまま、頂点の深さを記入の値に合わせる
                            dd_ = w[i0:i1 + 1] - c[i0:i1 + 1]
                            dep_ = float(np.nanmax(dd_))
                            lb0 = lbs_[0]
                            d0 = _label_dist(lb0, float(w[i0 + int(np.nanargmax(dd_))]))
                            He0 = (float(w[i0 + int(np.nanargmax(dd_))]) - d0) if d0 is not None \
                                else float(lb0["H"])
                            if dep_ > 0 and He0 > 0 and abs(dep_ - He0) > 0.5:
                                c[i0:i1 + 1] = w[i0:i1 + 1] - np.clip(dd_, 0, None) * He0 / dep_
                            used_mask[i0:i1 + 1] = True
                            rep("mask_drawn", i0, i1, kk)
                            continue
                        rest.append((i0, i1)); continue
                    lb, tip = found
                    a_, b_ = mask_ramp(i0, i1, tip)
                    used_mask[a_:b_ + 1] = True
                    rep("mask_from_label", a_, b_, i1 if beam_dir > 0 else i0)
                # マスクの斜面に取り込んだ階段（図面の線）は、ほかの構造として扱わない
                cand = [(i0, i1) for i0, i1 in rest if not used_mask[i0:i1 + 1].any()]
                gap_m, gap_mm = P["cluster_m"], P["cluster_mm"]
            # 短いすき間（フランジ・ガスケットのつなぎ目）で分かれた区間は、すき間が
            # gap_m 以下で両側の値の差が gap_mm 以下なら 1 つの構造として扱う（テーパーで
            # 絞り、平らな区間を経てテーパーで戻る構造など）。段かどうかの判定はまとめた
            # 構造の両端で行い、すき間は直線で埋める
            groups = []
            for i0, i1 in cand:
                if groups:
                    g1 = groups[-1][-1][1]
                    if (i0 - g1 - 1) * h <= gap_m and abs(c[i0] - c[g1]) <= gap_mm \
                            and not blocked[g1:i0].any():
                        groups[-1].append((i0, i1))
                        continue
                groups.append([(i0, i1)])
            for members in groups:
                i0, i1 = members[0][0], members[-1][1]
                # 構造の途中の線（テーパーで絞った後の平らな線など）は使わず、最初の区間
                # （絞るテーパー）の最も狭い点と最後の区間（広げるテーパー）の最も狭い点を
                # 直線で結ぶ
                if kind == "narrow" and len(members) >= 2:
                    # 最初の区間の最も狭い点から、最後の区間の最も狭い点までを直線で結ぶ
                    (a0, b0), (a1, b1) = members[0], members[-1]
                    c0 = c[a0:b0 + 1]; c1 = c[a1:b1 + 1]
                    # 最初の区間はその最小値に達する最後の点、最後の区間は最初の点
                    m0 = a0 + int(np.nonzero(c0 <= np.nanmin(c0) + 0.5)[0][-1])
                    m1 = a1 + int(np.nonzero(c1 <= np.nanmin(c1) + 0.5)[0][0])
                    wk = weak.copy()
                    if m1 > m0 + 1:
                        wk[m0 + 1:m1] = False
                else:
                    wk = weak
                k = i0 + int(np.argmax(np.nan_to_num(dev[i0:i1 + 1])))
                # 実機の構造は s 方向に徐々に変わる。両端とも今の wall からいきなり狭まって
                # いる構造（両端とも段）は、ダクトの外側の構造などの線とみなして使わない。
                # SR マスクは上流側がなめらか（頂点の下流側だけ急峻）なので残る
                # 広げる向き（テーパー区間）も同じ。両端とも段の広がりは、図面と今の wall で
                # テーパーの位置がずれているだけのことが多い（細いスパイクになる）
                # step_blocks（アボート窓など、実際に段になっている構造）は例外
                blk_k = names[src[k]][0] if src[k] >= 0 else ""
                if P["require_gradual"] \
                        and dev[i0] > P["gradual_mm"] and dev[i1] > P["gradual_mm"] \
                        and not any(fnmatch.fnmatch(blk_k, pat) for pat in P["step_blocks"]):
                    rep("rejected_step" if kind == "narrow" else "rejected_step_widen",
                        i0, i1, k)
                    continue
                fill_accept(i0, i1, wk)
                rep(kind, i0, i1, k)
                # テーパー区間で、図面の線がその区間の端の幅（広げるなら広い側、狭めるなら
                # 狭い側）に達した状態で始まる／終わるときは、区間の始まり／終わりまでその
                # 幅を保つ。図面と今の wall でテーパーの位置がずれているところで、途中の幅へ
                # 戻って V 字や細いスパイクになるのを防ぐ
                Wend = W if kind == "widen" else Wmin
                # 区間の端がテーパーの行き先（広い側 / 狭い側の断面）に着いた（2 mm 以内）ときだけ
                reached = (lambda q: abs(c[q] - W[q]) <= 2.0) if kind == "widen" else \
                    (lambda q: abs(c[q] - Wmin[q]) <= 2.0)
                for edge, step in ((i1, 1), (i0, -1)):
                    if not (taper[edge] and reached(edge)):
                        continue
                    e = edge + step
                    jj = j[edge]
                    # 図面の線が無い所、同じ幅の線がある所、広げるときはそれより外の線
                    # （内壁が描かれず外壁だけの所）がある所だけ延ばす
                    while 0 <= e < len(s) and j[e] == jj and not blocked[e] and not act[e] \
                            and (not np.isfinite(c[e]) or abs(c[e] - Wend[e]) <= 2.0
                                 or (kind == "widen" and c[e] > Wend[e])):
                        e += step
                    lo_, hi_ = (edge + 1, e) if step > 0 else (e + 1, edge)
                    if hi_ > lo_:
                        c[lo_:hi_] = Wend[lo_:hi_]
                        act[lo_:hi_] = True
        # 図面に線が無く「H##」の記入だけがある SR マスクを、記入から作る
        if P["labels_only_masks"]:
            for lb in labels:
                if lb.get("H", 0) <= 0 or "block_s" not in lb:
                    continue
                lay = lb.get("layer", "").lower()
                if lay.endswith("_side") or lay == "rf":    # 側面図・RF の記入は使わない
                    continue
                if not lb.get("manual") and any(
                        fnmatch.fnmatch(lb["block"], ex.get("block", "*")) and "x_mm" not in ex
                        and "layer" not in ex for ex in exclude):
                    continue
                lside = "+" if lb["x"] >= P["label_side_mm"] else \
                    "-" if lb["x"] <= -P["label_side_mm"] else None
                near_only = False
                if lside is None:
                    # 軌道の近くに書かれた記入は、同じブロックで記入の近く（±0.5 m）に dim 画層の
                    # マスクの線（内外方向に 0.3 H 以上変わる線）がある側とする（HER アボート部
                    # DSFabt3202aE の H10 など）。決まらなければ label_default_side
                    sides_ = {("+" if q["x0"] > 0 else "-") for q in dim_all
                              if q["block"] == lb["block"] and q["x0"] * q["x1"] > 0
                              and abs(abs(q["x0"]) - abs(q["x1"])) >= 0.3 * lb["H"]
                              and q["s1"] >= lb["s"] - 0.5 and q["s0"] <= lb["s"] + 0.5}
                    if len(sides_) == 1:
                        lside = sides_.pop(); near_only = True
                    else:
                        lside = P["label_default_side"]
                if lside != side:
                    continue
                flange = lb["block_s"][1] if beam_dir > 0 else lb["block_s"][0]
                g_, L_, t_, src_ = _mask_dims(lb, flange, beam_dir, P)
                z_end = g_ + L_ + t_
                a_s = flange - beam_dir * z_end / 1e3
                lo_s, hi_s = min(flange, a_s), max(flange, a_s)
                i0, i1 = int(math.ceil(lo_s / h)), int(math.floor(hi_s / h))
                if i1 <= i0 or blocked[i0:i1 + 1].any():
                    continue
                ww = w[i0:i1 + 1]
                d = _label_dist(lb, float(np.nanmedian(ww)))
                Hn = lb["H"]
                He = (float(np.nanmedian(ww)) - d) if d is not None else Hn
                if not np.isfinite(He) or He <= 0:
                    continue
                # 寸法が無く、頂点の上流側に同じブロックの平らな線（マスクの底面の長方形。
                # 内壁から 0.5 H 以上内側、0.1 m 以上）が続いていれば、その長さをマスクの
                # 長さとみなし、頂点からその上流端まで直線の斜面にする（HER ウィグラーの H27 など）
                if src_ == "既定" and P["mask_len_from_rect"]:
                    zc_ = g_ + 0.35 * He
                    k = int(round((flange - beam_dir * zc_ / 1e3) / h))
                    run = None
                    for k0 in range(k - beam_dir * int(0.06 / h), k + beam_dir * int(0.06 / h) + 1, beam_dir):
                        if not (0 <= k0 < len(s)) or src[k0] < 0 or names[src[k0]][0] != lb["block"]:
                            continue
                        if not (np.isfinite(c_raw[k0]) and w[k0] - c_raw[k0] >= 0.5 * He):
                            continue
                        x0 = c_raw[k0]; kk = k0
                        while (0 <= kk - beam_dir < len(s) and np.isfinite(c_raw[kk - beam_dir])
                               and abs(c_raw[kk - beam_dir] - x0) <= 1.5 and src[kk - beam_dir] >= 0
                               and names[src[kk - beam_dir]][0] == lb["block"]):
                            kk -= beam_dir
                        run = (k0, kk); break
                    if run is not None and abs(run[1] - run[0]) * h >= 0.1:
                        ze_r = abs(flange - s[run[1]]) * 1e3
                        if ze_r > g_ + 0.35 * He + 50:
                            L_ = ze_r - g_ - t_
                            z_end = g_ + L_ + t_
                            a_s = flange - beam_dir * z_end / 1e3
                            lo_s, hi_s = min(flange, a_s), max(flange, a_s)
                            i0, i1 = int(math.ceil(lo_s / h)), int(math.floor(hi_s / h))
                            if i1 <= i0 or blocked[i0:i1 + 1].any():
                                continue
                            src_ = f"底面の線、L {L_:.0f}"
                if src_ == "既定" and He / max(L_, 1e-9) > P["mask_max_slope"]:
                    # 寸法の無い高いマスク: 上流側の斜面を標準のマスク（H15 / 170 mm）より
                    # 急にしない（熱負荷を抑えるため、高いマスクほど長くなだらかにしてある）
                    L_ = He / P["mask_max_slope"]
                    z_end = g_ + L_ + t_
                    a_s = flange - beam_dir * z_end / 1e3
                    lo_s, hi_s = min(flange, a_s), max(flange, a_s)
                    i0, i1 = int(math.ceil(lo_s / h)), int(math.floor(hi_s / h))
                    if i1 <= i0 or blocked[i0:i1 + 1].any():
                        continue
                    src_ = f"既定、斜面 {He:g}/{L_:.0f}"
                # すでに図面の線（またはほかの記入）で入っているマスクは作らない
                done = act[i0:i1 + 1] & (np.nan_to_num(w[i0:i1 + 1] - c[i0:i1 + 1]) >= 0.5 * He)
                # 図面にマスクの線（dim 画層）があるのに、手前の線（外側の構造の箱など）に
                # 隠れていて拾えなかった場合は、その線の形をそのまま使う
                hid = None
                bs = lb["block_s"]
                bi0, bi1 = int(math.ceil(bs[0] / h)), int(math.floor(bs[1] / h))
                sgn = 1.0 if side == "+" else -1.0
                segs_b = [] if (lb.get("manual") and not lb.get("drawn_block")) else [q for q in dim_all if q["block"] == lb.get("drawn_block", lb["block"])
                          and q["x0"] * sgn > 0 and q["x1"] * sgn > 0
                          and q["s1"] >= bs[0] - 0.01 and q["s0"] <= bs[1] + 0.01
                          and (not near_only or (q["s1"] >= lb["s"] - 0.5 and q["s0"] <= lb["s"] + 0.5))]
                if segs_b and bi1 > bi0 and not blocked[bi0:bi1 + 1].any():
                    sg_ = s[bi0:bi1 + 1]
                    env = np.full(len(sg_), np.inf)
                    for q in segs_b:
                        mm_ = (sg_ >= q["s0"] - 1e-9) & (sg_ <= q["s1"] + 1e-9)
                        if mm_.any():
                            xv = np.abs(q["x0"]) + (np.abs(q["x1"]) - np.abs(q["x0"])) * \
                                (sg_[mm_] - q["s0"]) / max(q["s1"] - q["s0"], 1e-9)
                            env[mm_] = np.minimum(env[mm_], xv)
                    # 内壁は、図面の線ですでに決めた所はその値（アボート部で広げた壁など）
                    # （広げた所だけ。狭めた所＝ほかのマスクなどは基準にしない）
                    wb = np.where(act[bi0:bi1 + 1] & np.isfinite(c[bi0:bi1 + 1]),
                                  np.maximum(c[bi0:bi1 + 1], w[bi0:bi1 + 1]), w[bi0:bi1 + 1])
                    inside = np.isfinite(env) & (env < wb - P["hysteresis_mm"])
                    if inside.any():
                        tip_e = float(np.min(env[inside]))
                        k_e = int(np.argmin(np.where(inside, env, np.inf)))
                        span_e = (np.nonzero(inside)[0].max() - np.nonzero(inside)[0].min()) * h
                        # 面取りだけ（短い斜めの線だけ）ではマスクの形にならないので、0.1 m 以上
                        # 続くものに限る
                        dep_e = float(wb[k_e]) - tip_e
                        if 0.3 * He <= dep_e <= 3.0 * He and span_e >= (P["hidden_min_span_m"] if near_only else 0.1):
                            # 線の形はそのまま、頂点の深さを記入の値に合わせる
                            ii_ = np.arange(bi0, bi1 + 1)[inside]
                            hid = (ii_, wb[inside] - (wb[inside] - env[inside]) * He / dep_e)
                if hid is not None:
                    # 隠れた線のマスクは、その範囲がすでに入っているときだけやめる
                    idx_ = hid[0]
                    if (act[idx_] & (np.nan_to_num(w[idx_] - c[idx_]) >= 0.5 * He)).any():
                        continue
                elif done.any():
                    continue
                if hid is not None:
                    idx, tmpl = hid
                    c[idx] = np.where(act[idx] & np.isfinite(c[idx]), np.minimum(c[idx], tmpl), tmpl)
                    act[idx] = True
                    k = idx[int(np.argmin(tmpl))]
                    report.append({"ring": ring, "side": side, "kind": "mask_drawn_hidden",
                                   "s_start": round(float(s[idx.min()]), 4),
                                   "s_end": round(float(s[idx.max()]), 4),
                                   "length_m": round(float((idx.max() - idx.min()) * h), 3),
                                   "x_cad_mm": round(float(c[k]), 2), "x_wall_mm": round(float(w[k]), 2),
                                   "delta_mm": round(float(c[k] - w[k]), 2),
                                   "block": lb["block"], "layer": f"{lb['text']} dim"})
                    continue
                z = np.abs(s[i0:i1 + 1] - flange) * 1e3       # フランジから上流への距離 [mm]
                hgt = _mask_template(z, He, g_, L_, t_)
                # 頂点の下流側に図面の面取り（短い斜めの線）があれば、0.65H の面と 45° の
                # 代わりにそれを使う（頂点の位置もそこ）。深さは記入の値に合わせる
                ch = None
                for q in chamfers_all:
                    if q["block"] != lb["block"] or q["x0"] * sgn <= 0 or q["x1"] * sgn <= 0:
                        continue
                    for (sd, xd), (sw_, xw_) in (((q["s0"], q["x0"]), (q["s1"], q["x1"])),
                                                 ((q["s1"], q["x1"]), (q["s0"], q["x0"]))):
                        zd = (flange - sd) * beam_dir * 1e3      # 深い端（頂点）のフランジからの距離
                        zw = (flange - sw_) * beam_dir * 1e3     # 浅い端
                        if not (0 <= zw < zd <= g_ + 0.5 * L_):
                            continue
                        kd = int(round(sd / h))
                        if not (0 <= kd < len(s)) or not np.isfinite(w[kd]):
                            continue
                        dep = float(w[kd]) - abs(xd)
                        if dep < 0.5 * He or abs(abs(xw_) - float(w[kd])) > 2.0:
                            continue
                        if ch is None or zd < ch[0]:
                            ch = (zd, zw)
                if ch is not None:
                    zd, zw = ch
                    ze = g_ + L_ + t_
                    hgt = np.zeros_like(z)
                    m1 = (z >= zw) & (z < zd)
                    hgt[m1] = He * (z[m1] - zw) / max(zd - zw, 1e-9)
                    m2 = (z >= zd) & (z <= ze)
                    hgt[m2] = He * (ze - z[m2]) / max(ze - zd, 1e-9)
                    src_ += "、面取り"
                m = hgt > 0
                if not m.any():
                    continue
                idx = np.arange(i0, i1 + 1)[m]
                tmpl = w[idx] - hgt[m]
                c[idx] = np.where(act[idx] & np.isfinite(c[idx]), np.minimum(c[idx], tmpl), tmpl)
                act[idx] = True
                k = idx[int(np.argmax(hgt[m]))]
                report.append({"ring": ring, "side": side, "kind": "mask_label_only",
                               "s_start": round(float(s[idx.min()]), 4),
                               "s_end": round(float(s[idx.max()]), 4),
                               "length_m": round(float((idx.max() - idx.min()) * h), 3),
                               "x_cad_mm": round(float(c[k]), 2), "x_wall_mm": round(float(w[k]), 2),
                               "delta_mm": round(float(c[k] - w[k]), 2),
                               "block": lb["block"], "layer": f"{lb['text']} 寸法:{src_}"})

        # 採用した区間どうしの短いすき間（つなぎ目）は、両端の値が近ければつなぐ
        for g0, g1 in _runs(~act):
            if g0 == 0 or g1 == len(s) - 1 or (g1 - g0 + 1) * h > P["bridge_m"]:
                continue
            a_, b_ = c[g0 - 1], c[g1 + 1]
            if np.isfinite(a_) and np.isfinite(b_) and abs(a_ - b_) <= P["bridge_mm"] \
                    and not blocked[g0:g1 + 1].any():
                c[g0:g1 + 1] = np.linspace(a_, b_, g1 - g0 + 3)[1:-1]
                act[g0:g1 + 1] = True
        target[side] = (act, c)

    # 両側の区間の和集合ごとに断面を作り直す
    union = target["+"][0] | target["-"][0]
    gap = float(P["edge_gap_m"])
    new_shapes = {}
    out = []
    keep_from = 0
    n_sec = 0

    def base_poly(x):
        """位置 x [m] のもとの wall の多角形（区間内は r(θ) 補間）と、そのままの sid。"""
        i = bisect_right(S, x) - 1
        i = min(max(i, 0), len(S) - 2)
        if abs(S[i] - x) < 1e-9 or sids[i] == sids[i + 1]:
            return poly(sids[i]), sids[i]
        tt = (x - S[i]) / (S[i + 1] - S[i])
        return _interp_poly(poly(sids[i]), poly(sids[i + 1]), tt), None

    def make(pg, xp_mm, xm_mm):
        Q = _adjust(pg, None if xp_mm is None else xp_mm / 1e3,
                    None if xm_mm is None else -xm_mm / 1e3)
        v, sym = poly_to_shape(Q)
        name = _shape_name(v)
        if name not in new_shapes:
            sh = {"v": v, "_auto": "AutoCAD 平面図 (plan_profile)"}
            err = validate(sh)
            if err:
                return None
            new_shapes[name] = sh
        return name

    def tgt(side, i):
        act, c = target[side]
        return float(c[i]) if act[i] else None

    for i0, i1 in _runs(union):
        a, b = float(s[i0]), float(s[i1])
        # 節点: 各側の CAD 折れ線を間引いた点 + 区間の端
        idx = {i0, i1}
        for side in ("+", "-"):
            act, c = target[side]
            for r0, r1 in _runs(act[i0:i1 + 1]):
                r0 += i0; r1 += i0
                idx |= {r0, r1}
                if r1 > r0:
                    seg = c[r0:r1 + 1]
                    idx |= set((_dp(s[r0:r1 + 1], seg, P["tol_mm"]) + r0).tolist())
        # もとの断面のうち区間内（端の外側 gap まで）のもの
        lo, hi = a - gap, b + gap
        inside = [(x, sid, lab) for x, sid, lab in sections if lo - 1e-9 <= x <= hi + 1e-9]
        # 区間より前のもとの断面
        while keep_from < len(sections) and sections[keep_from][0] < lo - 1e-9:
            out.append(sections[keep_from]); keep_from += 1
        pts = []
        # 区間のすぐ外側はもとの形
        for x in (lo, hi):
            pg, sid0 = base_poly(x)
            if pg is None:
                continue
            if sid0 is None:
                v, _ = poly_to_shape(pg)
                sid0 = _shape_name(v)
                new_shapes.setdefault(sid0, {"v": v, "_auto": "AutoCAD 平面図 (plan_profile: 補間)"})
            pts.append((x, sid0, "plan"))
        for k in sorted(idx):
            x = float(s[k])
            if any(abs(x - q[0]) < 1e-6 for q in inside):
                continue
            pg, _ = base_poly(x)
            if pg is None:
                continue
            nm = make(pg, tgt("+", k), tgt("-", k))
            if nm:
                pts.append((x, nm, "plan")); n_sec += 1
        for x, sid, lab in inside:
            k = int(round(x / h)); k = min(max(k, i0), i1)
            pg = poly(sid)
            nm = make(pg, tgt("+", k), tgt("-", k)) if pg is not None else sid
            pts.append((x, nm or sid, lab)); n_sec += 1
            keep_from = max(keep_from, sections.index((x, sid, lab)) + 1)
        out += sorted(pts, key=lambda q: q[0])
    out += sections[keep_from:]
    out.sort(key=lambda q: q[0])

    nr = sum(1 for r in report if r["kind"] == "rejected_step")
    nm = sum(1 for r in report if r["kind"] == "mask_from_label")
    nl = sum(1 for r in report if r["kind"] == "mask_label_only")
    nd = sum(1 for r in report if r["kind"] == "mask_drawn")
    nn = sum(1 for r in report if r["kind"] == "narrow")
    nw = sum(1 for r in report if r["kind"] == "widen")
    notes.append(f"plan_profile: {path.name} から 狭める {nn} 区間・テーパー {nw} 区間、"
                 f"断面 {n_sec} 個（形状 {len(new_shapes)} 種、頂点の間引き許容差 最大 "
                 f"{POLY_TOL_MAX * 1e3:.2f} mm）。両端とも段の {nr} 区間は不採用、H## の記入と合う簡略マスク {nm} 区間をテーパーに置き換え、両端が段の描かれたマスク {nd} 区間を採用、記入だけのマスク {nl} 個を作成")
    if unsupported:
        notes.append("plan_profile: r0 やサブチェンバのある断面の近くは使いません: "
                     + ", ".join(sorted(unsupported)[:10]) + (" …" if len(unsupported) > 10 else ""))
    return out, new_shapes, notes, report
