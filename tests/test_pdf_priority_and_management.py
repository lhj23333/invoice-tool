from email.message import EmailMessage
from io import BytesIO
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from pypdf import PdfReader, PdfWriter

from invoice_workbench.domain import UserError
from invoice_workbench.extract import has_invoice_title, inspect_mail_document
from invoice_workbench.gui import SYSTEM_SETTINGS, Workbench
from invoice_workbench.labels import primary_format_label, selectable, state_label
from invoice_workbench.mail import _link_priority, _mail_links, _screen_file, download_invoice
from invoice_workbench.store import Store
from .helpers import BUYER, TAX, StoreFixture, write_invoice, xml_invoice
from .test_extraction_phase2 import ofd_package, text_object
from . import test_review_fixes


SAMPLES = Path(__file__).resolve().parents[1] / "samples"
SAMPLE_NUMBER = "26000000000000000001"


def sample_matching_ofd(number=SAMPLE_NUMBER, amount="600.00", buyer=BUYER, tax=TAX, seller="合成样本商户"):
    custom = (
        "<ofd:CustomDatas>"
        f'<ofd:CustomData Name="发票号码">{number}</ofd:CustomData>'
        '<ofd:CustomData Name="开票日期">2026年10月01日</ofd:CustomData>'
        f'<ofd:CustomData Name="价税合计">{amount}</ofd:CustomData>'
        f'<ofd:CustomData Name="购买方名称">{buyer}</ofd:CustomData>'
        f'<ofd:CustomData Name="购买方纳税人识别号">{tax}</ofd:CustomData>'
        f'<ofd:CustomData Name="销售方名称">{seller}</ofd:CustomData>'
        "</ofd:CustomDatas>"
    )
    return ofd_package(custom=custom, page=text_object("title", 20, 10, "电子发票（普通发票）"))


def sample_pdf_without(*prefixes):
    writer = PdfWriter()
    page = writer.add_page(PdfReader(SAMPLES / "sample-01.pdf").pages[0])
    contents = page.get_contents()
    encoded = tuple(prefix.encode("utf-16-be") for prefix in prefixes)
    contents.operations = [
        (operands, operator) for operands, operator in contents.operations
        if operator != b"Tj" or not operands[0].original_bytes.startswith(encoded)
    ]
    page.replace_contents(contents)
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


class MailPdfPriorityTests(StoreFixture, unittest.TestCase):
    def test_incomplete_pdf_text_cache_retries_when_ocr_is_allowed(self):
        pdf = sample_pdf_without("电子发票", "发票号码")
        evidence, deferred, ran_ocr = inspect_mail_document(pdf, ".pdf", allow_ocr=False)
        self.assertGreater(len(evidence["raw_text"].strip()), 48)
        self.assertTrue(deferred)
        self.assertFalse(ran_ocr)
        cache, stats = {}, {"deferred": 0, "ocr_files": 0}
        self.assertFalse(_screen_file(pdf, "invoice.pdf", {}, self.input, stats, cache,
                                      allow_ocr=False, hinted=False))
        self.assertEqual(stats, {"deferred": 1, "ocr_files": 0})
        _screen_file(pdf, "invoice.pdf", {}, self.input, stats, cache, allow_ocr=True, hinted=True)
        self.assertEqual(stats, {"deferred": 1, "ocr_files": 1})

    def test_format_download_links_are_discovered_and_pdf_ranked_first(self):
        html = (
            "<p>您的电子发票已开具，请点击下载：</p>"
            '<a href="https://fp.example.com/dl?id=100&t=ofd">OFD下载</a> '
            '<a href="https://fp.example.com/dl?id=100&t=pdf">PDF下载</a> '
            '<a href="https://fp.example.com/orders/100">查看订单</a>'
        )
        message = EmailMessage()
        message.set_content(html, subtype="html")
        links = {}
        _mail_links(message, "电子发票已开具", links)
        self.assertEqual(set(links), {
            "https://fp.example.com/dl?id=100&t=ofd",
            "https://fp.example.com/dl?id=100&t=pdf",
        })
        ordered = sorted(links.items(), key=lambda entry: _link_priority(entry[0], entry[1]))
        self.assertIn("t=pdf", ordered[0][0])
        self.assertIn("t=ofd", ordered[1][0])

    def test_download_invoice_sniffs_pdf_and_ofd_from_octet_stream(self):
        def fake_download(payload, content_type="application/octet-stream", url="https://fp.example.com/download?id=1"):
            class FakeSocket:
                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def close(self):
                    pass

            class FakeResponse:
                status = 200

                def getheader(self, name, default=""):
                    return {"Content-Type": content_type, "Content-Length": str(len(payload))}.get(name, default)

                def read(self, size=-1):
                    return payload

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

            class FakeConnection:
                def __init__(self, host, timeout=None, context=None):
                    self.sock = None

                def request(self, method, path):
                    pass

                def getresponse(self):
                    return FakeResponse()

                def close(self):
                    pass

            class FakeContext:
                def wrap_socket(self, sock, server_hostname=None):
                    return sock

            addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
            with patch("invoice_workbench.mail.getaddrinfo", return_value=addresses), \
                    patch("invoice_workbench.mail.create_connection", return_value=FakeSocket()), \
                    patch("invoice_workbench.mail.create_default_context", return_value=FakeContext()), \
                    patch("invoice_workbench.mail.HTTPSConnection", FakeConnection):
                return download_invoice(url, [])

        pdf_bytes = (SAMPLES / "sample-01.pdf").read_bytes()
        name, data = fake_download(pdf_bytes)
        self.assertEqual(name, "download.pdf")
        self.assertEqual(data, pdf_bytes)

        ofd_bytes = sample_matching_ofd()
        name, data = fake_download(ofd_bytes)
        self.assertEqual(name, "download.ofd")
        self.assertEqual(data, ofd_bytes)

        with self.assertRaisesRegex(UserError, "未返回支持的发票文件"):
            fake_download(b"<html><body>Please login</body></html>")


class PdfUpgradeAndExportTests(StoreFixture, unittest.TestCase):
    def stage_mail_rows(self, attachments, message_id="msg-1"):
        rows = []
        cache = {}
        stats = {"deferred": 0, "ocr_files": 0}
        metadata = {"subject": "电子发票", "message_id": message_id}
        for name, data in attachments:
            row = {"file": name, **metadata}
            if _screen_file(data, name, row, self.input, stats, cache, allow_ocr=True, hinted=True):
                rows.append(row)
        return rows

    def test_mail_pdf_upgrades_existing_ofd_and_removes_unreferenced_ofd(self):
        ofd_bytes = sample_matching_ofd(seller="")
        pdf_bytes = (SAMPLES / "sample-01.pdf").read_bytes()
        first = self.store.import_mail(self.rev(), "收件箱", 1,
                                       self.stage_mail_rows([("invoice.ofd", ofd_bytes)], "m1"))
        self.assertEqual(first["imported"], 1)
        self.assertEqual(len(list((self.store.root / "objects").glob("*.ofd"))), 1)

        second = self.store.import_mail(self.rev(), "收件箱", 1,
                                        self.stage_mail_rows([("invoice.pdf", pdf_bytes)], "m2"))
        self.assertEqual(second["merged"], 1)
        item, = self.store.view()["invoices"]
        self.assertTrue(item["verification"]["passed"])
        self.assertEqual([f["name"] for f in item["files"]], ["invoice.pdf"])
        self.assertEqual(list((self.store.root / "objects").glob("*.ofd")), [])
        self.assertEqual(len(list((self.store.root / "objects").glob("*.pdf"))), 1)

    def test_local_folder_with_ofd_and_pdf_keeps_only_pdf_and_upgrades_existing_ofd(self):
        ofd_bytes = sample_matching_ofd(seller="")
        pdf_bytes = (SAMPLES / "sample-01.pdf").read_bytes()
        # 先导入 OFD，再导入同票 PDF：自动升级为 PDF 并清理旧 OFD
        ofd_dir = self.root / "ofd-only"
        ofd_dir.mkdir()
        (ofd_dir / "a.ofd").write_bytes(ofd_bytes)
        self.store.import_folder(self.rev(), str(ofd_dir))
        self.assertEqual(len(list((self.store.root / "objects").glob("*.ofd"))), 1)

        pdf_dir = self.root / "pdf-only"
        pdf_dir.mkdir()
        (pdf_dir / "z.pdf").write_bytes(pdf_bytes)
        report = self.store.import_folder(self.rev(), str(pdf_dir))
        self.assertEqual(report["merged"], 1)
        item, = self.store.view()["invoices"]
        self.assertEqual([f["name"] for f in item["files"]], ["z.pdf"])
        self.assertEqual(list((self.store.root / "objects").glob("*.ofd")), [])

        # 同目录同时有 a.ofd 与 z.pdf 时，优先导入 PDF，跳过 OFD
        self.store.reset(self.rev())
        self.store.set_company(self.rev(), BUYER, TAX)
        both_dir = self.root / "both"
        both_dir.mkdir()
        (both_dir / "a.ofd").write_bytes(ofd_bytes)
        (both_dir / "z.pdf").write_bytes(pdf_bytes)
        both_report = self.store.import_folder(self.rev(), str(both_dir))
        self.assertEqual((both_report["imported"], both_report["duplicates"]), (1, 1))
        item, = self.store.view()["invoices"]
        self.assertEqual([f["name"] for f in item["files"]], ["z.pdf"])
        self.assertFalse(any(p.suffix == ".ofd" for p in (self.store.root / "objects").iterdir()
                             if p.name != f"{item['files'][0]['hash']}.pdf" and p.suffix == ".ofd"
                             and p.stat().st_size == len(ofd_bytes)))

    def test_occupied_ofd_is_not_replaced_by_later_pdf(self):
        ofd_bytes = sample_matching_ofd()
        pdf_bytes = (SAMPLES / "sample-01.pdf").read_bytes()
        self.store.import_mail(self.rev(), "收件箱", 1,
                               self.stage_mail_rows([("invoice.ofd", ofd_bytes)], "m1"))
        item, = self.store.view()["invoices"]
        self.store.create_batch(self.rev(), [item["id"]], "500", "500", uuid4().hex)

        report = self.store.import_mail(self.rev(), "收件箱", 1,
                                        self.stage_mail_rows([("invoice.pdf", pdf_bytes)], "m2"))
        self.assertEqual(report["duplicates"], 1)
        live = self.store.invoice(item["id"])
        self.assertEqual([f["name"] for f in live["files"]], ["invoice.ofd"])

    def test_same_mail_ofd_reference_does_not_verify_pdf_fields(self):
        pdf = sample_pdf_without("电子发票", "纳税人识别号")
        evidence, _, _ = inspect_mail_document(pdf, ".pdf", allow_ocr=True)
        self.assertFalse(has_invoice_title(evidence))
        self.assertFalse(evidence.get("buyer_tax_id"))
        self.assertEqual(evidence["warnings"], [])
        rows = self.stage_mail_rows([("invoice.ofd", sample_matching_ofd()), ("invoice.pdf", pdf)])
        report = self.store.import_mail(self.rev(), "收件箱", 1, rows)
        self.assertEqual([row["result"] for row in report["items"]], ["note", "imported"])
        item, = self.store.view()["invoices"]
        self.assertEqual([f["name"] for f in item["files"]], ["invoice.pdf"])
        self.assertEqual(item["buyer_tax_id"], TAX)
        self.assertEqual(item["mail_ofd_reference"]["fields"]["buyer_tax_id"], TAX)
        self.assertFalse(item["verification"]["passed"])
        self.assertIn("原件无法验证购买方税号。", item["verification"]["issues"])
        self.assertFalse(selectable(item))

    def test_pdf_without_confirmed_number_leaves_ofd_for_independent_import(self):
        pdf = sample_pdf_without("发票号码")
        rows = self.stage_mail_rows([("invoice.ofd", sample_matching_ofd()), ("invoice.pdf", pdf)])
        report = self.store.import_mail(self.rev(), "收件箱", 1, rows)
        self.assertEqual([row["result"] for row in report["items"]], ["imported", "review"])
        item, = self.store.view()["invoices"]
        self.assertEqual([f["name"] for f in item["files"]], ["invoice.ofd"])
        self.assertTrue(selectable(item))

    def test_pdf_upgrade_preserves_ofd_that_supports_buyer_tax_id(self):
        rows = self.stage_mail_rows([("invoice.ofd", sample_matching_ofd(seller=""))])
        self.store.import_mail(self.rev(), "收件箱", 1, rows)
        item, = self.store.view()["invoices"]
        original = self.store.original(item["files"][0])
        pdf = sample_pdf_without("纳税人识别号")
        source = self.input / "invoice.pdf"
        source.write_bytes(pdf)
        self.store.import_folder(self.rev(), str(self.input))
        item, = self.store.view()["invoices"]
        self.assertEqual([f["name"] for f in item["files"]], ["invoice.pdf", "invoice.ofd"])
        self.assertEqual(item["buyer_tax_id"], TAX)
        self.assertTrue(selectable(item))
        self.assertTrue(original.exists())

    def test_mail_pdf_upgrade_keeps_original_when_pdf_cannot_support_buyer_tax_id(self):
        rows = self.stage_mail_rows([("invoice.ofd", sample_matching_ofd(seller=""))])
        self.store.import_mail(self.rev(), "收件箱", 1, rows)
        pdf = sample_pdf_without("纳税人识别号")
        self.store.import_mail(self.rev(), "收件箱", 1, self.stage_mail_rows([("invoice.pdf", pdf)], "second"))
        item, = self.store.view()["invoices"]
        self.assertEqual([f["name"] for f in item["files"]], ["invoice.pdf", "invoice.ofd"])
        self.assertEqual(item["buyer_tax_id"], TAX)
        self.assertTrue(selectable(item))
        self.assertTrue(self.store.original(item["files"][1]).is_file())

    def test_verified_ofd_repairs_record_with_modified_pdf_file(self):
        pdf = (SAMPLES / "sample-01.pdf").read_bytes()
        self.store.import_mail(self.rev(), "收件箱", 1, self.stage_mail_rows([("invoice.pdf", pdf)]))
        item, = self.store.view()["invoices"]
        original = self.store.original(item["files"][0])
        original.write_bytes(sample_pdf_without("纳税人识别号"))
        self.store.import_mail(self.rev(), "收件箱", 1,
                               self.stage_mail_rows([("invoice.ofd", sample_matching_ofd())], "second"))
        repaired, = self.store.view()["invoices"]
        self.assertEqual(repaired["id"], item["id"])
        self.assertEqual([f["name"] for f in repaired["files"]], ["invoice.ofd"])
        self.assertTrue(selectable(repaired))
        self.assertTrue(original.exists())

    def test_export_defaults_to_preferred_pdf_only(self):
        # 同时关联 XML 与 PDF 时，批次默认只导出首选 PDF，all_originals=True 才导出全部。
        xml_path = self.input / "sample-01.xml"
        pdf_path = self.input / "sample-01.pdf"
        shutil.copyfile(SAMPLES / "sample-01.xml", xml_path)
        shutil.copyfile(SAMPLES / "sample-01.pdf", pdf_path)
        self.store.import_folder(self.rev(), str(self.input))
        item, = self.store.view()["invoices"]
        self.assertEqual([f["name"] for f in item["files"]], ["sample-01.pdf", "sample-01.xml"])
        batch = self.store.create_batch(self.rev(), [item["id"]], "500", "500", uuid4().hex)

        with ZipFile(self.store.export(batch)) as archive:
            self.assertEqual(set(archive.namelist()), {"明细.csv", "sample-01.pdf"})
            csv_text = archive.read("明细.csv").decode("utf-8-sig")
            self.assertTrue(csv_text.splitlines()[1].endswith(",1"))

        with ZipFile(self.store.export(batch, all_originals=True)) as archive:
            self.assertEqual(set(archive.namelist()), {"明细.csv", "sample-01.pdf", "sample-01.xml"})


class LibraryManagementStoreTests(StoreFixture, unittest.TestCase):
    def test_replace_original_replaces_ofd_and_heals_missing_disk_file(self):
        ofd_file = self.input / "invoice.ofd"
        ofd_file.write_bytes(sample_matching_ofd())
        self.store.import_folder(self.rev(), str(self.input))
        item, = self.store.view()["invoices"]
        ofd_object = self.store.original(item["files"][0])
        self.assertTrue(ofd_object.is_file())

        pdf_source = SAMPLES / "sample-01.pdf"
        res = self.store.replace_original(self.rev(), item["id"], item["files"][0]["id"], pdf_source)
        self.assertEqual(res["removed_old_files"], 1)
        self.assertFalse(ofd_object.exists())
        updated, = self.store.view()["invoices"]
        self.assertEqual([f["name"] for f in updated["files"]], ["sample-01.pdf"])
        self.assertTrue(updated["verification"]["passed"])
        self.assertEqual(updated["missing_files"], [])

        # 外部手动删除磁盘文件 -> 立即识别为原件缺失且不可选，再通过 replace_original 一键修复
        pdf_object = self.store.original(updated["files"][0])
        pdf_object.unlink()
        broken, = self.store.view()["invoices"]
        self.assertEqual(broken["missing_files"], [updated["files"][0]["id"]])
        self.assertEqual(state_label(broken), "原件缺失")
        self.assertFalse(selectable(broken))
        self.assertEqual(self.store.recommend("500")["ids"], [])

        healed = self.store.replace_original(self.rev(), broken["id"], broken["files"][0]["id"], pdf_source)
        self.assertEqual(healed["removed_old_files"], 0)
        fixed, = self.store.view()["invoices"]
        self.assertEqual(fixed["missing_files"], [])
        self.assertTrue(fixed["verification"]["passed"])
        self.assertTrue(selectable(fixed))

    def test_replace_original_rejects_different_invoice_number(self):
        ofd_file = self.input / "invoice.ofd"
        ofd_file.write_bytes(sample_matching_ofd(number="26000000000000000099"))
        self.store.import_folder(self.rev(), str(self.input))
        item, = self.store.view()["invoices"]
        with self.assertRaisesRegex(UserError, "不一致"):
            self.store.replace_original(self.rev(), item["id"], item["files"][0]["id"], SAMPLES / "sample-01.pdf")
        self.assertEqual([f["name"] for f in self.store.invoice(item["id"])["files"]], ["invoice.ofd"])

    def test_add_and_remove_original_enforces_at_least_one_file(self):
        xml_file = self.input / "sample-01.xml"
        shutil.copyfile(SAMPLES / "sample-01.xml", xml_file)
        self.store.import_folder(self.rev(), str(self.input))
        item, = self.store.view()["invoices"]
        with self.assertRaisesRegex(UserError, "至少需要保留一份原件"):
            self.store.remove_original(self.rev(), item["id"], item["files"][0]["id"])

        self.store.add_original(self.rev(), item["id"], SAMPLES / "sample-01.pdf")
        both, = self.store.view()["invoices"]
        self.assertEqual([f["name"] for f in both["files"]], ["sample-01.pdf", "sample-01.xml"])
        xml_obj = self.store.original(both["files"][1])
        res = self.store.remove_original(self.rev(), both["id"], both["files"][1]["id"])
        self.assertEqual(res["removed_files"], 1)
        self.assertFalse(xml_obj.exists())
        final, = self.store.view()["invoices"]
        self.assertEqual([f["name"] for f in final["files"]], ["sample-01.pdf"])

    def test_delete_invoices_blocks_occupied_protects_batch_files_and_deletes_unreferenced(self):
        a = write_invoice(self.input, "a.xml", number="26000000000000000001")
        b = write_invoice(self.input, "b.xml", number="26000000000000000002")
        self.store.import_folder(self.rev(), str(self.input))
        items = {i["number"]: i for i in self.store.view()["invoices"]}
        inv_a, inv_b = items["26000000000000000001"], items["26000000000000000002"]
        obj_a = self.store.original(inv_a["files"][0])
        obj_b = self.store.original(inv_b["files"][0])

        batch = self.store.create_batch(self.rev(), [inv_a["id"]], "500", "500", uuid4().hex)
        with self.assertRaisesRegex(UserError, "已选入批次"):
            self.store.delete_invoices(self.rev(), [inv_a["id"]])

        # 退回释放占用后删除：inv_a 被历史批次引用，物理文件必须保留；inv_b 未入批次，物理文件直接永久删除
        self.store.set_invoice_status(self.rev(), inv_a["id"], "returned")
        impact = self.store.deletion_impact([inv_a["id"], inv_b["id"]])
        self.assertEqual(impact["count"], 2)
        self.assertEqual(impact["occupied"], [])
        self.assertEqual(impact["deletable_files"], [obj_b])
        self.assertEqual(impact["batch_retained_files"], [obj_a])

        res = self.store.delete_invoices(self.rev(), [inv_a["id"], inv_b["id"]])
        self.assertEqual((res["deleted"], res["removed_files"], res["retained_for_batches"]), (2, 1, 1))
        self.assertEqual(self.store.view()["invoices"], [])
        self.assertTrue(obj_a.is_file())
        self.assertFalse(obj_b.exists())
        # 历史批次依然可以正常导出！
        self.assertTrue(self.store.export(batch).is_file())

    def test_delete_invoice_in_legacy_library_deletes_disk_file(self):
        lib = self.root / "legacy-lib"
        lib.mkdir()
        self.store.set_library(self.rev(), lib)
        file_path = write_invoice(lib, "legacy.xml")
        self.store.import_folder(self.rev(), str(lib))
        item, = self.store.view()["invoices"]
        res = self.store.delete_invoices(self.rev(), [item["id"]], delete_library_files=True)
        self.assertEqual((res["deleted"], res["removed_files"]), (1, 1))
        self.assertFalse(file_path.exists())

    def test_replacing_legacy_original_preserves_source_without_delete_confirmation(self):
        library = self.root / "legacy-lib"
        source = write_invoice(library)
        original_bytes = source.read_bytes()
        self.store.set_library(self.rev(), library)
        self.store.import_folder(self.rev(), str(library))
        item, = self.store.view()["invoices"]
        result = self.store.replace_original(self.rev(), item["id"], item["files"][0]["id"], SAMPLES / "sample-01.pdf")
        self.assertEqual(result["removed_old_files"], 0)
        self.assertEqual(source.read_bytes(), original_bytes)
        self.assertEqual(self.store.invoice(item["id"])["files"][0]["name"], "sample-01.pdf")

    def test_library_health_detects_missing_and_cleans_orphan_objects(self):
        write_invoice(self.input, "a.xml")
        self.store.import_folder(self.rev(), str(self.input))
        item, = self.store.view()["invoices"]
        managed = self.store.original(item["files"][0])
        orphan = self.store.root / "objects" / "orphan-file.ofd"
        orphan.write_bytes(b"unused")
        managed.unlink()

        health = self.store.library_health()
        self.assertEqual(health["missing_invoice_ids"], [item["id"]])
        self.assertEqual(list(health["orphan_files"]), [orphan.resolve()])
        later = orphan.with_name("later.pdf")
        shutil.copyfile(SAMPLES / "sample-01.pdf", later)
        cleaned = self.store.cleanup_orphan_files(health["revision"], health["orphan_files"])
        self.assertEqual(cleaned["removed_files"], 1)
        self.assertFalse(orphan.exists())
        self.assertTrue(later.exists())

        scan = self.store.library_health()
        self.store.reset(self.rev())
        with self.assertRaises(UserError):
            self.store.cleanup_orphan_files(scan["revision"], scan["orphan_files"])
        self.assertTrue(later.exists())

    @unittest.skipUnless(os.name == "nt", "需要 Windows junction")
    def test_linked_objects_directory_stops_scan_and_confirmed_cleanup(self):
        archive = self.store.root / "objects"
        orphan = archive / "sample-01.pdf"
        shutil.copyfile(SAMPLES / orphan.name, orphan)
        scan = self.store.library_health()
        moved = self.root / "originals"
        archive.rename(moved)
        subprocess.run(["cmd", "/c", "mklink", "/J", str(archive), str(moved)], check=True, capture_output=True)
        with self.assertRaisesRegex(UserError, "归档目录包含链接"):
            self.store.library_health()
        with self.assertRaisesRegex(UserError, "归档目录包含链接"):
            self.store.cleanup_orphan_files(scan["revision"], scan["orphan_files"])
        self.assertEqual((moved / orphan.name).read_bytes(), (SAMPLES / orphan.name).read_bytes())

    def test_replaced_object_cleanup_stops_after_external_index_change(self):
        shutil.copyfile(SAMPLES / "sample-01.pdf", self.input / "sample-01.pdf")
        self.store.import_folder(self.rev(), str(self.input))
        item, = self.store.view()["invoices"]
        file, = item["files"]
        original = self.store.original(file)
        saved_index = self.store.state_path.read_bytes()
        self.store.reset(self.rev())
        self.store.state_path.write_bytes(saved_index)
        with self.assertRaisesRegex(UserError, "索引已被外部修改"):
            self.store._cleanup_replaced_objects([file])
        self.assertTrue(original.is_file())


@unittest.skipUnless(os.name == "nt", "需要 Windows 桌面和原生消息框")
class LibraryManagementGuiTests(unittest.TestCase):
    answer_dialog = test_review_fixes.WorkspaceReconnectTests.answer_dialog

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.app = Workbench(self.root / "workspace", self.root / "settings.json")
        self.app.withdraw()
        source = self.root / "source"
        write_invoice(source, "a.xml", amount="600.00", number="26000000000000000001")
        write_invoice(source, "b.xml", amount="400.00", number="26000000000000000002")
        store = self.app.store
        store.set_company(store.data["revision"], BUYER, TAX)
        store.import_folder(store.data["revision"], str(source))
        self.app.reload()
        self.app.update()

    def tearDown(self):
        self.app.dirty = False
        self.app.close_app()
        self.temp.cleanup()

    def wait_task(self):
        deadline = time.monotonic() + 10
        while self.app.busy and time.monotonic() < deadline:
            self.app.update()
            time.sleep(0.01)
        self.assertFalse(self.app.busy)
        self.app.update()

    def test_archived_filter_separates_archived_from_all_and_delete_works(self):
        ids = self.app.tree.get_children()
        self.assertEqual(len(ids), 2)
        first, second = ids
        self.app.tree.selection_set(first)
        self.app.select_invoice()
        self.answer_dialog(self.app.archive_button.invoke, "候选状态", 6)
        self.wait_task()
        # 「全部」不再混入已移出项，「已移出」页签单独显示。
        self.assertEqual(self.app.tree.get_children(), (second,))
        self.app.filter.set("已移出")
        self.app.fill_invoices()
        self.assertEqual(self.app.tree.get_children(), (first,))

        # 永久删除该已移出记录
        self.app.tree.selection_set(first)
        self.app.select_invoice()
        self.answer_dialog(self.app.delete_button.invoke, "永久删除发票", 6)
        self.wait_task()
        self.assertEqual(len(self.app.store.view()["invoices"]), 1)
        self.assertEqual(self.app.tree.get_children(), ())

    def test_multi_select_shows_batch_bar_and_batch_delete(self):
        ids = self.app.tree.get_children()
        self.app.tree.selection_set(ids)
        self.app.select_invoice()
        self.app.update()
        self.assertTrue(bool(self.app.batch_bar.grid_info()))
        self.assertIn("已选 2 张", self.app.batch_bar_text.get())
        self.answer_dialog(self.app.batch_delete_button.invoke, "永久删除发票", 6)
        self.wait_task()
        self.assertEqual(self.app.store.view()["invoices"], [])
        self.assertFalse(bool(self.app.batch_bar.grid_info()))

    def test_missing_file_banner_and_health_check_ui(self):
        item = self.app.snapshot["invoices"][0]
        self.app.store.original(item["files"][0]).unlink()
        self.app.reload()
        self.app.tree.selection_set(item["id"])
        self.app.select_invoice()
        self.app.update()
        self.assertEqual(self.app.detail_status.cget("text"), "原件缺失")
        self.assertIn("原件文件缺失", self.app.warning_text.get())
        self.assertEqual(self.app.missing_file_bar.winfo_manager(), "pack")

        self.app.open_settings(SYSTEM_SETTINGS)
        self.app.health_check_button.invoke()
        self.wait_task()
        self.assertIn("原件缺失", self.app.health_summary.get())
        self.assertEqual(str(self.app.health_locate_missing_button.cget("state")), "normal")
        self.app.health_locate_missing_button.invoke()
        self.assertEqual(self.app.pages.current_index, 0)
        self.assertEqual(self.app.tree.get_children(), (item["id"],))

    def test_health_check_locates_newly_missing_archived_invoice(self):
        store = self.app.store
        item = self.app.snapshot["invoices"][0]
        store.archive(store.data["revision"], item["id"], True)
        self.app.reload()
        store.original(item["files"][0]).unlink()
        self.app.check_library_health()
        self.wait_task()
        self.app.locate_missing_originals()
        self.assertEqual(self.app.tree.get_children(), (item["id"],))
        self.assertEqual(self.app.detail_status.cget("text"), "已移出")

    def test_missing_original_button_targets_missing_file_and_lists_each_missing_choice(self):
        store = self.app.store
        item = next(item for item in self.app.snapshot["invoices"] if item["number"] == SAMPLE_NUMBER)
        store.add_original(store.data["revision"], item["id"], SAMPLES / "sample-01.pdf")
        ofd = self.root / "invoice.ofd"
        ofd.write_bytes(sample_matching_ofd())
        store.add_original(store.data["revision"], item["id"], ofd)
        pdf, ofd, xml = store.invoice(item["id"])["files"]
        store.original(xml).unlink()
        self.app.deiconify()
        self.app.reload()
        self.app.tree.selection_set(item["id"])
        self.app.select_invoice()
        self.assertEqual(self.app.selected_file()["id"], pdf["id"])
        self.app.fields["note"].set("尚未保存")
        self.answer_dialog(self.app.missing_replace_button.invoke, "尚未保存", 7)
        self.assertEqual(self.app.selected_file()["id"], xml["id"])
        self.app.dirty = False

        store.original(ofd).unlink()
        self.app.reload()
        self.app.missing_replace_button.invoke()
        self.app.update()
        popup = self.app.file_more_menu._popup
        labels = [child.cget("text") for child in popup.winfo_children()[0].winfo_children()]
        self.assertEqual(labels, [f"替换「{file['name']}」…" for file in (ofd, xml)])
        self.app.file_more_menu.close()


if __name__ == "__main__":
    unittest.main()
