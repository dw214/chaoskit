"""Reusable SDK factories paired with independent expected wire values."""

from functools import partial
from typing import Callable, NamedTuple

from chaos_sdk import (
    BaseChaos,
    BlockChaos,
    ChaosMode,
    ChaosSelector,
    CPUStressor,
    DNSChaos,
    HTTPChaos,
    HTTPChaosTarget,
    HTTPPatchActions,
    HTTPReplaceActions,
    IOAttrOverride,
    IOChaos,
    IOMethod,
    IOMistake,
    JVMChaos,
    MemoryStressor,
    NetworkChaos,
    PodChaos,
    StressChaos,
    TimeChaos,
)


class Case(NamedTuple):
    kind: str
    name: str
    build: Callable[..., BaseChaos]
    expected: dict


MODES = [
    (ChaosMode.ONE, {"mode": "one"}),
    (ChaosMode.ALL, {"mode": "all"}),
    (ChaosMode.FIXED, {"mode": "fixed", "value": "3"}),
    (ChaosMode.FIXED_PERCENT, {"mode": "fixed-percent", "value": "40"}),
    (ChaosMode.RANDOM_MAX_PERCENT, {"mode": "random-max-percent", "value": "75"}),
]


def _cases(peer_namespace):
    yield Case(
        "PodChaos",
        "pod-kill",
        partial(PodChaos.pod_kill, grace_period=0),
        {"action": "pod-kill", "gracePeriod": 0},
    )
    yield Case(
        "PodChaos",
        "pod-failure",
        partial(PodChaos.pod_failure, duration="45s"),
        {"action": "pod-failure", "duration": "45s"},
    )
    yield Case(
        "PodChaos",
        "container-kill",
        partial(PodChaos.container_kill, container_names=["agent"]),
        {"action": "container-kill", "containerNames": ["agent"]},
    )
    yield from _network_cases(peer_namespace)
    yield from _http_cases()
    yield from _storage_cases()
    yield from _stress_cases()
    yield from _jvm_cases()
    for action, factory in (("error", DNSChaos.create_error), ("random", DNSChaos.create_random)):
        yield Case(
            "DNSChaos",
            action,
            partial(factory, patterns=["backend.*"]),
            {"action": action, "patterns": ["backend.*"]},
        )
    for name, offset in (("forward", "+1m"), ("backward", "-30s")):
        yield Case(
            "TimeChaos",
            name,
            partial(TimeChaos.create_offset, time_offset=offset),
            {"timeOffset": offset, "clockIds": ["CLOCK_REALTIME"]},
        )


def _storage_cases():
    yield Case(
        "IOChaos",
        "latency",
        partial(
            IOChaos.create_latency,
            volume_path="/data",
            delay="100ms",
            path="/data/test",
            percent=25,
            methods=[IOMethod.READ],
        ),
        {
            "action": "latency",
            "volumePath": "/data",
            "delay": "100ms",
            "path": "/data/test",
            "percent": 25,
            "methods": ["READ"],
        },
    )
    yield Case(
        "IOChaos",
        "fault",
        partial(IOChaos.create_fault, volume_path="/data", errno=5, methods=[IOMethod.OPEN]),
        {"action": "fault", "volumePath": "/data", "errno": 5, "methods": ["OPEN"]},
    )
    yield Case(
        "IOChaos",
        "attrOverride",
        partial(IOChaos.create_attr_override, volume_path="/data", attr=IOAttrOverride(perm=0o400)),
        {"action": "attrOverride", "volumePath": "/data", "attr": {"perm": 256}},
    )
    yield Case(
        "IOChaos",
        "mistake",
        partial(
            IOChaos.create_mistake,
            volume_path="/data",
            methods=[IOMethod.READ],
            mistake=IOMistake(filling="zero", max_occurrences=1, max_length=4),
        ),
        {
            "action": "mistake",
            "volumePath": "/data",
            "methods": ["READ"],
            "mistake": {"filling": "zero", "maxOccurrences": 1, "maxLength": 4},
        },
    )
    yield Case(
        "BlockChaos",
        "delay",
        partial(BlockChaos.create_delay, volume_name="data", latency="50ms"),
        {
            "action": "delay",
            "volumeName": "data",
            "delay": {"latency": "50ms", "jitter": "0ms", "correlation": "0"},
        },
    )


def _stress_cases():
    cpu = {"workers": 1, "load": 25}
    memory = {"workers": 1, "size": "16MiB"}
    yield Case(
        "StressChaos",
        "cpu",
        partial(StressChaos.create_cpu, load=25),
        {"stressors": {"cpu": cpu}},
    )
    yield Case(
        "StressChaos",
        "memory",
        partial(StressChaos.create_memory, size="16MiB"),
        {"stressors": {"memory": memory}},
    )
    yield Case(
        "StressChaos",
        "combined",
        partial(
            StressChaos.create_combined,
            cpu=CPUStressor(load=25),
            memory=MemoryStressor(size="16MiB"),
        ),
        {"stressors": {"cpu": cpu, "memory": memory}},
    )
    yield Case(
        "StressChaos",
        "raw",
        partial(StressChaos.create_raw, stressng_stressors="--cpu 1 --cpu-load 10"),
        {"stressngStressors": "--cpu 1 --cpu-load 10"},
    )


def _jvm_cases():
    site = {"class_name": "JvmProbe", "method": "target"}
    expected = {"class": "JvmProbe", "method": "target"}
    yield Case(
        "JVMChaos",
        "latency",
        partial(JVMChaos.create_latency, **site, latency=150),
        {"action": "latency", **expected, "latency": 150},
    )
    yield Case(
        "JVMChaos",
        "return",
        partial(JVMChaos.create_return, **site, return_value="19"),
        {"action": "return", **expected, "returnValue": "19"},
    )
    yield Case(
        "JVMChaos",
        "exception",
        partial(JVMChaos.create_exception, **site, exception="java.lang.IllegalStateException()"),
        {"action": "exception", **expected, "exception": "java.lang.IllegalStateException()"},
    )
    yield Case(
        "JVMChaos",
        "stress",
        partial(JVMChaos.create_stress, cpu_count=1),
        {"action": "stress", "cpuCount": 1},
    )
    yield Case("JVMChaos", "gc", JVMChaos.create_gc, {"action": "gc"})
    rule = "RULE check\nCLASS JvmProbe\nMETHOD target\nAT ENTRY\nIF true\nDO return 23;\nENDRULE\n"
    yield Case(
        "JVMChaos",
        "ruleData",
        partial(JVMChaos.create_rule_data, rule_data=rule),
        {"action": "ruleData", "ruleData": rule},
    )
    yield Case(
        "JVMChaos",
        "mysql",
        partial(
            JVMChaos.create_mysql,
            mysql_connector_version="8",
            latency=100,
            database="lab",
            table="sample",
            sql_type="select",
        ),
        {
            "action": "mysql",
            "mysqlConnectorVersion": "8",
            "latency": 100,
            "database": "lab",
            "table": "sample",
            "sqlType": "select",
        },
    )


def _network_cases(peer_namespace):
    yield Case(
        "NetworkChaos",
        "partition",
        partial(
            NetworkChaos.create_partition,
            target=ChaosSelector.from_labels({"app": "db"}, [peer_namespace]),
            direction="both",
            target_mode="fixed",
            target_value="1",
        ),
        {
            "action": "partition",
            "direction": "both",
            "target": {
                "mode": "fixed",
                "value": "1",
                "selector": {"namespaces": [peer_namespace], "labelSelectors": {"app": "db"}},
            },
        },
    )
    yield Case(
        "NetworkChaos",
        "delay",
        partial(NetworkChaos.create_delay, latency="17ms", jitter="2ms", correlation="30"),
        {"action": "delay", "delay": {"latency": "17ms", "jitter": "2ms", "correlation": "30"}},
    )
    yield Case(
        "NetworkChaos",
        "loss",
        partial(NetworkChaos.create_loss, loss="8", external_targets=["192.0.2.1"]),
        {
            "action": "loss",
            "loss": {"loss": "8", "correlation": "0"},
            "externalTargets": ["192.0.2.1"],
        },
    )
    yield Case(
        "NetworkChaos",
        "duplicate",
        partial(NetworkChaos, action="duplicate", duplicate={"duplicate": "2.5"}),
        {"action": "duplicate", "duplicate": {"duplicate": "2.5", "correlation": "0"}},
    )
    yield Case(
        "NetworkChaos",
        "corrupt",
        partial(NetworkChaos, action="corrupt", corrupt={"corrupt": "5", "correlation": "20"}),
        {"action": "corrupt", "corrupt": {"corrupt": "5", "correlation": "20"}},
    )
    yield Case(
        "NetworkChaos",
        "bandwidth",
        partial(NetworkChaos.create_bandwidth, rate="5mbit", limit="2500", buffer="8192"),
        {"action": "bandwidth", "bandwidth": {"rate": "5mbit", "limit": 2500, "buffer": 8192}},
    )
    yield Case(
        "NetworkChaos",
        "netem",
        partial(NetworkChaos.create_netem, delay={"latency": "40ms"}, loss={"loss": "3"}),
        {
            "action": "netem",
            "delay": {"latency": "40ms", "jitter": "0ms", "correlation": "0"},
            "loss": {"loss": "3", "correlation": "0"},
        },
    )
    yield Case(
        "NetworkChaos",
        "delay.reorder",
        partial(
            NetworkChaos,
            action="reorder",
            delay={"latency": "10ms"},
            reorder={"reorder": "20", "gap": "2"},
        ),
        {
            "action": "delay",
            "delay": {
                "latency": "10ms",
                "jitter": "0ms",
                "correlation": "0",
                "reorder": {"reorder": "20", "gap": 2, "correlation": "0"},
            },
        },
    )
    yield Case(
        "NetworkChaos",
        "netem.rate",
        partial(NetworkChaos.create_netem, rate={"rate": "10Mbps"}),
        {"action": "netem", "rate": {"rate": "10mbps"}},
    )


def _http_cases():
    actions = [
        ("abort", HTTPChaos.create_abort, {"abort": True}),
        ("delay", partial(HTTPChaos.create_delay, delay="250ms"), {"delay": "250ms"}),
        (
            "replace",
            partial(HTTPChaos.create_replace, replace=HTTPReplaceActions(body=b"\x00\xff")),
            {"replace": {"body": "AP8="}},
        ),
        (
            "patch",
            partial(HTTPChaos.create_patch, patch=HTTPPatchActions(headers=[["X-Test", "on"]])),
            {"patch": {"headers": [["X-Test", "on"]]}},
        ),
    ]
    for target, inputs, expected in [
        (HTTPChaosTarget.REQUEST, {"method": "GET"}, {"target": "Request", "method": "GET"}),
        (HTTPChaosTarget.RESPONSE, {"code": 200}, {"target": "Response", "code": 200}),
    ]:
        for name, build, action in actions:
            yield Case(
                "HTTPChaos",
                f"{target.value}.{name}",
                partial(build, target=target, port=8080, **inputs),
                {"port": 8080, **expected, **action},
            )


def action_matrix(namespace: str, *, source_namespace=None, peer_namespace=None):
    """Yield (case ID, model, expected spec) for offline and admission checks."""
    source = source_namespace or namespace
    for case in _cases(peer_namespace or namespace):
        for mode, selection in MODES:
            case_id = f"{case.kind}.{case.name}.{mode.value}"
            duration = {} if case.kind == "PodChaos" else {"duration": "30s"}
            model = case.build(
                name=case_id.lower().replace(".", "-"),
                namespace=namespace,
                selector=ChaosSelector.from_labels({"app": "worker"}, [source]),
                mode=mode,
                value=selection.get("value"),
                **duration,
            )
            expected_spec = {
                "selector": {"namespaces": [source], "labelSelectors": {"app": "worker"}},
                **selection,
                **duration,
                **case.expected,
            }
            yield case_id, model, expected_spec
