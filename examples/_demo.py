"""Command-line entry point shared by the three example experiments."""

import argparse
import json
import time
from typing import Callable

from chaos_sdk import BaseChaos, ChaosController, ChaosSelector


def run(factory: Callable[..., BaseChaos]) -> None:
    parser = argparse.ArgumentParser(description="Preview a single-pod Chaos Mesh experiment")
    parser.add_argument("--namespace", default="chaos-lab")
    parser.add_argument("--pod", default="web-0")
    parser.add_argument("--kubeconfig", help="Check admission on this test cluster")
    parser.add_argument("--apply", action="store_true", help="Inject after admission succeeds")
    args = parser.parse_args()
    if args.apply and not args.kubeconfig:
        parser.error("--apply requires an explicit --kubeconfig")

    experiment = factory(
        selector=ChaosSelector.from_pods(args.namespace, [args.pod]),
        namespace=args.namespace,
    )
    if not args.kubeconfig:
        print(json.dumps(experiment.to_crd(), indent=2))
        return

    with ChaosController(kubeconfig_path=args.kubeconfig) as controller:
        admitted = controller.manager.dry_run(experiment)
        print(json.dumps(admitted["spec"], indent=2))
        if args.apply:
            controller.inject(experiment, timeout=20)
            print(f"Injected {experiment.kind}/{experiment.name} into {args.namespace}/{args.pod}")
            if experiment.duration:
                time.sleep(5)  # Observe the target from a separate client before cleanup.
