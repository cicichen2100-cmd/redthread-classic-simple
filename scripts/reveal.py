#!/usr/bin/env python3
"""Animate a fixed set of wishes inside the keyed upper silhouette."""
import argparse
from functools import lru_cache
import math
from pathlib import Path
import random
import re
import shutil
import subprocess

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

ROOT = Path(__file__).resolve().parents[1]
FONT = ROOT / "assets" / "RedthreadHei-Light.ttf"
TITLE_FONT = ROOT / "assets" / "RedthreadHei-Bold.ttf"
WORDS = (ROOT / "wishes.txt").read_text(encoding="utf-8").split()
TITLE = "希望2027的我"
TITLE_SCALE = 1.2
INK = "#A52B23"
HEADING = "#8B201C"


def prepare(source):
    """Key the flat green on the plate. Never draw wishes outside its opaque core."""
    with Image.open(source) as photo:
        plate = ImageOps.exif_transpose(photo).convert("RGB")
    w, h = plate.size
    # Preserve aspect ratio. Only resample for video delivery.
    scale = min(1080 / w, 1440 / h)
    w, h = [2 * round(v * scale / 2) for v in (w, h)]
    plate = plate.resize((w, h), Image.Resampling.LANCZOS)
    top = plate.crop((0, 0, w, round(h * .62)))
    r, g, b = top.split()
    excess = ImageChops.subtract(g, ImageChops.lighter(r, b))
    solid = ImageChops.darker(excess.point(lambda p: 255 if p >= 122 else 0),
                               g.point(lambda p: 255 if p >= 165 else 0))
    # Track the main vertical run of green, allowing small deviations at the seam.
    strips = solid.resize((1, top.height), Image.Resampling.BOX).tobytes()
    runs = list(re.finditer(b"[\x0b-\xff]+", strips))
    if not runs:
        raise ValueError("上幅没有亮绿人形。请使用无字、上方为纯亮绿人形的双拼底图。")
    run = max(runs, key=lambda m: sum(m.group()))
    lo, hi = run.start(), run.end()
    if hi - lo < h * .10:
        raise ValueError("上幅没有足够的人形空间。请用头肩近景生成无字底图。")
    solid.paste(0, (0, 0, w, max(0, lo-10)))
    solid.paste(0, (0, min(top.height, hi+1), w, top.height))
    # Despill antialiased hair edges close to the key. Leave the rest of the photo intact.
    edge = solid.filter(ImageFilter.MaxFilter(9))
    alpha = ImageChops.darker(edge, excess.point(lambda p: min(255, max(0, (p-8)*2.3))))
    alpha.paste(0, (0, min(top.height, hi+1), w, top.height))
    despill = ImageChops.lighter(edge, excess.point(lambda p: 255 if p>38 else 0))
    despill.paste(0, (0, min(top.height, hi+1), w, top.height))
    clean = ImageChops.darker(g, ImageChops.lighter(r,b))
    top = Image.merge("RGB",(r, Image.composite(clean,g,despill), b))
    paper = Image.new("RGB", top.size, "#FFF6E6")
    top.paste(paper, (0, 0), alpha)
    plate.paste(top)
    return plate, solid.filter(ImageFilter.MinFilter(5))


@lru_cache(maxsize=48)
def face(size, is_title=False):
    return ImageFont.truetype(str(TITLE_FONT if is_title else FONT), size)


@lru_cache(maxsize=4096)
def extent(word, size):
    x0, y0, x1, y1 = face(size, word == TITLE).getbbox(word, anchor="lt")
    return x1-x0, y1-y0


def spans(mask, y, height, inset):
    """Intersect every scanline of a text band. Each returned interval fits wholly inside."""
    strip = mask.crop((0, y, mask.width, y+height))
    row = strip.resize((mask.width, 1), Image.Resampling.BOX).tobytes()
    return [(m.start()+inset, m.end()-inset) for m in re.finditer(b"\xff+", row)
            if m.end()-m.start() > 2*inset]


def layout(mask):
    x0, top, x1, bottom = mask.getbbox()
    w = mask.width
    height = bottom-top
    goal = top + height*.59
    rng = random.Random(2027)
    sizes = range(max(14, round(w*.032)), max(8, round(w*.011))-1, -1)
    best = None
    for size in sizes:
        gap = max(3, round(size*.48))
        inset = max(2, round(size*.22))
        step = round(size*1.29)
        rows = height//step
        if rows < 6:
            continue
        y0 = top + (height-rows*step)//2
        heading_size = round(size * TITLE_SCALE)
        tw, th = extent(TITLE, heading_size)
        places = []
        # The slightly larger title fits one row, with room for words on either side.
        for i in range(1, rows-1):
            ty = y0 + i*step + (step-th)//2
            for l, r in spans(mask, ty, th, inset):
                if r-l >= tw:
                    score = abs(ty+th/2-goal) - .09*(r-l)
                    places.append((score, i, (l+r-tw)//2, ty))
        if not places:
            continue
        _, skip, tx, ty = min(places)
        center = tx+tw/2, ty+th/2
        bins = []
        def add(l, r, y):
            if r-l >= size*1.9:
                bins.append([l, r, y, [], 0])
        for i in range(rows):
            if i == skip:
                continue
            y = y0+i*step+(step-size)//2
            for l,r in spans(mask, y, size, inset):
                add(l, r, y)
        # Short side cells keep the title embedded in the cloud, even on broad shoulders.
        y = ty + (th-size)//2
        for l,r in spans(mask, y, size, inset):
            add(l, min(r, tx-gap), y)
            add(max(l, tx+tw+gap), r, y)
        if sum(r-l+gap for l,r,*_ in bins) < .88*sum(extent(s,size)[0]+gap for s in WORDS):
            continue
        # Pack long words first, then fill the narrow head and neck with short ones.
        for word in sorted(WORDS, key=len, reverse=True):
            width = extent(word, size)[0]
            possible = [b for b in bins if b[1]-b[0]-b[4] >= width]
            if possible:
                cell = min(possible, key=lambda b: (b[4]+width+gap)/(b[1]-b[0]+gap))
                cell[3].append((word, width))
                cell[4] += width+gap
        filled = sum(len(b[3]) for b in bins)
        if best is None or filled > best[0]:
            best = filled, size, bins, (TITLE,tx,ty,heading_size), center
        if filled == len(WORDS):
            break
    if not best or best[0] < 5:
        raise ValueError("人形过窄。请把上方人物放大为头肩近景后再生成。")
    _, size, bins, title, (cx,cy) = best
    slots = []
    for l,r,y,items,_ in bins:
        if not items:
            continue
        rng.shuffle(items)
        space = r-l-sum(width for word,width in items)
        sep = min(space/max(1,len(items)-1), size*1.18)
        x = l + (space-sep*(len(items)-1))/2
        for word,width in items:
            distance = math.hypot(x+width/2-cx, (y+size/2-cy)*1.05)
            slots.append((distance+rng.uniform(-size,size), round(x), y, width))
            x += width+sep
    # Short wishes near the title come first. Each word is revealed in a single step.
    pools = {}
    used = {s for b in bins for s,_ in b[3]}
    for word in WORDS:
        if word in used:
            pools.setdefault(extent(word,size)[0], []).append(word)
    plan = [title]
    for _,x,y,width in sorted(slots):
        word = pools[width].pop(0)
        _, wh = extent(word,size)
        plan.append((word,x,y+(size-wh)//2,size))
    order = {word:i for i,word in enumerate([TITLE]+WORDS[:3])}
    return sorted(plan, key=lambda item:order.get(item[0],4))

def paint(canvas, item, first=False):
    word, x, y, size = item
    font = face(size, word == TITLE)
    offset = font.getbbox(word, anchor="lt")[0]
    ImageDraw.Draw(canvas).text((x-offset,y), word, anchor="lt", font=font,
                                fill=HEADING if first else INK)


def ffmpeg_exe():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        from imageio_ffmpeg import get_ffmpeg_exe
        return get_ffmpeg_exe()
    except (ImportError, OSError, RuntimeError):
        return None


def mp4(image, plan, path, exe):
    # ~0.18 s per step. Send only the distinct poses plus the title and end holds.
    cmd = [exe, "-hide_banner","-loglevel","error","-y","-f","rawvideo",
           "-pix_fmt","rgb24","-s",f"{image.width}x{image.height}", "-framerate","11/2",
           "-i","pipe:0","-an","-vf","fps=30","-c:v","libx264","-preset","veryfast",
           "-crf","16","-pix_fmt","yuv420p","-movflags","+faststart",str(path)]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE) as proc:
        try:
            for i, item in enumerate(plan):
                paint(image,item,i==0)
                frame = image.tobytes()
                count = 7 if i == 0 else 10 if i == len(plan)-1 else 1
                for _ in range(count):
                    proc.stdin.write(frame)
        finally:
            proc.stdin.close()
        if proc.wait():
            raise RuntimeError("MP4 编码未完成")


def gif(image, plan, path):
    # Pillow-only fallback. Store local updates so memory stays bounded.
    from PIL import GifImagePlugin
    result = image.copy()
    for i, item in enumerate(plan):
        paint(result, item, i==0)
    palette = result.quantize(256,method=Image.Quantize.MEDIANCUT)
    with path.open("wb") as f:
        for i, item in enumerate(plan):
            paint(image,item,i==0)
            if i == 0:
                x=y=0
                part=image
            else:
                word,x,y,size=item
                w,h=extent(word,size)
                part=image.crop((x,y,x+w,y+h))
            part=part.quantize(palette=palette,dither=Image.Dither.NONE)
            if not i:
                for chunk in GifImagePlugin.getheader(part,info={"loop":0},palette=palette.getpalette())[0]:
                    f.write(chunk)
            delay = 1270 if i==0 else 1820 if i==len(plan)-1 else 180
            for chunk in GifImagePlugin.getdata(part,offset=(x,y),duration=delay,disposal=1):
                f.write(chunk)
        f.write(b";")


def main():
    p=argparse.ArgumentParser(description="在亮绿人形内逐词显示中文愿望。")
    p.add_argument("plate",type=Path,help="AI 生成的无字双拼底图")
    p.add_argument("--out",type=Path,default=Path("result"))
    p.add_argument("--gif",action="store_true",help="仅用 Pillow 导出 GIF")
    args=p.parse_args()
    image,mask=prepare(args.plate)
    plan=layout(mask)
    out=args.out
    out.mkdir(parents=True,exist_ok=True)
    exe=None if args.gif else ffmpeg_exe()
    target=out/"2027.mp4"
    if exe:
        try:
            mp4(image.copy(),plan,target,exe)
        except (OSError, RuntimeError):
            exe=None
    if not exe:
        target=out/"2027.gif"
        gif(image.copy(),plan,target)
    for i, item in enumerate(plan):
        paint(image,item,i==0)
    image.save(out/"cover.jpg",quality=96,subsampling=0)
    print(target.resolve())


if __name__=="__main__":
    main()
