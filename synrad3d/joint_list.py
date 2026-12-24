#!/usr/bin/env python3
"""フランジのつなぎ目（ガスケット）の一覧を CSV で書き出す。

    python joint_list.py sler_1802_60_1.dispog -o sler_1802_60_1_joints.csv

wall file には断面の形しか無く、つなぎ目の位置は残らない（同じ断面が続くダクトはまとめられる）。
この一覧は wall file を作るときと同じダクトの並び（duct_layout）の両端 = フランジ面から作る。
Shinku の `shinku-joints` がそのまま読める列（s, name, tolerance, note）で、+ や - のリングの
区別は無く、s は格子の s [m]。

tolerance は s の確かさの目安 [m]:
  図面 (ends)    0.005  AutoCAD 平面図のブロックの両端
  図面 (center)  図面と台帳の長さの差の半分 + 0.005（ブロックの中心に台帳の長さで置いたもの）
  磁石 (magnet)  0.05   磁石の中心に合わせて置いた推定
  推定 (between) 0.2    前後のダクトの間に並べた推定。ダクトが詰まっている所では、さらにずれうる
ダクトの中にあるつなぎ目（コリメータの 1500 mm のブロックなど）は分からない。分かっているものだけ
config/<ring>_wall_inserts.json の "extra_joints" に書く。
"""
import argparse
import csv
import json
import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import skekb_layout as sk                                                   # noqa: E402
import synrad3d_wall as sw                                                  # noqa: E402

TOL = {"ends": 0.005, "center": 0.005, "magnet": 0.05, "between": 0.2}
NOTE = {"ends": "", "center": "plan (centre)", "magnet": "estimated from the magnet",
        "between": "estimated between ducts"}


def joints(dispog, ring, merge=2e-3):
    """[(s, 名前, tolerance, 注記)]。merge [m] より近い両端は 1 つのつなぎ目にまとめる。"""
    ins = sw._load(f"{ring.lower()}_wall_inserts.json", {})
    plan = ins.get("plan_profile") or {}
    blocks = None
    if plan.get("duct_positions"):
        blocks = json.loads(sw._find_config_file(plan["file"], sw._CONFIG).read_text(
            encoding="utf-8"))["blocks"]
    elements = sk.parse_dispog(str(dispog))
    rows, st = sw.duct_layout(elements, sw._load(f"{ring.lower()}_component.json"), blocks)
    length = {}
    for b in blocks or []:
        length.setdefault(sw._norm_duct(b["name"]), []).append(b["s_hi"] - b["s_lo"])
    ends = []
    for r in rows:
        if r.get("s_in") is None:
            continue
        name = r["duct"] or "(no duct name)"
        how = r.get("how", "between")
        tol = TOL[how]
        if how == "center":
            tol += min(abs(v - r["L"]) for v in length[sw._norm_duct(name)]) / 2
        note = NOTE[how]
        if name.startswith("PM"):
            note = (note + "; " if note else "") + "collimator: joints inside are not listed"
        ends += [(r["s_in"], name + " in", tol, note), (r["s_out"], name + " out", tol, note)]
    for q in ins.get("extra_joints", []):
        ends.append((float(q["s"]), q["name"], float(q.get("tolerance", 0.0)), q.get("note", "")))
    ends.sort(key=lambda q: q[0])
    out = []
    for q in ends:
        if out and q[0] - out[-1][0] <= merge:
            a = out[-1]
            names = a[1] if q[1] == a[1] else f"{a[1]} / {q[1]}"
            notes = "; ".join(dict.fromkeys(n for n in (a[3], q[3]) if n))
            out[-1] = (a[0], names, min(a[2], q[2]), notes)
        else:
            out.append(q)
    return out, st


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("dispog")
    p.add_argument("--ring", choices=["HER", "LER"])
    p.add_argument("-o", "--out")
    a = p.parse_args(argv)
    base = Path(a.dispog).name.lower()
    ring = a.ring or ("LER" if base.startswith("sler") else "HER" if base.startswith("sher")
                      else None)
    if ring is None:
        p.error("リングを判定できません。--ring HER/LER を指定してください。")
    js, st = joints(a.dispog, ring)
    out = a.out or Path(a.dispog).stem + "_joints.csv"
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["s", "name", "tolerance", "note"])
        w.writerows([f"{s:.4f}", n, f"{t:.4f}", c] for s, n, t, c in js)
    good = sum(t <= 0.01 for _, _, t, _ in js)
    print(f"つなぎ目 {len(js)} か所（位置の確かさ 10 mm 以内 {good} か所）→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
