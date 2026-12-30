"""The release entry point must be safe to exercise in a local checkout."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import publish


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    monkeypatch.setattr(publish, "ROOT", tmp_path)
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "old.whl").write_text("unrelated")
    commands = []

    def record(*args):
        commands.append(args)
        if "build" in args:
            target = Path(args[args.index("--outdir") + 1])
            for name in ("chaos_sdk-1.2.3-py3-none-any.whl", "chaos_sdk-1.2.3.tar.gz"):
                (target / name).touch()
        return ""

    monkeypatch.setattr(publish, "run", record)
    return commands


def test_default_mode_runs_all_checks_without_upload(checkout, tmp_path):
    publish.main([])
    for tool in ("ruff", "black", "mypy", "pytest", "build", "twine"):
        assert any(tool in command for command in checkout)
    assert not any("upload" in command for command in checkout)
    assert (tmp_path / "dist" / "old.whl").read_text() == "unrelated"
    assert len(list((tmp_path / "dist").iterdir())) == 3


def test_testpypi_upload_uses_only_freshly_built_files(checkout):
    publish.main(["test", "--skip-checks", "--auto-tag"])
    (upload,) = [command for command in checkout if "upload" in command]
    assert "testpypi" in upload
    assert {Path(arg).name for arg in upload[-2:]} == {
        "chaos_sdk-1.2.3.tar.gz",
        "chaos_sdk-1.2.3-py3-none-any.whl",
    }
    assert any("twine" in command and "check" in command for command in checkout)
    assert not any("pytest" in command for command in checkout)
    assert "tag" in checkout[-1] and "v1.2.3" in checkout[-1]


def test_production_needs_confirmation(checkout, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    publish.main(["prod"])
    assert not any("upload" in command for command in checkout)


def test_preflight_failure_stops_upload_and_tag(checkout, monkeypatch):
    fail = Mock(side_effect=RuntimeError("failed check"))
    monkeypatch.setattr(publish, "run", fail)
    with pytest.raises(RuntimeError, match="failed check"):
        publish.main(["test", "--auto-tag"])
    fail.assert_called_once()
