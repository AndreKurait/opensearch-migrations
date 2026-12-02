import json
import os
from pathlib import Path
import re
import subprocess
import sys

import yaml


CLUSTER_WORKFLOWS = Path(__file__).resolve().parents[1].joinpath(
    "testWorkflows/clusterWorkflows.yaml"
)


def test_scheduled_and_matrix_jobs_build_only_their_source_image():
    selector = CLUSTER_WORKFLOWS.parents[4] / ".github/scripts/local-integ-matrix.py"

    def jobs(mode):
        return json.loads(subprocess.check_output([sys.executable, str(selector), "--mode", mode]))["include"]

    standard = jobs("standard")
    image_tasks = {row["source"]: row["testImageTask"] for row in standard}
    for mode in ("hourly", "solr", "matrix", "canary"):
        for row in jobs(mode):
            if row["source"] in image_tasks:
                assert row["testImageTask"] == image_tasks[row["source"]]
    assert len(jobs("hourly")) == 7
    assert len(jobs("solr")) == 2


def test_starved_opensearch_2_19_reuses_single_node_template():
    document = yaml.safe_load(CLUSTER_WORKFLOWS.read_text())
    templates = {
        template["name"]: template
        for template in document["spec"]["templates"]
    }

    base = templates["opensearch-2-19-single-node"]
    defaults = {
        parameter["name"]: parameter.get("default")
        for parameter in base["inputs"]["parameters"]
    }
    assert defaults["opensearch-config-extra"] == ""
    assert defaults["cpu"] == "2"
    assert defaults["memory"] == "4Gi"
    assert defaults["heap"] == "2g"
    script = base["container"]["args"][0]
    assert "{{inputs.parameters.opensearch-config-extra}}" in script
    assert script.count("{{inputs.parameters.cpu}}") == 2
    assert script.count("{{inputs.parameters.memory}}") == 2
    assert "-Xms{{inputs.parameters.heap}} -Xmx{{inputs.parameters.heap}}" in script

    starved = templates["opensearch-2-19-starved-single-node"]
    assert "container" not in starved
    deploy = starved["steps"][0][0]
    assert deploy["template"] == "opensearch-2-19-single-node"
    arguments = {
        parameter["name"]: parameter["value"]
        for parameter in deploy["arguments"]["parameters"]
    }
    assert arguments["cpu"] == "500m"
    assert arguments["memory"] == "2Gi"
    assert arguments["heap"] == "1g"
    assert arguments["opensearch-config-extra"].splitlines() == [
        "thread_pool.write.size: 1",
        "thread_pool.write.queue_size: 10",
    ]


def test_opensearch_3_plugin_installer_uses_configured_mirror(tmp_path):
    document = yaml.safe_load(CLUSTER_WORKFLOWS.read_text())
    chart = CLUSTER_WORKFLOWS.parents[4] / "deployment/k8s/charts/aggregates/migrationAssistantWithArgo"
    hook = (chart / "templates/migrationsResources.yaml").read_text()
    expression = re.search(r"'(.metadata.labels.app = \$app .*?else . end)'", hook, re.S)[1]
    binary = tmp_path / "bin"
    binary.mkdir()
    for name, content in {
        "cp": "#!/bin/sh\nexit 0\n",
        "opensearch-plugin": '#!/bin/sh\nprintf "%s\\n" "$*" >> "$PLUGIN_CALLS"\n',
    }.items():
        file = binary / name
        file.write_text(content)
        file.chmod(0o755)

    for mirror in ("", "http://dependency-mirror:8080"):
        args = ["jq"]
        for key, value in {"app": "ma", "version": "test", "managedBy": "ma", "dependencyMirror": mirror}.items():
            args += ["--arg", key, value]
        configured = json.loads(subprocess.check_output(args + [expression], input=json.dumps(document).encode()))
        template = next(t for t in configured["spec"]["templates"]
                        if t["name"] == "opensearch-3-1-create-statefulset")
        parameter = next(p for p in template["inputs"]["parameters"] if p["name"] == "dependency-mirror")
        manifest = template["resource"]["manifest"].replace(
            "{{inputs.parameters.dependency-mirror}}", parameter["default"]
        )
        pod = yaml.safe_load(manifest)["spec"]["template"]["spec"]
        installer = pod["initContainers"][0]
        environment = dict(os.environ, PATH=str(binary) + os.pathsep + os.environ["PATH"],
                           PLUGIN_CALLS=str(tmp_path / "calls"))
        environment.update({entry["name"]: entry["value"] for entry in installer["env"]})
        subprocess.run(["bash", "-c", installer["command"][-1]], cwd=tmp_path, env=environment, check=True)
        calls = (tmp_path / "calls").read_text().splitlines()
        (tmp_path / "calls").unlink()
        expected = [f"{mirror}/raw/opensearch/releases/plugins/{plugin}/3.1.0/{plugin}-3.1.0.zip"
                    if mirror else plugin for plugin in ("repository-s3", "repository-gcs")]
        assert calls == ["install --batch " + plugin for plugin in expected]


def test_elasticsearch_2_plugin_installer_uses_configured_mirror(tmp_path):
    document = yaml.safe_load(CLUSTER_WORKFLOWS.read_text())
    template = next(t for t in document["spec"]["templates"]
                    if t["name"] == "elasticsearch-2-4-single-node")
    source = template["container"]["args"][0]
    # Render the actual shell heredoc before interpreting its Kubernetes manifest.
    manifest = source.split("cat <<EOF | kubectl apply -f -\n", 1)[1].split("\nEOF", 1)[0]
    manifest = manifest.replace("{{inputs.parameters.image-registry-prefix}}", "test-registry/")
    plugin = tmp_path / "plugin"
    plugin.write_text('#!/bin/sh\nprintf "%s\\n" "$*" > "$PLUGIN_CALLS"\n')
    plugin.chmod(0o755)
    for mirror in ("", "http://dependency-mirror:8080"):
        environment = dict(os.environ, CLUSTER_NAME="test-es", NAMESPACE="ma",
                           DEPENDENCY_MIRROR=mirror, PLUGIN_CALLS=str(tmp_path / "calls"))
        rendered = subprocess.check_output(
            ["bash", "-c", "cat <<EOF\n" + manifest + "\nEOF\n"], env=environment, text=True)
        deployment = next(d for d in yaml.safe_load_all(rendered) if d["kind"] == "Deployment")
        installer = deployment["spec"]["template"]["spec"]["initContainers"][0]
        environment.update({entry["name"]: entry["value"] for entry in installer["env"]})
        command = installer["args"][0].replace("/usr/share/elasticsearch/bin/plugin", str(plugin))
        subprocess.run(["sh", "-c", command], env=environment, check=True)
        expected = (mirror + "/raw/elastic-legacy/elasticsearch/release/org/elasticsearch/plugin/"
                    "cloud-aws/2.4.6/cloud-aws-2.4.6.zip") if mirror else "cloud-aws"
        assert (tmp_path / "calls").read_text() == "install " + expected + "\n"
