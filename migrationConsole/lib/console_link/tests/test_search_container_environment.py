import pytest

from subprocess import CompletedProcess

from tests.search_containers import Version, _environment_by_version, _ensure_custom_image_available


@pytest.mark.parametrize(
    "version",
    [
        Version("OPENSEARCH", 1, 3, 16),
        Version("OPENSEARCH", 2, 19, 1),
    ],
)
def test_opensearch_environment_disables_performance_analyzer(version):
    assert _environment_by_version(version)["DISABLE_PERFORMANCE_ANALYZER_AGENT_CLI"] == "true"


@pytest.mark.parametrize("broker", ["", "172.17.0.1:39193"])
def test_missing_custom_image_build_uses_configured_ci_builder(monkeypatch, tmp_path, broker):
    (tmp_path / "gradlew").touch()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CI_DEPENDENCY_REGISTRY_ENDPOINT", broker)
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return CompletedProcess(command, 1 if command[:3] == ["docker", "image", "inspect"] else 0)

    monkeypatch.setattr("tests.search_containers.subprocess.run", run)
    _ensure_custom_image_available("custom-elasticsearch:6.8.23")
    command, options = calls[1]
    assert options["cwd"] == str(tmp_path)
    assert command[-1] == ":custom-es-images:buildImage_es_6_8"
    if broker:
        assert command[:2] == ["bash", str(tmp_path / ".github/scripts/build-custom-es-images.sh")]
    else:
        assert command[0] == str(tmp_path / "gradlew")


def test_existing_custom_image_does_not_start_builder(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return CompletedProcess(command, 0)

    monkeypatch.setattr("tests.search_containers.subprocess.run", run)
    _ensure_custom_image_available("custom-elasticsearch:6.8.23")
    assert calls == [["docker", "image", "inspect", "custom-elasticsearch:6.8.23"]]
