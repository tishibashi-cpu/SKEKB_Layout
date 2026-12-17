"""photons.npz (reduce_dat.py の出力) を読む共通の部品。パワーは 1 光子あたり E [eV] × photon_number_factor × I [A] [W]。"""
import glob
import re
import numpy as np


def load(pattern: str, I: float = 1.0):
    """pattern (glob) に合う photons.npz を読み、シードの数で割った重み w [W] を付けて 1 つにまとめる。"""
    fs = sorted(glob.glob(pattern))
    if not fs: raise SystemExit(f'no file matches {pattern}')
    out = {k: [] for k in ('E', 's1', 'x1', 'y1', 'nhit', 'w')}
    for fn in fs:
        a = np.load(fn)
        f = float(re.search(r'photon_number_factor\s*=\s*([-\d.eE+]+)', str(a['header'])).group(1))
        for k in ('E', 's1', 'x1', 'y1', 'nhit'): out[k].append(a[k])
        out['w'].append(a['E'] * f * I / len(fs))
    d = {k: np.concatenate(v) for k, v in out.items()}; d['nseed'] = len(fs)
    return d
