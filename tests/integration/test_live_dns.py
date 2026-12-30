"""Observe DNS answers without making any connection to a synthetic address."""

import ipaddress
import json
import logging

import pytest

from chaos_sdk import ChaosController, DNSChaos
from tests.integration.helpers import TIMEOUT, assert_deleted, eventually, kubectl, selector

pytestmark = pytest.mark.live
logger = logging.getLogger(__name__)

# Absolute names avoid search-list retries. A new resolver process is used
# each time, including after recovery, and never opens a socket to an answer.
_RESOLVE = """
import json, socket, struct, sys
from pathlib import Path

def confirm_servfail(domain):
    # EAI_AGAIN alone also covers a lost packet. Check the server's response code.
    lines = Path('/etc/resolv.conf').read_text().splitlines()
    server = next(row.split()[1] for row in lines if row.startswith('nameserver '))
    name = b''.join(bytes([len(label)]) + label.encode() for label in domain.split('.'))
    query = struct.pack('!6H', 42, 256, 1, 0, 0, 0) + name + struct.pack('!BHH', 0, 1, 1)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(2)
        sock.connect((server, 53))
        sock.send(query)
        ident, flags = struct.unpack_from('!HH', sock.recv(4096))
        assert ident == 42 and flags & 0x8000 and flags & 15 == 2, (ident, flags)

def lookup(domain):
    try:
        return socket.gethostbyname(domain + '.')
    except socket.gaierror as exc:
        if exc.errno != socket.EAI_AGAIN:
            raise
        confirm_servfail(domain)
        return 'SERVFAIL'
print(json.dumps([lookup(domain) for domain in sys.argv[1:]]))
"""


@pytest.fixture(scope="module")
def dns_lab(isolated_cluster):
    namespace, sdk, core = isolated_cluster
    for name in ("client", "control"):
        core.create_namespaced_pod(
            namespace,
            {
                "metadata": {"name": name},
                "spec": {
                    "automountServiceAccountToken": False,
                    "terminationGracePeriodSeconds": 1,
                    "restartPolicy": "Never",
                    "dnsConfig": {"options": [{"name": "attempts", "value": "1"}]},
                    "containers": [
                        {
                            "name": "resolver",
                            "image": "python:3.12-slim-bookworm",
                            "command": ["python", "-c", "import time; time.sleep(1200)"],
                        }
                    ],
                },
            },
            _request_timeout=TIMEOUT,
        )
    kubectl(
        namespace, "wait", "--for=condition=Ready", "pods", "--all", "--timeout=120s", timeout=130
    )
    config = kubectl(namespace, "exec", "client", "--", "cat", "/etc/resolv.conf")
    suffix = next(domain for domain in config.split() if domain.startswith(f"{namespace}.svc."))
    return namespace, sdk, core, suffix


@pytest.mark.parametrize("action", ["error", "random"])
@pytest.mark.parametrize("pattern", ["exact", "prefix", "placeholder"])
def test_dns_target_control_and_restoration(dns_lab, action, pattern):
    namespace, sdk, core, suffix = dns_lab
    # Use different names between experiments. The DNS server caches synthetic
    # answers even after the original Pod has switched back to its normal resolver.
    services = (f"target-{action}-{pattern}", f"control-{action}-{pattern}")
    baseline = []
    for name in services:
        service = core.create_namespaced_service(
            namespace,
            {"metadata": {"name": name}, "spec": {"ports": [{"port": 80}]}},
            _request_timeout=TIMEOUT,
        )
        baseline.append(service.spec.cluster_ip)
    domains = [f"{name}.{suffix}" for name in services]

    def resolve(pod):
        result = json.loads(
            kubectl(namespace, "exec", pod, "--", "python", "-c", _RESOLVE, *domains, timeout=15)
        )
        logger.info("A records for %s from %s: %s", services, pod, result)
        return result

    patterns = {
        "exact": domains[0],
        "prefix": f"{services[0]}.{namespace}.*",
        "placeholder": domains[0].replace("target", "targe?", 1),
    }
    factory = DNSChaos.create_error if action == "error" else DNSChaos.create_random
    fault = factory(
        selector(namespace, "client"),
        patterns=[patterns[pattern]],
        namespace=namespace,
        container_names=["resolver"],
        duration="60s",
    )

    def effect():
        target, peer = resolve("client")
        assert peer == baseline[1]
        if action == "error":
            return target == "SERVFAIL"
        return target != baseline[0] and ipaddress.ip_address(target).version == 4

    for pod in ("client", "control"):
        eventually(lambda pod=pod: resolve(pod), baseline)
    with ChaosController(sdk) as controller:
        controller.inject(fault, verify_effect=effect)
        assert resolve("control") == baseline
        assert effect()
    assert_deleted(sdk, fault)
    for pod in ("client", "control"):
        eventually(lambda pod=pod: resolve(pod), baseline, timeout=15)
