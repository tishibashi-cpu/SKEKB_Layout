# SR の熱負荷と温度の計算ツール（`sr_heat/`）

synrad3d の結果（光子が壁に当たった位置とエネルギー）から、部品に落ちる SR のパワーと、
その部品の温度（冷却水からの上昇）を見積もるためのツール一式です。
解析式での見積もり（偏向磁石の弧からの光が下流の壁に落とす線パワー密度）も入れてあります。

市販の熱解析ソフト（ANSYS など）は使わず、Python（numpy、scipy、あれば pyamg）だけで動きます。
形は図面から読んだ寸法の直方体や薄い円筒で近似しているので、設計の確認には一度、
有限要素法のソフトで同じ条件を確かめることを勧めます。

```
sr_heat/
├── reduce_dat.py        synrad3d.dat → photons.npz（要る列だけに縮める）
├── photons.py           photons.npz を読む共通の部品（パワーの規格化）
├── sr_wall_analytic.py  弧からの SR が下流の壁に落とす線パワー密度（解析式、影も光線ごとに判定）
├── add_gasket.py        wall file にガスケットの出っ張りを足した作業用の写しを作る
├── wall_heat3d.py       壁の部品（ガスケット + フランジなど）の 3 次元の定常の熱伝導（有限体積法）
├── flange_pair_heat3d.py  ガスケットを両側のフランジで挟んだ所の 3 次元の熱伝導（冷却する側を選べる）
├── thin_shell_edge.py   薄い円筒の端面（段差など）に SR が当たるときの温度（2 次元、Fourier 級数）
└── water.py             冷却水の膜の熱伝達率（Gnielinski の式）
```

必要なもの:`pip install numpy scipy`（`pyamg` があれば細かいメッシュの計算が速く、メモリも少なくて済む）。

---

## 1. パワーの規格化

synrad3d の出力の先頭の `photon_number_factor` (f) を使い、1 光子あたりのパワーを

    P [W] = E [eV] × f × I [A]

とします（シードを足すときはシードの数で割る）。f = (5α/2√3)·I0,sect / N_gen、I0 = γ∫|g|ds は
追跡した区間の値です。`n_ph = 8.08e11·I·E` の式はリング全体の I0 = 2πγ を仮定しているので、
ウィグラー（ANGLE = 0 の K0）や逆曲げのある格子では小さく出ます（sler_1802 で 1/2.17）。

## 2. 手順

1. synrad3d を流す（`wall_file`、`ix_ele_track_start/end`、`num_photons`、`random_seed` などは普通に）。
   部品の形を変えて調べたいときは、先に `add_gasket.py` で wall の写しを作る
2. `python reduce_dat.py run_dir` で `run_dir/photons.npz` を作る（`synrad3d.dat` は消える。残すなら `--keep`）
3. 部品に応じて `wall_heat3d.py`、`flange_pair_heat3d.py`、`thin_shell_edge.py` のどれかを流す
4. 解析式と比べるなら `sr_wall_analytic.py`

ガスケットの位置とフランジの種類（MO / ヘリコフレックス）は、wall と同じフォルダの
`<wall>_flanges.csv`（`s_m`、`flange`、`duct`、`face` …）にあります。synrad3d の出力には断面の名前が
出ないので、`photons.npz` の `s1` をこの `s_m` と突き合わせて、どのガスケットに当たったかを調べます
（wall の中にも `FLG-MO …` / `FLG-HF …` の名前の断面が入っています → `synrad3d/README.md` 1.2 節）。

## 3. `sr_wall_analytic.py`:解析式

局所座標で、x は曲げの外向きを正、光の当たる壁は x = −d(s)（曲げの内側、逆曲げなら −x の壁）とします。

- 磁石の出口から φ 手前（弧の上）で接線の向きに出た光は、出口から L 下流で
  `x(L) = −(ρφ²/2 + φL)`（φ ≪ 1）。深さ d(s) の壁に当たる光は
  `φ(s) = (−L + √(L² + 2ρd)) / ρ`、L = s − s_exit
- 1 rad あたりのパワー `P' = 88.5×10³·E⁴·I / (2πρ)` [W/rad]（E [GeV]、I [A]、ρ [m]）
- 壁の線パワー密度 `dP/ds = P'·|dφ/ds|`。d(s) の傾き（マスクの斜面）も入れて数値微分する
- 影:その光が出口から s までのあいだで、上流の壁（マスクの先端など）より内側を通るかを
  光線ごとに wall file の y = 0 の輪郭と比べる
- 縦の広がり（±1/γ）とビームの大きさは入れない。壁は縦に一様（マスクの縁がまっすぐ）とする
- 高さ h の出っ張り（ビームに向いた面）は、下流の壁の h/φ の長さに落ちるはずの光を受けるので、
  およそ `dP/ds × h / φ`（φ は当たる角度）

`sr_cal.py`（点光源）との違い:`sr_cal.py` は光源を 1 点（接点）に置き、面の張角 t1 から
`PL = P·(t1/2π)/LM` を出します。光源と面のあいだが短く、光が弧の長い範囲から来るとき
（光源までの距離が ρφ と同じくらい）は、こちらの弧に沿った計算を使います。
面が小さい（数 mm）ときは両者は合います。

```bash
python sr_wall_analytic.py wall.wall3d --rho 79.994 --s-exit 2928.908 --E 4 --I 1 --side -x \
    --from 2929.0 --to 2930.16 --at 2930.0741 --width 1.0
```

## 4. `wall_heat3d.py`:壁の部品の 3 次元の熱伝導

- 座標:u（壁に沿ってビームの向き、u = 0 が部品の上流の面）、v = |y|（上下対称として半分だけ解く）、
  w（壁の面から奥への深さ）。単位は mm
- 形:u = 0〜`--gasket` がガスケットの層（`--k-gasket`）、その下流の面に接触の熱抵抗 1/`--h-contact`、
  その先 `--length` まで本体（`--k-body`、深さ `--depth`）。`--neck u0,u1,厚さ` で一部を薄くできる（複数可）。
  u = `--length` の面の深さ `--water w0,w1` が水路の壁で、熱伝達率は `--h-water` か、
  `--flow`（L/min）と `--channel a,b`（mm）から `water.py` で求める。ほかの面は断熱（上流へは逃げない、保守的）
- 熱源:synrad3d の光子のうち、`--x-wall` の側の壁に u = 0〜length で当たったもの。
  ガスケットの出っ張りの面（u = 0）に当たった光子は、その深さのセルに入れる
- 解き方:セルごとの熱の出入りの式（熱コンダクタンス × 温度差）を疎行列の連立方程式にして解く。
  pyamg があれば代数的マルチグリッドを前処理にした共役勾配法、無ければ scipy の直接法
  （細かいメッシュでは直接法はメモリが足りなくなる）
- `--cell` が熱源の付近のセルの大きさ。0.1 mm と 0.05 mm で比べて収束を確かめる

```bash
python wall_heat3d.py 'runs/gsk/off/s*/photons.npz' --s-face 2930.0736 --x-wall -110 --protrusion 0.1 \
    --gasket 1 --k-gasket 390 --k-body 320 --h-contact 3e4 --length 55 --depth 25 --neck 35,50,7.5 \
    --water 0.5,7.5 --flow 5 --channel 7,7 --cell 0.05 --out T.npz
```

## 5. `thin_shell_edge.py`:薄い円筒の端面（段差）

- 半径 R、厚さ t、長さ L の薄い円筒の端面（z = 0）に SR が入り、z = L で厚い本体（温度 0）へ逃げる
- 周方向の SR の分布は、`--s s_a,s_b` の範囲に当たった光子の方位角から作る（縦の分布が入る）
- 薄い殻の周方向 × 軸方向の 2 次元の熱伝導を、周方向の Fourier 級数で解析的に解く
  （モード n の z 依存は `(e^{−az} − e^{−a(2L−z)}) / (1 + e^{−2aL}) / (k t a)`、a = n/R）
- 本体から水までの温度差（厚い部分の伝導と水の膜）は別に足す（`water.py`）

```bash
python thin_shell_edge.py 'prod/her_on_corr/s*/photons.npz' --s 0.5765,0.5795 --R 10.25 --t 0.5 --L 15 --k 320
```

## 6. `add_gasket.py`:ガスケットの出っ張り

```bash
python add_gasket.py ../synrad3d/wall/sler_1802_60_1.wall3d work.wall3d --s 2930.0741 --h 0.1 --t 1.0
```

s の ±t/2 に、その場所の断面を全周で h だけ内側へ寄せた断面を置きます（元の wall は変えない）。
synrad3d の `shape_def` は頂点が 100 個までなので、円弧は既定で 12 本の線にします
（半径 45 mm の円弧で最大 0.05 mm 内側にずれる。直線の部分は正確）。

## 7. `flange_pair_heat3d.py`:両側のフランジで挟んだガスケット

`wall_heat3d.py` は下流側のフランジだけを解きます。こちらは上流側にも同じ形のフランジを鏡映しに置きます。

- 座標:u = 0 がガスケットの上流の面、w はガスケットの上面からの深さ。`--length`、`--neck`、`--water` は
  ガスケットの面から外へ、フランジの壁の面から奥へ測り、両側に同じものを置く
- `--cool both|up|down` で水を流す側を選ぶ（up = 上流側）。ガスケットの両面に接触の熱抵抗 1/`--h-contact`
- 光子の glob は複数書ける。1 つの glob の中はシードの平均、glob どうしは足し合わせる
  （光源の磁石を分けて流したとき）
- 出っ張りの面に当たった熱は、深さの向きに一様にならす。マスクの影が面の一部にかかるときは `--face-as-hit`
- `--cell` は角の付近のセルの大きさ（既定 0.025 mm）。0.0125 mm にして収束を確かめる
- 確かめたこと:一様に加熱した板の厳密解と 0.1%、水へ出る熱と入れた熱が一致。約 60 万セル、1 コアで約 20 秒（pyamg あり）

```bash
python flange_pair_heat3d.py 'runs/magnet1/s*/photons.npz' 'runs/magnet2/s*/photons.npz' \
    --s-face 2930.0736 --x-wall -110 --protrusion 0.1 --gasket 1 --k-gasket 390 --k-body 320 --h-contact 3e4 \
    --length 54 --depth 25 --neck 34,49,7.5 --water 0.5,7.5 --h-water 9000 --cool both --out T.npz
```

## 8. 使った例（2026-12）

| 部品 | 道具 | 結果（1 A、冷却水から） |
|---|---|---|
| LER、BLB3RP の下流、ベローズと D02V1 のあいだのガスケット（Cu、フランジ Cr-Cu、水 5 L/min、反射なし） | `sr_wall_analytic.py`、`add_gasket.py`、`flange_pair_heat3d.py` | ガスケットに 0.58 W（出っ張り 0.1 mm で 2.01 W）。ガスケットの最高温度は、両側冷却で 8.1 K（14.9 K）、ベローズ側だけの冷却で 15.4 K（22.2 K） |
| HER / LER、QCS の BPM ベローズの φ21 → φ20 の段差（Cr-Cu、0.5 mm 厚、15 mm） | `thin_shell_edge.py` | 段差に 3.66 / 2.58 W。端は本体より 31.8 / 21.1 K 高い |

注（ガスケットの例）:

- 光源は BLB3RP（4.35 m 手前）と、その 1 つ上流の BLX2RP（8.69 m 手前）の 2 台です。
  BLX2RP の光は、出っ張りなしのガスケットの 0.58 W のうち 0.16 W を占めます。
  synrad3d の `ix_ele_track_start/end` を直前の磁石だけに絞ると、この分が抜けます。
  絞る前に、広い範囲を少ない光子数で流して、どの磁石の光が届くかを確かめてください
- `sr_wall_analytic.py` は、出口から壁まで曲げの無い磁石 1 台分の式です。間に別の偏向磁石がある光
  （ここでは BLX2RP の光）には使えません
- 温度は `flange_pair_heat3d.py` の値です（ガスケットの両側に同じ形のフランジ）。D02V1 側のフランジの実物の形は
  確かめていません。`wall_heat3d.py` は下流側のフランジだけを解くので、同じ値にはなりません
