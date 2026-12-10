from functools import lru_cache
from io import BytesIO
import math
from pathlib import Path
import re
import subprocess
from statistics import median
from tempfile import TemporaryDirectory
import unicodedata
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile

from PIL import Image, ImageOps, UnidentifiedImageError

from .domain import UserError


ROOT = Path(__file__).resolve().parent.parent
EVIDENCE_VERSION = 6
# 轻度倾斜的整页扫描件：只用宽文本框的顶边估计旋转角，避免逐点配准的高开销。
DESKEW_MIN_ANGLE = 0.3
DESKEW_MAX_ANGLE = 12.0
DESKEW_MIN_SCORE = 0.5
# 实拍/扫描数电票的汉字与税号常落在 0.85-0.97 区间；阈值过低会把错误字当成可靠文本。
MIN_SCORE = 0.85
# 金额行的行级置信度可以略低于其它关键字段，但必须与同页中文大写金额精确一致（到分）才能采用。
AMOUNT_SCORE_FLOOR = 0.88
MAX_OFD_XML_BYTES = 32 * 1024 * 1024
MAX_OFD_ATTACHMENT_BYTES = 4 * 1024 * 1024
MAX_OFD_ATTACHMENTS = 3
MODEL_FILES = {"Det": "PP-OCRv6_det_small.onnx", "Cls": "ch_ppocr_mobile_v2.0_cls_mobile.onnx",
               "Rec": "PP-OCRv6_rec_small.onnx"}
CN_DIGITS = {"零": 0, "〇": 0, "壹": 1, "贰": 2, "叁": 3, "肆": 4, "伍": 5, "陆": 6, "柒": 7, "捌": 8, "玖": 9}
CN_UNITS = {"拾": 10, "佰": 100, "仟": 1000}
CN_NUMERALS = "零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿"
CN_FRACTION = "零〇壹贰叁肆伍陆柒捌玖拾角分整正"
CN_AMOUNT = re.compile(f"[{CN_NUMERALS}]+[圆元][{CN_FRACTION}]{{0,8}}")


@lru_cache(maxsize=1)
def _engine():
    import rapidocr

    directory = Path(rapidocr.__file__).parent / "models"
    model_paths = {f"{kind}.model_path": str(directory / name) for kind, name in MODEL_FILES.items()}
    if any(not Path(path).is_file() for path in model_paths.values()):
        raise UserError("本地 OCR 模型不完整，请重新安装项目依赖。")
    return rapidocr.RapidOCR(params={**model_paths, "Global.text_score": 0.5,
                                    "EngineConfig.onnxruntime.intra_op_num_threads": 2})


def _display_width(text):
    """Visual columns of a text run: full/half-width characters count as 2, others as 1."""
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)


def _text_rows(cells):
    """Group recognised cells into visual rows: [(height, [(left, score, text), ...]), ...]."""
    rows = []
    for top, left, height, score, text in sorted(cells):
        if rows and abs(top - rows[-1][0]) < min(height, rows[-1][1]) * 0.52:
            rows[-1][2].append((left, score, text))
        else:
            rows.append((top, height, [(left, score, text)]))
    return rows


def _render_row(height, row, minimum):
    line = ""
    for left, score, text in sorted(row):
        if score < minimum:
            text = "□"
        # 一列 = 半个字宽 ≈ 0.5 倍行高；系数偏大会把右侧栏位压进左栏间隙。
        before = round(left / max(5, height * 0.50))
        line += " " * max(1 if line else 0, before - _display_width(line)) + text
    return line


def _text_lines(cells, minimum):
    return "\n".join(_render_row(height, row, minimum) for _, height, row in _text_rows(cells))


def chinese_amount(text):
    """严格解析中文财务大写金额，返回整数分；写法不完整或不合法时返回 None。"""
    text = re.sub(r"\s+", "", str(text))
    if not CN_AMOUNT.fullmatch(text):
        return None
    integer_text, fraction_text = re.split(r"[圆元]", text, maxsplit=1)
    total = section = number = 0
    for char in integer_text:
        if char in CN_DIGITS:
            number = CN_DIGITS[char]
        elif char in CN_UNITS:
            section += (number or 1) * CN_UNITS[char]
            number = 0
        elif char == "万":
            total += (section + number) * 10000
            section = number = 0
        elif char == "亿":
            total = (total + section + number) * 100000000
            section = number = 0
        else:
            return None
    total += section + number
    number = 0
    jiao = fen = 0
    dangling = False
    for char in fraction_text:
        if char in CN_DIGITS:
            number = CN_DIGITS[char]
            dangling = True
        elif char == "角":
            jiao, number, dangling = number, 0, False
        elif char == "分":
            fen, number, dangling = number, 0, False
        elif char not in "整正":
            return None
    if dangling:
        return None
    return total * 100 + jiao * 10 + fen


def uppercase_amounts(text):
    """同页出现的全部中文大写金额（分）。"""
    compact = re.sub(r"\s+", "", text)
    values = (chinese_amount(match.group(0)) for match in CN_AMOUNT.finditer(compact))
    return [value for value in values if value is not None]


def _line_amount_cents(line):
    """低分行中的金额候选（整数、一至两位小数、千分位），统一换算为分。"""
    for token in re.findall(r"(?<![\d.,])\d[\d,]*(?:\.\d{1,2})?(?![\d.])", line):
        whole, _, fraction = token.replace(",", "").partition(".")
        yield int(whole or 0) * 100 + int((fraction + "00")[:2])


def amount_cross_checked(text, cents, low_lines=()):
    """小写金额与同页大写金额精确一致、且行级置信度达标时才确认金额字段。

    ``low_lines`` 为低于 MIN_SCORE 的行：(行得分, 原始行文本)。
    """
    if cents <= 0:
        return False
    compact = re.sub(r"\s+", "", text)
    matches = list(CN_AMOUNT.finditer(compact))
    if not matches or any(chinese_amount(match.group(0)) != cents for match in matches):
        return False
    for score, line in low_lines:
        compact_line = re.sub(r"\s+", "", line)
        # 不能只匹配固定的两位小数写法，否则 ¥555 或 ¥555.0 会绕过行级置信度下限。
        if cents in _line_amount_cents(compact_line) or any(match.group(0) in compact_line for match in matches):
            if score < AMOUNT_SCORE_FLOOR:
                return False
    return True


def _distance(first, second):
    return math.hypot(second[0] - first[0], second[1] - first[1])


def _deskew_angle(quads):
    """用宽文本框顶边的中位角估计整页倾斜；不逐个像素做霍夫变换。"""
    angles = []
    for points, score in quads:
        if len(points) < 4 or score < DESKEW_MIN_SCORE:
            continue
        top, side = _distance(points[0], points[1]), _distance(points[1], points[2])
        if top <= 2.5 * max(side, 1.0):
            continue
        angles.append(math.atan2(points[1][1] - points[0][1], points[1][0] - points[0][0]))
    if not angles:
        return 0.0
    angle = median(angles)
    return angle if DESKEW_MIN_ANGLE <= abs(math.degrees(angle)) <= DESKEW_MAX_ANGLE else 0.0


def _deskew_points(points, angle, center):
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    cx, cy = center
    return [(cx + (x - cx) * cos_a - (y - cy) * sin_a,
             cy + (x - cx) * sin_a + (y - cy) * cos_a) for x, y in points]


def _text_box(points, text, score, angle, center):
    """把四点多边形反向旋转为轴对齐框，供拼行和二维栏位提取共用。"""
    if angle:
        points = _deskew_points(points, -angle, center)
    xs, ys = [point[0] for point in points], [point[1] for point in points]
    left, right, top, bottom = min(xs), max(xs), min(ys), max(ys)
    height = max(1.0, bottom - top)
    return {"text": str(text), "score": float(score), "left": float(left), "top": float(top),
            "right": float(right), "bottom": float(bottom), "height": float(height)}


def recognize_image(image):
    import numpy as np

    image = ImageOps.exif_transpose(image).convert("RGB")
    image.thumbnail((3000, 3000))
    width, height = image.size
    output = _engine()(np.ascontiguousarray(np.asarray(image)[:, :, ::-1]))
    quads = []
    if output.boxes is not None and output.txts:
        for vertices, text, score in zip(output.boxes, output.txts, output.scores):
            points = np.asarray(vertices, dtype=float).reshape(-1, 2)
            quads.append(([(float(x), float(y)) for x, y in points], float(score), str(text)))
    # ±1.5°~±2.5° 的扫描倾斜足以让左右两栏在 Y 轴错开半行；按整页中位角一次纠偏。
    angle = _deskew_angle([(points, score) for points, score, _ in quads])
    center = (width / 2, height / 2)
    boxes = [_text_box(points, text, score, angle, center) for points, score, text in quads]
    cells = [(box["top"] + box["height"] / 2, box["left"], box["height"], box["score"], box["text"])
             for box in boxes]
    raw_lines, reliable_lines, low_lines = [], [], []
    for _, row_height, row in _text_rows(cells):
        raw_line = _render_row(row_height, row, 0)
        raw_lines.append(raw_line)
        # 低分行保留原始文本和得分，供字段级复核（金额大小写交叉校验）使用。
        if (lowest := min(score for _, score, _ in row)) < MIN_SCORE:
            reliable_lines.append(_render_row(row_height, row, MIN_SCORE))
            low_lines.append((lowest, raw_line))
        else:
            reliable_lines.append(raw_line)
    # 纠偏后的二维框是买卖方分栏提取的原始证据，不能从拼行后的空格反推。
    return "\n".join(raw_lines), "\n".join(reliable_lines), low_lines, boxes


def recognize_raster(data):
    try:
        with Image.open(BytesIO(data)) as image:
            if image.width * image.height > 32_000_000:
                raise UserError("图片像素过多，请缩小后导入。")
            return recognize_image(image)
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
        raise UserError("图片无法读取，请检查原件。") from exc


def mail_qr(data):
    import cv2
    import numpy as np

    try:
        with Image.open(BytesIO(data)) as image:
            if image.width * image.height > 32_000_000:
                raise UserError("图片像素过多，请缩小后导入。")
            image = ImageOps.exif_transpose(image).convert("L")
            image.thumbnail((1024, 1024))
            found, corners = cv2.QRCodeDetector().detect(np.asarray(image))
            if not found:
                return False, False
            area = cv2.contourArea(corners.reshape(4, 2))
            return True, area >= 0.35 * image.width * image.height
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
        raise UserError("图片无法读取，请检查原件。") from exc


def recognize_pdf_pages(data, indices):
    import pypdfium2 as pdfium

    try:
        with pdfium.PdfDocument(data) as document:
            for index in indices:
                page = document[index]
                try:
                    scale = min(4.0, 2900 / max(page.get_size()))
                    bitmap = page.render(scale=scale)
                    try:
                        yield recognize_image(bitmap.to_pil())
                    finally:
                        bitmap.close()
                finally:
                    page.close()
    except pdfium.PdfiumError as exc:
        raise UserError("PDF 页面无法转换为图像。") from exc


def _validate_ofd(data):
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 3000 or sum(entry.file_size for entry in entries) > 120 * 1024 * 1024:
                raise UserError("OFD 内容超过处理限制。")
            if "OFD.xml" not in archive.namelist():
                raise UserError("OFD 缺少文档入口。")
            for entry in entries:
                name = entry.filename.replace("\\", "/")
                if name.startswith("/") or ":" in name or ".." in name.split("/") or entry.flag_bits & 1:
                    raise UserError("OFD 包含非法路径或加密内容。")
    except BadZipFile as exc:
        raise UserError("无法读取 OFD 原件。") from exc


def _ofd_local(tag):
    return tag.rsplit("}", 1)[-1].lower()


def _ofd_root(archive, name):
    """读取并解析 OFD 包内 XML；拒绝 DTD/实体声明、空字节与超大部件。"""
    try:
        payload = archive.read(name)
    except (KeyError, OSError, RuntimeError, BadZipFile):
        return None
    if len(payload) > MAX_OFD_XML_BYTES:
        return None
    if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", payload, re.I) or b"\x00" in payload:
        return None
    try:
        return ET.fromstring(payload)
    except ET.ParseError:
        return None


def _ofd_natural_key(name):
    """按 Page_0/Page_1/Page_10 的自然顺序排列包内路径。"""
    return tuple((int(part), "") if part.isdigit() else (-1, part.lower())
                 for part in re.split(r"(\d+)", name.replace("\\", "/")))


def _ofd_directory(name):
    """Content.xml 所属的 Doc_* 目录；模板与页面必须按文档分组。"""
    parts = name.replace("\\", "/").split("/")
    for index, part in enumerate(parts[:-1]):
        if part.lower() in {"pages", "tpls"}:
            return "/".join(parts[:index])
    return ""


def _ofd_match_name(names, wanted):
    wanted = wanted.replace("\\", "/").lstrip("/").lower()
    for name in names:
        if name.replace("\\", "/").lstrip("/").lower() == wanted:
            return name
    return None


def _ofd_text_file(archive, name):
    """解析单个 Content.xml：ObjectID 文本、版面单元格与模板引用。"""
    root = _ofd_root(archive, name)
    if root is None:
        return {}, [], ()
    texts, cells, seen, templates = {}, [], set(), []
    for node in root.iter():
        local = _ofd_local(node.tag)
        if local == "template":
            if identity := node.get("TemplateID"):
                templates.append(identity)
            continue
        if local != "textobject":
            continue
        text = "".join(child.text or "" for child in node.iter() if _ofd_local(child.tag) == "textcode")
        text = re.sub(r"\s+", "", text)
        if not text:
            continue
        if identity := node.get("ID"):
            texts.setdefault(identity, text)
        boundary = (node.get("Boundary") or "").split()
        if len(boundary) < 4:
            continue
        try:
            left, top, _, height = (float(value) for value in boundary[:4])
        except ValueError:
            continue
        key = (round(left, 2), round(top, 2), text)
        if key in seen:
            continue
        seen.add(key)
        cells.append((top + height / 2, left, max(height, 1.0), 1.0, text))
    return texts, cells, tuple(templates)


def _ofd_locator(directory, base):
    """规范化 TemplatePage BaseLoc：包根路径、./ 相对路径与越界路径。"""
    base = (base or "").replace("\\", "/").strip()
    if not base:
        return ""
    absolute = base.startswith("/")
    parts = [part for part in base.split("/") if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        return ""
    relative = "/".join(parts)
    if absolute:
        # "/Doc_0/Tpls/..." 已相对包根，不能再拼接当前文档目录。
        return relative
    if not directory or relative == directory or relative.startswith(f"{directory}/"):
        # 部分生成器把含文档目录的路径也当作相对路径，避免重复拼接 Doc_*。
        return relative
    return f"{directory}/{relative}"


def _ofd_template_pages(archive, directory):
    """Document.xml 的 TemplatePage ID 到模板 Content.xml 路径。"""
    names = archive.namelist()
    wanted = f"{directory}/Document.xml" if directory else "Document.xml"
    name = _ofd_match_name(names, wanted)
    root = _ofd_root(archive, name) if name else None
    if root is None:
        return {}
    mapping = {}
    for node in root.iter():
        if _ofd_local(node.tag) != "templatepage":
            continue
        identity = node.get("ID")
        base = (node.get("BaseLoc") or "").strip()
        if not identity or not base:
            continue
        relative = _ofd_locator(directory, base)
        if relative and (actual := _ofd_match_name(names, relative)):
            mapping[identity] = actual
    return mapping


def _ofd_unique_cells(cells):
    unique, seen = [], set()
    for cell in cells:
        top, left, _, _, text = cell
        key = (round(left, 2), round(top, 2), text)
        if key in seen:
            continue
        seen.add(key)
        unique.append(cell)
    return unique


def _ofd_content(archive):
    """按文档与页面组装内容：ObjectID 文本映射与逐页渲染的文字层。

    模板（Tpls）是页面背景层，必须与引用它的页面坐标合并渲染；不能把模板当作
    独立页面，否则标签与数值会被拆到不同行。页面级去重避免共享模板标签被丢弃。
    """
    names = archive.namelist()
    groups, parsed, texts = {}, {}, {}
    for name in names:
        lowered = name.lower()
        if not lowered.endswith("content.xml") or ("/pages/" not in lowered and "/tpls/" not in lowered):
            continue
        file_texts, cells, templates = _ofd_text_file(archive, name)
        for identity, text in file_texts.items():
            texts.setdefault(identity, text)
        parsed[name] = (cells, templates)
        group = groups.setdefault(_ofd_directory(name), {"pages": [], "tpls": []})
        group["pages" if "/pages/" in lowered else "tpls"].append(name)
    page_texts = []
    for directory in sorted(groups, key=_ofd_natural_key):
        group = groups[directory]
        templates = {name: parsed[name][0] for name in group["tpls"]}
        mapping = _ofd_template_pages(archive, directory) if templates else {}
        if pages := sorted(group["pages"], key=_ofd_natural_key):
            for page in pages:
                cells, references = parsed[page]
                merged, used = list(cells), set()
                for identity in references:
                    if (name := mapping.get(identity)) in templates:
                        merged.extend(templates[name])
                        used.add(name)
                if not used and not mapping and not references and templates:
                    # 仅精简/合成 OFD（未声明任何模板引用与 TemplatePage）才兜底叠加模板；
                    # 已声明 TemplatePage 的文档里刻意无模板的页面必须保持无背景层。
                    for name in sorted(templates, key=_ofd_natural_key):
                        merged.extend(templates[name])
                page_texts.append(_text_lines(_ofd_unique_cells(merged), 0))
        elif templates:
            # 只有模板层的归档兜底渲染模板文字。
            merged = []
            for name in sorted(templates, key=_ofd_natural_key):
                merged.extend(templates[name])
            page_texts.append(_text_lines(_ofd_unique_cells(merged), 0))
    return texts, page_texts


def _ofd_custom_data(archive):
    """OFD.xml 的 DocInfo/CustomDatas：键名去除空白后映射为值。"""
    values = {}
    root = _ofd_root(archive, "OFD.xml")
    if root is None:
        return values
    for node in root.iter():
        if _ofd_local(node.tag) != "customdata":
            continue
        name = re.sub(r"\s+", "", node.get("Name") or "")
        value = (node.text or "").strip()
        if name and value:
            values.setdefault(name, value)
    return values


def _ofd_tag_files(archive):
    names = []
    for name in archive.namelist():
        if not name.lower().endswith("tags/customtags.xml"):
            continue
        root = _ofd_root(archive, name)
        if root is None:
            continue
        base = name.rsplit("/", 1)[0]
        for node in root.iter():
            if _ofd_local(node.tag) == "fileloc" and (node.text or "").strip():
                names.append(f"{base}/{node.text.strip().lstrip('/')}")
    return names


def _ofd_tag_values(archive, texts):
    """CustomTag.xml 的语义标签（BuyerName/TaxInclusiveTotalAmount 等）到文本值。"""
    values = {}
    for name in _ofd_tag_files(archive):
        root = _ofd_root(archive, name)
        if root is None:
            continue
        for node in root.iter():
            key = _ofd_local(node.tag)
            if not key or key == "objectref":
                continue
            value = "".join(texts.get((ref.text or "").strip(), "") for ref in node.iter()
                            if _ofd_local(ref.tag) == "objectref")
            if value:
                values.setdefault(key, value)
    return values


def _ofd_attachments(archive):
    """OFD 包内内置结构化发票 XML（Attachs/Attachments.xml 指向的原件）。"""
    payloads = []
    for name in sorted(archive.namelist()):
        lowered = name.lower()
        if "/attachs/" not in lowered and "/attachments/" not in lowered:
            continue
        if not lowered.endswith(".xml") or name.rsplit("/", 1)[-1].lower() == "attachments.xml":
            continue
        try:
            if archive.getinfo(name).file_size > MAX_OFD_ATTACHMENT_BYTES:
                continue
            payloads.append(archive.read(name))
        except (KeyError, OSError, RuntimeError, BadZipFile):
            continue
        if len(payloads) >= MAX_OFD_ATTACHMENTS:
            break
    return payloads


def ofd_document(data):
    """毫秒级解析 OFD 包：结构化字段、文字层与按页版面文本，不启动 Java 渲染。"""
    _validate_ofd(data)
    with ZipFile(BytesIO(data)) as archive:
        texts, pages = _ofd_content(archive)
        return {"custom": _ofd_custom_data(archive), "tags": _ofd_tag_values(archive, texts),
                "attachments": _ofd_attachments(archive), "text": "\n".join(pages), "pages": pages}


def _process_ofd(data):
    _validate_ofd(data)
    renderer = ROOT / "runtime-ofd"
    java = renderer / "java" / "bin" / "java.exe"
    if not java.is_file() or not (renderer / "invoice-ofd.jar").is_file():
        raise UserError("未找到本地 OFD 转换组件，请使用完整便携包或完成项目安装。")
    with TemporaryDirectory(prefix="invoice-ofd-") as directory:
        directory = Path(directory)
        source = directory / "invoice.ofd"
        source.write_bytes(data)
        output = directory / "pages"
        args = [str(java), "-Xmx384m", "-Djava.awt.headless=true", f"-Djava.io.tmpdir={directory}",
                "-Djavax.xml.accessExternalDTD=", "-Djavax.xml.accessExternalSchema=", "-Djdk.xml.dtd.support=deny",
                "-cp", str(renderer / "invoice-ofd.jar") + ";" + str(renderer / "lib" / "*"),
                "InvoiceOFD", str(source), str(output)]
        try:
            subprocess.run(args, capture_output=True, check=True, timeout=80,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as exc:
            raise UserError("OFD 转换超时，请检查原件。") from exc
        except subprocess.CalledProcessError as exc:
            if exc.returncode == 2:
                raise UserError("OFD 最多支持 20 页。") from exc
            raise UserError("OFD 转换失败，请检查原件。") from exc
        files = sorted(output.glob("*.png"))
        if not files:
            raise UserError("OFD 未生成可识别页面。")
        return [recognize_raster(path.read_bytes()) for path in files]


def recognize_ofd(data):
    return _process_ofd(data)
