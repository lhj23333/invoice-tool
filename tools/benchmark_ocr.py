"""本地发票识别 Benchmark 与性能/误差剖析工具（只读）。

本工具不修改 invoice_workbench 的识别算法、阈值或提取逻辑，只调用现有
extract() / from_text() / from_recognition() / verify_record() 并在外层采集
耗时与中间证据。运行前后会核对样本原件的 SHA-256，任何改动都会立即失败。

示例：
  python tools/benchmark_ocr.py --init-manifest --dataset samples \
      --manifest .test-tmp/bench/samples-manifest.json --mark-verified-xml
  python tools/benchmark_ocr.py --dataset samples \
      --manifest .test-tmp/bench/samples-manifest.json \
      --output .test-tmp/bench/reports --include-unverified
"""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field as dc_field
from datetime import datetime
from difflib import SequenceMatcher
from io import BytesIO
from pathlib import Path
from time import perf_counter
from zipfile import BadZipFile, ZipFile
import argparse
import hashlib
import json
import logging
import math
import os
import re
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pypdf import PdfReader

from invoice_workbench import extract as extract_module
from invoice_workbench import recognition as recognition_module
from invoice_workbench.domain import UserError, comparable, money, yuan
from invoice_workbench.filesystem import is_directory_link
from invoice_workbench.recognition import EVIDENCE_VERSION, MIN_SCORE, chinese_amount
from invoice_workbench.verification import FIELDS, TITLES, verify_record

MANIFEST_VERSION = 1
SUPPORTED = set(extract_module.SUPPORTED)
REQUIRED_FIELDS = extract_module.REQUIRED_FIELDS
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png"}
CAUSES = (
    "DECODE_OR_RENDER_ERROR",
    "CONFIDENCE_FILTER_DROP",
    "REGEX_EXTRACT_ERROR",
    "LAYOUT_LINE_RECON_ERROR",
    "OCR_REC_ERROR",
    "OCR_DET_MISS",
    "VERIFY_RULE_BLOCK",
)
CAUSE_NOTES = {
    "DECODE_OR_RENDER_ERROR": "图片解码、PDF 文字层/PDFium 渲染或 OFD 转 PNG 阶段报错。",
    "CONFIDENCE_FILTER_DROP": "from_text(raw) 命中真值，但 from_text(reliable) 丢失或出错。",
    "REGEX_EXTRACT_ERROR": "归一化真值已完整出现在 reliable 文本中，但字段未提取或提取错误。",
    "LAYOUT_LINE_RECON_ERROR": "原始 OCR 框可还原真值，但 reliable 拼行后拆散或错列。",
    "OCR_REC_ERROR": "原始 OCR 框存在高相似度内容，但字符识别有误。",
    "OCR_DET_MISS": "原始 OCR 框完全未检出对应内容。",
    "VERIFY_RULE_BLOCK": "已标注字段全部提取正确，但 verify_record() 仍返回 passed=False。",
}
FORMAT_GROUPS = {
    ".jpg": "图片(.jpg/.png)",
    ".jpeg": "图片(.jpg/.png)",
    ".png": "图片(.jpg/.png)",
    ".pdf": ".pdf",
    ".ofd": ".ofd",
    ".xml": ".xml",
}
FORMAT_ORDER = ("图片(.jpg/.png)", ".pdf", ".ofd", ".xml")
STAGES = (
    ("decode_render_ms", "解码/渲染"),
    ("ocr_engine_ms", "OCR 推理"),
    ("line_recon_ms", "行重构"),
    ("regex_extract_ms", "字段提取"),
    ("verify_ms", "自动核验"),
    ("total_ms", "总耗时"),
)
DECODE_HINTS = (
    "无法读取",
    "无法转换",
    "转换失败",
    "无法识别",
    "不是有效的",
    "格式与扩展名",
    "像素过多",
    "文件为空",
    "不能超过",
    "缺少文档入口",
    "无法读取 OFD",
    "模型不完整",
    "OCR 模型",
)


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def _quiet_ocr():
    """只调整本进程的日志级别，不改变 OCR 行为。"""
    logger = logging.getLogger("RapidOCR")
    logger.setLevel(logging.WARNING)
    # RapidOCR 在首次导入时会重新把级别设为 INFO，这里直接关闭其控制台日志，
    # 让 Benchmark 的终端摘要保持可读；识别异常仍通过返回值/异常暴露。
    logger.disabled = True


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_path(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _percentile(values, fraction):
    values = sorted(float(value) for value in values)
    if not values:
        return 0.0
    if len(values) == 1:
        return values[0]
    position = (len(values) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return values[lower]
    return values[lower] * (upper - position) + values[upper] * (position - lower)


def _mean(values):
    values = list(values)
    return sum(values) / len(values) if values else 0.0


def _rate(hit, total):
    return hit / total if total else None


def _round(value, digits=3):
    return round(float(value), digits)


def _resolve_dataset(dataset):
    path = Path(dataset).expanduser().resolve()
    if not path.is_dir():
        raise UserError(f"样本目录不存在或不是目录：{path}")
    return path


def _relative_to(path: Path, dataset: Path) -> str:
    return path.relative_to(dataset).as_posix()


def scan_dataset(dataset) -> list[Path]:
    """递归扫描受支持的发票文件，跳过符号链接、目录链接和隐藏目录/文件。"""
    dataset = Path(dataset)
    found = []
    for base, dirs, names in os.walk(dataset, followlinks=False):
        kept = []
        for name in sorted(dirs):
            if name.startswith("."):
                continue
            path = Path(base) / name
            try:
                if is_directory_link(path):
                    continue
            except OSError:
                continue
            kept.append(name)
        dirs[:] = kept
        for name in sorted(names):
            if name.startswith("."):
                continue
            path = Path(base) / name
            if path.is_symlink() or not path.is_file():
                continue
            if path.suffix.lower() in SUPPORTED:
                found.append(path)
    return found


def _default_expected():
    return {field: (0 if field == "amount_cents" else "") for field in FIELDS}


def _normalize_expected(raw):
    if not isinstance(raw, dict):
        raw = {}
    expected = {}
    for field in FIELDS:
        default = 0 if field == "amount_cents" else ""
        value = raw.get(field, default)
        if field == "amount_cents":
            try:
                expected[field] = int(value or 0)
            except (TypeError, ValueError):
                raise UserError("清单中的 amount_cents 必须是整数分。") from None
        else:
            if value is None:
                value = ""
            if isinstance(value, (dict, list, tuple, set)):
                raise UserError(f"清单字段 {field} 必须是字符串。")
            expected[field] = str(value).strip()
    return expected


def _draft_expected(result):
    expected = {}
    for field in FIELDS:
        value = result.get(field, 0 if field == "amount_cents" else "")
        if field == "amount_cents":
            try:
                expected[field] = int(value or 0)
            except (TypeError, ValueError):
                expected[field] = 0
        else:
            expected[field] = str(value or "").strip()
    return expected


def draft_expected(result) -> dict:
    """公开给测试与外部脚本使用的草稿真值生成函数。"""
    return _draft_expected(result)


def load_manifest(manifest_path) -> dict:
    path = Path(manifest_path)
    if not path.is_file():
        raise UserError(f"清单文件不存在：{path}。请先运行 --init-manifest 生成草稿。")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UserError(f"清单文件无法读取：{exc}") from exc
    if not isinstance(raw, dict) or raw.get("version") != MANIFEST_VERSION:
        raise UserError("清单格式不兼容：需要 version=1 的 JSON 对象。")
    items = raw.get("items")
    if not isinstance(items, list):
        raise UserError("清单缺少 items 数组。")
    entries, seen = [], set()
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise UserError(f"清单第 {index} 项不是对象。")
        file = str(item.get("file", "")).replace("\\", "/").strip()
        parts = Path(file).parts
        if not file or file.startswith("/") or ".." in parts or ":" in file:
            raise UserError(f"清单第 {index} 项的 file 必须是数据集内的相对路径。")
        key = file.casefold()
        if key in seen:
            raise UserError(f"清单包含重复文件：{file}")
        seen.add(key)
        if not isinstance(item.get("verified", False), bool):
            raise UserError(f"清单第 {index} 项的 verified 必须是布尔值。")
        entry = dict(item)
        entry["file"] = file
        entry["sha256"] = str(item.get("sha256") or "").strip().lower()
        entry["verified"] = item.get("verified", False)
        tags = item.get("tags") or []
        if not isinstance(tags, list):
            tags = []
        entry["tags"] = [str(tag) for tag in tags]
        entry["expected"] = _normalize_expected(item.get("expected"))
        entries.append(entry)
    return {"version": MANIFEST_VERSION, "items": entries}


def _write_manifest(manifest_path: Path, manifest: dict):
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    temporary = manifest_path.with_name(manifest_path.name + ".tmp")
    try:
        temporary.write_text(payload, encoding="utf-8")
        os.replace(temporary, manifest_path)
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 清单初始化
# ---------------------------------------------------------------------------

def init_manifest(dataset, manifest_path, *, mark_verified_xml=False) -> dict:
    """扫描数据集并用当前 extract() 预填草稿真值，已存在条目保留不覆盖。"""
    _quiet_ocr()
    dataset = _resolve_dataset(dataset)
    manifest_path = Path(manifest_path).expanduser().resolve()
    files = scan_dataset(dataset)
    before = {path: _sha256_path(path) for path in files}
    manifest = load_manifest(manifest_path) if manifest_path.exists() else {"version": MANIFEST_VERSION, "items": []}
    by_file = {item["file"]: item for item in manifest["items"]}
    created = preserved = marked = failed = 0
    for path in files:
        relative = _relative_to(path, dataset)
        item = by_file.get(relative)
        if item is None:
            try:
                result = extract_module.extract(path.read_bytes(), path.suffix.lower())
                expected = _draft_expected(result)
            except Exception as exc:
                failed += 1
                expected = _default_expected()
                print(f"警告：{relative} 预填失败：{exc}", file=sys.stderr)
            auto_verified = bool(mark_verified_xml and path.suffix.lower() == ".xml")
            item = {"file": relative, "sha256": before[path], "verified": auto_verified, "tags": [],
                    "expected": expected}
            manifest["items"].append(item)
            by_file[relative] = item
            created += 1
            if auto_verified:
                marked += 1
        else:
            preserved += 1
            if not item["sha256"]:
                item["sha256"] = before[path]
            elif item["sha256"] != before[path]:
                print(f"警告：{relative} 已存在清单条目但原件哈希已变化，保留原条目，请重新核对。", file=sys.stderr)
            if mark_verified_xml and path.suffix.lower() == ".xml" and not item["verified"]:
                item["verified"] = True
                marked += 1
    manifest["items"].sort(key=lambda entry: entry["file"].casefold())
    _write_manifest(manifest_path, manifest)
    after = {path: _sha256_path(path) for path in files}
    changed = [ _relative_to(path, dataset) for path in files if before.get(path) != after.get(path) ]
    if changed:
        raise UserError("初始化期间样本原件发生变化，已停止： " + "、".join(changed[:5]))
    return {"created": created, "preserved": preserved, "marked": marked, "failed": failed,
            "total": len(files), "manifest": str(manifest_path)}


# ---------------------------------------------------------------------------
# 外部数据集接入
# ---------------------------------------------------------------------------

def _paddle_field(question):
    text = re.sub(r"\s+", "", str(question or ""))
    if not text:
        return None
    if "发票代码" in text:
        return "code"
    if "发票号码" in text or "发票号" in text:
        return "number"
    if "开票日期" in text or "日期" in text:
        return "date"
    if "价税合计" in text or "小写" in text or "合计金额" in text:
        return "amount_cents"
    seller = "销售方" in text or "销方" in text
    buyer = "购买方" in text or "购方" in text
    if seller:
        return "seller_name" if "名称" in text else None
    if buyer:
        if "名称" in text:
            return "buyer_name"
        if "税号" in text or "识别号" in text:
            return "buyer_tax_id"
    if "纳税人识别号" in text or "税号" in text:
        return "buyer_tax_id"
    return None


def _paddle_links(annotation):
    links = annotation.get("linking")
    if links is None:
        return []
    if isinstance(links, (str, int)):
        links = [links]
    if isinstance(links, dict):
        links = [links]
    result = []
    for link in links if isinstance(links, list) else []:
        if isinstance(link, dict):
            link = link.get("id")
        if link is not None:
            result.append(str(link))
    return result


def _paddle_text(annotation):
    return str(annotation.get("transcription") or annotation.get("text") or "").strip()


def _paddle_linked_texts(question, answers, answers_by_id):
    texts = [_paddle_text(answers_by_id[answer_id]) for answer_id in _paddle_links(question)
             if answer_id in answers_by_id]
    if not texts:
        question_id = str(question.get("id"))
        texts = [_paddle_text(answer) for answer in answers if question_id in _paddle_links(answer)]
    return [text for text in texts if text]


def _paddle_date(text):
    digits = re.findall(r"\d+", str(text or ""))
    if len(digits) >= 3:
        year, month, day = int(digits[0]), int(digits[1]), int(digits[2])
    elif len(digits) == 1 and len(digits[0]) == 8:
        value = digits[0]
        year, month, day = int(value[:4]), int(value[4:6]), int(value[6:])
    else:
        return ""
    try:
        return datetime(year, month, day).date().isoformat()
    except ValueError:
        return ""


def _paddle_value(field, texts):
    parts = [str(text).strip() for text in texts if str(text).strip()]
    if not parts:
        return 0 if field == "amount_cents" else ""
    if field in {"buyer_name", "seller_name"}:
        value = "".join(parts)
        value = re.sub(r"^(?:购买方|销售方|购方|销方)?(?:名称)?[:：]?", "", value)
        return re.sub(r"\s+", "", value)
    if field in {"number", "code"}:
        pattern = r"\d{20}|\d{8}" if field == "number" else r"\d{10,12}"
        for part in parts:
            match = re.search(rf"(?<!\d)(?:{pattern})(?!\d)", part)
            if match:
                return match.group(0)
        return ""
    if field == "date":
        for part in parts:
            value = _paddle_date(part)
            if value:
                return value
        return ""
    if field == "amount_cents":
        for part in parts:
            upper = re.sub(r"[^零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿圆元角分整正]", "", part)
            if upper:
                cents = chinese_amount(upper)
                if cents:
                    return int(cents)
            match = re.search(r"-?[¥￥]?\s*-?[\d,]+(?:\.\d{1,2})?", part)
            if match:
                try:
                    cents = money(match.group(0))
                except UserError:
                    continue
                if cents > 0:
                    return int(cents)
        return 0
    if field == "buyer_tax_id":
        for part in parts:
            compact = re.sub(r"\s+", "", part)
            for token in re.findall(r"[A-Za-z0-9]{15,20}", compact):
                if re.fullmatch(r"[A-Za-z0-9]{15,20}", token):
                    return token.upper()
        return ""
    return ""


def _paddle_complete(expected):
    if not all(_has_value(field, expected.get(field)) for field in REQUIRED_FIELDS):
        return False
    return len(str(expected.get("number", ""))) != 8 or bool(expected.get("code"))


def _paddle_image_path(source, json_path, name):
    relative = Path(str(name).replace("\\", "/"))
    if relative.is_absolute() or ".." in relative.parts:
        return None
    for base in (json_path.parent, source, source / "images", source / "train", source / "val",
                 source / "imgs", source / "JPEGImages"):
        candidate = (base / relative).resolve()
        if candidate.is_file() and candidate.is_relative_to(source):
            return candidate
    return None


def _paddle_entries(path):
    entries = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        name, separator, payload = line.partition("\t")
        if not separator:
            match = re.match(r"^(\S+)\s+(\[.*)$", line)
            if not match:
                continue
            name, payload = match.groups()
        try:
            annotations = json.loads(payload)
        except ValueError:
            continue
        if isinstance(annotations, dict):
            annotations = annotations.get("annotations") or annotations.get("data") or []
        if isinstance(annotations, list):
            entries.append((name, annotations))
    return entries


def import_paddle_zzsfp(source, manifest_path) -> dict:
    """解析 PaddleOCR zzsfp 的 train/val JSONL，生成标准 manifest。"""
    _quiet_ocr()
    source = Path(source).expanduser().resolve()
    if not source.is_dir():
        raise UserError(f"zzsfp 目录不存在或不是目录：{source}")
    manifest_path = Path(manifest_path).expanduser().resolve()
    json_files = [path for path in (source / "train.json", source / "val.json") if path.is_file()]
    if not json_files:
        raise UserError("zzsfp 目录中未找到 train.json 或 val.json。")
    manifest = load_manifest(manifest_path) if manifest_path.exists() else {"version": MANIFEST_VERSION, "items": []}
    by_file = {item["file"]: item for item in manifest["items"]}
    watched = {path: _sha256_path(path) for path in json_files}
    created = merged = verified = skipped = 0
    for split_path in json_files:
        split = split_path.stem
        for name, annotations in _paddle_entries(split_path):
            image = _paddle_image_path(source, split_path, name)
            if image is None:
                skipped += 1
                print(f"警告：找不到 zzsfp 图片 {name}", file=sys.stderr)
                continue
            digest = _sha256_path(image)
            watched[image] = digest
            answers = [annotation for annotation in annotations
                       if str(annotation.get("label", "")).strip().lower() in {"answer", "答案"}]
            questions = [annotation for annotation in annotations
                         if str(annotation.get("label", "")).strip().lower() in {"question", "问题"}]
            answers_by_id = {str(answer.get("id")): answer for answer in answers if answer.get("id") is not None}
            expected = _default_expected()
            for question in questions:
                field = _paddle_field(question.get("transcription") or question.get("text"))
                if not field or _has_value(field, expected.get(field)):
                    continue
                texts = _paddle_linked_texts(question, answers, answers_by_id)
                value = _paddle_value(field, texts)
                if _has_value(field, value):
                    expected[field] = value
            complete = _paddle_complete(expected)
            relative = _relative_to(image, source)
            tags = ["zzsfp", split]
            existing = by_file.get(relative)
            if existing is not None and existing.get("sha256") == digest:
                existing["tags"] = sorted(set(existing["tags"]) | set(tags))
                for field in FIELDS:
                    if not _has_value(field, existing["expected"].get(field)) and _has_value(field, expected.get(field)):
                        existing["expected"][field] = expected[field]
                existing["verified"] = bool(existing["verified"] or complete)
                merged += 1
            elif existing is not None:
                print(f"警告：{relative} 已有不同哈希的清单条目，保留原条目。", file=sys.stderr)
                merged += 1
            else:
                item = {"file": relative, "sha256": digest, "verified": bool(complete), "tags": tags,
                        "expected": expected}
                manifest["items"].append(item)
                by_file[relative] = item
                created += 1
            if by_file[relative]["verified"]:
                verified += 1
    manifest["items"].sort(key=lambda entry: entry["file"].casefold())
    _write_manifest(manifest_path, manifest)
    after = {path: _sha256_path(path) for path in watched}
    changed = [path for path in watched if watched[path] != after.get(path)]
    if changed:
        raise UserError("导入期间 zzsfp 源文件发生变化，已停止： " + "、".join(str(path) for path in changed[:5]))
    return {"created": created, "merged": merged, "verified": verified, "skipped": skipped,
            "total": len(manifest["items"]), "manifest": str(manifest_path)}


# ---------------------------------------------------------------------------
# 工作区只读导出
# ---------------------------------------------------------------------------

def _workspace_index(workspace):
    workspace = Path(workspace).expanduser().resolve()
    if not workspace.is_dir():
        raise UserError(f"工作区目录不存在：{workspace}")
    candidates = [workspace / "invoices.json", workspace / ".invoice-workbench" / "invoices.json"]
    for path in candidates:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise UserError(f"工作区索引无法读取：{exc}") from exc
            if not isinstance(data, dict) or not isinstance(data.get("invoices"), list):
                raise UserError("工作区索引格式不兼容。")
            return workspace, path.parent, path, data
    raise UserError("未找到 invoices.json；请传入工作区目录或 .invoice-workbench 数据库目录。")


def _workspace_library_root(data, root):
    value = data.get("library_directory")
    if not value:
        return None
    library = Path(value).expanduser()
    if library.is_absolute():
        return library.resolve() if library.is_dir() else None
    for base in (root, root.parent):
        candidate = (base / library).resolve()
        if candidate.is_dir():
            return candidate
    return None


def _workspace_file(file, root, library_root):
    relative = Path(str(file.get("path", "")))
    if not relative.parts:
        raise UserError("原件路径为空。")
    if file.get("storage") == "library":
        if library_root is None:
            raise UserError("工作区未配置文件资料库，无法读取 library 原件。")
        target = (library_root / relative).resolve()
        if not target.is_relative_to(library_root):
            raise UserError("原件路径超出发票资料库。")
    else:
        target = (root / relative).resolve()
        if not target.is_relative_to(root):
            raise UserError("原件路径超出工作区。")
    return target


def _safe_export_name(name):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name or "invoice")).strip(". ")
    return value[:110] or "invoice"


def export_from_workspace(workspace, output_dataset) -> dict:
    """只读工作区索引与原件，导出已核验的单文件发票与标准 manifest。"""
    workspace, root, index_path, data = _workspace_index(workspace)
    output_dataset = Path(output_dataset).expanduser().resolve()
    if output_dataset == workspace or output_dataset.is_relative_to(workspace) or output_dataset.is_relative_to(root):
        raise UserError("导出目录不能位于原工作区内，以避免改动工作区。")
    index_before = _sha256_path(index_path)
    library_root = _workspace_library_root(data, root)
    files_dir = output_dataset / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    watched = {}
    items = []
    skipped = []
    invoices = sorted(data.get("invoices") or [],
                      key=lambda item: (str(item.get("date", "")), str(item.get("number", "")), str(item.get("id", ""))))
    for index, invoice in enumerate(invoices, 1):
        verification = invoice.get("verification") or {}
        if verification.get("passed") is not True:
            skipped.append({"invoice": invoice.get("id", ""), "reason": "自动核验未通过"})
            continue
        originals = invoice.get("files") or []
        if len(originals) != 1:
            skipped.append({"invoice": invoice.get("id", ""), "reason": f"原件数量为 {len(originals)}，不是单文件"})
            continue
        file = originals[0]
        try:
            source_path = _workspace_file(file, root, library_root)
        except UserError as exc:
            skipped.append({"invoice": invoice.get("id", ""), "reason": str(exc)})
            continue
        if not source_path.is_file():
            skipped.append({"invoice": invoice.get("id", ""), "reason": "原件不存在"})
            continue
        payload = source_path.read_bytes()
        digest = _sha256_bytes(payload)
        recorded = str(file.get("hash") or "").lower()
        if recorded and recorded != digest:
            skipped.append({"invoice": invoice.get("id", ""), "reason": "原件哈希与索引不一致"})
            continue
        watched[source_path] = digest
        suffix = Path(file.get("name") or source_path.name).suffix.lower()
        stem = _safe_export_name(Path(file.get("name") or source_path.name).stem)
        target_name = f"{len(items) + 1:04d}_{stem}{suffix}"
        (files_dir / target_name).write_bytes(payload)
        expected = _normalize_expected({field: invoice.get(field, 0 if field == "amount_cents" else "")
                                        for field in FIELDS})
        mode = str(verification.get("mode") or "auto")
        tag = "mode_manual" if mode == "manual" else "mode_auto"
        items.append({"file": f"files/{target_name}", "sha256": digest, "verified": True, "tags": [tag],
                      "expected": expected})
    if not items:
        raise UserError("工作区中没有可导出的已核验单文件发票。")
    _write_manifest(output_dataset / "manifest.json", {"version": MANIFEST_VERSION, "items": items})
    if _sha256_path(index_path) != index_before:
        raise UserError("导出期间工作区索引发生变化，请重试。")
    changed = [path for path, digest in watched.items() if _sha256_path(path) != digest]
    if changed:
        raise UserError("导出期间工作区原件发生变化，请重试： " + "、".join(str(path) for path in changed[:5]))
    return {"exported": len(items), "skipped": skipped, "manifest": str(output_dataset / "manifest.json"),
            "files": str(files_dir)}


# ---------------------------------------------------------------------------
# 非侵入式观测
# ---------------------------------------------------------------------------

@dataclass
class OcrBox:
    text: str
    score: float
    left: float = 0.0
    top: float = 0.0
    height: float = 0.0
    right: float = 0.0
    bottom: float = 0.0


@dataclass
class Trace:
    engine_build_ms: float = 0.0
    engine_build_calls: int = 0
    engine_cold_start_ms: float = 0.0
    engine_calls: int = 0
    engine_ms: float = 0.0
    inference_ms: list = dc_field(default_factory=list)
    line_recon_ms: float = 0.0
    from_text_ms: float = 0.0
    from_recognition_overhead_ms: float = 0.0
    from_xml_ms: float = 0.0
    recognition_calls: int = 0
    raw_text: str = ""
    reliable_text: str = ""
    boxes: list = dc_field(default_factory=list)
    page_images: list = dc_field(default_factory=list)
    ocr_sizes: list = dc_field(default_factory=list)
    pdf_ocr_fallback: bool = False
    pdf_ocr_pages: int = 0
    ofd_render: bool = False


class Observer:
    def __init__(self):
        self.trace = None


class _RecordingEngine:
    def __init__(self, engine, observer):
        self.engine = engine
        self.observer = observer

    def __call__(self, *args, **kwargs):
        trace = self.observer.trace
        started = perf_counter()
        output = None
        try:
            output = self.engine(*args, **kwargs)
            return output
        finally:
            elapsed = (perf_counter() - started) * 1000
            if trace is not None:
                trace.engine_calls += 1
                trace.engine_ms += elapsed
                trace.inference_ms.append(elapsed)
                if output is not None:
                    self._record(output, args, trace)

    @staticmethod
    def _record(output, args, trace):
        boxes = getattr(output, "boxes", None)
        texts = getattr(output, "txts", None)
        scores = getattr(output, "scores", None)
        if boxes is not None and texts:
            for index, (vertices, text) in enumerate(zip(boxes, texts)):
                try:
                    score = float(scores[index]) if scores is not None else 0.0
                except (IndexError, TypeError, ValueError):
                    score = 0.0
                try:
                    bounds = vertices.min(axis=0)
                    left = float(bounds[0])
                    top = float(bounds[1])
                    right = float(vertices[:, 0].max())
                    bottom = float(vertices[:, 1].max())
                    height = max(1.0, bottom - top)
                except Exception:
                    left = top = right = 0.0
                    bottom = height = 1.0
                trace.boxes.append(OcrBox(text=str(text), score=score, left=left, top=top,
                                          right=right, bottom=bottom, height=height))
        if args:
            shape = getattr(args[0], "shape", None)
            if shape is not None and len(shape) >= 2:
                trace.ocr_sizes.append((int(shape[1]), int(shape[0])))


@contextmanager
def observed(observer):
    """用包装层采集分段耗时；退出时完整恢复生产模块的属性。"""
    rec, ext = recognition_module, extract_module
    real_engine = rec._engine
    real_image = rec.recognize_image
    real_rows = rec._text_rows
    real_render = rec._render_row
    real_from_text = ext.from_text
    real_from_recognition = ext.from_recognition
    real_from_xml = ext.from_xml
    real_pdf_pages = ext.recognize_pdf_pages
    real_ofd = ext.recognize_ofd

    def engine_factory():
        trace = observer.trace
        started = perf_counter()
        engine = real_engine()
        elapsed = (perf_counter() - started) * 1000
        if trace is not None:
            trace.engine_build_ms += elapsed
            trace.engine_build_calls += 1
            if trace.engine_build_calls == 1:
                trace.engine_cold_start_ms = elapsed
        return _RecordingEngine(engine, observer)

    def timed_image(image):
        trace = observer.trace
        if trace is not None:
            try:
                trace.page_images.append((int(image.width), int(image.height)))
            except Exception:
                pass
        return real_image(image)

    def timed_rows(cells):
        trace = observer.trace
        started = perf_counter()
        try:
            return real_rows(cells)
        finally:
            if trace is not None:
                trace.line_recon_ms += (perf_counter() - started) * 1000

    def timed_render(height, row, minimum):
        trace = observer.trace
        started = perf_counter()
        try:
            return real_render(height, row, minimum)
        finally:
            if trace is not None:
                trace.line_recon_ms += (perf_counter() - started) * 1000

    def timed_from_text(text):
        trace = observer.trace
        started = perf_counter()
        try:
            return real_from_text(text)
        finally:
            if trace is not None:
                trace.from_text_ms += (perf_counter() - started) * 1000

    def timed_from_xml(data):
        trace = observer.trace
        started = perf_counter()
        try:
            return real_from_xml(data)
        finally:
            if trace is not None:
                trace.from_xml_ms += (perf_counter() - started) * 1000

    def timed_from_recognition(pages, method, warnings=()):
        pages = list(pages)
        trace = observer.trace
        before = trace.from_text_ms if trace is not None else 0.0
        started = perf_counter()
        try:
            return real_from_recognition(pages, method, warnings)
        finally:
            elapsed = (perf_counter() - started) * 1000
            if trace is not None:
                nested = trace.from_text_ms - before
                trace.from_recognition_overhead_ms += max(0.0, elapsed - nested)
                trace.recognition_calls += 1
                trace.raw_text = "\n".join(str(page[0]) for page in pages)
                trace.reliable_text = "\n".join(str(page[1]) if len(page) > 1 else "" for page in pages)

    def timed_pdf_pages(data, indices):
        indices = list(indices)
        trace = observer.trace
        if trace is not None:
            trace.pdf_ocr_fallback = True
            trace.pdf_ocr_pages += len(indices)
        yield from real_pdf_pages(data, indices)

    def timed_ofd(data):
        trace = observer.trace
        if trace is not None:
            trace.ofd_render = True
        return real_ofd(data)

    rec._engine = engine_factory
    rec.recognize_image = timed_image
    rec._text_rows = timed_rows
    rec._render_row = timed_render
    ext.from_text = timed_from_text
    ext.from_recognition = timed_from_recognition
    ext.from_xml = timed_from_xml
    ext.recognize_pdf_pages = timed_pdf_pages
    ext.recognize_ofd = timed_ofd
    try:
        yield
    finally:
        rec._engine = real_engine
        rec.recognize_image = real_image
        rec._text_rows = real_rows
        rec._render_row = real_render
        ext.from_text = real_from_text
        ext.from_recognition = real_from_recognition
        ext.from_xml = real_from_xml
        ext.recognize_pdf_pages = real_pdf_pages
        ext.recognize_ofd = real_ofd


# ---------------------------------------------------------------------------
# 字段匹配与根因归因
# ---------------------------------------------------------------------------

def _has_value(field, value):
    if field == "amount_cents":
        try:
            return int(value or 0) > 0
        except (TypeError, ValueError):
            return False
    return bool(str(value or "").strip())


def _matches(field, actual, expected):
    if field == "amount_cents":
        try:
            return int(expected or 0) > 0 and int(actual or 0) == int(expected or 0)
        except (TypeError, ValueError):
            return False
    return comparable(field, str(actual or "")) == comparable(field, str(expected or ""))


def _strict_match(field, actual, expected):
    if field == "amount_cents":
        try:
            return int(actual or 0) == int(expected or 0)
        except (TypeError, ValueError):
            return False
    return str(actual or "") == str(expected or "")


def _levenshtein(left, right):
    if left == right:
        return 0
    if len(left) < len(right):
        left, right = right, left
    previous = list(range(len(right) + 1))
    for row, char_left in enumerate(left, 1):
        current = [row]
        for column, char_right in enumerate(right, 1):
            current.append(min(previous[column] + 1, current[-1] + 1,
                               previous[column - 1] + (char_left != char_right)))
        previous = current
    return previous[-1]


def _cer(field, actual, expected):
    if field == "amount_cents":
        return None
    expected_text = comparable(field, str(expected or ""))
    actual_text = comparable(field, str(actual or ""))
    return _levenshtein(actual_text, expected_text) / max(1, len(expected_text))


def _normalized(field, value):
    if field in {"buyer_name", "seller_name"}:
        return comparable(field, str(value))
    if field == "amount_cents":
        try:
            cents = int(value or 0)
        except (TypeError, ValueError):
            return str(value or "")
        return f"{cents // 100}.{cents % 100:02d}"
    if field == "date":
        return re.sub(r"\D", "", str(value or ""))
    return re.sub(r"\s+", "", str(value or "")).upper()


def _box_normalized(field, text):
    if field == "amount_cents":
        return re.sub(r"[^\d.]", "", str(text or "")).strip(".")
    if field == "date":
        return re.sub(r"\D", "", str(text or ""))
    if field in {"buyer_name", "seller_name"}:
        return comparable(field, str(text or ""))
    return re.sub(r"\s+", "", str(text or "")).upper()


def _digits(value):
    return re.sub(r"\D", "", str(value or ""))


def _date_parts(value):
    digits = re.findall(r"\d+", str(value or ""))
    if len(digits) >= 3:
        return int(digits[0]), int(digits[1]), int(digits[2])
    if len(digits) == 1 and len(digits[0]) == 8:
        return int(digits[0][:4]), int(digits[0][4:6]), int(digits[0][6:])
    return None


def value_in_text(field, expected, text) -> bool:
    if not text:
        return False
    if field == "date":
        parts = _date_parts(expected)
        compact = re.sub(r"\s+", "", str(text))
        if parts:
            year, month, day = parts
            if re.search(rf"{year}[年/.\-]0?{month}[月/.\-]0?{day}", compact):
                return True
            return f"{year}{month:02d}{day:02d}" in compact
        return _normalized(field, expected) in _normalized(field, text)
    if field == "amount_cents":
        base = _normalized(field, expected)
        compact = re.sub(r"\s+", "", str(text)).replace(",", "")
        return bool(re.search(rf"(?<![\d.]){re.escape(base)}(?![\d.])", compact))
    return _normalized(field, expected) in _normalized(field, text)


def _row_groups(boxes):
    rows = []
    for box in sorted(boxes, key=lambda item: (item.top, item.left)):
        if rows and abs(box.top - rows[-1][0]) <= max(3.0, 0.5 * max(box.height, rows[-1][1])):
            rows[-1][2].append(box)
            rows[-1][1] = max(rows[-1][1], box.height)
        else:
            rows.append([box.top, box.height, [box]])
    return rows


def value_in_boxes(field, expected, boxes) -> bool:
    if not boxes:
        return False
    ordered = sorted(boxes, key=lambda item: (item.top, item.left))
    pieces = [box.text for box in ordered]
    candidates = ["".join(pieces)]
    candidates += ["".join(box.text for box in sorted(row[2], key=lambda item: item.left))
                   for row in _row_groups(ordered)]
    candidates += [pieces[index] + pieces[index + 1] for index in range(len(pieces) - 1)]
    return any(value_in_text(field, expected, candidate) for candidate in candidates)


def _lcs_len(left, right):
    if not left or not right:
        return 0
    previous = [0] * (len(right) + 1)
    for char_left in left:
        current = [0]
        for column, char_right in enumerate(right, 1):
            current.append(previous[column - 1] + 1 if char_left == char_right
                           else max(previous[column], current[-1]))
        previous = current
    return previous[-1]


def _box_similarity(field, expected, text):
    expected_norm = _box_normalized(field, expected)
    candidate = _box_normalized(field, text)
    if not expected_norm or not candidate:
        return 0.0
    ratio = SequenceMatcher(None, expected_norm, candidate).ratio()
    contained = 0.0
    if expected_norm in candidate or (len(candidate) >= max(2, int(len(expected_norm) * 0.5))
                                      and candidate in expected_norm):
        contained = 1.0
    expected_digits = _digits(expected)
    candidate_digits = _digits(text)
    overlap = 0.0
    if expected_digits and candidate_digits:
        overlap = _lcs_len(expected_digits, candidate_digits) / len(expected_digits)
    return max(ratio, contained, overlap)


def _best_similar(field, expected, boxes):
    threshold = 0.8 if len(_box_normalized(field, expected)) <= 3 else 0.5
    best = None
    for box in boxes:
        score = _box_similarity(field, expected, box.text)
        if score >= threshold and (best is None or score > best[1]):
            best = (box, score)
    return best


@dataclass
class Evidence:
    suffix: str = ""
    error: str = ""
    raw_fields: dict | None = None
    reliable_fields: dict | None = None
    raw_text: str = ""
    reliable_text: str = ""
    boxes: list = dc_field(default_factory=list)
    ocr_ran: bool = False
    warnings: list = dc_field(default_factory=list)


def _decode_warning(warnings):
    for warning in warnings:
        if any(hint in str(warning) for hint in DECODE_HINTS):
            return str(warning)
    return ""


def classify_failure(field, expected, actual, evidence: Evidence):
    """把一个失败字段归入唯一主因，返回 (cause, detail)。"""
    if evidence.error:
        return "DECODE_OR_RENDER_ERROR", f"提取阶段报错：{evidence.error}"
    warning = _decode_warning(evidence.warnings)
    if warning and not evidence.boxes:
        return "DECODE_OR_RENDER_ERROR", f"解码/渲染警告：{warning}"
    if evidence.raw_fields is not None and _matches(field, evidence.raw_fields.get(field), expected):
        return "CONFIDENCE_FILTER_DROP", "from_text(raw) 命中真值，from_text(reliable) 丢失或出错"
    if value_in_text(field, expected, evidence.reliable_text):
        return "REGEX_EXTRACT_ERROR", "reliable 文本已包含真值，但字段未提取或提取错误"
    if evidence.boxes and value_in_boxes(field, expected, evidence.boxes):
        return "LAYOUT_LINE_RECON_ERROR", "原始 OCR 框可还原真值，reliable 拼行后拆散或错列"
    if evidence.ocr_ran:
        similar = _best_similar(field, expected, evidence.boxes)
        if similar:
            box, score = similar
            return "OCR_REC_ERROR", f"最相似框「{box.text}」得分 {box.score:.2f}，相似度 {score:.2f}"
        return "OCR_DET_MISS", "原始 OCR 框未检出与真值相近的内容"
    if evidence.suffix in {".xml", ".ofd", ".pdf"}:
        return "OCR_DET_MISS", "文本层/结构层未出现该值（可能真值有误或字段缺失）"
    return "OCR_DET_MISS", "无 OCR 检测框，文本层/结构层也未提供该字段"


def verify_block_failure(expected, extracted, verification, evidence=None):
    """所有已标注字段都正确但自动核验仍失败时，生成文档级归因。"""
    fields = [field for field in FIELDS if _has_value(field, expected.get(field))]
    if not fields or verification.get("passed") is not False:
        return None
    if not all(_matches(field, extracted.get(field), expected.get(field)) for field in fields):
        return None
    issues = [str(issue) for issue in (verification.get("issues") or []) if str(issue).strip()]
    detail = "；".join(issues[:5]) or "自动核验未通过"
    return {"field": "__verification__", "cause": "VERIFY_RULE_BLOCK",
            "expected": "自动核验通过", "actual": "未通过", "detail": detail}


# ---------------------------------------------------------------------------
# 单样本运行
# ---------------------------------------------------------------------------

def _field_value(result, field):
    if field == "amount_cents":
        try:
            return int(result.get(field) or 0)
        except (TypeError, ValueError):
            return 0
    return str(result.get(field) or "")


def _safe_from_text(text):
    try:
        return extract_module.from_text(text)
    except Exception:
        return {}


def _page_count(data: bytes, suffix: str) -> int:
    if suffix == ".pdf":
        try:
            return len(PdfReader(BytesIO(data)).pages)
        except Exception:
            return 0
    if suffix == ".ofd":
        try:
            with ZipFile(BytesIO(data)) as archive:
                pages = {match.group(1) for name in archive.namelist()
                         if (match := re.search(r"(?i)(?:^|/)pages/page_(\d+)/", name))}
            return len(pages) or 1
        except (BadZipFile, OSError):
            return 1
    return 1 if suffix in IMAGE_SUFFIXES else 0


def _confidence(scores):
    if not scores:
        return {"min": None, "p10": None, "median": None, "mean": None}
    return {"min": _round(min(scores)), "p10": _round(_percentile(scores, 0.10)),
            "median": _round(_percentile(scores, 0.50)), "mean": _round(_mean(scores))}


def _diagnostics(trace, raw_text, reliable_text, *, limit=30000):
    """失败/核验异常样本的现场：双轨文本与按阅读顺序排列的 OCR 框。"""
    boxes = sorted(trace.boxes, key=lambda box: (box.top, box.left))
    return {
        "raw_text": str(raw_text or "")[:limit],
        "reliable_text": str(reliable_text or "")[:limit],
        "raw_text_truncated": len(str(raw_text or "")) > limit,
        "reliable_text_truncated": len(str(reliable_text or "")) > limit,
        "ocr_boxes": [{"text": box.text, "score": _round(box.score),
                       "bbox": [_round(box.left, 2), _round(box.top, 2),
                                _round(box.right, 2), _round(box.bottom, 2)]} for box in boxes],
    }


def _run_sample(path: Path, data: bytes, digest: str, item: dict, observer: Observer, *, io_read_ms=0.0) -> dict:
    suffix = path.suffix.lower()
    expected = item["expected"]
    accuracy_evaluated = bool(item["verified"] and any(_has_value(field, expected.get(field)) for field in FIELDS))
    trace = Trace()
    error = ""
    result = {}
    extract_ms = 0.0
    observer.trace = trace
    try:
        started = perf_counter()
        try:
            result = extract_module.extract(data, suffix)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            result = {"warnings": [str(exc)], "method": "提取失败", "raw_text": ""}
        extract_ms = (perf_counter() - started) * 1000
    finally:
        observer.trace = None

    warnings = [str(warning) for warning in (result.get("warnings") or [])]
    if trace.recognition_calls:
        raw_text, reliable_text = trace.raw_text, trace.reliable_text
        raw_fields = _safe_from_text(raw_text)
        reliable_fields = _safe_from_text(reliable_text)
        text_source = "ocr"
    elif suffix == ".pdf" and result.get("raw_text"):
        # 纯文字层没有 raw/reliable 双轨，字段对比只保留最终 extract() 结果。
        raw_text = reliable_text = str(result.get("raw_text", ""))
        raw_fields = reliable_fields = None
        text_source = "text_layer"
    else:
        raw_text = reliable_text = str(result.get("raw_text", "") or "")
        raw_fields = reliable_fields = None
        text_source = "structured" if suffix in {".xml", ".ofd"} else "none"

    extracted = {field: _field_value(result, field) for field in FIELDS}
    file_entry = {"id": "benchmark", "name": path.name, "path": str(path), "hash": digest,
                  "size": len(data), "recognition": result}
    verification_item = {**extracted, "files": [file_entry],
                         "ocr_unconfirmed": bool(result.get("ocr_unconfirmed")),
                         "multiple_invoice_identifiers": bool(result.get("multiple_invoice_identifiers"))}
    verify_started = perf_counter()
    try:
        verification = verify_record(verification_item, lambda _file: (path, data))
    except Exception as exc:
        verification = {"passed": False, "mode": "none", "issues": [f"核验异常：{exc}"],
                        "auto_issues": [], "can_manual_confirm": False}
    verify_ms = (perf_counter() - verify_started) * 1000

    # 真值记录 vs 原件的自动核验：用 expected 构造一条“记录”，真实反映用户数据库中
    # 已核对字段能否通过 verify_record()，避免漏提 buyer_tax_id 被自校验口径掩盖。
    expected_verification = None
    if accuracy_evaluated:
        record = {**expected, "amount": yuan(int(expected.get("amount_cents") or 0)),
                  "files": [file_entry],
                  "multiple_invoice_identifiers": bool(result.get("multiple_invoice_identifiers"))}
        try:
            outcome = verify_record(record, lambda _file: (path, data))
        except Exception as exc:
            outcome = {"passed": False, "mode": "none", "issues": [f"核验异常：{exc}"],
                       "auto_issues": [], "can_manual_confirm": False}
        expected_verification = {
            "passed": bool(outcome.get("passed")), "mode": outcome.get("mode", "none"),
            "issues": [str(issue) for issue in (outcome.get("issues") or [])],
            "auto_issues": [str(issue) for issue in (outcome.get("auto_issues") or [])],
        }

    match, strict, cer = {}, {}, {}
    raw_match = None if raw_fields is None else {}
    reliable_match = None if reliable_fields is None else {}
    for field in FIELDS:
        if not _has_value(field, expected.get(field)):
            continue
        match[field] = _matches(field, extracted.get(field), expected[field])
        strict[field] = _strict_match(field, extracted.get(field), expected[field])
        cer[field] = _cer(field, extracted.get(field), expected[field])
        if raw_match is not None:
            raw_match[field] = _matches(field, raw_fields.get(field), expected[field])
        if reliable_match is not None:
            reliable_match[field] = _matches(field, reliable_fields.get(field), expected[field])

    failures = []
    if accuracy_evaluated:
        evidence = Evidence(suffix=suffix, error=error, raw_fields=raw_fields, reliable_fields=reliable_fields,
                            raw_text=raw_text, reliable_text=reliable_text, boxes=trace.boxes,
                            ocr_ran=trace.engine_calls > 0, warnings=warnings)
        for field in FIELDS:
            if not _has_value(field, expected.get(field)) or match.get(field):
                continue
            cause, detail = classify_failure(field, expected[field], extracted.get(field), evidence)
            failures.append({"field": field, "cause": cause, "expected": expected[field],
                             "actual": extracted.get(field, ""), "detail": detail})
        block = verify_block_failure(expected, extracted, verification, evidence)
        if block:
            failures.append(block)

    verification_passed = bool(verification.get("passed"))
    diagnostics = None
    if failures or not verification_passed:
        diagnostics = _diagnostics(trace, raw_text, reliable_text)
    scores = [box.score for box in trace.boxes]
    low_boxes = sorted((box for box in trace.boxes if box.score < MIN_SCORE), key=lambda box: box.score)
    ocr_engine_ms = trace.engine_build_ms + trace.engine_ms
    regex_extract_ms = trace.from_text_ms + trace.from_recognition_overhead_ms + trace.from_xml_ms
    decode_render_ms = max(0.0, extract_ms - ocr_engine_ms - trace.line_recon_ms - regex_extract_ms)
    total_ms = extract_ms + verify_ms
    warm = trace.inference_ms[1:]
    ocr = {
        "engine_calls": trace.engine_calls,
        "cold_start_ms": _round(trace.engine_cold_start_ms),
        "first_inference_ms": _round(trace.inference_ms[0]) if trace.inference_ms else None,
        "warm_inference_p50_ms": _round(_percentile(warm, 0.5)) if warm else None,
        "box_count": len(trace.boxes),
        "confidence": _confidence(scores),
        "low_score_count": len(low_boxes),
        "low_score_ratio": _round(len(low_boxes) / len(scores)) if scores else 0.0,
        "low_score_boxes": [{"text": box.text, "score": _round(box.score)} for box in low_boxes[:15]],
    }
    document = {
        "pages": _page_count(data, suffix),
        "orig_size": list(trace.page_images[0]) if trace.page_images else None,
        "orig_sizes": [list(size) for size in trace.page_images],
        "ocr_size": list(trace.ocr_sizes[0]) if trace.ocr_sizes else None,
        "ocr_sizes": [list(size) for size in trace.ocr_sizes],
        "pdf_ocr_fallback": trace.pdf_ocr_fallback,
        "pdf_ocr_pages": trace.pdf_ocr_pages,
        "ofd_render": trace.ofd_render,
        "text_source": text_source,
        "method": str(result.get("method", "")),
        "ocr_unconfirmed": bool(result.get("ocr_unconfirmed")),
        "multiple_invoice_identifiers": bool(result.get("multiple_invoice_identifiers")),
        "raw_chars": len(raw_text),
        "reliable_chars": len(reliable_text),
    }
    timing = {
        "io_read_ms": _round(io_read_ms),
        "extract_ms": _round(extract_ms),
        "decode_render_ms": _round(decode_render_ms),
        "ocr_engine_ms": _round(ocr_engine_ms),
        "ocr_infer_ms": _round(trace.engine_ms),
        "ocr_cold_start_ms": _round(trace.engine_cold_start_ms),
        "line_recon_ms": _round(trace.line_recon_ms),
        "regex_extract_ms": _round(regex_extract_ms),
        "from_text_ms": _round(trace.from_text_ms),
        "from_recognition_overhead_ms": _round(trace.from_recognition_overhead_ms),
        "from_xml_ms": _round(trace.from_xml_ms),
        "verify_ms": _round(verify_ms),
        "total_ms": _round(total_ms),
    }
    return {
        "file": item["file"],
        "sha256": digest,
        "format": suffix,
        "format_group": FORMAT_GROUPS.get(suffix, suffix),
        "verified": bool(item["verified"]),
        "accuracy_evaluated": accuracy_evaluated,
        "tags": list(item["tags"]),
        "status": "error" if error else "ok",
        "error": error,
        "fields": {"expected": expected, "extracted": extracted,
                   "raw": None if raw_fields is None else {field: _field_value(raw_fields, field) for field in FIELDS},
                   "reliable": None if reliable_fields is None else {field: _field_value(reliable_fields, field) for field in FIELDS},
                   "match": match, "strict": strict, "cer": cer,
                   "raw_match": raw_match, "reliable_match": reliable_match},
        "verification": {"passed": bool(verification.get("passed")), "mode": verification.get("mode", "none"),
                         "issues": [str(issue) for issue in (verification.get("issues") or [])],
                         "auto_issues": [str(issue) for issue in (verification.get("auto_issues") or [])],
                         "can_manual_confirm": bool(verification.get("can_manual_confirm", False))},
        "expected_verification": expected_verification,
        "timing_ms": timing,
        "ocr": ocr,
        "document": document,
        "warnings": warnings,
        "failures": failures,
        "diagnostics": diagnostics,
    }


# ---------------------------------------------------------------------------
# 聚合
# ---------------------------------------------------------------------------

def _sample_all_fields_ok(sample):
    expected = sample["fields"]["expected"]
    extracted = sample["fields"]["extracted"]
    fields = [field for field in FIELDS if _has_value(field, expected.get(field))]
    return bool(fields) and all(_matches(field, extracted.get(field), expected.get(field)) for field in fields)


def _sample_required_ok(sample):
    expected = sample["fields"]["expected"]
    extracted = sample["fields"]["extracted"]
    required = [field for field in REQUIRED_FIELDS if _has_value(field, expected.get(field))]
    return all(_matches(field, extracted.get(field), expected.get(field)) for field in required)


def _timing_summary(values):
    values = list(values)
    return {"mean": _round(_mean(values)), "p50": _round(_percentile(values, 0.5)),
            "p90": _round(_percentile(values, 0.9)), "max": _round(max(values) if values else 0.0)}


def _ocr_only_timing(samples):
    """仅统计真正触发 OCR 的样本；冷启动单独列出，热单票扣除冷启动。"""
    ocr_samples = [sample for sample in samples if sample["ocr"]["engine_calls"] > 0]
    cold_start_ms = sum(sample["ocr"].get("cold_start_ms", 0.0) for sample in ocr_samples)
    warm_totals = [max(0.0, sample["timing_ms"].get("total_ms", 0.0)
                       - sample["ocr"].get("cold_start_ms", 0.0)) for sample in ocr_samples]
    warm_inference = []
    first = True
    for sample in ocr_samples:
        inference = sample["timing_ms"].get("ocr_infer_ms", 0.0)
        if first:
            # 全流程第一次推理包含模型/算子预热，不计入热推理。
            inference = max(0.0, inference - (sample["ocr"].get("first_inference_ms") or 0.0))
            first = False
        warm_inference.append(inference)
    return {
        "samples": len(ocr_samples),
        "cold_start_ms": _round(cold_start_ms),
        "warm_total": _timing_summary(warm_totals),
        "warm_inference": _timing_summary(warm_inference),
    }


def _timing_aggregate(samples):
    totals = [sample["timing_ms"]["total_ms"] for sample in samples]
    total_sum = sum(totals)
    stages = {}
    for key, _label in STAGES:
        values = [sample["timing_ms"].get(key, 0.0) for sample in samples]
        share = _round(sum(values) / total_sum * 100) if total_sum > 0 else 0.0
        stages[key] = {**_timing_summary(values), "share": share, "share_method": "weighted_total"}
    return {"total": _timing_summary(totals), "stages": stages, "ocr_only": _ocr_only_timing(samples)}


def _aggregate(samples):
    evaluated = [sample for sample in samples if sample["accuracy_evaluated"]]
    denominator = len(evaluated)
    full_pass = sum(1 for sample in evaluated if _sample_all_fields_ok(sample))
    required_samples = [sample for sample in evaluated
                        if any(_has_value(field, sample["fields"]["expected"].get(field))
                               for field in REQUIRED_FIELDS)]
    required_denominator = len(required_samples)
    required_pass = sum(1 for sample in required_samples if _sample_required_ok(sample))
    verify_pass = sum(1 for sample in evaluated if sample["verification"]["passed"])
    expected_verify_pass = sum(1 for sample in evaluated
                               if (sample.get("expected_verification") or {}).get("passed"))
    fields = {}
    for field in FIELDS:
        stats = {"evaluated": 0, "matched": 0, "missing": 0, "wrong": 0, "cer_sum": 0.0, "cer_count": 0,
                 "raw_hits": 0, "raw_evaluated": 0, "reliable_hits": 0, "reliable_evaluated": 0}
        for sample in evaluated:
            expected = sample["fields"]["expected"]
            if not _has_value(field, expected.get(field)):
                continue
            stats["evaluated"] += 1
            actual = sample["fields"]["extracted"].get(field)
            if _matches(field, actual, expected.get(field)):
                stats["matched"] += 1
            else:
                missing = (not _has_value(field, actual)) if field == "amount_cents" else not str(actual or "").strip()
                stats["missing" if missing else "wrong"] += 1
            if field != "amount_cents":
                stats["cer_sum"] += _cer(field, actual, expected.get(field))
                stats["cer_count"] += 1
            raw = sample["fields"].get("raw")
            if raw is not None:
                stats["raw_evaluated"] += 1
                if _matches(field, raw.get(field), expected.get(field)):
                    stats["raw_hits"] += 1
            reliable = sample["fields"].get("reliable")
            if reliable is not None:
                stats["reliable_evaluated"] += 1
                if _matches(field, reliable.get(field), expected.get(field)):
                    stats["reliable_hits"] += 1
        total = stats["evaluated"]
        fields[field] = {
            **stats,
            "accuracy": _rate(stats["matched"], total),
            "missing_rate": _rate(stats["missing"], total),
            "wrong_rate": _rate(stats["wrong"], total),
            "cer_mean": stats["cer_sum"] / stats["cer_count"] if stats["cer_count"] else None,
            "raw_rate": _rate(stats["raw_hits"], stats["raw_evaluated"]),
            "reliable_rate": _rate(stats["reliable_hits"], stats["reliable_evaluated"]),
        }
    timing = _timing_aggregate(samples)
    groups = defaultdict(list)
    for sample in samples:
        groups[sample["format_group"]].append(sample)
    formats = {}
    for group in [name for name in FORMAT_ORDER if name in groups] + sorted(set(groups) - set(FORMAT_ORDER)):
        rows = groups[group]
        rows_evaluated = [sample for sample in rows if sample["accuracy_evaluated"]]
        rows_required = [sample for sample in rows_evaluated
                         if any(_has_value(field, sample["fields"]["expected"].get(field))
                                for field in REQUIRED_FIELDS)]
        group_full_pass = sum(1 for sample in rows_evaluated if _sample_all_fields_ok(sample))
        group_required_pass = sum(1 for sample in rows_required if _sample_required_ok(sample))
        group_verify_pass = sum(1 for sample in rows_evaluated if sample["verification"]["passed"])
        formats[group] = {
            "run": len(rows),
            "evaluated": len(rows_evaluated),
            "required_evaluated": len(rows_required),
            "full_pass": group_full_pass,
            "required_pass": group_required_pass,
            "verify_pass": group_verify_pass,
            "full_pass_rate": _rate(group_full_pass, len(rows_evaluated)),
            "required_pass_rate": _rate(group_required_pass, len(rows_required)),
            "verify_pass_rate": _rate(group_verify_pass, len(rows_evaluated)),
            "timing_mean": _round(_mean([sample["timing_ms"]["total_ms"] for sample in rows])),
            "timing_p90": _round(_percentile([sample["timing_ms"]["total_ms"] for sample in rows], 0.9)),
        }
    tag_groups = defaultdict(list)
    for sample in samples:
        tags = list(sample.get("tags") or ["(无标签)"])
        for tag in set(tags):
            tag_groups[tag].append(sample)
    tag_stats = {}
    tag_order = sorted(tag_groups, key=lambda tag: (tag == "(无标签)", tag.casefold()))
    for tag in tag_order:
        rows = tag_groups[tag]
        rows_evaluated = [sample for sample in rows if sample["accuracy_evaluated"]]
        rows_required = [sample for sample in rows_evaluated
                         if any(_has_value(field, sample["fields"]["expected"].get(field))
                                for field in REQUIRED_FIELDS)]
        tag_full_pass = sum(1 for sample in rows_evaluated if _sample_all_fields_ok(sample))
        tag_required_pass = sum(1 for sample in rows_required if _sample_required_ok(sample))
        tag_verify_pass = sum(1 for sample in rows_evaluated if sample["verification"]["passed"])
        tag_stats[tag] = {
            "run": len(rows),
            "evaluated": len(rows_evaluated),
            "required_evaluated": len(rows_required),
            "full_pass": tag_full_pass,
            "required_pass": tag_required_pass,
            "verify_pass": tag_verify_pass,
            "full_pass_rate": _rate(tag_full_pass, len(rows_evaluated)),
            "required_pass_rate": _rate(tag_required_pass, len(rows_required)),
            "verify_pass_rate": _rate(tag_verify_pass, len(rows_evaluated)),
            "timing_mean": _round(_mean([sample["timing_ms"]["total_ms"] for sample in rows])),
            "timing_p90": _round(_percentile([sample["timing_ms"]["total_ms"] for sample in rows], 0.9)),
        }
    counter = Counter()
    for sample in evaluated:
        for failure in sample["failures"]:
            counter[failure["cause"]] += 1
    failure_total = sum(counter.values())
    causes = {cause: {"count": counter.get(cause, 0),
                      "share": _rate(counter.get(cause, 0), failure_total)} for cause in CAUSES}
    return {
        "counts": {"run": len(samples), "evaluated": denominator, "verified": sum(1 for sample in samples if sample["verified"]),
                   "unverified": sum(1 for sample in samples if not sample["verified"])},
        "document": {"full_pass": full_pass, "full_pass_rate": _rate(full_pass, denominator),
                     "required_pass": required_pass, "required_pass_rate": _rate(required_pass, required_denominator),
                     "required_denominator": required_denominator,
                     "verify_pass": verify_pass, "verify_pass_rate": _rate(verify_pass, denominator),
                     "auto_verify_pass": verify_pass,
                     "auto_verify_pass_rate": _rate(verify_pass, denominator),
                     "expected_verify_pass": expected_verify_pass,
                     "expected_verify_pass_rate": _rate(expected_verify_pass, denominator),
                     "denominator": denominator},
        "timing": timing,
        "fields": fields,
        "formats": formats,
        "tags": tag_stats,
        "causes": causes,
        "failure_count": failure_total,
    }


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------

def _pct(value):
    return "—" if value is None else f"{value * 100:.1f}%"


def _ms(value):
    try:
        return f"{float(value):.1f}"
    except (TypeError, ValueError):
        return "—"


def _cell(value, limit=90):
    text = str(value).replace("|", "\\|").replace("\n", " ")
    return text[:limit] + ("…" if len(text) > limit else "")


def _display(field, value):
    if field == "amount_cents":
        try:
            return yuan(int(value)) if int(value or 0) else ""
        except (TypeError, ValueError):
            return str(value or "")
    return str(value or "")


def _failure_lines(samples, limit=20):
    failing = [sample for sample in samples if sample["failures"]]
    failing.sort(key=lambda sample: (-len(sample["failures"]), sample["file"].casefold()))
    lines = []
    for sample in failing[:limit]:
        low = [f"{_cell(box['text'], 30)}({box['score']:.2f})"
               for box in sample["ocr"]["low_score_boxes"][:2]]
        warnings = sample["warnings"][:2]
        for failure in sample["failures"][:6]:
            field = TITLES.get(failure["field"], "自动核验")
            parts = [f"- `{_cell(sample['file'], 70)}`（{sample['format_group']}）— **{field}**："
                     f"期望 `{_cell(_display(failure['field'], failure['expected']), 50)}`，"
                     f"实际 `{_cell(_display(failure['field'], failure['actual']), 50)}`；"
                     f"归因 **{failure['cause']}**"]
            if failure.get("detail"):
                parts.append(f"说明：{_cell(failure['detail'], 80)}")
            if low:
                parts.append("低分框：" + "，".join(low))
            if warnings:
                parts.append("警告：" + "；".join(_cell(warning, 50) for warning in warnings))
            lines.append("；".join(parts))
    return lines, len(failing)


def _summary_md(aggregate, samples, *, dataset, manifest, generated_at, skipped, unlisted):
    document = aggregate["document"]
    timing = aggregate["timing"]
    lines = [
        "# 本地发票识别 Benchmark 报告",
        "",
        f"- 数据集：`{dataset}`",
        f"- 清单：`{manifest}`",
        f"- 生成时间：{generated_at}",
        f"- 识别参数：MIN_SCORE={MIN_SCORE:.2f}，EVIDENCE_VERSION={EVIDENCE_VERSION}",
        f"- 运行样本：{aggregate['counts']['run']}；其中计入精度：{aggregate['counts']['evaluated']}；"
        f"未核对（仅性能/冒烟）：{aggregate['counts']['unverified']}",
        "",
        "## 1. 总体概览",
        "",
        "| 指标 | 数值 |",
        "| --- | --- |",
        f"| 样本数（计入精度） | {document['denominator']} |",
        f"| 文档级全字段通过率 | {_pct(document['full_pass_rate'])}（{document['full_pass']}/{document['denominator']}） |",
        f"| 必需字段通过率 | {_pct(document['required_pass_rate'])}（{document['required_pass']}/{document['required_denominator']}） |",
        f"| 自动核验通过率（提取结果 vs 原件） | {_pct(document['verify_pass_rate'])}（{document['verify_pass']}/{document['denominator']}） |",
        f"| 自动核验通过率（真值记录 vs 原件） | {_pct(document['expected_verify_pass_rate'])}（{document['expected_verify_pass']}/{document['denominator']}） |",
        f"| 平均单票耗时 | {_ms(timing['total']['mean'])} ms |",
        f"| P90 单票耗时 | {_ms(timing['total']['p90'])} ms |",
        "",
        "## 2. 按文件格式",
        "",
        "| 格式 | 运行样本 | 核对样本 | 全字段通过率 | 必需字段通过率 | 自动核验通过率 | 平均耗时(ms) | P90(ms) |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for group, row in aggregate["formats"].items():
        lines.append(f"| {group} | {row['run']} | {row['evaluated']} | {_pct(row['full_pass_rate'])} | "
                     f"{_pct(row['required_pass_rate'])} | {_pct(row['verify_pass_rate'])} | "
                     f"{_ms(row['timing_mean'])} | {_ms(row['timing_p90'])} |")
    lines += [
        "",
        "## 3. 按标签（tags）分组",
        "",
        "| 标签 | 运行样本 | 核对样本 | 全字段通过率 | 必需字段通过率 | 自动核验通过率 | 平均耗时(ms) |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for tag, row in aggregate["tags"].items():
        lines.append(f"| {_cell(tag, 40)} | {row['run']} | {row['evaluated']} | {_pct(row['full_pass_rate'])} | "
                     f"{_pct(row['required_pass_rate'])} | {_pct(row['verify_pass_rate'])} | "
                     f"{_ms(row['timing_mean'])} |")
    lines += [
        "",
        "## 4. 按字段",
        "",
        "| 字段 | 计入 | 准确率 | 漏提率 | 误提率 | 平均 CER | Raw 命中 | Reliable 命中 | 最终命中 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for field in FIELDS:
        row = aggregate["fields"][field]
        cer = "—" if row["cer_mean"] is None else f"{row['cer_mean']:.4f}"
        raw = "—" if not row["raw_evaluated"] else f"{row['raw_hits']}/{row['raw_evaluated']}"
        reliable = "—" if not row["reliable_evaluated"] else f"{row['reliable_hits']}/{row['reliable_evaluated']}"
        lines.append(f"| {TITLES[field]} | {row['evaluated']} | {_pct(row['accuracy'])} | {_pct(row['missing_rate'])} | "
                     f"{_pct(row['wrong_rate'])} | {cer} | {raw} | {reliable} | {row['matched']}/{row['evaluated']} |")
    lines += [
        "",
        "> Raw 命中使用 `from_text(raw)`，Reliable 命中使用 `from_text(reliable)`；"
        "分母只统计存在对应文本轨道且真值非空的样本。",
        "",
        "## 5. 失败根因分布",
        "",
        "| 根因 | 数量 | 占比 |",
        "| --- | ---: | ---: |",
    ]
    for cause in CAUSES:
        row = aggregate["causes"][cause]
        lines.append(f"| {cause} | {row['count']} | {_pct(row['share'])} |")
    lines += ["", "归因口径："]
    lines += [f"- `{cause}`：{CAUSE_NOTES[cause]}" for cause in CAUSES]
    lines += [
        "",
        "## 6. 分段耗时剖析",
        "",
        "| 阶段 | P50(ms) | P90(ms) | Max(ms) | 总耗时加权占比 |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for key, label in STAGES:
        row = timing["stages"][key]
        lines.append(f"| {label} | {_ms(row['p50'])} | {_ms(row['p90'])} | {_ms(row['max'])} | {row['share']:.1f}% |")
    lines.append("")
    lines.append("> 占比 = 该阶段耗时合计 / 全部样本总耗时合计，避免极短样本拉偏占比；未触发 OCR 的样本按 0 ms 计入。")
    lines.append("> verify_record() 可能重新解析 XML/OFD，其耗时计入自动核验阶段。")
    ocr_only = timing["ocr_only"]
    lines += [
        "",
        "### 仅触发 OCR 的样本",
        "",
        "| 指标 | 数值 |",
        "| --- | --- |",
        f"| OCR 样本数 | {ocr_only['samples']} |",
        f"| 冷启动合计(ms) | {_ms(ocr_only['cold_start_ms'])} |",
        f"| 热单票 P50(ms) | {_ms(ocr_only['warm_total']['p50'])} |",
        f"| 热单票 P90(ms) | {_ms(ocr_only['warm_total']['p90'])} |",
        f"| 热单票 Mean(ms) | {_ms(ocr_only['warm_total']['mean'])} |",
        f"| 热单票 Max(ms) | {_ms(ocr_only['warm_total']['max'])} |",
        f"| 热 OCR 推理 P50(ms) | {_ms(ocr_only['warm_inference']['p50'])} |",
        f"| 热 OCR 推理 P90(ms) | {_ms(ocr_only['warm_inference']['p90'])} |",
        f"| 热 OCR 推理 Mean(ms) | {_ms(ocr_only['warm_inference']['mean'])} |",
        f"| 热 OCR 推理 Max(ms) | {_ms(ocr_only['warm_inference']['max'])} |",
        "",
        "> 热单票 = 该样本总耗时 - 该样本冷启动耗时；热 OCR 推理 = 首次全流程推理之后的 OCR 推理耗时。",
    ]
    cold = max((sample["ocr"]["cold_start_ms"] for sample in samples), default=0.0)
    if cold > 0:
        lines.append(f"> 首个 OCR 样本包含 RapidOCR 冷启动 {cold:.1f} ms；该时间计入对应样本的 OCR 推理分段。")
    lines += ["", "## 7. 典型失败样本", ""]
    failures, failing_count = _failure_lines(samples)
    if failures:
        lines += failures
        if failing_count > 20:
            lines.append(f"\n> 仅展示失败最多的 20 个样本，共 {failing_count} 个失败样本；完整明细见 details.json。")
    else:
        lines.append("本次没有失败字段。")
    if skipped:
        lines += ["", "## 8. 跳过样本", "", "| 文件 | 原因 |", "| --- | --- |"]
        for entry in skipped[:50]:
            lines.append(f"| `{_cell(entry['file'], 70)}` | {_cell(entry['reason'], 80)} |")
        if len(skipped) > 50:
            lines.append(f"\n> 仅展示前 50 条，共 {len(skipped)} 条。")
    if unlisted:
        lines += ["", "## 9. 未列入清单的文件", ""]
        lines += [f"- `{_cell(name, 90)}`" for name in unlisted[:50]]
        if len(unlisted) > 50:
            lines.append(f"\n> 仅展示前 50 条，共 {len(unlisted)} 条。")
    return "\n".join(lines) + "\n"


def _atomic_write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)


def _redaction_map(sample):
    mapping = {}
    for field in ("buyer_name", "seller_name", "buyer_tax_id"):
        values = [sample["fields"]["expected"].get(field), sample["fields"]["extracted"].get(field)]
        for track in (sample["fields"].get("raw"), sample["fields"].get("reliable")):
            if track:
                values.append(track.get(field))
        for value in values:
            text = str(value or "").strip()
            if not text or text in mapping:
                continue
            if field == "buyer_tax_id":
                mapping[text] = text[:4] + "*" * (len(text) - 8) + text[-4:] if len(text) > 8 else "***"
            else:
                mapping[text] = (text[0] + "*" * (len(text) - 2) + text[-1]) if len(text) > 2 else "***"
    return mapping


def _redact(value, mapping):
    if isinstance(value, str):
        for source in sorted(mapping, key=len, reverse=True):
            value = value.replace(source, mapping[source])
        return value
    if isinstance(value, list):
        return [_redact(item, mapping) for item in value]
    if isinstance(value, dict):
        return {key: _redact(item, mapping) for key, item in value.items()}
    return value


# 通用脱敏：即使某个值没有进入 per-sample 映射（重复文本层、兼容汉字变体、
# 文件名里的票号），也必须在落盘前清除。
SENSITIVE_DIGITS = re.compile(r"(?<!\d)\d{8,}(?!\d)")
SENSITIVE_TOKEN = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]{15,20}(?![A-Za-z0-9])")
SENSITIVE_COMPANY = re.compile(
    r"[\u3400-\u9fff\u2e80-\u2fdf]{2,}(?:有限责任公司|股份有限公司|有限公司|分公司|公司|集团|中心|商行|商店|厂|院|所)"
)


def _mask_digits(match):
    text = match.group(0)
    if len(text) <= 8:
        return text[:2] + "*" * max(0, len(text) - 4) + text[-2:]
    return text[:4] + "*" * (len(text) - 8) + text[-4:]


def _mask_token(match):
    text = match.group(0)
    if text.isdigit():
        return _mask_digits(match)
    # 纯英文标识（如 InvoiceWorkbench）不是凭证号，保留；含足够数字才按税号打码。
    return "<税号>" if sum(char.isdigit() for char in text) >= 8 else text


def _scrub_text(value) -> str:
    text = SENSITIVE_TOKEN.sub(_mask_token, str(value))
    text = SENSITIVE_DIGITS.sub(_mask_digits, text)
    return SENSITIVE_COMPANY.sub("<公司名>", text)


def _scrub_tree(value, key=""):
    if isinstance(value, str):
        return value if key == "sha256" else _scrub_text(value)
    if isinstance(value, list):
        return [_scrub_tree(item, key) for item in value]
    if isinstance(value, dict):
        return {name: _scrub_tree(item, name) for name, item in value.items()}
    return value


def _masked_file_name(name, index) -> str:
    path = Path(str(name))
    match = re.match(r"(\d{4})_", path.name)
    label = match.group(1) if match else f"{index:04d}"
    suffix = path.suffix.lower()
    parent = path.parent.as_posix()
    base = f"{label}_<已脱敏>{suffix}"
    return f"{parent}/{base}" if parent not in {"", "."} else base


def _replace_filenames(value, filename_map):
    if isinstance(value, str):
        for source in sorted(filename_map, key=len, reverse=True):
            value = value.replace(source, filename_map[source])
        return value
    if isinstance(value, list):
        return [_replace_filenames(item, filename_map) for item in value]
    if isinstance(value, dict):
        return {key: _replace_filenames(item, filename_map) for key, item in value.items()}
    return value


def _residual_sensitive(samples):
    """收集仍可识别为明文的敏感项；返回问题类型列表（不返回值本身）。"""
    texts = []

    def collect(value, key=""):
        if isinstance(value, str):
            if key != "sha256":
                texts.append(value)
        elif isinstance(value, list):
            for item in value:
                collect(item, key)
        elif isinstance(value, dict):
            for name, item in value.items():
                collect(item, name)

    collect(samples)
    joined = "\n".join(texts)
    problems = []
    if SENSITIVE_DIGITS.search(joined):
        problems.append("8 位以上连续数字")
    if any(sum(char.isdigit() for char in match.group(0)) >= 8 and not match.group(0).isdigit()
           for match in SENSITIVE_TOKEN.finditer(joined)):
        problems.append("15~20 位税号样式")
    if SENSITIVE_COMPANY.search(joined):
        problems.append("完整公司名")
    return problems


def _assert_redacted(text, label):
    residual = _residual_sensitive(text if isinstance(text, (list, dict)) else [text])
    if residual:
        raise UserError(f"--redact 脱敏不完整（{label}）：仍残留{'、'.join(residual)}，已停止写出报告。")


# ---------------------------------------------------------------------------
# Benchmark 主流程
# ---------------------------------------------------------------------------

def run_benchmark(dataset, manifest_path, output, *, include_unverified=False, redact=False) -> dict:
    _quiet_ocr()
    dataset = _resolve_dataset(dataset)
    manifest_path = Path(manifest_path).expanduser().resolve()
    output = Path(output).expanduser().resolve()
    manifest = load_manifest(manifest_path)
    files = scan_dataset(dataset)
    by_file = {_relative_to(path, dataset): path for path in files}
    skipped = []
    candidates = []
    for item in manifest["items"]:
        path = by_file.get(item["file"])
        if path is None:
            skipped.append({"file": item["file"], "reason": "数据集内不存在该文件"})
            continue
        if not item["verified"] and not include_unverified:
            skipped.append({"file": item["file"], "reason": "未标记 verified（可用 --include-unverified 做冒烟）"})
            continue
        if item["verified"] and not any(_has_value(field, item["expected"].get(field)) for field in FIELDS):
            skipped.append({"file": item["file"], "reason": "verified 但真值为空，无法计算精度"})
            continue
        candidates.append((item, path))
    if not candidates:
        raise UserError("没有可运行的样本。请先核对清单中的 expected 并设置 verified=true，"
                        "或使用 --include-unverified 做性能冒烟。")
    samples = []
    changed = []
    observer = Observer()
    with observed(observer):
        for item, path in candidates:
            try:
                read_started = perf_counter()
                data = path.read_bytes()
                io_read_ms = (perf_counter() - read_started) * 1000
            except OSError as exc:
                skipped.append({"file": item["file"], "reason": f"无法读取原件：{exc}"})
                continue
            digest = _sha256_bytes(data)
            if item["sha256"] and digest != item["sha256"]:
                skipped.append({"file": item["file"], "reason": "原件哈希与清单不一致，请重新核对"})
                continue
            sample = _run_sample(path, data, digest, item, observer, io_read_ms=io_read_ms)
            samples.append(sample)
            try:
                after = _sha256_path(path)
            except OSError:
                after = ""
            if after != digest:
                changed.append(item["file"])
    # 二次核对全部已运行样本，防止后一个样本的处理过程改动了前一个原件。
    for sample in samples:
        path = by_file.get(sample["file"])
        try:
            intact = path is not None and _sha256_path(path) == sample["sha256"]
        except OSError:
            intact = False
        if not intact and sample["file"] not in changed:
            changed.append(sample["file"])
    if changed:
        raise UserError("Benchmark 期间样本原件被修改，已停止且未写入报告： " + "、".join(changed[:5]))
    if not samples:
        raise UserError("所有候选样本都无法读取或与清单哈希不一致，未生成报告。")
    aggregate = _aggregate(samples)
    report_samples = samples
    dataset_label = str(dataset)
    manifest_label = str(manifest_path)
    if redact:
        combined = {}
        report_samples = []
        filename_map = {}
        for index, sample in enumerate(samples, 1):
            masked_name = _masked_file_name(sample["file"], index)
            filename_map[sample["file"]] = masked_name
            filename_map[Path(sample["file"]).name] = Path(masked_name).name
        for sample in samples:
            mapping = _redaction_map(sample)
            combined.update(mapping)
            masked = _replace_filenames(sample, filename_map)
            masked = _redact(masked, mapping)
            report_samples.append(_scrub_tree(masked))
        dataset_label = _scrub_text(_redact(dataset_label, combined))
        manifest_label = _scrub_text(_redact(manifest_label, combined))
        skipped = _scrub_tree(_replace_filenames(_redact(skipped, combined), filename_map))
    listed = {item["file"] for item in manifest["items"]}
    unlisted = sorted((name for name in by_file if name not in listed), key=str.casefold)
    if redact:
        unlisted = [_scrub_tree(_replace_filenames(_redact(name, combined), filename_map))
                    for name in unlisted]
    generated_at = datetime.now().isoformat(timespec="seconds")
    summary_text = _summary_md(aggregate, report_samples, dataset=dataset_label,
                               manifest=manifest_label, generated_at=generated_at,
                               skipped=skipped, unlisted=unlisted)
    details = {
        "version": 1,
        "generated_at": generated_at,
        "dataset": dataset_label,
        "manifest": manifest_label,
        "options": {"include_unverified": bool(include_unverified), "redact": bool(redact)},
        "environment": {"python": sys.version.split()[0], "evidence_version": EVIDENCE_VERSION,
                        "min_score": MIN_SCORE, "fields": list(FIELDS)},
        "counts": {**aggregate["counts"], "skipped": len(skipped), "unlisted": len(unlisted)},
        "skipped": skipped,
        "unlisted_files": unlisted,
        "aggregates": aggregate,
        "samples": report_samples,
    }
    if redact:
        _assert_redacted(summary_text, "summary.md")
        _assert_redacted({"samples": details["samples"], "skipped": details["skipped"],
                          "unlisted": details["unlisted_files"]}, "details.json")
    output.mkdir(parents=True, exist_ok=True)
    summary_path = output / "summary.md"
    details_path = output / "details.json"
    _atomic_write(summary_path, summary_text)
    _atomic_write(details_path, json.dumps(details, ensure_ascii=False, indent=2) + "\n")
    return {"summary": aggregate, "counts": details["counts"], "skipped": skipped,
            "paths": {"summary": str(summary_path), "details": str(details_path)},
            "dataset": dataset_label, "manifest": manifest_label}


def _terminal_summary(result):
    aggregate = result["summary"]
    document = aggregate["document"]
    timing = aggregate["timing"]
    causes = [f"{cause}={row['count']}" for cause, row in aggregate["causes"].items() if row["count"]]
    lines = [
        f"本地识别 Benchmark 完成（运行 {aggregate['counts']['run']}，计入精度 {aggregate['counts']['evaluated']}）",
        f"  全字段通过率 {_pct(document['full_pass_rate'])}  必需字段 {_pct(document['required_pass_rate'])}  "
        f"自动核验 {_pct(document['verify_pass_rate'])}  真值核验 {_pct(document['expected_verify_pass_rate'])}",
        f"  单票耗时 平均 {_ms(timing['total']['mean'])} ms  P90 {_ms(timing['total']['p90'])} ms",
        f"  失败根因 {'、'.join(causes) if causes else '无'}",
        f"  报告 {result['paths']['summary']}",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="本地发票识别 Benchmark 与性能/误差 Profiler（只读）。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="默认只评估 verified=true 的样本；--include-unverified 仅做性能/提取冒烟。",
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--init-manifest", action="store_true", help="扫描数据集并用当前 extract() 预填草稿真值")
    modes.add_argument("--import-paddle-zzsfp", action="store_true", help="导入 PaddleOCR zzsfp 数据集")
    modes.add_argument("--export-from-workspace", action="store_true", help="只读导出工作区中已核验的单文件发票")
    parser.add_argument("--dataset", type=Path, help="发票原件目录（Benchmark/初始化）")
    parser.add_argument("--manifest", type=Path, help="manifest.json 路径（初始化/导入/Benchmark）")
    parser.add_argument("--source", type=Path, help="解压后的 zzsfp 目录（--import-paddle-zzsfp）")
    parser.add_argument("--workspace", type=Path, help="工作区目录或 .invoice-workbench 数据库目录")
    parser.add_argument("--output-dataset", type=Path, help="工作区导出目录（--export-from-workspace）")
    parser.add_argument("--output", type=Path, help="Benchmark 报告输出目录")
    parser.add_argument("--include-unverified", action="store_true", help="同时运行未核对样本（不参与精度）")
    parser.add_argument("--mark-verified-xml", action="store_true", help="初始化时把 .xml 文件自动设为 verified")
    parser.add_argument("--redact", action="store_true",
                        help="在报告中打码公司名、税号、票号与文件名，并审计无明文残留")
    args = parser.parse_args(argv)
    try:
        if args.init_manifest:
            if args.dataset is None or args.manifest is None:
                parser.error("--init-manifest 需要 --dataset 与 --manifest。")
            stats = init_manifest(args.dataset, args.manifest, mark_verified_xml=args.mark_verified_xml)
            print(f"清单已写入：{stats['manifest']}")
            print(f"扫描 {stats['total']} 个文件：新增 {stats['created']}，保留 {stats['preserved']}，"
                  f"预填失败 {stats['failed']}，XML 自动核对 {stats['marked']}")
            return 0
        if args.import_paddle_zzsfp:
            if args.source is None or args.manifest is None:
                parser.error("--import-paddle-zzsfp 需要 --source 与 --manifest。")
            stats = import_paddle_zzsfp(args.source, args.manifest)
            print(f"清单已写入：{stats['manifest']}")
            print(f"zzsfp 导入：新增 {stats['created']}，合并 {stats['merged']}，verified {stats['verified']}，"
                  f"跳过 {stats['skipped']}，总计 {stats['total']}")
            return 0
        if args.export_from_workspace:
            if args.workspace is None or args.output_dataset is None:
                parser.error("--export-from-workspace 需要 --workspace 与 --output-dataset。")
            stats = export_from_workspace(args.workspace, args.output_dataset)
            print(f"导出完成：{stats['exported']} 份发票，清单 {stats['manifest']}")
            for entry in stats["skipped"][:10]:
                print(f"  未导出 {entry['invoice']}：{entry['reason']}", file=sys.stderr)
            if len(stats["skipped"]) > 10:
                print(f"  ……另有 {len(stats['skipped']) - 10} 份未导出", file=sys.stderr)
            return 0
        if args.dataset is None or args.manifest is None:
            parser.error("Benchmark 模式需要 --dataset 与 --manifest。")
        if args.output is None:
            parser.error("Benchmark 模式需要 --output 指定报告目录。")
        result = run_benchmark(args.dataset, args.manifest, args.output,
                               include_unverified=args.include_unverified, redact=args.redact)
        print(_terminal_summary(result))
        return 0
    except (UserError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
