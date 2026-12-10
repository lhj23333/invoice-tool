"""人工核验：分层阻断、原件哈希绑定、防重与数电票并排版面。"""

from email.message import EmailMessage
from pathlib import Path
import shutil
import tempfile
import time
import unittest
import uuid
import zipfile
from unittest.mock import patch

from invoice_workbench.domain import UserError
from invoice_workbench.extract import from_text
from invoice_workbench.gui import Workbench
from invoice_workbench.labels import selectable, state_label
from invoice_workbench.store import Store
from .helpers import BUYER, TAX, StoreFixture, write_invoice, xml_invoice

SAMPLE = Path(__file__).resolve().parents[1] / "samples" / "image-preview" / "manual-review.png"
NUMBER = "26000000000000000001"


def manual_fields(**changes):
    fields = {"number": NUMBER, "code": "", "date": "2026-10-01", "amount": "600.00",
              "buyer_name": BUYER, "buyer_tax_id": TAX, "seller_name": "示例商户", "note": ""}
    fields.update(changes)
    return fields


class ManualVerificationTests(StoreFixture, unittest.TestCase):
    def import_image(self):
        shutil.copyfile(SAMPLE, self.input / SAMPLE.name)
        self.store.import_folder(self.rev(), str(self.input))
        return self.store.data["invoices"][0]

    def confirm(self, invoice_id, **changes):
        fields = manual_fields(**changes)
        self.store.review(self.rev(), invoice_id, fields, confirm_manual=True)
        return fields

    def test_incomplete_image_needs_manual_confirmation_then_can_be_reimbursed(self):
        item = self.import_image()
        invoice_id = item["id"]
        self.assertTrue(item["ocr_unconfirmed"])
        self.assertFalse(item["verification"]["passed"])

        fields = manual_fields()
        self.store.review(self.rev(), invoice_id, fields)
        pending = self.store.invoice(invoice_id)
        self.assertFalse(pending["verification"]["passed"])
        self.assertTrue(pending["verification"]["can_manual_confirm"])
        self.assertTrue(pending["verification"]["auto_issues"])
        self.assertNotIn("manual_verification", pending)

        self.store.review(self.rev(), invoice_id, fields, confirm_manual=True)
        manual = self.store.invoice(invoice_id)
        verification = manual["verification"]
        self.assertTrue(verification["passed"])
        self.assertEqual(verification["mode"], "manual")
        self.assertEqual(verification["issues"], [])
        self.assertTrue(verification["auto_issues"])
        self.assertIn("本地识别未能确认全部必需字段", " ".join(verification["auto_issues"]))
        self.assertEqual(manual["manual_verification"]["file_hashes"],
                         sorted(file["hash"] for file in manual["files"]))
        self.assertEqual(manual["manual_verification"]["fields"]["amount_cents"], 60000)

        snapshot = next(i for i in self.store.view()["invoices"] if i["id"] == invoice_id)
        self.assertTrue(selectable(snapshot))
        self.assertEqual(state_label(snapshot), "可用")
        self.assertEqual(self.store.recommend("500")["ids"], [invoice_id])
        batch = self.store.create_batch(self.rev(), [invoice_id], "500", "500", uuid.uuid4().hex)
        with zipfile.ZipFile(self.store.export(batch)) as archive:
            self.assertIn("明细.csv", archive.namelist())
            self.assertIn("manual-review.png", archive.namelist())
            self.assertIn(NUMBER, archive.read("明细.csv").decode("utf-8-sig"))

    def test_manual_confirmation_survives_reopen_and_fails_after_tampering(self):
        item = self.import_image()
        invoice_id = item["id"]
        self.confirm(invoice_id)
        root = self.store.root
        self.store.close()
        self.store = Store(root)
        reopened = self.store.invoice(invoice_id)
        self.assertTrue(reopened["verification"]["passed"])
        self.assertEqual(reopened["verification"]["mode"], "manual")

        original = self.store.original(reopened["files"][0])
        original.write_bytes(original.read_bytes() + b"tampered")
        self.store.close()
        self.store = Store(root)
        broken = self.store.invoice(invoice_id)
        self.assertFalse(broken["verification"]["passed"])
        self.assertFalse(broken["verification"]["can_manual_confirm"])
        self.assertIn("原件校验失败", " ".join(broken["verification"]["issues"]))
        self.assertEqual(self.store.recommend("500")["ids"], [])
        with self.assertRaises(UserError):
            self.store.create_batch(self.rev(), [invoice_id], "500", "500", uuid.uuid4().hex)

    def test_manual_confirmation_restores_duplicate_protection(self):
        item = self.import_image()
        self.confirm(item["id"])
        source = self.root / "conflict"
        source.mkdir()
        (source / "conflict.xml").write_bytes(xml_invoice(number=NUMBER, amount="601.00"))
        report = self.store.import_folder(self.rev(), str(source))
        self.assertEqual((report["imported"], report["merged"], report["duplicates"]), (1, 0, 0))
        conflicting = next(i for i in self.store.data["invoices"] if i["id"] != item["id"])
        self.assertIn("同票号记录字段冲突", " ".join(conflicting["warnings"]))
        self.assertEqual(self.store.duplicate_ids(), {item["id"], conflicting["id"]})
        self.assertEqual(self.store.recommend("500")["ids"], [])
        for invoice_id in (item["id"], conflicting["id"]):
            with self.assertRaises(UserError):
                self.store.create_batch(self.rev(), [invoice_id], "500", "500", uuid.uuid4().hex)
        # 原记录仍保持人工核验通过，但不会再被选入批次。
        self.assertEqual(self.store.invoice(item["id"])["verification"]["mode"], "manual")

    def test_editing_a_confirmed_field_revokes_the_confirmation(self):
        item = self.import_image()
        self.confirm(item["id"])
        fields = manual_fields(amount="601.00")
        self.store.review(self.rev(), item["id"], fields)
        saved = self.store.invoice(item["id"])
        self.assertFalse(saved["verification"]["passed"])
        self.assertNotIn("manual_verification", saved)
        self.assertEqual(self.store.recommend("500")["ids"], [])

    def test_re_recognition_clears_manual_confirmation_before_retrying(self):
        item = self.import_image()
        self.confirm(item["id"])
        self.store.recognize_again(self.rev(), item["id"])
        saved = self.store.invoice(item["id"])
        self.assertNotIn("manual_verification", saved)
        self.assertFalse(saved["verification"]["passed"])
        self.assertTrue(saved["verification"]["can_manual_confirm"])


class HardBlockTests(StoreFixture, unittest.TestCase):
    def test_mail_xml_without_original_cannot_be_confirmed(self):
        message = EmailMessage()
        message.set_content("电子发票")
        message.add_attachment(xml_invoice(number=NUMBER), maintype="application", subtype="xml", filename="invoice.xml")
        (self.input / "mail.eml").write_bytes(message.as_bytes())
        self.store.import_folder(self.rev(), str(self.input))
        item = self.store.data["invoices"][0]
        self.assertEqual(item["files"], [])
        with self.assertRaises(UserError) as raised:
            self.store.review(self.rev(), item["id"], manual_fields(), confirm_manual=True)
        self.assertIn("无法人工确认", str(raised.exception))
        self.assertFalse(self.store.invoice(item["id"])["verification"]["passed"])

    def test_original_with_multiple_invoice_numbers_cannot_be_confirmed(self):
        write_invoice(self.input, extra="<InvoiceNumber>26000000000000000002</InvoiceNumber>")
        self.store.import_folder(self.rev(), str(self.input))
        item = self.store.data["invoices"][0]
        self.assertFalse(item["verification"]["passed"])
        self.assertFalse(item["verification"]["can_manual_confirm"])
        with self.assertRaises(UserError):
            self.store.review(self.rev(), item["id"], manual_fields(), confirm_manual=True)
        self.assertFalse(self.store.invoice(item["id"])["verification"]["passed"])

    def test_invalid_fields_are_rejected_before_manual_confirmation(self):
        shutil.copyfile(SAMPLE, self.input / SAMPLE.name)
        self.store.import_folder(self.rev(), str(self.input))
        invoice_id = self.store.data["invoices"][0]["id"]
        with self.assertRaises(UserError) as raised:
            self.store.review(self.rev(), invoice_id, manual_fields(number="12345"), confirm_manual=True)
        self.assertIn("发票号码", str(raised.exception))
        self.assertFalse(self.store.invoice(invoice_id)["verification"]["passed"])

    def test_missing_original_file_cannot_be_confirmed(self):
        write_invoice(self.input)
        self.store.import_folder(self.rev(), str(self.input))
        item = self.store.data["invoices"][0]
        self.store.original(item["files"][0]).unlink()
        with self.assertRaises(UserError) as raised:
            self.store.review(self.rev(), item["id"], manual_fields(), confirm_manual=True)
        self.assertIn("无法人工确认", str(raised.exception))
        # 保存被拒绝，且删除原件后不能通过批次再次绕过核验。
        with self.assertRaises(UserError):
            self.store.create_batch(self.rev(), [item["id"]], "500", "500", uuid.uuid4().hex)


class SideBySideTextTests(unittest.TestCase):
    def test_misaligned_buyer_and_seller_columns_are_not_mixed(self):
        text = ("发票号码：25442000000012345694   开票日期：2025年11月10日\n"
                "购买方信息               销售方信息\n"
                "名称：海南麒麟云服科技有限公司   名称：深圳市云帆数据服务有限公司\n"
                "统一社会信用代码/纳税人识别号：91460300MAA92DJN95  "
                "统一社会信用代码/纳税人识别号：91440300MA5G12345A\n"
                "价税合计（大写）壹仟零贰拾圆整（小写）￥1,020.00\n")
        parsed = from_text(text)
        self.assertEqual(parsed["buyer_name"], "海南麒麟云服科技有限公司")
        self.assertEqual(parsed["buyer_tax_id"], "91460300MAA92DJN95")
        self.assertEqual(parsed["seller_name"], "深圳市云帆数据服务有限公司")
        self.assertEqual(parsed["amount_cents"], 102000)

    def test_side_by_side_names_without_party_headers_are_extracted(self):
        text = ("发票号码：25442000000012345694   开票日期：2025年11月10日\n"
                "名称：海南麒麟云服科技有限公司   名称：深圳市云帆数据服务有限公司\n"
                "统一社会信用代码/纳税人识别号：91460300MAA92DJN95  "
                "统一社会信用代码/纳税人识别号：91440300MA5G12345A\n"
                "价税合计（大写）壹仟零贰拾圆整（小写）￥1,020.00\n")
        parsed = from_text(text)
        self.assertEqual(parsed["buyer_name"], "海南麒麟云服科技有限公司")
        self.assertEqual(parsed["buyer_tax_id"], "91460300MAA92DJN95")
        self.assertEqual(parsed["seller_name"], "深圳市云帆数据服务有限公司")


class ManualConfirmationGuiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.app = Workbench(self.root / "data", self.root / "settings.json")
        self.app.withdraw()
        self.app.update()
        store = self.app.store
        store.set_company(store.data["revision"], BUYER, TAX)
        source = self.root / "input"
        source.mkdir()
        shutil.copyfile(SAMPLE, source / SAMPLE.name)
        store.import_folder(store.data["revision"], str(source))
        self.app.reload()
        self.item = self.app.snapshot["invoices"][0]
        self.app.load_invoice(self.item)
        for key, value in manual_fields().items():
            if key != "note":
                self.app.fields[key].set(value)
        self.app.update()

    def tearDown(self):
        self.app.dirty = False
        self.app.close_app()
        self.temp.cleanup()

    def wait_task(self):
        deadline = time.monotonic() + 30
        while self.app.busy and time.monotonic() < deadline:
            self.app.update()
            time.sleep(0.01)
        self.assertFalse(self.app.busy, "background task did not complete")

    def test_declining_keeps_invoice_blocked_and_confirming_marks_it_manual(self):
        self.assertTrue(self.app.dirty)
        with patch("invoice_workbench.gui.messagebox.askyesno", return_value=False) as prompt:
            self.app.save_review()
            self.wait_task()
        prompt.assert_called_once()
        self.assertIn("自动核验未能通过", prompt.call_args.args[1])
        saved = self.app.store.invoice(self.item["id"])
        self.assertFalse(saved["verification"]["passed"])
        self.assertNotIn("manual_verification", saved)
        self.assertIn("字段需要核对", self.app.warning_text.get())

        with patch("invoice_workbench.gui.messagebox.askyesno", return_value=True):
            self.app.save_review()
            self.wait_task()
            self.wait_task()
        saved = self.app.store.invoice(self.item["id"])
        self.assertTrue(saved["verification"]["passed"])
        self.assertEqual(saved["verification"]["mode"], "manual")
        self.assertIn("人工核验通过", self.app.warning_text.get())
        self.assertIn("项原件识别提示", self.app.warning_text.get())
        self.assertEqual(self.app.detail_status.cget("text"), "可用")
        self.assertEqual(str(self.app.recognize_button.cget("state")), "normal")

