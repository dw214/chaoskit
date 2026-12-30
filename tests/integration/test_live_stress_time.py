"""Measure target and control processes before, during and after bounded faults."""

import json
import logging
from concurrent.futures import ThreadPoolExecutor

import pytest

from chaos_sdk import (
    ChaosController,
    ClockID,
    CPUStressor,
    ExperimentFailedError,
    MemoryStressor,
    StressChaos,
    TimeChaos,
    ValidationError,
)
from tests.integration.helpers import TIMEOUT, assert_deleted, eventually, kubectl, selector

pytestmark = pytest.mark.live
logger = logging.getLogger(__name__)
MIB = 1024**2
PODS = ("target", "control")

# The process running before injection must read the clocks. A new process
# started by kubectl exec may have an unmodified vDSO. FIFOs let PID 1 take a
# fresh, one-second sample per request without polling or running a web server.
METER = """
import json
import os
import select
import time
import uuid
from pathlib import Path

root = Path("/sys/fs/cgroup")
identity = uuid.uuid4().hex

def stat(file, key):
    entries = dict(line.split() for line in (root / file).read_text().splitlines())
    return int(entries[key])

for pipe in ("/tmp/request", "/tmp/response"):
    os.mkfifo(pipe)
while True:
    with open("/tmp/request") as request:
        request.read()
    started = time.clock_gettime(time.CLOCK_MONOTONIC_RAW)
    initial = stat("cpu.stat", "usage_usec")
    # CPython implements sleep with an absolute CLOCK_MONOTONIC deadline on
    # Linux. Use a relative poll instead so the meter itself stays on time.
    select.poll().poll(1000)
    used = stat("cpu.stat", "usage_usec") - initial
    raw = time.clock_gettime(time.CLOCK_MONOTONIC_RAW)
    elapsed = raw - started
    assert 0.9 <= elapsed <= 5, elapsed
    result = {
        "process": identity,
        "cpu": used / 1e6 / elapsed,
        "memory": stat("memory.stat", "anon"),
        "total": int((root / "memory.current").read_text()),
        "cpu_max": (root / "cpu.max").read_text().split(),
        "memory_max": (root / "memory.max").read_text().strip(),
        "oom_kill": stat("memory.events", "oom_kill"),
        "epoch": time.clock_gettime(time.CLOCK_REALTIME) - raw,
        "mono": time.monotonic() - raw,
    }
    with open("/tmp/response", "w") as response:
        print(json.dumps(result), file=response)
"""


@pytest.fixture(scope="module")
def meters(isolated_cluster):
    namespace, sdk, core = isolated_cluster
    for name in PODS:
        core.create_namespaced_pod(
            namespace,
            {
                "metadata": {"name": name},
                "spec": {
                    "automountServiceAccountToken": False,
                    "restartPolicy": "Never",
                    "terminationGracePeriodSeconds": 1,
                    "containers": [
                        {
                            "name": "meter",
                            "image": "python:3.12-slim-bookworm",
                            "command": ["python", "-u", "-c", METER],
                            "resources": {
                                "requests": {"cpu": "25m", "memory": "48Mi"},
                                "limits": {"cpu": "500m", "memory": "192Mi"},
                            },
                            "startupProbe": {
                                "exec": {
                                    "command": [
                                        "sh",
                                        "-ec",
                                        "test -p /tmp/request && test -p /tmp/response",
                                    ]
                                },
                                "periodSeconds": 1,
                                "failureThreshold": 30,
                            },
                        }
                    ],
                },
            },
            _request_timeout=TIMEOUT,
        )
    kubectl(
        namespace, "wait", "--for=condition=Ready", "pods", "--all", "--timeout=120s", timeout=130
    )
    return namespace, sdk


def _measure(namespace):
    def sample(pod):
        raw = kubectl(
            namespace,
            "exec",
            pod,
            "--",
            "sh",
            "-ec",
            "echo sample > /tmp/request; cat /tmp/response",
            timeout=10,
        )
        reading = json.loads(raw)
        logger.info("Observed %s %s", pod, reading)
        quota, period = reading["cpu_max"]
        assert quota != "max" and int(quota) / int(period) == 0.5
        assert reading["memory_max"] == str(192 * MIB)
        assert reading["oom_kill"] == 0
        return reading

    with ThreadPoolExecutor(max_workers=2) as pool:
        return tuple(pool.map(sample, PODS))


def _matches(reading, baseline, *, cpu=False, memory=False, offset=0, monotonic=0):
    assert reading["process"] == baseline["process"], "Probe restarted during the experiment"
    # Compare each clock against its own baseline, even on differently booted nodes.
    wall_shift = reading["epoch"] - baseline["epoch"]
    mono_shift = reading["mono"] - baseline["mono"]
    # memory.current includes persistent page cache from loading stress-ng.
    # The memory worker itself allocates anonymous pages.
    extra_memory = reading["memory"] - baseline["memory"]
    cpu_ok = reading["cpu"] - baseline["cpu"] >= 0.10 if cpu else reading["cpu"] < 0.05
    memory_ok = extra_memory >= 20 * MIB if memory else abs(extra_memory) < 16 * MIB
    return (
        cpu_ok
        and memory_ok
        and abs(wall_shift - offset) < 0.5
        and abs(mono_shift - monotonic) < 0.5
    )


def _exercise(namespace, sdk, experiment, **expected):
    target, control = _measure(namespace)
    for reading in (target, control):
        assert reading["cpu"] < 0.05 and reading["memory"] < 80 * MIB

    def observed(**changes):
        current, other = _measure(namespace)
        assert _matches(other, control), "Unselected control Pod was affected"
        return _matches(current, target, **changes)

    with ChaosController(sdk) as controller:
        controller.inject(experiment, verify_effect=lambda: observed(**expected))
        # A second independent sample excludes a transient startup spike.
        assert observed(**expected)
    assert_deleted(sdk, experiment)
    eventually(observed, True)


@pytest.mark.parametrize(
    "cpu,memory", [(True, False), (False, True), (True, True)], ids=["cpu", "memory", "combined"]
)
def test_structured_stress(meters, cpu, memory):
    namespace, sdk = meters
    options = {
        "selector": selector(namespace, "target"),
        "namespace": namespace,
        "container_names": ["meter"],
        "duration": "60s",
    }
    if cpu and memory:
        experiment = StressChaos.create_combined(
            cpu=CPUStressor(workers=1, load=25),
            memory=MemoryStressor(workers=1, size="32MiB"),
            **options,
        )
    elif cpu:
        experiment = StressChaos.create_cpu(workers=1, load=25, **options)
    else:
        experiment = StressChaos.create_memory(workers=1, size="32MiB", **options)
    _exercise(namespace, sdk, experiment, cpu=cpu, memory=memory)


def test_raw_stress_requires_workers_or_verified_rollback(meters):
    namespace, sdk = meters
    experiment = StressChaos.create_raw(
        selector(namespace, "target"),
        "--cpu 1 --cpu-load 25 --timeout 20s",
        container_names=["meter"],
        namespace=namespace,
        duration="30s",
    )
    baseline, control = _measure(namespace)

    def observed(cpu=False):
        current, other = _measure(namespace)
        assert _matches(other, control)
        return _matches(current, baseline, cpu=cpu)

    with ChaosController(sdk) as controller:
        try:
            controller.inject(experiment, verify_effect=lambda: observed(cpu=True))
        except ExperimentFailedError as error:
            # 2.8.7 and 2.8.10 acknowledge the request with no running worker.
            assert "stressngStressors" in str(error)
            assert not controller.active_experiments
            logger.info("Detected empty raw stress instance and rolled back")
        else:
            assert observed(cpu=True)
    assert_deleted(sdk, experiment)
    eventually(observed, True)


def test_growth_is_admitted_intact_or_rejected_before_create(meters):
    namespace, sdk = meters
    experiment = StressChaos.create_memory(
        selector(namespace, "target"),
        size="32MiB",
        time="5s",
        namespace=namespace,
        container_names=["meter"],
        duration="60s",
    )
    with ChaosController(sdk) as controller:
        try:
            admitted = controller.manager.dry_run(experiment)
        except ValidationError as error:
            assert "stressors.memory.time" in str(error)
            with pytest.raises(ValidationError, match="stressors.memory.time"):
                controller.inject(experiment)
            assert not controller.active_experiments
            assert_deleted(sdk, experiment)
            logger.info("Controller pruned memory growth time, prevented live create")
            return
    assert admitted["spec"]["stressors"]["memory"]["time"] == "5s"
    _exercise(namespace, sdk, experiment, memory=True)


@pytest.mark.parametrize(
    "seconds,clocks",
    [
        (30, [ClockID.REALTIME]),
        (-30, [ClockID.REALTIME]),
        (10, [ClockID.MONOTONIC]),
        (-10, [ClockID.REALTIME, ClockID.MONOTONIC]),
    ],
    ids=["forward", "backward", "monotonic", "both"],
)
def test_signed_clock_offset(meters, seconds, clocks):
    namespace, sdk = meters
    experiment = TimeChaos.create_offset(
        selector(namespace, "target"),
        f"{seconds:+d}s",
        clock_ids=clocks,
        namespace=namespace,
        container_names=["meter"],
        duration="60s",
    )
    _exercise(
        namespace,
        sdk,
        experiment,
        offset=seconds if ClockID.REALTIME in clocks else 0,
        monotonic=seconds if ClockID.MONOTONIC in clocks else 0,
    )
