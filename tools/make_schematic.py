# -*- coding: utf-8 -*-
"""
make_schematic.py —— 用模型真实坐标画结构示意图（PIL 绘制）

输出 reports/结构示意图.png：
  面板 A：X-Y 侧视图（长度 × 高度），标出 A/B/C 三层与主要部件
  面板 B：Z-Y 端视图（宽度 × 高度），标出两侧波纹墙与隔断
  面板 C：等轴测示意（三层分区）

颜色约定：A 底部=浅灰蓝，B 箱体=浅橙，C 上部=浅绿，壳体=红色加粗描边
"""
import io, os, math
from PIL import Image, ImageDraw, ImageFont

ROOT = r"D:\ai\meshkit"
SRC = os.path.join(ROOT, "reports", "_last_structure.txt")
OUT = os.path.join(ROOT, "reports", "结构示意图.png")
FONT = r"C:\Windows\Fonts\msyh.ttc"

def load():
    bodies = []
    for line in io.open(SRC, encoding="utf-8").read().splitlines():
        if not line or line.startswith("=") or line.startswith("###"):
            continue
        f = line.split("\t")
        if f[0] == "BODY" and len(f) >= 12:
            def fl(v):
                try: return float(v)
                except Exception: return 0.0
            bodies.append(dict(part=f[1], full=f[2], leaf=f[3], is_shell=("urfac" in f[3]),
                               lx=fl(f[4]), ly=fl(f[5]), lz=fl(f[6]), vol=fl(f[7]),
                               cx=fl(f[8]), cy=fl(f[9]), cz=fl(f[10])))
    return bodies

def font(size):
    try:
        return ImageFont.truetype(FONT, size)
    except Exception:
        return ImageFont.load_default()

A_COL = (168, 200, 232)     # 底部
B_COL = (245, 196, 130)     # 箱体
C_COL = (168, 219, 170)     # 上部
SHELL_COL = (206, 38, 38)
BG = (252, 252, 253)
TXT = (30, 30, 34)
GRID = (225, 226, 230)

def zone_of(cy):
    if cy < 4100: return 0
    if cy < 6300: return 1
    return 2

ZONE_COL = (A_COL, B_COL, C_COL)
ZONE_NAME = (u"A 底部  Y<4100", u"B 箱体  4100~6300", u"C 上部  Y>6300")

W, H = 2100, 1560
img = Image.new("RGB", (W, H), BG)
d = ImageDraw.Draw(img)
f_title = font(34); f_h = font(24); f_lbl = font(19); f_tiny = font(16); f_axis = font(17)

def rect(dr, x1, y1, x2, y2, **kw):
    """PIL 要求 y0<=y1，这里统一排序后画"""
    a, b = min(x1, x2), max(x1, x2)
    c, e = min(y1, y2), max(y1, y2)
    if b - a < 1: b = a + 1
    if e - c < 1: e = c + 1
    dr.rectangle([a, c, b, e], **kw)


def panel(x0, y0, w, h, title):
    rect(d, x0, y0, x0 + w, y0 + h, outline=(150, 152, 160), width=2)
    d.text((x0 + 14, y0 + 10), title, font=f_h, fill=TXT)

def plot(bbox, x0, y0, w, h):
    """把模型坐标映射到画布（自动留边）"""
    xmin, xmax, ymin, ymax = bbox
    pad = 0.06
    dx = (xmax - xmin) * pad; dy = (ymax - ymin) * pad
    xmin -= dx; xmax += dx; ymin -= dy; ymax += dy
    def tr(u, v):
        px = x0 + (u - xmin) / (xmax - xmin) * w
        py = y0 + h - (v - ymin) / (ymax - ymin) * h
        return px, py
    return tr, (xmin, xmax, ymin, ymax)

bodies = load()
xs = [b["cx"] for b in bodies]; ys = [b["cy"] for b in bodies]; zs = [b["cz"] for b in bodies]

# ---------------- 面板 A：X-Y 侧视图
ax0, ay0, aw, ah = 60, 70, 1980, 640
panel(ax0 - 30, ay0 - 55, aw + 60, ah + 120, u"A. 侧视图（X 长度 × Y 高度）—— 290 个体的真实投影")
trA, boxA = plot((min(xs) - 200, max(xs) + 200, min(ys) - 150, max(ys) + 150),
                 ax0 + 90, ay0 + 20, aw - 140, ah - 60)

# 三层背景带
for z in range(3):
    lo, hi = [(3000, 4100), (4100, 6300), (6300, 7300)][z]
    p1 = trA(boxA[0], lo); p2 = trA(boxA[1], hi)
    rect(d, p1[0], p2[1], p2[0], p1[1], fill=ZONE_COL[z])

for b in bodies:
    x1, y1 = trA(b["cx"] - b["lx"] / 2, b["cy"] - b["ly"] / 2)
    x2, y2 = trA(b["cx"] + b["lx"] / 2, b["cy"] + b["ly"] / 2)
    if abs(x2 - x1) < 1: x2 = x1 + 1
    if abs(y2 - y1) < 1: y2 = y1 + 1
    if b["is_shell"]:
        rect(d, x1, y1, x2, y2, outline=SHELL_COL, width=2)
    else:
        rect(d, x1, y1, x2, y2, outline=(70, 80, 95), width=1)

# 层标签
for z, name in enumerate(ZONE_NAME):
    lo, hi = [(3000, 4100), (4100, 6300), (6300, 7300)][z]
    p = trA(boxA[0], (lo + hi) / 2)
    d.text((ax0 + 10, p[1] - 12), name, font=f_lbl, fill=(20, 20, 24))

# Y 轴刻度
for val in (3600, 4100, 5200, 6300, 6900):
    p = trA(boxA[0], val)
    d.line([p[0] - 8, p[1], p[0], p[1]], fill=(90, 90, 100), width=2)
    d.text((ax0 + 40, p[1] - 10), u"%d" % val, font=f_axis, fill=(60, 60, 70))
d.text((ax0 + 90, ay0 + ah + 25), u"X (mm) →   -871 … 11381  (12.25 m)", font=f_axis, fill=(60, 60, 70))
d.text((ax0 - 8, ay0 + 6), u"Y↑", font=f_axis, fill=(60, 60, 70))

# 关键部件标注
def find(part):
    sub = [b for b in bodies if b["part"] == part]
    if not sub: return None
    return (min(b["cx"] for b in sub), max(b["cx"] for b in sub),
            min(b["cy"] for b in sub), max(b["cy"] for b in sub))

ann = [(u"底板2（157体）", u"底板2"), (u"中面·波纹板（4壳体）", u"中面"),
       (u"侧封板12~19", u"侧封板12"), (u"百叶窗框2~5", u"百叶窗框2"),
       (u"电缆口框2/3", u"电缆口框2"), (u"上部支撑梁1", u"上部集装箱支撑梁1")]
ly = ay0 + 12
for label, part in ann:
    r = find(part)
    if not r: continue
    cx = (r[0] + r[1]) / 2; cy = (r[2] + r[3]) / 2
    p = trA(cx, cy)
    d.line([ax0 + 400 + 160, ly + 8, p[0], p[1]], fill=(30, 110, 200), width=2)
    d.ellipse([p[0] - 4, p[1] - 4, p[0] + 4, p[1] + 4], fill=(30, 110, 200))
    d.text((ax0 + 400, ly), label, font=f_tiny, fill=(20, 90, 170))
    ly += 24

# ---------------- 面板 B：Z-Y 端视图
bx0, by0, bw, bh = 60, 800, 980, 640
panel(bx0 - 30, by0 - 55, bw + 60, bh + 120, u"B. 端视图（Z 宽度 × Y 高度）—— 看两侧墙与隔断")
trB, boxB = plot((min(zs) - 200, max(zs) + 200, min(ys) - 150, max(ys) + 150),
                 bx0 + 90, by0 + 20, bw - 140, bh - 60)
for z in range(3):
    lo, hi = [(3000, 4100), (4100, 6300), (6300, 7300)][z]
    p1 = trB(boxB[0], lo); p2 = trB(boxB[1], hi)
    rect(d, p1[0], p2[1], p2[0], p1[1], fill=ZONE_COL[z])
for b in bodies:
    x1, y1 = trB(b["cz"] - b["lz"] / 2, b["cy"] - b["ly"] / 2)
    x2, y2 = trB(b["cz"] + b["lz"] / 2, b["cy"] + b["ly"] / 2)
    if abs(x2 - x1) < 1: x2 = x1 + 1
    if abs(y2 - y1) < 1: y2 = y1 + 1
    if b["is_shell"]:
        rect(d, x1, y1, x2, y2, outline=SHELL_COL, width=2)
    else:
        rect(d, x1, y1, x2, y2, outline=(70, 80, 95), width=1)
for val in (9700, 10150, 10830, 11500, 12000):
    p = trB(boxB[0], 5000)
    px, _ = trB(val, 5000)
    d.line([px, by0 + bh - 40, px, by0 + bh - 30], fill=(90, 90, 100), width=2)
    d.text((px - 22, by0 + bh - 26), u"%d" % val, font=f_axis, fill=(60, 60, 70))
d.text((bx0 + 90, by0 + bh + 25), u"Z (mm) →   9521 … 12136  (2.62 m，两侧墙在 9650 / 12007)", font=f_axis, fill=(60, 60, 70))
d.text((bx0 + 6, by0 + 10), u"Y↑", font=f_axis, fill=(60, 60, 70))

# ---------------- 面板 C：等轴测示意
cx0, cy0, cw, ch = 1080, 800, 960, 640
panel(cx0 - 30, cy0 - 55, cw + 60, ch + 120, u"C. 等轴测示意 —— 三层分区与箱体轮廓")

ox, oy = cx0 + 190, cy0 + 470
L, D, Hh = 520, 300, 250          # 长、宽、高（画布像素）
kx, ky = 0.55, 0.30               # 等轴测压缩
def iso(u, v, w):
    """u: 长度(0..1)  v: 宽度(0..1)  w: 高度(0..1)"""
    return (ox + u * L + v * D * kx, oy - v * D * ky - w * Hh)

# 三层（按 Y 比例：3595~4100 A, 4100~6300 B, 6300~6932 C）
yr = [(3595, 4100), (4100, 6300), (6300, 6932)]
ymin, ymax = 3595.0, 6932.0
for z in range(3):
    w0 = (yr[z][0] - ymin) / (ymax - ymin)
    w1 = (yr[z][1] - ymin) / (ymax - ymin)
    for v in (0.0, 1.0):
        p1 = iso(0, v, w0); p2 = iso(1, v, w0)
        d.line([p1, p2], fill=(120, 120, 130), width=2)
    for u in (0.0, 1.0):
        p1 = iso(u, 0, w0); p2 = iso(u, 1, w0)
        d.line([p1, p2], fill=(120, 120, 130), width=2)
# 前面 A 层色块
pa = [iso(0, 0, 0), iso(1, 0, 0), iso(1, 0, (4100 - ymin) / (ymax - ymin)), iso(0, 0, (4100 - ymin) / (ymax - ymin))]
pb = [iso(0, 0, (4100 - ymin) / (ymax - ymin)), iso(1, 0, (4100 - ymin) / (ymax - ymin)),
      iso(1, 0, (6300 - ymin) / (ymax - ymin)), iso(0, 0, (6300 - ymin) / (ymax - ymin))]
pc = [iso(0, 0, (6300 - ymin) / (ymax - ymin)), iso(1, 0, (6300 - ymin) / (ymax - ymin)),
      iso(1, 0, 1), iso(0, 0, 1)]
for poly, col in ((pa, A_COL), (pb, B_COL), (pc, C_COL)):
    d.polygon(poly, fill=col, outline=(90, 95, 105))
# 侧面
ps = [iso(1, 0, 0), iso(1, 1, 0), iso(1, 1, 1), iso(1, 0, 1)]
d.polygon(ps, fill=(226, 228, 232), outline=(90, 95, 105))
pt = [iso(0, 0, 1), iso(1, 0, 1), iso(1, 1, 1), iso(0, 1, 1)]
d.polygon(pt, fill=(238, 240, 243), outline=(90, 95, 105))

for z, name in enumerate(ZONE_NAME):
    w0 = (yr[z][0] - ymin) / (ymax - ymin)
    w1 = (yr[z][1] - ymin) / (ymax - ymin)
    p = iso(1.02, 1.02, (w0 + w1) / 2)
    d.line([iso(1, 0, (w0 + w1) / 2), p], fill=(60, 60, 70), width=2)
    d.text((p[0] + 6, p[1] - 10), name, font=f_lbl, fill=(20, 20, 24))
d.text((cx0 + 30, cy0 + ch - 30), u"箱体 ≈ X:12.25 m  Z:2.62 m  Y:2.60 m；上部结构 Y 6.30~6.93 m",
       font=f_tiny, fill=(70, 70, 80))

# ---------------- 图例
lg = [u"■ A 底部（Y<4100，171 体）", u"■ B 箱体（4100~6300，51 体）",
      u"■ C 上部（Y>6300，68 体）", u"□ 红色粗框 = 壳体（10 个，2.5/3 mm）"]
col = [A_COL, B_COL, C_COL, (255, 255, 255)]
for i, text in enumerate(lg):
    px = 60 + i * 470
    rect(d, px, H - 90, px + 22, H - 68, fill=col[i], outline=(90, 90, 100))
    d.text((px + 30, H - 92), text, font=f_tiny, fill=TXT)

d.text((60, 16), u"集装箱模型结构示意（按真实坐标投影，非比例示意）", font=f_title, fill=(16, 16, 20))
img.save(OUT)
print("saved", OUT, img.size)
