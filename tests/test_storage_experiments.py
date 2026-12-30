"""Storage fault contracts and protection against accidentally broad injections."""

import pytest
from pydantic import ValidationError

from chaos_sdk.experiments.block_chaos import BlockChaos, BlockChaosAction, BlockDelayParams
from chaos_sdk.experiments.io_chaos import (
    IOAttrOverride,
    IOChaos,
    IOChaosAction,
    IOFileType,
    IOFilling,
    IOMethod,
    IOMistake,
    IOTimespec,
)
from chaos_sdk.models.selector import ChaosSelector


@pytest.fixture
def worker():
    return ChaosSelector.from_pods("test", ["worker-0"])


def test_io_latency_renders_explicit_mount_and_filters(worker):
    model = IOChaos.create_latency(
        worker,
        "/mnt/data",
        "1s25ms",
        container_names=["worker"],
        path="/mnt/data/**/*.log",
        methods=["read", IOMethod.WRITE],
        percent=1,
        remote_cluster="east",
        mode="fixed",
        value="1",
        duration="15s",
    )
    crd = model.to_crd()
    assert model.action is IOChaosAction.LATENCY
    assert crd["kind"] == "IOChaos"
    assert crd["spec"] == {
        "selector": worker.to_crd_dict(),
        "mode": "fixed",
        "value": "1",
        "action": "latency",
        "volumePath": "/mnt/data",
        "delay": "1s25ms",
        "containerNames": ["worker"],
        "path": "/mnt/data/**/*.log",
        "methods": ["READ", "WRITE"],
        "percent": 1,
        "remoteCluster": "east",
        "duration": "15s",
    }
    crd["spec"]["methods"].clear()
    assert model.to_crd()["spec"]["methods"] == ["READ", "WRITE"]


def test_io_errno_minimal_spec(worker):
    model = IOChaos.create_fault(worker, "/data", 5)
    assert model.action is IOChaosAction.FAULT
    assert model.to_crd()["spec"] == {
        "selector": worker.to_crd_dict(),
        "mode": "one",
        "duration": "30s",
        "action": "fault",
        "volumePath": "/data",
        "errno": 5,
    }


def test_attr_override_keeps_explicit_zero_fields(worker):
    attr = IOAttrOverride(
        ino=1,
        size=0,
        blocks=0,
        kind=IOFileType.REGULAR_FILE,
        perm=0o640,
        nlink=1,
        uid=0,
        gid=0,
        rdev=0,
        atime=IOTimespec(sec=0, nsec=0),
        mtime={"sec": 1, "nsec": 999999999},
        ctime={"sec": 2, "nsec": 0},
    )
    model = IOChaos.create_attr_override(worker, "/data", attr, percent=100, path="/data/f")
    spec = model.to_crd()["spec"]
    assert model.action is IOChaosAction.ATTR_OVERRIDE
    assert spec["action"] == "attrOverride"
    assert spec["attr"] == {
        "ino": 1,
        "size": 0,
        "blocks": 0,
        "kind": "regularFile",
        "perm": 416,
        "nlink": 1,
        "uid": 0,
        "gid": 0,
        "rdev": 0,
        "atime": {"sec": 0, "nsec": 0},
        "mtime": {"sec": 1, "nsec": 999999999},
        "ctime": {"sec": 2, "nsec": 0},
    }
    assert IOAttrOverride(size=0).model_dump(exclude_none=True) == {"size": 0}
    model.attr.mtime.nsec = 1_000_000_000
    with pytest.raises(ValidationError, match="nsec"):
        model.to_crd()


@pytest.mark.parametrize("filling", [IOFilling.ZERO, IOFilling.RANDOM])
def test_mistake_fields_revalidated_even_after_nested_edits(worker, filling):
    mistake = IOMistake(filling=filling, max_occurrences=1, max_length=32)
    model = IOChaos.create_mistake(worker, "/data", mistake, methods=["READ"])
    spec = model.to_crd()["spec"]
    assert model.action is IOChaosAction.MISTAKE
    assert spec["action"] == "mistake"
    assert spec["methods"] == ["READ"]
    assert spec["mistake"] == {"filling": filling.value, "maxOccurrences": 1, "maxLength": 32}
    model.methods.append("getattr")
    with pytest.raises(ValidationError, match="READ"):
        model.to_crd()
    model.methods.pop()
    model.mistake.max_length = 0
    with pytest.raises(ValidationError, match="max_length"):
        model.to_crd()


@pytest.mark.parametrize("method", ["read", "WRITE", IOMethod.READ])
def test_mistake_dictionary_input_is_snake_case(worker, method):
    model = IOChaos(
        selector=worker,
        volume_path="/data",
        action="mistake",
        mistake={"filling": "zero", "max_occurrences": 1, "max_length": 1},
        methods=[method],
    )
    assert model.to_crd()["spec"]["methods"] == [method.upper()]


@pytest.mark.parametrize("action", ["latency", "fault", "attrOverride", "mistake"])
def test_each_io_action_requires_its_own_payload(worker, action):
    with pytest.raises(ValidationError, match=action):
        IOChaos(selector=worker, volume_path="/data", action=action)
    with pytest.raises(ValidationError, match=action):
        IOChaos(selector=worker, volume_path="/data", action=action, delay="1s", errno=5)


@pytest.mark.parametrize(
    "params",
    [
        {"action": "unsupported"},
        {"action": "latency", "delay": "0ms"},
        {"action": "latency", "delay": "-1s"},
        {"action": "latency", "delay": "1day"},
        {"action": "fault", "errno": 0},
        {"action": "fault", "errno": -1},
        {"action": "fault", "errno": 2**31},
        {"action": "fault", "errno": True},
        {"action": "attrOverride", "attr": {}},
        {"action": "attrOverride", "attr": {"uid": None}},
        {"action": "attrOverride", "attr": {"size": 1}, "methods": ["GETATTR"]},
        {"action": "attrOverride", "attr": {"kind": "file"}},
        {"action": "attrOverride", "attr": {"perm": 2**16}},
        {"action": "attrOverride", "attr": {"nlink": -1}},
        {"action": "attrOverride", "attr": {"gid": 2**31}},
        {"action": "attrOverride", "attr": {"size": 2**63}},
        {"action": "attrOverride", "attr": {"atime": {"sec": -1, "nsec": 0}}},
        {"action": "attrOverride", "attr": {"ctime": {"sec": 1, "nsec": -1}}},
        {"action": "attrOverride", "attr": {"mtime": {"nsec": 0}}},
        {"action": "attrOverride", "attr": {"permission": 1}},
    ],
)
def test_invalid_io_payload(worker, params):
    with pytest.raises(ValidationError):
        IOChaos(selector=worker, volume_path="/data", **params)


@pytest.mark.parametrize(
    "change",
    [
        {"filling": "other"},
        {"max_length": 0},
        {"max_occurrences": -1},
        {"max_occurrences": 2**63},
        {"max_length": True},
        {"maxLength": 1},
    ],
)
def test_mistake_rejects_invalid_limits_and_field_names(change):
    params = {"filling": "random", "max_length": 2, "max_occurrences": 3}
    with pytest.raises(ValidationError):
        IOMistake(**{**params, **change})


@pytest.mark.parametrize("methods", [None, [], ["OPEN"], ["read", "STATFS"]])
def test_mistake_never_implicitly_widens_to_all_methods(worker, methods):
    with pytest.raises(ValidationError, match="methods"):
        IOChaos.create_mistake(
            worker,
            "/data",
            IOMistake(filling="zero", max_occurrences=1, max_length=1),
            methods=methods,
        )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"methods": []},
        {"methods": ["NOT_A_METHOD"]},
        {"methods": ["READ", "read"]},
        {"methods": [5]},
        {"methods": "WRITE"},
        {"percent": 0},
        {"percent": 101},
        {"percent": True},
        {"percent": 99.5},
        {"percent": -1},
        {"container_names": []},
        {"container_names": ["worker", "worker"]},
        {"container_names": ["BadName"]},
    ],
)
def test_invalid_filters_never_broaden_a_fault(worker, kwargs):
    with pytest.raises(ValidationError):
        IOChaos.create_fault(worker, "/data", 5, **kwargs)


@pytest.mark.parametrize(
    "mount", ["", "data", "////", "/mnt/../data", "/data\0", "/mnt/*", "/mnt/./data"]
)
def test_invalid_mount(worker, mount):
    with pytest.raises(ValidationError, match="volume_path"):
        IOChaos.create_fault(worker, mount, 1)


@pytest.mark.parametrize(
    "path",
    [
        "",
        "*",
        "/data-bak/file",
        "/data/../data/tmp",
        "/data/f\0",
        "/data/abc[",
        "/data/[]",
        "/data/[!]",
        "/data/a**",
        "/data/**b",
        "/data/***/x",
    ],
)
def test_invalid_path_never_disables_the_filter(worker, path):
    with pytest.raises(ValidationError, match="path"):
        IOChaos.create_fault(worker, "/data", 1, path=path)


@pytest.mark.parametrize("path", ["/data", "/data/**", "/data/**/p[!a-c]t?.bin", "/data/[]]"])
def test_supported_file_and_glob_paths(worker, path):
    model = IOChaos.create_fault(worker, "/data/", 1, path=path, methods=["ioctl"])
    spec = model.to_crd()["spec"]
    assert spec["path"] == path
    assert spec["methods"] == ["IOCTL"]


def test_block_delay_sends_defaults_required_by_controller(worker):
    model = BlockChaos.create_delay(worker, "scratch", "1s")
    crd = model.to_crd()
    assert crd["kind"] == "BlockChaos"
    assert model.action is BlockChaosAction.DELAY
    assert crd["spec"] == {
        "action": "delay",
        "mode": "one",
        "selector": worker.to_crd_dict(),
        "volumeName": "scratch",
        "duration": "30s",
        "delay": {"latency": "1s", "jitter": "0ms", "correlation": "0"},
    }


@pytest.mark.parametrize("correlation", ["0", "0.25", "1", "1.0"])
def test_block_delay_custom_parameters_and_revalidation(worker, correlation):
    model = BlockChaos.create_delay(
        worker,
        "test-pv",
        "2s500ms",
        jitter="2147483647ns",
        correlation=correlation,
        container_names=["worker"],
        duration=None,
        remote_cluster="remote",
    )
    spec = model.to_crd()["spec"]
    assert spec["delay"] == {
        "latency": "2s500ms",
        "jitter": "2147483647ns",
        "correlation": correlation,
    }
    assert spec["containerNames"] == ["worker"]
    assert spec["remoteCluster"] == "remote"
    assert "duration" not in spec
    model.delay.jitter = "3s"
    with pytest.raises(ValidationError, match="jitter"):
        model.to_crd()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"volume_name": ""},
        {"volume_name": "/mnt/data"},
        {"volume_name": "invalid.name"},
        {"volume_name": "a" * 64},
        {"action": "drop"},
        {"delay": None},
        {"delay": {}},
        {"delay": {"latency": "1s", "jiter": "20ms"}},
    ],
)
def test_invalid_block_selection_or_payload(worker, kwargs):
    options = {"action": "delay", "volume_name": "vol", "delay": {"latency": "1s"}}
    with pytest.raises(ValidationError):
        BlockChaos(selector=worker, **{**options, **kwargs})


@pytest.mark.parametrize(
    "change",
    [
        {"latency": "0s"},
        {"latency": "1day"},
        {"jitter": "-1ms"},
        {"jitter": "2s"},
        {"latency": "5s", "jitter": "2147483648ns"},
        {"correlation": "NaN"},
        {"correlation": "1.00000001"},
        {"correlation": "-0.01"},
        {"correlation": "10%"},
        {"correlation": 0.25},
    ],
)
def test_invalid_block_delay_parameters(change):
    with pytest.raises(ValidationError):
        BlockDelayParams(**{"latency": "1s", **change})
