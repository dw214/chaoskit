"""Exercise the selection probe independently of any Kubernetes credentials."""

import json
from threading import Barrier
from unittest.mock import Mock

import pytest

from tests.integration import test_fault_effects as effects
from tests.integration import workload


def test_batch_makes_concurrent_requests_and_preserves_their_identity(monkeypatch):
    addresses = {"a": "192.0.2.1", "b": "192.0.2.2", "control": "192.0.2.3"}
    ready = Barrier(len(addresses), timeout=5)

    def observe(address, path):
        assert path == "/fault"
        ready.wait()
        return {"status": 200, "address": address}

    monkeypatch.setattr(workload, "request", observe)
    samples = workload.request_group(addresses)
    assert {name: item["address"] for name, item in samples.items()} == addresses


@pytest.fixture
def batch(monkeypatch):
    targets = {name: f"192.0.2.{i}" for i, name in enumerate((*effects.CANDIDATES, "control"), 1)}
    observer = Mock()
    monkeypatch.setattr(effects, "kubectl", observer)
    samples = {name: {"status": 200, "elapsed": 0.01} for name in targets}

    def measure():
        observer.return_value = json.dumps(samples)
        return effects._delayed_peers("lab", {**targets, "server": "192.0.2.12"})

    return measure, samples, observer, targets


def test_single_exec_keeps_threshold_and_excludes_unrelated_pods(batch):
    measure, samples, observer, targets = batch
    samples["peer-0"]["elapsed"] = 0.18
    samples["peer-1"]["elapsed"] = 0.179
    assert measure() == {"peer-0"}
    observer.assert_called_once()
    args = observer.call_args.args
    assert args[:6] == ("lab", "exec", "probe", "--", "python", "-c")
    assert args[-2] == "http-group"
    assert json.loads(args[-1]) == targets


@pytest.mark.parametrize("failure", ["slow-control", "missing", "extra", "timeout", "wrong-status"])
def test_batch_rejects_unreliable_measurements(batch, failure):
    measure, samples, _, _ = batch
    if failure == "slow-control":
        samples["control"]["elapsed"] = 0.18
    elif failure == "missing":
        del samples["peer-0"]
    elif failure == "extra":
        samples["outside"] = {"status": 200, "elapsed": 0.01}
    elif failure == "timeout":
        samples["peer-3"] = {"status": "timeout"}
    else:
        samples["peer-2"]["status"] = 500
    with pytest.raises(AssertionError):
        measure()
