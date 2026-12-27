# -*- coding: utf-8 -*-
"""
make_schematic3.py —— 结构示意图 v3（干净版式）
  布局：标题 → ①X-Y 侧视 → ②Z-Y 端视 + ③等轴测 → ④组件清单表
  以【组件】为单位：具名零件 = 1 组件；根节点无名实体按尺寸族合并
"""
import io, os
from PIL import Image, ImageDraw, ImageFont

ROOT = r"D:\ai\meshkit"
SRC = os.path.join(ROOT, "reports", "_last_structure.txt")
OUT = os.path.join(ROOT, "reports", "结构示意图_v3.png")
FONT = r"C:\Windows\Fonts\msyh.ttc"

A_COL = (172, 203, 235); B_COL = (247, 199, 136); C_COL = (172, 221, 174)
SHELL = (198, 40, 40); BG = (252, 252, 253); EDGE = (62, 72, 88); TXT = (26, 26, 30)
BANDS = [(3400, 3748), (3748, 6664), (6664, 7000)]
BAND_COL = (A_COL, B_COL, C_COL); BAND_TXT = (u"下部", u"中部（含全部壳体）", u"上部")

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

bodies = []
for line in io.open(SRC, encoding="utf-8").read().splitlines():
    if not line or line.startswith("=") or line.startswith("###"): continue
    f = line.split("\t")
    if f[0] == "BODY" and len(f) >= 12:
        bodies.append(dict(part=f[1], leaf=f[3], shell=("urfac" in f[3]),
                           lx=fl(f[4]), ly=fl(f[5]), lz=fl(f[6]), vol=fl(f[7]),
                           cx=fl(f[8]), cy=fl(f[9]), cz=fl(f[10])))

def zone(cy): return 0 if cy < 3748 else (1 if cy < 6664 else 2)

units = {}
for b in bodies:
    if b["part"] == u"(根)":
        key = u"根·%d×%d×%d" % (round(b["lx"]), round(b["ly"]), round(b["lz"]))
        label = u"结构件 %d×%d×%d" % (round(b["lx"]), round(b["ly"]), round(b["lz"]))
    else:
        key = b["part"]; label = b["part"]
    u = units.setdefault(key, dict(label=label, bodies=[], shell=False))
    u["bodies"].append(b); u["shell"] = u["shell"] or b["shell"]

for u in units.values():
    bs = u["bodies"]; u["n"] = len(bs)
    u["x0"] = min(b["cx"] - b["lx"]/2 for b in bs); u["x1"] = max(b["cx"] + b["lx"]/2 for b in bs)
    u["y0"] = min(b["cy"] - b["ly"]/2 for b in bs); u["y1"] = max(b["cy"] + b["ly"]/2 for b in bs)
    u["z0"] = min(b["cz"] - b["lz"]/2 for b in bs); u["z1"] = max(b["cz"] + b["lz"]/2 for b in bs)
    u["vol"] = sum(b["vol"] for b in bs); u["cy"] = (u["y0"] + u["y1"]) / 2

ordered = sorted(units.values(), key=lambda u: (zone(u["cy"]), -u["vol"]))
xs = [b["cx"] for b in bodies]; ys = [b["cy"] for b in bodies]; zs = [b["cz"] for b in bodies]

W, H = 2400, 2180
img = Image.new("RGB", (W, H), BG)
d = ImageDraw.Draw(img)
fT, fH, fL, fS, fX = F(40), F(26), F(21), F(17), F(18)

d.text((60, 22), u"集装箱模型结构示意（按组件绘制）", font=fT, fill=TXT)
d.text((60, 74), u"红色粗框 = 壳体（10 个：波纹板中面 2.5 mm ×4、两侧隔断中面 3 mm ×6）　"
                 u"颜色带 = 三层分区（A 底部 / B 箱体 / C 上部）", font=fS, fill=(80, 80, 90))

def panel(x0, y0, w, h, title):
    rect(d, x0, y0, x0 + w, y0 + h, outline=(158, 160, 168), width=2)
    d.text((x0 + 16, y0 + 8), title, font=fH, fill=TXT)

def mapper(x0, y0, w, h, bbox):
    xmin, xmax, ymin, ymax = bbox
    return lambda u, v: (x0 + (u - xmin)/(xmax - xmin)*w, y0 + h - (v - ymin)/(ymax - ymin)*h)

# ---------- ① X-Y
ax, ay, aw, ah = 60, 120, 2280, 620
panel(ax, ay, aw, ah, u"① 侧视图：X 长度 × Y 高度（Y 向上为高度）")
trA = mapper(ax + 175, ay + 45, aw - 235, ah - 85, (min(xs) - 500, max(xs) + 520, 3400, 7000))
for i, (lo, hi) in enumerate(BANDS):
    p1 = trA(min(xs) - 500, lo); p2 = trA(max(xs) + 520, hi)
    rect(d, p1[0], p2[1], p2[0], p1[1], fill=BAND_COL[i])
    d.text((ax + 10, (p1[1] + p2[1])/2 - 11), BAND_TXT[i], font=fL, fill=(18, 18, 22))
for u in ordered:
    p1 = trA(u["x0"], u["y0"]); p2 = trA(u["x1"], u["y1"])
    rect(d, p1[0], p1[1], p2[0], p2[1],
         outline=SHELL if u["shell"] else EDGE, width=3 if u["shell"] else 1)
for val in (3600, 3748, 5000, 6664, 6900):
    p = trA(min(xs) - 500, val)
    d.text((ax + 150, p[1] - 10), u"%d" % val, font=fX, fill=(55, 55, 65))
d.text((ax + 120, ay + ah - 26), u"X (mm) →　-871 … 11381（12.25 m）", font=fX, fill=(55, 55, 65))
d.text((ax + 6, ay + 40), u"Y↑", font=fX, fill=(55, 55, 65))

# ---------- ② Z-Y
bx, by, bw, bh = 60, 780, 1010, 700
panel(bx, by, bw, bh, u"② 端视图：Z 宽度 × Y 高度")
trB = mapper(bx + 80, by + 45, bw - 130, bh - 90, (min(zs) - 250, max(zs) + 250, 3400, 7000))
for i, (lo, hi) in enumerate(BANDS):
    p1 = trB(min(zs) - 250, lo); p2 = trB(max(zs) + 250, hi)
    rect(d, p1[0], p2[1], p2[0], p1[1], fill=BAND_COL[i])
for u in ordered:
    p1 = trB(u["z0"], u["y0"]); p2 = trB(u["z1"], u["y1"])
    rect(d, p1[0], p1[1], p2[0], p2[1],
         outline=SHELL if u["shell"] else EDGE, width=3 if u["shell"] else 1)
for val in (9700, 10830, 12000):
    p = trB(val, 3400)
    d.text((p[0] - 26, by + bh - 42), u"%d" % val, font=fX, fill=(55, 55, 65))
d.text((bx + 80, by + bh - 12), u"Z (mm) →　9521 … 12136（2.62 m，两侧墙 ≈9650 / 12007）", font=fX, fill=(55, 55, 65))
d.text((bx + 8, by + 40), u"Y↑", font=fX, fill=(55, 55, 65))


# ---------- ③ 等轴测
cx0, cy0, cw0, ch0 = 1110, 780, 1230, 700
panel(cx0, cy0, cw0, ch0, u"③ 等轴测：箱体轮廓与三层高度")
ox, oy = cx0 + 250, cy0 + 470
L, D, Hh = 640, 330, 330; kx, ky = 0.52, 0.28
def iso(u, v, w): return (ox + u*L + v*D*kx, oy - v*D*ky - w*Hh)
yo0, yo1 = 3595.0, 6932.0
def wof(y): return (y - yo0) / (yo1 - yo0)
for v in (0.0, 1.0):
    d.line([iso(0, v, 0), iso(1, v, 0)], fill=(120, 122, 132), width=2)
    d.line([iso(0, v, 1), iso(1, v, 1)], fill=(120, 122, 132), width=2)
for uu in (0.0, 1.0):
    d.line([iso(uu, 0, 0), iso(uu, 1, 0)], fill=(120, 122, 132), width=2)
    d.line([iso(uu, 0, 1), iso(uu, 1, 1)], fill=(120, 122, 132), width=2)
    d.line([iso(uu, 0, 0), iso(uu, 0, 1)], fill=(120, 122, 132), width=2)
for i, (lo, hi) in enumerate(BANDS):
    poly = [iso(0, 0, wof(lo)), iso(1, 0, wof(lo)), iso(1, 0, wof(hi)), iso(0, 0, wof(hi))]
    d.polygon(poly, fill=BAND_COL[i], outline=(90, 95, 105))
d.polygon([iso(1, 0, 0), iso(1, 1, 0), iso(1, 1, 1), iso(1, 0, 1)], fill=(228, 230, 234), outline=(90, 95, 105))
d.polygon([iso(0, 0, 1), iso(1, 0, 1), iso(1, 1, 1), iso(0, 1, 1)], fill=(240, 241, 244), outline=(90, 95, 105))
for i, (lo, hi) in enumerate(BANDS):
    p = iso(1, 0, wof((lo + hi) / 2))
    d.line([p, (p[0] + 34, p[1])], fill=(50, 50, 60), width=2)
    d.text((p[0] + 40, p[1] - 12), u"%s　Y %d~%d" % (BAND_TXT[i], lo, hi), font=fL, fill=TXT)
d.text((cx0 + 40, cy0 + ch0 - 34), u"下边界 3748 = 壳体最低边缘；上边界 6664 = 壳体最高边缘（壳体一律不切）", font=fS, fill=(70, 70, 80))

# ---------- ④ 组件清单（规整网格）
tx, ty = 60, 1505
d.text((tx, ty), u"④ 组件清单（%d 个组件，共 %d 个体）——按层分组、体积从大到小" % (len(ordered), len(bodies)),
       font=fH, fill=TXT)
ty += 40
d.text((tx, ty), u"◆ = 壳体组件（保持壳体）　· = 实体组件　格式：编号 名称  体数  包围尺寸(X×Y×Z)", font=fS, fill=(90, 90, 100))
ty += 32

rows = []
for grp, gname in enumerate(BAND_TXT):
    sub = [u for u in ordered if zone(u["cy"]) == grp]
    rows.append((u"── %s（%d 个组件）──" % (gname, len(sub)), True))
    for u in sub:
        mark = u"◆" if u["shell"] else u"·"
        rows.append((u"%s%-20s %3d体  %d×%d×%d" % (
            mark, u["label"][:20], u["n"],
            round(u["x1"]-u["x0"]), round(u["y1"]-u["y0"]), round(u["z1"]-u["z0"])), False))

ncol = 3
per = (len(rows) + ncol - 1) // ncol
col_w = 790
row_h = 25
for i, (text, is_head) in enumerate(rows):
    c = i // per
    r = i % per
    if c >= ncol: break
    x = tx + c * col_w
    y = ty + r * row_h
    d.text((x, y), text, font=(fL if is_head else fS),
           fill=((20, 20, 24) if is_head else (50, 50, 60)))

img.save(OUT)
print("saved", OUT, img.size, "rows", len(rows))