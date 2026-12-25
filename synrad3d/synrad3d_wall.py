"""
synrad3d_wall.py — dispog + Duct_Type の断面情報から Synrad3D の wall file を生成
======================================================================

Bmad/Synrad3D の wall file は Fortran namelist 形式で、縦位置 s ごとに断面を置く
`&place` と、断面の頂点形状を定義する `&shape_def` から成る:

    &place section = <s>, "<name>", "[<subchamber>:]<shape_id>[@START|@END]" /
    &shape_def
      name = "<shape_id>"
      r0 = <x0>, <y0>
      v(1) = <x> <y> [<radius_x> <radius_y> <tilt>]
      ...
    /

本ツールは既存パイプラインの情報だけで wall file を半自動生成する:
  * 各要素の縦位置 s        … dispog（skekb_layout.parse_dispog）
  * ダクトの並びと長さ      … Component（config/*_component.json）
  * 各ダクトの断面コード    … Duct_Type の Cross Section（config/*_ducttype.json）

断面は各ダクトの入口・出口（フランジ位置）に置く（→ duct_layout）。フランジ位置は
磁石ダクトを磁石中心に合わせ、その間のダクトを長さどおり並べてベローズで余りを
吸収させて求める。--placement element で旧方式（要素の入口に 1 つ）にもできる。

断面コード → 形状 の対応:
  * レーストラック "WxH" … 自動。半幅 W/2・半高 H/2、両端は半径 H/2 の半円。
      例 104x50 → v(1)=(0.052,0), v(2)=(0.027,0.025,0.025), v(3)=(0,0.025)
      ※ 旧 wall file (sher_v2 / sler_v7) の該当形状 5 種すべてとこの規則が一致する。
        矩形ではないので注意（角が丸い）。
  * 円 "fNNN" / "fNN_MM" / "fNN.M" / "fNNN-n" … 自動。直径 NNN.MM[mm] の円。
      "_" と "." はどちらも小数点（旧ファイルは f15_98 と f9.6 が混在）。
      末尾の "-n" は同径パイプの枝番（f20-1 / f20-2）であってテーパーではない。
  * テーパー "A^B" / "A-B"（A,B が断面コードのとき）… A,B をダクトの入口・出口に配置
  * それ以外（アンテチェンバ系 f90x220_Ar など）… config/wall_shapes.json でユーザ定義

Synrad3D は隣接断面間を r(θ) で線形補間するため、同一断面が続く区間は両端だけ置けば良い
（本ツールは連続同一を畳んで区間端のみ出力する）。

頂点の制約（Bmad wall3d_section_initializer より。書き出し前に検証する）:
  * 頂点は θ = atan2(y,x) が単調増加。隣接頂点の θ 差は 0 より大きく 180° 未満。
  * 総回転角は 2π 未満。
  * radius_x = 0 で radius_y ≠ 0 は不可。radius_x と radius_y は同符号。
  * 頂点 1 個かつ radius_x = 0 のとき x または y が 0 だと断面積 0 でエラー。
  * つまり断面は r0 から見て「星形」（r(θ) が一価）でなければならない。
    コリメータのように内側へ張り出す形状は表現できず、近似が必要（サブチェンバでは
    直せない。サブチェンバは和集合なので開口を広げる方向にしか効かない）。

注意:
  * 生成した wall file の s は Bmad ラティスの s と一致している必要があります
    （dispog の s が機械 s と一致している前提）。
  * patch 要素と s が重なる位置に断面は置けません（Synrad3D 側の制約）。
  * アンテチェンバの向き（ウィングが +x / -x のどちら側か）は wall_shapes.json の
    頂点そのもので決まります。HER / LER で向きが逆になる場合はリング別のライブラリを
    用意してください（旧 wall file では HER / LER とも同一形状が使われています）。
"""

from __future__ import annotations
import fnmatch
import json
import numpy as np
import math
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
# skekb_layout.py が 1 つ上にある構成（SKEKB_Layout/synrad3d/ に置いた場合）にも対応
for _p in (_HERE, _HERE.parent):
    if (_p / "skekb_layout.py").exists() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
import skekb_layout as sk

# config は「このスクリプトの隣」→「1 つ上」の順に探す。
#   wall_shapes.json / *_wall_inserts.json / wall_profiles/ … synrad3d 側の config
#   *_ducts.json / *_ducttype.json                        … Duct_Table 側の config
_CONFIG_DIRS = [_HERE / "config", _HERE.parent / "config"]
_CONFIG = _CONFIG_DIRS[0]          # 相対パス（wall_profiles など）の基準


def _find(name):
    """設定ファイルを config 探索パスから見つける。無ければ None。"""
    for d in _CONFIG_DIRS:
        p = d / name
        if p.exists():
            return p
    return None

# 断面コードとして認識するパターン（テーパー分解の判定にも使う）
_RE_RACETRACK = re.compile(r"(\d+)x(\d+)")
_RE_CIRCLE = re.compile(r"f(\d+)(?:[._](\d+))?(?:-(\d+))?")


def _load(name, default=None):
    p = _find(name)
    if p is None:
        return default
    return json.load(open(p, encoding="utf-8"))


def _mirror_y(shape):
    """形状を上下反転した shape_def を返す（y → −y）。上下対称なら同じものを返す。

    頂点は r0 からの相対座標。全周を書いた形状は、反時計回り（θ 増加）を保つために頂点の
    順を逆にし、円弧の指定（radius_x, radius_y, tilt）を 1 つ隣の頂点へ移す（区間 i−1 → i の
    円弧は頂点 i が持つため）。tilt は符号を反転する。"""
    r0 = list(shape.get("r0", [0.0, 0.0]))
    v = [list(p) for p in shape["v"]]
    T = 1e-12
    out = dict(shape)
    sym = len(v) > 1 and all(p[1] >= -T for p in v)      # 上半分（または 1/4）だけの記述
    if len(v) == 1 and (len(v[0]) < 3 or abs(v[0][2]) < T):
        # 頂点 1 個で半径なし = r0 を中心とする上下左右対称の長方形: r0 だけが効く
        if abs(r0[1]) < T:
            return shape
    elif len(v) == 1:                                     # 円・楕円（中心 = r0 + 頂点）
        p = v[0][:]
        p[1] = -p[1]
        if len(p) > 4:
            p[4] = -p[4]
        if abs(p[1]) < T and abs(r0[1]) < T and (len(p) <= 4 or abs(p[4]) < T):
            return shape
        out["v"] = [p]
    elif sym:
        if abs(r0[1]) < T:
            return shape
    else:
        n = len(v)
        new = []
        for k in range(n):
            p = v[n - 1 - k][:2]
            q = v[(n - k) % n]                              # 元の区間 (n-1-k) → (n-k) の円弧
            arc = list(q[2:]) if len(q) > 2 else []
            if len(arc) >= 3:
                arc[2] = -arc[2]
            new.append([p[0], -p[1]] + arc)
        out["v"] = new
    if abs(r0[1]) >= T:
        out["r0"] = [r0[0], -r0[1]]
    out["_mirrored_y"] = True
    return out


def _mirror_x(shape):
    """形状を左右反転した shape_def を返す（x → −x）。アンテチェンバのウィングを −x 側へ
    移すのに使う。頂点の順を逆にして反時計回りを保ち、円弧の指定を 1 つ隣の頂点へ移す
    （_mirror_y と同じ考え方）。上半分だけの記述（+x から −x へ）もこの並べ替えで
    +x から −x への上半分になる。"""
    r0 = list(shape.get("r0", [0.0, 0.0]))
    v = [list(p) for p in shape["v"]]
    out = dict(shape)
    if len(v) == 1:
        p = v[0][:]
        if len(p) > 4:
            p[4] = -p[4]
        out["v"] = [p]
    else:
        n = len(v)
        new = []
        for k in range(n):
            p = v[n - 1 - k][:2]
            q = v[(n - k) % n]
            arc = list(q[2:]) if len(q) > 2 else []
            if len(arc) >= 3:
                arc[2] = -arc[2]
            new.append([-p[0], p[1]] + arc)
        out["v"] = new
    out["r0"] = [-r0[0], r0[1]]
    out["_mirrored_x"] = True
    return out


def antechamber_sides(elements, ring, plan_data, ducttype, params=None):
    """アンテチェンバ（_Ar 断面のウィング、110 mm の側）を −x 側に置くダクトの集合を返す。

    ライブラリの _Ar 断面はウィングが +x（リングの外側）にある。アーク部ではそれで正しいが、
    IR 両側の局所色収差補正部などで逆向き（曲げ角が負）の偏向電磁石の下流では、放射光は
    −x（リングの内側）に出るので、アンテチェンバも −x 側にある。
    1. AutoCAD 図面で、そのダクトのブロックの dim 画層（SR マスク）の線が 100 mm 以上の
       壁に付いていれば、その側（多い方）。
    2. 無ければ、上流でいちばん近い強い水平偏向電磁石（|角度| > bend_min_rad、BV* を除く）の
       曲げ角の符号（負なら −x）。"""
    P = {"bend_min_rad": 5.5e-3, "wall_min_mm": 100.0, "slope_min_mm": 4.0}
    P.update(params or {})
    bdir = 1 if ring.upper() == "LER" else -1
    circ = max(float(e.s) + float(e.length or 0.0) for e in elements)
    bends = [(e.s + (e.length or 0.0) if bdir > 0 else e.s, float(e.value))
             for e in elements if e.name.upper().startswith("B") and not e.name.upper().startswith("BV")
             and abs(float(e.value or 0.0)) > P["bend_min_rad"]]
    ev: dict = {}
    for q in (plan_data or {}).get("dim_lines", []):
        if q["x0"] * q["x1"] <= 0 or abs(abs(q["x0"]) - abs(q["x1"])) < P["slope_min_mm"]:
            continue
        if max(abs(q["x0"]), abs(q["x1"])) < P["wall_min_mm"]:
            continue
        b = q["block"][:-3] if q["block"].endswith("_Or") else q["block"]
        c = ev.setdefault(b, [0, 0])
        c[0 if q["x0"] > 0 else 1] += 1
    def phys(sm):
        if not bends:
            return 0
        d = [((sm - sb) % circ) if bdir > 0 else ((sb - sm) % circ) for sb, _a in bends]
        return 1 if bends[int(np.argmin(d))][1] > 0 else -1

    minus, why = set(), {}
    for b in (plan_data or {}).get("blocks", []):
        name = b["name"][:-3] if b["name"].endswith("_Or") else b["name"]
        code = _cross_section(name, ducttype) or _cross_section(re.sub(r"\(.*\)$", "", name), ducttype)
        if not code or "_Ar" not in code:
            continue
        if name in ev and ev[name][0] != ev[name][1]:
            side = -1 if ev[name][1] > ev[name][0] else 1
            src = "図面"
        elif bends:
            side = phys(0.5 * (b["s_lo"] + b["s_hi"]))
            src = "偏向"
        else:
            continue
        why[name] = (src, side)
        if side < 0:
            minus.add(name)
    return minus, why, phys


class _WingSide:
    """ダクトごとのアンテチェンバの側。図面のブロックで決めたもの（decided）はそれに、
    図面にブロックの無いダクト（短いつなぎ管など）は上流の偏向電磁石の向きに従う。"""

    def __init__(self, minus_set, decided, phys):
        self.minus_set, self.decided, self.phys = minus_set, decided, phys

    def add(self, k):
        self.minus_set.add(k); self.decided.add(k)

    def discard(self, k):
        self.minus_set.discard(k); self.decided.add(k)

    def __contains__(self, k):
        return k in self.minus_set

    def minus(self, name, s0, s1, parts, circ):
        if name in self.decided:
            return name in self.minus_set
        if not any("_Ar" in p for p in parts):
            return False
        if s1 < s0:
            s1 += circ
        return self.phys(0.5 * (s0 + s1) % circ) < 0


def _load_library():
    """wall_shapes.json を読む。'_' 始まりのキー（注記）は落とす。

    ライブラリの形状は CAD の断面図どおり +y が上向きで書いてある。wall は SAD の
    ラティスの座標（+y が下向き）なので、上下対称でない形状（片側だけに刃がある垂直
    コリメータなど）を上下反転して返す。"""
    raw = _load("wall_shapes.json", {}) or {}
    lib = {k: v for k, v in raw.items() if not k.startswith("_")}
    keep = set()      # 上下に対になったサブチェンバ（水平コリメータの上下ローブ）はそのまま
    for v in lib.values():
        ov = [o for o in (v.get("overlays") or []) if o in lib]
        polys = {o: np.round(np.array(_shape_polygon(lib[o], 1.0)) * 1e6) for o in ov}
        for o in ov:
            mir = polys[o] * [1, -1]
            if any(len(polys[q]) == len(mir) and
                   set(map(tuple, polys[q])) == set(map(tuple, mir)) for q in ov if q != o):
                keep.add(o)
    lib = {k: (v if k in keep else _mirror_y(v)) for k, v in lib.items()}
    return lib


def _cross_section(duct: str, ducttype: dict) -> str:
    d = ducttype.get(duct, {})
    return str(d.get("Cross Sect", "") or d.get("Cross Section", "")).strip()


# --------------------------------------------------------------------------
# 断面コード → 形状
# --------------------------------------------------------------------------


def _auto_shape(code: str):
    """レーストラック WxH / 円 fNNN をコードから自動生成。出来なければ None。単位 mm→m。"""
    m = _RE_RACETRACK.fullmatch(code)
    if m:
        w = int(m.group(1)) / 2000.0          # 半幅
        h = int(m.group(2)) / 2000.0          # 半高 = 端部半円の半径
        if w < h:                             # 縦長はレーストラックとして解釈できない
            return {"r0": [0.0, 0.0], "v": [[w, 0.0], [0.0, h, h]], "_auto": "ellipse"}
        return {"r0": [0.0, 0.0],
                "v": [[w, 0.0], [round(w - h, 9), h, h], [0.0, h]],
                "_auto": "racetrack"}
    m = _RE_CIRCLE.fullmatch(code)
    if m:
        d_mm = float(m.group(1) + ("." + m.group(2) if m.group(2) else ""))
        r = d_mm / 2000.0
        return {"r0": [0.0, 0.0], "v": [[r, 0.0], [0.0, r, r]], "_auto": "circle"}
    return None


def _is_code(part: str) -> bool:
    """テーパー分解の判定用。断面コードらしいか（ライブラリ照合は呼び出し側）。"""
    return bool(_RE_RACETRACK.fullmatch(part) or _RE_CIRCLE.fullmatch(part)
                or re.fullmatch(r"f?\d+x\d+[A-Za-z_0-9]*", part))


def _placeholder_shape(code: str):
    """未定義コードの仮形状（寸法らしき数字から外接矩形）。要ユーザ確認。"""
    nums = [int(x) for x in re.findall(r"\d+", code)]
    if len(nums) >= 2:
        w = max(nums[:2]) / 2000.0
        h = min(nums[:2]) / 2000.0
    elif nums:
        w = h = nums[0] / 2000.0
    else:
        w = h = 0.05
    return {"r0": [0.0, 0.0], "v": [[w, h]], "_placeholder": True}


def _split_taper(code: str, library=None):
    """
    テーパーコードを基本コードのリストに分解する。

    '^' は常に区切り。'-' は「両側が断面コードとして解釈できるとき」だけ区切る。
    これにより f20-1 / f20-2（同径パイプの枝番）を誤ってテーパーに分解しない。
    """
    library = library or {}

    def known(p):
        return p in library or _is_code(p)

    parts = [p for p in code.split("^") if p]
    out = []
    for p in parts:
        if "-" not in p or known(p):
            out.append(p)
            continue
        cand = [q for q in p.split("-") if q]
        if len(cand) >= 2 and all(known(q) for q in cand):
            out.extend(cand)
        else:
            out.append(p)
    return out


# Synrad3D の shape_def namelist は v(100) 固定。終端検出に 1 枠使うので実質 99 個。
MAX_VERTEX = 99


def validate_shape(shape) -> list[str]:
    """Bmad の頂点規則に照らして問題点を列挙する（空リストなら OK）。"""
    v = shape.get("v") or []
    errs: list[str] = []
    if not v:
        return ["頂点がありません"]
    if len(v) > MAX_VERTEX:
        errs.append(f"頂点が {len(v)} 個あります。Synrad3D の shape_def は v(100) 固定なので"
                    f"{MAX_VERTEX} 個以下にしてください（超えると "
                    f"'Index 1 out of range for namelist variable v' で落ちます）")
    if len(v) == 1:
        rx = v[0][2] if len(v[0]) > 2 else 0.0
        if rx == 0 and (v[0][0] == 0 or v[0][1] == 0):
            errs.append("頂点1個・radius_x=0 で x または y が 0（断面積 0）")
    # Bmad (wall3d_section_initializer) と同じ判定にする。θ は atan2 で求め、
    # 直前の頂点以下なら 2π を 1 回だけ足して巻き戻す（全周記述で 180° をまたぐため）。
    prev = first = None
    for i, p in enumerate(v, start=1):
        a = math.atan2(p[1], p[0])
        if prev is None:
            first = a
        else:
            if a <= prev:
                a += 2 * math.pi
            if a <= prev:
                errs.append(f"v({i}) = ({p[0]:.5g}, {p[1]:.5g}): θ が増加していない "
                            f"({math.degrees(prev):.2f}° → {math.degrees(a):.2f}°)")
            elif a >= prev + math.pi:
                errs.append(f"v({i}): 直前の頂点との θ 差が 180° 以上")
        prev = a
        rx = p[2] if len(p) > 2 else 0.0
        ry = p[3] if len(p) > 3 else 0.0
        if rx == 0 and ry != 0:
            errs.append(f"v({i}): radius_x = 0 なのに radius_y ≠ 0")
        if rx * ry < 0:
            errs.append(f"v({i}): radius_x と radius_y の符号が違う")
    if len(v) > 1 and prev - first >= 2 * math.pi:
        errs.append("総回転角が 2π 以上")
    return errs


def _resolve_shape(code, library, auto_cache, placeholders):
    """断面コード → shape_id を返し、必要な shape_def を auto_cache に登録。"""
    if code in library:                     # ユーザ定義（最優先）
        auto_cache.setdefault(code, library[code])
        if library[code].get("_placeholder"):
            placeholders.add(code)
        return code
    if code in auto_cache:
        return code
    sh = _auto_shape(code)                  # レーストラック・円は自動
    if sh is not None:
        auto_cache[code] = sh
        return code
    auto_cache[code] = _placeholder_shape(code)   # 仮形状（要定義）
    placeholders.add(code)
    return code


# --------------------------------------------------------------------------
# s 指定の差し込み（IR・コリメータなど）
# --------------------------------------------------------------------------
#
# 断面コード（= 型番）で決まらない断面、つまり「この s にこの形状を置く」という
# 情報は config/{ring}_wall_inserts.json に置く。wall_shapes.json が Duct_Type に
# 相当する「型番の諸元（重複しない）」であるのに対し、こちらは Component に相当する
# 「設置の一覧（同じ形状が何か所にも現れる）」で、多対一の関係になっている。


def _num_code(mm: float, prefix: str = "f") -> str:
    """20.0 → 'f20' / 44.8 → 'f44_8'（既存の円コードの命名に合わせる）。"""
    s = f"{mm:.4f}".rstrip("0").rstrip(".")
    return prefix + s.replace(".", "_")


def _aperture_shape(w_mm: float, h_mm: float):
    """全幅 w × 全高 h［mm］→ (shape_id, shape)。等しければ円、違えば楕円。"""
    if abs(w_mm - h_mm) < 1e-9:
        return _num_code(w_mm), None        # 円は shape_id から自動生成できる
    sid = "e" + _num_code(w_mm, "") + "x" + _num_code(h_mm, "")
    return sid, {"r0": [0.0, 0.0], "v": [[0.0, 0.0, w_mm / 2000.0, h_mm / 2000.0]],
                 "_auto": "ellipse"}


def _profile_sections(prof: dict, base_dir: Path):
    """
    CSV（s, 水平全幅, 垂直全幅）→ [(s[m], shape_id, shape|None), ...]。

    s = s_origin + s_direction * (生値 * s_scale + s_offset)
    で機械 s［m］に換算する。QCSR のように IP から逆向きに測った表は
    s_origin = 3016.315, s_direction = -1 と書けば扱える。
    """
    path = Path(prof["file"])
    if not path.is_absolute():
        for d in _CONFIG_DIRS:
            if (d / path).exists():
                path = d / path
                break
        else:
            path = base_dir / path
    ic = prof.get("s_column", 0)
    iw = prof.get("width_column", 1)
    ih = prof.get("height_column", 2)
    scale = float(prof.get("s_scale", 1.0))
    off = float(prof.get("s_offset", 0.0))
    origin = float(prof.get("s_origin", 0.0))
    direc = float(prof.get("s_direction", 1.0))
    size = float(prof.get("size_scale", 1.0))     # 生値 → mm

    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            c = [x.strip() for x in line.split(",")]
            if not c[ic].replace(".", "", 1).replace("-", "", 1).isdigit():
                continue                              # ヘッダ行を読み飛ばす
            s = origin + direc * (float(c[ic]) * scale + off)
            rows.append((s, float(c[iw]) * size, float(c[ih]) * size))
    # s_direction < 0 の表は行順も反転する。同じ s に 2 行ある段差で、どちらが
    # 上流側の値かが入れ替わるため（安定ソートなので反転しないと段差が裏返る）。
    if direc < 0:
        rows.reverse()
    rows.sort(key=lambda r: r[0])

    out = []
    for s, w, h in rows:
        sid, sh = _aperture_shape(w, h)
        out.append((s, sid, sh))
    return out


def _ridge_sections(rg: dict):
    """
    リッジ構造（テーパー管の内面に並ぶ山）を展開して [(s, 直径[mm]), ...] を返す。

      pitch_mm       山のピッチ（長手方向の繰り返し間隔）
      crest_width_mm 山の頂上の長手方向の幅（shape="trapezoid" のとき）
      flank_mm       山の斜面の長手方向の長さ（同上。0 なら最小値 0.01 mm）
      height_mm      山の高さ（管内面から頂点まで。半径方向）。負で溝になる
      base_d_start_mm / base_d_end_mm  ベース管の内径。s_start → s_end で線形テーパー
      shape          "sawtooth"（1 周期 2 断面の三角波）/ "trapezoid"（1 周期 4 断面）
      start_with     "base"（既定）/ "crest"。s_start を谷から始めるか山から始めるか
      round_mm       径の丸め（既定 0.01 mm。同径がまとまって shape_def が減る）
    """
    s0, s1 = float(rg["s_start"]), float(rg["s_end"])
    pitch = float(rg["pitch_mm"]) / 1000.0
    kind = rg.get("shape", "sawtooth")
    crest = float(rg.get("crest_width_mm", 0.0)) / 1000.0
    flank = float(rg.get("flank_mm", 0.0)) / 1000.0
    hgt = float(rg["height_mm"])
    d0 = float(rg["base_d_start_mm"])
    d1 = float(rg.get("base_d_end_mm", d0))
    rnd = float(rg.get("round_mm", 0.01))
    if pitch <= 0 or s1 <= s0:
        raise ValueError("pitch_mm > 0 かつ s_end > s_start が必要")

    def base_d(s):
        return d0 + (d1 - d0) * (s - s0) / (s1 - s0)

    def q(d):
        return round(d / rnd) * rnd if rnd > 0 else d

    out = []
    crest_first = rg.get("start_with", "base") == "crest"
    if kind == "sawtooth":
        step = pitch / 2.0
        i = 0
        while True:
            s = s0 + i * step
            if s > s1 + 1e-12:
                break
            on = (i % 2 == 0) if crest_first else (i % 2 == 1)
            out.append((min(s, s1), q(base_d(s) - (2 * hgt if on else 0.0))))
            i += 1
    else:
        f = flank if flank > 0 else 1e-5
        if 2 * f + crest >= pitch:
            raise ValueError("2*flank_mm + crest_width_mm が pitch_mm 以上です")
        k = 0
        while True:
            a = s0 + k * pitch
            if a > s1 + 1e-12:
                break
            for ds, on in ((0.0, False), (f, True), (f + crest, True),
                           (2 * f + crest, False)):
                s = a + ds
                if s > s1 + 1e-12:
                    break
                out.append((s, q(base_d(s) - (2 * hgt if on else 0.0))))
            k += 1
    if out and out[-1][0] < s1 - 1e-12:
        out.append((s1, q(base_d(s1))))
    return out


def _insert_sections(ins: dict, base_dir: Path):
    """1 件の insert レコード → [(s, shape_id, shape|None, label), ...] と s 範囲。"""
    name = ins.get("name", ins.get("shape", "insert"))
    if "_secs" in ins:                       # sections_file を展開したもの
        secs = ins["_secs"]
        return secs, (secs[0][0], secs[-1][0])
    if "profile" in ins:
        secs = [(s, sid, sh, name) for s, sid, sh in
                _profile_sections(ins["profile"], base_dir)]
        if not secs:
            return [], None
        return secs, (secs[0][0], secs[-1][0])
    if "ridge" in ins:
        secs = [(s, _num_code(d), None, name) for s, d in _ridge_sections(ins["ridge"])]
        if not secs:
            return [], None
        return secs, (secs[0][0], secs[-1][0])

    sid = ins["shape"]
    if "s_center" in ins:                    # 中心 s と先端長 L で指定
        c = float(ins["s_center"])
        half = float(ins.get("length", 0.0)) / 2.0
        s_list = [c - half, c + half]
    else:
        s = ins["s"]
        s_list = ([float(s)] if isinstance(s, (int, float))
                  else [float(x) for x in s])
    if len(s_list) == 1:
        s_list = [s_list[0], s_list[0]]
    lab = f"{name}_tip" if ("s_center" in ins or s_list[0] != s_list[-1]) else name
    return ([(s_list[0], sid, None, lab), (s_list[-1], sid, None, lab)],
            (s_list[0], s_list[-1]))


# dispog のコリメータマーカー。PMD02V1 → D02V1。
# 先頭の "-" は反転ブロックの印。"F" は Fake の意味で、マーカーだけがあり実機は
# 設置されていないので既定では拾わない。LPMD06V1A のように前に別の文字が付くものは、
# コリメータ本体ではなく周辺ダクトなので拾わない。
_RE_COLLIMATOR = re.compile(r"-?(F?)PM(D\d{2}[HV]\d+[A-Za-z0-9]*)")


def collimator_positions(dispog_path):
    """dispog からコリメータマーカーの s を拾う。({実機: s}, {Fake: s})"""
    real: dict[str, float] = {}
    fake: dict[str, float] = {}

    def add(name, s):
        m = _RE_COLLIMATOR.fullmatch(str(name).strip())
        if m:
            (fake if m.group(1) else real).setdefault(m.group(2), float(s))

    try:
        for e in sk.parse_dispog(dispog_path):
            add(e.name, e.s)
    except Exception:                                    # noqa: BLE001
        pass
    if real or fake:
        return real, fake
    # skekb_layout がマーカー要素を落とす場合に備えた直接読み（列: 名前, …, s, 長さ）
    with open(dispog_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            c = line.split()
            if len(c) < 6:
                continue
            try:
                add(c[0], float(c[4]))
            except ValueError:
                pass
    return real, fake


def update_collimator_inserts(dispog_path, ring, length=None, guard=None,
                              enable=True, path=None, include_fake=False):
    """
    dispog のマーカー位置を読んで {ring}_wall_inserts.json の s_center を埋める。

    形状ライブラリに断面のあるコリメータだけを書き込み、無いものは一覧で報告する。
    既存行の length / guard は、引数で明示しない限りそのまま残す。
    """
    ring = ring.lower()
    p = Path(path) if path else (_find(f"{ring}_wall_inserts.json")
                                 or _CONFIG / f"{ring}_wall_inserts.json")
    doc = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    inserts = doc.setdefault("inserts", [])
    library = _load_library()

    # コリメータごとの length / guard。優先順位は
    #   collimator_params[コード] > コマンドラインの --length/--guard
    #   > 台帳に既にある値 > collimator_params._default > 0.010 / 0.30
    params = doc.get("collimator_params", {})
    dflt = params.get("_default", {})

    def pick(code, key, cli, builtin, row):
        if key in params.get(code, {}):
            return params[code][key]
        if cli is not None:
            return cli
        if key in row:
            return row[key]
        return dflt.get(key, builtin)

    real, fake = collimator_positions(dispog_path)
    pos = dict(real)
    if include_fake:
        pos.update(fake)
    by_name = {r.get("name"): r for r in inserts}
    added, updated, missing = [], [], []

    for code in sorted(pos):
        if code not in library:
            missing.append(code)
            continue
        row = by_name.get(code)
        if row is None:
            row = {"name": code, "shape": code}
            inserts.append(row)
            added.append(code)
        else:
            updated.append(code)
        row.pop("s", None)
        row["s_center"] = round(pos[code], 6)
        row["length"] = pick(code, "length", length, 0.010, row)
        row["guard"] = pick(code, "guard", guard, 0.30, row)
        if enable:
            row.pop("disabled", None)

    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"path": str(p), "added": added, "updated": updated, "missing": missing,
            "real": sorted(real), "fake": sorted(fake)}


def _ambient_at(sections, s):
    """自動生成された断面列のうち、位置 s の直前（無ければ直後）の shape_id。"""
    prev = None
    for ss, sid, _lab in sections:
        if ss <= s:
            prev = sid
        else:
            return prev if prev is not None else sid
    return prev


# --------------------------------------------------------------------------
# 断面形状はそのままで、パイプを水平（垂直）方向にずらす区間（シケインなど）
# --------------------------------------------------------------------------
#
# 台帳に "offset" を持つ差し込みを書くと、その区間の断面の r0 をずらす:
#
#   { "name": "LER chicane NRP",
#     "offset": { "points": [
#         {"element": "BP1NRP.1", "ds": -0.94031, "dx_mm": 111.0},
#         {"element": "BP1NRP.1", "ds": +0.94031, "dx_mm": 134.8},
#         {"s": 666.117, "dx_mm": 134.8}, ... ] } }
#
# * dx_mm / dy_mm は「基準軌道（reference orbit）から見たパイプ中心」の位置 [mm]。
#   +x はリング外側（Bmad の局所座標）。
# * 点の位置は "s" [m] で直接書くか、"element" ＋ "ds"（要素中心から [m]）で書く。
#   要素基準で書いておけば、ラティスが変わって磁石の s が動いてもパイプが追従する。
#   "from": "entrance" / "exit" で要素の入口・出口を基準にもできる。
# * 点と点の間は、パイプ中心を直線で結ぶ。Synrad3D は隣接断面の r0 を s 方向に線形
#   補間するので、基準軌道が直線の区間では、フランジ間をまっすぐ走る傾いたパイプが
#   そのまま再現される。
# * 区間の外ではずらさない。区間の端で dx が 0 でない場合は、その外側にずらさない
#   断面を置いて段差にする（遠くの断面まで延々と補間されるのを防ぐため）。


def _element_table(elements):
    """dispog の要素 → {名前: (入口 s, 長さ)}。先頭の '-' は外す。"""
    tab = {}
    for e in elements or []:
        name = str(e.name).lstrip("-")
        tab.setdefault(name, (float(e.s), float(e.length or 0.0)))
    return tab


def _point_s(p, elem):
    if "s" in p:
        return float(p["s"])
    name = p["element"].lstrip("-")
    if name not in elem:
        raise KeyError(f"要素 {p['element']} が dispog にありません")
    s0, L = elem[name]
    base = {"entrance": s0, "exit": s0 + L}.get(p.get("from", "center"), s0 + L / 2)
    return base + float(p.get("ds", 0.0))


def _shifted_shape(sid, dx_mm, dy_mm, library, auto_cache, warns):
    """sid を (dx, dy) [mm] だけずらした shape を作って登録し、その名前を返す。"""
    if abs(dx_mm) < 1e-6 and abs(dy_mm) < 1e-6:
        return sid
    base = auto_cache.get(sid) or library.get(sid) or _auto_shape(sid)
    if base is None:
        warns.append(f"{sid}: 形状が見つからないためずらせません")
        return sid
    if base.get("overlays") or base.get("subchamber"):
        warns.append(f"{sid}: サブチェンバを伴う断面はずらしていません（未対応）")
        return sid
    name = f"{sid}_x{dx_mm:+.2f}" + (f"_y{dy_mm:+.2f}" if abs(dy_mm) >= 1e-6 else "")
    if name not in auto_cache:
        sh = {k: v for k, v in base.items() if k not in ("_note", "_source")}
        r0 = base.get("r0", [0.0, 0.0])
        sh["r0"] = [round(r0[0] + dx_mm / 1000.0, 9), round(r0[1] + dy_mm / 1000.0, 9)]
        sh["_offset_of"] = sid
        auto_cache[name] = sh
    return name


def apply_offsets(sections, entries, library, auto_cache, elem):
    """offset 差し込みを断面列に適用する。戻り値 (断面列, メモ)。"""
    notes = []
    for ins in entries:
        name = ins.get("name", "offset")
        off = ins["offset"]
        sign = float(off.get("sign", 1.0))
        try:
            pts = sorted((_point_s(p, elem), sign * float(p.get("dx_mm", 0.0)),
                          sign * float(p.get("dy_mm", 0.0))) for p in off["points"])
        except (KeyError, ValueError) as e:
            notes.append(f"{name}: 読み込み失敗 ({e})")
            continue
        if len(pts) < 2:
            notes.append(f"{name}: 点が 2 個未満")
            continue
        s_lo, s_hi = pts[0][0], pts[-1][0]

        def at(s):
            for (s1, x1, y1), (s2, x2, y2) in zip(pts, pts[1:]):
                if s1 <= s <= s2:
                    f = 0.0 if s2 == s1 else (s - s1) / (s2 - s1)
                    return x1 + f * (x2 - x1), y1 + f * (y2 - y1)
            return None

        def ambient(s):
            """位置 s に本来ある断面（近いほうの既存断面の形）。"""
            prev = [r for r in sections if r[0] <= s]
            nxt = [r for r in sections if r[0] > s]
            cand = ([(s - prev[-1][0], prev[-1][1])] if prev else []) + \
                   ([(nxt[0][0] - s, nxt[0][1])] if nxt else [])
            return min(cand)[1] if cand else None

        warns = []
        out = []
        for s, sid, lab in sections:                  # 区間内の既存断面をずらす
            d = at(s) if s_lo - 1e-9 <= s <= s_hi + 1e-9 else None
            if d is None:
                out.append((s, sid, lab))
            else:
                out.append((s, _shifted_shape(sid, d[0], d[1], library, auto_cache, warns), lab))
        added = 0
        for s, dx, dy in pts:                          # 各点に断面を足す
            if any(abs(r[0] - s) < 1e-9 for r in sections):
                continue
            amb = ambient(s)
            if amb is None:
                continue
            out.append((s, _shifted_shape(amb, dx, dy, library, auto_cache, warns), name))
            added += 1
        for s_end, (dx, dy), step in ((s_lo, pts[0][1:], -1e-4), (s_hi, pts[-1][1:], 1e-4)):
            if abs(dx) >= 1e-6 or abs(dy) >= 1e-6:     # 端で 0 に戻らない → 外側に段差
                amb = ambient(s_end)
                if amb:
                    out.append((s_end + step, amb, f"{name}_edge"))
                    warns.append(f"s={s_end:.4f} で dx={dx:+.1f} mm のまま区間が終わるので段差にしました")
        sections = sorted(out, key=lambda r: r[0])
        notes.append(f"{name}: s={s_lo:.4f}..{s_hi:.4f}、{len(pts)} 点"
                     f"（dx 最大 {max(abs(p[1]) for p in pts):.1f} mm）")
        notes += [f"{name}: {w}" for w in dict.fromkeys(warns)]
    return sections, notes


def _find_config_file(name, base_dir):
    path = Path(name)
    if path.is_absolute():
        return path
    for d in _CONFIG_DIRS:
        if (d / path).exists():
            return d / path
    return base_dir / path


# wall の座標の説明（wall file の先頭に書く）。Shinku は "! up = -y" を読む
FRAME_LINES = [
    "! Coordinates: x, y, s [m] of the SAD lattice (right-handed), relative to the reference orbit.",
    "! Seen along +s with up at the top, +x points to the right (outside of the ring) and +y points down.",
    "! up = -y",
]


def _y_axis_of(data):
    """断面列ファイルの y の向き（"up" / "down"）。書かれていなければ None。"""
    t = str((data.get("settings") or {}).get("y_axis", ""))
    return "down" if "down" in t or "下向き" in t else "up" if "up" in t or "上向き" in t else None


def _expand_sections_files(inserts, base_dir, elements, notes):
    """
    {"sections_file": ...}（step_to_wall.py の出力）を、IP の上流側・下流側の 2 件の
    差し込みに展開する。ファイルの s は IP からの距離 [m]（負 = 上流）で、
    負の s は周長 C を足して s = C + s に置く。C は dispog から取る
    （"circumference" で上書き可）。
    """
    out = []
    for ins in inserts:
        if "sections_file" not in ins or ins.get("disabled"):
            out.append(ins)
            continue
        name = ins.get("name", "STEP")
        fname = ins["sections_file"]
        path = _find_config_file(fname, base_dir)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            notes.append(f"{name}: 読み込み失敗 ({e})")
            continue
        if _y_axis_of(data) == "up":          # 前の作り方の断面列など
            raise ValueError(f"{path}: +y が上向きの断面列です。wall は +y が下向き（SAD のラティスの"
                             "座標）なので使えません。作り直してください（README「座標と上下の向き」）")
        if ins.get("at_elements"):
            # 1 台分の相対の断面列（s = 中心からの距離）を、dispog の要素の位置（中心）に置く
            # （加速空洞など。rf_cavity_to_wall.py の出力）
            pats = ins["at_elements"]
            bdir = float(ins.get("beam_direction", 1))
            shapes = data.get("shapes", {})
            hits = [e for e in (elements or [])
                    if any(fnmatch.fnmatch(e.name.lstrip("-"), q) for q in pats)]
            seen = set()
            base = {k: v for k, v in ins.items()
                    if k not in ("sections_file", "at_elements", "beam_direction")}
            for e in hits:
                key = (e.name.lstrip("-"), round(float(e.s), 4))
                if key in seen:
                    continue
                seen.add(key)
                c0 = float(e.s) + 0.5 * float(e.length or 0.0)
                secs = []
                for rec in data.get("sections", []):
                    sh = dict(shapes[rec["shape"]]); sh.pop("_kind", None)
                    sh["_auto"] = f"STEP {data.get('source', '')}".strip()
                    secs.append((c0 + bdir * float(rec["s"]), rec["shape"], sh, name))
                out.append(dict(base, name=f"{name} {key[0]}", _secs=sorted(secs, key=lambda r: r[0])))
            notes.append(f"{name}: {data.get('source', path.name)} を {len(seen)} 台に配置"
                         f"（{', '.join(sorted(k[0] for k in seen))}）")
            continue
        if ins.get("at_ducts"):
            # ダクト 1 本分の断面列（z_mm = 下流端のフランジ面からの距離）を、名前の一致する
            # すべてのダクトに置く。両端の位置はフランジの一覧（LAST_FLANGES）から取り、
            # 図面と長さが少し違うときは全体を比例で合わせる（wiggler_ducts_to_wall.py の出力）
            duct = data["ducts"][ins["duct"]]
            bdir = float(ins.get("beam_direction", 1))
            base = {k: v for k, v in ins.items()
                    if k not in ("sections_file", "at_ducts", "duct", "beam_direction")}
            faces = sorted((f["s_m"], f["face"], f["duct"]) for f in LAST_FLANGES
                           if any(fnmatch.fnmatch(f["duct"], q) for q in ins["at_ducts"]))
            pairs = [(a[0], b[0], a[2]) for a, b in zip(faces, faces[1:])
                     if a[1] == "in" and b[1] == "out" and a[2] == b[2]]
            for s0, s1, dname in pairs:
                k = (s1 - s0) / float(duct["length_mm"])
                if abs(k * 1e3 - 1.0) > 0.01:
                    raise ValueError(f"{name}: {dname} の長さ {(s1 - s0) * 1e3:.0f} mm が断面列と合いません")
                secs = []
                for rec in duct["sections"]:
                    sid = rec["shape"]
                    sh = data["shapes"].get(sid)
                    sh = dict(sh, _auto=f"{path.name}") if sh else None
                    z = float(rec["z_mm"]) * k
                    secs.append((s0 + z if bdir < 0 else s1 - z, sid, sh, name))
                out.append(dict(base, name=f"{name} s={s0:.3f}", _secs=sorted(secs, key=lambda r: r[0])))
            notes.append(f"{name}: {path.name} の {ins['duct']} を {len(pairs)} 本に配置")
            continue
        circ = ins.get("circumference")
        if circ is None and elements:
            circ = max(float(e.s) + float(e.length or 0.0) for e in elements)
        if circ is None:
            notes.append(f"{name}: 周長が分からないので IP の上流側を置けません")
        shapes = data.get("shapes", {})
        down, up = [], []
        for rec in data.get("sections", []):
            sid = rec["shape"]
            sh = dict(shapes[sid])
            kind = sh.pop("_kind", "")
            sh["_auto"] = f"STEP {kind}".strip()
            s = float(rec["s"])
            if s >= 0:
                down.append((s, sid, sh, name))
                if s == 0 and circ is not None:          # IP の断面は周回の終わりにも置く
                    up.append((float(circ), sid, sh, name))
            elif circ is not None:
                up.append((float(circ) + s, sid, sh, name))
        # 端の断面をソレノイド区間の端（patch の位置）まで延ばす。patch の外側の座標系
        # （リングの基準軌道）と内側（IP を通る直線）は数 mm ずれているので、STEP の端と
        # 外側の断面を直接つなぐと、patch の手前でパイプが斜めに寄る形になる
        ext = ins.get("extend_to") or {}
        epos = {}
        for e in (elements or []):
            epos.setdefault(e.name.lstrip("-"), float(e.s))
        for side, lst, pick, ds in (("upstream", up, min, +1e-5), ("downstream", down, max, -1e-5)):
            ename = ext.get(side)
            if not ename or not lst:
                continue
            if ename not in epos:
                notes.append(f"{name}: extend_to の要素 {ename} が dispog にありません")
                continue
            end = pick(lst, key=lambda r: r[0])
            s_new = epos[ename] + ds
            if (side == "upstream" and s_new < end[0]) or (side == "downstream" and s_new > end[0]):
                lst.append((s_new, end[1], end[2], name))
                notes.append(f"{name}: {side} 端の断面 {end[1]} を {ename}（s={epos[ename]:.4f}）まで延長")
        base = {k: v for k, v in ins.items() if k not in ("sections_file", "extend_to")}
        if up:
            out.append(dict(base, name=f"{name} 上流", _secs=sorted(up, key=lambda r: r[0])))
        if down:
            out.append(dict(base, name=f"{name} 下流", _secs=sorted(down, key=lambda r: r[0])))
        notes.append(f"{name}: {data.get('source', path.name)} から "
                     f"{len(up) + len(down)} 断面（形状 {len(shapes)} 種）")
    return out


def apply_inserts(sections, inserts, library, auto_cache, placeholders, base_dir,
                  elements=None):
    """自動生成の断面列に insert を適用して返す。offset はほかの差し込みの後に適用する。"""
    notes = []
    inserts = _expand_sections_files(inserts, base_dir, elements, notes)
    offsets = [i for i in inserts if "offset" in i and not i.get("disabled")]
    for ins in inserts:
        if ins.get("disabled") or "offset" in ins:
            continue
        name = ins.get("name", ins.get("shape", "?"))
        try:
            secs, span = _insert_sections(ins, base_dir)
        except (OSError, KeyError, ValueError) as e:
            notes.append(f"{name}: 読み込み失敗 ({e})")
            continue
        if not secs:
            notes.append(f"{name}: 断面が 0 個")
            continue
        s0, s1 = span
        guard = float(ins.get("guard", 0.0))

        keep, bracket = [], []
        if ins.get("replace", True):
            lo, hi = s0 - guard, s1 + guard
            if guard > 0:
                a0, a1 = _ambient_at(sections, lo), _ambient_at(sections, hi)
                if a0: bracket.append((lo, a0, f"{name}_in"))
                if a1: bracket.append((hi, a1, f"{name}_out"))
            keep = [r for r in sections if not (lo <= r[0] <= hi)]
        else:
            keep = list(sections)

        for s, sid, sh, _lab in secs:
            if sh is not None:
                auto_cache.setdefault(sid, sh)
            else:
                _resolve_shape(sid, library, auto_cache, placeholders)
        for _s, sid, _lab in bracket:
            _resolve_shape(sid, library, auto_cache, placeholders)

        sections = sorted(keep + bracket + [(s, sid, lab) for s, sid, _sh, lab in secs],
                          key=lambda r: r[0])
        notes.append(f"{name}: s={s0:.4f}..{s1:.4f} に {len(secs)} 断面")
    if offsets:
        sections, more = apply_offsets(sections, offsets, library, auto_cache,
                                       _element_table(elements))
        notes += more
    return sections, notes


# --------------------------------------------------------------------------
# ダクト両端への断面配置（Component の並びと長さからフランジ位置を求める）
# --------------------------------------------------------------------------
#
# 要素ごとに断面を 1 つ置くと、断面が変わる場所で Synrad3D が要素間の数 m を直線で
# 補間してしまい、実機にない長い「斜めのつなぎ」になる。実機の断面変化はテーパー
# ダクトの中かフランジの段なので、各ダクトの入口・出口（フランジ位置）に断面を置く。
#
# フランジ位置は、AutoCAD 図面のダクトブロックの位置があればそれを使う（差し込み台帳の
# plan_profile の duct_positions。plan_<RING>.json の blocks）。名前で Component の行と
# 対応づけ、図面にあるダクトは図面の両端に置き、それをアンカーにして残りを下の 2. と同じ
# 方法で並べる。図面が無い・使わない場合は次のように決める
# （Duct_Table にダクト単体の s は無いため）:
#   1. 磁石に入っているダクト（Component の Mag Name が dispog にあるもの）を
#      「磁石中心にダクト中心を合わせて」置く。これをアンカーとする。
#   2. アンカーとアンカーの間にある磁石外のダクト（直線部・テーパー・GV など）は、
#      Component の順にダクト長どおり並べ、余りをつなぎ目（ベローズ）に等分する。
#      自然長 200 mm 前後のベローズが伸び縮みして吸収する、という実機の考え方と同じ。
#   3. 余りが負（ダクトが入りきらない）のときはベローズ 0 とし、ダクト長を比例で
#      縮める。磁石ダクト同士が直接重なるときは中点をフランジとする。
# テーパーコード（A-B）は入口に A、出口に B を置く。Duct_Type の表記が s の向きと
# 逆のダクトもあるので、前後のダクトの断面とつながる向きに自動で反転する。
# ベローズ（つなぎ目、約 0.2 m）の区間は前後の断面を直線補間する。

_RE_LEN4 = re.compile(r"(\d{4})")


def _duct_length_mm(row, duct):
    try:
        v = float(row.get("Duct length") or 0)
    except (TypeError, ValueError):
        v = 0.0
    if v > 0:
        return v
    m = _RE_LEN4.search(duct or "")          # 長さ欄が空 → 名前の 4 桁（DSA1187aP → 1187）
    return float(m.group(1)) if m else 0.0


def _norm_duct(name):
    name = str(name or "")
    return (name[:-3] if name.endswith("_Or") else name).lower()


def _match_blocks(rows, blocks, len_tol=0.02, max_dl=0.3):
    """Component の行と AutoCAD 図面のダクトブロック（plan_<RING>.json の "blocks"）を
    名前で対応づける。同じ名前の行とブロックが同じ数なら s の順に、違えば 1 回目の配置
    （Component からの推定）に最も近いものと組にする（3 m 以内）。
    戻り値 {行番号: (s_in, s_out, 方法)}。方法は "ends"（ブロックの両端をそのまま使う。
    長さの差 ≤ len_tol）か "center"（長さが違うのでブロックの中心に Component の長さで置く。
    差 ≤ max_dl）。差がそれより大きいものは使わない。"""
    from collections import defaultdict
    byname = defaultdict(list)
    for b in blocks:
        byname[_norm_duct(b["name"])].append(b)
    rowsby = defaultdict(list)
    for i, r in enumerate(rows):
        if r["duct"] and r.get("s_in") is not None:
            rowsby[_norm_duct(r["duct"])].append(i)
    pairs = {}
    for n, idx in rowsby.items():
        bl = sorted(byname.get(n, []), key=lambda b: b["s_lo"])
        if not bl:
            continue
        idx = sorted(idx, key=lambda i: rows[i]["s_in"])
        if len(bl) == len(idx):
            for i, b in zip(idx, bl):
                pairs[i] = b
        else:
            used = set()
            for i in idx:
                c = (rows[i]["s_in"] + rows[i]["s_out"]) / 2
                cand = [(abs((b["s_lo"] + b["s_hi"]) / 2 - c), k) for k, b in enumerate(bl)
                        if k not in used]
                if cand:
                    d, k = min(cand)
                    if d < 3.0:
                        pairs[i] = bl[k]; used.add(k)
    out = {}
    for i, b in pairs.items():
        L, Lb = rows[i]["L"], b["s_hi"] - b["s_lo"]
        if L <= 0 or abs(Lb - L) <= len_tol:
            out[i] = (b["s_lo"], b["s_hi"], "ends")
        elif abs(Lb - L) <= max_dl:
            c = (b["s_lo"] + b["s_hi"]) / 2
            out[i] = (c - L / 2, c + L / 2, "center")
    return out


def _monotone_anchors(anchor_pos, weight, circ):
    """行の順（＝ s の順）に s が増えていくように、矛盾するアンカーを除く
    （重み付きの最長増加部分列。図面の位置の方を磁石の推定より重く見る）。"""
    idx = sorted(anchor_pos)
    if not idx:
        return {}
    cs, off, prev = [], 0.0, None
    for i in idx:
        c = (anchor_pos[i][0] + anchor_pos[i][1]) / 2 + off
        if prev is not None and c < prev - circ / 2:
            off += circ; c += circ
        cs.append(c); prev = c
    n = len(idx)
    best = [weight[i] for i in idx]; back = [-1] * n
    # 区間ごとに順に見る O(n^2)。n ~ 1000 なので十分
    for k in range(n):
        for j in range(max(0, k - 60), k):
            if cs[j] <= cs[k] + 1e-6 and best[j] + weight[idx[k]] > best[k]:
                best[k] = best[j] + weight[idx[k]]; back[k] = j
    k = max(range(n), key=lambda q: best[q])
    keep = set()
    while k >= 0:
        keep.add(idx[k]); k = back[k]
    return {i: anchor_pos[i] for i in idx if i in keep}


def _fill_between(rows, anchors, circ):
    """アンカーの間の行を Component の順に長さどおり並べ、余りをつなぎ目に等分する。"""
    n = len(rows)
    joints, squeezed, overlaps = [], [], []
    for k, a in enumerate(anchors):
        b = anchors[(k + 1) % len(anchors)]
        wrap = b <= a
        free = list(range(a + 1, n)) + list(range(0, b)) if wrap else list(range(a + 1, b))
        end_a = rows[a]["s_out"]
        start_b = rows[b]["s_in"] + (circ if wrap else 0.0)
        gap = start_b - end_a
        lf = sum(rows[i]["L"] for i in free)
        j = (gap - lf) / (len(free) + 1)
        scale = 1.0
        if not free and gap < 0:
            mid = (end_a + start_b) / 2
            rows[a]["s_out"] = mid
            rows[b]["s_in"] = mid - (circ if wrap else 0.0)
            overlaps.append((rows[a]["mag"] or rows[a]["duct"], rows[b]["mag"] or rows[b]["duct"],
                             -gap))
            continue
        if j < 0:
            squeezed.append((rows[a]["mag"] or rows[a]["duct"], rows[b]["mag"] or rows[b]["duct"], j))
            j, scale = 0.0, (max(gap, 0.0) / lf if lf > 0 else 0.0)
        joints.append(j)
        s = end_a
        for i in free:
            s += j
            rows[i]["s_in"] = s
            s += rows[i]["L"] * scale
            rows[i]["s_out"] = s
    return joints, squeezed, overlaps


def duct_layout(elements, component, blocks=None, duct_ends=None):
    """Component の各行に s_in / s_out [m] を付けて返す。戻り値 (rows, 統計)。

    blocks（plan_<RING>.json の "blocks"、AutoCAD 図面のダクトブロックの s 範囲）を
    渡すと、図面にあるダクトは図面の位置（両端＝フランジ面）に置き、それをアンカーに
    して残りのダクトを並べる。

    duct_ends（差し込み台帳）は両端の位置を直に指定する {ダクト名: {"s_in", "s_out", …}}
    （IP からの s [m]、上流側は負）。図面のブロックや Component の長さより優先する。"""
    pos = {}
    for e in elements:
        pos.setdefault(e.name.lstrip("-"), (float(e.s), float(e.length or 0.0)))
    circ = max(float(e.s) + float(e.length or 0.0) for e in elements)

    rows = []
    for r in component:
        duct = str(r.get("Duct Name", "") or "").strip()
        if duct.startswith("("):              # (DIPaP) は他行の参照。実体ではない
            continue
        mag = str(r.get("Mag Name", "") or "").strip()
        rows.append({"duct": duct, "mag": mag,
                     "L": _duct_length_mm(r, duct) / 1000.0, "comp": r})
    mag_pos = {}
    for i, r in enumerate(rows):
        if r["duct"] and r["mag"] in pos:
            s, l = pos[r["mag"]]
            c = s + l / 2.0
            mag_pos[i] = (c - r["L"] / 2, c + r["L"] / 2)
    fixed = {}
    for name, q in (duct_ends or {}).items():
        idx = [i for i, r in enumerate(rows) if r["duct"] == name]
        if len(idx) != 1:
            raise ValueError(f"duct_ends: {name} が Component に {len(idx)} 行あります（1 行だけのダクトに使う）")
        a, b = float(q["s_in"]), float(q["s_out"])
        if not a < b:
            raise ValueError(f"duct_ends: s_in < s_out にしてください: {name}")
        if b <= 0:                            # IP の上流。IP をまたぐダクトは s_in を負のまま並べる
            a += circ; b += circ
        fixed[idx[0]] = (a, b)
        rows[idx[0]]["L"] = b - a
        rows[idx[0]]["ends"] = q
    mag_pos.update(fixed)
    if not mag_pos:
        raise ValueError("Component の磁石が dispog に 1 つもありません")

    def place(anchor_pos):
        for r in rows:
            r.pop("s_in", None); r.pop("s_out", None)
        for i, (a, b) in anchor_pos.items():
            rows[i]["s_in"], rows[i]["s_out"] = a, b
        res = _fill_between(rows, sorted(anchor_pos), circ)
        for r in rows:                        # 周回をまたいだ分を 0..C に戻す
            for key in ("s_in", "s_out"):
                if r.get(key) is not None and r[key] >= circ:
                    r[key] -= circ
                elif r.get(key) is not None and r[key] < 0 and "ends" in r:
                    r[key] += circ
        return res

    joints, squeezed, overlaps = place(dict(mag_pos))
    plan = {}
    if blocks:
        m = _match_blocks(rows, blocks)
        plan = {i: (a, b) for i, (a, b, _how) in m.items() if i not in fixed}
        anchor_pos = dict(mag_pos); anchor_pos.update(plan)
        weight = {i: (100 if i in fixed else 3 if i in plan else 1) for i in anchor_pos}
        anchor_pos = _monotone_anchors(anchor_pos, weight, circ)
        n_center = sum(1 for i, v in m.items() if v[2] == "center" and i in plan and i in anchor_pos)
        n_drop = sum(1 for i in plan if i not in anchor_pos)
        plan = {i: v for i, v in plan.items() if i in anchor_pos}
        joints, squeezed, overlaps = place(anchor_pos)
    js = sorted(joints)
    stats = {"rows": len(rows), "anchors": len(mag_pos), "circ": circ,
             "joint_median": js[len(js) // 2] if js else 0.0,
             "squeezed": squeezed, "overlaps": overlaps,
             "plan": len(plan), "plan_center": n_center if blocks else 0,
             "plan_dropped": n_drop if blocks else 0}
    return rows, stats


def _orient_tapers(items):
    """items: [(row, parts)]。前後の断面とつながる向きに 2 断面テーパーを反転する。"""
    flipped = []
    for _ in range(2):                        # 隣もテーパーの場合に備えて 2 周
        for k, (row, parts) in enumerate(items):
            if len(parts) != 2 or parts[0] == parts[1]:
                continue
            prev = items[k - 1][1][-1] if k > 0 else None
            nxt = items[k + 1][1][0] if k + 1 < len(items) else None
            fwd = (prev == parts[0]) + (nxt == parts[1])
            rev = (prev == parts[1]) + (nxt == parts[0])
            if rev > fwd:
                items[k] = (row, parts[::-1])
                if row["duct"] not in flipped:
                    flipped.append(row["duct"])
    return items, flipped


# --------------------------------------------------------------------------
# フランジ（ダクト端のガスケット）の一覧
# --------------------------------------------------------------------------

LAST_FLANGES: list = []      # 直近の build_sections でのダクト端（ガスケット）の一覧

# 断面コード（ダクト端）→ フランジの種類。MO = MO フランジ（シール部がビームから見て凸）、
# HF = ヘリコフレックス（どちらかといえば凹）。KEKB 時代のパイプはヘリコフレックスで、
# SuperKEKB で新しく作ったパイプも、ヘリコフレックスの区間では KEKB と同じ断面で作られて
# いる（Duct_Table で KEKB のダクトとつながる記入のないダクトの端は、すべて KEKB 系の断面）。
FLANGE_HF_CODES = {"104x50", "65x48", "f150", "f94", "f64", "f104", "f110", "76x48",
                   "60x40", "122x50", "f34"}
FLANGE_MO_CODES = {"f90", "f80"}


def flange_kind(code):
    """断面コード 1 つ → "MO" / "HF" / None（わからない）。"""
    c = re.sub(r"\(.*?\)", "", str(code or "")).strip()
    c = re.sub(r"_(Al|Cu|Ar|St|Wi|Sp|mx|Al_Cu)\b.*$", "", c) if "x" in c else c
    if not c or c == "-":
        return None
    if re.search(r"x(220|190)", c):          # アンテチェンバ付き（f90x220、f80x220、f50x190 …）
        return "MO"
    base = re.split(r"[_(]", c)[0]
    if base in FLANGE_MO_CODES:
        return "MO"
    if base in FLANGE_HF_CODES:
        return "HF"
    return None


def _is_kekb(comp):
    """Duct_Table の「ダクトベーキング」「ダクト設置日」に KEKB とあるダクト。"""
    comp = comp or {}
    return any("KEKB" in str(comp.get(k, "") or "") for k in
               ("ダクトベーキング", "ダクト設置日", "Duct Baked", "Duct Installed"))


def _bellows_kind(comp):
    b = str((comp or {}).get("Bellows-type", "") or "").strip().strip("()")
    b = re.sub(r"\(\d+\)\)?$", "", b)            # 長さ (200) を落とす
    if not b or b == "-":
        return None, ""
    b = b.split("-")[0] if not re.search(r"x(220|190)", b) else b
    return flange_kind(b), str((comp or {}).get("Bellows-type", "")).strip()


def _gv_name(text, s_mid):
    """Component の GV 列 → 名前（D01_L2 など。名前の無い RF 部のものは GV(RF)@s）。"""
    t = str(text or "").strip()
    m = re.match(r"(D\d\d_[LH]\d+)", t)
    if m:
        return "GV-" + m.group(1)
    if t.lower().startswith("stopper"):
        return f"Stopper@{s_mid:.1f}"
    return f"GV(RF)@{s_mid:.1f}" if "RF" in t else f"GV@{s_mid:.1f}"


def _gv_code(text):
    """GV 列の断面（f80、f90x220A、104x50、f150 …）。"""
    for tok in re.split(r"\s+", re.sub(r"\(.*?\)", " ", str(text or ""))):
        if flange_kind(tok.rstrip("A")):
            return tok
    return ""


def _flange_list(units, circ, overrides=None, extra=None):
    """ダクト端・ゲートバルブ端ごとのフランジ（ガスケット）の一覧。units: [(row, parts)]
    （Component の順。ゲートバルブ・ストッパの行は parts = None）。

    種類は 1. そのダクトに KEKB の記入があれば（ゲートバルブは「GV設置日」が KEKB なら）
    ヘリコフレックス、2. なければその端の断面コード（テーパーは両端で別。ゲートバルブは
    GV 列の断面）から、3. それでも決まらないゲートバルブは、つなぎ目の向かいの端と同じ。
    向かいの端、Component の行のベローズの型と食い違えば check に書く。"""
    ends = []
    for k, (r, parts) in enumerate(units):
        comp = r.get("comp")
        if parts is None:                     # ゲートバルブ・ストッパ（長さは Component）
            gtxt = (comp or {}).get("GV", "")
            code = _gv_code(gtxt)
            kekb = "KEKB" in str((comp or {}).get("GV設置日", "") or "")
            name = _gv_name(gtxt, 0.5 * (r["s_in"] + r["s_out"]) % circ)
            for face, s_ in (("in", r["s_in"]), ("out", r["s_out"])):
                kind = "HF" if kekb else flange_kind(code.rstrip("A")) if code else None
                ends.append({"s_m": round(s_ % circ, 5), "flange": kind or "?", "face": face,
                             "duct": name, "end_section": code or str(gtxt).strip(),
                             "duct_KEKB": "yes" if kekb else "",
                             "evidence": ("GV設置日 KEKB" if kekb else f"GV の断面 {code}" if kind
                                          else "GV の断面が書かれていない"),
                             "_k": k, "_bel": _bellows_kind(comp), "_gv": True})
            continue
        kekb = _is_kekb(comp)
        for face, code, s_ in (("in", parts[0], r["s_in"]), ("out", parts[-1], r["s_out"])):
            kind = "HF" if kekb else flange_kind(code)
            ends.append({"s_m": round(s_ % circ, 5), "flange": kind or "?", "face": face,
                         "duct": r["duct"], "end_section": code,
                         "duct_KEKB": "yes" if kekb else "",
                         "evidence": "KEKB" if kekb else (f"断面 {code}" if kind else "断面から決まらない"),
                         "_k": k, "_bel": _bellows_kind(comp)})
            q = r.get("ends")                 # 位置を指定したダクト（種類・断面も指定できる）
            if q:
                e = ends[-1]
                e["flange"] = q.get("flange", e["flange"])
                e["end_section"] = q.get(f"section_{face}", code)
                e["evidence"] = "指定（差し込み台帳 duct_ends）" + (f": {q['note']}" if q.get("note") else "")
    # 差し込み台帳の flange_overrides（"<ダクト名 or GV-…>_<in|out>": "MO" / "HF"）で指定した端
    for e in ends:
        v = (overrides or {}).get(f"{e['duct']}_{e['face']}")
        if v in ("MO", "HF"):
            e["flange"], e["evidence"] = v, "指定（差し込み台帳 flange_overrides）"
    # 種類の書かれていないゲートバルブは、つなぎ目の向かいの端に合わせる
    for i, e in enumerate(ends):
        if e.get("_gv") and e["flange"] == "?":
            j = i + 1 if e["face"] == "out" else i - 1
            if 0 <= j < len(ends) and ends[j]["flange"] != "?":
                e["flange"] = ends[j]["flange"]
                e["evidence"] = "GV の断面が書かれていない。向かいの端から"
    # つなぎ目の向かい（前のダクトの出口と次のダクトの入口）とベローズで照合
    for i, e in enumerate(ends):
        j = i + 1 if e["face"] == "out" else i - 1
        o = ends[j] if 0 <= j < len(ends) and ends[j]["face"] != e["face"] else None
        e["neighbor"] = f"{o['duct']}_{o['face']}" if o else ""
        e["neighbor_flange"] = o["flange"] if o else ""
        # Component の行のベローズの型は、その行の上流側（s の小さい側）のつなぎ目のもの
        # （下流側と見るより向かいの端とよく合う。LER 1126/1126、HER 1039/1040）
        bk, bname = e["_bel"] if e["face"] == "in" else (ends[i + 1]["_bel"] if i + 1 < len(ends) else (None, ""))
        e["bellows_type"] = bname
        chk = []
        if o and e["flange"] != "?" and o["flange"] != "?" and o["flange"] != e["flange"]:
            chk.append(f"向かいの端が {o['flange']}")
        if bk and e["flange"] != "?" and bk != e["flange"]:
            chk.append(f"ベローズの型が {bk}")
        if e["flange"] == "?":
            chk.append("種類不明")
        e["check"] = "; ".join(chk)
    for e in ends:
        e.pop("_k"); e.pop("_bel"); e.pop("_gv", None)
        e["wall_marker"] = ""
    return ends + [_extra_joint(q, circ, ends[0].keys()) for q in extra or []] if ends else ends


def _extra_joint(q, circ, columns):
    """差し込み台帳の extra_joints の 1 件を、フランジの一覧の 1 行にする（コリメータの
    ブロックの中など、ダクトの並びからは出ないつなぎ目。s = ガスケットの中央 [m]）。"""
    for k in ("s", "flange", "face", "duct"):
        if k not in q:
            raise ValueError(f"extra_joints: {k} がありません: {q}")
    if q["flange"] not in ("MO", "HF") or q["face"] not in ("in", "out"):
        raise ValueError(f"extra_joints: flange は MO / HF、face は in / out: {q}")
    row = {c: str(q.get(c, "")) for c in columns}
    row["s_m"] = round(float(q["s"]) % circ, 5)
    row["evidence"] = "指定（差し込み台帳 extra_joints）" + (f": {q['note']}" if q.get("note") else "")
    return row


def duct_end_sections(elements, component, ducttype, library, auto_cache, placeholders,
                      overrides=None, blocks=None, wing_minus=None, flange_overrides=None,
                      extra_joints=None, duct_ends=None):
    """各ダクトの入口・出口に断面を置いた (s, sid, label) の列とメモを返す。

    overrides: {ダクト名: 断面コード or null}。Duct_Type の断面コードを wall file 用に
    差し替える（null は「断面を置かない＝前後のダクトから補間」）。
    """
    overrides = overrides or {}
    rows, st = duct_layout(elements, component, blocks, duct_ends)
    items, overridden = [], []
    for r in rows:
        if not r["duct"] or r.get("s_in") is None:
            continue                          # GV・ストッパ行は断面なし（前後を補間）
        name = r["duct"]
        if name in overrides:
            code = overrides[name] or ""
            overridden.append(f"{name}→{code or '補間'}")
        else:
            code = _cross_section(name, ducttype) or _cross_section(
                re.sub(r"\(.*\)$", "", name), ducttype)
        if not code or code == "-":
            continue
        items.append((r, _split_taper(code, library)))
    items, flipped = _orient_tapers(items)
    global LAST_FLANGES
    parts_of = {id(r): parts for r, parts in items}
    units = []
    for r in rows:
        if id(r) in parts_of:
            units.append((r, parts_of[id(r)]))
        elif (not r["duct"] and r.get("s_in") is not None
              and str((r.get("comp") or {}).get("GV", "") or "").strip() not in ("", "-")):
            units.append((r, None))           # ゲートバルブ・ストッパ（両端にフランジ）
    LAST_FLANGES = _flange_list(units, st["circ"], flange_overrides, extra_joints)

    out = []
    wing_flipped: list = []
    for r, parts in items:
        s0, s1 = r["s_in"], r["s_out"]
        if s1 < s0:                           # 周回の継ぎ目をまたぐダクト
            s1 += st["circ"]
        n = len(parts)
        sids = [_resolve_shape(p, library, auto_cache, placeholders) for p in parts]
        if wing_minus and wing_minus.minus(r["duct"], r["s_in"], r["s_out"], parts, st["circ"]):
            # アンテチェンバを −x 側へ（左右反転した形状）
            for i, (p, sid) in enumerate(zip(parts, sids)):
                if "_Ar" in p and sid in auto_cache and not auto_cache[sid].get("_placeholder"):
                    mid = sid + "_mx"
                    if mid not in auto_cache:
                        auto_cache[mid] = _mirror_x(auto_cache[sid])
                    sids[i] = mid
            wing_flipped.append(r["duct"])
        if n == 1:
            pts = [(s0, sids[0], f"{r['duct']}_in"), (s1, sids[0], f"{r['duct']}_out")]
        else:
            pts = [(s0 + (s1 - s0) * i / (n - 1), sid,
                    r["duct"] + ("_in" if i == 0 else "_out" if i == n - 1 else f"_{i}"))
                   for i, sid in enumerate(sids)]
        for s, sid, lab in pts:
            out.append((s - st["circ"] if s >= st["circ"] else s, sid, lab))
    out.sort(key=lambda t: t[0])

    notes = [f"ダクト両端配置: Component {st['rows']} 行、アンカー（磁石ダクト）"
             f"{st['anchors']} 本、つなぎ目の中央値 {st['joint_median'] * 1000:.0f} mm"]
    if blocks:
        notes.append(f"ダクトの位置を AutoCAD 図面から: {st['plan']} 本"
                     f"（長さが違い中心で合わせた {st['plan_center']} 本、順序が矛盾して使わなかった "
                     f"{st['plan_dropped']} 本）。残りは Component からの推定")
    if st["squeezed"]:
        notes.append(f"ダクトが入りきらず縮めた区間 {len(st['squeezed'])} か所: " + ", ".join(
            f"{a}–{b}" for a, b, _ in st["squeezed"][:8]) + (" …" if len(st["squeezed"]) > 8 else ""))
    if st["overlaps"]:
        notes.append(f"磁石ダクト同士が重なり中点で接続 {len(st['overlaps'])} か所"
                     f"（最大 {max(o[2] for o in st['overlaps']) * 1000:.0f} mm）")
    if flipped:
        notes.append("前後とつながるようにテーパーの向きを反転: " + ", ".join(flipped))
    if overridden:
        notes.append("duct_cross_section で差し替え: " + ", ".join(overridden))
    if wing_flipped:
        notes.append(f"アンテチェンバを −x 側（リング内側）に置いたダクト {len(wing_flipped)} 本: "
                     + ", ".join(wing_flipped[:6]) + (" …" if len(wing_flipped) > 6 else ""))
    return out, notes


# --------------------------------------------------------------------------
# 断面列の構築
# --------------------------------------------------------------------------


LAST_PLAN_REPORT: list = []   # 直近の build_sections で plan_profile が反映した区間


def insert_spans(inserts, elements):
    """差し込み台帳の各行が占める s 範囲 [(s0, s1, 名前)]（guard を含む）。
    AutoCAD 平面図の内壁をこの範囲に使わないために使う。"""
    spans = []
    for ins in _expand_sections_files(inserts, _CONFIG, elements, []):
        if ins.get("disabled"):
            continue
        name = ins.get("name", ins.get("shape", "?"))
        if "offset" in ins:
            et = _element_table(elements)
            try:
                ss = [_point_s(p, et) for p in ins["offset"]["points"]]
            except KeyError:
                continue
            g = float(ins.get("guard", 0.3))
            spans.append((min(ss) - g, max(ss) + g, name))
            continue
        try:
            _secs, span = _insert_sections(ins, _CONFIG)
        except (OSError, KeyError, ValueError):
            continue
        if not span:
            continue
        g = float(ins.get("guard", 0.0))
        spans.append((span[0] - g, span[1] + g, name))
    return spans


def _flange_markers(sections, flanges, library, auto_cache, tol=2e-5):
    """ダクト端（ガスケット）の s に、名前 "FLG-<種類> <ダクト>_<in/out>" の断面を置く。

    形はその s の壁のまま（synrad3d の結果は変わらない）:
    - その s に断面があれば名前だけ付け替える
    - 前後の断面が同じ形なら、その形の断面を足す
    - 前後で形が違えば、Synrad3D と同じ r(θ) の線形補間で作った形の断面を足す
      （頂点の間引き 0.03 mm 以内。r0 のある形・サブチェンバのある形の間では置かない）"""
    import bisect
    import plan_profile as _pp
    shp = lambda sid: auto_cache.get(sid) or library.get(sid) or {}
    ss = [t[0] for t in sections]
    new = list(sections)
    adds = []
    n = {"renamed": 0, "copied": 0, "interpolated": 0, "skipped": 0}
    for f in flanges:
        s = f["s_m"]
        name = f"FLG-{f['flange']} {f['duct']}_{f['face']}"
        i = bisect.bisect_right(ss, s) - 1
        if i < 0 or i + 1 >= len(sections):
            f["wall_marker"] = "なし（wall の端）"; n["skipped"] += 1; continue
        if abs(ss[i] - s) <= tol or abs(ss[i + 1] - s) <= tol:
            k = i if abs(ss[i] - s) <= tol else i + 1
            sk, sid, lab = new[k]
            new[k] = (sk, sid, name if not str(lab).startswith("FLG-") else f"{lab} / {name}")
            f["wall_marker"] = "名前を付け替え"; n["renamed"] += 1; continue
        a, b = sections[i][1], sections[i + 1][1]
        A, B = shp(a), shp(b)
        if a == b:
            adds.append((s, a, name)); f["wall_marker"] = "同じ形の断面を追加"; n["copied"] += 1; continue
        bad = lambda q: (not q or q.get("_placeholder") or q.get("overlays") or q.get("absolute_vertices")
                         or any(abs(x) > 0 for x in q.get("r0", [0, 0])))
        if bad(A) or bad(B):
            f["wall_marker"] = "なし（前後の形が補間できない）"; n["skipped"] += 1; continue
        t = (s - ss[i]) / (ss[i + 1] - ss[i])
        P = _pp._interp_poly(np.array(_shape_polygon(A)), np.array(_shape_polygon(B)), t)
        v, sym = _pp.poly_to_shape(P)
        sh = {"v": v, "_auto": f"flange marker, {t:.3f} between {a} and {b}"}
        if validate_shape(sh):
            f["wall_marker"] = "なし（補間した形が頂点規則に合わない）"; n["skipped"] += 1; continue
        import hashlib
        sid = "FL_" + hashlib.sha1(repr(v).encode()).hexdigest()[:8]
        auto_cache[sid] = sh
        adds.append((s, sid, name)); f["wall_marker"] = "補間した形の断面を追加"; n["interpolated"] += 1
    # 同じ s の目印は 2 つまでにし、3 つ目からは名前をまとめる（長さ 0 に縮めたダクトなど）。
    # Synrad3D は同じ s の断面が 3 つ並ぶと読めない
    merged: list = []
    for t in sorted(adds, key=lambda t: t[0]):
        if len(merged) > 1 and abs(merged[-2][0] - t[0]) < 1e-9 and merged[-1][1] == t[1]:
            merged[-1] = (t[0], t[1], f"{merged[-1][2]} / {t[2]}")
        else:
            merged.append(t)
    new += merged
    new.sort(key=lambda t: t[0])
    note = (f"フランジ（ダクト端）の目印 {len(flanges)} 個: 名前の付け替え {n['renamed']}、同じ形の断面を追加 "
            f"{n['copied']}、補間した形を追加 {n['interpolated']}、置けなかった {n['skipped']}"
            f"（MO {sum(f['flange'] == 'MO' for f in flanges)}、ヘリコフレックス "
            f"{sum(f['flange'] == 'HF' for f in flanges)}、不明 {sum(f['flange'] == '?' for f in flanges)}、"
            f"要確認 {sum(bool(f['check']) for f in flanges)}）")
    return new, note


def build_sections(dispog_path: str, ring: str, placement: str = "duct"):
    """(s, shape_id) の列と、使用した shape_def 辞書、未定義コード集合を返す。

    placement="duct"（既定）: Component のダクト両端（フランジ位置）に断面を置く。
    placement="element"     : 旧方式。要素の入口 s に断面を 1 つ置く。
    """
    elements = sk.parse_dispog(dispog_path)
    _d = _load(f"{ring.lower()}_ducts.json", None)
    if _d is not None:
        by_element = {k: [b[:-3] if b.endswith("_Or") else b for b in v]
                      for k, v in _d.items()}
    else:
        by_element = _load(f"{ring.lower()}_duct_by_element.json", {})
    ducttype = _load(f"{ring.lower()}_ducttype.json", {})
    library = _load_library()

    auto_cache: dict = {}
    placeholders: set = set()
    raw: list[tuple[float, str, str]] = []  # (s, shape_id, &place のラベル)
    layout_notes: list[str] = []

    component = _load(f"{ring.lower()}_component.json", None) if placement == "duct" else None
    if placement == "duct" and component is None:
        layout_notes.append(f"{ring.lower()}_component.json が無いので要素ごとの配置に戻しました")
    ins_cfg = _load(f"{ring.lower()}_wall_inserts.json", {}) or {}
    if component is not None:
        overrides = {k: v for k, v in (ins_cfg.get("duct_cross_section") or {}).items()
                     if not k.startswith("_")}
        blocks = None
        pdata = None
        pp_cfg = ins_cfg.get("plan_profile") or {}
        if not pp_cfg.get("disabled") and pp_cfg.get("file"):
            try:
                pdata = json.loads(_find_config_file(pp_cfg["file"], _CONFIG)
                                   .read_text(encoding="utf-8"))
            except (OSError, ValueError, KeyError):
                pdata = None
        if pp_cfg.get("duct_positions") and pdata:
            blocks = pdata.get("blocks") or None
        wing_minus = None
        wing_spans = []
        ac_cfg = ins_cfg.get("antechamber_side") or {}
        if pdata and not ac_cfg.get("disabled"):
            wing_minus, _why, _phys = antechamber_sides(elements, ring, pdata, ducttype, ac_cfg)
            wing_minus = _WingSide(wing_minus, set(_why), _phys)
            for k, v in (ac_cfg.get("force") or {}).items():     # 手で指定（"+" / "-"）
                (wing_minus.add if v == "-" else wing_minus.discard)(k)
        raw, layout_notes = duct_end_sections(elements, component, ducttype, library,
                                              auto_cache, placeholders, overrides, blocks,
                                              wing_minus,
                                              {k: v for k, v in (ins_cfg.get("flange_overrides") or {}).items()
                                               if not k.startswith("_")},
                                              ins_cfg.get("extra_joints"),
                                              {k: v for k, v in (ins_cfg.get("duct_ends") or {}).items()
                                               if not k.startswith("_")})
        # 左右反転したダクトの s 範囲（差し込みの断面をそろえるため）
        _ins = {}
        for s_, sid_, lab_ in raw:
            if sid_.endswith("_mx"):
                d_ = re.sub(r"_(in|out|\d+)$", "", lab_)
                a_, b_ = _ins.get(d_, (s_, s_))
                _ins[d_] = (min(a_, s_), max(b_, s_))
        wing_spans = list(_ins.values())

    for el in ([] if component is not None else sorted(elements, key=lambda e: e.s)):
        ducts = by_element.get(el.name) or by_element.get(el.name.lstrip("-"))
        if not ducts:
            continue
        # 主ビームパイプ（断面が定義されている最初のダクト）の断面コード
        code = ""
        for d in ducts:
            cs = _cross_section(d, ducttype)
            if cs and cs != "-":
                code = cs
                break
        if not code:
            continue

        parts = _split_taper(code, library)
        if len(parts) == 1:
            sid = _resolve_shape(parts[0], library, auto_cache, placeholders)
            raw.append((el.s, sid, el.name))
        else:                               # テーパー: 要素長で前後に振り分け
            n = len(parts)
            length = el.length or 0.0
            for i, p in enumerate(parts):
                sid = _resolve_shape(p, library, auto_cache, placeholders)
                s = el.s + (length * i / (n - 1) if length else i * 1e-4)
                raw.append((s, sid, el.name))

    raw.sort(key=lambda t: t[0])

    # 連続同一断面は区間端のみ残す（補間で内部は一定になる）
    sections: list[tuple[float, str, str]] = []
    for i, (s, sid, lab) in enumerate(raw):
        prev = raw[i - 1][1] if i > 0 else None
        nxt = raw[i + 1][1] if i < len(raw) - 1 else None
        if sid == prev and sid == nxt:
            continue
        sections.append((s, sid, lab))

    # AutoCAD 平面図の内壁（SR マスク・テーパー）。差し込み台帳の区間には使わない
    inserts = ins_cfg.get("inserts", [])
    global LAST_PLAN_REPORT
    LAST_PLAN_REPORT = []
    pp = ins_cfg.get("plan_profile")
    if pp and not pp.get("disabled") and sections:
        import plan_profile as _pp
        circ = max(float(e.s) + float(e.length or 0.0) for e in elements)
        sections, new_shapes, pnotes, LAST_PLAN_REPORT = _pp.apply_plan_profile(
            sections, pp, ring,
            lambda sid: auto_cache.get(sid) or library.get(sid),
            _shape_polygon, validate_shape,
            insert_spans(inserts, elements), _CONFIG_DIRS, circ)
        auto_cache.update(new_shapes)
        layout_notes = layout_notes + pnotes

    # s 指定の差し込み（IR・コリメータなど）
    sections, insert_notes = apply_inserts(
        sections, inserts, library, auto_cache, placeholders, _CONFIG, elements)
    # 差し込み（コリメータの前後など）が置いた _Ar 断面も、アンテチェンバを −x 側に
    # 置いたダクトの範囲（±20 mm）ではそろえて左右反転する
    if component is not None and wing_spans:
        n_fix = 0
        for i, (s_, sid, lab) in enumerate(sections):
            if "_Ar" not in sid or sid.endswith("_mx") or sid.startswith("PL_"):
                continue
            if any(a - 0.02 <= s_ <= b + 0.02 for a, b in wing_spans):
                shp = auto_cache.get(sid) or library.get(sid)
                if shp is None or shp.get("_placeholder"):
                    continue
                mid = sid + "_mx"
                auto_cache.setdefault(mid, _mirror_x(shp))
                sections[i] = (s_, mid, lab)
                n_fix += 1
        if n_fix:
            insert_notes.append(f"差し込みの _Ar 断面も左右反転: {n_fix} 個")
    insert_notes = layout_notes + insert_notes
    if component is not None and LAST_FLANGES and not ins_cfg.get("flange_markers_disabled"):
        sections, mnote = _flange_markers(sections, LAST_FLANGES, library, auto_cache)
        insert_notes.append(mnote)

    # s を厳密に増加させる（同値は微小量ずらす）
    eps = 1e-6
    for i in range(1, len(sections)):
        if sections[i][0] <= sections[i - 1][0]:
            sections[i] = (sections[i - 1][0] + eps,) + sections[i][1:]

    used = {sid: auto_cache[sid] for _, sid, _lab in sections if sid in auto_cache}
    return sections, used, placeholders, insert_notes


# --------------------------------------------------------------------------
# 書き出し
# --------------------------------------------------------------------------


def _fmt_vertex(v):
    parts = [f"{v[0]:.6g}", f"{v[1]:.6g}"]
    tail = list(v[2:])
    while tail and tail[-1] == 0:
        tail.pop()
    parts += [f"{x:.6g}" for x in tail]
    return ", ".join(parts)


def _section_id(sid: str, shape: dict, edge: str = "") -> str:
    sub = shape.get("subchamber")
    out = f"{sub}:{sid}" if sub else sid
    return f"{out}@{edge}" if edge else out


def _overlay_runs(sections, library):
    """
    主断面に付随するサブチェンバ（アンテチェンバ奥壁など）の配置を組み立てる。

    wall_shapes.json で主断面に "overlays": ["BackWall_shape"] と書いておくと、
    その主断面が置かれている区間にだけサブチェンバを重ねて置く。
    区間の両端には @START / @END を付ける。これが無いと Synrad3D は
    「open-ended サブチェンバ」と解釈して機械全長にわたって存在させてしまう。

    差し込みに guard がある場合、サブチェンバは先端部だけでなく guard の外端
    （ラベル <名前>_in / <名前>_out の断面）まで広げる。コリメータのローブを先端の
    10 mm だけに置くと、前後のテーパー区間では主チェンバ（中央ギャップ）だけになり、
    ブレードの無い方向にまで架空の絞りができてしまうため。

    戻り値: {s: [(overlay_id, edge), ...]} と、使った overlay の名前集合。
    """
    # 先端部の断面が持つ overlays を、同じ差し込みの _in / _out 断面にも引き継ぐ
    tip_overlays: dict[str, set] = {}
    for _s, sid, lab in sections:
        if lab.endswith("_tip"):
            tip_overlays[lab[:-4]] = set(library.get(sid, {}).get("overlays") or [])

    at: dict[float, list[tuple[str, str]]] = {}
    names: set[str] = set()
    active: dict[str, float] = {}           # overlay_id -> START の s
    last_s: dict[str, float] = {}           # overlay_id -> 直近に有効だった s
    short: list[str] = []

    def close(oid):
        s_end = last_s[oid]
        if s_end == active[oid]:
            short.append(f"{oid}@{s_end:.4f}")
        at.setdefault(s_end, []).append((oid, "END"))
        del active[oid]

    for s, sid, lab in sections:
        entry = library.get(sid, {})
        if entry.get("overlays_pass") and active:
            # コリメータのように区間の途中に挟まる断面。サブチェンバは継続させる。
            continue
        want = set(entry.get("overlays") or [])
        if lab.endswith("_in"):
            want |= tip_overlays.get(lab[:-3], set())
        elif lab.endswith("_out"):
            want |= tip_overlays.get(lab[:-4], set())
        for oid in sorted(set(active) - want):
            close(oid)
        for oid in sorted(want):
            if oid not in active:
                active[oid] = s
                at.setdefault(s, []).append((oid, "START"))
            names.add(oid)
            last_s[oid] = s
    for oid in sorted(active):
        close(oid)
    return at, names, short


def _shape_polygon(shape, step_deg=2.0):
    """
    shape_def 1 個を、Bmad と同じ対称展開・円弧中心の規則で外周多角形に戻す（絶対座標 [m]）。
    包含判定などの検査用。
    """
    r0 = shape.get("r0", [0.0, 0.0])
    v = [list(p) + [0.0] * (3 - len(p)) for p in shape["v"]]
    T = 1e-12
    if len(v) == 1 and v[0][2] == 0:
        a, b = v[0][0], v[0][1]
        v = [[a, b, 0.0], [-a, b, 0.0], [-a, -b, 0.0], [a, -b, 0.0]]
    elif len(v) == 1:                                   # 頂点 1 個＋半径 = 円／楕円
        rx = v[0][2]; ry = v[0][3] if len(v[0]) > 3 and v[0][3] else rx
        return [(r0[0] + v[0][0] + rx * math.cos(2 * math.pi * k / 90),
                 r0[1] + v[0][1] + ry * math.sin(2 * math.pi * k / 90)) for k in range(90)]
    else:
        for quarter in (True, False):
            n = len(v)
            ok = (all(p[0] >= -T for p in v) and all(p[1] >= -T for p in v)) if quarter \
                else all(p[1] >= -T for p in v)
            if not ok:
                continue
            j = 0 if quarter else 1
            mir = [list(p) for p in (v[n - 2::-1] if abs(v[n - 1][j]) < T else v[::-1])]
            if abs(v[n - 1][j]) >= T:
                mir[0][2] = 0.0
            for p in mir:
                p[j] = -p[j]
            src = [p[2] for p in v[n - 1:0:-1]]
            for i in range(len(src)):
                mir[len(mir) - len(src) + i][2] = src[i]
            v = v + mir
            if not quarter and abs(v[0][1]) < T:
                v[0] = v[-1]
                v = v[:-1]
    pts = []
    for i in range(len(v)):
        x1, y1 = v[i - 1][0], v[i - 1][1]
        x2, y2, R = v[i][0], v[i][1], v[i][2]
        pts.append((x1, y1))
        if abs(R) < 1e-12:
            continue
        xm, ym, dx, dy = (x1 + x2) / 2, (y1 + y2) / 2, (x2 - x1) / 2, (y2 - y1) / 2
        a2 = (R * R - dx * dx - dy * dy) / (dx * dx + dy * dy)
        if a2 < 0:
            continue
        a = math.sqrt(a2) * (-1 if xm * dy > ym * dx else 1) * (-1 if R < 0 else 1)
        cx, cy = xm + a * dy, ym - a * dx
        t1, t2 = math.atan2(y1 - cy, x1 - cx), math.atan2(y2 - cy, x2 - cx)
        d = (t2 - t1 + math.pi) % (2 * math.pi) - math.pi
        m = max(int(abs(math.degrees(d)) / step_deg), 1)
        pts += [(cx + abs(R) * math.cos(t1 + d * k / m), cy + abs(R) * math.sin(t1 + d * k / m))
                for k in range(1, m)]
    return [(x + r0[0], y + r0[1]) for x, y in pts]


def _inside_poly(pts, x, y):
    c = False
    for i in range(len(pts)):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % len(pts)]
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            c = not c
    return c


def check_lobe_containment(sections, library, tol=1e-5):
    """
    guard の外端で、コリメータのローブが周囲の標準チェンバに収まっているかを調べる。
    はみ出していると、テーパー区間で和集合が標準チェンバより太くなってしまう。
    """
    tips = {lab[:-4]: sid for _s, sid, lab in sections if lab.endswith("_tip")}
    warns, seen = [], set()
    for s, sid, lab in sections:
        for suf in ("_in", "_out"):
            if not lab.endswith(suf):
                continue
            name = lab[: -len(suf)]
            amb = library.get(sid) or _auto_shape(sid)
            if name not in tips or amb is None:
                continue
            amb_poly = _shape_polygon(amb)
            for oid in library.get(tips[name], {}).get("overlays") or []:
                key = (name, oid, sid)
                if key in seen or oid not in library:
                    continue
                seen.add(key)
                lobe = library[oid]
                c = lobe.get("r0", [0.0, 0.0])
                # ローブの外周を r0 側へわずかに縮めて、境界の共有を「内側」と判定させる
                out = [p for p in _shape_polygon(lobe)
                       if not _inside_poly(amb_poly, p[0] - tol * (p[0] - c[0]) / max(math.hypot(p[0] - c[0], p[1] - c[1]), 1e-12),
                                           p[1] - tol * (p[1] - c[1]) / max(math.hypot(p[0] - c[0], p[1] - c[1]), 1e-12))]
                if out:
                    worst = max(out, key=lambda q: math.hypot(*q))
                    warns.append(f"{name}: ローブ {oid} が {sid} からはみ出しています"
                                 f"（例 x = {worst[0] * 1000:.1f}, y = {worst[1] * 1000:.1f} mm）")
    return warns


def write_wall_file(dispog_path: str, ring: str, out_path: str,
                    allow_invalid: bool = False, placement: str = "duct") -> dict:
    """Synrad3D wall file を書き出す。戻り値に断面数・未定義コード・検証結果を含む。"""
    sections, used, placeholders, insert_notes = build_sections(dispog_path, ring, placement)
    library = _load_library()

    overlay_at, overlay_names, short_runs = _overlay_runs(sections, library)
    containment = check_lobe_containment(sections, library)
    for oid in overlay_names:
        if oid in library:
            used.setdefault(oid, library[oid])
        else:
            placeholders.add(oid)

    bad = {sid: errs for sid, sh in used.items() if (errs := validate_shape(sh))}

    lines = []
    lines.append(f"! Synrad3D wall file (auto-generated) ring={ring}")
    lines += FRAME_LINES
    lines.append(f"! sections={len(sections)}  shapes={len(used)}")
    if placeholders:
        lines.append("! NOTE: 次の断面コードは仮形状です。wall_shapes.json で定義してください:")
        lines.append("!   " + ", ".join(sorted(placeholders)))
    if bad:
        lines.append("! WARNING: 頂点規則に違反している形状があります（Synrad3D が読めません）:")
        for sid in sorted(bad):
            lines.append(f"!   {sid}: {bad[sid][0]}")
    if insert_notes:
        lines.append("! 断面配置と差し込み（config/<ring>_wall_inserts.json）:")
        for n in insert_notes:
            lines.append(f"!   {n}")
    if containment:
        lines.append("! WARNING: guard の外端でローブが標準チェンバからはみ出しています:")
        for w in containment:
            lines.append(f"!   {w}")
    if short_runs:
        lines.append("! WARNING: START と END が同じ s になったサブチェンバ区間:")
        lines.append("!   " + ", ".join(short_runs))
    lines.append("")

    def place(s, sid, label="", edge=""):
        sh = used.get(sid, {})
        sec_id = _section_id(sid, sh, edge)
        surf = sh.get("surface")
        if surf:
            lines.append(f'&place section = {s:.5f}, "{label}", "{sec_id}"')
            lines.append(f'       surface = "{surf}" /')
        else:
            lines.append(f'&place section = {s:.5f}, "{label}", "{sec_id}" /')

    # &place（縦位置に断面を配置）。同じ s では主チェンバ → サブチェンバの順。
    for s, sid, label in sections:
        place(s, sid, label)
        for oid, edge in overlay_at.get(s, []):
            place(s, oid, label, edge)
    lines.append("")

    # &shape_def（断面形状の定義）
    for sid, sh in sorted(used.items()):
        tag = ""
        if sh.get("_placeholder"):
            tag = "   ! ← PLACEHOLDER: 実形状に置き換えてください"
        elif sh.get("_review"):
            tag = "   ! ← 近似形状: 要確認"
        elif sh.get("_auto"):
            tag = f"   ! auto ({sh['_auto']})"
        lines.append(f"&shape_def{tag}")
        lines.append(f'  name = "{sid}"')
        r0 = sh.get("r0", [0.0, 0.0])
        if r0[0] or r0[1]:
            lines.append(f"  r0 = {r0[0]:.6g}, {r0[1]:.6g}")
        if sh.get("absolute_vertices"):
            lines.append("  absolute_vertices = T")
        for i, v in enumerate(sh["v"], start=1):
            lines.append(f"  v({i}) = {_fmt_vertex(v)}")
        lines.append("/")
        lines.append("")

    result = {"sections": len(sections), "shapes": len(used),
              "placeholders": sorted(placeholders), "invalid": bad,
              "inserts": insert_notes, "written": False, "containment": containment}
    # 頂点規則に違反した形状があると Synrad3D は読み込みで落ちるので、既定では書かない
    if bad and not allow_invalid:
        return result
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result["written"] = True
    if LAST_PLAN_REPORT:
        import csv
        rep = out.with_name(out.stem + "_plan.csv")
        with open(rep, "w", newline="", encoding="utf-8-sig") as f:
            wr = csv.DictWriter(f, fieldnames=list(LAST_PLAN_REPORT[0].keys()))
            wr.writeheader()
            wr.writerows(sorted(LAST_PLAN_REPORT, key=lambda r: (r["s_start"], r["side"])))
        result["plan_report"] = str(rep)
    if LAST_FLANGES:
        import csv
        rep = out.with_name(out.stem + "_flanges.csv")
        with open(rep, "w", newline="", encoding="utf-8-sig") as f:
            wr = csv.DictWriter(f, fieldnames=list(LAST_FLANGES[0].keys()))
            wr.writeheader()
            wr.writerows(sorted(LAST_FLANGES, key=lambda r: r["s_m"]))
        result["flange_report"] = str(rep)
    return result


def check_library() -> dict:
    """wall_shapes.json 全体を頂点規則で検証する（dispog なしで実行できる）。"""
    library = _load_library()
    return {name: validate_shape(sh) for name, sh in library.items()}


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _main(argv=None):
    import argparse
    p = argparse.ArgumentParser(
        description="dispog + Duct_Type から Synrad3D wall file を生成")
    p.add_argument("dispog", nargs="?", help="dispog ファイル")
    p.add_argument("--ring", choices=["HER", "LER"], default=None)
    p.add_argument("-o", "--out", default=None,
                   help="出力 wall ファイル（既定 <dispog名>.wall3d）")
    p.add_argument("--check-shapes", action="store_true",
                   help="wall_shapes.json を頂点規則で検証して終了")
    p.add_argument("--update-collimators", action="store_true",
                   help="dispog のコリメータマーカーから差し込み台帳の s_center を埋める")
    p.add_argument("--length", type=float, default=None,
                   help="--update-collimators: 先端部の長さ [m]（既定 0.010、既存行は保持）")
    p.add_argument("--guard", type=float, default=None,
                   help="--update-collimators: 補間を止める距離 [m]（既定 0.30、既存行は保持）")
    p.add_argument("--allow-invalid", action="store_true",
                   help="頂点規則に違反した形状があっても wall file を書き出す（確認用）")
    p.add_argument("--include-fake", action="store_true",
                   help="--update-collimators: FPM*（実機なしのマーカー）も取り込む")
    p.add_argument("--ir-variant", default=None, help=argparse.SUPPRESS)     # 前の名前
    p.add_argument("--placement", choices=["duct", "element"], default="duct",
                   help="断面の置き方: duct=ダクト両端（既定）/ element=要素ごとに 1 つ（旧方式）")
    a = p.parse_args(argv)
    if a.ir_variant is not None:
        p.error("--ir-variant は廃止しました。前の ydown 版が標準になったので、何も付けずに実行してください"
                "（README「座標と上下の向き」）")

    if a.check_shapes:
        res = check_library()
        ng = 0
        for name in sorted(res):
            if res[name]:
                ng += 1
                print(f"NG  {name}")
                for e in res[name]:
                    print(f"      {e}")
            else:
                print(f"OK  {name}")
        print(f"\n{len(res)} 形状中 {ng} 個が要修正")
        return 1 if ng else 0

    if not a.dispog:
        p.error("dispog ファイルを指定してください（または --check-shapes）。")
    ring = a.ring
    if ring is None:
        base = Path(a.dispog).name.lower()
        ring = "LER" if base.startswith("sler") else "HER" if base.startswith("sher") else None
        if ring is None:
            p.error("リングを判定できません。--ring HER/LER を指定してください。")

    if a.update_collimators:
        r = update_collimator_inserts(a.dispog, ring, a.length, a.guard,
                                      include_fake=a.include_fake)
        print(f"  実機 {len(r['real'])} 台 / Fake マーカー {len(r['fake'])} 個"
              + ("（Fake も取り込みました）" if a.include_fake else "（Fake は除外）"))
        if r["fake"]:    print("  Fake:", ", ".join(r["fake"]))
        if r["added"]:   print("  追加:", ", ".join(r["added"]))
        if r["updated"]: print("  更新:", ", ".join(r["updated"]))
        if r["missing"]:
            print("  形状未定義（wall_shapes.json に断面がないため書き込みませんでした）:")
            print("   ", ", ".join(r["missing"]))
        print(f"出力: {r['path']}")
        return 0

    out = a.out or (Path(a.dispog).stem + ".wall3d")
    info = write_wall_file(a.dispog, ring, out, a.allow_invalid, a.placement)
    print(f"  断面配置 {info['sections']} 個 / 形状 {info['shapes']} 種")
    for n in info["inserts"]:
        print(f"  {n}")
    if info["placeholders"]:
        print("  ※ 要定義（仮形状）:", ", ".join(info["placeholders"]))
    for w in info.get("containment", []):
        print(f"  ※ {w}")
    if info["invalid"]:
        print()
        print("  " + "!" * 60)
        print("  エラー: 頂点規則に違反した形状があります。Synrad3D は読み込みで停止します。")
        for sid in sorted(info["invalid"]):
            print(f"    {sid}: {info['invalid'][sid][0]}")
        if not info["written"]:
            print("  wall file は書き出していません（--allow-invalid で強制的に書き出せます）。")
        print("  " + "!" * 60)
        return 1
    print(f"出力: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
