"""Benchmark OCR 基础设施测试：清单初始化、根因归因与端到端报告。"""

import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from tools import benchmark_ocr as bench
from tools import generate_benchmark_samples as synth
from tests.helpers import xml_invoice


ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"


def sha(path):
    return bench._sha256_path(Path(path))


class InitManifestTests(unittest.TestCase):
    def test_init_scans_supported_files_and_preserves_existing_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dataset = root / "data"
            dataset.mkdir()
            (dataset / "a.xml").write_bytes(xml_invoice(number="26000000000000000001", amount="600.00"))
            (dataset / "b.xml").write_bytes(xml_invoice(number="26000000000000000002", amount="402.50",
                                                       date="2026-10-02"))
            (dataset / "ignore.txt").write_text("not an invoice", encoding="utf-8")
            hidden = dataset / ".hidden"
            hidden.mkdir()
            (hidden / "hidden.xml").write_bytes(xml_invoice(number="26000000000000000003"))
            before = {path: sha(path) for path in dataset.rglob("*") if path.is_file()}
            manifest = root / "manifest.json"

            stats = bench.init_manifest(dataset, manifest)

            data = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(stats["created"], 2)
            self.assertEqual(data["version"], 1)
            self.assertEqual(len(data["items"]), 2)
            items = {item["file"]: item for item in data["items"]}
            self.assertNotIn("ignore.txt", items)
            self.assertNotIn(".hidden/hidden.xml", items)
            self.assertEqual(items["a.xml"]["sha256"], before[dataset / "a.xml"])
            self.assertEqual(items["a.xml"]["expected"]["number"], "26000000000000000001")
            self.assertEqual(items["a.xml"]["expected"]["amount_cents"], 60000)
            self.assertFalse(items["a.xml"]["verified"])

            items["a.xml"]["verified"] = True
            items["a.xml"]["tags"] = ["manual"]
            items["a.xml"]["expected"]["number"] = "KEEP-ME"
            manifest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

            bench.init_manifest(dataset, manifest)
            again = json.loads(manifest.read_text(encoding="utf-8"))
            preserved = next(item for item in again["items"] if item["file"] == "a.xml")
            self.assertEqual(preserved["expected"]["number"], "KEEP-ME")
            self.assertTrue(preserved["verified"])
            self.assertEqual(preserved["tags"], ["manual"])
            self.assertEqual(before, {path: sha(path) for path in dataset.rglob("*") if path.is_file()})

    def test_init_on_samples_marks_xml_and_keeps_originals_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "manifest.json"
            files = bench.scan_dataset(SAMPLES)
            before = {path: sha(path) for path in files}

            stats = bench.init_manifest(SAMPLES, manifest, mark_verified_xml=True)

            self.assertGreaterEqual(stats["marked"], 4)
            data = json.loads(manifest.read_text(encoding="utf-8"))
            items = {item["file"]: item for item in data["items"]}
            self.assertTrue(items["sample-01.xml"]["verified"])
            self.assertFalse(items["sample-01.pdf"]["verified"])
            self.assertIn("image-preview/manual-review.png", items)
            self.assertEqual(before, {path: sha(path) for path in files})


class AttributionTests(unittest.TestCase):
    def cause(self, field, expected, actual, **kwargs):
        return bench.classify_failure(field, expected, actual, bench.Evidence(**kwargs))[0]

    def test_confidence_filter_drop(self):
        number = "26000000000000000001"
        cause = self.cause(
            "number", number, "",
            raw_fields={"number": number},
            reliable_fields={"number": ""},
            reliable_text="发票号码：□□□□",
            boxes=[bench.OcrBox(number, 0.72, 0, 0, 10)],
            ocr_ran=True,
        )
        self.assertEqual(cause, "CONFIDENCE_FILTER_DROP")

    def test_regex_extract_error(self):
        seller = "合成样本商户"
        cause = self.cause(
            "seller_name", seller, "",
            raw_fields={"seller_name": ""},
            reliable_fields={"seller_name": ""},
            reliable_text="销售方\n名称: 合成样本商户",
            boxes=[bench.OcrBox(seller, 0.96, 0, 0, 10)],
            ocr_ran=True,
        )
        self.assertEqual(cause, "REGEX_EXTRACT_ERROR")

    def test_layout_line_recon_error(self):
        buyer = "示例科技有限公司"
        cause = self.cause(
            "buyer_name", buyer, "",
            raw_fields={"buyer_name": ""},
            reliable_fields={"buyer_name": ""},
            reliable_text="示例科技\n销售方名称：其他公司\n有限公司",
            boxes=[bench.OcrBox("示例科技", 0.95, 0, 0, 10),
                   bench.OcrBox("有限公司", 0.96, 120, 0, 10)],
            ocr_ran=True,
        )
        self.assertEqual(cause, "LAYOUT_LINE_RECON_ERROR")

    def test_ocr_rec_error(self):
        number = "26000000000000000001"
        wrong = "2600000000000000000I"
        cause = self.cause(
            "number", number, wrong,
            raw_fields={"number": ""},
            reliable_fields={"number": wrong},
            reliable_text=wrong,
            boxes=[bench.OcrBox(wrong, 0.93, 0, 0, 10)],
            ocr_ran=True,
        )
        self.assertEqual(cause, "OCR_REC_ERROR")

    def test_ocr_det_miss(self):
        cause = self.cause(
            "number", "26000000000000000001", "",
            raw_fields={"number": ""},
            reliable_fields={"number": ""},
            reliable_text="合计金额",
            boxes=[bench.OcrBox("合计金额", 0.99, 0, 0, 10)],
            ocr_ran=True,
        )
        self.assertEqual(cause, "OCR_DET_MISS")

    def test_decode_or_render_error(self):
        self.assertEqual(self.cause("number", "26000000000000000001", "", error="UserError: 图片无法读取"),
                         "DECODE_OR_RENDER_ERROR")
        self.assertEqual(self.cause("number", "26000000000000000001", "",
                                    warnings=["图片无法读取，请检查原件。"], ocr_ran=False),
                         "DECODE_OR_RENDER_ERROR")

    def test_verify_rule_block(self):
        expected = {"number": "26000000000000000001", "code": "", "date": "2026-10-01",
                    "amount_cents": 60000, "buyer_name": "示例科技有限公司",
                    "buyer_tax_id": "91440300MA0000000X", "seller_name": "合成样本商户"}
        extracted = dict(expected)
        failure = bench.verify_block_failure(
            expected, extracted,
            {"passed": False, "issues": ["原件的本地识别尚未确认，请重新识别或补充同票原件。"]},
        )
        self.assertIsNotNone(failure)
        self.assertEqual(failure["cause"], "VERIFY_RULE_BLOCK")
        self.assertIsNone(bench.verify_block_failure(expected, extracted, {"passed": True, "issues": []}))
        wrong = dict(extracted, amount_cents=1)
        self.assertIsNone(bench.verify_block_failure(expected, wrong, {"passed": False, "issues": ["x"]}))

    def test_text_variants_used_by_attribution(self):
        self.assertTrue(bench.value_in_text("date", "2026-10-01", "开票日期：2026年10月1日"))
        self.assertTrue(bench.value_in_text("date", "2026-10-01", "2026/10/01"))
        self.assertTrue(bench.value_in_text("amount_cents", 60000, "价税合计（小写）￥600.00"))
        self.assertTrue(bench.value_in_text("buyer_name", "示例（深圳）科技有限公司",
                                            "购买方 名称: 示例(深圳)科技有限公司"))
        self.assertFalse(bench.value_in_text("number", "26000000000000000001",
                                             "2600000000000000000I"))


class BenchmarkFlowTests(unittest.TestCase):
    def test_benchmark_on_samples_writes_summary_and_details_without_touching_originals(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / "manifest.json"
            output = root / "reports"
            bench.init_manifest(SAMPLES, manifest, mark_verified_xml=True)
            files = bench.scan_dataset(SAMPLES)
            before = {path: sha(path) for path in files}

            result = bench.run_benchmark(SAMPLES, manifest, output)

            self.assertTrue((output / "summary.md").is_file())
            self.assertTrue((output / "details.json").is_file())
            details = json.loads((output / "details.json").read_text(encoding="utf-8"))
            self.assertEqual(details["version"], 1)
            self.assertTrue(details["samples"])
            self.assertTrue(all(sample["accuracy_evaluated"] for sample in details["samples"]))
            self.assertEqual(details["counts"]["evaluated"], 4)
            self.assertEqual(result["summary"]["document"]["full_pass_rate"], 1.0)
            summary = (output / "summary.md").read_text(encoding="utf-8")
            self.assertIn("本地发票识别 Benchmark 报告", summary)
            self.assertIn("文档级全字段通过率", summary)
            self.assertIn("按标签（tags）分组", summary)
            self.assertIn("总耗时加权占比", summary)
            self.assertIn("仅触发 OCR 的样本", summary)
            self.assertIn("失败根因分布", summary)
            self.assertEqual(before, {path: sha(path) for path in files})

    def test_changed_original_is_rejected_without_writing_reports(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dataset = root / "data"
            dataset.mkdir()
            original = xml_invoice(number="26000000000000000001", amount="600.00")
            (dataset / "a.xml").write_bytes(original)
            manifest = root / "manifest.json"
            bench.init_manifest(dataset, manifest)
            data = json.loads(manifest.read_text(encoding="utf-8"))
            data["items"][0]["verified"] = True
            manifest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            (dataset / "a.xml").write_bytes(original + b"\n")
            output = root / "reports"

            with self.assertRaises(bench.UserError):
                bench.run_benchmark(dataset, manifest, output)

            self.assertFalse(output.exists())

    def test_redact_masks_company_and_tax_in_reports(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dataset = root / "data"
            dataset.mkdir()
            (dataset / "a.xml").write_bytes(xml_invoice(number="26000000000000000001", amount="600.00"))
            manifest = root / "manifest.json"
            bench.init_manifest(dataset, manifest)
            data = json.loads(manifest.read_text(encoding="utf-8"))
            data["items"][0]["verified"] = True
            manifest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

            bench.run_benchmark(dataset, manifest, root / "reports", redact=True)

            details = json.loads((root / "reports" / "details.json").read_text(encoding="utf-8"))
            buyer = details["samples"][0]["fields"]["expected"]["buyer_name"]
            tax_id = details["samples"][0]["fields"]["expected"]["buyer_tax_id"]
            self.assertNotIn("示例科技有限公司", buyer)
            self.assertIn("*", buyer)
            self.assertIn("*", tax_id)
            summary = (root / "reports" / "summary.md").read_text(encoding="utf-8")
            self.assertNotIn("示例科技有限公司", summary)

    def test_include_unverified_runs_smoke_but_excludes_accuracy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dataset = root / "data"
            dataset.mkdir()
            (dataset / "a.xml").write_bytes(xml_invoice(number="26000000000000000001", amount="600.00"))
            manifest = root / "manifest.json"
            bench.init_manifest(dataset, manifest)

            result = bench.run_benchmark(dataset, manifest, root / "reports", include_unverified=True)

            self.assertEqual(result["summary"]["counts"]["run"], 1)
            self.assertEqual(result["summary"]["counts"]["evaluated"], 0)
            self.assertIsNone(result["summary"]["document"]["full_pass_rate"])
            details = json.loads((root / "reports" / "details.json").read_text(encoding="utf-8"))
            self.assertFalse(details["samples"][0]["accuracy_evaluated"])


class AggregateTests(unittest.TestCase):
    def sample(self, name, tags, ok=True, format_group=".xml"):
        expected = {"number": "26000000000000000001", "code": "", "date": "2026-10-01",
                    "amount_cents": 60000, "buyer_name": "示例科技有限公司",
                    "buyer_tax_id": "91440300MA0000000X", "seller_name": "合成样本商户"}
        extracted = dict(expected) if ok else dict(expected, amount_cents=1)
        return {"file": name, "tags": list(tags), "verified": True, "accuracy_evaluated": True,
                "format_group": format_group, "fields": {"expected": expected, "extracted": extracted,
                                                          "raw": None, "reliable": None},
                "verification": {"passed": ok}, "failures": [],
                "timing_ms": {"total_ms": 100.0, "decode_render_ms": 10.0, "ocr_engine_ms": 50.0,
                              "line_recon_ms": 5.0, "regex_extract_ms": 10.0, "verify_ms": 5.0,
                              "ocr_infer_ms": 50.0},
                "ocr": {"engine_calls": 0, "cold_start_ms": 0.0, "first_inference_ms": None}}

    def test_weighted_stage_share_and_ocr_only_timing(self):
        samples = [
            {"timing_ms": {"total_ms": 100.0, "decode_render_ms": 10.0, "ocr_engine_ms": 50.0,
                           "line_recon_ms": 5.0, "regex_extract_ms": 10.0, "verify_ms": 5.0,
                           "ocr_infer_ms": 50.0},
             "ocr": {"engine_calls": 1, "cold_start_ms": 20.0, "first_inference_ms": 30.0}},
            {"timing_ms": {"total_ms": 900.0, "decode_render_ms": 100.0, "ocr_engine_ms": 700.0,
                           "line_recon_ms": 20.0, "regex_extract_ms": 50.0, "verify_ms": 30.0,
                           "ocr_infer_ms": 700.0},
             "ocr": {"engine_calls": 1, "cold_start_ms": 0.0, "first_inference_ms": 200.0}},
        ]
        timing = bench._timing_aggregate(samples)
        self.assertAlmostEqual(timing["stages"]["decode_render_ms"]["share"], 11.0)
        self.assertAlmostEqual(timing["stages"]["total_ms"]["share"], 100.0)
        ocr = timing["ocr_only"]
        self.assertEqual(ocr["samples"], 2)
        self.assertEqual(ocr["cold_start_ms"], 20.0)
        self.assertAlmostEqual(ocr["warm_total"]["p50"], 490.0)
        self.assertAlmostEqual(ocr["warm_total"]["p90"], 818.0)
        self.assertAlmostEqual(ocr["warm_total"]["mean"], 490.0)
        self.assertAlmostEqual(ocr["warm_total"]["max"], 900.0)
        self.assertAlmostEqual(ocr["warm_inference"]["p50"], 360.0)
        self.assertAlmostEqual(ocr["warm_inference"]["p90"], 632.0)
        self.assertAlmostEqual(ocr["warm_inference"]["mean"], 360.0)
        self.assertAlmostEqual(ocr["warm_inference"]["max"], 700.0)

    def test_group_counts_do_not_overwrite_overall_counts(self):
        samples = [self.sample("a.xml", ["clean", "shudian"], True, ".xml"),
                   self.sample("b.png", ["clean", "shudian"], True, "图片(.jpg/.png)"),
                   self.sample("c.png", ["clean", "low_res"], False, "图片(.jpg/.png)")]
        aggregate = bench._aggregate(samples)
        self.assertEqual(aggregate["document"]["full_pass"], 2)
        self.assertEqual(aggregate["document"]["required_pass"], 2)
        self.assertEqual(aggregate["document"]["verify_pass"], 2)
        self.assertEqual(aggregate["tags"]["clean"]["full_pass"], 2)
        self.assertEqual(aggregate["tags"]["low_res"]["full_pass"], 0)
        self.assertEqual(aggregate["formats"][".xml"]["full_pass"], 1)
        self.assertEqual(aggregate["formats"]["图片(.jpg/.png)"]["full_pass"], 1)


class DiagnosticsTests(unittest.TestCase):
    def test_diagnostics_text_and_sorted_boxes(self):
        trace = bench.Trace()
        trace.boxes = [
            bench.OcrBox("B", 0.9, left=10, top=20, height=5, right=30, bottom=25),
            bench.OcrBox("A", 0.8, left=5, top=10, height=5, right=20, bottom=15),
        ]
        diagnostics = bench._diagnostics(trace, "raw", "reliable", limit=3)
        self.assertEqual([box["text"] for box in diagnostics["ocr_boxes"]], ["A", "B"])
        self.assertEqual(diagnostics["ocr_boxes"][0]["bbox"], [5.0, 10.0, 20.0, 15.0])
        self.assertEqual(diagnostics["raw_text"], "raw")
        self.assertFalse(diagnostics["raw_text_truncated"])

    def test_redact_applies_to_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dataset = root / "data"
            dataset.mkdir()
            (dataset / "a.xml").write_bytes(xml_invoice(number="26000000000000000001", amount="600.00"))
            manifest = root / "manifest.json"
            bench.init_manifest(dataset, manifest)
            data = json.loads(manifest.read_text(encoding="utf-8"))
            data["items"][0]["verified"] = True
            data["items"][0]["expected"]["amount_cents"] = 1
            manifest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

            bench.run_benchmark(dataset, manifest, root / "reports", redact=True)

            details = json.loads((root / "reports" / "details.json").read_text(encoding="utf-8"))
            sample = details["samples"][0]
            self.assertIsNotNone(sample["diagnostics"])
            self.assertNotIn("示例科技有限公司", sample["diagnostics"]["raw_text"])
            self.assertIn("*", sample["diagnostics"]["raw_text"])
            self.assertNotIn("示例科技有限公司", sample["diagnostics"]["reliable_text"])


class PaddleImportTests(unittest.TestCase):
    def test_import_maps_linking_and_marks_incomplete_unverified(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "zzsfp"
            source.mkdir()
            Image.new("RGB", (40, 20), "white").save(source / "complete.png")
            Image.new("RGB", (40, 20), "white").save(source / "incomplete.png")

            def question(text, number, linked):
                return {"transcription": text, "label": "question", "id": number,
                        "linking": [{"id": linked}]}

            def answer(text, number, linked=None):
                return {"transcription": text, "label": "answer", "id": number,
                        "linking": [{"id": linked}] if linked else []}

            complete = [
                question("发票号码", 1, 2), answer("26442000000012345678", 2),
                question("开票日期", 3, 4), answer("2026年10月01日", 4),
                question("价税合计（小写）", 5, 6), answer("￥1,234.56", 6),
                question("购买方名称", 7, 8), answer("示例科技有限公司", 8),
                question("购买方纳税人识别号", 9, 10), answer("91440300MA0000000X", 10),
                {"transcription": "销售方名称", "label": "question", "id": 11, "linking": []},
                answer("合成样本商户", 12, linked=11),
            ]
            incomplete = [question("发票号码", 1, 2), answer("26442000000098765432", 2)]
            (source / "train.json").write_text(
                "complete.png\t" + json.dumps(complete, ensure_ascii=False) + "\n", encoding="utf-8")
            (source / "val.json").write_text(
                "incomplete.png\t" + json.dumps(incomplete, ensure_ascii=False) + "\n", encoding="utf-8")
            manifest = root / "manifest.json"

            stats = bench.import_paddle_zzsfp(source, manifest)

            self.assertEqual(stats["created"], 2)
            data = json.loads(manifest.read_text(encoding="utf-8"))
            items = {item["file"]: item for item in data["items"]}
            complete_item = items["complete.png"]
            self.assertTrue(complete_item["verified"])
            self.assertEqual(complete_item["expected"]["number"], "26442000000012345678")
            self.assertEqual(complete_item["expected"]["date"], "2026-10-01")
            self.assertEqual(complete_item["expected"]["amount_cents"], 123456)
            self.assertEqual(complete_item["expected"]["buyer_name"], "示例科技有限公司")
            self.assertEqual(complete_item["expected"]["seller_name"], "合成样本商户")
            self.assertEqual(complete_item["tags"], ["zzsfp", "train"])
            self.assertFalse(items["incomplete.png"]["verified"])


class WorkspaceExportTests(unittest.TestCase):
    def test_export_reads_workspace_without_writing_and_tags_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            database = workspace / ".invoice-workbench"
            objects = database / "objects"
            objects.mkdir(parents=True)
            payloads = {}
            invoices = []
            for index, (mode, amount) in enumerate((("auto", 60000), ("manual", 40250)), 1):
                payload = b"\x89PNG\r\n\x1a\n" + bytes([index]) * 40
                digest = bench._sha256_bytes(payload)
                objects.joinpath(f"{digest}.png").write_bytes(payload)
                payloads[digest] = payload
                invoices.append({
                    "id": f"inv{index}", "number": f"2600000000000000000{index}", "code": "",
                    "date": "2026-10-01", "amount_cents": amount, "buyer_name": "示例科技有限公司",
                    "buyer_tax_id": "91440300MA0000000X", "seller_name": "合成样本商户",
                    "verification": {"passed": True, "mode": mode},
                    "files": [{"id": f"file{index}", "name": f"invoice{index}.png",
                               "path": f"objects/{digest}.png", "hash": digest, "size": len(payload)}],
                })
            failed = dict(invoices[0], id="failed", number="26000000000000000003",
                          verification={"passed": False, "mode": "none"})
            multi = dict(invoices[0], id="multi", number="26000000000000000004",
                         files=[dict(invoices[0]["files"][0]), dict(invoices[0]["files"][0])])
            index = {"schema": 6, "revision": 1, "company": {"name": "", "tax_id": ""},
                     "invoices": invoices + [failed, multi], "batches": [], "import_runs": []}
            index_path = database / "invoices.json"
            index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
            before_index = index_path.read_bytes()

            output = root / "exported"
            stats = bench.export_from_workspace(workspace, output)

            self.assertEqual(stats["exported"], 2)
            manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(len(manifest["items"]), 2)
            self.assertTrue(all(item["verified"] for item in manifest["items"]))
            self.assertEqual(sorted(tag for item in manifest["items"] for tag in item["tags"]),
                             ["mode_auto", "mode_manual"])
            for item in manifest["items"]:
                copied = output / item["file"]
                self.assertTrue(copied.is_file())
                self.assertEqual(bench._sha256_path(copied), item["sha256"])
            self.assertEqual(index_path.read_bytes(), before_index)
            for digest, payload in payloads.items():
                self.assertEqual((objects / f"{digest}.png").read_bytes(), payload)

            direct = root / "direct"
            self.assertEqual(bench.export_from_workspace(database, direct)["exported"], 2)


class GeneratorTests(unittest.TestCase):
    def test_generator_writes_30_verified_samples_with_tags_and_pdf_text_layers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "one"
            stats = synth.generate_benchmark_samples(output)

            self.assertEqual(stats["samples"], 30)
            manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["version"], 1)
            self.assertEqual(len(manifest["items"]), 30)
            tags = {}
            for item in manifest["items"]:
                self.assertTrue(item["verified"])
                self.assertTrue((output / item["file"]).is_file())
                self.assertEqual(bench._sha256_path(output / item["file"]), item["sha256"])
                for tag in item["tags"]:
                    tags[tag] = tags.get(tag, 0) + 1
                expected = item["expected"]
                self.assertTrue(expected["number"])
                self.assertTrue(expected["date"])
                self.assertGreater(expected["amount_cents"], 0)
                self.assertTrue(expected["buyer_name"])
                if len(expected["number"]) == 8:
                    self.assertIn(len(expected["code"]), (10, 12))
                self.assertTrue(18 <= len(expected["buyer_name"]) <= 24)
                self.assertTrue(18 <= len(expected["seller_name"]) <= 24)
                self.assertEqual(len(expected["buyer_tax_id"]), 18)
                if "low_res" in item["tags"]:
                    with Image.open(output / item["file"]) as image:
                        self.assertTrue(960 <= image.width <= 1100)
            self.assertEqual(tags["shudian"], 23)
            self.assertEqual(tags["vat_legacy"], 7)
            self.assertEqual(tags["scanned_pdf"], 4)
            self.assertEqual(tags["vector_pdf"], 2)
            self.assertEqual(tags["low_res"], 3)
            self.assertEqual(tags["blur"], 2)

            from pypdf import PdfReader
            for item in manifest["items"]:
                path = output / item["file"]
                if path.suffix.lower() == ".pdf":
                    text = PdfReader(str(path)).pages[0].extract_text() or ""
                    if "scanned_pdf" in item["tags"]:
                        self.assertEqual(text, "")
                    else:
                        self.assertIn("发票号码", text)

            second = root / "two"
            synth.generate_benchmark_samples(second)
            again = json.loads((second / "manifest.json").read_text(encoding="utf-8"))
            signature = [(item["file"], item["tags"], item["expected"]) for item in manifest["items"]]
            self.assertEqual(signature, [(item["file"], item["tags"], item["expected"]) for item in again["items"]])
            self.assertEqual([item["sha256"] for item in manifest["items"]],
                             [item["sha256"] for item in again["items"]])


class RedactionCompletenessTests(unittest.TestCase):
    def test_scrub_removes_numbers_tax_ids_and_compat_company_names(self):
        raw = ("⼴州市三元" + chr(0x2EE8) + "当劳" + chr(0x2EDD) + "品有限公司 "
               "26914534165382896655 91440300MA0000000X 下载次数：1")
        cleaned = bench._scrub_text(raw)
        self.assertNotRegex(cleaned, r"\d{8,}")
        self.assertNotIn("有限公司", cleaned)
        self.assertNotIn("91440300MA0000000X", cleaned)

    def test_redacted_reports_have_no_residual_plaintext(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dataset = root / "data"
            dataset.mkdir()
            (dataset / "26000000000000000001-示例科技有限公司.xml").write_bytes(
                xml_invoice(number="26000000000000000001", amount="600.00"))
            manifest = root / "manifest.json"
            bench.init_manifest(dataset, manifest)
            data = json.loads(manifest.read_text(encoding="utf-8"))
            data["items"][0]["verified"] = True
            data["items"][0]["expected"]["amount_cents"] = 1
            manifest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

            bench.run_benchmark(dataset, manifest, root / "reports", redact=True)

            details_text = (root / "reports" / "details.json").read_text(encoding="utf-8")
            summary_text = (root / "reports" / "summary.md").read_text(encoding="utf-8")
            details = json.loads(details_text)
            for text in (details_text, summary_text):
                self.assertNotRegex(text, r"(?<!\d)\d{20}(?!\d)")
                self.assertNotIn("示例科技有限公司", text)
            self.assertEqual(details["samples"][0]["file"], "0001_<已脱敏>.xml")
            self.assertNotIn("26000000000000000001-示例科技有限公司", details_text)


class ExpectedVerificationTests(unittest.TestCase):
    def test_expected_verify_reports_record_against_original(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dataset = root / "data"
            dataset.mkdir()
            payload = ('<Invoice><InvoiceNumber>26000000000000000001</InvoiceNumber>'
                       '<IssueDate>2026-10-01</IssueDate>'
                       '<BuyerInformation><BuyerName>Example Buyer</BuyerName></BuyerInformation>'
                       '<SellerName>Seller</SellerName><TotalWithTax>600.00</TotalWithTax></Invoice>')
            (dataset / "a.xml").write_bytes(payload.encode("utf-8"))
            manifest = root / "manifest.json"
            bench.init_manifest(dataset, manifest)
            data = json.loads(manifest.read_text(encoding="utf-8"))
            data["items"][0]["verified"] = True
            data["items"][0]["expected"]["buyer_tax_id"] = "91440300MA0000000X"
            manifest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

            result = bench.run_benchmark(dataset, manifest, root / "reports")

            document = result["summary"]["document"]
            self.assertEqual(document["verify_pass"], 1)
            self.assertEqual(document["expected_verify_pass"], 0)
            details = json.loads((root / "reports" / "details.json").read_text(encoding="utf-8"))
            self.assertTrue(details["samples"][0]["verification"]["passed"])
            self.assertFalse(details["samples"][0]["expected_verification"]["passed"])
            summary = (root / "reports" / "summary.md").read_text(encoding="utf-8")
            self.assertIn("真值记录 vs 原件", summary)

if __name__ == "__main__":
    unittest.main()
