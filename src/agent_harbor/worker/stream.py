"""Task 0134 (WP5, chat experience design 4.3): the streaming interface of a chat turn.

Every runner that produces a chat reply (the `claude -p` path in runner_claude, WP6's API fast
path) reports what the owner should see while it works through ONE object, a StreamSink:

    from agent_harbor.worker import stream

    sink = stream.sink_of(tick)          # the daemon attaches it to the tick; NullSink otherwise
    sink.status(stream.tool_status_line("calendar", sink.lang))   # or simply sink.tool("calendar")
    sink.text("Tienes dos reuniones")    # the FULL text of the answer so far, never a delta
    if sink.stopped:                     # the owner pressed Stop / typed "para": cancel now
        ...cancel the stream / kill the process group and return (the lease is gone)...
    # the final answer still goes through /complete as today (persisted outbox reply)

Rules for every runner:
- `text()` takes the latest full text (a lost post never corrupts anything). Starting a new
  assistant message (after a tool call) may reset it to "" or to the new message's text.
- `status()`/`tool()` take a short line in his language, NEVER tool arguments. `text()` with new
  non-empty text clears the status line (the answer replaced the "checking..." line).
- All calls are cheap and non-blocking (no network on the caller's thread) and never raise.
- `stopped` turns True when the coordinator answers a stream post with 409 (Stop pressed, task
  cancelled, or the lease lost). The runner must stop promptly; nothing is reported after that.
- `close()` is called by the daemon after the run; runners do not need to call it.

Transport (StreamPoster): a daemon thread posts `POST /v1/executions/{id}/stream`
`{fencing_token, seq, text, status, done}` at most every STREAM_MIN_INTERVAL_S while something
changed, and at least every STREAM_KEEPALIVE_S (so a Stop is seen within ~2 s even while a tool runs
silently). The coordinator keeps it in memory only (coordinator/stream_hub.py); the gateway turns it
into Telegram drafts (gateway/drafts.py).
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from typing import Protocol, runtime_checkable

log = logging.getLogger("agent_harbor.worker.stream")

STREAM_MIN_INTERVAL_S = 0.3  # design 4.3: at most one post every 300 ms
STREAM_KEEPALIVE_S = 2.0  # a post even without changes, so a Stop is noticed quickly
MAX_STREAM_TEXT = 8000  # the coordinator accepts up to this; the gateway shows the first 4,000
MAX_STATUS = 200


@runtime_checkable
class StreamSink(Protocol):
    """What a chat runner reports while it works. See the module docstring for the rules."""

    lang: str

    def text(self, full_text: str) -> None: ...

    def status(self, line: str | None) -> None: ...

    def tool(self, name: str, detail: str | None = None) -> None: ...

    @property
    def stopped(self) -> bool: ...

    def close(self) -> None: ...


class NullSink:
    """No streaming (switch off, a batch task, tests): every call is a no-op, never stopped."""

    lang = "es"

    def text(self, full_text: str) -> None:
        pass

    def status(self, line: str | None) -> None:
        pass

    def tool(self, name: str, detail: str | None = None) -> None:
        pass

    @property
    def stopped(self) -> bool:
        return False

    def close(self) -> None:
        pass


def sink_of(tick) -> StreamSink:
    """The stream sink the daemon attached to this run's tick (`tick.stream`), or a NullSink."""
    s = getattr(tick, "stream", None)
    return s if s is not None else NullSink()


# ---- tool status lines (design 4.3: a fixed map, his language, never arguments) -----------------

_LINES = {
    "calendar": ("Revisando tu calendario…", "Checking your calendar…"),
    "reminders": ("Revisando tus recordatorios…", "Checking your reminders…"),
    "mail": ("Buscando en tu correo…", "Searching your mail…"),
    "files": ("Leyendo el archivo…", "Reading the file…"),
    "web": ("Buscando en la web…", "Searching the web…"),
    "matters": ("Revisando tus pendientes…", "Checking your matters…"),
    "memory": ("Revisando lo que recuerdo…", "Checking what I remember…"),
    "weather": ("Revisando el clima…", "Checking the weather…"),
    "messages": ("Revisando tus mensajes…", "Checking your messages…"),
    "browser": ("Abriendo el navegador…", "Opening the browser…"),
    "handoff": ("Pasando esto a un trabajo más largo…", "Handing this to a longer job…"),
    "help": ("Leyendo el manual de la herramienta…", "Reading the tool's manual…"),
    "command": ("Ejecutando un comando…", "Running a command…"),
    "code": ("Editando archivos…", "Editing files…"),
    "think": ("Pensando…", "Thinking…"),
    "tool": ("Trabajando en ello…", "Working on it…"),
}

# tool name (CLI tools, MCP tools, WP6 fast-path tools, catalog CLI binaries) -> line key
_TOOL_KEYS = {
    # WP6 fast-path tools (design 5.2)
    "calendar": "calendar",
    "reminders": "reminders",
    "mail_search": "mail",
    "matters": "matters",
    "memory": "memory",
    "files": "files",
    "weather": "weather",
    "web_search": "web",
    "handoff_to_worker": "handoff",
    "tool_help": "help",
    # Claude Code built-in tools
    "websearch": "web",
    "webfetch": "web",
    "read": "files",
    "glob": "files",
    "grep": "files",
    "ls": "files",
    "edit": "code",
    "multiedit": "code",
    "write": "code",
    "notebookedit": "code",
    "bash": "command",
    "task": "think",
    "agent": "think",
    "todowrite": "think",
    # catalog CLI binaries seen as the first word of a Bash command (tools/)
    "cal": "calendar",
    "harbor-mac": "calendar",
    "rem": "reminders",
    "mail": "mail",
    "gmail": "mail",
    "find-files": "files",
    "harbor-files": "files",
    "messages": "messages",
    "texts": "messages",
    "browser": "browser",
    "harbor-browser": "browser",
}

_MCP_HINTS = (
    ("calendar", "calendar"),
    ("gmail", "mail"),
    ("mail", "mail"),
    ("drive", "files"),
    ("sheets", "files"),
    ("docs", "files"),
    ("search", "web"),
    ("fetch", "web"),
    ("browser", "browser"),
    ("chrome", "browser"),
    ("reminder", "reminders"),
    ("weather", "weather"),
    ("memory", "memory"),
)


def tool_key(name: str | None, detail: str | None = None) -> str:
    """The status-line key for a tool name; `detail` is only a Bash command's first word (basename),
    used to pick the line, never shown."""
    n = (name or "").strip().lower()
    if n == "bash" and detail:
        word = detail.strip().split("/")[-1].lower()
        if word in _TOOL_KEYS and word != "bash":
            return _TOOL_KEYS[word]
    if n in _TOOL_KEYS:
        return _TOOL_KEYS[n]
    if n.startswith("mcp__"):
        for hint, key in _MCP_HINTS:
            if hint in n:
                return key
    return "tool"


def tool_status_line(name: str | None, lang: str = "es", detail: str | None = None) -> str:
    es, en = _LINES[tool_key(name, detail)]
    return en if lang == "en" else es


_ES_HINTS = re.compile(
    r"[ñáéíóú¿¡]|\b(que|qué|el|la|los|las|de|del|por|para|cómo|como|hola|tengo|mañana|hoy|mi|mis|"
    r"tu|tus|está|esta|es|y|una|un|con|sin|cuando|dónde|donde|puedes|quiero)\b",
    re.IGNORECASE,
)
_EN_HINTS = re.compile(
    r"\b(the|is|are|what|how|my|your|please|can|could|today|tomorrow|and|with|when|where|do|does|"
    r"i|you|it|for|to)\b",
    re.IGNORECASE,
)


def guess_lang(text: str | None) -> str:
    """'es' or 'en' for the status lines, from his message (ties: Spanish, his default)."""
    t = (text or "")[:2000]
    es, en = len(_ES_HINTS.findall(t)), len(_EN_HINTS.findall(t))
    return "en" if en > es else "es"


# ---- the poster ------------------------------------------------------------------------------------

PostFn = Callable[[str, dict], object]  # (path, json body) -> httpx.Response-like (status_code)


class StreamPoster:
    """StreamSink that posts the latest state to the coordinator from its own daemon thread.
    `post(path, body)` is the daemon's authenticated POST (same client, same path choice)."""

    def __init__(
        self,
        post: PostFn,
        execution_id: int,
        fencing_token: int,
        lang: str = "es",
        on_stopped: Callable[[], None] | None = None,
        min_interval_s: float = STREAM_MIN_INTERVAL_S,
        keepalive_s: float = STREAM_KEEPALIVE_S,
    ):
        self._post = post
        self.execution_id = int(execution_id)
        self.fencing_token = int(fencing_token)
        self.lang = lang if lang in ("es", "en") else "es"
        self._on_stopped = on_stopped
        self.min_interval_s = min_interval_s
        self.keepalive_s = keepalive_s
        self._cv = threading.Condition()
        self._text = ""
        self._status: str | None = None
        self._dirty = False
        self._closed = False
        self._stopped = False
        self._seq = 0
        self.posts = 0  # number of posts made (tests, logs)
        self._thread = threading.Thread(target=self._loop, name=f"stream-{execution_id}", daemon=True)
        self._thread.start()

    # -- StreamSink --------------------------------------------------------------------------------

    def text(self, full_text: str) -> None:
        t = (full_text or "")[:MAX_STREAM_TEXT]
        with self._cv:
            if t == self._text:
                return
            if t.strip():
                self._status = None  # the answer replaced the "checking..." line
            self._text = t
            self._dirty = True
            self._cv.notify()

    def status(self, line: str | None) -> None:
        s = (line or "").strip()[:MAX_STATUS] or None
        with self._cv:
            if s == self._status:
                return
            self._status = s
            self._dirty = True
            self._cv.notify()

    def tool(self, name: str, detail: str | None = None) -> None:
        self.status(tool_status_line(name, self.lang, detail))

    @property
    def stopped(self) -> bool:
        return self._stopped

    def close(self) -> None:
        """Post the last state once (if it changed) and end the thread. Idempotent."""
        with self._cv:
            if self._closed:
                return
            self._closed = True
            self._cv.notify()
        self._thread.join(timeout=5)

    # -- thread ------------------------------------------------------------------------------------

    def _loop(self) -> None:
        last_post = float("-inf")
        while True:
            with self._cv:
                while True:
                    if self._stopped:
                        return
                    now = time.monotonic()
                    if self._closed:
                        if not self._dirty:
                            return
                        break
                    since = now - last_post
                    if self._dirty and since >= self.min_interval_s:
                        break
                    if since >= self.keepalive_s:
                        break
                    wait = (self.min_interval_s if self._dirty else self.keepalive_s) - since
                    self._cv.wait(timeout=max(0.01, wait))
                self._seq += 1
                body = {
                    "fencing_token": self.fencing_token,
                    "seq": self._seq,
                    "text": self._text,
                    "status": self._status,
                    "done": self._closed,
                }
                self._dirty = False
                closing = self._closed
            last_post = time.monotonic()
            self._send(body)
            if closing:
                return

    def _send(self, body: dict) -> None:
        try:
            r = self._post(f"/v1/executions/{self.execution_id}/stream", body)
            self.posts += 1
            code = getattr(r, "status_code", 200)
        except Exception as e:  # noqa: BLE001 - a lost post is harmless (the next one has it all)
            log.debug("stream post for execution %s failed: %s", self.execution_id, type(e).__name__)
            return
        if code == 409:
            self._stopped = True
            log.info("execution %s: stream stopped (Stop or lease lost)", self.execution_id)
            if self._on_stopped is not None:
                try:
                    self._on_stopped()
                except Exception:  # noqa: BLE001
                    log.exception("stream stop callback failed")


# ---- Claude Code `--output-format stream-json --include-partial-messages` reader ----------------


class StreamJsonParser:
    """Feeds a StreamSink from Claude Code's stream-json lines (2.1.311, WP0 probe 3): text deltas in
    `stream_event` content_block_delta, tool starts in content_block_start. Lines from sub-agents
    (`parent_tool_use_id` set) are ignored. Never raises; the final `result` line is left to
    runner_claude._parse_output (the whole stdout is still collected)."""

    def __init__(self, sink: StreamSink):
        self.sink = sink
        self.current = ""  # text of the assistant message being written
        self._tools: dict[int, tuple[str, list[str]]] = {}  # block index -> (tool name, json parts)
        self.lines = 0

    def feed(self, line: str) -> None:
        self.lines += 1
        try:
            self._feed(line)
        except Exception:  # noqa: BLE001 - a malformed line never breaks the run
            log.debug("stream-json line not understood", exc_info=True)

    def _feed(self, line: str) -> None:
        import json

        line = line.strip()
        if not line.startswith("{"):
            return
        try:
            obj = json.loads(line)
        except ValueError:
            return  # a partial or noisy line
        if not isinstance(obj, dict) or obj.get("parent_tool_use_id"):
            return
        kind = obj.get("type")
        if kind == "stream_event":
            self._event(obj.get("event") or {})
        elif kind == "assistant":
            msg = obj.get("message") or {}
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list):
                text = "".join(
                    c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"
                )
                if text.strip() and len(text) >= len(self.current):
                    self.current = text
                    self.sink.text(self.current)

    def _event(self, ev: dict) -> None:
        et = ev.get("type")
        if et == "message_start":
            self.current = ""
            self._tools.clear()
        elif et == "content_block_start":
            block = ev.get("content_block") or {}
            btype = block.get("type")
            if btype in ("tool_use", "server_tool_use", "mcp_tool_use"):
                name = str(block.get("name") or "tool")
                self._tools[int(ev.get("index") or 0)] = (name, [])
                self.sink.tool(name)
            elif btype == "thinking" and not self.current.strip():
                self.sink.status(tool_status_line("think", self.sink.lang))
        elif et == "content_block_delta":
            d = ev.get("delta") or {}
            if d.get("type") == "text_delta" and isinstance(d.get("text"), str):
                self.current += d["text"]
                self.sink.text(self.current)
            elif d.get("type") == "input_json_delta":
                t = self._tools.get(int(ev.get("index") or 0))
                if t is not None and isinstance(d.get("partial_json"), str) and len(t[1]) < 200:
                    t[1].append(d["partial_json"])
        elif et == "content_block_stop":
            t = self._tools.pop(int(ev.get("index") or 0), None)
            if t is not None and t[0].lower() == "bash":
                word = _first_command_word("".join(t[1]))
                if word:
                    self.sink.tool("Bash", word)


def _first_command_word(partial_json: str) -> str | None:
    """The basename of a Bash command's first word (to choose the status line; never shown)."""
    import json

    try:
        cmd = json.loads(partial_json).get("command")
    except (ValueError, AttributeError):
        return None
    if not isinstance(cmd, str):
        return None
    for tok in cmd.strip().split():
        if "=" in tok and not tok.startswith(("/", ".")):
            continue  # VAR=value prefixes
        return tok.split("/")[-1][:40]
    return None
