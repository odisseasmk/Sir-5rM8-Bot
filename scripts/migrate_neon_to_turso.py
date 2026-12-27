#!/usr/bin/env python3
"""Compatibility entry point. The guarded transfer replaces the old upsert script."""
from pathlib import Path
import runpy

if __name__ == "__main__":
    runpy.run_path(str(Path(__file__).with_name("transfer_database.py")), run_name="__main__")
