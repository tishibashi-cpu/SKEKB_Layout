"""synrad3d の synrad3d.dat を、熱の計算に要る列だけの photons.npz に縮める (1 本 600 MB → 30 MB ほど)。

    python reduce_dat.py run_dir [--keep]     # run_dir/synrad3d.dat → run_dir/photons.npz (--keep なしでは .dat を消す)

npz の中身:header (.dat の先頭の # 行、photon_number_factor を含む)、nhit、E [eV]、
x0, y0, s0 (放出点)、x1, y1, s1 (最後に当たった点、壁で止まった所)、vs1、graze。
"""
import argparse
import os
import numpy as np

p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
p.add_argument('dir'); p.add_argument('--keep', action='store_true')
a = p.parse_args()
fn = os.path.join(a.dir, 'synrad3d.dat')
hdr = []
with open(fn) as f:
    for l in f:
        if l.startswith('#'): hdr.append(l)
        else: break
# 列 (0 始まり):1 nhit, 2 E, 3 x0, 5 y0, 7 s0, 10 x1, 12 y1, 14 s1, 15 vs1, 16 graze (9 は branch)
d = np.loadtxt(fn, comments='#', usecols=(1, 2, 3, 5, 7, 10, 12, 15, 14, 16))
np.savez_compressed(os.path.join(a.dir, 'photons.npz'), header=''.join(hdr),
                    nhit=d[:, 0].astype(np.int16), E=d[:, 1].astype(np.float32),
                    x0=d[:, 2].astype(np.float32), y0=d[:, 3].astype(np.float32), s0=d[:, 4],
                    x1=d[:, 5].astype(np.float32), y1=d[:, 6].astype(np.float32), vs1=d[:, 7].astype(np.float32), s1=d[:, 8],
                    graze=d[:, 9].astype(np.float32))
if not a.keep: os.remove(fn)
print(a.dir, len(d))
