"""wall3d にガスケットの出っ張りを足す (作業用の写しを作る。元の wall は変えない)。

    python add_gasket.py in.wall3d out.wall3d --s 2930.0741 --h 0.1 --t 1.0

s の ±t/2 の範囲に、その場所の断面 (直前の &place の shape) を全周で h だけ内側へ寄せた断面を置く。
断面は上半分 (y >= 0、y = 0 で鏡映) の形とし、円弧は折れ線にしてから法線の向きにずらす。
synrad3d の shape_def は頂点が 100 個までなので、円弧は既定で 12 本の線にする
(半径 45 mm の円弧で最大 0.05 mm ほど内側にずれる。直線の部分は正確)。
"""
import argparse, re, sys, math, numpy as np
p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
p.add_argument('wall_in'); p.add_argument('wall_out')
p.add_argument('--s', type=float, required=True, help='ガスケットの中心の s [m]')
p.add_argument('--h', type=float, required=True, help='出っ張り [mm]')
p.add_argument('--t', type=float, default=1.0, help='ガスケットの厚さ (s の向き) [mm]')
p.add_argument('--arc-seg', type=int, default=12, help='円弧 1 本を何本の線にするか (頂点は全部で 99 個まで)')
A = p.parse_args()
fin, fout, sg, h, t = A.wall_in, A.wall_out, A.s, A.h * 1e-3, A.t * 1e-3
txt = open(fin).read()
places = [(float(m.group(1)), m.group(2), m.group(3), m.start(), m.end()) for m in re.finditer(r'&place section = ([\d.]+), "([^"]+)", "([^"]+)" /', txt)]
main = [p for p in places if ':' not in p[2]]
base = [p for p in main if p[0] <= sg - t / 2][-1]
nxt = [p for p in main if p[0] > sg + t / 2][0]
print('base section', base[:3], 'next', nxt[:3])
m = re.search(r'&shape_def\s*\n\s*name = "%s"(.*?)\n/' % re.escape(base[2]), txt, re.S)
V = []
for l in m.group(1).split('\n'):
    l = l.strip()
    if l.startswith('v('): V.append([float(x) for x in l.split('=')[1].split(',')])
    elif l.startswith('r0'): raise SystemExit('r0 not supported')
def arc(p0, p1, r, n=None):
    n = n or A.arc_seg   # Bmad: r > 0 で中心は進む向きの左
    p0, p1 = np.array(p0), np.array(p1); d = p1 - p0; c = np.linalg.norm(d); mid = (p0 + p1) / 2
    nl = np.array([-d[1], d[0]]) / c; off = math.sqrt(max(r * r - c * c / 4, 0)); cen = mid + nl * off * np.sign(r)
    a0 = math.atan2(*(p0 - cen)[::-1]); a1 = math.atan2(*(p1 - cen)[::-1]); da = (a1 - a0 + math.pi) % (2 * math.pi) - math.pi
    a = a0 + da * np.linspace(0, 1, n + 1)[1:]
    return [cen + abs(r) * np.array([math.cos(x), math.sin(x)]) for x in a]
P = [np.array(V[0][:2])]
for i in range(1, len(V)):
    if len(V[i]) > 2 and V[i][2] != 0: P += arc(V[i - 1][:2], V[i][:2], V[i][2])
    else: P.append(np.array(V[i][:2]))
P = np.array(P)
# 全周の閉じた折れ線 (下半分は鏡映) で、内向きの法線にずらす
full = np.vstack([P, P[-2:0:-1] * [1, -1]])
nrm = []
for i in range(len(full)):
    a, b = full[i - 1], full[(i + 1) % len(full)]; d = b - a; d /= np.linalg.norm(d)
    nrm.append([-d[1], d[0]])   # 反時計回りなので左が内側
Q = full + h * np.array(nrm)
Q = Q[:len(P)]; Q[0, 1] = 0; Q[-1, 1] = 0
# 角の内側の重なりを避けるため、y < 0 になった点を除く
Q = Q[(Q[:, 1] >= 0)]
assert len(Q) <= 99, len(Q)
name = base[2] + '_gsk%03d' % round(h * 1e6)
sd = '&shape_def\n  name = "%s"\n' % name + ''.join('  v(%d) = %.7f, %.7f\n' % (i + 1, x, y) for i, (x, y) in enumerate(Q)) + '/\n\n'
eps = 1e-5
s0, s1 = sg - t / 2, sg + t / 2
ins = ''.join('&place section = %.6f, "gasket", "%s" /\n' % (s, n) for s, n in [(s0 - eps, base[2]), (s0, name), (s1, name), (s1 + eps, base[2])])
out = txt[:nxt[3]] + ins + txt[nxt[3]:]
k = out.index('&shape_def'); out = out[:k] + sd + out[k:]
open(fout, 'w').write(out)
print('added', name, len(Q), 'vertices; x range', Q[:, 0].min(), Q[:, 0].max())
