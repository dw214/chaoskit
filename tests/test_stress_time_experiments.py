"""Wire format, validation and mutation checks for StressChaos and TimeChaos."""

import pytest
from pydantic import ValidationError

from chaos_sdk import (
    ChaosSelector,
    ClockID,
    CPUStressor,
    MemoryStressor,
    StressChaos,
    Stressors,
    TimeChaos,
)
from tests.integration.test_live_stress_time import MIB, _matches


@pytest.fixture
def worker():
    return ChaosSelector.from_pods("test-ns", ["worker-0"])


def test_cpu_factory_scopes_load_to_named_containers(worker):
    experiment = StressChaos.create_cpu(
        worker,
        workers=2,
        load=35,
        options=["--cpu-method", "sqrt"],
        container_names=["worker", "sidecar"],
        remote_cluster="east",
        mode="fixed",
        value="1",
    )
    crd = experiment.to_crd()
    assert crd["kind"] == "StressChaos"
    assert crd["spec"] == {
        "mode": "fixed",
        "value": "1",
        "selector": worker.to_crd_dict(),
        "remoteCluster": "east",
        "containerNames": ["worker", "sidecar"],
        "duration": "30s",
        "stressors": {"cpu": {"workers": 2, "load": 35, "options": ["--cpu-method", "sqrt"]}},
    }


def test_defaults_send_bounded_load_and_omit_newer_memory_fields(worker):
    cpu = StressChaos.create_cpu(worker).to_crd()["spec"]
    memory = StressChaos.create_memory(worker).to_crd()["spec"]
    assert cpu["stressors"] == {"cpu": {"workers": 1, "load": 50}}
    assert memory["stressors"] == {"memory": {"workers": 1, "size": "16MiB"}}
    assert cpu["duration"] == memory["duration"] == "30s"


def test_combined_factory_preserves_boundaries_and_uses_crd_spelling(worker):
    experiment = StressChaos.create_combined(
        worker,
        cpu=CPUStressor(workers=8192, load=0),
        memory=MemoryStressor(workers=2, size="10%", time="1.5s", oom_score_adj=-1000),
        duration="2m",
    )
    spec = experiment.to_crd()["spec"]
    assert spec["stressors"] == {
        "cpu": {"workers": 8192, "load": 0},
        "memory": {"workers": 2, "size": "10%", "time": "1.5s", "oomScoreAdj": -1000},
    }
    assert spec["duration"] == "2m"
    assert "stressngStressors" not in spec


@pytest.mark.parametrize(
    "size",
    ["1", "1024B", "0.5KiB", "10KB", "1.25MB", "128Mi", "1g", "2GiB", "1TiB", "1%", "100%"],
)
def test_memory_preserves_accepted_sizes_and_explicit_oom_score(worker, size):
    experiment = StressChaos.create_memory(worker, size=size, oom_score_adj=0)
    assert experiment.to_crd()["spec"]["stressors"] == {
        "memory": {"workers": 1, "size": size, "oomScoreAdj": 0},
    }


@pytest.mark.parametrize(
    "options",
    [
        ["--size=8MiB"],
        ["-size", "8MB", "--workers=2"],
        ["--size 10% --time 3s"],
        ["--client=false", "-size=8MB"],
        ["--client", "--size", "10%"],
    ],
)
def test_memory_options_may_supply_size(worker, options):
    experiment = StressChaos.create_memory(worker, size=None, options=options, time="2s")
    assert experiment.to_crd()["spec"]["stressors"] == {
        "memory": {"workers": 1, "time": "2s", "options": options}
    }


def test_direct_stressors_coerce_numeric_strings_but_do_not_add_cpu_load(worker):
    experiment = StressChaos(selector=worker, stressors={"cpu": {"workers": "2"}}, duration=None)
    spec = experiment.to_crd()["spec"]
    assert spec["stressors"] == {"cpu": {"workers": 2}}
    assert "duration" not in spec
    assert CPUStressor(load="100").load == 100
    assert MemoryStressor(size="1MB", oom_score_adj=1000).oom_score_adj == 1000


def test_raw_stress_ng_is_an_exclusive_wire_format(worker):
    command = "--cpu 1 --cpu-load 10 --timeout 5s"
    crd = StressChaos.create_raw(worker, command, duration="10s").to_crd()
    assert crd["spec"] == {
        "selector": worker.to_crd_dict(),
        "mode": "one",
        "duration": "10s",
        "stressngStressors": command,
    }


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"stressors": {}},
        {"stressors": {"memory": None, "cpu": None}},
        {"stressors": {"cpu": {"load": 101}}},
        {"stressors": {"cpu": {"load": -1}}},
        {"stressors": {"cpu": {"load": False}}},
        {"stressors": {"cpu": {"workers": 8193}}},
        {"stressors": {"cpu": {"workers": True}}},
        {"stressors": {"cpu": {"workers": 0}}},
        {"stressors": {"cpu": {"workers": 1.0}}},
        {"stressors": {"cpu": {"workers": -1}}},
        {"stressors": {"cpu": {"options": [""]}}},
        {"stressors": {"cpu": {"options": ["\x00"]}}},
        {"stressors": {"cpu": {"options": "--cpu-method sqrt"}}},
        {"stressors": {"cpu": {"workres": 2}}},
        {"stressors": {"cpu": {}}, "stressng_stressors": "--cpu 2"},
        {"stressng_stressors": ""},
        {"stressng_stressors": "  "},
        {"stressng_stressors": "--cpu 1\x00"},
    ],
)
def test_invalid_stressors_are_rejected(worker, payload):
    with pytest.raises(ValidationError):
        StressChaos(selector=worker, **payload)


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"size": ""},
        {"size": "1 MiB"},
        {"size": "1.5%"},
        {"size": "101%"},
        {"size": "-1%"},
        {"size": "0%"},
        {"size": "0MiB"},
        {"size": "0.01B"},
        {"size": "1MX"},
        {"size": "18446744073709551616"},
        {"size": "1MB", "workers": 0},
        {"size": "1MB", "workers": 8193},
        {"size": "1MB", "oom_score_adj": -1001},
        {"size": "1MB", "oom_score_adj": 1001},
        {"size": "1MB", "oom_score_adj": True},
        {"size": "1MB", "time": "0s"},
        {"size": "1MB", "time": "5minutes"},
        {"size": "1MB", "options": ["--size 10MB", "--size=0%"]},
        {"size": "1MB", "options": ["--size"]},
        {"size": "1MB", "options": ["--size 10 MB"]},
        {"size": "1MB", "options": ["--size", ""]},
        {"size": "1MB", "options": ["--invalid=2"]},
        {"size": "1MB", "options": ["--time=-5s"]},
        {"size": "1MB", "options": ["--workers 0"]},
        {"size": "1MB", "options": ["--workers=8193"]},
        {"size": "1MB", "options": ["--workers=1.5"]},
        {"size": "1MB", "options": ["--client=maybe"]},
    ],
)
def test_invalid_memory_limits_or_option_overrides_are_rejected(payload):
    with pytest.raises(ValidationError):
        MemoryStressor(**payload)


@pytest.mark.parametrize("missing", ["cpu", "memory"])
def test_combined_factory_requires_both_stressors(worker, missing):
    parameters = {"cpu": CPUStressor(), "memory": MemoryStressor(size="1MiB")}
    parameters[missing] = None
    with pytest.raises(ValueError):
        StressChaos.create_combined(worker, **parameters)


def test_stressors_are_revalidated_at_render_even_after_nested_edits(worker):
    experiment = StressChaos(
        selector=worker,
        stressors=Stressors(cpu=CPUStressor(load=15), memory=MemoryStressor(size="1MiB")),
    )
    experiment.stressors.cpu.load = 110
    with pytest.raises(ValidationError):
        experiment.to_crd()
    experiment.stressors.cpu.load = 20
    experiment.stressors.memory.options = ["--size=2MiB"]
    assert experiment.to_crd()["spec"]["stressors"]["cpu"]["load"] == 20
    experiment.stressors.memory.options.append("--size=0%")
    with pytest.raises(ValidationError):
        experiment.to_crd()


@pytest.mark.parametrize("offset", ["-10m100ns", "+1h30m", "0.5s", "-1ns", "1µs", "+3ms"])
def test_offset_preserves_sign_and_compound_units_and_defaults_to_realtime(worker, offset):
    crd = TimeChaos.create_offset(worker, offset).to_crd()
    assert crd["kind"] == "TimeChaos"
    assert crd["spec"] == {
        "selector": worker.to_crd_dict(),
        "mode": "one",
        "timeOffset": offset,
        "clockIds": ["CLOCK_REALTIME"],
        "duration": "30s",
    }


def test_time_selects_explicit_clocks_and_containers(worker):
    experiment = TimeChaos.create_offset(
        worker,
        "-5s",
        clock_ids=[ClockID.MONOTONIC, "CLOCK_BOOTTIME"],
        container_names=["worker"],
        duration="10s",
    )
    spec = experiment.to_crd()["spec"]
    assert experiment.clock_ids == [ClockID.MONOTONIC, ClockID.BOOTTIME]
    assert spec["clockIds"] == ["CLOCK_MONOTONIC", "CLOCK_BOOTTIME"]
    assert spec["containerNames"] == ["worker"]
    assert spec["duration"] == "10s"


def test_every_documented_clock_can_be_selected(worker):
    clocks = [
        "CLOCK_REALTIME",
        "CLOCK_MONOTONIC",
        "CLOCK_PROCESS_CPUTIME_ID",
        "CLOCK_THREAD_CPUTIME_ID",
        "CLOCK_MONOTONIC_RAW",
        "CLOCK_REALTIME_COARSE",
        "CLOCK_MONOTONIC_COARSE",
        "CLOCK_BOOTTIME",
        "CLOCK_REALTIME_ALARM",
        "CLOCK_BOOTTIME_ALARM",
    ]
    assert (
        TimeChaos(selector=worker, time_offset="5s", clock_ids=clocks).to_crd()["spec"]["clockIds"]
        == clocks
    )


@pytest.mark.parametrize(
    "offset",
    ["", "-", "+", "0s", "-0.1ns", "30", "1d", "++1m", "1m-1s", " 1m", "9223372036854775808ns"],
)
def test_invalid_clock_offsets_are_rejected(worker, offset):
    with pytest.raises(ValidationError):
        TimeChaos.create_offset(worker, offset)


@pytest.mark.parametrize(
    "clocks", [[], ["REALTIME"], ["CLOCK_TAI"], ["CLOCK_REALTIME", ClockID.REALTIME]]
)
def test_invalid_clock_lists_are_rejected(worker, clocks):
    with pytest.raises(ValidationError):
        TimeChaos.create_offset(worker, "10s", clock_ids=clocks)


def test_mutation_cannot_broaden_the_target_or_change_default_clocks(worker):
    first = TimeChaos.create_offset(worker, "1s", container_names=["app"])
    second = TimeChaos.create_offset(worker, "1s")
    first.clock_ids.clear()
    with pytest.raises(ValidationError):
        first.to_crd()
    assert second.clock_ids == [ClockID.REALTIME]
    first.clock_ids.append("CLOCK_TAI")
    with pytest.raises(ValidationError):
        first.to_crd()
    first.clock_ids = [ClockID.REALTIME]
    first.container_names.append("app")
    with pytest.raises(ValidationError):
        first.to_crd()
    first.container_names.clear()
    with pytest.raises(ValidationError):
        first.to_crd()


@pytest.mark.parametrize(
    "expected,sample",
    [
        ({"cpu": True}, {"cpu": 0.22}),
        ({"memory": True}, {"memory": 45 * MIB}),
        ({"cpu": True, "memory": True}, {"cpu": 0.21, "memory": 43 * MIB}),
        ({"offset": 30}, {"epoch": 1030.1}),
        ({"offset": -30}, {"epoch": 969.9}),
        ({"monotonic": 10}, {"mono": 10.1}),
        ({"offset": -10, "monotonic": -10}, {"epoch": 990, "mono": -10}),
    ],
)
def test_live_probe_requires_the_requested_effect_and_distinguishes_recovery(expected, sample):
    baseline = {"process": "resident", "cpu": 0.01, "memory": 12 * MIB, "epoch": 1000, "mono": 0}
    active = {**baseline, **sample}
    assert _matches(active, baseline, **expected)
    assert not _matches(active, baseline)
    assert not _matches(baseline, baseline, **expected)
    assert _matches(baseline, baseline)
    with pytest.raises(AssertionError, match="restarted"):
        _matches({**active, "process": "replacement"}, baseline, **expected)


def test_live_probe_rejects_partial_combined_load_and_wrong_sign():
    baseline = {"process": "resident", "cpu": 0.01, "memory": 12 * MIB, "epoch": 1000, "mono": 0}
    assert not _matches({**baseline, "cpu": 0.25}, baseline, cpu=True, memory=True)
    assert not _matches({**baseline, "memory": 45 * MIB}, baseline, cpu=True, memory=True)
    assert not _matches({**baseline, "epoch": 970}, baseline, offset=30)
    assert not _matches({**baseline, "epoch": 1030}, baseline, offset=30, monotonic=30)


def test_cold_binary_page_cache_does_not_look_like_memory_pressure():
    base = {
        "process": "resident",
        "cpu": 0.001,
        "memory": 12 * MIB,
        "total": 18 * MIB,
        "epoch": 1000,
        "mono": 0,
    }
    cpu = {**base, "cpu": 0.25, "total": 56 * MIB}
    assert _matches(cpu, base, cpu=True)
    assert not _matches(cpu, base, cpu=True, memory=True)
    assert _matches({**cpu, "memory": 44 * MIB}, base, cpu=True, memory=True)
