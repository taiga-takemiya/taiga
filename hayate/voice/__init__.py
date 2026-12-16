"""Voice input: everything runs on this PC (see ``controller``).

This module stays light: importing it loads none of the optional speech packages.
"""

from __future__ import annotations


class VoiceUnavailable(ImportError):
    """A speech package is installed but cannot be loaded on this PC.

    For example a DLL that is missing or blocked ("DLL load failed while importing ..."),
    or a damaged installation. Unlike a package that is simply not installed (the user
    chose to install Hayate without voice), the user has to be told about this.
    ``reason`` is the exception's type name only: its text can hold the user's paths.
    """

    def __init__(self, package: str, reason: str):
        super().__init__(f"{package} cannot be loaded ({reason})")
        self.package = package
        self.reason = reason
