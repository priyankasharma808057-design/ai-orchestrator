"""App-wide configuration constants.

MANIFEST_URL is the link to the dependency manifest (manifest.json) that the first-run
screen's "Install Dependencies" button reads. It is a Google Drive download link; the file
must be shared as "Anyone with the link". Drive links are turned into direct download links
automatically (core/dependencies.py, drive_direct_url).

The SUTRA_MANIFEST_URL environment variable overrides it, for a test build, without editing
this file. Set to an empty string, the app does not crash: Install Dependencies falls back
to Sutra's built-in download sources.
"""
from __future__ import annotations

import os

MANIFEST_URL = os.getenv(
    "SUTRA_MANIFEST_URL",
    "https://drive.google.com/uc?export=download&id=1WdgeECLOJQfwccyXBODCTAarqI7x2SOw",
)


def manifest_url() -> str:
    """The configured manifest link, or "" when none is set."""
    return (os.environ.get("SUTRA_MANIFEST_URL") or MANIFEST_URL or "").strip()
