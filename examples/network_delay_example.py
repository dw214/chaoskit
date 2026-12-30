"""Add network latency and jitter to one Pod for a bounded interval."""

from functools import partial

from chaos_sdk import NetworkChaos

if __name__ == "__main__":
    from _demo import run

    run(partial(NetworkChaos.create_delay, latency="100ms", jitter="10ms", duration="30s"))
