"""The first version of the owner's profile, read from the [profile] section of harbor.toml.

The coordinator writes it once at start when the owner has no profile yet. Every later change goes
through a proposal and the owner's Approve tap.
"""

from __future__ import annotations

from agent_harbor import personal

PERSON = "owner"

SOURCES = ({"path": "harbor.toml", "sections": ["profile"]},)

SEED: dict[str, list[str]] = personal.SETTINGS.profile
