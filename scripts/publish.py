#!/usr/bin/env python3
"""Build and check by default. Only explicit test/prod modes upload artifacts."""

import argparse
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


def run(*command: str) -> str:
    """Use the selected Python environment for all tools and stop on the first failure."""
    capture = command[0] == "git"
    result = subprocess.run(command, cwd=ROOT, check=True, text=True, capture_output=capture)
    return (result.stdout or "").strip()


def check_source() -> None:
    run(PYTHON, "-m", "ruff", "check", ".")
    run(PYTHON, "-m", "black", "--check", ".")
    run(PYTHON, "-m", "mypy", "chaos_sdk", "scripts/publish.py")
    run(PYTHON, "-m", "pytest", "-m", "not live", "--cov=chaos_sdk", "--cov-fail-under=95")


def build(directory: Path) -> Tuple[str, Path, Path]:
    """Build a wheel from the sdist in a fresh directory and check both packages."""
    run(PYTHON, "-m", "build", "--no-isolation", "--outdir", str(directory))
    wheels = list(directory.glob("chaos_sdk-*.whl"))
    if len(wheels) != 1:
        raise RuntimeError("Expected one chaos-sdk wheel")
    wheel = wheels[0]
    version = wheel.name.split("-")[1]
    sdist = directory / f"chaos_sdk-{version}.tar.gz"
    if not sdist.is_file():
        raise RuntimeError(f"Missing matching source distribution {sdist.name}")
    run(PYTHON, "-m", "twine", "check", "--strict", str(wheel), str(sdist))
    # Isolated mode excludes the checkout and PYTHONPATH from the import search.
    run(
        PYTHON,
        "-I",
        "-c",
        "import sys, zipfile\n"
        "wheel, version = sys.argv[1:]\n"
        "sys.path.insert(0, wheel)\n"
        "import chaos_sdk\n"
        "assert chaos_sdk.__file__.startswith(wheel)\n"
        "assert chaos_sdk.__version__ == version\n"
        "assert 'chaos_sdk/py.typed' in zipfile.ZipFile(wheel).namelist()\n",
        str(wheel),
        version,
    )
    return version, wheel, sdist


def check_tag(tag: str) -> None:
    if run("git", "status", "--porcelain"):
        raise RuntimeError("Cannot tag a dirty checkout")
    if run("git", "tag", "--list", tag):
        raise RuntimeError(f"Tag {tag} already exists")


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", nargs="?", default="check", choices=["check", "test", "prod"])
    parser.add_argument("--skip-checks", action="store_true", help="Skip source checks only")
    parser.add_argument(
        "--auto-tag", action="store_true", help="Tag HEAD after a successful upload"
    )
    args = parser.parse_args(argv)
    if args.auto_tag and args.mode == "check":
        parser.error("--auto-tag requires test or prod")

    if not args.skip_checks:
        check_source()
    with TemporaryDirectory(prefix="chaos-sdk-build-") as staging:
        version, wheel, sdist = build(Path(staging))
        dist = ROOT / "dist"
        dist.mkdir(exist_ok=True)
        for artifact in (wheel, sdist):
            shutil.copy2(artifact, dist)
        print(f"Checked {wheel.name} and {sdist.name} in {dist}")
        if args.mode == "check":
            return

        tag = f"v{version}"
        if args.auto_tag:
            check_tag(tag)
        repository = "testpypi" if args.mode == "test" else "pypi"
        if args.mode == "prod":
            answer = input(
                f"Publish chaos-sdk {version} to production PyPI? Type yes to continue. "
            )
            if answer.strip().lower() != "yes":
                print("Upload cancelled")
                return
        run(PYTHON, "-m", "twine", "upload", "--repository", repository, str(wheel), str(sdist))
        if args.auto_tag:
            run("git", "tag", "-a", tag, "-m", f"Release {version}")


if __name__ == "__main__":
    main()
