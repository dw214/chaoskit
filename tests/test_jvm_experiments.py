"""JVMChaos wire format and cross-field constraints beyond the CRD schema."""

import pytest
from pydantic import ValidationError

from chaos_sdk import ChaosSelector
from chaos_sdk.experiments.jvm_chaos import JVMChaos, JVMChaosAction


@pytest.fixture
def worker():
    return ChaosSelector.from_pods("test-ns", ["worker-0"])


def test_method_delay_keeps_rule_name_separate_from_resource_name(worker):
    chaos = JVMChaos.create_latency(
        worker,
        "demo.Worker",
        "ping",
        150,
        name="sdk-delay",
        namespace="test-ns",
        rule_name="ping-delay",
        container_names=["worker"],
        pid=1,
        port=9277,
        remote_cluster="east",
        mode="fixed",
        value="1",
        duration="5s",
    )
    crd = chaos.to_crd()
    assert chaos.action is JVMChaosAction.LATENCY
    assert crd["kind"] == "JVMChaos"
    assert crd["metadata"] == {"name": "sdk-delay", "namespace": "test-ns"}
    assert crd["spec"] == {
        "action": "latency",
        "class": "demo.Worker",
        "method": "ping",
        "latency": 150,
        "name": "ping-delay",
        "containerNames": ["worker"],
        "pid": 1,
        "port": 9277,
        "remoteCluster": "east",
        "selector": worker.to_crd_dict(),
        "mode": "fixed",
        "value": "1",
        "duration": "5s",
    }


def test_gc_leaves_rule_name_and_agent_port_to_webhook(worker):
    crd = JVMChaos.create_gc(worker, name="jvm-test").to_crd()
    assert crd["metadata"]["name"] == "jvm-test"
    assert crd["spec"] == {
        "selector": worker.to_crd_dict(),
        "mode": "one",
        "duration": "30s",
        "action": "gc",
    }


def test_pydantic_alias_dump_retains_resource_and_rule_names(worker):
    chaos = JVMChaos.create_gc(worker, name="resource", rule_name="rule")
    flat = chaos.model_dump(by_alias=True)
    assert flat["name"] == "resource"
    assert flat["rule_name"] == "rule"
    assert chaos.model_dump_json(by_alias=True).count('"name":') == 1


@pytest.mark.parametrize(
    "factory,args,params,expected",
    [
        (
            JVMChaos.create_latency,
            ("demo.Task", "run"),
            {},
            {"action": "latency", "class": "demo.Task", "method": "run", "latency": 1000},
        ),
        (
            JVMChaos.create_return,
            ("demo.Task", "ready", "false"),
            {},
            {"action": "return", "class": "demo.Task", "method": "ready", "returnValue": "false"},
        ),
        (
            JVMChaos.create_exception,
            ("demo.Task", "run", "java.io.IOException()"),
            {},
            {
                "action": "exception",
                "class": "demo.Task",
                "method": "run",
                "exception": "java.io.IOException()",
            },
        ),
        (JVMChaos.create_stress, (), {"cpu_count": 1}, {"action": "stress", "cpuCount": 1}),
        (JVMChaos.create_stress, (), {"mem_type": "heap"}, {"action": "stress", "memType": "heap"}),
        (
            JVMChaos.create_stress,
            (),
            {"mem_type": "stack"},
            {"action": "stress", "memType": "stack"},
        ),
        (
            JVMChaos.create_rule_data,
            ("# fixture\n# offline\n",),
            {},
            {"action": "ruleData", "ruleData": "# fixture\n# offline\n"},
        ),
        (
            JVMChaos.create_mysql,
            ("5",),
            {"exception": "test message"},
            {"action": "mysql", "mysqlConnectorVersion": "5", "exception": "test message"},
        ),
    ],
)
def test_action_factories(worker, factory, args, params, expected):
    chaos = factory(worker, *args, **params, duration=None)
    assert chaos.to_crd()["spec"] == {"selector": worker.to_crd_dict(), "mode": "one", **expected}


@pytest.mark.parametrize("statement", ["select", "insert", "update", "delete", "replace"])
def test_mysql_statement_filter(worker, statement):
    chaos = JVMChaos.create_mysql(
        worker, "8", latency=50, database="demo", table="items", sql_type=statement
    )
    assert chaos.to_crd()["spec"] == {
        "selector": worker.to_crd_dict(),
        "mode": "one",
        "duration": "30s",
        "action": "mysql",
        "mysqlConnectorVersion": "8",
        "latency": 50,
        "database": "demo",
        "table": "items",
        "sqlType": statement,
    }


@pytest.mark.parametrize(
    "action,params,error",
    [
        ("other", {}, "action"),
        ("return", {"class_name": "A", "method": "ping"}, "return_value"),
        ("return", {"method": "ping", "return_value": "1"}, "class_name"),
        ("exception", {"class_name": "A", "exception": "E()"}, "method"),
        ("exception", {"class_name": "A", "method": "ping"}, "exception"),
        ("latency", {"class_name": "A", "method": "ping"}, "latency"),
        ("ruleData", {}, "rule_data"),
        ("ruleData", {"rule_data": " \n\t"}, "rule_data"),
        ("ruleData", {"rule_data": "# test", "method": "ping"}, "method"),
        ("gc", {"rule_data": "# test"}, "rule_data"),
        ("gc", {"latency": 10}, "latency"),
        ("stress", {}, "cpu_count"),
        ("stress", {"cpu_count": 2, "mem_type": "heap"}, "mem_type"),
        ("stress", {"mem_type": "offheap"}, "mem_type"),
        ("stress", {"cpu_count": 0}, "cpu_count"),
        ("stress", {"cpu_count": True}, "cpu_count"),
        ("mysql", {"latency": 10}, "mysql_connector_version"),
        ("mysql", {"mysql_connector_version": "8"}, "latency"),
        (
            "mysql",
            {"mysql_connector_version": "5", "latency": 10, "exception": "test"},
            "exception",
        ),
        ("mysql", {"mysql_connector_version": "8.0", "latency": 10}, "mysql_connector_version"),
        ("mysql", {"mysql_connector_version": "8", "latency": 1, "sql_type": "drop"}, "sql_type"),
        ("mysql", {"mysql_connector_version": "8", "latency": 1, "table": " "}, "table"),
        ("mysql", {"mysql_connector_version": "8", "latency": 1, "database": ""}, "database"),
        ("mysql", {"mysql_connector_version": "5", "exception": 'bad "message"'}, "exception"),
        ("mysql", {"mysql_connector_version": "8", "latency": 1, "database": "a\\b"}, "database"),
        ("mysql", {"mysql_connector_version": "8", "latency": 1, "table": 'a"b'}, "table"),
        ("stress", {"cpu_count": 1, "rule_name": 'a"b'}, "rule_name"),
        ("ruleData", {"rule_data": "RULE test\0"}, "rule_data"),
    ],
)
def test_invalid_action_parameters(worker, action, params, error):
    with pytest.raises(ValidationError, match=error):
        JVMChaos(selector=worker, action=action, **params)


@pytest.mark.parametrize(
    "field,value",
    [
        ("port", 0),
        ("port", 65536),
        ("port", False),
        ("pid", -1),
        ("pid", 0),
        ("pid", 1.5),
        ("rule_name", "   "),
        ("class_name", ""),
        ("method", "  "),
        ("method", "ping\nextra"),
        ("latency", 0),
        ("latency", -1),
        ("latency", True),
        ("latency", 1.0),
        ("latency", "10ms"),
        ("latency", 2**63),
    ],
)
def test_invalid_latency_fields(worker, field, value):
    params = {"class_name": "demo.Worker", "method": "ping", "latency": 1}
    params[field] = value
    with pytest.raises(ValidationError, match=field):
        JVMChaos(selector=worker, action="latency", **params)


def test_rule_data_cannot_override_existing_method_action(worker):
    chaos = JVMChaos.create_return(worker, "demo.Worker", "ready", "false")
    edited = chaos.model_copy(update={"rule_data": "# unused"})
    with pytest.raises(ValidationError, match="rule_data"):
        edited.to_crd()
