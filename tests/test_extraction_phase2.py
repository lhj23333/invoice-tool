"""Phase 2 回归：OCR 金额大小写交叉校验、OFD 结构层提取、并排买卖方版面、同票号未确认提示。"""

from io import BytesIO
from pathlib import Path
import unittest
from unittest import mock
from zipfile import ZIP_DEFLATED, ZipFile

from invoice_workbench.domain import UserError
from invoice_workbench.extract import (AMOUNT_UNCONFIRMED_WARNING, MULTIPLE_INVOICE_IDENTIFIERS_WARNING,
                                      OFD_LAYER_CONFLICT_WARNING, _ofd_structured_values, extract,
                                      from_recognition, from_text, inspect_mail_document)
from invoice_workbench.labels import selectable
from invoice_workbench.recognition import (AMOUNT_SCORE_FLOOR, EVIDENCE_VERSION, amount_cross_checked,
                                           chinese_amount, ofd_document)
from invoice_workbench.store import _ImportIndex
from invoice_workbench.verification import verify_record
from tests.helpers import BUYER, TAX, StoreFixture, write_invoice

NUMBER = "25442000000012345682"
INVOICE_TEXT = ("电子发票（增值税专用发票）\n"
                f"发票号码：{NUMBER} 开票日期：2025年11月11日\n"
                "购买方信息\n"
                f"名称：{BUYER}\n"
                f"统一社会信用代码/纳税人识别号：{TAX}\n"
                "销售方信息\n"
                "名称：深圳市云帆数据服务有限公司\n"
                "价税合计（大写）伍佰伍拾伍圆整（小写)¥555.00\n")
RELIABLE_TEXT = INVOICE_TEXT.replace("555.00", "□□□.□□")


def ocr_pages(raw, reliable, low_lines):
    return [(raw, reliable, low_lines)]


class ChineseAmountTests(unittest.TestCase):
    def test_uppercase_amounts_convert_exactly_to_cents(self):
        for text, cents in (("伍佰伍拾伍圆整", 55500),
                            ("叁佰壹拾捌圆整", 31800),
                            ("壹仟零贰拾圆整", 102000),
                            ("壹佰贰拾捌元伍角肆分", 12854),
                            ("壹拾壹万壹仟伍佰玖拾捌圆叁角玖分", 11159839),
                            ("壹万肆仟肆佰陆拾肆圆壹角壹分", 1446411),
                            ("壹亿零壹圆零壹分", 10000000101)):
            with self.subTest(text=text):
                self.assertEqual(chinese_amount(text), cents)

    def test_malformed_uppercase_amount_is_rejected(self):
        for text in ("伍佰伍拾伍", "伍佰伍拾伍圆叁", "abc圆整", "伍佰圆伍角份", ""):
            with self.subTest(text=text):
                self.assertIsNone(chinese_amount(text))
        self.assertEqual(chinese_amount("拾圆整"), 1000)


class AmountCrossCheckTests(unittest.TestCase):
    def test_amount_accepted_when_uppercase_matches_below_score_floor(self):
        parsed = from_recognition(ocr_pages(INVOICE_TEXT, RELIABLE_TEXT, [(0.93, INVOICE_TEXT.splitlines()[-1])]),
                                  "图片本地识别")
        self.assertEqual(parsed["amount_cents"], 55500)
        self.assertEqual(parsed["warnings"], [])
        self.assertFalse(parsed.get("ocr_unconfirmed"))

    def test_amount_blocked_when_uppercase_disagrees(self):
        raw = INVOICE_TEXT.replace("¥555.00", "¥655.00")
        parsed = from_recognition(ocr_pages(raw, RELIABLE_TEXT, [(0.95, raw.splitlines()[-1])]), "图片本地识别")
        self.assertEqual(parsed["amount_cents"], 65500, "候选金额应保留给人工核对")
        self.assertTrue(parsed["ocr_unconfirmed"])
        self.assertIn(AMOUNT_UNCONFIRMED_WARNING, parsed["warnings"])

    def test_amount_blocked_when_uppercase_missing(self):
        raw = INVOICE_TEXT.replace("价税合计（大写）伍佰伍拾伍圆整", "价税合计（小写）")
        parsed = from_recognition(ocr_pages(raw, RELIABLE_TEXT, [(0.95, raw.splitlines()[-1])]), "图片本地识别")
        self.assertTrue(parsed["ocr_unconfirmed"])
        self.assertIn(AMOUNT_UNCONFIRMED_WARNING, parsed["warnings"])

    def test_amount_blocked_when_line_score_too_low(self):
        low = AMOUNT_SCORE_FLOOR - 0.04
        self.assertFalse(amount_cross_checked(INVOICE_TEXT, 55500, [(low, INVOICE_TEXT.splitlines()[-1])]))
        parsed = from_recognition(ocr_pages(INVOICE_TEXT, RELIABLE_TEXT, [(low, INVOICE_TEXT.splitlines()[-1])]),
                                  "图片本地识别")
        self.assertEqual(parsed["amount_cents"], 55500)
        self.assertTrue(parsed["ocr_unconfirmed"])
        self.assertIn(AMOUNT_UNCONFIRMED_WARNING, parsed["warnings"])

    def test_integer_and_one_decimal_low_amounts_respect_score_floor(self):
        for amount in ("¥555", "¥555.0"):
            with self.subTest(amount=amount):
                raw = ("电子发票（增值税专用发票）\n"
                       f"发票号码：{NUMBER} 开票日期：2025年11月11日\n"
                       "购买方信息\n"
                       f"名称：{BUYER}\n"
                       "价税合计（大写）伍佰伍拾伍圆整\n"
                       f"（小写）{amount}")
                reliable = raw.replace(amount, "□□□")
                parsed = from_recognition(ocr_pages(raw, reliable, [(0.10, f"（小写）{amount}")]), "图片本地识别")
                self.assertEqual(parsed["amount_cents"], 55500)
                self.assertTrue(parsed["ocr_unconfirmed"])
                self.assertIn(AMOUNT_UNCONFIRMED_WARNING, parsed["warnings"])
        self.assertTrue(amount_cross_checked("价税合计（大写）伍佰伍拾伍圆整", 55500,
                                             [(0.95, "（小写）¥555")]))
        self.assertFalse(amount_cross_checked("价税合计（大写）壹仟贰佰叁拾肆圆伍角", 123450,
                                              [(0.10, "（小写）¥1,234.5")]))

    def test_amount_cross_check_does_not_bridge_pages(self):
        first = ("电子发票（增值税专用发票）\n"
                 f"发票号码：{NUMBER} 开票日期：2025年11月11日\n"
                 "购买方信息\n"
                 f"名称：{BUYER}\n"
                 "（小写）¥555.00")
        second = "价税合计（大写）伍佰伍拾伍圆整"
        cross = from_recognition([(first, first.replace("¥555.00", "□□□.□□"),
                                   [(0.95, "（小写）¥555.00")]),
                                  (second, second, ())], "PDF 本地识别")
        self.assertEqual(cross["amount_cents"], 55500)
        self.assertTrue(cross["ocr_unconfirmed"])
        self.assertIn(AMOUNT_UNCONFIRMED_WARNING, cross["warnings"])

        same = first.replace("（小写）¥555.00", "价税合计（大写）伍佰伍拾伍圆整（小写）¥555.00")
        same_line = "价税合计（大写）伍佰伍拾伍圆整（小写）¥555.00"
        confirmed = from_recognition([(same, same.replace("555.00", "□□□.□□"), [(0.95, same_line)]),
                                      (second, second, ())], "PDF 本地识别")
        self.assertEqual(confirmed["amount_cents"], 55500)
        self.assertFalse(confirmed.get("ocr_unconfirmed"))
        self.assertNotIn(AMOUNT_UNCONFIRMED_WARNING, confirmed["warnings"])

    def test_other_low_confidence_fields_still_block(self):
        raw = INVOICE_TEXT.replace(BUYER, "海南麒麟云服科技□限公司")
        reliable = INVOICE_TEXT.replace(BUYER, "海南麒麟云服科技□限公司")
        parsed = from_recognition(ocr_pages(raw, reliable, [(0.93, raw.splitlines()[3])]), "图片本地识别")
        self.assertEqual(parsed["amount_cents"], 55500)
        self.assertTrue(parsed["ocr_unconfirmed"])
        self.assertFalse(parsed.get("buyer_name"))


class SideBySideLayoutTests(unittest.TestCase):
    def test_same_line_buyer_and_seller_headers_split_left_column(self):
        text = ("           发票号码：25442000000012345694   开票日期：2025年11月10日\n"
                "购买方信息                        销售方信息\n"
                "名称：海南麒麟云服科技有限公司              名称：深圳市云帆数据服务有限公司\n"
                "统一社会信用代码/纳税人识别号：             统一社会信用代码/纳税人识别号：\n"
                "91460300MAA92DJN95           91440300MA5G12345A\n"
                "      项目名称          规格型号   单位  数量    单价    金额    税率   税额\n"
                "                 价税合计（大写）壹仟零贰拾圆整（小写）￥1,020.00\n")
        parsed = from_text(text)
        self.assertEqual(parsed["buyer_name"], "海南麒麟云服科技有限公司")
        self.assertEqual(parsed["buyer_tax_id"], "91460300MAA92DJN95")
        self.assertEqual(parsed["seller_name"], "深圳市云帆数据服务有限公司")
        self.assertEqual(parsed["amount_cents"], 102000)

    def test_vertical_label_layout_keeps_buyer_tax_id_instead_of_clearing_it(self):
        text = ("发票代码:   042001700112\n"
                "发票号码:   10077287\n"
                "开票日期:   2018年03月23日\n"
                "购   名\u3000\u3000\u3000\u3000称:    武汉市车城物流有限公司                                  密  034-+48123<-5+>276<9*<<0-7/0\n"
                "买   纳税人识别号:    914201007483062457                              63/393>*057<8865-*><84930854\n"
                "    地 址、电 话:   武汉经济技术开发区车城大道7号 84289348                     码  56+8>4576+8313/8/8*02+*/356+\n"
                "方   开户行及账号:    中国农业银行股份有限公司武汉开发区支行 17-071201040004598       区  50+7>-+25*010640190128*40614\n"
                "        项目名称                车牌号          类型    通行日期起\n"
                "     价税合计（大写）            壹佰贰拾捌元伍角肆分                                             （小写）    ￥128.54\n")
        parsed = from_text(text)
        self.assertEqual(parsed["buyer_name"], "武汉市车城物流有限公司")
        self.assertEqual(parsed["buyer_tax_id"], "914201007483062457")

    def test_empty_buyer_column_still_ignores_seller_tax_id(self):
        text = ("购  名称:张三                                        销  名称:销售公司\n"
                "买                                                  售\n"
                "信  统一社会信用代码/纳税人识别号:                   信  统一社会信用代码/纳税人识别号:91330100MA0000000Y\n"
                "项目名称 规格型号")
        parsed = from_text(text)
        self.assertEqual(parsed["buyer_name"], "张三")
        self.assertFalse(parsed.get("buyer_tax_id"))


def _ofd_page(content, template_id=""):
    reference = f'<ofd:Template TemplateID="{template_id}"/>' if template_id else ""
    return ('<?xml version="1.0" encoding="UTF-8"?><ofd:Page xmlns:ofd="http://www.ofdspec.org/2016">'
            f"{reference}<ofd:Content>{content}</ofd:Content></ofd:Page>")


def ofd_package(*, custom="", page="", template="", tags=None, attachment=b"", extra=(),
                pages=None, page_template="", template_id="", templates=(), template_pages=None):
    """构造最小 OFD 包：OFD.xml 的 CustomDatas、页面/模板文字层与可选结构化附件。"""
    if template_pages is None:
        template_pages = ((template_id, "Tpls/Tpl_0/Content.xml"),) if template_id else ()
    common = "".join(
        f'<ofd:TemplatePage ID="{identity}" Name="tpl{index}" BaseLoc="{base}"/>'
        for index, (identity, base) in enumerate(template_pages)
    )
    common = f"<ofd:CommonData>{common}</ofd:CommonData>" if common else ""
    document = ('<?xml version="1.0" encoding="UTF-8"?>'
                '<ofd:OFD xmlns:ofd="http://www.ofdspec.org/2016" DocType="OFD" Version="1.0"><ofd:DocBody><ofd:DocInfo>'
                f"{custom}</ofd:DocInfo><ofd:DocRoot>Doc_0/Document.xml</ofd:DocRoot></ofd:DocBody></ofd:OFD>")
    entries = pages if pages is not None else ((page, page_template),)
    with BytesIO() as buffer:
        with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
            archive.writestr("OFD.xml", document)
            # TemplatePage 属于 Document.xml 的 CommonData，不能写在 OFD.xml。
            archive.writestr("Doc_0/Document.xml",
                             '<ofd:Document xmlns:ofd="http://www.ofdspec.org/2016">'
                             f"{common}</ofd:Document>")
            for index, (content, reference) in enumerate(entries):
                archive.writestr(f"Doc_0/Pages/Page_{index}/Content.xml", _ofd_page(content, reference))
            if template:
                archive.writestr("Doc_0/Tpls/Tpl_0/Content.xml", _ofd_page(template))
            for index, content in enumerate(templates, 1 if template else 0):
                archive.writestr(f"Doc_0/Tpls/Tpl_{index}/Content.xml", _ofd_page(content))
            if tags is not None:
                archive.writestr("Doc_0/Tags/CustomTags.xml",
                                 '<?xml version="1.0" encoding="UTF-8"?><ofd:CustomTags xmlns:ofd="http://www.ofdspec.org/2016">'
                                 '<ofd:CustomTag TypeID="fp"><ofd:FileLoc>Tag_Invoice.xml</ofd:FileLoc></ofd:CustomTag>'
                                 "</ofd:CustomTags>")
                archive.writestr("Doc_0/Tags/Tag_Invoice.xml",
                                 '<?xml version="1.0" encoding="UTF-8"?><ofd:root xmlns:ofd="http://www.ofdspec.org/2016">'
                                 f"{tags}</ofd:root>")
            if attachment:
                archive.writestr("Doc_0/Attachs/Attachments.xml",
                                 '<?xml version="1.0" encoding="UTF-8"?><ofd:Attachments xmlns:ofd="http://www.ofdspec.org/2016">'
                                 '<ofd:Attachment Name="original_invoice" Format="xml"><ofd:FileLoc>original_invoice.xml'
                                 "</ofd:FileLoc></ofd:Attachment></ofd:Attachments>")
                archive.writestr("Doc_0/Attachs/original_invoice.xml", attachment)
            for name, payload in extra:
                archive.writestr(name, payload)
        return buffer.getvalue()


def text_object(identity, x, y, text, size="3.175"):
    return (f'<ofd:TextObject ID="{identity}" Boundary="{x} {y} 40 5" Font="1" Size="{size}">'
            f'<ofd:TextCode X="0" Y="3.5">{text}</ofd:TextCode></ofd:TextObject>')


FULL_CUSTOM = ('<ofd:CustomDatas>'
               '<ofd:CustomData Name="发票代码">050001700111</ofd:CustomData>'
               '<ofd:CustomData Name="发票号码">99999951</ofd:CustomData>'
               '<ofd:CustomData Name="开票日期">2020年10月10日</ofd:CustomData>'
               '<ofd:CustomData Name="价税合计">318.00</ofd:CustomData>'
               '<ofd:CustomData Name="购买方名称">科游迈利有限公司</ofd:CustomData>'
               '<ofd:CustomData Name="购买方纳税人识别号">9150010807MGZHI002</ofd:CustomData>'
               '<ofd:CustomData Name="销售方名称">杭州融易算企业管理咨询有限公司</ofd:CustomData>'
               "</ofd:CustomDatas>")


class OfdStructureTests(unittest.TestCase):
    def test_custom_datas_provide_all_fields_without_rendering(self):
        with mock.patch("invoice_workbench.extract.recognize_ofd",
                        side_effect=AssertionError("结构化字段完整时不应渲染页面")):
            parsed = extract(ofd_package(custom=FULL_CUSTOM), ".ofd")
        self.assertEqual(parsed["method"], "OFD 结构提取")
        self.assertEqual(parsed["warnings"], [])
        self.assertEqual((parsed["number"], parsed["code"]), ("99999951", "050001700111"))
        self.assertEqual(parsed["date"], "2020-10-10")
        self.assertEqual(parsed["amount_cents"], 31800)
        self.assertEqual(parsed["buyer_name"], "科游迈利有限公司")
        self.assertEqual(parsed["buyer_tax_id"], "9150010807MGZHI002")
        self.assertEqual(parsed["seller_name"], "杭州融易算企业管理咨询有限公司")
        self.assertEqual(parsed["recognition_version"], EVIDENCE_VERSION)

    def test_complete_metadata_still_rejects_multiple_numbers_in_page_text(self):
        page = "".join([text_object("n1", 20, 10, "发票号码：24112000000048542163"),
                        text_object("n2", 20, 20, "发票号码：24112000000048542164")])
        with mock.patch("invoice_workbench.extract.recognize_ofd",
                        side_effect=AssertionError("完整结构层不应渲染页面")):
            parsed = extract(ofd_package(custom=FULL_CUSTOM, page=page), ".ofd")
        self.assertEqual(parsed["method"], "OFD 结构提取")
        self.assertTrue(parsed["multiple_invoice_identifiers"])
        self.assertIn(MULTIPLE_INVOICE_IDENTIFIERS_WARNING, parsed["warnings"])

    def test_custom_tag_layer_labels_page_text_objects(self):
        custom = ('<ofd:CustomDatas>'
                  '<ofd:CustomData Name="发票号码">24112000000048542163</ofd:CustomData>'
                  '<ofd:CustomData Name="开票日期">2024年05月28日</ofd:CustomData>'
                  '<ofd:CustomData Name="购买方纳税人识别号">91460300MAA92DJN95</ofd:CustomData>'
                  "</ofd:CustomDatas>")
        page = "".join([text_object("6922", 170, 10, "24112000000048542163"),
                        text_object("6924", 20, 33, "海南麒麟云服科技有限公司"),
                        text_object("6935", 155, 96, "¥"),
                        text_object("6936", 158, 96, "4449.00")])
        tags = ("<ofd:InvoiceNo><ofd:ObjectRef PageRef='1'>6922</ofd:ObjectRef></ofd:InvoiceNo>"
                "<ofd:Buyer><ofd:BuyerName><ofd:ObjectRef PageRef='1'>6924</ofd:ObjectRef></ofd:BuyerName>"
                "</ofd:Buyer><ofd:TaxInclusiveTotalAmount><ofd:ObjectRef PageRef='1'>6935</ofd:ObjectRef>"
                "<ofd:ObjectRef PageRef='1'>6936</ofd:ObjectRef></ofd:TaxInclusiveTotalAmount>")
        with mock.patch("invoice_workbench.extract.recognize_ofd",
                        side_effect=AssertionError("CustomTag 完整时不应渲染页面")):
            parsed = extract(ofd_package(custom=custom, page=page, tags=tags), ".ofd")
        self.assertEqual(parsed["method"], "OFD 结构提取")
        self.assertEqual(parsed["amount_cents"], 444900)
        self.assertEqual(parsed["buyer_name"], "海南麒麟云服科技有限公司")
        self.assertEqual(parsed["buyer_tax_id"], "91460300MAA92DJN95")

    def test_pretax_total_is_not_used_as_tax_inclusive_amount(self):
        custom = ('<ofd:CustomDatas>'
                  '<ofd:CustomData Name="发票号码">24112000000048542163</ofd:CustomData>'
                  '<ofd:CustomData Name="开票日期">2024年05月28日</ofd:CustomData>'
                  '<ofd:CustomData Name="合计金额">4197.17</ofd:CustomData>'
                  '<ofd:CustomData Name="合计税额">251.83</ofd:CustomData>'
                  "</ofd:CustomDatas>")
        values = _ofd_structured_values(ofd_document(ofd_package(custom=custom)))
        self.assertNotIn("amount_cents", values)

    def test_embedded_invoice_xml_wins_over_custom_datas(self):
        attachment = ('<?xml version="1.0" encoding="utf-8"?><eInvoice><InvoiceCode>050001700111</InvoiceCode>'
                      "<InvoiceNo>99999951</InvoiceNo><IssueDate>2020年10月10日</IssueDate>"
                      "<Buyer><BuyerName>科游迈利有限公司</BuyerName><BuyerTaxID>9150010807MGZHI002</BuyerTaxID></Buyer>"
                      "<TaxInclusiveTotalAmount>418.00</TaxInclusiveTotalAmount>"
                      "<GoodsInfos><GoodsInfo><Amount>300.00</Amount></GoodsInfo></GoodsInfos></eInvoice>")
        parsed = extract(ofd_package(custom=FULL_CUSTOM, attachment=attachment.encode("utf-8")), ".ofd")
        self.assertEqual(parsed["amount_cents"], 41800, "应使用内置结构化 XML 的价税合计")
        self.assertEqual(parsed["number"], "99999951")

    def test_mail_inspection_uses_structure_without_ocr(self):
        data = ofd_package(custom=FULL_CUSTOM)
        with mock.patch("invoice_workbench.extract.recognize_ofd",
                        side_effect=AssertionError("邮件筛选不应触发页面渲染")):
            evidence, deferred, ran_ocr = inspect_mail_document(data, ".ofd", allow_ocr=False)
        self.assertFalse(deferred)
        self.assertFalse(ran_ocr)
        self.assertEqual(evidence["amount_cents"], 31800)

    def test_dtd_and_zip_slip_are_rejected(self):
        dtd = ('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e "bad">]>'
               '<ofd:OFD xmlns:ofd="http://www.ofdspec.org/2016"><ofd:DocBody><ofd:DocInfo>'
               '<ofd:CustomDatas><ofd:CustomData Name="发票号码">99999951</ofd:CustomData></ofd:CustomDatas>'
               "</ofd:DocInfo></ofd:DocBody></ofd:OFD>")
        data = ofd_package(custom='<ofd:CustomDatas><ofd:CustomData Name="发票号码">99999951</ofd:CustomData>'
                                   "</ofd:CustomDatas>")
        with ZipFile(BytesIO(data), "a") as archive:
            archive.writestr("Doc_0/Attachs/evil.xml", dtd)
        self.assertEqual(ofd_document(data)["custom"], {"发票号码": "99999951"},
                         "含 DTD 的部件必须被忽略而不是解析")
        with self.assertRaises(UserError):
            ofd_document(ofd_package(extra=[("../escape.xml", "<x/>")]))


def ofd_page_lines(*, number="99999951", date="2020年10月10日", amount="¥318.00",
                    buyer="科游迈利有限公司", tax="9150010807MGZHI002"):
    lines = (f"发票号码：{number} 开票日期：{date}",
             "购买方信息",
             f"名称：{buyer}",
             f"统一社会信用代码/纳税人识别号：{tax}",
             f"价税合计（小写）{amount}")
    return "".join(text_object(f"t{index}", 20, 10 + index * 8, line) for index, line in enumerate(lines))


def verify_ofd(data, parsed):
    item = {field: parsed.get(field, "") for field in
            ("number", "code", "date", "amount_cents", "buyer_name", "buyer_tax_id", "seller_name")}
    item["files"] = [{"name": "invoice.ofd", "hash": "a" * 64, "recognition": parsed}]
    return verify_record(item, lambda file: (Path("invoice.ofd"), data))


class OfdLayerConsistencyTests(StoreFixture, unittest.TestCase):
    def test_structured_fields_conflicting_with_page_text_block_auto_verification(self):
        cases = {
            "amount": (ofd_page_lines(amount="¥418.00"), 31800),
            "date": (ofd_page_lines(date="2021年10月10日"), 31800),
            "buyer": (ofd_page_lines(buyer="科游迈利贸易有限公司"), 31800),
        }
        for name, (page, amount) in cases.items():
            with self.subTest(name=name):
                data = ofd_package(custom=FULL_CUSTOM, page=page)
                with mock.patch("invoice_workbench.extract.recognize_ofd",
                                side_effect=AssertionError("结构层冲突时不应渲染页面")):
                    parsed = extract(data, ".ofd")
                self.assertEqual(parsed["method"], "OFD 结构提取")
                self.assertEqual(parsed["amount_cents"], amount)
                self.assertIn(OFD_LAYER_CONFLICT_WARNING, parsed["warnings"])
                result = verify_ofd(data, parsed)
                self.assertFalse(result["passed"])
                self.assertTrue(result["can_manual_confirm"])

    def test_negative_page_amount_warning_is_preserved(self):
        data = ofd_package(custom=FULL_CUSTOM, page=ofd_page_lines(amount="¥-418.00"))
        with mock.patch("invoice_workbench.extract.recognize_ofd",
                        side_effect=AssertionError("结构层完整时不应渲染页面")):
            parsed = extract(data, ".ofd")
        self.assertEqual(parsed["amount_cents"], 31800)
        self.assertTrue(any("红字" in warning for warning in parsed["warnings"]))
        result = verify_ofd(data, parsed)
        self.assertFalse(result["passed"])
        self.assertTrue(result["can_manual_confirm"])

    def test_consistent_page_text_keeps_structure_without_warnings(self):
        custom = FULL_CUSTOM.replace("科游迈利有限公司", "科游迈利（深圳）有限公司")
        data = ofd_package(custom=custom, page=ofd_page_lines(buyer="科游迈利(深圳)有限公司"))
        page = from_text(ofd_document(data)["text"])
        self.assertEqual(page["buyer_name"], "科游迈利(深圳)有限公司")
        self.assertEqual(page["amount_cents"], 31800)
        with mock.patch("invoice_workbench.extract.recognize_ofd",
                        side_effect=AssertionError("结构层一致时不应渲染页面")):
            parsed = extract(data, ".ofd")
        self.assertEqual(parsed["method"], "OFD 结构提取")
        self.assertEqual(parsed["warnings"], [])
        self.assertTrue(verify_ofd(data, parsed)["passed"])

    def test_conflict_needs_manual_confirmation_before_selection(self):
        data = ofd_package(custom=FULL_CUSTOM, page=ofd_page_lines(amount="¥418.00"))
        self.store.set_company(self.rev(), "科游迈利有限公司", "9150010807MGZHI002")
        (self.input / "invoice.ofd").write_bytes(data)
        with mock.patch("invoice_workbench.extract.recognize_ofd",
                        side_effect=AssertionError("结构层冲突时不应渲染页面")):
            self.store.import_folder(self.rev(), str(self.input))
        item, = self.store.view()["invoices"]
        self.assertFalse(item["verification"]["passed"])
        self.assertTrue(item["verification"]["can_manual_confirm"])
        self.assertFalse(selectable(item))
        fields = {"number": "99999951", "code": "050001700111", "date": "2020-10-10", "amount": "318.00",
                  "buyer_name": "科游迈利有限公司", "buyer_tax_id": "9150010807MGZHI002",
                  "seller_name": "杭州融易算企业管理咨询有限公司", "note": ""}
        self.store.review(self.rev(), item["id"], fields, confirm_manual=True)
        confirmed = self.store.view()["invoices"][0]
        self.assertTrue(confirmed["verification"]["passed"])
        self.assertEqual(confirmed["verification"]["mode"], "manual")
        self.assertTrue(selectable(confirmed))

    def test_partial_metadata_conflict_on_later_page_is_detected(self):
        custom = ('<ofd:CustomDatas>'
                  '<ofd:CustomData Name="发票号码">99999951</ofd:CustomData>'
                  '<ofd:CustomData Name="开票日期">2020年10月10日</ofd:CustomData>'
                  "</ofd:CustomDatas>")
        page0 = text_object("p0", 20, 10, "发票号码：99999951 开票日期：2020年10月10日")
        page1 = text_object("p1", 20, 10, "发票号码：99999951 开票日期：2021年10月10日")
        data = ofd_package(custom=custom, pages=((page0, ""), (page1, "")))
        with mock.patch("invoice_workbench.extract.recognize_ofd",
                        side_effect=AssertionError("邮件预筛不应渲染页面")):
            evidence, deferred, ran_ocr = inspect_mail_document(data, ".ofd", allow_ocr=False)
        self.assertFalse(deferred)
        self.assertFalse(ran_ocr)
        self.assertFalse(evidence.get("multiple_invoice_identifiers"))
        self.assertIn(OFD_LAYER_CONFLICT_WARNING, evidence["warnings"])

    def test_mail_ofd_conflict_is_not_silently_skipped_as_duplicate(self):
        data = ofd_package(custom=FULL_CUSTOM, page=ofd_page_lines(amount="¥418.00"))
        parsed = extract(data, ".ofd")
        self.assertIn(OFD_LAYER_CONFLICT_WARNING, parsed["warnings"])
        index = _ImportIndex([])
        with mock.patch.object(self.store, "_mail_archive_target", return_value=(object(), True)):
            evidence = self.store._mail_ofd_evidence(index, {}, data, "d" * 64, parsed)
        self.assertNotIn("mail_ofd_skipped", evidence)
        self.assertIn(OFD_LAYER_CONFLICT_WARNING, evidence["warnings"])


class OfdPageBoundaryTests(unittest.TestCase):
    def two_page_odf(self, *, template=""):
        if template:
            pages = ((text_object("v1", 80, 10, "99999951"), "1"),
                     (text_object("v2", 80, 10, "99999952"), "1"))
            return ofd_package(custom=FULL_CUSTOM, template=template, pages=pages, template_id="1")
        pages = ((text_object("l1", 20, 10, "发票号码：") + text_object("v1", 80, 10, "99999951"), ""),
                 (text_object("l2", 20, 10, "发票号码：") + text_object("v2", 80, 10, "99999952"), ""))
        return ofd_package(custom=FULL_CUSTOM, pages=pages)

    def test_pages_keep_independent_rows_and_surface_two_numbers(self):
        data = ofd_package(custom=FULL_CUSTOM,
                           pages=((text_object("l1", 20, 10, "发票号码：") + text_object("v1", 80, 10, "99999951"), ""),
                                  (text_object("l2", 20, 10, "发票号码：") + text_object("v2", 80, 10, "99999952"), "")))
        lines = [line for line in ofd_document(data)["text"].splitlines() if "发票号码" in line]
        self.assertEqual(len(lines), 2)
        self.assertIn("99999951", lines[0])
        self.assertNotIn("99999952", lines[0])
        self.assertIn("99999952", lines[1])
        with mock.patch("invoice_workbench.extract.recognize_ofd",
                        side_effect=AssertionError("结构层完整时不应渲染页面")):
            parsed = extract(data, ".ofd")
        self.assertTrue(parsed["multiple_invoice_identifiers"])
        self.assertIn(MULTIPLE_INVOICE_IDENTIFIERS_WARNING, parsed["warnings"])
        result = verify_ofd(data, parsed)
        self.assertFalse(result["passed"])
        self.assertFalse(result["can_manual_confirm"])

    def test_shared_template_label_aligns_with_each_page_and_detects_two_numbers(self):
        template = text_object("lt", 20, 10, "发票号码：")
        data = self.two_page_odf(template=template)
        lines = [line for line in ofd_document(data)["text"].splitlines() if "发票号码" in line]
        self.assertEqual(len(lines), 2)
        self.assertIn("99999951", lines[0])
        self.assertIn("99999952", lines[1])
        parsed = extract(data, ".ofd")
        self.assertTrue(parsed["multiple_invoice_identifiers"])
        self.assertFalse(verify_ofd(data, parsed)["can_manual_confirm"])

    def test_absolute_and_relative_template_base_locations(self):
        template = text_object("lt", 20, 10, "发票号码：")
        for locator in ("/Doc_0/Tpls/Tpl_0/Content.xml", "./Tpls/Tpl_0/Content.xml"):
            with self.subTest(locator=locator):
                data = ofd_package(custom=FULL_CUSTOM, template=template,
                                   page=text_object("v1", 80, 10, "99999951"),
                                   page_template="1", template_pages=(("1", locator),))
                text = ofd_document(data)["text"]
                self.assertIn("发票号码", text)
                self.assertIn("99999951", text)
                parsed = extract(data, ".ofd")
                self.assertEqual(parsed["warnings"], [])
                self.assertTrue(verify_ofd(data, parsed)["passed"])

    def test_each_page_uses_only_its_declared_template(self):
        pages = ((text_object("v0", 80, 10, "99999951"), "1"),
                 (text_object("v1", 80, 10, "050001700111"), "2"))
        data = ofd_package(custom=FULL_CUSTOM,
                           pages=pages,
                           templates=(text_object("a", 20, 10, "发票号码："),
                                      text_object("b", 20, 10, "发票代码：")),
                           template_pages=(("1", "Tpls/Tpl_0/Content.xml"),
                                           ("2", "Tpls/Tpl_1/Content.xml")))
        lines = [line for line in ofd_document(data)["text"].splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertIn("发票号码", lines[0])
        self.assertIn("99999951", lines[0])
        self.assertIn("发票代码", lines[1])
        self.assertIn("050001700111", lines[1])

    def test_page_without_template_reference_keeps_no_background_layer(self):
        data = ofd_package(custom=FULL_CUSTOM, template=text_object("lt", 20, 10, "发票号码："),
                           page=text_object("v1", 80, 10, "99999951"),
                           template_pages=(("1", "Tpls/Tpl_0/Content.xml"),))
        self.assertNotIn("发票号码", ofd_document(data)["text"])

    def test_template_path_with_parent_segments_is_rejected(self):
        data = ofd_package(custom=FULL_CUSTOM, template=text_object("lt", 20, 10, "发票号码："),
                           page=text_object("v1", 80, 10, "99999951"), page_template="1",
                           template_pages=(("1", "../Tpls/Tpl_0/Content.xml"),))
        self.assertNotIn("发票号码", ofd_document(data)["text"])

    def test_single_page_template_still_verifies(self):
        data = ofd_package(custom=FULL_CUSTOM, template=text_object("lt", 20, 10, "发票号码："),
                           page=text_object("v1", 80, 10, "99999951"),
                           page_template="1", template_id="1")
        with mock.patch("invoice_workbench.extract.recognize_ofd",
                        side_effect=AssertionError("结构层完整时不应渲染页面")):
            parsed = extract(data, ".ofd")
        self.assertEqual(parsed["warnings"], [])
        self.assertTrue(verify_ofd(data, parsed)["passed"])


class SuspectDuplicateTests(StoreFixture, unittest.TestCase):
    def evidence(self, **overrides):
        evidence = {"number": "26000000000000000001", "code": "", "date": "2026-10-01", "buyer_name": BUYER,
                    "buyer_tax_id": TAX, "seller_name": "", "amount_cents": 60000, "raw_text": "本地识别",
                    "method": "图片本地识别", "warnings": ["原件有字段未达到本地识别可信度要求（98%）。"],
                    "recognition_version": EVIDENCE_VERSION, "ocr_unconfirmed": True}
        evidence.update(overrides)
        return evidence

    def test_unconfirmed_record_warns_about_existing_same_number(self):
        write_invoice(self.input)
        self.store.import_folder(self.rev(), str(self.input))
        confirmed, = self.store.view()["invoices"]

        image = self.input / "scan.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\nsynthetic")
        with mock.patch("invoice_workbench.store.extract", side_effect=lambda data, suffix: self.evidence()):
            report = self.store.import_folder(self.rev(), str(self.input))
        self.assertEqual(report["imported"], 1)
        invoices = self.store.view()["invoices"]
        self.assertEqual(len(invoices), 2)
        pending = next(item for item in invoices if item["id"] != confirmed["id"])
        self.assertTrue(pending["ocr_unconfirmed"])
        self.assertIn("疑似与已有同票号记录重复，请核对原件后处理。", pending["warnings"])
        self.assertTrue(any("疑似与已有同票号记录重复" in issue for issue in pending["verification"]["issues"]))
        self.assertFalse(pending["verification"]["passed"])
        self.assertFalse(selectable(pending))
        record = self.store.invoice(confirmed["id"])
        self.assertTrue(record["verification"]["passed"])
        self.assertEqual(record["reimbursement_status"], "available")


if __name__ == "__main__":
    unittest.main()
