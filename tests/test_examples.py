"""Documentation examples must be runnable with no credentials and no API calls."""

import json
import re
import runpy
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import chaos_sdk

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture
def run_example(monkeypatch):
    controller = MagicMock()
    scope = controller.return_value.__enter__.return_value
    scope.manager.dry_run.return_value = {"spec": {"action": "pod-kill"}}
    monkeypatch.setattr(chaos_sdk, "ChaosController", controller)
    monkeypatch.syspath_prepend(str(EXAMPLES))
    # Import the shared runner again so it sees this test's controller.
    monkeypatch.delitem(sys.modules, "_demo", raising=False)

    def invoke(name, *args):
        monkeypatch.setattr(sys, "argv", [name, *args])
        runpy.run_path(str(EXAMPLES / name), run_name="__main__")
        return controller

    return invoke


@pytest.mark.parametrize(
    "script,kind",
    [
        ("http_abort_example.py", "HTTPChaos"),
        ("network_delay_example.py", "NetworkChaos"),
        ("pod_kill_example.py", "PodChaos"),
    ],
)
def test_default_is_local_preview(run_example, capsys, script, kind):
    controller = run_example(script)
    controller.assert_not_called()
    payload = json.loads(capsys.readouterr().out)
    assert payload["kind"] == kind
    assert payload["metadata"]["namespace"] == "chaos-lab"
    assert payload["spec"]["selector"]["pods"] == {"chaos-lab": ["web-0"]}


def test_container_examples_only_render_local_manifests(run_example, capsys):
    controller = run_example("container_faults.py")
    controller.assert_not_called()
    examples = json.loads(capsys.readouterr().out)
    assert len(examples) == 6
    assert {doc["kind"] for doc in examples} == {
        "IOChaos",
        "StressChaos",
        "DNSChaos",
        "TimeChaos",
        "JVMChaos",
        "BlockChaos",
    }
    for example in examples:
        assert example["metadata"]["namespace"] == "chaos-lab"
        assert example["spec"]["selector"]["pods"] == {"chaos-lab": ["worker-0"]}
        assert example["spec"]["containerNames"] == ["worker"]
        assert example["spec"]["duration"] == "30s"


def test_no_implicit_context_when_applying(run_example):
    with pytest.raises(SystemExit) as error:
        run_example("pod_kill_example.py", "--apply")
    assert error.value.code == 2


@pytest.mark.parametrize("apply", [False, True])
def test_example_uses_explicit_cluster_and_single_pod(run_example, apply):
    controller = run_example(
        "pod_kill_example.py",
        "--namespace",
        "lab",
        "--pod",
        "server",
        "--kubeconfig",
        "other-cluster",
        *(["--apply"] if apply else []),
    )
    controller.assert_called_once_with(kubeconfig_path="other-cluster")
    scope = controller.return_value.__enter__.return_value
    (model,) = scope.manager.dry_run.call_args.args
    assert model.selector.pods == {"lab": ["server"]}
    assert model.namespace == "lab"
    if apply:
        scope.inject.assert_called_once_with(model, timeout=20)
    else:
        scope.inject.assert_not_called()


def test_readme_snippets_run_in_order_with_no_cluster(monkeypatch):
    from kubernetes import config

    controller = MagicMock()
    controller.return_value.__enter__.return_value.manager.dry_run.return_value = {"spec": {}}
    monkeypatch.setattr(chaos_sdk, "ChaosController", controller)
    monkeypatch.setattr(config, "new_client_from_config", MagicMock())
    monkeypatch.setenv("LAB_KUBECONFIG", "isolated-test")
    namespace = {}
    markdown = (EXAMPLES.parent / "README.md").read_text(encoding="utf-8")
    snippets = re.findall(r"```python\n(.*?)\n```", markdown, flags=re.DOTALL)
    for snippet in snippets:
        exec(compile(snippet, "README.md", "exec"), namespace)
    assert controller.call_count == 3
    assert namespace["delay"].to_crd()["spec"]["target"]["selector"]["pods"] == {
        "chaos-lab": ["server"]
    }


def test_fault_guide_builds_every_new_action_without_a_cluster(monkeypatch):
    document = EXAMPLES.parent / "docs" / "CONTAINER_FAULTS.zh-CN.md"
    controller = MagicMock()
    monkeypatch.setattr(chaos_sdk, "ChaosController", controller)
    variables = {}
    for snippet in re.findall(
        r"```python\n(.*?)\n```", document.read_text(encoding="utf-8"), re.DOTALL
    ):
        exec(compile(snippet, str(document), "exec"), variables)
    controller.assert_not_called()
    cases = variables["cases"]
    assert len(cases) == 20
    assert {obj.kind for obj in cases} == set(chaos_sdk.SUPPORTED_KINDS) - {
        "PodChaos",
        "NetworkChaos",
        "HTTPChaos",
    }
    for obj in cases:
        spec = obj.to_crd()["spec"]
        assert spec["duration"] == "30s"
        assert spec["containerNames"] == ["worker"]
