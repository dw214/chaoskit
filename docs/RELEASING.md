# Releasing chaos-sdk

## Prepare the checkout

1. Set the version once in `chaos_sdk/__init__.py`. The build backend reads
   `__version__` without needing a second version in `pyproject.toml`.
2. Review the changelog, migration notes and package contents. Confirm the
   intended commit, branch and destination.
3. Install the development extras in a clean Python 3.12 environment and run
   the [local and integration checks](../CONTRIBUTING.md).

```bash
python -m pip install -e '.[dev]'
python scripts/publish.py check
```

With no arguments the script also runs `check`. It builds a source distribution
and builds the wheel from that distribution. It checks both with Twine, imports
the wheel with an isolated interpreter, and verifies the version and
`chaos_sdk/py.typed`. It copies the two artifacts into `dist/` and leaves
other builds alone.

## Verify the artifacts

Install the exact wheel and the exact source archive in separate clean
environments. Run the import check outside the repository directory so that
Python cannot import the source checkout by accident.

```bash
python -I -c 'import chaos_sdk, importlib.metadata as m; assert m.version("chaos-sdk") == chaos_sdk.__version__'
```

## Upload explicitly

Use Twine's configured credentials. The following commands upload to the
selected repository. Run only the intended one. Production asks for `yes`.

```bash
python scripts/publish.py test
python scripts/publish.py prod
```

Each upload builds a fresh pair in a temporary directory and only submits
that pair. `--skip-checks` bypasses source checks while preserving artifact
validation. `--auto-tag` requires a clean checkout with an unused tag name.
It creates an annotated local tag only after a successful upload. Tag pushes
are separate. Verify the published wheel in a clean environment before rolling
the release out to shared runners.
