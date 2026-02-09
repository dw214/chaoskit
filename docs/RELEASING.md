# Releasing

This project publishes the PyPI package `chaos-sdk`.

## 1. Pre-release Checklist

- Ensure versions match:
  - `pyproject.toml` -> `[project].version`
  - `chaos_sdk/__init__.py` -> `__version__`
- Update `CHANGELOG.md`.
- Run local checks:

```bash
python -m compileall chaos_sdk scripts
ruff check .
black --check .
mypy chaos_sdk
```

## 2. Build and Upload

TestPyPI:

```bash
python scripts/publish.py test
```

Production PyPI:

```bash
python scripts/publish.py prod
```

Optional flags:

- `--skip-checks`: skip pre-publish checks.
- `--auto-tag`: create git tag `v<version>`.

## 3. Verify Install

```bash
pip install chaos-sdk==<version>
python -c "import chaos_sdk; print(chaos_sdk.__version__)"
```
