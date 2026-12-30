"""Observe JVMChaos effects inside one disposable Java process, without network traffic."""

import logging
import time
from typing import NamedTuple

import pytest

from chaos_sdk import ChaosController
from chaos_sdk.experiments.jvm_chaos import JVMChaos
from tests.integration.helpers import TIMEOUT, assert_deleted, eventually, kubectl, selector

pytestmark = pytest.mark.live
logger = logging.getLogger(__name__)

# Launch the compiled program as PID 1. The Chaos Mesh daemon installs the
# Byteman agent on demand. Samples are independent of its status and logs.
PROBE = """
import java.lang.management.ManagementFactory;
import java.nio.file.*;
import com.sun.management.OperatingSystemMXBean;

public class JvmProbe {
    public static int target() { return 7; }
    public static int control() { return 11; }

    public static void main(String[] args) throws Exception {
        OperatingSystemMXBean os =
            (OperatingSystemMXBean) ManagementFactory.getOperatingSystemMXBean();
        Path tmp = Path.of("/tmp/next"), sample = Path.of("/tmp/sample");
        while (true) {
            long start = System.nanoTime();
            int result;
            try {
                result = target();
            } catch (IllegalStateException e) {
                if (!"probe".equals(e.getMessage())) throw e;
                result = -1;
            }
            long end = System.nanoTime();
            Files.writeString(tmp, result + " " + control() + " " + (end - start)
                + " " + end + " " + os.getProcessCpuTime() + "\\n");
            Files.move(tmp, sample, StandardCopyOption.REPLACE_EXISTING,
                StandardCopyOption.ATOMIC_MOVE);
            Thread.sleep(150);
        }
    }
}
"""
START = f"""set -eu
cd /tmp
cat > JvmProbe.java <<'JAVA'
{PROBE}
JAVA
javac -J-Xmx96m JvmProbe.java
exec java -Xint -Xms32m -Xmx96m -XX:+UseSerialGC -Xlog:gc:file=/tmp/gc.log JvmProbe
"""


class Sample(NamedTuple):
    result: int
    control: int
    elapsed_ns: int
    wall_ns: int
    cpu_ns: int
    explicit_gc: int


@pytest.fixture(scope="module")
def jvm(isolated_cluster):
    namespace, sdk, core = isolated_cluster
    core.create_namespaced_pod(
        namespace,
        {
            "metadata": {"name": "jvm"},
            "spec": {
                "automountServiceAccountToken": False,
                "terminationGracePeriodSeconds": 1,
                "restartPolicy": "Never",
                "containers": [
                    {
                        "name": "probe",
                        "image": "eclipse-temurin:11-jdk-jammy",
                        "command": ["sh", "-c", START],
                        "resources": {"limits": {"cpu": "500m", "memory": "384Mi"}},
                        "securityContext": {
                            "allowPrivilegeEscalation": False,
                            "capabilities": {"drop": ["ALL"]},
                        },
                        "readinessProbe": {
                            "exec": {"command": ["test", "-s", "/tmp/sample"]},
                            "periodSeconds": 2,
                        },
                    }
                ],
            },
        },
        _request_timeout=TIMEOUT,
    )
    kubectl(namespace, "wait", "--for=condition=Ready", "pod/jvm", "--timeout=120s", timeout=130)

    def sample():
        # Count only explicit GC requests, excluding ordinary heap collections.
        raw = kubectl(
            namespace,
            "exec",
            "jvm",
            "-c",
            "probe",
            "--",
            "sh",
            "-ec",
            """cat /tmp/sample; awk '/System.gc[(][)]/{n++} END{print n+0}' /tmp/gc.log""",
        )
        observation = Sample(*map(int, raw.split()))
        logger.info("JVM probe %s", observation)
        assert observation.control == 11
        return observation

    options = {
        "selector": selector(namespace, "jvm"),
        "namespace": namespace,
        "container_names": ["probe"],
        "duration": "45s",
    }
    return sdk, sample, options


@pytest.mark.parametrize(
    "action,params,result",
    [
        ("latency", {"latency": 350}, 7),
        ("return", {"return_value": "19"}, 19),
        ("exception", {"exception": 'java.lang.IllegalStateException("probe")'}, -1),
        (
            "ruleData",
            {"rule_data": """
RULE sdk-probe
CLASS JvmProbe
METHOD target
AT ENTRY
IF true
DO return 23;
ENDRULE
"""},
            23,
        ),
    ],
)
def test_method_fault_is_scoped_and_reversible(jvm, action, params, result):
    sdk, sample, options = jvm
    method = {} if action == "ruleData" else {"class_name": "JvmProbe", "method": "target"}
    experiment = JVMChaos(**options, action=action, **method, **params)

    def observed():
        reading = sample()
        return reading.result, reading.elapsed_ns >= 250_000_000

    eventually(observed, (7, False))
    with ChaosController(sdk) as controller:
        controller.inject(experiment)
        eventually(observed, (result, action == "latency"), timeout=20)
    assert_deleted(sdk, experiment)
    eventually(observed, (7, False))


@pytest.mark.parametrize("action", ["gc", "stress"])
def test_process_fault_is_reversible(jvm, action):
    sdk, sample, options = jvm
    experiment = (
        JVMChaos.create_stress(**options, cpu_count=1)
        if action == "stress"
        else JVMChaos.create_gc(**options)
    )

    def interval(seconds):
        start = sample()
        time.sleep(seconds)
        end = sample()
        assert end.wall_ns > start.wall_ns
        assert start.result == end.result == 7
        return start, end

    def under_load():
        start, end = interval(2)
        cores = (end.cpu_ns - start.cpu_ns) / (end.wall_ns - start.wall_ns)
        logger.info("JVM CPU usage %.3f cores", cores)
        return cores >= 0.15

    if action == "gc":
        initial, baseline = interval(2)
        assert initial.explicit_gc == baseline.explicit_gc
    else:
        eventually(under_load, False)
    with ChaosController(sdk) as controller:
        controller.inject(experiment)
        if action == "gc":
            # GC can be a single event. A fresh start count on every poll would
            # miss a collection that occurred between two measurement windows.
            eventually(lambda: sample().explicit_gc > baseline.explicit_gc, True, timeout=20)
        else:
            eventually(under_load, True, timeout=20)
    assert_deleted(sdk, experiment)
    if action == "gc":
        removed, settled = interval(6)
        assert baseline.explicit_gc < removed.explicit_gc == settled.explicit_gc
    else:
        eventually(under_load, False)
