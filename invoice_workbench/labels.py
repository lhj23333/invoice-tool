from pathlib import Path

from .domain import eligible_invoice


INVOICE_STATUS = {"available": "可用", "reserved": "已选入批次", "submitted": "已提交", "reimbursed": "已报销", "returned": "已退回"}
SETTINGS_HINT = "管理工作区、报销公司和邮箱。"
INVOICE_IMPORT_GUIDE = "从本地导入或从邮箱收票。"
FORMAT_LABELS = {".pdf": "PDF", ".ofd": "OFD", ".xml": "XML", ".png": "图片", ".jpg": "图片", ".jpeg": "图片"}


def selectable(item):
    return (not item.get("missing_files")
            and eligible_invoice(item, company_match=item.get("company_match", False), duplicate=item.get("duplicate", False)))


def primary_format_label(item: dict) -> str:
    files = item.get("files") or ()
    if not files:
        if item.get("mail_xml"):
            return "XML"
        return "缺原件"
    missing = set(item.get("missing_files") or ())
    if files[0].get("id") in missing:
        return "缺原件"
    suffix = Path(files[0].get("path") or files[0].get("name", "")).suffix.lower()
    return FORMAT_LABELS.get(suffix, "文件")


def state_label(item: dict) -> str:
    if item.get("archived"):
        return "已移出"
    status = item.get("reimbursement_status", "available")
    if status in {"reserved", "submitted", "reimbursed"}:
        return INVOICE_STATUS[status]
    if item.get("missing_files"):
        return "原件缺失"
    if item.get("duplicate"):
        return "同票冲突"
    if not item.get("verification", {}).get("passed"):
        return "核验异常"
    if not item.get("company_match"):
        return "公司不匹配"
    return INVOICE_STATUS[status]
