"""App-wide configuration constants.

MANIFEST_URL is the link to the dependency manifest (manifest.json) that the first-run
screen's "Install Dependencies" button reads. Paste a Google Drive share link or direct
download link for the file here, for example
    MANIFEST_URL = "https://drive.google.com/file/d/<file id>/view?usp=sharing"
Share the file as "Anyone with the link". Drive share links are turned into direct
download links automatically (core/dependencies.py, drive_direct_url).

Left empty, the app does not crash: Install Dependencies falls back to Sutra's built-in
download sources. For a test build, the SUTRA_MANIFEST_URL environment variable
overrides this value without editing the file.
"""
from __future__ import annotations

import os

MANIFEST_URL = ""


def manifest_url() -> str:
    """The configured manifest link, or "" when none is set."""
    return (os.environ.get("SUTRA_MANIFEST_URL") or MANIFEST_URL or "").strip()
