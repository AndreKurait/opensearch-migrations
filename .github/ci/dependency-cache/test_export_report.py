"""Exercise the untrusted report boundary used by the host uploaders."""

import copy
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("export_report", Path(__file__).with_name("export_report.py"))
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class ExportReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.output = self.root / "output"
        self.output.mkdir()
        self.source = self.root / "candidate"
        self.source.mkdir()
        self.sarif = {
            "version": "2.1.0",
            "runs": [{
                "tool": {"driver": {"name": "CodeQL", "rules": [{"id": "java/example"}]}},
                "originalUriBaseIds": {"%SRCROOT%": {"uri": "file:///work/source/"}},
                "results": [{"ruleId": "java/example", "message": {"text": "Keep this finding"}}],
            }],
        }

    def write_sarif(self, value=None):
        report = self.output / "java.sarif"
        report.write_text(json.dumps(value if value is not None else self.sarif))
        return report

    def test_rebase_preserves_findings_and_rules(self):
        report = self.write_sarif()
        MODULE.validate_report(self.output, report.name, self.source)
        result = json.loads(report.read_text())
        self.assertEqual(result["runs"][0]["results"], self.sarif["runs"][0]["results"])
        self.assertEqual(result["runs"][0]["tool"], self.sarif["runs"][0]["tool"])
        self.assertEqual(result["runs"][0]["originalUriBaseIds"]["%SRCROOT%"]["uri"],
                         self.source.as_uri() + "/")

    def test_coverage_bytes_are_not_changed(self):
        report = self.output / "coverage.xml"
        report.write_bytes(b"<coverage/>")
        MODULE.validate_report(self.output, report.name, self.source)
        self.assertEqual(report.read_bytes(), b"<coverage/>")

    def test_symlink_cannot_upload_another_host_file(self):
        secret = self.root / "private"
        secret.write_text("private")
        (self.output / "coverage.xml").symlink_to(secret)
        with self.assertRaisesRegex(ValueError, "Invalid isolated report"):
            MODULE.validate_report(self.output, "coverage.xml", self.source)

    def test_hard_link_cannot_upload_another_host_file(self):
        secret = self.root / "private"
        secret.write_text("private")
        os.link(secret, self.output / "coverage.xml")
        with self.assertRaisesRegex(ValueError, "Invalid isolated report"):
            MODULE.validate_report(self.output, "coverage.xml", self.source)

    def test_extra_output_is_rejected(self):
        self.write_sarif()
        (self.output / "extra").write_text("extra")
        with self.assertRaisesRegex(ValueError, "Unexpected contents"):
            MODULE.validate_report(self.output, "java.sarif", self.source)

    def test_empty_query_suite_is_rejected(self):
        value = copy.deepcopy(self.sarif)
        value["runs"][0]["tool"]["driver"]["rules"] = []
        self.write_sarif(value)
        with self.assertRaisesRegex(ValueError, "no query rules"):
            MODULE.validate_report(self.output, "java.sarif", self.source)

    def test_an_unexpected_root_is_not_relabelled_as_repository_code(self):
        value = copy.deepcopy(self.sarif)
        value["runs"][0]["originalUriBaseIds"]["%SRCROOT%"]["uri"] = "file:///etc/"
        self.write_sarif(value)
        with self.assertRaisesRegex(ValueError, "Unexpected CodeQL guest source root"):
            MODULE.validate_report(self.output, "java.sarif", self.source)

    def test_empty_and_oversized_reports_are_rejected(self):
        report = self.output / "coverage.xml"
        for size in (0, 32 * 1024**2 + 1):
            with self.subTest(size=size):
                with report.open("wb") as file:
                    file.truncate(size)
                with self.assertRaisesRegex(ValueError, "Invalid isolated report"):
                    MODULE.validate_report(self.output, report.name, self.source)


if __name__ == "__main__":
    unittest.main()
