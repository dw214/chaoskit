"""HTTPChaos abort example."""

from chaos_sdk import ChaosController, ChaosSelector, HTTPChaos, HTTPChaosTarget


def main() -> None:
    selector = ChaosSelector.from_labels(
        labels={"app": "gateway"},
        namespaces=["default"],
    )

    chaos = HTTPChaos.create_abort(
        selector=selector,
        target=HTTPChaosTarget.REQUEST,
        port=8080,
        duration="30s",
    )

    with ChaosController() as controller:
        controller.inject(chaos, wait=True)
        print(f"Injected HTTPChaos: {chaos.name}")


if __name__ == "__main__":
    main()
