"""Validate isolated reports before host upload and map CodeQL's guest source root."""

import json
import stat
import sys
from pathlib import Path


def validate_report(directory, expected, source_root):
    directory = Path(directory)
    if expected not in {"coverage.xml", "lcov.info", "java.sarif"}:
        raise ValueError("Unsupported isolated report")
    if set(directory.iterdir()) != {directory / expected}:
        raise ValueError("Unexpected contents in isolated report output")
    report = directory / expected
    info = report.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= 32 * 1024**2:
        raise ValueError("Invalid isolated report")
    if expected != "java.sarif":
        return
    sarif = json.loads(report.read_text())
    runs = sarif.get("runs", [])
    if sarif.get("version") != "2.1.0" or not runs:
        raise ValueError("Expected a nonempty SARIF 2.1.0 report")
    rules = 0
    for run in runs:
        tool = run["tool"]
        if tool["driver"]["name"] != "CodeQL":
            raise ValueError("Expected CodeQL analysis")
        rules += len(tool["driver"].get("rules", []))
        rules += sum(len(extension.get("rules", [])) for extension in tool.get("extensions", []))
        root = run["originalUriBaseIds"]["%SRCROOT%"]
        if root["uri"].rstrip("/") != "file:///work/source":
            raise ValueError("Unexpected CodeQL guest source root")
        root["uri"] = Path(source_root).resolve().as_uri() + "/"
    if not rules:
        raise ValueError("CodeQL report contains no query rules")
    report.write_text(json.dumps(sarif))
    print(f"Validated CodeQL report with {rules} query rules")


if __name__ == "__main__":
    validate_report(*sys.argv[1:])
