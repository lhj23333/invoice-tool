"""真实业务样本边界修复：兼容汉字、跨列残字、水印标签与双列税号模板。"""

import unittest
from unittest import mock

from invoice_workbench.domain import comparable, company_matches, normalize_name, validate_invoice
from invoice_workbench.extract import _complete_pdf, _page_parties, from_text
from tests.helpers import TAX


BUYER = "示例科技有限公司"
SELLER = "销售公司"
NUMBER = "26000000000000000001"


def box(text, left, top, right, bottom):
    return {"text": text, "left": left, "top": top, "right": right, "bottom": bottom,
            "height": bottom - top, "score": 0.99}


class CompatibilityCharacterTests(unittest.TestCase):
    def test_kangxi_and_cjk_radicals_compare_equal(self):
        kangxi = "北京外企德科" + chr(0x2F08) + chr(0x2F12) + "资源服务苏州有限公司"
        normal = "北京外企德科人力资源服务苏州有限公司"
        self.assertEqual(normalize_name(kangxi), normal)
        self.assertEqual(comparable("buyer_name", kangxi), comparable("buyer_name", normal))
        self.assertTrue(company_matches({"buyer_name": kangxi, "buyer_tax_id": TAX},
                                        {"name": normal, "tax_id": TAX}))

    def test_cjk_radical_supplement_is_folded(self):
        variant = chr(0x2F34) + "州市三元" + chr(0x2EE8) + "当劳" + chr(0x2EDD) + "品有限公司"
        normal = "广州市三元麦当劳食品有限公司"
        self.assertEqual(comparable("seller_name", variant), comparable("seller_name", normal))

    def test_validate_invoice_stores_standard_unicode_and_keeps_note(self):
        cleaned = validate_invoice({
            "number": NUMBER, "date": "2026-10-01", "amount": "600.00",
            "buyer_name": "某某" + chr(0x2F08) + chr(0x2F12) + "资源有限公司",
            "seller_name": chr(0x2F34) + "州商户", "buyer_tax_id": TAX,
            "note": "备注" + chr(0x2F08) + "保持原样",
        })
        self.assertEqual(cleaned["buyer_name"], "某某人力资源有限公司")
        self.assertEqual(cleaned["seller_name"], "广州商户")
        self.assertIn(chr(0x2F08), cleaned["note"])

    def test_from_text_normalizes_fields_but_preserves_raw_text(self):
        text = ("购买方信息\n名称：某某" + chr(0x2F08) + chr(0x2F12) + "资源有限公司\n"
                "纳税人识别号：" + TAX + "\n销售方\n名称：商户")
        parsed = from_text(text)
        self.assertEqual(parsed["buyer_name"], "某某人力资源有限公司")
        self.assertEqual(parsed["raw_text"], text.replace("：", ":"))
        self.assertIn(chr(0x2F08), parsed["raw_text"])


class PartyBoundaryTests(unittest.TestCase):
    def test_vertical_seller_residue_is_not_captured(self):
        text = ("买  名称:" + BUYER + " " * 25 + "售  名称:" + SELLER + "\n"
                "方                                                方\n"
                "信  统一社会信用代码/纳税人识别号:" + TAX + "  信  统一社会信用代码/纳税人识别号:91330100MA0000000Y\n"
                "项目名称 规格型号")
        parsed = from_text(text)
        self.assertEqual(parsed["buyer_name"], BUYER)
        self.assertEqual(parsed["seller_name"], SELLER)

    def test_download_count_is_not_appended_to_seller_name(self):
        parties = _page_parties([
            box("名称：" + BUYER, 10, 100, 210, 120),
            box("名称：" + SELLER, 400, 100, 500, 120),
            box("下载次数：1", 520, 105, 600, 120),
            box("项目名称", 10, 160, 100, 180),
        ])
        self.assertEqual(parties["buyer_name"], BUYER)
        self.assertEqual(parties["seller_name"], SELLER)

    def test_tax_values_above_bottom_label_line_are_extracted(self):
        text = ("电子发票（普通发票）\n旅客运输服务\n"
                "名称:" + BUYER + "                        名称:" + SELLER + "\n"
                + TAX + "                           91330100MA0000000Y\n"
                "项目名称                  单  价          数  量         金  额\n"
                "*交通运输服务*客运服务费                  15.83           1          15.83\n"
                "合      计                                          ¥15.83\n"
                "价税合计（大写）            壹拾陆圆叁角                              （小写）¥16.30\n"
                "备\n注\n开票人:某某\n"
                "购买方信息统一社会信用代码/纳税人识别号:销售方信息统一社会信用代码/纳税人识别号:")
        parsed = from_text(text)
        self.assertEqual(parsed["buyer_tax_id"], TAX)
        self.assertEqual(parsed["buyer_name"], BUYER)
        self.assertEqual(parsed["seller_name"], SELLER)

    def test_watermark_after_name_on_same_line_is_truncated(self):
        text = ("购买方信息 销售方信息\n"
                "名称：" + BUYER + " 名称：" + SELLER + "下载次数：1\n"
                "项目名称 规格型号")
        parsed = from_text(text)
        self.assertEqual(parsed["seller_name"], SELLER)


class LayerComparisonTests(unittest.TestCase):
    def test_compatibility_variant_between_text_layer_and_ocr_is_harmless(self):
        variant = chr(0x2F34) + "州市" + chr(0x2F08) + chr(0x2F12) + "资源有限公司"
        layer = ("发票号码:" + NUMBER + "\n开票日期:2026年10月01日\n"
                 "购  名称:" + BUYER + "                              销  名称:" + variant + "\n"
                 "买                                                售\n"
                 "信  统一社会信用代码/纳税人识别号:" + TAX
                 + "  信  统一社会信用代码/纳税人识别号:91330100MA0000000Y\n"
                 "项目名称 规格型号")
        image = layer.replace(variant, "广州市人力资源有限公司") + "\n价税合计（小写）¥600.00"

        def fake_pages(data, indices):
            return iter([(image, image) for _ in indices])

        with mock.patch("invoice_workbench.extract.recognize_pdf_pages", fake_pages):
            parsed, _ = _complete_pdf(b"", [layer], from_text(layer))
        self.assertEqual(parsed["warnings"], [])
        self.assertFalse(parsed.get("ocr_unconfirmed"))
        self.assertEqual(parsed["seller_name"], "广州市人力资源有限公司")


if __name__ == "__main__":
    unittest.main()
