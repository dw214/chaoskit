"""Shared examples for offline schema and live admission tests."""

import os
import tarfile
from collections import Counter

import pytest

from chaos_sdk import (
    BlockChaos,
    ChaosSelector,
    CPUStressor,
    DNSChaos,
    HTTPChaos,
    HTTPChaosTLS,
    HTTPPatchActions,
    HTTPPatchBodyAction,
    HTTPReplaceActions,
    IOAttrOverride,
    IOChaos,
    IOMethod,
    IOTimespec,
    JVMChaos,
    MemoryStressor,
    NetworkChaos,
    NetworkDelayParams,
    NetworkReorderParams,
    PodChaos,
    StressChaos,
    TimeChaos,
)
from tests.fault_matrix import action_matrix


def _examples(namespace, version):
    for _, model, _ in action_matrix(namespace):
        yield model
    worker = ChaosSelector.from_pods(namespace, ["worker-0"])
    peers = ChaosSelector.from_labels({"app": "db"}, [namespace])
    selected = ChaosSelector(
        namespaces=[namespace],
        label_selectors={"app": "db"},
        field_selectors={"metadata.name": "db-0"},
        annotation_selectors={"test/role": "replica"},
        nodes=["worker-node"],
        node_selectors={"zone": "west"},
        pod_phase_selectors=["Running"],
        expression_selectors=[{"key": "tier", "operator": "In", "values": ["backend"]}],
    )

    yield PodChaos.pod_kill(worker, grace_period=10)
    yield PodChaos.pod_failure(worker, duration="1h30m")
    yield PodChaos.container_kill(selected, ["sidecar"], remote_cluster="east")
    yield PodChaos.pod_failure(selected, mode="fixed", value="1", duration="20s")

    yield NetworkChaos.create_delay(worker, "1.5ms", "0ms", reorder={"reorder": "15", "gap": "2"})
    yield NetworkChaos.create_loss(worker, "100", external_targets=["192.0.2.1"])
    yield NetworkChaos.create_partition(
        worker, peers, direction="both", target_mode="fixed", target_value="1", target_device="eth0"
    )
    yield NetworkChaos.create_partition(worker, external_targets=["example.com"])
    yield NetworkChaos.create_partition(selected, worker, direction="from", duration="30s")
    yield NetworkChaos.create_delay(
        selected,
        target=selected.model_copy(update={"label_selectors": {"app": "peer"}}),
        direction="both",
        device="eth0",
        target_device="eth0",
        remote_cluster="east",
        mode="fixed",
        value="1",
        duration="30s",
    )
    yield NetworkChaos.create_netem(
        worker,
        loss={"loss": "20"},
        delay={"latency": "10ms"},
        corrupt={"corrupt": "10"},
        duplicate={"duplicate": "0.5"},
        rate={"rate": "10mbps"},
    )
    yield NetworkChaos.create_bandwidth(worker, rate="100kbps", peakrate="1200000", minburst="2000")
    yield NetworkChaos(selector=worker, action="duplicate", duplicate={"duplicate": "10.5"})
    yield NetworkChaos(selector=worker, action="corrupt", corrupt={"corrupt": "4.2"})
    yield NetworkChaos(
        selector=worker,
        action="reorder",
        delay=NetworkDelayParams(latency="1s"),
        reorder=NetworkReorderParams(reorder="25", gap=2),
    )

    yield HTTPChaos.create_abort(
        worker, 8080, request_headers={"Host": "example.com"}, method="GET"
    )
    yield HTTPChaos.create_delay(worker, 443, "2s500ms", tls=HTTPChaosTLS(secret_name="secret"))
    yield HTTPChaos.create_replace(
        worker,
        8080,
        HTTPReplaceActions(body="Service unavailable", code=503),
        target="Response",
        code=200,
        response_headers={"Content-Type": "text/plain"},
    )
    yield HTTPChaos.create_replace(worker, 8080, HTTPReplaceActions(body=b"\xff", method="POST"))
    yield HTTPChaos.create_replace(
        selected,
        8080,
        HTTPReplaceActions(path="/other", queries={"q": "updated"}, headers={"X-Test": "1"}),
        path="/input",
        mode="fixed",
        value="1",
        remote_cluster="east",
    )
    yield HTTPChaos.create_patch(
        worker,
        8080,
        HTTPPatchActions(
            headers=[["X-Test", "abc"]],
            queries=[["foo", "bar"]],
            body=HTTPPatchBodyAction(value='{"x":null}'),
        ),
    )
    yield from _container_examples(selected, worker, version)


def _container_examples(selected, worker, version):
    """Exercise every additional leaf in the container experiment schemas."""
    remote = {"container_names": ["app"], "remote_cluster": "east"}
    timestamp = IOTimespec(sec=1712345678, nsec=42)
    yield IOChaos.create_attr_override(
        selected,
        "/data",
        IOAttrOverride(
            ino=10,
            size=16,
            blocks=1,
            atime=timestamp,
            mtime=timestamp,
            ctime=timestamp,
            kind="regularFile",
            perm=0o640,
            nlink=1,
            uid=10,
            gid=11,
            rdev=1,
        ),
        path="/data/fixture",
        **remote,
    )
    methods = [IOMethod.OPEN, IOMethod.READ]
    if version >= (2, 8, 10):
        methods.append(IOMethod.IOCTL)
    yield IOChaos.create_fault(worker, "/data", 5, methods=methods, percent=50)
    yield BlockChaos.create_delay(selected, "data", "20ms", "1ms", "0.2", **remote)
    yield BlockChaos.create_delay(worker, "scratch", "50ms")
    yield DNSChaos.create_error(selected, ["db-?.*", "svc.test"], **remote)
    yield DNSChaos.create_random(worker)
    yield TimeChaos.create_offset(
        selected, "+2h30m", ["CLOCK_REALTIME", "CLOCK_MONOTONIC"], **remote
    )
    yield TimeChaos.create_offset(worker, "-10ms")
    yield StressChaos.create_combined(
        selected,
        cpu=CPUStressor(load=20, options=["--cpu-method", "sqrt"]),
        memory=MemoryStressor(
            size="16MiB",
            oom_score_adj=100,
            options=["--size", "12MiB"],
            time="2s" if version >= (2, 8, 9) else None,
        ),
        **remote,
    )
    yield StressChaos.create_memory(worker, size="10%")
    yield JVMChaos.create_stress(
        selected, mem_type="heap", pid=1, port=9277, rule_name="limited-heap", **remote
    )
    yield JVMChaos.create_stress(worker, mem_type="stack")
    yield JVMChaos.create_mysql(worker, "5", exception="offline test")


def _chart_version():
    path = os.environ.get("CHAOS_MESH_CHART")
    if not path:
        # Live tests without a supplied chart exercise the common 2.8 subset.
        return ()
    import yaml
    from packaging.version import Version

    with tarfile.open(path, "r:gz") as chart:
        with chart.extractfile("chaos-mesh/Chart.yaml") as metadata:
            return Version(yaml.safe_load(metadata)["appVersion"]).release


@pytest.fixture(scope="module")
def experiment_examples():
    version = _chart_version()

    def checked(namespace):
        examples = list(_examples(namespace, version))
        assert Counter(x.kind for x in examples) == {
            "PodChaos": 19,
            "NetworkChaos": 56,
            "HTTPChaos": 46,
            "IOChaos": 22,
            "StressChaos": 22,
            "DNSChaos": 12,
            "TimeChaos": 12,
            "JVMChaos": 38,
            "BlockChaos": 7,
        }
        assert len({(x.kind, x.name) for x in examples}) == len(examples)
        return examples

    return checked
