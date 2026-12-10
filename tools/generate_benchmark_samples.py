"""生成高仿真中文发票 Benchmark 压测集（固定随机种子，100% 精确真值）。

只使用项目已有依赖 Pillow / pypdf，不修改 invoice_workbench。
生成 30 份样本：18 份数电票图片、6 份传统票图片、4 份扫描 PDF、2 份带文字层 PDF。

用法：
  python tools/generate_benchmark_samples.py --output .test-tmp/bench-synth
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from io import BytesIO
from pathlib import Path
import argparse
import hashlib
import json
import os
import random
import sys

from PIL import Image, ImageDraw, ImageFilter, ImageFont
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (ArrayObject, DecodedStreamObject, DictionaryObject, NameObject,
                           NumberObject, TextStringObject)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from invoice_workbench.recognition import chinese_amount

FIELDS = ("number", "code", "date", "amount_cents", "buyer_name", "buyer_tax_id", "seller_name")
PAPER = (251, 253, 251)
INK = (26, 38, 37)
ACCENT = (10, 92, 86)
MUTED = (95, 112, 109)
RED = (192, 28, 28)
FONT_NAMES = ("msyhbd.ttc", "msyh.ttc", "simhei.ttf", "simsun.ttc", "simkai.ttf", "simfang.ttf")

CN_DIGITS = "零壹贰叁肆伍陆柒捌玖"


@dataclass
class Invoice:
    number: str
    code: str
    date: str
    amount_cents: int
    buyer_name: str
    buyer_tax_id: str
    seller_name: str
    seller_tax_id: str
    amount_style: int

    @property
    def date_display(self):
        year, month, day = self.date.split("-")
        return f"{year}年{int(month)}月{int(day)}日"

    @property
    def amount_text(self):
        return _format_amount(self.amount_cents, self.amount_style)

    @property
    def amount_upper(self):
        return _chinese_upper(self.amount_cents)

    def expected(self):
        return {"number": self.number, "code": self.code, "date": self.date,
                "amount_cents": self.amount_cents, "buyer_name": self.buyer_name,
                "buyer_tax_id": self.buyer_tax_id, "seller_name": self.seller_name}


@dataclass
class Fonts:
    title: ImageFont.FreeTypeFont
    body: ImageFont.FreeTypeFont
    small: ImageFont.FreeTypeFont
    legacy: ImageFont.FreeTypeFont
    bold: ImageFont.FreeTypeFont
    stamp: ImageFont.FreeTypeFont


# ---------------------------------------------------------------------------
# 字体
# ---------------------------------------------------------------------------

def find_fonts():
    windir = Path(os.environ.get("WINDIR") or os.environ.get("SystemRoot") or "C:/Windows")
    directory = windir / "Fonts"
    found = []
    for name in FONT_NAMES:
        path = directory / name
        if path.is_file():
            found.append(path)
    if not found:
        searched = "、".join(str(directory / name) for name in FONT_NAMES)
        raise SystemExit(f"未找到中文字体。已查找：{searched}。请安装常见 Windows 中文字体（simsun/msyh/simhei）后重试。")
    return found


def _load_font(paths, size):
    for path in paths:
        try:
            return ImageFont.truetype(str(path), size, index=0)
        except OSError:
            continue
    raise SystemExit(f"中文字体无法加载：{paths[0] if paths else '无'}")


def load_fonts():
    paths = find_fonts()
    by_name = {path.name.lower(): path for path in paths}
    bold_paths = [by_name[name] for name in ("msyhbd.ttc", "simhei.ttf", "msyh.ttc", "simsun.ttc")
                  if name in by_name]
    body_paths = [by_name[name] for name in ("msyh.ttc", "simsun.ttc", "simhei.ttf") if name in by_name]
    return Fonts(title=_load_font(bold_paths, 44), body=_load_font(body_paths, 25),
                 small=_load_font(body_paths, 21), legacy=_load_font(body_paths, 22),
                 bold=_load_font(bold_paths, 28), stamp=_load_font(bold_paths, 34))


# ---------------------------------------------------------------------------
# 真值
# ---------------------------------------------------------------------------

CITY_PREFIXES = (
    "深圳市南山区", "深圳市福田区", "上海市浦东新区", "北京市海淀区", "广州市天河区",
    "杭州市滨江区", "成都市高新区", "南京市建邺区", "武汉市东湖高新区", "苏州市工业园区",
)
BRANDS = ("远航", "恒信", "中科", "智联", "华创", "博远", "启明", "嘉禾", "瑞泰", "云帆",
          "星辰", "天成", "德胜", "新元", "广联", "安泰")
INDUSTRIES = ("供应链管理", "信息技术", "科技发展", "精密制造", "电子商务", "新材料",
              "智能装备", "医疗器械", "环保工程", "文化传媒", "数据服务", "工业设计")
SUFFIXES = ("有限公司", "股份有限公司", "集团有限公司", "有限责任公司")
FALLBACK_NAMES = (
    "深圳市前海深港合作区远航供应链管理有限公司",
    "上海浦东新区恒信信息技术服务有限公司",
    "北京海淀区中科智联科技发展股份有限公司",
    "广州市天河区南方精密制造集团有限公司",
    "杭州市滨江区云帆数据服务有限责任公司",
    "成都市高新区启明智能装备有限公司",
    "南京市建邺区嘉禾环保工程有限公司",
    "武汉市东湖高新区华创新材料有限公司",
    "苏州市工业园区博远工业设计有限公司",
    "深圳市福田区星辰文化传媒有限公司",
    "上海市浦东新区安泰医疗器械有限公司",
    "北京市朝阳区广联电子商务有限公司",
)


def _company(rng, used):
    for _ in range(1000):
        name = rng.choice(CITY_PREFIXES) + rng.choice(BRANDS) + rng.choice(INDUSTRIES) + rng.choice(SUFFIXES)
        if len(name) < 18:
            name = rng.choice(CITY_PREFIXES) + rng.choice(BRANDS) + rng.choice(INDUSTRIES) + "科技" + rng.choice(SUFFIXES)
        if len(name) < 18:
            name = rng.choice(CITY_PREFIXES) + rng.choice(BRANDS) + "数字" + rng.choice(INDUSTRIES) + rng.choice(SUFFIXES)
        if 18 <= len(name) <= 24 and name not in used:
            used.add(name)
            return name
    for name in FALLBACK_NAMES:
        if name not in used and 18 <= len(name) <= 24:
            used.add(name)
            return name
    raise RuntimeError("无法生成 18~24 字公司名称")


def _tax_id(rng, used):
    alphabet = "0123456789ABCDEFGHJKLMNPQRSTUVWXYZ"
    for _ in range(1000):
        value = "91" + "".join(rng.choice(alphabet) for _ in range(16))
        if not any(char.isalpha() for char in value):
            continue
        if value not in used:
            used.add(value)
            return value
    raise RuntimeError("无法生成唯一税号")


def _number(rng, used, legacy):
    for _ in range(1000):
        if legacy:
            value = f"{rng.randint(10_000_000, 99_999_999):08d}"
        else:
            value = "26" + "".join(rng.choice("0123456789") for _ in range(18))
        if value not in used:
            used.add(value)
            return value
    raise RuntimeError("无法生成唯一发票号码")


def _code(rng, used, legacy):
    if not legacy:
        return ""
    for _ in range(1000):
        length = rng.choice((10, 12))
        value = "0" + "".join(rng.choice("0123456789") for _ in range(length - 1))
        if value not in used:
            used.add(value)
            return value
    raise RuntimeError("无法生成唯一发票代码")


def make_invoice(rng, *, legacy, used_names, used_numbers, used_codes, used_taxes):
    amount = rng.randint(10_000, 5_000_000)
    year, month = 2026, rng.randint(1, 12)
    day = rng.randint(1, 28)
    return Invoice(
        number=_number(rng, used_numbers, legacy),
        code=_code(rng, used_codes, legacy),
        date=date(year, month, day).isoformat(),
        amount_cents=amount,
        buyer_name=_company(rng, used_names),
        buyer_tax_id=_tax_id(rng, used_taxes),
        seller_name=_company(rng, used_names),
        seller_tax_id=_tax_id(rng, used_taxes),
        amount_style=rng.randrange(6),
    )


def _format_amount(cents, style):
    whole, fraction = divmod(cents, 100)
    body = f"{whole:,}.{fraction:02d}" if style % 3 == 0 else f"{whole}.{fraction:02d}"
    currency = "￥" if style % 2 == 0 else "¥"
    return currency + body


def _four_cn(value):
    text = ""
    zero = False
    for unit, name in ((1000, "仟"), (100, "佰"), (10, "拾"), (1, "")):
        digit = (value // unit) % 10
        if digit:
            if zero and text:
                text += "零"
            text += CN_DIGITS[digit] + name
            zero = False
        elif text:
            zero = True
    return text


def _integer_cn(value):
    if value == 0:
        return "零"
    if value >= 10000:
        high, low = divmod(value, 10000)
        text = _four_cn(high) + "万"
        if low == 0:
            return text
        if low < 1000:
            text += "零"
        return text + _four_cn(low)
    return _four_cn(value)


def _chinese_upper(cents):
    whole, fraction = divmod(cents, 100)
    jiao, fen = divmod(fraction, 10)
    text = _integer_cn(whole) + "元"
    if jiao == 0 and fen == 0:
        text += "整"
    else:
        if jiao:
            text += CN_DIGITS[jiao] + "角"
        elif fen:
            text += "零"
        if fen:
            text += CN_DIGITS[fen] + "分"
    if chinese_amount(text) != cents:
        raise RuntimeError(f"中文大写金额生成不一致：{text} != {cents}")
    return text


# ---------------------------------------------------------------------------
# 绘制
# ---------------------------------------------------------------------------

def _center(draw, y, text, font, fill=INK):
    width = draw.textlength(text, font=font)
    draw.text(((1600 - width) / 2, y), text, font=font, fill=fill)


def _right(draw, right, y, text, font, fill=INK):
    width = draw.textlength(text, font=font)
    draw.text((right - width, y), text, font=font, fill=fill)


def _line(draw, y, color=(205, 218, 214), width=2):
    draw.line((70, y, 1530, y), fill=color, width=width)


def _base_canvas(fonts):
    image = Image.new("RGB", (1600, 1000), PAPER)
    draw = ImageDraw.Draw(image)
    draw.rectangle((40, 30, 1560, 970), outline=(190, 208, 203), width=3)
    _center(draw, 52, "电子发票（普通发票）", fonts.title, ACCENT)
    _center(draw, 108, "合成压测样本 · 仅用于本地识别评估", fonts.small, MUTED)
    return image, draw


def _draw_table(draw, fonts, y=520):
    _line(draw, y - 12)
    for x, text in ((90, "项目名称"), (720, "规格型号"), (920, "数量"), (1080, "单价"), (1320, "金额")):
        draw.text((x, y), text, font=fonts.small, fill=MUTED)
    _line(draw, y + 42)
    values = ((90, "技术服务费"), (720, "标准"), (920, "1"), (1080, "按次"), (1320, "见合计"))
    for x, text in values:
        draw.text((x, y + 60), text, font=fonts.small, fill=INK)
    _line(draw, y + 118)


def draw_shudian(invoice, fonts):
    image, draw = _base_canvas(fonts)
    draw.text((90, 160), f"发票号码：{invoice.number}", font=fonts.body, fill=INK)
    _right(draw, 1510, 160, f"开票日期：{invoice.date_display}", fonts.body, INK)
    _line(draw, 215)
    draw.text((90, 245), "购买方信息", font=fonts.bold, fill=ACCENT)
    draw.text((850, 245), "销售方信息", font=fonts.bold, fill=ACCENT)
    draw.text((90, 295), f"名称：{invoice.buyer_name}", font=fonts.body, fill=INK)
    draw.text((850, 295), f"名称：{invoice.seller_name}", font=fonts.body, fill=INK)
    draw.text((90, 345), f"纳税人识别号：{invoice.buyer_tax_id}", font=fonts.small, fill=INK)
    draw.text((850, 345), f"纳税人识别号：{invoice.seller_tax_id}", font=fonts.small, fill=INK)
    draw.text((90, 400), "地址、电话：深圳市南山区科技园 0755-88886666", font=fonts.small, fill=MUTED)
    draw.text((850, 400), "地址、电话：上海市浦东新区张江路 021-66668888", font=fonts.small, fill=MUTED)
    draw.text((90, 448), "开户行及账号：示例银行深圳分行 6222 0000 0000", font=fonts.small, fill=MUTED)
    draw.text((850, 448), "开户行及账号：示例银行上海分行 6222 1111 1111", font=fonts.small, fill=MUTED)
    _line(draw, 495)
    _draw_table(draw, fonts)
    _right(draw, 1510, 610, f"价税合计（大写）{invoice.amount_upper}", fonts.small, MUTED)
    _right(draw, 1510, 660, f"价税合计（小写）{invoice.amount_text}", fonts.bold, INK)
    draw.text((90, 730), f"销售方（章）：{invoice.seller_name}", font=fonts.small, fill=MUTED)
    draw.text((90, 790), "收款人：系统    复核：系统    开票人：系统", font=fonts.small, fill=MUTED)
    _center(draw, 900, "本样本为程序生成，不具备任何报销或法律效力", fonts.small, (170, 120, 120))
    return image


def draw_legacy(invoice, fonts):
    image = Image.new("RGB", (1600, 1000), PAPER)
    draw = ImageDraw.Draw(image)
    draw.rectangle((40, 30, 1560, 970), outline=(205, 190, 175), width=3)
    _center(draw, 52, "增值税普通发票", fonts.title, (112, 52, 36))
    _center(draw, 108, "合成压测样本 · 仅用于本地识别评估", fonts.small, MUTED)
    draw.text((90, 160), f"发票代码：{invoice.code}", font=fonts.body, fill=INK)
    _right(draw, 1510, 160, f"发票号码：{invoice.number}", fonts.body, INK)
    draw.text((90, 210), f"开票日期：{invoice.date_display}", font=fonts.body, fill=INK)
    _line(draw, 255)
    # 竖排“购/买/方”“销/售/方”：名称行只保留右栏“名称:”，避免 OCR 把
    # “销名称:”识别成一个标签，导致并排定界只找到一组“名称:”。
    draw.text((90, 290), "购", font=fonts.bold, fill=(112, 52, 36))
    draw.text((150, 290), f"名称：{invoice.buyer_name}", font=fonts.legacy, fill=INK)
    draw.text((850, 290), f"名称：{invoice.seller_name}", font=fonts.legacy, fill=INK)
    draw.text((90, 345), "买", font=fonts.bold, fill=(112, 52, 36))
    draw.text((850, 345), "销", font=fonts.bold, fill=(112, 52, 36))
    draw.text((90, 395), f"方 纳税人识别号：{invoice.buyer_tax_id}", font=fonts.small, fill=INK)
    draw.text((850, 395), f"方 纳税人识别号：{invoice.seller_tax_id}", font=fonts.small, fill=INK)
    draw.text((90, 445), "地址、电话：深圳市南山区科技园 0755-88886666", font=fonts.small, fill=MUTED)
    draw.text((850, 445), "地址、电话：上海市浦东新区张江路 021-66668888", font=fonts.small, fill=MUTED)
    _line(draw, 495)
    _draw_table(draw, fonts)
    _right(draw, 1510, 610, f"价税合计（大写）{invoice.amount_upper}", fonts.small, MUTED)
    _right(draw, 1510, 660, f"价税合计（小写）{invoice.amount_text}", fonts.bold, INK)
    draw.text((90, 730), f"销售方（章）：{invoice.seller_name}", font=fonts.small, fill=MUTED)
    draw.text((90, 790), "收款人：系统    复核：系统    开票人：系统", font=fonts.small, fill=MUTED)
    _center(draw, 900, "本样本为程序生成，不具备任何报销或法律效力", fonts.small, (170, 120, 120))
    return image


def add_stamp(image, fonts, position):
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    centers = {"buyer": (430, 330), "seller": (1210, 330), "amount": (1210, 650)}
    cx, cy = centers.get(position, centers["amount"])
    draw.ellipse((cx - 180, cy - 110, cx + 180, cy + 110), fill=(220, 30, 30, 28),
                 outline=(190, 20, 20, 135), width=7)
    draw.text((cx, cy - 10), "发票专用章", font=fonts.stamp, fill=(200, 20, 20, 105), anchor="mm")
    draw.text((cx, cy + 48), "示例税务", font=fonts.small, fill=(200, 20, 20, 95), anchor="mm")
    return Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")


def add_noise(image, rng):
    # 不用 Image.effect_noise：它不受 random.Random 控制，会破坏固定种子复现。
    data = rng.randbytes(image.width * image.height)
    noise = Image.frombytes("L", image.size, data)
    noise = Image.merge("RGB", (noise, noise, noise))
    return Image.blend(image, noise, 0.035)


def skew(image, rng):
    angle = rng.choice((-2.5, -2.0, -1.5, 1.5, 2.0, 2.5))
    return image.rotate(angle, resample=Image.BICUBIC, expand=True, fillcolor=(251, 253, 251))


def downsample(image, rng):
    target = rng.randint(960, 1100)
    height = max(1, round(image.height * target / image.width))
    return image.resize((target, height), Image.LANCZOS)


def jpeg_roundtrip(image, quality):
    buffer = BytesIO()
    image.save(buffer, "JPEG", quality=quality, subsampling=2)
    buffer.seek(0)
    with Image.open(buffer) as loaded:
        return loaded.convert("RGB")


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------

def _add_text_layer(pdf_path: Path, lines, image_size):
    reader = PdfReader(str(pdf_path))
    writer = PdfWriter()
    writer.add_page(reader.pages[0])
    page = writer.pages[0]
    width = float(page.mediabox.width)
    height = float(page.mediabox.height)
    text = "\n".join(lines)
    characters = sorted(set(text))
    bfchar = "\n".join(f"<{ord(char):04X}> <{ord(char):04X}>" for char in characters)
    cmap = f"""/CIDInit /ProcSet findresource begin
12 dict begin
begincmap
/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def
/CMapName /Adobe-Identity-UCS def
/CMapType 2 def
1 begincodespacerange
<0000> <FFFF>
endcodespacerange
{len(characters)} beginbfchar
{bfchar}
endbfchar
endcmap
CMapName currentdict /CMap defineresource pop
end
end
"""
    stream = DecodedStreamObject()
    stream.set_data(cmap.encode("ascii"))
    tounicode = writer._add_object(stream)
    descriptor = DictionaryObject({
        NameObject("/Type"): NameObject("/FontDescriptor"),
        NameObject("/FontName"): NameObject("/STSong-Light"),
        NameObject("/Flags"): NumberObject(4),
        NameObject("/FontBBox"): ArrayObject([NumberObject(-25), NumberObject(-254),
                                               NumberObject(1000), NumberObject(880)]),
        NameObject("/ItalicAngle"): NumberObject(0),
        NameObject("/Ascent"): NumberObject(880),
        NameObject("/Descent"): NumberObject(-120),
        NameObject("/CapHeight"): NumberObject(880),
        NameObject("/StemV"): NumberObject(80),
    })
    cid_font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/CIDFontType0"),
        NameObject("/BaseFont"): NameObject("/STSong-Light"),
        NameObject("/CIDSystemInfo"): DictionaryObject({
            NameObject("/Registry"): TextStringObject("Adobe"),
            NameObject("/Ordering"): TextStringObject("GB1"),
            NameObject("/Supplement"): NumberObject(4)}),
        NameObject("/FontDescriptor"): descriptor,
        NameObject("/DW"): NumberObject(1000),
    })
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type0"),
        NameObject("/BaseFont"): NameObject("/STSong-Light"),
        NameObject("/Encoding"): NameObject("/Identity-H"),
        NameObject("/DescendantFonts"): ArrayObject([cid_font]),
        NameObject("/ToUnicode"): tounicode,
    })
    resources = page.get("/Resources")
    if resources is None:
        resources = DictionaryObject()
        page[NameObject("/Resources")] = resources
    fonts = resources.get("/Font")
    if fonts is None:
        fonts = DictionaryObject()
        resources[NameObject("/Font")] = fonts
    fonts[NameObject("/F1")] = writer._add_object(font)

    parts = ["q", "BT", "/F1 11 Tf", "3 Tr"]
    y = height - 60
    for line in lines:
        encoded = line.encode("utf-16-be").hex().upper()
        parts.append(f"1 0 0 1 50 {y:.2f} Tm <{encoded}> Tj")
        y -= 26
    parts += ["ET", "Q"]
    content = DecodedStreamObject()
    content.set_data(("\n".join(parts)).encode("ascii"))
    new_content = writer._add_object(content)
    existing = page.get("/Contents")
    if existing is None:
        page[NameObject("/Contents")] = new_content
    elif isinstance(existing, ArrayObject):
        existing.append(new_content)
    else:
        page[NameObject("/Contents")] = ArrayObject([existing, new_content])

    temporary = pdf_path.with_name(pdf_path.name + ".tmp")
    try:
        with temporary.open("wb") as handle:
            writer.write(handle)
        os.replace(temporary, pdf_path)
    finally:
        temporary.unlink(missing_ok=True)


def _vector_lines(invoice):
    spaces = "        "
    return [
        f"发票号码：{invoice.number}",
        f"开票日期：{invoice.date_display}",
        f"购买方信息{spaces * 2}销售方信息",
        f"名称：{invoice.buyer_name}{spaces}名称：{invoice.seller_name}",
        f"纳税人识别号：{invoice.buyer_tax_id}{spaces}纳税人识别号：{invoice.seller_tax_id}",
        f"价税合计（小写）{invoice.amount_text}",
    ]


def _finalize_pdf(path):
    """清除 Pillow 写入的时间元数据，保证固定种子下 PDF 字节可复现。"""
    reader = PdfReader(str(path))
    writer = PdfWriter()
    writer.add_page(reader.pages[0])
    writer.add_metadata({"/Producer": "Invoice Workbench Benchmark",
                         "/Creator": "Invoice Workbench Benchmark",
                         "/CreationDate": "D:20260101000000+00'00'"})
    temporary = path.with_name(path.name + ".tmp")
    try:
        with temporary.open("wb") as handle:
            writer.write(handle)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def save_scanned_pdf(image, path):
    image.convert("RGB").save(path, "PDF", resolution=150.0)
    _finalize_pdf(path)


def save_vector_pdf(image, path, invoice):
    image.convert("RGB").save(path, "PDF", resolution=150.0)
    _add_text_layer(path, _vector_lines(invoice), image.size)


# ---------------------------------------------------------------------------
# 生成
# ---------------------------------------------------------------------------

def _save(image, path, kind, quality=90):
    if kind == "jpg":
        image.save(path, "JPEG", quality=quality, subsampling=2)
    else:
        image.save(path, "PNG")


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def generate_benchmark_samples(output) -> dict:
    output = Path(output).expanduser().resolve()
    files_dir = output / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    fonts = load_fonts()
    rng = random.Random(20261126)
    used_names, used_numbers, used_codes, used_taxes = set(), set(), set(), set()
    items = []

    def add(image, filename, tags, invoice, *, kind="png", pdf=None, quality=90):
        path = files_dir / filename
        if pdf == "scanned":
            save_scanned_pdf(image, path)
        elif pdf == "vector":
            save_vector_pdf(image, path, invoice)
        else:
            _save(image, path, kind, quality=quality)
        items.append({"file": f"files/{filename}", "sha256": _sha256(path), "verified": True,
                      "tags": list(tags), "expected": invoice.expected()})
        return path

    # 18 份 20 位数电票图片
    shudian_specs = (
        ("shudian_clean", 3, ["shudian", "clean", "png"], "png"),
        ("shudian_jpg_q75", 3, ["shudian", "jpg_q75"], "jpg"),
        ("shudian_jpg_q50", 3, ["shudian", "jpg_q50"], "jpg"),
        ("shudian_low_res", 3, ["shudian", "low_res"], "png"),
        ("shudian_skew", 3, ["shudian", "skew"], "png"),
        ("shudian_red_stamp", 3, ["shudian", "red_stamp"], "png"),
    )
    for prefix, count, tags, kind in shudian_specs:
        for index in range(1, count + 1):
            invoice = make_invoice(rng, legacy=False, used_names=used_names, used_numbers=used_numbers,
                                   used_codes=used_codes, used_taxes=used_taxes)
            image = draw_shudian(invoice, fonts)
            if "low_res" in tags:
                image = downsample(image, rng)
            if "skew" in tags:
                image = skew(image, rng)
            if "red_stamp" in tags:
                image = add_stamp(image, fonts, ("buyer", "seller", "amount")[index - 1])
                image = add_noise(image, rng)
            quality = 75 if "q75" in prefix else 50 if "q50" in prefix else 90
            add(image, f"{prefix}_{index:02d}.{ 'jpg' if kind == 'jpg' else 'png'}", tags, invoice,
                kind=kind, pdf=None, quality=quality)

    # 6 份传统 8 位增值税普通发票
    legacy_specs = (
        ("vat_legacy_clean", 2, ["vat_legacy", "clean"], "png"),
        ("vat_legacy_jpg_q60_skew", 2, ["vat_legacy", "jpg_q60", "skew"], "jpg"),
        ("vat_legacy_red_stamp_blur", 2, ["vat_legacy", "red_stamp", "blur"], "png"),
    )
    for prefix, count, tags, kind in legacy_specs:
        for index in range(1, count + 1):
            invoice = make_invoice(rng, legacy=True, used_names=used_names, used_numbers=used_numbers,
                                   used_codes=used_codes, used_taxes=used_taxes)
            image = draw_legacy(invoice, fonts)
            if "skew" in tags:
                image = skew(image, rng)
            if "red_stamp" in tags:
                image = add_stamp(image, fonts, ("buyer", "seller")[index - 1])
            if "blur" in tags:
                image = image.filter(ImageFilter.GaussianBlur(0.7))
            add(image, f"{prefix}_{index:02d}.{ 'jpg' if kind == 'jpg' else 'png'}", tags, invoice,
                kind=kind, pdf=None, quality=60)

    # 4 份扫描 PDF（无文字层）
    scanned_specs = (
        ("scanned_shudian_clean", ["scanned_pdf", "shudian", "clean"], "shudian", False),
        ("scanned_shudian_skew", ["scanned_pdf", "shudian", "skew"], "shudian", True),
        ("scanned_shudian_red_stamp", ["scanned_pdf", "shudian", "red_stamp"], "shudian", False),
        ("scanned_vat_legacy_compressed", ["scanned_pdf", "vat_legacy", "jpg_q50"], "legacy", False),
    )
    for prefix, tags, family, do_skew in scanned_specs:
        invoice = make_invoice(rng, legacy=family == "legacy", used_names=used_names,
                               used_numbers=used_numbers, used_codes=used_codes, used_taxes=used_taxes)
        image = draw_legacy(invoice, fonts) if family == "legacy" else draw_shudian(invoice, fonts)
        if do_skew:
            image = skew(image, rng)
        if "red_stamp" in tags:
            image = add_stamp(image, fonts, "buyer")
        if "jpg_q50" in tags:
            image = jpeg_roundtrip(image, 50)
        add(image, f"{prefix}.pdf", tags, invoice, pdf="scanned")

    # 2 份带文字层矢量 PDF
    for index in range(1, 3):
        invoice = make_invoice(rng, legacy=False, used_names=used_names, used_numbers=used_numbers,
                               used_codes=used_codes, used_taxes=used_taxes)
        image = draw_shudian(invoice, fonts)
        add(image, f"vector_shudian_{index:02d}.pdf", ["vector_pdf", "shudian"], invoice, pdf="vector")

    manifest = {"version": 1, "items": items}
    manifest_path = output / "manifest.json"
    temporary = manifest_path.with_name(manifest_path.name + ".tmp")
    temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, manifest_path)
    return {"output": str(output), "manifest": str(manifest_path), "samples": len(items),
            "files": str(files_dir)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="生成高仿真中文发票 Benchmark 压测集（固定种子）。")
    parser.add_argument("--output", required=True, type=Path, help="输出目录")
    args = parser.parse_args(argv)
    stats = generate_benchmark_samples(args.output)
    print(f"已生成 {stats['samples']} 份样本：{stats['files']}")
    print(f"清单：{stats['manifest']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
