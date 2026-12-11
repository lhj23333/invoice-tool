from __future__ import annotations

from email import policy
from email.parser import BytesParser
from io import BytesIO
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from .domain import UserError, comparable, money, normalize_unicode
from .recognition import (EVIDENCE_VERSION, MIN_SCORE, amount_cross_checked, ofd_document, recognize_ofd,
                          recognize_pdf_pages, recognize_raster)

SUPPORTED = {".pdf", ".xml", ".png", ".jpg", ".jpeg", ".ofd"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg"}
MAX_BYTES = 20 * 1024 * 1024
# .eml 只是容器，可能夹带无关大附件；限制容器大小，附件逐个按 MAX_BYTES 校验。
MAX_MESSAGE_BYTES = 80 * 1024 * 1024
DECORATIVE_IMAGE = re.compile(r"^(?:logo|icon|banner|signature|spacer|pixel|tracking)[\d_. -]*$", re.I)
INVOICE_NAME_HINT = re.compile(r"[发發]\s*票|\binvoices?\b", re.I)
MULTIPLE_INVOICE_IDENTIFIERS_WARNING = "原件包含多个不同发票号码或代码，无法自动核验；请将每张发票分别保存后重新导入。"
REQUIRED_FIELDS = ("number", "date", "amount_cents", "buyer_name")
OCR_FIELDS = (*REQUIRED_FIELDS, "code", "buyer_tax_id", "seller_name")
XML_FIELDS = {
    "number": ("invoicenumber", "invoiceno", "digitalinvoiceno", "fphm", "发票号码"),
    "code": ("invoicecode", "fpdm", "发票代码"),
    "date": ("issuedate", "invoicedate", "kprq", "开票日期"),
    "buyer_name": ("buyername", "purchasername", "gfmc", "购买方名称"),
    "buyer_tax_id": ("buyertaxid", "buyertaxno", "purchasertaxid", "gfsh", "购买方纳税人识别号"),
    "seller_name": ("sellername", "xfmc", "销售方名称"),
    "amount": ("totalwithtax", "totaltaxincludedamount", "totaltax-includedamount", "taxinclusivetotalamount",
               "amountwithtax", "jshj", "价税合计"),
}
XML_TAG_FIELDS = {tag: field for field, aliases in XML_FIELDS.items() for tag in aliases}
# 商品明细容器里的 AmountWithTax 只是单行金额，不能当作价税合计。
# 覆盖数电票（IssuItemInformation / FPMX / MX）与常见商品明细节点，避免真实 XML 漏判明细层。
XML_DETAIL_TAGS = {"item", "items", "invoiceitem", "invoiceitems", "issuitem", "issuiteminformation",
                   "iteminfo", "iteminformation", "itemdetail", "itemlist",
                   "goods", "goodslist", "goodsdetail", "goodsinfo",
                   "detail", "details", "detaillist", "line", "lines", "linelist",
                   "product", "products", "productlist", "commodity", "commodities",
                   "traderitem", "traderitems", "fpmx", "mx", "spmx", "hwmx"}
RAW_TEXT_LIMIT = 30000
AMOUNT_UNCONFIRMED_WARNING = "价税合计（小写）识别可信度不足，且未能与同页大写金额核对一致，请核对原件。"
OFD_LAYER_CONFLICT_WARNING = "OFD 结构字段与文字层不一致，请核对原件。"
SUSPECT_DUPLICATE_WARNING = "疑似与已有同票号记录重复，请核对原件后处理。"
OFD_CUSTOM_FIELDS = {"发票号码": "number", "发票代码": "code", "开票日期": "date", "价税合计": "amount",
                     "购买方名称": "buyer_name", "购买方纳税人识别号": "buyer_tax_id", "销售方名称": "seller_name"}
OFD_TAG_FIELDS = {"invoiceno": "number", "invoicecode": "code", "issuedate": "date", "buyername": "buyer_name",
                  "buyertaxid": "buyer_tax_id", "sellername": "seller_name",
                  "taxinclusivetotalamount": "amount"}
# OFD 结构层只使用票面上的价税合计；合计金额/合计税额是未税金额，不能直接当作价税合计。
PARTY_STOP = re.compile(r"项目名称|货物或应税|规格型号|价\s*税\s*合\s*计|合\s*计|备\s*注|收款人|开票人")
PARTY_LABEL = re.compile(r"名\s*称|税\s*号|纳税人识别号|统一社会信用代码|^销")
# 票面水印/元数据标签：出现在抬头同一行或紧邻下行时，必须在公司名之后截断，
# 典型如平台导出的“下载次数：1”“机器编号”“校验码”“密码区”。
META_STOP = re.compile(
    r"下载次数|开\s*票\s*日\s*期|发\s*票\s*号\s*码|发\s*票\s*代\s*码|机\s*器\s*编\s*号|"
    r"校\s*验\s*码|密\s*码\s*区|开\s*票\s*人|复\s*核|收\s*款\s*人|"
    r"国\s*家\s*税\s*务\s*总\s*局|发\s*票\s*监\s*制\s*章"
)
# 同行并排时右栏竖排“销/售/方”残字可能落在左栏名称末尾，前面至少有两个空格才视为栏间残字。
PARTY_RESIDUE = re.compile(r"[ \t]{2,}[销售卖购买方]{1,4}[ \t]*(?=名\s*称\s*:|$)")
INVOICE_TITLE = re.compile(
    r"电\s*子(?:\s*\([^)]*\))?\s*发\s*票|数\s*电\s*发\s*票|增\s*值\s*税.{0,16}发\s*票|"
    r"^\s*(?:tax\s+|electronic\s+)?invoice\s*$", re.I | re.M | re.S
)


def file_format(path):
    suffix = Path(path).suffix.lower()
    return ".jpg" if suffix == ".jpeg" else suffix


def has_required_fields(result):
    return (all(result.get(field) for field in REQUIRED_FIELDS)
            and (len(result["number"]) != 8 or bool(result.get("code"))))


def check_invoice_identifiers(result, numbers, codes):
    if len(set(numbers)) > 1 or (any(len(number) == 8 for number in numbers) and len(set(codes)) > 1):
        result["multiple_invoice_identifiers"] = True
        result["warnings"].append(MULTIPLE_INVOICE_IDENTIFIERS_WARNING)


def has_invoice_title(result):
    return bool(INVOICE_TITLE.search(result.get("raw_text", "")))


def has_invoice_content(result):
    if result.get("ocr_unconfirmed") and result.get("raw_text"):
        if has_invoice_content(from_text(result["raw_text"])):
            return True
    return (bool(re.fullmatch(r"\d{8}|\d{20}", result.get("number", "")))
            or bool(result.get("multiple_invoice_identifiers"))
            or (has_invoice_title(result)
                and any(result.get(field) for field in ("date", "amount_cents", "buyer_tax_id", "code"))))


def _column(line: str, boundary: int) -> str:
    """按列边界截取左栏；边界落在文字中间时扩展到该栏自己的分隔间隙。"""
    if boundary >= len(line):
        return line
    if line[boundary - 1:boundary].strip() and line[boundary:boundary + 1].strip():
        gap = re.search(r"[ \t]{3,}", line[boundary:])
        if gap:
            return line[:boundary + gap.start()]
    return line[:boundary]


def _party_boundary(line: str, fallback: int) -> int:
    """定位左右两栏的分界：优先按同行第二组“名称/税号”标签前的空隙切分。"""
    names = list(re.finditer(r"名\s*称\s*:", line))
    taxes = list(re.finditer(r"(?:统一社会信用代码(?:\s*/\s*纳税人识别号)?|纳税人识别号)\s*:?", line))
    labels = names if len(names) >= 2 else taxes if len(taxes) >= 2 else ()
    if not labels:
        return fallback
    start = labels[1].start()
    gap = start
    while gap > 0 and line[gap - 1] in " \t":
        gap -= 1
    if start - gap >= 2 and line[start:].strip():
        return gap
    return fallback


def _clean_party_name(value: str) -> str:
    """截掉并排右栏竖排残字、平台水印和元数据标签，保留真实公司抬头。"""
    value = str(value or "").strip()
    value = PARTY_RESIDUE.split(value)[0]
    # 拼行文本用 3 个以上空格表示栏间空隙；名称内部的单/双空格由 OCR 噪声造成。
    value = re.split(r"[ \t]{3,}", value)[0]
    value = META_STOP.split(value)[0]
    return value.strip(" :：·•.,，、_-")


def _party_values(block: str) -> tuple[str, str]:
    """从单栏区块中取出抬头与税号（税号可能排在其标签上方）。"""
    name = re.search(r"名\s*称\s*:\s*([^\n]+)", block)
    tax = re.search(r"(?:纳税人识别号|统一社会信用代码)\s*:?\s*([A-Z0-9]{15,20})(?![A-Z0-9])", block, re.I)
    tax_id = tax.group(1).upper() if tax else ""
    if not tax_id and re.search(r"纳税人识别号|统一社会信用代码", block):
        # 税号排在标签上方时按区块内唯一的税号候选取值，避免抓到账号等长数字串。
        tokens = {token.upper() for token in
                  re.findall(r"(?<![A-Z0-9])[A-Z0-9]{15,20}(?![A-Z0-9])", block)}
        tax_id = tokens.pop() if len(tokens) == 1 else ""
    return (_clean_party_name(name.group(1)) if name else ""), tax_id


def _apply_parties(result: dict, left: str, right: str) -> bool:
    """用左右两栏的购买方/销售方信息补全字段，不因空值清除已提取的有效值。"""
    name, tax = _party_values(left)
    if name:
        result["buyer_name"] = name
    if tax:
        result["buyer_tax_id"] = tax
    elif result.get("buyer_tax_id") and result["buyer_tax_id"] in right.upper():
        # 前序分支把右栏（销售方）税号当成了购买方税号，清空而不是保留错误值。
        result["buyer_tax_id"] = ""
    seller, _ = _party_values(right)
    if seller:
        result["seller_name"] = seller
    return bool(name or tax)


# 二维栏位提取：OCR 已给出每个文本框的轴对齐坐标，直接按空间结构分栏，
# 不再依赖拼行后空格数量去猜左右栏边界（倾斜或红章会破坏行内空格）。
PARTY_PREFIX = r"^[购买方销售信息\s:：·•.,，、_\-]{0,8}"
PARTY_NAME = re.compile(PARTY_PREFIX + r"名\s*称\s*[:：]?\s*(.*)$")
PARTY_TAX = re.compile(PARTY_PREFIX + r"(?:纳税人识别号|统一社会信用代码|税\s*号)\s*[:：]?\s*(.*)$")
PARTY_LABEL = re.compile(r"名\s*称|纳税人识别号|统一社会信用代码|税\s*号|地\s*址|开户行|项目名称|规格型号|密码区")
PARTY_BUYER_HEADER = re.compile(r"^(?:购\s*买\s*方(?:\s*信\s*息)?|购)$")
PARTY_SELLER_HEADER = re.compile(r"^(?:销\s*售\s*方(?:\s*信\s*息)?|销)$")
TABLE_HEADER = re.compile(r"^(?:项\s*目\s*名\s*称|货\s*物\s*或\s*应\s*税.*|规\s*格\s*型\s*号|"
                          r"单\s*位|数\s*量|单\s*价|金\s*额|税\s*率|税\s*额)$")
TAX_TOKEN = re.compile(r"(?<![A-Z0-9])[A-Z0-9]{15,20}(?![A-Z0-9])")


def _compact(text):
    return re.sub(r"\s+", "", str(text))


def _is_party_label(text):
    compact = _compact(text)
    return bool(PARTY_LABEL.search(compact) or META_STOP.search(compact))


def _is_column_label_piece(text):
    """竖排“购买方/销售方/信息”的单字标签不是公司名续行。"""
    return _compact(text) in {"购", "买", "方", "销", "售", "信", "息"}


def _same_row(first, second):
    overlap = min(first["bottom"], second["bottom"]) - max(first["top"], second["top"])
    return overlap >= 0.45 * min(first["height"], second["height"])


def _tax_token(text):
    match = TAX_TOKEN.search(_compact(text).upper())
    return match.group(0) if match else ""


def _row_value(items, index, match):
    """取出标签后的值；红章把“名称：”和值拆成两框时并入同一行右侧邻接框。"""
    box = items[index]
    text = match.group(1).strip()
    offset = match.start(1) / max(1, len(match.string))
    value_left = box["left"] + (box["right"] - box["left"]) * offset
    value_right = box["right"]
    siblings = sorted((other for position, other in enumerate(items)
                       if position != index and _same_row(box, other)
                       and other["left"] >= box["right"] - 0.3 * box["height"]),
                      key=lambda other: other["left"])
    for other in siblings:
        if other["left"] - value_right > 3.5 * max(box["height"], other["height"]):
            break
        piece = other["text"].strip()
        if not piece:
            continue
        if not re.search(r"[A-Za-z0-9\u4e00-\u9fff]", piece):
            value_right = other["right"]
            continue
        if _is_party_label(piece) or _is_column_label_piece(piece):
            break
        text += piece
        value_left = min(value_left, other["left"])
        value_right = other["right"]
    return text, value_left, value_right


def _name_continuation(items, box, value_left, value_right):
    """长抬头换行续接：紧邻下方、横向对齐且不含字段标签的文本并入抬头。"""
    text, bottom, height = "", box["bottom"], box["height"]
    for _ in range(2):
        candidates = [other for other in items
                      if other["top"] >= bottom - 0.35 * height and other["top"] <= bottom + 1.25 * height
                      and abs(other["left"] - value_left) <= 2.5 * height
                      and other["left"] < value_right + height
                      and not _is_party_label(other["text"]) and not _is_column_label_piece(other["text"])
                      and re.search(r"[\u4e00-\u9fff]", other["text"])]
        if not candidates:
            break
        following = min(candidates, key=lambda other: (other["top"], other["left"]))
        text += following["text"].strip()
        bottom = following["bottom"]
        value_right = max(value_right, following["right"])
        if len(_compact(text)) >= 60:
            break
    return text


def _above_or_below_tax_token(items, box):
    """税号排在标签上方或下方时，只在同栏紧邻行内取唯一的 15~20 位凭证。"""
    nearest = []
    for other in items:
        if other is box or _is_party_label(other["text"]):
            continue
        token = _tax_token(other["text"])
        if not token:
            continue
        distance = min(abs(other["top"] - box["bottom"]), abs(box["top"] - other["bottom"]))
        if distance <= 2.2 * max(box["height"], 1.0):
            nearest.append((distance, token))
    if not nearest:
        return ""
    nearest.sort()
    return nearest[0][1] if len({token for _, token in nearest}) == 1 else ""


def _column_parties(items):
    """单栏独立提取抬头与税号；左右两栏由调用方按 x_split 隔开。"""
    ordered = sorted(items, key=lambda box: (box["top"], box["left"]))
    name = tax = ""
    for index, box in enumerate(ordered):
        match = PARTY_NAME.match(box["text"].strip())
        if not match or name:
            continue
        value, value_left, value_right = _row_value(ordered, index, match)
        value = META_STOP.split(_compact(value))[0].strip(":：·•.,，、_-")
        if not value:
            continue
        name = _compact(value + _name_continuation(ordered, box, value_left, value_right))
        name = META_STOP.split(name)[0].strip(":：·•.,，、_-")
    for index, box in enumerate(ordered):
        if tax:
            break
        match = PARTY_TAX.match(box["text"].strip())
        if not match:
            continue
        value = _row_value(ordered, index, match)[0]
        tax = _tax_token(value) or _above_or_below_tax_token(ordered, box)
    return name, tax


def _party_split(band):
    """定位买卖方双栏分割线；返回 None 表示上下堆叠版式。"""
    if not band:
        return None
    heights = sorted(box["height"] for box in band)
    height = max(1.0, heights[len(heights) // 2])
    buyers = [box for box in band if PARTY_BUYER_HEADER.match(_compact(box["text"]))]
    sellers = [box for box in band if PARTY_SELLER_HEADER.match(_compact(box["text"]))]
    if buyers and sellers:
        buyer_right = sorted(box["right"] for box in buyers)
        seller_left = sorted(box["left"] for box in sellers)
        buyer_top = sorted(box["top"] for box in buyers)
        seller_top = sorted(box["top"] for box in sellers)
        if seller_top[len(seller_top) // 2] - buyer_top[len(buyer_top) // 2] > 3.0 * height:
            return None
        edge_left, edge_right = buyer_right[len(buyer_right) // 2], seller_left[len(seller_left) // 2]
        if edge_right - edge_left > 1.5 * height:
            return (edge_left + edge_right) / 2
    # 没有栏标题时，用两处“名称/纳税人识别号”标签的最大水平间隙定界。
    for pattern in (PARTY_NAME, PARTY_TAX):
        lefts = sorted(box["left"] for box in band if pattern.match(box["text"].strip()))
        if len(lefts) >= 2:
            gaps = [(lefts[position + 1] - lefts[position], (lefts[position] + lefts[position + 1]) / 2)
                    for position in range(len(lefts) - 1)]
            gap, split = max(gaps)
            if gap >= 2.5 * height:
                return split
    lefts = sorted(box["left"] for box in band)
    gaps = [(lefts[position + 1] - lefts[position], (lefts[position] + lefts[position + 1]) / 2)
            for position in range(len(lefts) - 1)]
    if gaps:
        gap, split = max(gaps)
        if gap >= 4.0 * height:
            return split
    return max(box["right"] for box in band) + 1.0


def _page_parties(boxes):
    """从纠偏后的二维框提取买卖方：先定纵带，再定左右分栏，最后分栏独立取值。"""
    items = [box for box in boxes if str(box.get("text", "")).strip()]
    if not items:
        return {}
    markers = [box for box in items if (PARTY_BUYER_HEADER.match(_compact(box["text"]))
                                        or PARTY_SELLER_HEADER.match(_compact(box["text"]))
                                        or PARTY_NAME.match(box["text"].strip())
                                        or PARTY_TAX.match(box["text"].strip()))]
    if not markers:
        return {}
    height = sorted(box["height"] for box in markers)[len(markers) // 2]
    band_top = min(box["top"] for box in markers) - 0.2 * height
    table_tops = [box["top"] for box in items
                  if box["top"] > band_top and TABLE_HEADER.match(_compact(box["text"]))]
    band_bottom = min(table_tops) if table_tops else float("inf")
    band = [box for box in items if band_top <= box["top"] < band_bottom]
    if not band:
        return {}
    split = _party_split(band)
    if split is None:
        sellers = [box for box in band if PARTY_SELLER_HEADER.match(_compact(box["text"]))]
        boundary = min(box["top"] for box in sellers) if sellers else float("inf")
        buyer_name, buyer_tax = _column_parties([box for box in band if box["top"] < boundary])
        seller_name, seller_tax = _column_parties([box for box in band if box["top"] >= boundary])
    else:
        buyer_name, buyer_tax = _column_parties([box for box in band if box["left"] < split])
        seller_name, seller_tax = _column_parties([box for box in band if box["left"] >= split])
    return {"buyer_name": buyer_name, "buyer_tax_id": buyer_tax,
            "seller_name": seller_name, "seller_tax_id": seller_tax}


def _merge_party_evidence(pages):
    merged = {}
    for parties in pages:
        for field, value in parties.items():
            if value and not merged.get(field):
                merged[field] = value
    return merged


def _apply_box_parties(result, parties):
    """二维分栏结果优先于拼行正则；空值不清除已有有效值。"""
    for field in ("buyer_name", "buyer_tax_id", "seller_name"):
        if parties.get(field):
            result[field] = parties[field]
    # 前序分支把右栏销售方税号当成购买方税号时清空，避免错配报销公司。
    seller_tax = parties.get("seller_tax_id")
    if seller_tax and result.get("buyer_tax_id") == seller_tax and not parties.get("buyer_tax_id"):
        result["buyer_tax_id"] = ""


TAX_LABEL_LINE = re.compile(r"统一社会信用代码|纳税人识别号")
BILLING_NOISE = re.compile(r"发\s*票\s*号\s*码|发\s*票\s*代\s*码|密\s*码\s*区|开\s*票\s*日\s*期")
TABLE_HEADER_LINE = re.compile(r"项\s*目\s*名\s*称|货\s*物\s*或\s*应\s*税|规\s*格\s*型\s*号")


def _line_tax_tokens(line, number=""):
    """列出文本行中的 15~20 位凭证号，排除已识别的 20 位票号。"""
    tokens = []
    for match in TAX_TOKEN.finditer(str(line).upper()):
        token = match.group(0)
        if number and token == number:
            continue
        tokens.append((match.start(), token))
    return tokens


def _pick_buyer_tax(tokens, line):
    """并排税号取最左侧；单个税号只有位于左半区才视为购买方。"""
    if not tokens:
        return ""
    if len(tokens) >= 2:
        return tokens[0][1]
    position, token = tokens[0]
    return token if position <= max(1, len(str(line))) * 0.5 else ""


def _tax_id_from_party_labels(lines, number=""):
    """标签行没有税号时，从紧邻上行或表格头上方的值行取购买方税号。

    部分平台模板把“购买方信息统一社会信用代码…”两栏标签整行排在页面底部，
    真正的值行在上方并紧挨表格头；此时按 1~2 行回看不到，需要以表格头为锚点。
    """
    for index, line in enumerate(lines):
        if not (TAX_LABEL_LINE.search(line) and re.search(r"购\s*买\s*方", line)
                and re.search(r"销\s*售\s*方", line)):
            continue
        if _line_tax_tokens(line, number):
            continue
        following = next((item for item in lines[index + 1:] if item.strip()), "")
        if _line_tax_tokens(following, number):
            continue
        above = []
        for item in reversed(lines[:index]):
            if item.strip():
                above.append(item)
                if len(above) == 2:
                    break
        for item in above:
            if BILLING_NOISE.search(item):
                continue
            picked = _pick_buyer_tax(_line_tax_tokens(item, number), item)
            if picked:
                return picked
        header = next((position for position in range(index - 1, -1, -1)
                       if TABLE_HEADER_LINE.search(lines[position])), None)
        if header is not None:
            back = header - 1
            while back >= 0 and not lines[back].strip():
                back -= 1
            if back >= 0 and not BILLING_NOISE.search(lines[back]):
                picked = _pick_buyer_tax(_line_tax_tokens(lines[back], number), lines[back])
                if picked:
                    return picked
    return ""


def invoice_identifiers(text):
    """扫描文本中带标签的发票号码与代码，供文字层和 OFD 页面文本共用。"""
    text = str(text).replace("\u3000", " ").replace("：", ":")
    numbers = re.findall(r"(?:发\s*票\s*号\s*码|Invoice\s*(?:No\.?|Number))\s*:?\s*(\d{20}|\d{8})(?!\d)",
                         text, re.I)
    codes = re.findall(r"(?:发\s*票\s*代\s*码|Invoice\s*Code)\s*:?\s*(\d{10,12})(?!\d)", text, re.I)
    return numbers, codes


def from_text(text: str) -> dict:
    # 提取结果由自动核验流程与存储字段逐项比较。
    text = text.replace("\u3000", " ").replace("：", ":")
    # raw_text 保留调用方原文（仅沿用既有的全角空格/冒号替换），供人工核对与回溯。
    result = {"raw_text": text[:RAW_TEXT_LIMIT], "method": "PDF 文字提取", "warnings": []}
    # 正则匹配使用 NFKC 工作文本：康熙部首等兼容汉字折回标准汉字，
    # 提取出的抬头/税号与记录中的标准写法可直接比较。
    work = normalize_unicode(text)

    def first(pattern: str, source: str = work) -> str:
        match = re.search(pattern, source, re.I)
        return match.group(1).strip() if match else ""

    numbers, codes = invoice_identifiers(work)
    result["number"] = numbers[0] if numbers else ""
    result["code"] = codes[0] if codes else ""
    check_invoice_identifiers(result, numbers, codes)
    dt = first(r"(?:开\s*票\s*日\s*期|Invoice\s*Date)\s*:?\s*(\d{4}\s*[年/.-]\s*\d{1,2}\s*[月/.-]\s*\d{1,2})")
    if dt:
        parts = re.findall(r"\d+", dt)
        result["date"] = f"{int(parts[0]):04}-{int(parts[1]):02}-{int(parts[2]):02}"
    amount_text = work.replace("−", "-").replace("－", "-")
    # 将负号和货币符号一起保留，前面的排版文字不能吞掉负号。
    amount_pattern = r"(-?\s*[¥￥]?\s*-?\s*[\d,]+\.\d{2})(?!\d)"
    # 两位小数未命中时，只接受带货币符号的整数或一位小数，与 money() 支持范围一致。
    loose_pattern = r"(-?\s*[¥￥]\s*-?\s*[\d,]+(?:\.\d)?)(?![\d.])"
    total_prefix = r"(?:价\s*税\s*合\s*计\s*(?:\([^)]*\))?|Total\s*(?:with\s*Tax|Amount))[^\d\n¥￥-]{0,25}"
    lower_prefix = r"小\s*写\s*[)）]?\s*:?\s*"
    # 部分 PDF 将大写金额排在“小写”和货币符号之间。
    distant_prefix = r"小\s*写[^¥￥\n-]{0,160}"
    currency_amount_pattern = r"(-?\s*[¥￥]\s*-?\s*[\d,]+\.\d{2})(?!\d)"
    amount = ""
    for pattern in (total_prefix + amount_pattern, lower_prefix + amount_pattern,
                    distant_prefix + currency_amount_pattern,
                    total_prefix + loose_pattern, lower_prefix + loose_pattern,
                    distant_prefix + loose_pattern):
        amount = first(pattern, amount_text)
        if amount:
            break
    if amount:
        try:
            result["amount_cents"] = money(re.sub(r"\s+", "", amount))
        except UserError as exc:
            result["warnings"].append(str(exc))
    # 限定购买方区块，避免把销售方税号当作购买方税号。
    buyer = first(r"(?:购\s*买\s*方(?:\s*信\s*息)?|Buyer)([\s\S]*?)(?:销\s*售\s*方|Seller|货物或应税|项目名称|$)")
    if buyer:
        name = re.search(r"(?:名\s*称|Name)\s*:\s*([^\n]+)", buyer, re.I)
        tax = re.search(r"(?:纳税人识别号|统一社会信用代码|Tax\s*ID)\s*:?\s*([A-Z0-9]{15,20})(?![A-Z0-9])", buyer, re.I)
        if name and name.group(1).strip():
            result["buyer_name"] = _clean_party_name(name.group(1))
        if tax:
            result["buyer_tax_id"] = tax.group(1).upper()
    legacy_buyer = re.search(r"^[ \t]*购[ \t]+(?:名\s*)?称\s*:\s*(\S[^\n]*?)(?=\s{3,}|$)([\s\S]*?)(?=^[ \t]*(?:销[ \t]+|项目名称|货物或应税)|\Z)",
                             work, re.M)
    if legacy_buyer and not result.get("buyer_name"):
        name = _clean_party_name(legacy_buyer[1])
        # 并排版式里紧跟在“购 名称:”后面的可能是右侧“销 名称:”，不能当作购方抬头。
        if name and not PARTY_LABEL.search(name):
            result["buyer_name"] = name
            tax = re.search(r"(?:纳税人识别号|统一社会信用代码)\s*:?\s*([A-Z0-9]{15,20})(?![A-Z0-9])",
                            legacy_buyer[2], re.I)
            if tax:
                result["buyer_tax_id"] = tax.group(1).upper()
    lines = work.splitlines()
    # 版式零：没有“购买方信息/销售方信息”标题时，同行两组“名称:”就是左右两栏。
    for n, line in enumerate(lines):
        if len(re.findall(r"名\s*称\s*:", line)) < 2:
            continue
        boundary = _party_boundary(line, 0)
        if boundary <= 0:
            continue
        left_lines, right_lines = [_column(line, boundary)], [line[boundary:]]
        for party_line in lines[n + 1:n + 12]:
            if PARTY_STOP.search(party_line):
                break
            column = _party_boundary(party_line, boundary)
            left_lines.append(_column(party_line, column))
            right_lines.append(party_line[column:])
        if _apply_parties(result, "\n".join(left_lines), "\n".join(right_lines)):
            break
    # 版式一：同行出现“购买方信息 … 销售方信息”，按列边界切分左侧购买方区块。
    for n, line in enumerate(lines):
        header = re.search(r"购\s*买\s*方(?:\s*信\s*息)?", line)
        if not header:
            continue
        seller_header = re.search(r"销\s*售\s*方(?:\s*信\s*息)?", line[header.end():])
        if not seller_header:
            continue
        boundary = header.end() + seller_header.start()
        left_lines, right_lines = [], []
        for party_line in lines[n + 1:n + 14]:
            if PARTY_STOP.search(party_line):
                break
            # 左右栏的起始位置随 OCR 空格宽度漂移，逐行按第二组标签重新定界，
            # 避免长抬头把右侧“销售方”名称串进购买方字段。
            column = _party_boundary(party_line, boundary)
            left_lines.append(_column(party_line, column))
            right_lines.append(party_line[column:])
        if _apply_parties(result, "\n".join(left_lines), "\n".join(right_lines)):
            break
    # 版式二：竖排“购 名称 / 买 / 方”标签，且同行左侧确有抬头时才按列切分。
    for n, line in enumerate(lines):
        label = re.match(r"[ \t]*购[ \t]+(?:名\s*)?称[ \t]*:", line)
        if not label:
            continue
        value = line[label.end():].lstrip(" \t")
        gap = re.search(r"[ \t]{3,}", value)
        if not gap or not re.match(r"[^ \t]", value):
            continue
        boundary = len(line) - len(value) + gap.end()
        if not re.search(r"名\s*称\s*:\s*\S", line[:boundary]):
            continue
        party_lines = []
        for party_line in lines[n:n + 12]:
            if PARTY_STOP.search(party_line):
                break
            party_lines.append(party_line)
        left_text = "\n".join(_column(party_line, boundary) for party_line in party_lines)
        right_text = "\n".join(party_line[boundary:] for party_line in party_lines)
        # 右侧必须确实存在另一列“名称”，否则不是并排版式（例如右侧是密码区）。
        if not re.search(r"名\s*称\s*:", right_text):
            continue
        _apply_parties(result, left_text, right_text)
        break
    if not result.get("buyer_tax_id"):
        tax_id = _tax_id_from_party_labels(lines, result.get("number", ""))
        if tax_id:
            result["buyer_tax_id"] = tax_id
    return result


def _amount_key(value: str):
    try:
        return money(value)
    except UserError:
        return " ".join(value.split())


def from_xml(data: bytes) -> dict:
    if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", data, re.I) or b"\x00" in data:
        raise UserError("不支持含 DTD、实体定义或非 UTF-8/GB 编码的 XML。")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise UserError("XML 格式无效。") from exc
    except (LookupError, ValueError) as exc:
        raise UserError(f"XML 编码无法解析：{exc}") from exc

    def tag(node):
        return node.tag.rsplit("}", 1)[-1].lower()

    def find(node, aliases):
        return next((e.text.strip() for e in node.iter() if tag(e) in aliases and e.text and e.text.strip()), "")

    parents = {child: parent for parent in root.iter() for child in parent}

    def inside_detail(node):
        parent = parents.get(node)
        while parent is not None:
            if tag(parent) in XML_DETAIL_TAGS:
                return True
            parent = parents.get(parent)
        return False

    values = {}
    identifiers = {"number": [], "code": []}
    buyer_groups = []
    summary_amounts, detail_amounts = [], []
    preview = []
    remaining = RAW_TEXT_LIMIT
    for node in root.iter():
        name = tag(node)
        if name in {"buyer", "buyerinformation", "purchaser", "purchaserinformation"}:
            buyer_groups.append(node)
        value = (node.text or "").strip()
        if not value:
            continue
        if remaining > 0:
            separator = "\n" if preview else ""
            line = f"{separator}{name}: {value[:remaining]}"[:remaining]
            preview.append(line)
            remaining -= len(line)
        field = XML_TAG_FIELDS.get(name)
        if field:
            if field == "amount":
                (detail_amounts if inside_detail(node) else summary_amounts).append(value)
            else:
                values.setdefault(field, value)
            if field in identifiers:
                identifiers[field].append(value)
    result = {field: values.get(field, "") for field in XML_FIELDS if field != "amount"}
    result.update(method="XML 字段提取", warnings=[], raw_text="".join(preview))
    check_invoice_identifiers(result, identifiers["number"], identifiers["code"])
    for node in buyer_groups:
        if result["buyer_name"] and result["buyer_tax_id"]:
            break
        result["buyer_name"] = result["buyer_name"] or find(node, {"name"})
        result["buyer_tax_id"] = result["buyer_tax_id"] or find(node, {"taxid", "taxno", "taxpayerid"})
    dt = result["date"]
    digits = re.findall(r"\d+", dt)
    if len(digits) >= 3:
        result["date"] = f"{int(digits[0]):04}-{int(digits[1]):02}-{int(digits[2]):02}"
    elif re.fullmatch(r"\d{8}", dt):
        result["date"] = f"{dt[:4]}-{dt[4:6]}-{dt[6:]}"
    # 优先取汇总区块的价税合计，避免明细行同名标签先出现时抓错单行金额。
    amount = summary_amounts[0] if summary_amounts else detail_amounts[0] if detail_amounts else ""
    if len({_amount_key(value) for value in summary_amounts}) > 1:
        result["warnings"].append("XML 汇总层出现多个不一致的价税合计，请核对原件。")
    if amount:
        try:
            result["amount_cents"] = money(amount)
        except UserError as exc:
            result["warnings"].append(str(exc))
    return result


def from_recognition(pages, method, warnings=()):
    pages = list(pages)
    raw = "\n".join(page[0] for page in pages)
    reliable = "\n".join(page[1] for page in pages)
    # 低于 MIN_SCORE 的行保留原始文本与得分，供金额大小写交叉校验使用。
    page_low_lines = [page[2] if len(page) > 2 else () for page in pages]
    box_pages = [page[3] if len(page) > 3 else () for page in pages]
    result = from_text(reliable)
    observed = result.copy() if raw == reliable else from_text(raw)
    # 二维分栏证据分别进入 reliable / raw 双轨：低分框仍会阻断 ocr_unconfirmed。
    reliable_parties = _merge_party_evidence(
        _page_parties([box for box in boxes if float(box.get("score", 0)) >= MIN_SCORE])
        for boxes in box_pages)
    raw_parties = _merge_party_evidence(_page_parties(boxes) for boxes in box_pages)
    _apply_box_parties(result, reliable_parties)
    _apply_box_parties(observed, raw_parties)
    result.update(raw_text=raw[:RAW_TEXT_LIMIT], method=method, recognition_version=EVIDENCE_VERSION)
    result["warnings"].extend(warnings)

    def same_page_confirmation(cents):
        # 小写金额与中文大写必须同页互证；跨页出现的大写不能确认另一页的低分小写金额。
        return any(from_text(page[0]).get("amount_cents") == cents
                   and amount_cross_checked(page[0], cents, page_lows)
                   for page, page_lows in zip(pages, page_low_lines))

    amount_confirmed = False
    if observed.get("amount_cents") and observed["amount_cents"] != result.get("amount_cents"):
        if same_page_confirmation(observed["amount_cents"]):
            # 小写金额与大写金额精确一致：该金额字段视为已确认，不再因行级得分 0.93-0.97 阻断。
            result["amount_cents"] = observed["amount_cents"]
            amount_confirmed = True
        elif not result.get("amount_cents"):
            # 保留候选金额供人工核对，但保持 ocr_unconfirmed 阻断自动选票。
            result["amount_cents"] = observed["amount_cents"]
            result["warnings"].append(AMOUNT_UNCONFIRMED_WARNING)
    for field in OCR_FIELDS:
        value = result.get(field)
        if isinstance(value, str) and "□" in value:
            result[field] = ""
    if observed.get("multiple_invoice_identifiers") and not result.get("multiple_invoice_identifiers"):
        result["multiple_invoice_identifiers"] = True
        result["warnings"].append(MULTIPLE_INVOICE_IDENTIFIERS_WARNING)
    if any(observed.get(field) and observed[field] != result.get(field)
           for field in OCR_FIELDS if not (field == "amount_cents" and amount_confirmed)):
        result["warnings"].append(f"原件有字段未达到本地识别可信度要求（{MIN_SCORE:.0%}）。")
    if not has_required_fields(result):
        result["warnings"].append("本地识别未能确认全部必需字段，请核对原件或补充可识别的同票文件。")
    if result["warnings"]:
        result["ocr_unconfirmed"] = True
    return result


def _check_size(data):
    if len(data) > MAX_BYTES:
        raise UserError("单个文件不能超过 20 MB。")
    if not data:
        raise UserError("文件为空。")


def _read_pdf(data, *, detect_scans=False):
    if not data.startswith(b"%PDF-"):
        raise UserError("文件内容不是有效的 PDF。")
    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise UserError("PDF 已加密，请解密后导入。")
        if len(reader.pages) > 20:
            raise UserError("每个 PDF 最多处理 20 页，请分别保存后导入。")
        parts = []
        scanned = False
        for page in reader.pages:
            content = page.get_contents()
            if content and len(content.get_data()) > 10 * 1024 * 1024:
                raise UserError("PDF 页面内容过大，请另存为简化的 PDF 后导入。")
            text = page.extract_text(extraction_mode="layout") or ""
            parts.append(text)
            if detect_scans and not scanned:
                characters = sum(char.isalnum() for char in text)
                scanned = characters == 0 or (characters < 48 and bool(len(page.images)))
        return parts, scanned
    except NotImplementedError as exc:
        raise UserError(f"PDF 使用了暂不支持的加密或内容处理方式，请解密或重新另存后导入：{exc}") from exc
    except PdfReadError as exc:
        raise UserError(f"PDF 无法读取：{exc}") from exc


def _sparse_text(text):
    """True when a page has (almost) no text layer and must be recognized from its image."""
    return sum(char.isalnum() for char in text) < 48


def _complete_pdf(data, parts, result):
    if result.get("multiple_invoice_identifiers"):
        return result, False
    layers = [result] if len(parts) == 1 else [from_text(text) for text in parts]
    complete = has_required_fields(result) and not result["warnings"]
    indices = []
    for index, (text, layer) in enumerate(zip(parts, layers)):
        if _sparse_text(text):
            # 扫描页没有可读文字层，只能靠渲染识别补全字段。
            indices.append(index)
        elif not complete:
            # 整份文字层缺少必需字段时才逐页补做 OCR。
            if layer["warnings"] or not has_required_fields(layer):
                indices.append(index)
        elif layer["warnings"]:
            # 文字层本身异常（如金额无法解析），仍需图像交叉核验。
            indices.append(index)
    if not indices:
        return result, False
    pages = [(text, text) for text in parts]
    warnings = []
    try:
        for index, page in zip(indices, recognize_pdf_pages(data, indices)):
            raw, reliable = page[0], page[1]
            low_lines = page[2] if len(page) > 2 else ()
            layer = layers[index]
            image = from_text(reliable)
            if any(layer.get(field) and image.get(field)
                   and comparable(field, layer[field]) != comparable(field, image[field]) for field in OCR_FIELDS):
                warnings.append(f"第 {index + 1} 页文字层与图像识别结果不一致。")
            # 只有扫描页（几乎没有文字层）才用二维框覆盖买卖方；矢量文字层保持原有版式解析。
            boxes = page[3] if len(page) > 3 and _sparse_text(parts[index]) else ()
            pages[index] = (parts[index] + "\n" + raw, parts[index] + "\n" + reliable, low_lines, boxes)
    except UserError as exc:
        warnings.append(str(exc))
    return from_recognition(pages, "PDF 本地识别", warnings), True


def _extract_image(data, suffix):
    signatures = {".png": b"\x89PNG\r\n\x1a\n", ".jpg": b"\xff\xd8\xff", ".jpeg": b"\xff\xd8\xff"}
    if suffix not in signatures or not data.startswith(signatures[suffix]):
        raise UserError("文件格式与扩展名不匹配，或格式暂不支持。")
    try:
        pages = [recognize_raster(data)]
    except UserError as exc:
        return from_recognition([], "图片本地识别", [str(exc)])
    return from_recognition(pages, "图片本地识别")


def _ofd_structured_values(document):
    """把 OFD 结构层（内置发票 XML / CustomDatas / CustomTag）归一化为字段值。"""
    raw = {}
    for name, value in document["custom"].items():
        if field := OFD_CUSTOM_FIELDS.get(name):
            raw.setdefault(field, value)
    for name, value in document["tags"].items():
        if field := OFD_TAG_FIELDS.get(name):
            raw.setdefault(field, value)
    values = {}
    number = re.sub(r"\s+", "", raw.get("number", ""))
    if re.fullmatch(r"\d{8}|\d{20}", number):
        values["number"] = number
    code = re.sub(r"\s+", "", raw.get("code", ""))
    if re.fullmatch(r"\d{10}|\d{12}", code):
        values["code"] = code
    digits = re.findall(r"\d+", raw.get("date", ""))
    if len(digits) >= 3:
        values["date"] = f"{int(digits[0]):04}-{int(digits[1]):02}-{int(digits[2]):02}"
    for field in ("buyer_name", "seller_name"):
        if value := re.sub(r"\s+", "", raw.get(field, "")):
            values[field] = value
    tax_id = re.sub(r"\s+", "", raw.get("buyer_tax_id", "")).upper()
    if re.fullmatch(r"[A-Z0-9]{15,20}", tax_id):
        values["buyer_tax_id"] = tax_id
    if raw.get("amount"):
        try:
            values["amount_cents"] = money(raw["amount"])
        except UserError:
            pass
    return values


def _ofd_result(document):
    """优先复用 OFD 包内的结构化发票 XML，再用 CustomDatas/CustomTag 补齐缺失字段。"""
    result = None
    for payload in document["attachments"]:
        try:
            parsed = from_xml(payload)
        except UserError:
            continue
        if parsed.get("number"):
            result = parsed
            break
    if result is None:
        result = {"raw_text": "", "method": "OFD 结构提取", "warnings": []}
    for field, value in _ofd_structured_values(document).items():
        if not result.get(field):
            result[field] = value
    return result


def _ofd_page_layer(evidence, pages):
    """逐页解析页面文字层，返回字段冲突与不可忽略的文字层告警。"""
    conflicts, warnings = [], []
    for page in pages:
        parsed = from_text(page)
        for warning in parsed.get("warnings", ()):
            if warning != MULTIPLE_INVOICE_IDENTIFIERS_WARNING and warning not in warnings:
                warnings.append(warning)
        for field in OCR_FIELDS:
            if (evidence.get(field) and parsed.get(field)
                    and comparable(field, evidence[field]) != comparable(field, parsed[field])
                    and field not in conflicts):
                conflicts.append(field)
    return conflicts, warnings


def _ofd_evidence(data, *, render):
    document = ofd_document(data)
    structured = _ofd_result(document)
    text = document["text"]
    layer_warnings = list(structured["warnings"])
    # 单页 OFD 的完整文本与页面文本相同，去重后只解析一次。
    pages = dict.fromkeys(([text] if text else []) + list(document.get("pages") or ()))
    if has_required_fields(structured) and not layer_warnings:
        # 结构层完整时仍扫描页面文字：元数据只记录一张票时，页面文本仍可能包含多张发票。
        numbers, codes = invoice_identifiers(text or "")
        if structured.get("number"):
            numbers = [structured["number"], *numbers]
        if structured.get("code"):
            codes = [structured["code"], *codes]
        check_invoice_identifiers(structured, numbers, codes)
        # 元数据可能声明了与页面文字层相反的金额/日期/抬头；先比对完整文字层，
        # 再逐页比对，避免第 1 页匹配、后续页字段冲突时漏检。
        conflicts, page_warnings = _ofd_page_layer(structured, pages)
        for warning in page_warnings:
            if warning not in structured["warnings"]:
                structured["warnings"].append(warning)
        if conflicts and OFD_LAYER_CONFLICT_WARNING not in structured["warnings"]:
            structured["warnings"].append(OFD_LAYER_CONFLICT_WARNING)
        # 文字层保留发票标题等上下文，供邮件筛选与详情展示；字段仍以结构层为准。
        structured.update(raw_text=(text or structured.get("raw_text") or "")[:RAW_TEXT_LIMIT],
                          method="OFD 结构提取", recognition_version=EVIDENCE_VERSION)
        return structured
    parsed = from_text(text)
    conflicts = [field for field in OCR_FIELDS
                 if structured.get(field) and parsed.get(field)
                 and comparable(field, structured[field]) != comparable(field, parsed[field])]
    # 部分元数据（缺必需字段或自带异常）也要逐页检查字段冲突与页面告警；
    # 完整文字层已解析过，只再解析各单独页面，避免同一页重复执行 from_text()。
    page_conflicts, page_warnings = _ofd_page_layer(structured, [page for page in pages if page != text])
    conflicts = list(dict.fromkeys([*conflicts, *page_conflicts]))
    for warning in page_warnings:
        if warning not in parsed["warnings"]:
            parsed["warnings"].append(warning)
    if not conflicts:
        for field in OCR_FIELDS:
            if structured.get(field) and not parsed.get(field):
                parsed[field] = structured[field]
    # 结构层自身的异常（如汇总金额互相矛盾）不能因为改走文字层而丢失。
    parsed["warnings"].extend(layer_warnings)
    if not conflicts and parsed.get("number") and has_required_fields(parsed) and not parsed["warnings"]:
        parsed.update(raw_text=text[:RAW_TEXT_LIMIT], method="OFD 文字提取", recognition_version=EVIDENCE_VERSION)
        return parsed
    if not render:
        # 邮件预筛不渲染页面，但冲突告警必须保留，避免被当作无异常重复件。
        if conflicts and OFD_LAYER_CONFLICT_WARNING not in parsed["warnings"]:
            parsed["warnings"].append(OFD_LAYER_CONFLICT_WARNING)
        return parsed
    # 结构层与文字层都无法确认全部字段时才渲染页面做本地识别；文字层告警仍需保留。
    warnings = [OFD_LAYER_CONFLICT_WARNING] if conflicts else []
    warnings = list(dict.fromkeys([*warnings, *page_warnings]))
    return from_recognition(recognize_ofd(data), "OFD 本地识别", warnings)


def _extract_ofd(data):
    try:
        return _ofd_evidence(data, render=True)
    except UserError as exc:
        return from_recognition([], "OFD 本地识别", [str(exc)])


def extract(data: bytes, suffix: str) -> dict:
    _check_size(data)
    if suffix == ".xml":
        return from_xml(data)
    if suffix == ".pdf":
        parts, _ = _read_pdf(data)
        return _complete_pdf(data, parts, from_text("\n".join(parts)))[0]
    if suffix == ".ofd":
        return _extract_ofd(data)
    return _extract_image(data, suffix)


def inspect_mail_document(data, suffix, *, allow_ocr):
    _check_size(data)
    if suffix == ".xml":
        return from_xml(data), False, False
    if suffix == ".pdf":
        parts, scanned = _read_pdf(data, detect_scans=True)
        result = from_text("\n".join(parts))
        needs_ocr = scanned or not has_required_fields(result) or bool(result["warnings"])
        if allow_ocr and needs_ocr or has_invoice_title(result):
            result, ocr = _complete_pdf(data, parts, result)
            return result, False, ocr
        return result, needs_ocr, False
    if suffix == ".ofd":
        result = _ofd_evidence(data, render=False)
        deferred = not allow_ocr and not (has_invoice_content(result) or has_invoice_title(result))
        return result, deferred, False
    return _extract_image(data, suffix), False, True
def _eml_text(part) -> str:
    try:
        text = part.get_content()
    except (KeyError, LookupError, UnicodeError):
        return ""
    return text if isinstance(text, str) else ""


def eml_attachments(data: bytes) -> list[dict]:
    """读取本地 .eml 的受支持附件，并复用邮箱路径的内联装饰图过滤规则。

    返回条目为 {"name", "payload", "oversized"}；oversized 表示单个附件超过
    MAX_BYTES，由调用方按附件记录错误，不影响同封邮件的其他附件。message/rfc822
    嵌套转发邮件的附件由 walk() 一并展开，主题与正文用于判断发票上下文。
    """
    message = BytesParser(policy=policy.default).parsebytes(data)
    subjects = [str(message.get("Subject") or "")]
    texts, parts = [], []
    for part in message.walk():
        if part.get_content_type() == "message/rfc822":
            if title := part.get("Subject"):
                subjects.append(str(title))
            continue
        if part.is_multipart():
            continue
        name = part.get_filename()
        if not name:
            if part.get_content_type() in {"text/plain", "text/html"}:
                texts.append(_eml_text(part))
            continue
        name = Path(name.replace("\\", "/")).name
        suffix = Path(name).suffix.lower()
        if suffix not in SUPPORTED:
            continue
        parts.append((name, suffix, part.get_content_disposition() or "", part.get_payload(decode=True) or b""))
    context = bool(INVOICE_NAME_HINT.search("\n".join([*subjects, *texts])))
    has_document = any(suffix in SUPPORTED - IMAGE_SUFFIXES for _, suffix, _, _ in parts)
    attachments = []
    for name, suffix, disposition, payload in parts:
        if suffix in IMAGE_SUFFIXES:
            hinted = bool(INVOICE_NAME_HINT.search(name))
            # logo/banner/signature/pixel 等装饰图，以及同封邮件已有 PDF/XML/OFD
            # 主文档时的普通内联签名图，都不是发票原件，直接跳过。
            if DECORATIVE_IMAGE.fullmatch(Path(name).stem) and not hinted:
                continue
            if disposition == "inline" and not hinted and (has_document or not context):
                continue
        attachments.append({"name": name, "payload": payload, "oversized": len(payload) > MAX_BYTES})
    return attachments
