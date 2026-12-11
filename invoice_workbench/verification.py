from .domain import UserError, comparable, validate_invoice, yuan
from .extract import (MULTIPLE_INVOICE_IDENTIFIERS_WARNING, REQUIRED_FIELDS, SUSPECT_DUPLICATE_WARNING,
                      extract, file_format, has_invoice_title)
from .recognition import EVIDENCE_VERSION


FIELDS = ("number", "code", "date", "amount_cents", "buyer_name", "buyer_tax_id", "seller_name")
TITLES = {"number": "发票号码", "code": "发票代码", "date": "开票日期", "amount_cents": "价税合计",
          "buyer_name": "购买方抬头", "buyer_tax_id": "购买方税号", "seller_name": "销售方名称"}


def same_field(field, left, right):
    """Compare one stored field value, tolerant of harmless formatting differences."""
    if field == "amount_cents":
        try:
            return int(left) == int(right)
        except (TypeError, ValueError):
            return False
    return comparable(field, str(left)) == comparable(field, str(right))


def manual_confirmation(item):
    """Return the manual confirmation only while it still matches the current record.

    A confirmation is bound to the exact originals (file hashes) and fields the
    user checked.  Replacing an original, adding a new file, or editing a field
    invalidates it, so a stale confirmation can never cover changed evidence.
    """
    manual = item.get("manual_verification")
    if not isinstance(manual, dict):
        return None
    files = item.get("files") or ()
    if not files:
        return None
    hashes = manual.get("file_hashes")
    if not isinstance(hashes, list):
        return None
    if sorted(str(value) for value in hashes) != sorted(str(file.get("hash", "")) for file in files):
        return None
    fields = manual.get("fields")
    if not isinstance(fields, dict):
        return None
    if any(not same_field(field, fields.get(field, ""), item.get(field, "")) for field in FIELDS):
        return None
    return manual


def manual_verified(item):
    """True when the record carries a usable manual confirmation."""
    if manual_confirmation(item) is not None:
        return True
    verification = item.get("verification") or {}
    return verification.get("mode") == "manual" and verification.get("passed") is True


def original_evidence(file, read_original, *, refresh=False, cache=None):
    path, data = read_original(file)
    cached = file.get("recognition", {})
    if not refresh and cached.get("recognition_version") == EVIDENCE_VERSION:
        return cached
    suffix = path.suffix.lower()
    key = file["hash"], suffix
    if cache is not None and key in cache and not refresh:
        parsed = cache[key]
    else:
        parsed = extract(data, suffix)
        if cache is not None:
            cache[key] = parsed
    if parsed.get("recognition_version"):
        file["recognition"] = parsed
    else:
        file.pop("recognition", None)
    return parsed


def verify_record(item, read_original, *, cache=None):
    """Verify one invoice record against its originals.

    Two layers are reported separately:

    * Hard blockers (missing originals, unreadable/tampered files, more than one
      invoice in one original, invalid field formats) can never be skipped by a
      human confirmation.
    * Soft recognition findings (OCR/extraction warnings, record/original field
      differences, missing extracted fields) may be overridden by a manual
      confirmation that is bound to the current file hashes and field values.
    """
    hard, soft, evidence = [], [], {}

    for file in item.get("files") or ():
        try:
            parsed = original_evidence(file, read_original, cache=cache)
        except (UserError, OSError) as exc:
            hard.append(f"{file['name']}：{exc}")
            continue
        warnings = parsed.get("warnings", [])
        if parsed.get("multiple_invoice_identifiers") and MULTIPLE_INVOICE_IDENTIFIERS_WARNING not in warnings:
            warnings = [*warnings, MULTIPLE_INVOICE_IDENTIFIERS_WARNING]
        for warning in warnings:
            message = f"{file['name']}：{warning}"
            (hard if warning == MULTIPLE_INVOICE_IDENTIFIERS_WARNING else soft).append(message)
        if (item.get("mail_ofd_reference") and file_format(file.get("path", file["name"])) == ".pdf"
                and not (parsed.get("mail_invoice_title") or has_invoice_title(parsed))):
            soft.append(f"{file['name']}：原件缺少可确认的发票标题。")
        for field in FIELDS:
            value = parsed.get(field)
            if value:
                normalized = comparable(field, value)
                if field in evidence and evidence[field] != normalized:
                    soft.append(f"原件之间的{TITLES[field]}不一致。")
                evidence[field] = normalized
                if comparable(field, item.get(field, "")) != normalized:
                    soft.append(f"记录的{TITLES[field]}与原件不一致。")

    for analysis in item.get("mail_xml", ()):
        for warning in analysis["warnings"]:
            message = f"{analysis['name']}：{warning}"
            (hard if warning == MULTIPLE_INVOICE_IDENTIFIERS_WARNING else soft).append(message)
        for field, value in analysis["fields"].items():
            if comparable(field, value) != comparable(field, item.get(field, "")):
                soft.append(f"邮件 XML 的{TITLES[field]}与发票记录不一致。")

    files = item.get("files") or ()
    if item.get("mail_xml") and not files:
        hard.append("已分析邮件 XML，请补充可核验的发票原件。")
    elif not files:
        hard.append("缺少可核验的发票原件。")
    if item.get("multiple_invoice_identifiers"):
        hard.append(MULTIPLE_INVOICE_IDENTIFIERS_WARNING)

    for field in REQUIRED_FIELDS:
        if field not in evidence:
            soft.append(f"原件未能提取{TITLES[field]}。")
    if len(item.get("number", "")) == 8 and "code" not in evidence:
        soft.append("原件未能提取发票代码。")

    cleaned = {}
    try:
        cleaned = validate_invoice({**item, "amount": yuan(item.get("amount_cents", 0))})
    except UserError as exc:
        hard.append(str(exc))
    # 手工补填的关键字段也必须能在原件中找到对应内容。
    for field in ("buyer_tax_id", "code"):
        if item.get(field) and field not in evidence:
            soft.append(f"原件无法验证{TITLES[field]}。")
    if item.get("ocr_unconfirmed"):
        soft.append("原件的本地识别尚未确认，请重新识别或补充同票原件。")
    if SUSPECT_DUPLICATE_WARNING in item.get("warnings", ()):
        soft.append(SUSPECT_DUPLICATE_WARNING)

    auto_issues = list(dict.fromkeys([*hard, *soft]))
    if not auto_issues:
        if cleaned:
            item.update(cleaned)
        return {"passed": True, "mode": "auto", "issues": [], "auto_issues": [], "can_manual_confirm": False}
    if not hard and manual_confirmation(item) is not None:
        if cleaned:
            item.update(cleaned)
        return {"passed": True, "mode": "manual", "issues": [], "auto_issues": auto_issues,
                "can_manual_confirm": True}
    return {"passed": False, "mode": "none", "issues": auto_issues, "auto_issues": auto_issues,
            "can_manual_confirm": not hard}
