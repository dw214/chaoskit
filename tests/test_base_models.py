"""Selector scope and common CRD contract. These tests never contact Kubernetes."""

import pytest
from pydantic import ValidationError

from chaos_sdk import AmbiguousSelectorError, ChaosMode, ChaosSelector, PodChaos
from chaos_sdk.config import ChaosSettings
from chaos_sdk.models import BaseChaos


@pytest.fixture
def selector():
    return ChaosSelector.from_pods("workloads", ["worker-0", "worker-1"])


def test_caller_can_change_mode_and_use_a_separate_resource_namespace(selector):
    experiment = PodChaos.pod_failure(selector, name="runner-stop-test", duration="24h")
    experiment.mode = ChaosMode.ALL
    crd = experiment.to_crd()
    assert crd["kind"] == "PodChaos"
    assert crd["metadata"]["name"] == "runner-stop-test"
    assert crd["metadata"]["namespace"] == "default"
    assert crd["spec"]["mode"] == "all"
    assert crd["spec"]["selector"] == {
        "namespaces": ["workloads"],
        "pods": {"workloads": ["worker-0", "worker-1"]},
    }
    crd["spec"]["selector"]["pods"]["workloads"].clear()
    assert experiment.selector.pods["workloads"] == ["worker-0", "worker-1"]


def test_selector_round_trip_uses_chaos_mesh_field_names():
    raw = {
        "namespaces": ["test"],
        "nodes": ["node-1.internal"],
        "nodeSelectors": {"kubernetes.io/os": "linux"},
        "labelSelectors": {"test/app": "redis", "marker": ""},
        "expressionSelectors": [
            {"key": "env", "operator": "In", "values": ["qa", "dev"]},
            {"key": "do-not-touch", "operator": "DoesNotExist"},
        ],
        "annotationSelectors": {"test/raw": "arbitrary annotation"},
        "podPhaseSelectors": ["Running", "Pending"],
        "fieldSelectors": {"metadata.name": "redis"},
    }
    selector = ChaosSelector.model_validate(raw)
    assert selector.label_selectors == {"test/app": "redis", "marker": ""}
    assert selector.to_crd_dict() == raw
    assert ChaosSelector(namespaces=["test"]).to_crd_dict() == {"namespaces": ["test"]}


def test_model_dump_round_trip_preserves_scope_without_explicit_empty_filters(selector):
    experiment = PodChaos.pod_failure(selector)
    assert PodChaos.model_validate(experiment.model_dump()).to_crd() == experiment.to_crd()
    assert (
        PodChaos.model_validate_json(experiment.model_dump_json()).to_crd() == experiment.to_crd()
    )


def test_label_factory_defaults_to_the_resource_namespace():
    selector = ChaosSelector.from_labels({"team": "sdk"})
    assert selector.to_crd_dict() == {"labelSelectors": {"team": "sdk"}}
    assert ChaosSelector.from_labels({"team": "sdk"}, []) == selector
    assert "team=sdk" in str(selector)
    assert "test" in str(ChaosSelector.from_pods("test", ["api"]))
    assert str(ChaosSelector(nodes=["node-1"]))


@pytest.mark.parametrize(
    "extra",
    [
        {"label_selectors": {"app": "web"}},
        {"namespaces": ["other"]},
        {"annotation_selectors": {"test": "yes"}},
        {"field_selectors": {"metadata.name": "api"}},
        {"node_selectors": {"zone": "a"}},
        {"nodes": ["node-1"]},
        {"pod_phase_selectors": ["Running"]},
        {"expression_selectors": [{"key": "test", "operator": "Exists"}]},
    ],
)
def test_reject_filters_that_chaos_mesh_ignores_for_explicit_pods(extra):
    with pytest.raises(AmbiguousSelectorError):
        ChaosSelector(pods={"test": ["web"]}, **extra)


def test_empty_or_misspelled_filter_cannot_become_namespace_wide():
    with pytest.raises(AmbiguousSelectorError):
        ChaosSelector()
    with pytest.raises(AmbiguousSelectorError):
        ChaosSelector.from_labels({}, namespaces=["test"])
    with pytest.raises((AmbiguousSelectorError, ValidationError)):
        ChaosSelector.from_pods("test", [])
    with pytest.raises(ValidationError):
        ChaosSelector(namespaces=["test"], label_selector={"app": "web"})
    with pytest.raises(ValidationError):
        ChaosSelector.from_labels({"team": "sdk"}, namespaces="")
    with pytest.raises(ValidationError):
        PodChaos.pod_failure(ChaosSelector(namespaces=["test"]), duraton="5m")


def test_repeated_targets_cannot_be_counted_twice():
    with pytest.raises(AmbiguousSelectorError):
        ChaosSelector(namespaces=["test", "test"])
    with pytest.raises(AmbiguousSelectorError):
        ChaosSelector.from_pods("test", ["worker-0", "worker-0"])
    pods = {"test": ["worker-0"], "test-2": ["worker-0"]}
    assert ChaosSelector(pods=pods).to_crd_dict() == {"pods": pods}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"namespaces": [""]},
        {"namespaces": ["a" * 64]},
        {"pods": {"invalid.name": ["ok"]}},
        {"pods": {"test": ["", "ok"]}},
        {"pods": {"test": ["not a pod"]}},
        {"nodes": ["-invalid"]},
        {"pod_phase_selectors": ["Ready"]},
        {"label_selectors": {"": "hello"}},
        {"label_selectors": {"a/b/c": "x"}},
        {"label_selectors": {"ok": "invalid value"}},
        {"field_selectors": {" ": "web"}},
        {"annotation_selectors": {"invalid/": "ok"}},
        {"expression_selectors": [{"key": "env", "operator": "In"}]},
        {"expression_selectors": [{"key": "env", "operator": "NotIn", "values": []}]},
        {"expression_selectors": [{"key": "env", "operator": "Exists", "values": ["a"]}]},
        {"expression_selectors": [{"key": "env", "operator": "Equals", "values": ["a"]}]},
        {"expression_selectors": [{"key": "", "operator": "Exists"}]},
    ],
)
def test_invalid_selectors(kwargs):
    with pytest.raises(ValidationError):
        ChaosSelector(**kwargs)


@pytest.mark.parametrize("field", ["pods", "label_selectors", "namespaces"])
def test_in_place_edits_cannot_silently_remove_a_filter(field):
    if field == "pods":
        selector = ChaosSelector.from_pods("test", ["web"])
    else:
        selector = ChaosSelector.from_labels({"app": "web"}, namespaces=["test"])
    experiment = PodChaos.pod_failure(selector)
    getattr(experiment.selector, field).clear()
    with pytest.raises((ValidationError, AmbiguousSelectorError)):
        experiment.to_crd()


def test_filter_populated_in_place_cannot_disappear_after_submission():
    selection = ChaosSelector(namespaces=["lab"])
    selection.pods["lab"] = ["server-0"]
    experiment = PodChaos.pod_kill(selection, mode="all")
    assert experiment.selector.model_dump(exclude_unset=True)["pods"] == {"lab": ["server-0"]}
    experiment.selector.pods.clear()
    with pytest.raises(AmbiguousSelectorError):
        experiment.to_crd()


def test_render_records_new_in_place_filters_without_affecting_other_experiments():
    selection = ChaosSelector(namespaces=["lab"])
    first = PodChaos.pod_kill(selection)
    second = PodChaos.pod_failure(selection)
    first.selector.label_selectors.update({"app": "web"})
    assert first.to_crd()["spec"]["selector"]["labelSelectors"] == {"app": "web"}
    first.selector.label_selectors.clear()
    with pytest.raises(AmbiguousSelectorError):
        first.to_crd()
    assert second.to_crd()["spec"]["selector"] == {"namespaces": ["lab"]}
    assert selection.to_crd_dict() == {"namespaces": ["lab"]}


def test_shared_selector_model_fields_are_independent():
    selection = ChaosSelector(namespaces=["lab"])
    first = PodChaos.pod_kill(selection)
    second = PodChaos.pod_failure(selection)
    first.selector.label_selectors = {"app": "web"}
    assert selection.to_crd_dict() == {"namespaces": ["lab"]}
    assert second.to_crd()["spec"]["selector"] == {"namespaces": ["lab"]}


def test_invalid_in_place_pod_name_reports_validation_error():
    selection = ChaosSelector.from_pods("test", ["worker-0"])
    selection.pods["test"].append({})
    with pytest.raises(ValidationError):
        selection.to_crd_dict()


@pytest.mark.parametrize("mode", ["fixed", "fixed-percent", "random-max-percent"])
@pytest.mark.parametrize("value", [None, "0", "-1", "1.2", "3e1", " 2 ", "\uff12", "2_3"])
def test_modes_require_positive_integer_strings(selector, mode, value):
    with pytest.raises(ValidationError):
        PodChaos.pod_failure(selector, mode=mode, value=value)


@pytest.mark.parametrize("mode", ["fixed-percent", "random-max-percent"])
def test_percentage_bounds(selector, mode):
    with pytest.raises(ValidationError):
        PodChaos.pod_failure(selector, mode=mode, value="101")
    for value in ["1", "100"]:
        experiment = PodChaos.pod_failure(selector, mode=mode, value=value)
        assert experiment.to_crd()["spec"]["value"] == value


def test_mode_all_cannot_silently_ignore_a_requested_limit(selector):
    with pytest.raises(ValidationError):
        PodChaos.pod_failure(selector, mode="all", value="1")
    experiment = PodChaos.pod_failure(selector, mode="fixed", value="1000")
    assert experiment.to_crd()["spec"]["value"] == "1000"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"name": ""},
        {"name": "Invalid-Name"},
        {"name": "invalid..name"},
        {"name": "name-"},
        {"name": "a" * 254},
        {"namespace": "invalid.ns"},
        {"namespace": "a" * 64},
        {"duration": "0s"},
        {"duration": "30s\n"},
    ],
)
def test_invalid_common_fields(selector, kwargs):
    with pytest.raises(ValidationError):
        PodChaos.pod_failure(selector, **kwargs)


def test_subclass_preserves_parent_resource_kind_and_generated_name(selector):
    class CustomExperiment(PodChaos):
        pass

    experiment = CustomExperiment.pod_failure(selector, duration="1m0.5s")
    crd = experiment.to_crd()
    assert crd["kind"] == "PodChaos"
    assert crd["metadata"]["name"] == experiment.name
    assert experiment.name.startswith("podchaos-")
    assert crd["spec"]["duration"] == "1m0.5s"


def test_extension_and_explicit_settings_do_not_change_global_defaults(selector):
    class CustomChaos(BaseChaos):
        def _build_action_spec(self):
            return {"action": "custom"}

    experiment = CustomChaos(selector=selector, remote_cluster="remote-qa")
    default = experiment.to_crd()
    settings = ChaosSettings(api_group="chaos.example.org", api_version="v1")
    crd = experiment.to_crd(settings=settings)
    assert crd["kind"] == "CustomChaos"
    assert crd["apiVersion"] == "chaos.example.org/v1"
    assert crd["spec"]["remoteCluster"] == "remote-qa"
    assert crd["spec"]["action"] == "custom"
    assert experiment.to_crd() == default
    assert experiment.name in str(experiment)


def test_custom_action_cannot_override_the_validated_target(selector):
    class UnsafeChaos(BaseChaos):
        def _build_action_spec(self):
            return {"action": "custom", "selector": {}, "mode": "all"}

    with pytest.raises(ValueError, match="selector"):
        UnsafeChaos(selector=selector).to_crd()
