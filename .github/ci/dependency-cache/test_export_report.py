"""Exercise the untrusted report boundary used by the host uploaders."""

import copy
import importlib.util
import json
import os
import subprocess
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
        subprocess.run(["git", "init", "--quiet", str(self.source)], check=True)
        (self.source / "Example.java").write_text("class Example {}")
        subprocess.run(["git", "-C", str(self.source), "add", "Example.java"], check=True)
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

    def test_no_findings_without_optional_uri_bases_is_valid(self):
        value = copy.deepcopy(self.sarif)
        value["runs"][0].pop("originalUriBaseIds")
        value["runs"][0]["results"] = []
        report = self.write_sarif(value)
        MODULE.validate_report(self.output, report.name, self.source)
        result = json.loads(report.read_text())["runs"][0]
        self.assertEqual(result["results"], [])
        self.assertEqual(result["tool"], value["runs"][0]["tool"])
        self.assertEqual(result["originalUriBaseIds"]["%SRCROOT%"]["uri"],
                         self.source.as_uri() + "/")

    def test_absolute_guest_locations_without_uri_bases_are_valid(self):
        value = self.with_location("file:///work/source/Example.java")
        value["runs"][0].pop("originalUriBaseIds")
        report = self.write_sarif(value)
        MODULE.validate_report(self.output, report.name, self.source)
        result = json.loads(report.read_text())["runs"][0]
        self.assertEqual(result["results"][0]["message"], value["runs"][0]["results"][0]["message"])
        self.assertEqual(result["results"][0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"],
                         (self.source / "Example.java").as_uri())

    def test_missing_uri_bases_does_not_allow_source_traversal(self):
        value = self.with_location("../private")
        value["runs"][0].pop("originalUriBaseIds")
        self.write_sarif(value)
        with self.assertRaisesRegex(ValueError, "traverses outside"):
            MODULE.validate_report(self.output, "java.sarif", self.source)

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

    def with_location(self, uri):
        value = copy.deepcopy(self.sarif)
        value["runs"][0]["results"][0]["locations"] = [{
            "physicalLocation": {"artifactLocation": {"uri": uri, "uriBaseId": "%SRCROOT%"}},
        }]
        return value

    def test_repository_locations_are_preserved(self):
        value = self.with_location("Example.java")
        report = self.write_sarif(value)
        MODULE.validate_report(self.output, report.name, self.source)
        self.assertEqual(json.loads(report.read_text())["runs"][0]["results"], value["runs"][0]["results"])

    def test_source_traversal_and_encoded_traversal_are_rejected(self):
        for uri in ("../private", "%2e%2e/private", "folder/../../private", r"..\private"):
            with self.subTest(uri=uri):
                self.write_sarif(self.with_location(uri))
                with self.assertRaises(ValueError):
                    MODULE.validate_report(self.output, "java.sarif", self.source)

    def test_symlink_source_cannot_target_private_host_content(self):
        private = self.root / "private"
        private.write_text("private")
        (self.source / "escape.java").symlink_to(private)
        subprocess.run(["git", "-C", str(self.source), "add", "escape.java"], check=True)
        self.write_sarif(self.with_location("escape.java"))
        with self.assertRaisesRegex(ValueError, "outside the checkout"):
            MODULE.validate_report(self.output, "java.sarif", self.source)

    def test_untracked_host_files_are_not_fingerprinted(self):
        (self.source / "private.java").write_text("private")
        self.write_sarif(self.with_location("private.java"))
        with self.assertRaisesRegex(ValueError, "untracked host content"):
            MODULE.validate_report(self.output, "java.sarif", self.source)

    def test_absolute_guest_sources_are_mapped_to_the_checkout(self):
        report = self.write_sarif(self.with_location("file:///work/source/Example.java"))
        MODULE.validate_report(self.output, report.name, self.source)
        location = json.loads(report.read_text())["runs"][0]["results"][0]["locations"][0]
        self.assertEqual(location["physicalLocation"]["artifactLocation"]["uri"],
                         (self.source / "Example.java").as_uri())

    def test_indexed_source_locations_cannot_bypass_validation(self):
        value = self.with_location("Example.java")
        value["runs"][0]["artifacts"] = [{"location": {"uri": "../private"}}]
        self.write_sarif(value)
        with self.assertRaises(ValueError):
            MODULE.validate_report(self.output, "java.sarif", self.source)

    def test_external_reference_metadata_is_not_removed(self):
        value = self.with_location("file:///home/worker/gradle/dependency.java")
        report = self.write_sarif(value)
        MODULE.validate_report(self.output, report.name, self.source)
        self.assertEqual(json.loads(report.read_text())["runs"][0]["results"], value["runs"][0]["results"])


if __name__ == "__main__":
    unittest.main()
