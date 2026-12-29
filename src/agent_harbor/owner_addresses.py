"""The owner's own mail addresses (one definition; connectors/mail_store.OWNER_ADDRESSES is this).
A constant module the coordinator may import (Rule 1: mail_store itself starts processes)."""

from agent_harbor.personal import SETTINGS

OWNER_ADDRESSES = SETTINGS.mail_addresses
