# -*- coding: utf-8 -*-
"""
make_schematic2.py —— 结构示意图 v2
  以【组件】为单位（不是单个体）：
    - 具名零件（24 个）= 1 个组件
    - 根节点下的无名实体 = 按"尺寸族"合并成 1 个组件（同一族视为同一类结构件）
输出：reports/结构示意图_v2.png
"""
import io, os
from PIL import Image, ImageDraw, ImageFont

ROOT = r"D:\ai\meshkit"
SRC = os.path.join(ROOT, "reports", "_last_structure.txt")
OUT = os.path.join(ROOT, "reports", "结构示意图_v2.png")
FONT = r"C:\Windows\Fonts\msyh.ttc"

A_COL = (170, 202, 234)
B_COL = (246, 197, 132)
C_COL = (170, 220, 172)
SHELL = (200, 40, 40)
BG = (252, 252, 253)
EDGE = (62, 72, 88)

def F(sz):
    try: return ImageFont.truetype(FONT, sz)
    except Exception: return ImageFont.load_default()

def rect(dr, x1, y1, x2, y2, **kw):
    a, b = min(x1, x2), max(x1, x2); c, e = min(y1, y2), max(y1, y2)
    if b - a < 1.5: b = a + 1.5
    if e - c < 1.5: e = c + 1.5
    dr.rectangle([a, c, b, e], **kw)

def fl(v):
    try: return float(v)
    except Exception: return 0.0

# ---------------- 读数据
bodies = []
for line in io.open(SRC, encoding="utf-8").read().splitlines():
    if not line or line.startswith("=") or line.startswith("###"): continue
    f = line.split("\t")
    if f[0] == "BODY" and len(f) >= 12:
        bodies.append(dict(part=f[1], full=f[2], leaf=f[3], shell=("urfac" in f[3]),
                           lx=fl(f[4]), ly=fl(f[5]), lz=fl(f[6]), vol=fl(f[7]),
                           cx=fl(f[8]), cy=fl(f[9]), cz=fl(f[10]), thick=fl(f[11])))

def zone(cy):
    return 0 if cy < 4100 else (1 if cy < 6300 else 2)

# ---------------- 归并成"组件"
units = {}
for b in bodies:
    if b["part"] == u"(根)":
        key = u"根·%d×%d×%d" % (round(b["lx"]), round(b["ly"]), round(b["lz"]))
        label = u"结构件 %d×%d×%d" % (round(b["lx"]), round(b["ly"]), round(b["lz"]))
    else:
        key = b["part"]
        label = b["part"]
    u = units.setdefault(key, dict(label=label, part=b["part"], bodies=[], shell=False))
    u["bodies"].append(b)
    u["shell"] = u["shell"] or b["shell"]

for u in units.values():
    bs = u["bodies"]
    u["n"] = len(bs)
    u["x0"] = min(b["cx"] - b["lx"] / 2 for b in bs); u["x1"] = max(b["cx"] + b["lx"] / 2 for b in bs)
    u["y0"] = min(b["cy"] - b["ly"] / 2 for b in bs); u["y1"] = max(b["cy"] + b["ly"] / 2 for b in bs)
    u["z0"] = min(b["cz"] - b["lz"] / 2 for b in bs); u["z1"] = max(b["cz"] + b["lz"] / 2 for b in bs)
    u["vol"] = sum(b["vol"] for b in bs)
    u["cy"] = (u["y0"] + u["y1"]) / 2

# 组件排序：先按层，再按体积（大的先编号）
ordered = sorted(units.values(), key=lambda u: (zone(u["cy"]), -u["vol"]))
for i, u in enumerate(ordered, 1):
    u["no"] = i

W, H = 2400, 2000
img = Image.new("RGB", (W, H), BG)
d = ImageDraw.Draw(img)
fT, fH, fL, fS, fX = F(38), F(26), F(20), F(16), F(17)
TXT = (26, 26, 30)

d.text((60, 24), u"集装箱模型结构示意图（按组件绘制；红色粗框 = 壳体）", font=fT, fill=TXT)

def panel(x0, y0, w, h, title):
    rect(d, x0, y0, x0 + w, y0 + h, outline=(160, 162, 170), width=2)
    d.text((x0 + 16, y0 + 10), title, font=fH, fill=TXT)

def mapper(x0, y0, w, h, bbox):
    xmin, xmax, ymin, ymax = bbox
    def tr(u, v):
        return (x0 + (u - xmin) / (xmax - xmin) * w,
                y0 + h - (v - ymin) / (ymax - ymin) * h)
    return tr

xs = [b["cx"] for b in bodies]; ys = [b["cy"] for b in bodies]; zs = [b["cz"] for b in bodies]
bands = [(3400, 4100), (4100, 6300), (6300, 7000)]
BAND_COL = (A_COL, B_COL, C_COL)
BAND_TXT = (u"A 底部", u"B 箱体", u"C 上部")

# ================= 面板 A：X-Y
ax, ay, aw, ah = 70, 110, 2260, 700
panel(ax - 40, ay - 60, aw + 80, ah + 150, u"① 侧视图（X 长度 × Y 高度）：从上往下看三层")
trA = mapper(ax + 60, ay + 40, aw - 120, ah - 90,
             (min(xs) - 400, max(xs) + 500, 3400, 7000))
for i, (lo, hi) in enumerate(bands):
    p1 = trA(min(xs) - 400, lo); p2 = trA(max(xs) + 500, hi)
    rect(d, p1[0], p2[1], p2[0], p1[1], fill=BAND_COL[i])
    d.text((ax + 8, (p1[1] + p2[1]) / 2 - 10), BAND_TXT[i], font=fL, fill=(20, 20, 24))

for u in ordered:
    p1 = trA(u["x0"], u["y0"]); p2 = trA(u["x1"], u["y1"])
    if u["shell"]:
        rect(d, p1[0], p1[1], p2[0], p2[1], outline=SHELL, width=3)
    else:
        rect(d, p1[0], p1[1], p2[0], p2[1], outline=EDGE, width=1)
# 编号（只标体积最大的 12 个）
for u in sorted(ordered, key=lambda z: -z["vol"])[:12]:
    p = trA((u["x0"] + u["x1"]) / 2, (u["y0"] + u["y1"]) / 2)
    d.text((p[0] - 8, p[1] - 9), u"%d" % u["no"], font=fS, fill=(150, 20, 20))
for val in (3600, 4100, 5200, 6300, 6900):
    p = trA(min(xs) - 400, val)
    d.text((ax + 20, p[1] - 9), u"%d" % val, font=fX, fill=(55, 55, 65))
d.text((ax + 60, ay + ah + 30), u"X (mm) →  -871 … 11381（12.25 m）", font=fX, fill=(55, 55, 65))
d.text((ax - 34, ay + 34), u"Y↑", font=fX, fill=(55, 55, 65))

# ================= 面板 B：Z-Y
bx, by, bw, bh = 70, 940, 1000, 860
panel(bx - 40, by - 60, bw + 80, bh + 130, u"② 端视图（Z 宽度 × Y 高度）：看两侧墙/隔断")
trB = mapper(bx + 70, by + 40, bw - 130, bh - 90,
             (min(zs) - 200, max(zs) + 200, 3400, 7000))
for i, (lo, hi) in enumerate(bands):
    p1 = trB(min(zs) - 200, lo); p2 = trB(max(zs) + 200, hi)
    rect(d, p1[0], p2[1], p2[0], p1[1], fill=BAND_COL[i])
for u in ordered:
    p1 = trB(u["z0"], u["y0"]); p2 = trB(u["z1"], u["y1"])
    if u["shell"]:
        rect(d, p1[0], p1[1], p2[0], p2[1], outline=SHELL, width=3)
    else:
        rect(d, p1[0], p1[1], p2[0], p2[1], outline=EDGE, width=1)
for val in (9700, 10150, 10830, 11500, 12000):
    p = trB(val, 3400)
    d.text((p[0] - 26, by + bh - 34), u"%d" % val, font=fX, fill=(55, 55, 65))
d.text((bx + 70, by + bh + 6), u"Z (mm) →  9521 … 12136（2.62 m）；两侧墙 ≈ 9650 / 12007", font=fX, fill=(55, 55, 65))
d.text((bx - 4, by + 34), u"Y↑", font=fX, fill=(55, 55, 65))

# ================= 面板 C：等轴测
cx, cy, cwp, chp = 1150, 940, 1180, 860
panel(cx - 40, cy - 60, cwp + 80, chp + 130, u"③ 等轴测：箱体轮廓与三层高度分配")
ox, oy = cx + 230, cy + 620
L, D, Hh = 600, 330, 330
kx, ky = 0.52, 0.28
def iso(u, v, w):
    return (ox + u * L + v * D * kx, oy - v * D * ky - w * Hh)
yo0, yo1 = 3595.0, 6932.0
def wof(y): return (y - yo0) / (yo1 - yo0)
for v in (0.0, 1.0):
    d.line([iso(0, v, 0), iso(1, v, 0)], fill=(120, 122, 132), width=2)
    d.line([iso(0, v, 1), iso(1, v, 1)], fill=(120, 122, 132), width=2)
for uu in (0.0, 1.0):
    d.line([iso(uu, 0, 0), iso(uu, 1, 0)], fill=(120, 122, 132), width=2)
    d.line([iso(uu, 0, 1), iso(uu, 1, 1)], fill=(120, 122, 132), width=2)
for uu in (0.0, 1.0):
    for vv in (0.0, 1.0):
        d.line([iso(uu, vv, 0), iso(uu, vv, 1)], fill=(120, 122, 132), width=2)
# 三个色块（前立面）
faces = []
for i, (lo, hi) in enumerate(bands):
    faces.append(([iso(0, 0, wof(lo)), iso(1, 0, wof(lo)), iso(1, 0, wof(hi)), iso(0, 0, wof(hi))], BAND_COL[i]))
for poly, col in faces:
    d.polygon(poly, fill=col, outline=(90, 95, 105))
d.polygon([iso(1, 0, 0), iso(1, 1, 0), iso(1, 1, 1), iso(1, 0, 1)], fill=(228, 230, 234), outline=(90, 95, 105))
d.polygon([iso(0, 0, 1), iso(1, 0, 1), iso(1, 1, 1), iso(0, 1, 1)], fill=(240, 241, 244), outline=(90, 95, 105))
for i, (lo, hi) in enumerate(bands):
    ymid = (lo + hi) / 2
    p = iso(1, 0, wof(ymid))
    d.line([p, (p[0] + 40, p[1])], fill=(50, 50, 60), width=2)
    d.text((p[0] + 46, p[1] - 12), u"%s  Y %d~%d" % (BAND_TXT[i], lo, hi), font=fL, fill=TXT)
d.text((cx + 40, cy + chp - 26), u"箱体：X 12.25 m × Z 2.62 m × Y 2.60 m；上部结构 Y 6.30~6.93 m",
       font=fS, fill=(70, 70, 80))

# ================= 图例：组件清单
lx, ly = 1150, 1150
d.text((lx, ly), u"组件编号（按层分组、体积从大到小；共 %d 个组件）" % len(ordered), font=fH, fill=TXT)
ly += 40
for grp, name in enumerate(BAND_TXT):
    sub = [u for u in ordered if zone(u["cy"]) == grp]
    d.text((lx, ly), u"%s —— %d 个组件" % (name, len(sub)), font=fL, fill=(20, 20, 24))
    ly += 30
    for u in sub:
        mark = u"◆" if u["shell"] else u"·"
        d.text((lx + 16, ly), u"%s%2d  %-26s %3d 体   %d×%d×%d" %
               (mark, u["no"], u["label"][:26], u["n"],
                round(u["x1"] - u["x0"]), round(u["y1"] - u["y0"]), round(u["z1"] - u["z0"])),
               font=fS, fill=(50, 50, 60))
        ly += 24
        if ly > 1930:
            break
    if ly > 1930:
        break

img.save(OUT)
print("saved", OUT, img.size, "units", len(ordered))
