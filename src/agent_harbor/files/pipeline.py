"""Shared context of the pipeline steps (front, exit, catalog, index files)."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field

from agent_harbor.files import spool
from agent_harbor.files.crypto import Age
from agent_harbor.files.homedata import HomeData
from agent_harbor.files.resources import ResourceGate
from agent_harbor.files.rules import NoRules, RuleLookup
from agent_harbor.files.settings import FilesConfig
from agent_harbor.files.store import FilesDB

log = logging.getLogger("agent_harbor.files")


@dataclass
class Pipeline:
    cfg: FilesConfig
    db: FilesDB
    homedata: HomeData
    rules: RuleLookup = field(default_factory=NoRules)
    gate: ResourceGate | None = None
    # scopes whose INDEX files need a rebuild (service rebuilds at most every 5 min)
    dirty_scopes: set[str] = field(default_factory=set)
    _dirty_lock: threading.Lock = field(default_factory=threading.Lock)
    # serializes state changes of files (proposal, decision, filing): the API's decision threads
    # and the service loop's resume of `filing` rows must never copy the same file at once
    work_lock: threading.RLock = field(default_factory=threading.RLock)
    # W18: age encryption at rest (public key from config; private key only from the Keychain)
    age: Age | None = None

    def __post_init__(self) -> None:
        if self.age is None:
            self.age = Age.from_config(self.cfg)

    def mark_dirty(self, scope: str) -> None:
        with self._dirty_lock:
            self.dirty_scopes.add(scope)

    def take_dirty(self) -> set[str]:
        with self._dirty_lock:
            out, self.dirty_scopes = self.dirty_scopes, set()
        return out

    def owner_caller(self, file_id: int) -> str | None:
        """The caller of the first arrival: it gets the file's events (proposal, filed...)."""
        r = self.db.one(
            "SELECT caller FROM file_source WHERE file_id = ? ORDER BY source_id LIMIT 1", (file_id,)
        )
        return r["caller"] if r else None

    def emit(
        self, kind: str, file_id: int, payload: dict, caller: str | None = None, key: str | None = None
    ) -> None:
        caller = caller or self.owner_caller(file_id)
        if not caller:
            return
        if "handoff" not in payload and file_id:
            # W10: the caller maps events to its own message by the hand-off id it chose (the
            # first arrival of this caller); file ids are only known to it after the first event
            r = self.db.one(
                "SELECT handoff_id FROM file_source WHERE file_id = ? AND caller = ? ORDER BY source_id"
                " LIMIT 1",
                (file_id, caller),
            )
            if r is not None and r["handoff_id"]:
                payload = {**payload, "handoff": r["handoff_id"]}
        try:
            spool.emit(self.cfg.spool_out, caller, kind, file_id, payload, key=key)
        except OSError:
            log.exception("could not write %s event for file %s", kind, file_id)
