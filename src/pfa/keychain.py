"""Statement passwords live in the macOS Keychain, never in a file.

Add one with::

    security add-generic-password -s pfa-enbd -a "$USER" -w
"""

from __future__ import annotations

import subprocess
import sys

from .parsers.base import ParseError


def find_password(service: str) -> str:
    if sys.platform != "darwin":
        raise ParseError(
            f"a PDF password is configured (keychain = {service!r}) but the macOS Keychain "
            "is only available on a Mac"
        )
    proc = subprocess.run(
        ["security", "find-generic-password", "-s", service, "-w"], capture_output=True, text=True
    )
    if proc.returncode != 0:
        raise ParseError(
            f"no Keychain item for service {service!r}. Add it with: "
            f'security add-generic-password -s {service} -a "$USER" -w'
        )
    return proc.stdout.rstrip("\n")
