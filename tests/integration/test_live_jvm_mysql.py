"""Opt-in Connector/J tests with a loopback-only database in the same Pod."""

import hashlib
import logging
import os
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from chaos_sdk import ChaosController, JVMChaos
from tests.integration.helpers import (
    KUBECONFIG,
    TIMEOUT,
    assert_deleted,
    eventually,
    kubectl,
    selector,
)

pytestmark = pytest.mark.live
logger = logging.getLogger(__name__)

# Pin Connector/J 5.1.49 and 8.0.33, including their exact class/method signatures.
DRIVER_SHA256 = {
    "5": "5bba9ff50e5e637a0996a730619dee19ccae274883a4d28c890d945252bb0e12",
    "8": "e2a3b2fc726a1ac64e998585db86b30fa8bf3f706195b78bb77c5f99bf877bd9",
}

START = r"""set -eu
cd /tmp
cat > SqlProbe.java <<'JAVA'
import java.nio.file.*;
import java.sql.*;

public class SqlProbe {
    static Connection connect() throws Exception {
        String url = "jdbc:mysql://127.0.0.1:3306/lab?useSSL=false&serverTimezone=UTC"
                   + "&connectTimeout=2000&socketTimeout=4000";
        for (int i = 0; i < 60; i++) {
            try {
                return DriverManager.getConnection(url, "probe", System.getenv("MARIADB_PASSWORD"));
            } catch (SQLException unavailable) {
                Thread.sleep(1000);
            }
        }
        throw new IllegalStateException("Loopback database unavailable");
    }

    static int read(Statement statement, String sql) throws SQLException {
        try (ResultSet rows = statement.executeQuery(sql)) {
            if (!rows.next()) throw new IllegalStateException("Missing test row");
            return rows.getInt(1);
        }
    }

    public static void main(String[] args) throws Exception {
        try (Connection db = connect(); Statement statement = db.createStatement()) {
            statement.execute("CREATE TABLE lab.sample (id INT)");
            statement.execute("CREATE TABLE lab.reference_row (id INT)");
            statement.execute("INSERT INTO lab.sample VALUES (7)");
            statement.execute("INSERT INTO lab.reference_row VALUES (11)");
            while (true) {
                if (!db.isValid(2)) throw new IllegalStateException("Lost SQL connection");
                long start = System.nanoTime();
                int result;
                try {
                    result = read(statement, "SELECT id FROM lab.sample");
                } catch (SQLException | RuntimeException e) {
                    if (!"chaos-sdk-mysql".equals(e.getMessage())) throw e;
                    result = -1;
                }
                long target = System.nanoTime();
                int control = read(statement, "SELECT id FROM lab.reference_row");
                long end = System.nanoTime();
                Files.writeString(Path.of("next"), result + " " + (target - start)
                    + " " + control + " " + (end - target) + "\n");
                Files.move(Path.of("next"), Path.of("sample"), StandardCopyOption.REPLACE_EXISTING,
                    StandardCopyOption.ATOMIC_MOVE);
                Thread.sleep(150);
            }
        }
    }
}
JAVA
javac -J-Xmx96m SqlProbe.java
until test -f /tmp/upload-complete; do sleep 1; done
exec java -Xint -Xms32m -Xmx96m -cp .:/tmp/mysql.jar SqlProbe
"""


def _pod():
    password = {"name": "MARIADB_PASSWORD", "value": uuid4().hex}
    return {
        "metadata": {"name": "jvm-sql"},
        "spec": {
            "automountServiceAccountToken": False,
            "terminationGracePeriodSeconds": 2,
            "restartPolicy": "Never",
            "containers": [
                {
                    "name": "probe",
                    "image": "eclipse-temurin:11-jdk-jammy",
                    "command": ["sh", "-c", START],
                    "env": [password],
                    "resources": {"limits": {"cpu": "500m", "memory": "384Mi"}},
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "capabilities": {"drop": ["ALL"]},
                    },
                },
                {
                    "name": "db",
                    "image": "mariadb:11.4",
                    # The image prints auto-generated passwords. Keep this one in the container.
                    "command": [
                        "sh",
                        "-ec",
                        "MARIADB_ROOT_PASSWORD=$(cat /proc/sys/kernel/random/uuid); "
                        "export MARIADB_ROOT_PASSWORD; "
                        "exec docker-entrypoint.sh mariadbd --bind-address=127.0.0.1",
                    ],
                    "env": [
                        {"name": "MARIADB_DATABASE", "value": "lab"},
                        {"name": "MARIADB_USER", "value": "probe"},
                        password,
                    ],
                    "resources": {"limits": {"cpu": "500m", "memory": "512Mi"}},
                    "securityContext": {"allowPrivilegeEscalation": False},
                },
            ],
        },
    }


@pytest.fixture(scope="module", params=tuple(DRIVER_SHA256))
def connector(request):
    version = request.param
    variable = f"CHAOS_SDK_CONNECTOR_J_{version}"
    path = os.environ.get(variable)
    if not path:
        pytest.skip(f"Set {variable} to the local Connector/J JAR")
    jar = Path(path)
    assert jar.is_absolute() and jar.is_file(), f"Expected an absolute JAR path in {variable}"
    driver = jar.read_bytes()
    if hashlib.sha256(driver).hexdigest() != DRIVER_SHA256[version]:
        pytest.fail(f"Unexpected SHA256 for {variable}")
    return version, driver


@pytest.fixture(scope="module")
def sql_probe(connector, isolated_cluster):
    version, driver = connector
    namespace, sdk, core = isolated_cluster
    core.create_namespaced_pod(namespace, _pod(), _request_timeout=TIMEOUT)
    try:
        kubectl(
            namespace, "wait", "--for=condition=Ready", "pod/jvm-sql", "--timeout=120s", timeout=130
        )
        subprocess.run(
            [
                "kubectl",
                "--kubeconfig",
                KUBECONFIG,
                "-n",
                namespace,
                "exec",
                "-i",
                "jvm-sql",
                "-c",
                "probe",
                "--",
                "sh",
                "-ec",
                "cat > /tmp/mysql.jar; touch /tmp/upload-complete",
            ],
            input=driver,
            check=True,
            timeout=60,
        )
        yield namespace, sdk, version
    finally:
        kubectl(namespace, "delete", "pod/jvm-sql", "--wait=true", "--timeout=60s", timeout=70)


@pytest.mark.parametrize("action", ["latency", "exception"])
def test_mysql_filter_and_recovery(sql_probe, action):
    namespace, sdk, version = sql_probe
    fault = JVMChaos.create_mysql(
        selector(namespace, "jvm-sql"),
        version,
        namespace=namespace,
        container_names=["probe"],
        database="lab",
        table="sample",
        sql_type="select",
        duration="45s",
        **({"latency": 350} if action == "latency" else {"exception": "chaos-sdk-mysql"}),
    )

    def observe():
        raw = kubectl(
            namespace,
            "exec",
            "jvm-sql",
            "-c",
            "probe",
            "--",
            "sh",
            "-ec",
            "if test -s /tmp/sample; then cat /tmp/sample; fi",
        )
        if not raw:
            return None
        result, elapsed, reference, reference_elapsed = map(int, raw.split())
        logger.info(
            "SQL target %d in %.1f ms, control %d in %.1f ms",
            result,
            elapsed / 1e6,
            reference,
            reference_elapsed / 1e6,
        )
        assert reference == 11 and reference_elapsed < 250_000_000
        return result, elapsed >= 250_000_000

    eventually(observe, (7, False), timeout=90)
    with ChaosController(sdk) as controller:
        controller.inject(fault)
        expected = (7, True) if action == "latency" else (-1, False)
        eventually(observe, expected, timeout=20)
    assert_deleted(sdk, fault)
    eventually(observe, (7, False))
