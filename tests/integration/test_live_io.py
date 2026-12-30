"""Observe IOChaos on disposable files in a new, memory-backed emptyDir."""

import errno
import hashlib
import json
import logging

import pytest

from chaos_sdk import ChaosController
from chaos_sdk.experiments.io_chaos import IOAttrOverride, IOChaos, IOMethod, IOMistake
from tests.integration.helpers import TIMEOUT, assert_deleted, eventually, kubectl, selector

pytestmark = pytest.mark.live
logger = logging.getLogger(__name__)

# Start a fresh reader for each check. Measure inside the container to exclude
# kubectl startup, and distinguish an EIO from a read returning modified data.
_PROBE = """
import hashlib, json, stat, time
from pathlib import Path

def observe(name):
    path = Path('/data') / name
    mode = stat.S_IMODE(path.stat().st_mode)
    started = time.monotonic()
    try:
        data = path.read_bytes()
        outcome = hashlib.sha256(data).hexdigest()
    except OSError as error:
        outcome = error.errno
    return dict(mode=mode, result=outcome, elapsed=time.monotonic() - started)

print(json.dumps({name: observe(name) for name in ('target', 'control')}))
"""


@pytest.fixture(scope="module")
def files(isolated_cluster):
    namespace, sdk, core = isolated_cluster
    core.create_namespaced_pod(
        namespace,
        {
            "metadata": {"name": "io-reader"},
            "spec": {
                "automountServiceAccountToken": False,
                "terminationGracePeriodSeconds": 1,
                "restartPolicy": "Never",
                "volumes": [{"name": "tmp", "emptyDir": {"medium": "Memory", "sizeLimit": "1Mi"}}],
                "containers": [
                    {
                        "name": "reader",
                        "image": "python:3.12-slim-bookworm",
                        "command": ["python", "-c", "import time; time.sleep(1200)"],
                        "volumeMounts": [{"name": "tmp", "mountPath": "/data"}],
                    }
                ],
            },
        },
        _request_timeout=TIMEOUT,
    )
    kubectl(
        namespace, "wait", "pod/io-reader", "--for=condition=Ready", "--timeout=120s", timeout=130
    )
    # Seed the read-only pair once. The write case uses its own scratch file.
    kubectl(
        namespace,
        "exec",
        "io-reader",
        "--",
        "python",
        "-c",
        """
from pathlib import Path
for name in ('target', 'control'):
    p = Path('/data') / name
    p.write_bytes(name.encode() * 8)
    p.chmod(0o640)
""",
    )

    def sample():
        raw = kubectl(namespace, "exec", "io-reader", "--", "python", "-c", _PROBE, timeout=8)
        logger.info("Read-only storage observation: %s", raw)
        observed = json.loads(raw)
        for row in observed.values():
            row["slow"] = row.pop("elapsed") >= 0.20
        return observed

    return namespace, sdk, sample


def _experiment(namespace, action):
    scope = dict(
        namespace=namespace,
        selector=selector(namespace, "io-reader"),
        container_names=["reader"],
        volume_path="/data",
        path="/data/target",
        percent=100,
        duration="60s",
    )
    if action == "attrOverride":
        return IOChaos.create_attr_override(**scope, attr=IOAttrOverride(perm=0o400))
    scope["methods"] = [IOMethod.READ]
    if action == "latency":
        return IOChaos.create_latency(**scope, delay="300ms")
    if action == "fault":
        return IOChaos.create_fault(**scope, errno=errno.EIO)
    return IOChaos.create_mistake(
        **scope, mistake=IOMistake(filling="zero", max_occurrences=1, max_length=1)
    )


@pytest.mark.parametrize("action", ["latency", "fault", "attrOverride", "mistake"])
def test_read_only_io_effect_and_recovery(files, action):
    namespace, sdk, sample = files
    baseline = {
        name: {
            "mode": 0o640,
            "result": hashlib.sha256(name.encode() * 8).hexdigest(),
            "slow": False,
        }
        for name in ("target", "control")
    }
    assert sample() == baseline
    fault = _experiment(namespace, action)
    expected = baseline["target"].copy()
    if action == "latency":
        expected["slow"] = True
    elif action == "fault":
        expected["result"] = errno.EIO
    elif action == "attrOverride":
        expected["mode"] = 0o400

    # The injected zero can occur anywhere. Only a single-byte change is valid.
    data = b"target" * 8
    mistakes = {
        hashlib.sha256(data[:i] + b"\0" + data[i + 1 :]).hexdigest() for i in range(len(data))
    }

    def effect():
        observed = sample()
        assert observed["control"] == baseline["control"]
        if action == "mistake":
            digest = observed["target"]["result"]
            return digest in mistakes and observed["target"] == {**expected, "result": digest}
        return observed["target"] == expected

    with ChaosController(sdk) as controller:
        controller.inject(fault, verify_effect=effect)
    assert_deleted(sdk, fault)
    eventually(sample, baseline, timeout=15)


def test_write_mistake_persists_until_the_data_is_rewritten(files):
    """Deleting the rule cannot repair bytes already written to storage."""
    namespace, sdk, sample = files
    baseline = sample()

    def scratch(*, write):
        raw = kubectl(
            namespace,
            "exec",
            "io-reader",
            "--",
            "python",
            "-c",
            """
from pathlib import Path
import sys
path = Path('/data/write-probe')
if sys.argv[1] == 'write':
    assert path.write_bytes(b'w' * 48) == 48
print(path.read_bytes().hex())
""",
            "write" if write else "read",
            timeout=8,
        )
        return bytes.fromhex(raw)

    original = b"w" * 48
    assert scratch(write=True) == original
    fault = IOChaos.create_mistake(
        selector(namespace, "io-reader"),
        "/data",
        IOMistake(filling="zero", max_occurrences=1, max_length=1),
        methods=[IOMethod.WRITE],
        path="/data/write-probe",
        percent=100,
        namespace=namespace,
        container_names=["reader"],
        duration="60s",
    )
    with ChaosController(sdk) as controller:
        controller.inject(fault)
        written = scratch(write=True)
        assert len(written) == 48 and written.count(0) == 1 and written.count(b"w") == 47
        assert sample() == baseline
    assert_deleted(sdk, fault)
    assert scratch(write=False) == written
    assert scratch(write=True) == original
    assert sample() == baseline
