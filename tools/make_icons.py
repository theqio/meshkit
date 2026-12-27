# -*- coding: utf-8 -*-
from PIL import Image, ImageDraw
import os

out = os.path.join(os.environ['APPDATA'], r'Ansys\v221\ACT\extensions\MeshKit\images')
os.makedirs(out, exist_ok=True)

def icon(name, bg, fg, kind):
    S = 32
    img = Image.new('RGBA', (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([1, 1, S - 2, S - 2], radius=5, fill=bg)
    if kind == 'run':
        d.polygon([(10, 8), (24, 16), (10, 24)], fill=fg)
    elif kind == 'check':
        d.line([(7, 17), (13, 23), (25, 9)], fill=fg, width=4)
    else:
        for i, h in enumerate([8, 14, 20, 11]):
            x = 7 + i * 5
            d.rectangle([x, 26 - h, x + 3, 25], fill=fg)
    img.save(os.path.join(out, name + '.png'))

icon('run_all', (0, 110, 190, 255), (255, 255, 255, 255), 'run')
icon('check',   (0, 140, 90, 255),  (255, 255, 255, 255), 'check')
icon('report',  (190, 110, 0, 255), (255, 255, 255, 255), 'chart')
print('icons ->', out)
