# Contributing

This project welcomes contributions.

## Pull Requests

Please test your changes before opening a Pull Request.
If you need help testing, open a Draft Pull Request.

This project uses `uv`.
Be sure that your changes follow lint and formatting rules:

- `uv run ruff check`
- `uv run ruff format`

These are required to pass in CI before merging.

Tests and coverage:

- `uv run --group test pytest --cov`

The tests cover the gas index algorithm and the Klipper-free core. The
Klipper-facing driver in `__init__.py` is not covered, so test changes there
on a real printer.

## Issues

Please include all relevant version information, configuration, and reproduction steps when submitting an issue.
