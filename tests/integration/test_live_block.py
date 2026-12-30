"""BlockChaos dry safety check and an independent, explicitly opted-in device test."""

import hashlib
import json
import logging
import os
from statistics import median

import pytest

from chaos_sdk import BlockChaos, ChaosController, ExperimentTimeoutError
from tests.integration.helpers import (
    TIMEOUT,
    assert_deleted,
    eventually,
    kubectl,
    require_exclusive_cluster,
    selector,
)

pytestmark = pytest.mark.live
logger = logging.getLogger(__name__)


def test_unsupported_volume_does_not_report_success(isolated_cluster):
    """An emptyDir has no node volume path. It must never reach the block driver."""
    namespace, sdk, core = isolated_cluster
    core.create_namespaced_pod(
        namespace,
        {
            "metadata": {"name": "no-disk"},
            "spec": {
                "automountServiceAccountToken": False,
                "terminationGracePeriodSeconds": 1,
                "volumes": [{"name": "tmp", "emptyDir": {"medium": "Memory"}}],
                "containers": [
                    {
                        "name": "app",
                        "image": "python:3.12-slim-bookworm",
                        "command": ["python", "-c", "import time; time.sleep(300)"],
                        "volumeMounts": [{"name": "tmp", "mountPath": "/data"}],
                    }
                ],
            },
        },
        _request_timeout=TIMEOUT,
    )
    kubectl(
        namespace, "wait", "pod/no-disk", "--for=condition=Ready", "--timeout=120s", timeout=130
    )
    experiment = BlockChaos.create_delay(
        selector(namespace, "no-disk"), "tmp", "10ms", namespace=namespace, duration="20s"
    )
    with ChaosController(sdk) as controller:
        with pytest.raises(ExperimentTimeoutError):
            controller.inject(experiment, timeout=5)
        assert not controller.active_experiments
    assert_deleted(sdk, experiment)


def _require_guest(nodes, expected_uid):
    if (
        not expected_uid
        or len(nodes) != 1
        or nodes[0].metadata.uid != expected_uid
        or nodes[0].metadata.name != "chaoskit-block"
    ):
        pytest.fail("Block delay requires the exact disposable guest node UID")


def _require_test_disks(disks):
    for name, device in (("target", "vdb"), ("control", "vdc")):
        disk = disks[name]
        if (
            disk["serial"] != f"ck{name}"
            or disk["mounted"] != disk["device"]
            or disk["sectors"] != 262144
            or disk["device"] == disks["root"]
            or "ioem" not in disk["scheduler"]
            or disk["name"] != device
        ):
            pytest.fail(f"Refusing to use an unverified {name} device")
    if disks["target"]["mounted"] == disks["control"]["mounted"]:
        pytest.fail("Target and control must be separate devices")


# Only the existing container process is selected by the block driver. Avoid
# page-cache hits using aligned direct reads and sample both disks in that PID.
_READER = """
import hashlib, json, mmap, os, time
from pathlib import Path

def dev(path):
    value = os.stat(path).st_dev
    return f'{os.major(value)}:{os.minor(value)}'

info = {'root': dev('/')}
for name, device in (('target', 'vdb'), ('control', 'vdc')):
    root = Path('/sys/block') / device
    info[name] = {
        'name': device,
        'device': (root / 'dev').read_text().strip(),
        'serial': (root / 'serial').read_text().strip(),
        'sectors': int((root / 'size').read_text()),
        'scheduler': (root / 'queue/scheduler').read_text().strip(),
        'mounted': dev('/' + name),
    }

buf = mmap.mmap(-1, 4096)
def measure(name):
    fd = os.open('/' + name + '/probe.bin', os.O_RDONLY | os.O_DIRECT)
    try:
        started = time.monotonic_ns()
        assert os.readv(fd, [buf]) == 4096
        ms = (time.monotonic_ns() - started) / 1e6
        return [ms, hashlib.sha256(buf).hexdigest()]
    finally:
        os.close(fd)

os.mkfifo('/work/request')
os.mkfifo('/work/response')
Path('/work/disks').write_text(json.dumps(info))
while True:
    with open('/work/request') as request:
        request.read()
    rows = [{name: measure(name) for name in ('target', 'control')} for _ in range(20)]
    with open('/work/response', 'w') as response:
        print(json.dumps(rows), file=response)
"""


def _reader_pod():
    disks = ["target", "control"]
    return {
        "metadata": {"name": "block-reader"},
        "spec": {
            "automountServiceAccountToken": False,
            "restartPolicy": "Never",
            "terminationGracePeriodSeconds": 1,
            "securityContext": {"runAsNonRoot": True, "runAsUser": 10001},
            "volumes": [
                {"name": name, "hostPath": {"path": f"/mnt/ck-{name}", "type": "Directory"}}
                for name in disks
            ]
            + [{"name": "work", "emptyDir": {"medium": "Memory"}}],
            "containers": [
                {
                    "name": "reader",
                    "image": "python:3.12-slim-bookworm",
                    "command": ["python", "-u", "-c", _READER],
                    "securityContext": {
                        "readOnlyRootFilesystem": True,
                        "allowPrivilegeEscalation": False,
                        "capabilities": {"drop": ["ALL"]},
                    },
                    "volumeMounts": [
                        {"name": name, "mountPath": f"/{name}", "readOnly": True} for name in disks
                    ]
                    + [{"name": "work", "mountPath": "/work"}],
                    "startupProbe": {
                        "exec": {"command": ["test", "-s", "/work/disks"]},
                        "periodSeconds": 3,
                        "failureThreshold": 40,
                    },
                }
            ],
        },
    }


def _read_latencies(namespace, *, require_jitter=False):
    data = json.loads(
        kubectl(
            namespace,
            "exec",
            "block-reader",
            "--",
            "sh",
            "-ec",
            "echo sample > /work/request; cat /work/response",
            timeout=40,
        )
    )
    assert len(data) == 20
    medians = {}
    for name, byte in (("target", b"T"), ("control", b"C")):
        digest = hashlib.sha256(byte * 4096).hexdigest()
        assert all(row[name][1] == digest for row in data)
        ms = sorted(row[name][0] for row in data)
        medians[name] = median(ms)
        logger.info(
            "Direct read %s p50 %.3f ms, p95 %.3f ms, p10 %.3f ms, SHA256 %s",
            name,
            medians[name],
            ms[18],
            ms[1],
            digest,
        )
        if require_jitter and name == "target":
            assert ms[18] - ms[1] >= 3, "Expected variation in the requested block delay"
    return medians


@pytest.fixture(scope="module")
def block_reader(isolated_cluster):
    namespace, sdk, core = isolated_cluster
    _require_guest(
        core.list_node(_request_timeout=TIMEOUT).items, os.environ["CHAOS_SDK_BLOCK_GUEST_UID"]
    )
    require_exclusive_cluster(core, namespace)
    core.create_namespaced_pod(namespace, _reader_pod(), _request_timeout=TIMEOUT)
    kubectl(
        namespace,
        "wait",
        "pod/block-reader",
        "--for=condition=Ready",
        "--timeout=240s",
        timeout=250,
    )
    disks = json.loads(kubectl(namespace, "exec", "block-reader", "--", "cat", "/work/disks"))
    _require_test_disks(disks)
    return namespace, sdk


@pytest.mark.skipif(
    not os.getenv("CHAOS_SDK_BLOCK_GUEST_UID"), reason="Requires two disposable VM disks"
)
@pytest.mark.parametrize(
    "distribution", [{}, {"jitter": "8ms", "correlation": "0.25"}], ids=["fixed", "jitter"]
)
def test_direct_read_delay_on_dedicated_guest(block_reader, distribution):
    namespace, sdk = block_reader
    baseline = _read_latencies(namespace)
    assert max(baseline.values()) < 40
    experiment = BlockChaos.create_delay(
        selector(namespace, "block-reader"),
        "target",
        "120ms",
        container_names=["reader"],
        duration="180s",
        namespace=namespace,
        **distribution,
    )

    def observed():
        latencies = _read_latencies(namespace, require_jitter=bool(distribution))
        assert latencies["control"] < 40
        return 85 <= latencies["target"] - baseline["target"] <= 170

    with ChaosController(sdk) as controller:
        controller.inject(experiment, timeout=100, verify_effect=observed)
    assert_deleted(sdk, experiment)
    eventually(lambda: max(_read_latencies(namespace).values()) < 40, True)
