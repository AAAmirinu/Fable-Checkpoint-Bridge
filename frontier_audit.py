#!/usr/bin/env python3
"""Compatibility entrypoint for Frontier Audit Bridge."""

from fable_audit import cli


if __name__ == "__main__":
    raise SystemExit(cli())
