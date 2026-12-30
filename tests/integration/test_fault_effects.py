"""Fault-specific oracles for experiments that status-only tests cannot distinguish."""

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from chaos_sdk import (
    ChaosController,
    ChaosSelector,
    HTTPChaos,
    HTTPPatchActions,
    HTTPReplaceActions,
    NetworkChaos,
)
from tests.integration.helpers import TIMEOUT, assert_deleted, eventually, kubectl, selector
from tests.integration.workload import HTTP_PORT, PACKETS

pytestmark = pytest.mark.live
logger = logging.getLogger(__name__)
WORKLOAD = Path(__file__).with_name("workload.py").read_text(encoding="utf-8")
CLEAN = {"unique": PACKETS, "duplicates": 0, "damaged": 0, "reordered": False}
CANDIDATES = ("peer-0", "peer-1", "peer-2", "peer-3")


@pytest.fixture(scope="module")
def peer_network(isolated_cluster):
    """All traffic stays between the test Pods in the newly allocated namespace."""
    namespace, sdk, core = isolated_cluster
    for pod in ("probe", "server", "control", *CANDIDATES):
        labels = {"cohort": "selected"} if pod in CANDIDATES else {}
        core.create_namespaced_pod(
            namespace,
            {
                "metadata": {"name": pod, "labels": labels},
                "spec": {
                    "automountServiceAccountToken": False,
                    "terminationGracePeriodSeconds": 1,
                    "containers": [
                        {
                            "name": "echo",
                            "image": "python:3.12-slim-bookworm",
                            "command": ["python", "-u", "-c", WORKLOAD, "serve"],
                            "readinessProbe": {
                                "httpGet": {"port": HTTP_PORT, "path": "/ready"},
                                "periodSeconds": 2,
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
    addresses = {
        p: core.read_namespaced_pod(p, namespace, _request_timeout=TIMEOUT).status.pod_ip
        for p in ("server", "control", *CANDIDATES)
    }
    return namespace, sdk, addresses


@pytest.fixture(scope="module")
def peers(peer_network):
    namespace, sdk, addresses = peer_network

    def measure(pod="server", path="/fault"):
        args = ["udp"] if path is None else ["http"]
        args.append(addresses[pod])
        if path is not None:
            args.append(path)
        raw = kubectl(namespace, "exec", "probe", "--", "python", "-c", WORKLOAD, *args)
        result = json.loads(raw)
        logger.info("Observed %s %s %s", pod, path or "UDP", result)
        return result

    return namespace, sdk, measure


def _delayed_peers(namespace, addresses):
    # Five concurrent execs start five Python interpreters and can stall even
    # the control path on a burstable node. Keep the requests concurrent
    # inside a single exec, with the same latency threshold on every path.
    targets = {name: addresses[name] for name in (*CANDIDATES, "control")}
    raw = kubectl(
        namespace,
        "exec",
        "probe",
        "--",
        "python",
        "-c",
        WORKLOAD,
        "http-group",
        json.dumps(targets),
    )
    samples = json.loads(raw)
    assert samples.keys() == targets.keys()
    for name, sample in samples.items():
        logger.info("Observed %s /fault %s", name, sample)
        assert sample["status"] == 200, (name, sample)
    assert samples["control"]["elapsed"] < 0.18, samples
    return {name for name, sample in samples.items() if sample["elapsed"] >= 0.18}


@pytest.mark.parametrize("select_peers", [False, True], ids=["source", "target"])
@pytest.mark.parametrize(
    "mode,value,counts",
    [
        ("one", None, {1}),
        ("all", None, {4}),
        ("fixed", "2", {2}),
        ("fixed", "9", {4}),  # The number of candidates caps a fixed count.
        ("fixed-percent", "26", {2}),  # Round up, never down.
        ("random-max-percent", "50", {1, 2}),
    ],
    ids=["one", "all", "fixed", "fixed-capped", "fixed-percent", "random-max-percent"],
)
def test_selection_scope(peer_network, select_peers, mode, value, counts):
    """Observe each path independently, including an excluded Pod in the same namespace."""
    namespace, sdk, addresses = peer_network
    group = ChaosSelector.from_labels({"cohort": "selected"}, [namespace])
    if select_peers:
        scope = {
            "selector": selector(namespace, "probe"),
            "target": group,
            "target_mode": mode,
            "target_value": value,
            "direction": "to",
        }
    else:
        scope = {"selector": group, "mode": mode, "value": value}
    fault = NetworkChaos.create_delay(
        **scope, latency="250ms", jitter="0ms", namespace=namespace, duration="45s"
    )

    def delayed():
        return _delayed_peers(namespace, addresses)

    assert not delayed()
    with ChaosController(sdk) as controller:
        controller.inject(fault)
        selected = delayed()
        assert len(selected) in counts
        assert selected <= set(CANDIDATES)
        assert delayed() == selected
    assert_deleted(sdk, fault)
    eventually(delayed, set())


@pytest.mark.parametrize("first", ["partition", "delay"])
def test_overlapping_faults_recover_independently(peers, first):
    """Releasing one controller must not prematurely lift the other controller's fault."""
    namespace, sdk, measure = peers
    blocked = NetworkChaos.create_partition(
        selector(namespace, "probe"),
        selector(namespace, "server"),
        duration="60s",
        namespace=namespace,
    )
    slow = NetworkChaos.create_delay(
        selector(namespace, "peer-0"),
        latency="250ms",
        jitter="0ms",
        duration="60s",
        namespace=namespace,
    )

    def verify(blocked_expected, slow_expected):
        assert measure()["status"] == ("timeout" if blocked_expected else 200)
        peer = measure("peer-0")
        assert peer["status"] == 200
        assert (peer["elapsed"] >= 0.18) == slow_expected
        assert measure("control")["status"] == 200

    verify(False, False)
    with ChaosController(sdk) as left, ChaosController(sdk) as right:
        left.inject(blocked)
        right.inject(slow)
        verify(True, True)
        if first == "partition":
            left.remove(blocked)
            assert_deleted(sdk, blocked)
        else:
            right.remove(slow)
            assert_deleted(sdk, slow)
        verify(first != "partition", first != "delay")
    assert_deleted(sdk, blocked)
    assert_deleted(sdk, slow)
    verify(False, False)


@pytest.mark.parametrize(
    "direction,expected",
    [
        ("to", (0, 4, 4)),
        ("from", (4, 0, 4)),
        ("both", (0, 0, 4)),
    ],
)
def test_partition_direction(peers, direction, expected):
    namespace, sdk, _ = peers
    fault = NetworkChaos.create_partition(
        selector(namespace, "probe"),
        target=selector(namespace, "server"),
        direction=direction,
        namespace=namespace,
        duration="45s",
    )
    paths = [("probe", "server"), ("server", "probe"), ("probe", "control")]

    def delivered(pair):
        source, target = pair
        address = kubectl(namespace, "get", "pod", target, "-o", "jsonpath={.status.podIP}")
        read = ("exec", target, "--", "python", "-c", WORKLOAD, "arrivals")
        before = int(kubectl(namespace, *read))
        denied = int(
            kubectl(namespace, "exec", source, "--", "python", "-c", WORKLOAD, "send", address)
        )
        arrivals = int(kubectl(namespace, *read)) - before
        logger.info("%s to %s: %d local rejections, %d arrivals", source, target, denied, arrivals)
        assert denied == 0 or (denied == 4 and arrivals == 0)
        return arrivals

    def counts():
        with ThreadPoolExecutor(max_workers=len(paths)) as pool:
            observed = tuple(pool.map(delivered, paths))
        logger.info("Directional UDP counts (forward, reverse, control): %s", observed)
        return observed

    assert counts() == (4, 4, 4)
    with ChaosController(sdk) as controller:
        controller.inject(fault)
        assert counts() == expected
    assert_deleted(sdk, fault)
    eventually(counts, (4, 4, 4))


def _packet_fault(namespace, action):
    options = {"selector": selector(namespace, "server"), "namespace": namespace, "duration": "45s"}
    if action == "reorder":
        fault = NetworkChaos.create_delay(
            **options, latency="90ms", jitter="0ms", reorder={"gap": 2, "reorder": "100"}
        )
    elif action == "netem":
        fault = NetworkChaos.create_netem(
            **options, delay={"latency": "180ms"}, duplicate={"duplicate": "100"}
        )
    elif action == "partial-loss":
        fault = NetworkChaos.create_loss(**options, loss="50")
    else:
        fault = NetworkChaos(**options, action=action, **{action: {action: "100"}})

    return fault


@pytest.mark.parametrize(
    "action", ["duplicate", "corrupt", "reorder", "netem", "loss", "partial-loss"]
)
def test_packet_effects(peers, action):
    namespace, sdk, measure = peers
    fault = _packet_fault(namespace, action)

    def delayed(pod="server"):
        result = measure(pod)
        assert result["status"] == 200
        return result["elapsed"] >= 0.15

    def effect():
        sample = measure(path=None)
        if action == "corrupt":
            return sample["damaged"] > 0
        if action == "reorder":
            return sample["unique"] == PACKETS and sample["reordered"]
        if action == "loss":
            return sample == {**CLEAN, "unique": 0}
        if action == "partial-loss":
            return 0 < sample["unique"] < PACKETS and not sample["damaged"]
        duplicated = sample["unique"] == PACKETS and sample["duplicates"] > 0
        return duplicated and (action != "netem" or delayed())

    assert measure(path=None) == CLEAN
    if action == "netem":
        assert not delayed()
    with ChaosController(sdk) as controller:
        controller.inject(fault, timeout=20, verify_effect=effect)
        assert measure("control", path=None) == CLEAN
        if action == "netem":
            assert not delayed("control")
    assert_deleted(sdk, fault)
    eventually(lambda: measure(path=None), CLEAN)
    if action == "netem":
        eventually(delayed, False)


@pytest.mark.parametrize("action", ["delay", "bandwidth", "netem.rate"])
def test_latency_and_rate(peers, action):
    namespace, sdk, measure = peers
    options = {"selector": selector(namespace, "server"), "namespace": namespace, "duration": "45s"}
    path = "/fault" if action == "delay" else "/bulk"
    if action == "delay":
        fault = NetworkChaos.create_delay(**options, latency="250ms", jitter="0ms")
    elif action == "bandwidth":
        fault = NetworkChaos.create_bandwidth(
            **options, rate="4mbit", limit=2_000_000, buffer=10_000
        )
    else:
        fault = NetworkChaos.create_netem(**options, rate={"rate": "4mbit"})

    def sample():
        return measure(path=path)["elapsed"]

    baseline = max(sample() for _ in range(3))
    threshold = baseline + (0.18 if action == "delay" else 0.25)
    with ChaosController(sdk) as controller:
        controller.inject(fault, timeout=20, verify_effect=lambda: sample() >= threshold)
        assert sample() >= threshold
        assert measure("control", path=path)["elapsed"] < threshold
    assert_deleted(sdk, fault)
    eventually(lambda: sample() < threshold, True)


def _clean_http(sample, path="/fault"):
    return (
        sample["status"] == 200
        and sample["path"] == path
        and not sample["seen"]
        and not sample["header"]
    )


def _abort_seen(measure, target):
    # Count only the current request. An earlier retry might have reached
    # the server before the proxy was ready.
    before = measure(path="/ready")
    if not _clean_http(before, "/ready") or measure()["status"] != "closed":
        return False
    after = measure(path="/ready")
    assert _clean_http(after, "/ready")
    assert after["hits"] - before["hits"] == int(target == "Response")
    return True


def _http_fault(namespace, target, action):
    options = {
        "selector": selector(namespace, "server"),
        "port": HTTP_PORT,
        "namespace": namespace,
        "target": target,
        "path": "/fault",
        "duration": "45s",
    }
    if action == "patch":
        return HTTPChaos.create_patch(
            **options, patch=HTTPPatchActions(headers=[["X-Case", "observed"]])
        )
    if action == "replace":
        return HTTPChaos.create_replace(**options, replace=HTTPReplaceActions(path="/changed"))
    if action == "delay":
        return HTTPChaos.create_delay(**options, delay="400ms")
    return HTTPChaos.create_abort(**options)


@pytest.mark.parametrize(
    "target,action",
    [
        ("Request", "abort"),
        ("Response", "abort"),
        ("Request", "delay"),
        ("Response", "delay"),
        ("Request", "patch"),
        ("Response", "patch"),
        ("Request", "replace"),  # Response replacement uses an independent nginx oracle.
    ],
)
def test_http_direction_and_path_filter(peers, target, action):
    namespace, sdk, measure = peers
    fault = _http_fault(namespace, target, action)
    baseline = measure()
    assert _clean_http(baseline)
    phase = target.lower()

    def effect():
        if action == "abort":
            return _abort_seen(measure, target)
        result = measure()
        if result["status"] != 200:
            return False
        if action == "replace":
            return result["path"] == "/changed"
        if action == "patch":
            return (result["seen"], result["header"]) == (
                ("observed", "") if target == "Request" else ("", "observed")
            )
        # Difference from the baseline cancels a constant inter-node clock offset.
        other = "response" if phase == "request" else "request"
        return (
            result[phase] - baseline[phase] >= 0.30
            and result["elapsed"] >= 0.30
            and abs(result[other] - baseline[other]) < 0.20
        )

    with ChaosController(sdk) as controller:
        controller.inject(fault, timeout=22, verify_effect=effect)
        unaffected = measure(path="/ready")
        assert _clean_http(unaffected, "/ready")
        control = measure("control")
        assert _clean_http(control)
        if action == "delay":
            assert max(unaffected["elapsed"], control["elapsed"]) < 0.30
    assert_deleted(sdk, fault)
    eventually(lambda: _clean_http(measure()), True)
    if action == "delay":
        assert measure()["elapsed"] < 0.30
