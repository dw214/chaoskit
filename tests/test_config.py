from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError

import pytest

from chaos_sdk.config import ChaosConfig, config


@pytest.fixture(autouse=True)
def restore_config():
    ChaosConfig.reset()
    yield
    ChaosConfig.reset()


def test_config_reset_keeps_imported_references_and_old_snapshots_stable():
    assert config is ChaosConfig.get_instance() is ChaosConfig()
    before = config.snapshot()
    config.update(wait_timeout=5, api_version="v2")
    after = config.snapshot()
    ChaosConfig.reset()
    assert config is ChaosConfig.get_instance()
    assert config.snapshot() == before
    assert after.wait_timeout == 5
    assert after.api_version == "v2"
    with pytest.raises(FrozenInstanceError):
        after.wait_timeout = 1


@pytest.mark.parametrize(
    "invalid",
    [
        {"retry_max_attempts": 0},
        {"retry_max_attempts": 2.1},
        {"retry_max_attempts": True},
        {"retry_backoff_multiplier": -1},
        {"retry_min_wait": -1},
        {"retry_max_wait": 0.5},
        {"request_timeout": float("inf")},
        {"poll_interval": float("nan")},
        {"poll_interval": True},
        {"poll_interval": 0},
        {"wait_timeout": -1},
        {"api_group": "invalid/name"},
        {"api_version": ""},
        {"kubeconfig_path": " "},
        {"reset": 1},
        {"misspelled": 1},
    ],
)
def test_invalid_updates_are_atomic(invalid):
    before = config.snapshot()
    with pytest.raises(ValueError):
        config.update(**{"api_group": "custom.io", **invalid})
    assert config.snapshot() == before


def test_direct_assignment_and_constructor_validate_settings():
    assert ChaosConfig(wait_timeout=11) is config
    assert config.wait_timeout == 11
    config.poll_interval = 0.2
    assert config.snapshot().poll_interval == 0.2
    with pytest.raises(ValueError):
        config.poll_interval = 0
    with pytest.raises(AttributeError):
        config.update = 1
    with pytest.raises(AttributeError):
        _ = config.unknown
    config.update(kubeconfig_path="/private/path")
    assert "/private/path" not in repr(config)


def test_concurrent_updates_never_expose_partial_state():
    def update_pair(number):
        instance = ChaosConfig.get_instance()
        instance.update(retry_min_wait=number, retry_max_wait=number)
        snapshot = instance.snapshot()
        assert snapshot.retry_min_wait == snapshot.retry_max_wait
        return instance

    with ThreadPoolExecutor(max_workers=8) as executor:
        assert set(executor.map(update_pair, range(128))) == {config}
