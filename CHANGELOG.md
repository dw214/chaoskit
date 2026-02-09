# Changelog

All notable changes to this project are documented in this file.

## [Unreleased]

### Added

- Added `HTTPChaos` experiment support with typed models for `abort`, `delay`, `replace`, `patch`, and TLS options.
- Added `examples/http_abort_example.py` and README usage section for HTTP chaos.

### Fixed

- Aligned package naming to `chaos-sdk` in README and publishing script.
- Restored Python 3.8 compatibility in `scripts/publish.py` type hints.
- Allowed namespace-only selector validation in `ChaosSelector`.
- Added missing `chaos_sdk/py.typed` marker and packaging include.
