"""回归：轻度倾斜坐标纠偏与基于二维框的买卖方双栏提取。

这些用例不启动 OCR 模型：用合成四边形/文本框复现 benchmark 中的倾斜与红章现场，
确保纠偏角度、分栏边界和跨行抬头续接都有稳定的纯函数级覆盖。
"""

import math
import unittest

from invoice_workbench.extract import _page_parties, from_recognition
from invoice_workbench.recognition import MIN_SCORE, _deskew_angle, _text_box, _text_rows

PAGE_CENTER = (800.0, 500.0)


def tilted_quad(left, top, width, height, degrees):
    """整页绕页面中心旋转：与 recognize_image 的纠偏模型完全一致。"""
    angle = math.radians(degrees)
    cx, cy = PAGE_CENTER
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    corners = [(left, top), (left + width, top), (left + width, top + height), (left, top + height)]
    return [(cx + (x - cx) * cos_a - (y - cy) * sin_a,
             cy + (x - cx) * sin_a + (y - cy) * cos_a) for x, y in corners]


def tilted_box(text, left, top, width, height, degrees, score=0.99):
    """构造按 degrees 倾斜的文本框，并按整页中位角纠偏回轴对齐坐标。"""
    angle = math.radians(degrees)
    return _text_box(tilted_quad(left, top, width, height, degrees), text, score, angle, PAGE_CENTER)


def box(text, left, top, width, height=34, score=0.99):
    return {"text": text, "score": score, "left": float(left), "top": float(top),
            "right": float(left + width), "bottom": float(top + height), "height": float(height)}


DIGITAL_TEXT = ("电子发票（普通发票）\n"
                "发票号码：26379333310170475011\n"
                "开票日期：2026年1月12日\n"
                "销售方信息\n"
                "名称：武汉市东湖高新区广联供应链管理有限责任公司\n"
                "购买方信息\n"
                "名称：上海市浦东新区德胜精密制造科技有限责任公司\n"
                "纳税人识别号：91804643EXC25R5BSC\n"
                "纳税人识别号：91HRNE6EQV9G3BV3L6\n"
                "价税合计（大写）贰万伍仟肆佰零伍元陆角捌分\n"
                "价税合计（小写）¥25405.68\n"
                "项目名称\n")


def digital_boxes(degrees=2.0, buyer_score=0.99):
    specs = [
        ("电子发票（普通发票）", 576, 81, 424, 55, 0.95),
        ("开票日期：2026年1月12日", 1208, 167, 310, 43, 1.0),
        ("发票号码：26379333310170475011", 94, 208, 430, 51, 1.0),
        ("销售方信息", 856, 272, 150, 45, 1.0),
        ("名称：武汉市东湖高新区广联供应链管理有限责任公司", 860, 301, 607, 34, 1.0),
        ("购买方信息", 96, 306, 150, 44, 1.0),
        ("名称：上海市浦东新区德胜精密制造科技有限责任公司", 100, 336, 608, 34, buyer_score),
        ("纳税人识别号：91HRNE6EQV9G3BV3L6", 862, 361, 395, 34, 1.0),
        ("纳税人识别号：91804643EXC25R5BSC", 101, 395, 382, 34, 1.0),
        ("价税合计（大写）贰万伍仟肆佰零伍元陆角捌分", 1090, 614, 450, 34, 1.0),
        ("价税合计（小写）¥25405.68", 1167, 664, 377, 34, 1.0),
        ("项目名称", 106, 580, 98, 34, 1.0),
    ]
    return [tilted_box(text, left, top, width, height, degrees, score)
            for text, left, top, width, height, score in specs]


class DeskewGeometryTests(unittest.TestCase):
    def test_wide_text_top_edges_give_median_tilt(self):
        angle = _deskew_angle([(tilted_quad(100, 300, 600, 20, 2.0), 0.9),
                               (tilted_quad(100, 600, 600, 20, 2.0), 0.9),
                               (tilted_quad(100, 800, 30, 20, 9.0), 0.9)])
        self.assertAlmostEqual(math.degrees(angle), 2.0, places=4)

    def test_median_angle_restores_rows(self):
        left_box = tilted_box("购买方信息", 100, 200, 150, 34, 2.0)
        right_box = tilted_box("销售方信息", 900, 200, 150, 34, 2.0)
        # 纠偏后同一视觉行的左右两栏顶边应对齐。
        self.assertAlmostEqual(left_box["top"], right_box["top"], places=3)
        cells = [(left_box["top"] + left_box["height"] / 2, left_box["left"], left_box["height"], 1.0, "购买方信息"),
                 (right_box["top"] + right_box["height"] / 2, right_box["left"], right_box["height"], 1.0, "销售方信息")]
        self.assertEqual(len(_text_rows(cells)), 1)

    def test_narrow_boxes_do_not_define_page_tilt(self):
        self.assertEqual(_deskew_angle([(tilted_quad(100, 300, 30, 20, 2.0), 0.99)]), 0.0)

    def test_out_of_range_tilt_is_left_alone(self):
        self.assertEqual(_deskew_angle([(tilted_quad(100, 300, 600, 20, 20.0), 0.99)]), 0.0)


class DigitalInvoiceColumnTests(unittest.TestCase):
    def test_skewed_two_column_parties_are_split_by_geometry(self):
        boxes = digital_boxes()
        parties = _page_parties(boxes)
        self.assertEqual(parties["buyer_name"], "上海市浦东新区德胜精密制造科技有限责任公司")
        self.assertEqual(parties["buyer_tax_id"], "91804643EXC25R5BSC")
        self.assertEqual(parties["seller_name"], "武汉市东湖高新区广联供应链管理有限责任公司")
        self.assertEqual(parties["seller_tax_id"], "91HRNE6EQV9G3BV3L6")

    def test_from_recognition_prefers_2d_columns_over_interleaved_text(self):
        parsed = from_recognition([(DIGITAL_TEXT, DIGITAL_TEXT, (), digital_boxes())], "图片本地识别")
        self.assertEqual(parsed["buyer_name"], "上海市浦东新区德胜精密制造科技有限责任公司")
        self.assertEqual(parsed["buyer_tax_id"], "91804643EXC25R5BSC")
        self.assertEqual(parsed["seller_name"], "武汉市东湖高新区广联供应链管理有限责任公司")
        self.assertFalse(parsed.get("ocr_unconfirmed"), parsed.get("warnings"))

    def test_low_score_name_stays_blocked_but_keeps_raw_candidate(self):
        raw = DIGITAL_TEXT
        reliable = raw.replace("名称：上海市浦东新区德胜精密制造科技有限责任公司", "名称：□□□□□□□□□□□□□□□□□□□□")
        parsed = from_recognition([(raw, reliable, (), digital_boxes(buyer_score=MIN_SCORE - 0.1))],
                                  "图片本地识别")
        self.assertFalse(parsed.get("buyer_name"))
        # 同栏税号仍是高置信框，可以正常确认；只有低分抬头被阻断。
        self.assertEqual(parsed.get("buyer_tax_id"), "91804643EXC25R5BSC")
        self.assertTrue(parsed.get("ocr_unconfirmed"))
        self.assertTrue(any("可信度" in warning for warning in parsed["warnings"]))


class LegacyAndStampTests(unittest.TestCase):
    def legacy_boxes(self, degrees=1.8):
        specs = [
            ("增值税普通发票", 669, 77, 323, 50, 0.99),
            ("发票代码：0234409159", 115, 166, 282, 38, 0.99),
            ("发票号码：97478711", 1289, 207, 249, 38, 0.99),
            ("开票日期：2026年3月26日", 112, 214, 312, 44, 0.99),
            ("购", 109, 297, 36, 36, 1.0),
            ("名称：深圳市福田区瑞泰医疗器械集团有限公司", 168, 296, 471, 40, 0.99),
            ("名称：成都市高新区天成供应链管理股份有限公司", 870, 320, 491, 40, 0.99),
            ("买", 106, 349, 40, 40, 1.0),
            ("销", 864, 374, 44, 44, 1.0),
            ("方纳税人识别号：91AH7BP87703YZAN5U", 105, 398, 423, 40, 0.98),
            ("方纳税人识别号：910V37UZ9WP2WMYJN8", 864, 424, 437, 40, 0.99),
            ("项目名称", 99, 522, 97, 35, 1.0),
        ]
        return [tilted_box(text, left, top, width, height, degrees, score)
                for text, left, top, width, height, score in specs]

    def test_legacy_vertical_labels_and_seller_name(self):
        parties = _page_parties(self.legacy_boxes())
        self.assertEqual(parties["buyer_name"], "深圳市福田区瑞泰医疗器械集团有限公司")
        self.assertEqual(parties["buyer_tax_id"], "91AH7BP87703YZAN5U")
        self.assertEqual(parties["seller_name"], "成都市高新区天成供应链管理股份有限公司")
        self.assertEqual(parties["seller_tax_id"], "910V37UZ9WP2WMYJN8")
        self.assertNotIn("销", parties["seller_name"])
        self.assertNotIn("买", parties["buyer_name"])

    def test_red_stamp_and_missing_colon_do_not_break_values(self):
        specs = [
            ("增值税普通发票", 640, 56, 317, 50, 0.98),
            ("发票代码：008832853889", 88, 162, 309, 31, 1.0),
            ("发票号码：97866398", 1263, 162, 249, 31, 1.0),
            ("开票日期：2026年10月16日", 87, 213, 324, 30, 0.99),
            ("购", 85, 292, 37, 38, 1.0),
            ("名称 南京市建邺区星辰供应链管理有限责任公司", 145, 289, 495, 34, 1.0),
            ("名称：苏州市工业园区瑞泰智能装备集团有限公司", 847, 291, 490, 30, 1.0),
            ("发票专用章", 344, 315, 172, 26, 0.97),
            ("买", 85, 347, 37, 37, 1.0),
            ("销", 844, 344, 41, 42, 1.0),
            ("示例税务", 383, 364, 93, 31, 1.0),
            ("方纳税人识别号 91M7QCF5D784P4AHX8", 86, 395, 428, 29, 1.0),
            ("方纳税人识别号：912E835JCUXVZS7NY9", 846, 395, 411, 29, 1.0),
            ("项目名称", 84, 519, 96, 32, 1.0),
        ]
        boxes = [tilted_box(text, left, top, width, height, 0.0, score)
                 for text, left, top, width, height, score in specs]
        parties = _page_parties(boxes)
        self.assertEqual(parties["buyer_name"], "南京市建邺区星辰供应链管理有限责任公司")
        self.assertEqual(parties["buyer_tax_id"], "91M7QCF5D784P4AHX8")
        self.assertEqual(parties["seller_name"], "苏州市工业园区瑞泰智能装备集团有限公司")
        self.assertNotIn("发票专用章", parties["buyer_name"])
        self.assertNotIn("示例税务", parties["buyer_name"])

    def test_label_and_value_in_separate_boxes_are_joined(self):
        boxes = [
            box("购", 85, 292, 37, 38),
            box("名称", 145, 289, 42, 34),
            box("：", 188, 289, 14, 34),
            box("南京市建邺区星辰供应链管理有限责任公司", 204, 289, 436, 34),
            box("名称", 847, 291, 42, 30),
            box("：苏州市工业园区瑞泰智能装备集团有限公司", 890, 291, 447, 30),
            box("销", 844, 344, 41, 42),
            box("纳税人识别号", 86, 395, 130, 29),
            box("91M7QCF5D784P4AHX8", 220, 395, 294, 29),
            box("纳税人识别号：912E835JCUXVZS7NY9", 846, 395, 411, 29),
            box("项目名称", 84, 519, 96, 32),
        ]
        parties = _page_parties(boxes)
        self.assertEqual(parties["buyer_name"], "南京市建邺区星辰供应链管理有限责任公司")
        self.assertEqual(parties["buyer_tax_id"], "91M7QCF5D784P4AHX8")
        self.assertEqual(parties["seller_name"], "苏州市工业园区瑞泰智能装备集团有限公司")

    def test_long_name_wraps_to_next_aligned_row(self):
        boxes = [
            box("购", 85, 292, 37, 38),
            box("名称：北京市海淀区广联文化传媒有限", 145, 289, 400, 34),
            box("责任公司", 218, 327, 110, 34),
            box("名称：苏州市工业园区瑞泰智能装备集团有限公司", 847, 291, 490, 30),
            box("销", 844, 344, 41, 42),
            box("纳税人识别号：91ESQP1JGXJ8U0E5CS", 86, 395, 428, 29),
            box("纳税人识别号：912E835JCUXVZS7NY9", 846, 395, 411, 29),
            box("项目名称", 84, 519, 96, 32),
        ]
        parties = _page_parties(boxes)
        self.assertEqual(parties["buyer_name"], "北京市海淀区广联文化传媒有限责任公司")

    def test_vertically_stacked_parties_use_block_boundary(self):
        boxes = [
            box("购买方信息", 100, 250, 150, 34),
            box("名称：北京市海淀区广联文化传媒有限责任公司", 100, 290, 500, 34),
            box("纳税人识别号：91ESQP1JGXJ8U0E5CS", 100, 330, 400, 34),
            box("销售方信息", 100, 400, 150, 34),
            box("名称：苏州市工业园区瑞泰智能装备集团有限公司", 100, 440, 500, 34),
            box("纳税人识别号：912E835JCUXVZS7NY9", 100, 480, 400, 34),
            box("项目名称", 100, 560, 100, 34),
        ]
        parties = _page_parties(boxes)
        self.assertEqual(parties["buyer_name"], "北京市海淀区广联文化传媒有限责任公司")
        self.assertEqual(parties["buyer_tax_id"], "91ESQP1JGXJ8U0E5CS")
        self.assertEqual(parties["seller_name"], "苏州市工业园区瑞泰智能装备集团有限公司")
        self.assertEqual(parties["seller_tax_id"], "912E835JCUXVZS7NY9")

    def test_tax_id_above_label_is_found_in_same_column(self):
        boxes = [
            box("购", 85, 292, 37, 38),
            box("名称：北京市海淀区广联文化传媒有限责任公司", 145, 289, 400, 34),
            box("名称：苏州市工业园区瑞泰智能装备集团有限公司", 847, 291, 490, 30),
            box("销", 844, 344, 41, 42),
            box("91ESQP1JGXJ8U0E5CS", 220, 360, 294, 30),
            box("纳税人识别号：", 86, 395, 130, 29),
            box("纳税人识别号：912E835JCUXVZS7NY9", 846, 395, 411, 29),
            box("项目名称", 84, 519, 96, 32),
        ]
        self.assertEqual(_page_parties(boxes)["buyer_tax_id"], "91ESQP1JGXJ8U0E5CS")
