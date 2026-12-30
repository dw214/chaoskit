"""Abort requests to port 8080. Run without arguments to preview the resource."""

from functools import partial

from chaos_sdk import HTTPChaos, HTTPChaosTarget

if __name__ == "__main__":
    from _demo import run

    run(partial(HTTPChaos.create_abort, target=HTTPChaosTarget.REQUEST, port=8080, duration="30s"))
