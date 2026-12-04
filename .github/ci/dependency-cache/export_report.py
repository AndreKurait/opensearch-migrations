"""Validate isolated reports before host upload and map CodeQL's guest source root."""

import json
import stat
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit


def artifact_locations(value):
    """Include indexed artifacts as well as primary, related and code-flow locations."""
    if isinstance(value, dict):
        if isinstance(value.get("artifactLocation"), dict):
            yield value["artifactLocation"]
        for key, child in value.items():
            if key == "artifacts" and isinstance(child, list):
                for artifact in child:
                    if isinstance(artifact, dict) and isinstance(artifact.get("location"), dict):
                        yield artifact["location"]
            yield from artifact_locations(child)
    elif isinstance(value, list):
        for child in value:
            yield from artifact_locations(child)


def validate_source_location(location, source_root, tracked):
    """Bound paths eligible for host fingerprinting; retain external reference metadata."""
    if "uri" not in location:
        return  # Indexed references are checked through the corresponding artifacts.
    uri = unquote(location["uri"], errors="strict")
    if "\\" in uri or any(ord(char) < 32 for char in uri):
        raise ValueError("Invalid CodeQL source URI")
    parsed = urlsplit(uri)
    if parsed.scheme != "file" and "://" in uri:
        return  # The pinned uploader does not open non-file URIs.
    if parsed.netloc or parsed.query or parsed.fragment or parsed.scheme not in {"", "file"}:
        raise ValueError("Invalid CodeQL file URI")
    path = Path(parsed.path)
    if ".." in path.parts:
        raise ValueError("CodeQL source URI traverses outside its source root")
    if path.is_absolute():
        if path.is_relative_to("/work/source"):
            relative = path.relative_to("/work/source")
            location["uri"] = (source_root / relative).as_uri()
        elif path.is_relative_to(source_root):
            raise ValueError("Unexpected host path in isolated CodeQL report")
        else:
            return  # Absolute external paths are ignored by the pinned host fingerprinter.
    else:
        relative = path
    target = (source_root / relative).resolve()
    if not target.is_relative_to(source_root):
        raise ValueError("CodeQL source URI resolves outside the checkout")
    if target.exists() and target.relative_to(source_root).as_posix() not in tracked:
        raise ValueError("CodeQL source URI refers to untracked host content")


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
    source_root = Path(source_root).resolve()
    tracked = set(subprocess.check_output(
        ["git", "-C", str(source_root), "ls-files", "--cached", "-z"],
    ).decode().rstrip("\0").split("\0"))
    rules = 0
    for run in runs:
        tool = run["tool"]
        if tool["driver"]["name"] != "CodeQL":
            raise ValueError("Expected CodeQL analysis")
        rules += len(tool["driver"].get("rules", []))
        rules += sum(len(extension.get("rules", [])) for extension in tool.get("extensions", []))
        # CodeQL omits the optional URI-base map when it has no relative
        # locations to encode (for example, a scan without findings).
        root = run.setdefault("originalUriBaseIds", {}).setdefault(
            "%SRCROOT%", {"uri": "file:///work/source/"},
        )
        if root["uri"].rstrip("/") != "file:///work/source":
            raise ValueError("Unexpected CodeQL guest source root")
        for location in artifact_locations(run):
            validate_source_location(location, source_root, tracked)
        root["uri"] = source_root.as_uri() + "/"
    if not rules:
        raise ValueError("CodeQL report contains no query rules")
    report.write_text(json.dumps(sarif))
    print(f"Validated CodeQL report with {rules} query rules")


if __name__ == "__main__":
    validate_report(*sys.argv[1:])
