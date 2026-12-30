"""Kill one named Pod. Cleanup removes the experiment. The Pod needs its own controller."""

from functools import partial

from chaos_sdk import PodChaos

if __name__ == "__main__":
    from _demo import run

    run(partial(PodChaos.pod_kill, grace_period=5))
