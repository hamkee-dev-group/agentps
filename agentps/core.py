"""Core types: the Handler base class, AgentInstance, registry & config loader.

A `Handler` is per-agent code: how to find sessions, parse cwd, build a resume
command. An `AgentInstance` binds a Handler to a specific config dir + env, so
the same Handler can serve multiple installations (e.g. ~/.codex and
~/.codex-api both use the codex Handler).
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator


HOME = Path(os.path.expanduser("~"))
USER_CONFIG_DIR = HOME / ".config" / "agentps"
USER_CONFIG_FILE = USER_CONFIG_DIR / "config.toml"
USER_HANDLERS_DIR = USER_CONFIG_DIR / "handlers"


class ResumeUnavailable(Exception):
    """A handler cannot build a resume command it is certain targets the asked-
    for session. Always better than launching a different one."""


class Handler:
    """Subclass this once per agent. Built-ins live in agentps/handlers/.
    User handlers live in ~/.config/agentps/handlers/ and shadow built-ins of
    the same name (with a stderr warning).

    Each method receives the `AgentInstance` so the same Handler can serve
    multiple installations.
    """

    name: str = ""                       # canonical name; matches `handler =` in config
    detect_substrings: list[str] = []    # in addition to f"/{config_dir.name}/"
    # True when resume selects by position rather than by id, so a command
    # built now points at a different session once the ordering changes.
    # Copied and printed commands are routed through `agentps resume` instead.
    resume_by_position: bool = False

    def find_sessions(self, instance: "AgentInstance") -> Iterator[dict]:
        """Yield session dicts: {session, session_path, cwd, last_used, title}.
        `title` is one line naming the session — the agent's own title where
        it keeps one, else the last thing the user typed — or None."""
        return iter(())

    def default_dirs(self, base: Path | None = None) -> tuple[Path, Path]:
        """(sessions_dir, config_dir) for this handler, rooted at `base` when
        the user points an [[extra]] at another install. Required: a handler
        without it cannot be placed on disk and is skipped by build_registry."""
        raise NotImplementedError

    def session_for_pid(self, instance: "AgentInstance", cwd: str | None,
                        started) -> Path | None:
        """Pick the session this live process is using. Default: the freshest
        session whose cwd matches."""
        if not cwd:
            return None
        best = None
        best_mtime = -1.0
        for s in self.find_sessions(instance):
            if s.get("cwd") != cwd:
                continue
            m = s.get("last_used") or 0
            if m > best_mtime:
                best_mtime = m
                best = s
        return Path(best["session_path"]) if best else None

    def session_from_process(self, instance: "AgentInstance", pid: int,
                             argv: list[str]) -> Path | None:
        """The session this live process is known to hold, from its command
        line or a registry the agent keeps. Consulted before session_for_pid:
        an exact answer beats the cwd guess, which cannot tell apart two agents
        running in one directory."""
        return None

    def live_details(self, instance: "AgentInstance", pid: int) -> dict:
        """Extra facts about a live process, merged into its row. Keys the rest
        of agentps understands: `bg_id` (a background session the agent's own
        tooling addresses by this id) and `name`."""
        return {}

    def open_live_argv(self, instance: "AgentInstance",
                       row: dict) -> list[str] | None:
        """argv that opens a session while it is running elsewhere, such as an
        agent's own attach command. None when there is no such command; a
        plain resume of a running session would start a second writer."""
        return None

    def stop_argv(self, instance: "AgentInstance",
                  row: dict) -> list[str] | None:
        """argv that stops a running session through the agent itself, used by
        `kill` instead of a signal. None to signal the processes directly."""
        return None

    def is_agent_process(self, argv: list[str]) -> bool:
        """False for helper processes that match detection but hold no session
        (daemons, pre-spawned spares). They would otherwise list, and be
        killable, as agents."""
        return True

    def session_stat(self, instance: "AgentInstance",
                     session_path: str) -> tuple[float | None, int | None]:
        """(last_used, owner_uid) for one session. Default: stat the artifact.
        Handlers whose sessions have no file on disk must override this, or the
        LAST_USED and USER columns show '?'."""
        try:
            st = os.stat(session_path)
        except OSError:
            return None, None
        return st.st_mtime, st.st_uid

    def trace_entries(self, instance: "AgentInstance",
                      limit: int) -> Iterator[str]:
        """Yield formatted lines for `--traces` output. Default: re-use
        find_sessions, sorted newest first."""
        from datetime import datetime
        rows = sorted(self.find_sessions(instance),
                      key=lambda s: -(s.get("last_used") or 0))[:limit]
        for s in rows:
            ts = datetime.fromtimestamp(s["last_used"]).strftime("%Y-%m-%d %H:%M")
            yield f"  {ts}  {s.get('cwd') or '?'}  [{s['session']}]"

    def resume_argv(self, instance: "AgentInstance", sid: str,
                    session_path: str,
                    live_argv: list[str] | None = None) -> list[str]:
        """argv to relaunch this session. `live_argv` is the cmdline of the
        currently-running process if there is one, so handlers can replay
        launch flags that aren't persisted (e.g. gemini's -y/yolo)."""
        return [self.name, "--resume", sid]

    def delete_session(self, instance: "AgentInstance", sid: str,
                       session_path: str) -> None:
        """Remove the session. Default: rmtree if dir, else unlink. Codex
        overrides to also nuke the SQLite row."""
        p = Path(session_path)
        if p.is_dir():
            shutil.rmtree(p)
        else:
            p.unlink()


@dataclass
class AgentInstance:
    name: str                                          # display label
    handler: Handler
    sessions_dir: Path
    config_dir: Path
    env: dict[str, str] = field(default_factory=dict)

    @property
    def detect_substrings(self) -> list[str]:
        """Detection substrings: dir-derived + handler defaults."""
        return [f"/{self.config_dir.name}/", *self.handler.detect_substrings]


_HANDLERS: dict[str, Handler] = {}


def register(handler: Handler) -> None:
    """Register a Handler. User handlers shadow built-ins (with a warning)."""
    if handler.name in _HANDLERS:
        prev = _HANDLERS[handler.name]
        if prev is not handler:
            print(f"agentps: handler {handler.name!r} shadowed by {handler!r}",
                  file=sys.stderr)
    _HANDLERS[handler.name] = handler


def get_handler(name: str) -> Handler | None:
    return _HANDLERS.get(name)


def known_handlers() -> dict[str, Handler]:
    return dict(_HANDLERS)


def _load_handlers_from_dir(dir_path: Path, kind: str) -> None:
    """Import every .py in dir_path; each must expose a top-level HANDLER."""
    if not dir_path.is_dir():
        return
    for f in sorted(dir_path.glob("*.py")):
        if f.name.startswith("_"):
            continue
        modname = f"agentps._{kind}_{f.stem}"
        spec = importlib.util.spec_from_file_location(modname, f)
        if not spec or not spec.loader:
            continue
        try:
            mod = importlib.util.module_from_spec(spec)
            # Registered before execution: dataclasses, pickling and any
            # self-import inside the handler need to find it by name.
            sys.modules[modname] = mod
            spec.loader.exec_module(mod)
        except Exception as e:
            sys.modules.pop(modname, None)
            print(f"agentps: failed to load {kind} handler {f}: {e}",
                  file=sys.stderr)
            continue
        h = getattr(mod, "HANDLER", None)
        if isinstance(h, Handler):
            register(h)
        else:
            print(f"agentps: {f} has no top-level HANDLER (skipped)",
                  file=sys.stderr)


def load_builtin_handlers() -> None:
    """Import the built-in handlers package. Each module registers itself."""
    from . import handlers  # noqa: F401


def load_user_handlers() -> None:
    """Load user handlers from ~/.config/agentps/handlers/."""
    _load_handlers_from_dir(USER_HANDLERS_DIR, "user")


@dataclass
class UISettings:
    sort: str = "date"
    date: str = "%m-%d-%Y"
    delay: float = 60.0


@dataclass
class Config:
    ui: UISettings = field(default_factory=UISettings)
    extras: list[dict] = field(default_factory=list)


def load_config(path: Path | None = None) -> Config:
    """Load ~/.config/agentps/config.toml (or the given path). Missing file
    is fine — defaults stand."""
    p = path or USER_CONFIG_FILE
    if not p.is_file():
        return Config()
    try:
        with open(p, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        print(f"agentps: failed to read {p}: {e}", file=sys.stderr)
        return Config()

    cfg = Config()
    ui = data.get("ui") or {}
    if "sort" in ui:
        cfg.ui.sort = str(ui["sort"])
    if "date" in ui:
        cfg.ui.date = str(ui["date"])
    if "delay" in ui:
        try:
            cfg.ui.delay = float(ui["delay"])
        except (TypeError, ValueError):
            pass
    cfg.extras = list(data.get("extra") or [])
    return cfg


def _expand(p: str) -> Path:
    """Expand ~ and $VAR in a path."""
    return Path(os.path.expandvars(os.path.expanduser(p)))


def build_registry(cfg: Config | None = None) -> list[AgentInstance]:
    """Construct the list of AgentInstances: built-in defaults + [[extra]]."""
    cfg = cfg or load_config()
    instances: list[AgentInstance] = []

    for name, handler in known_handlers().items():
        try:
            sessions_dir, config_dir = handler.default_dirs()
        except NotImplementedError:
            print(f"agentps: handler {name!r} has no default_dirs(); skipped",
                  file=sys.stderr)
            continue
        instances.append(AgentInstance(
            name=name,
            handler=handler,
            sessions_dir=sessions_dir,
            config_dir=config_dir,
        ))

    for row in cfg.extras:
        try:
            handler_name = row.get("handler") or row.get("name")
            handler = _HANDLERS.get(handler_name)
            if handler is None:
                print(f"agentps: unknown handler {handler_name!r} in config "
                      f"(known: {sorted(_HANDLERS)})", file=sys.stderr)
                continue
            display = row.get("name") or handler_name
            base_dir = _expand(row["dir"])
            sessions_dir, config_dir = handler.default_dirs(base_dir)
            env = {str(k): str(v) for k, v in (row.get("env") or {}).items()}
            instances.append(AgentInstance(
                name=display,
                handler=handler,
                sessions_dir=sessions_dir,
                config_dir=config_dir,
                env=env,
            ))
        except KeyError as e:
            print(f"agentps: skipping extra (missing key {e}): {row}",
                  file=sys.stderr)

    return instances


def all_instances(cfg: Config | None = None) -> list[AgentInstance]:
    """Convenience: load handlers (once), build the registry."""
    if not _HANDLERS:
        load_builtin_handlers()
        load_user_handlers()
    return build_registry(cfg)


def detect_handler(pid: int, registry: Iterable[AgentInstance],
                   loose: bool = False) -> Handler | None:
    """Return the Handler this PID belongs to, or None. Handler-level
    detection — instance/variant disambiguation happens later via
    session_for_pid."""
    from .proc import proc_cmdline, proc_comm, proc_exe

    cmdline = proc_cmdline(pid)
    if not cmdline:
        return None
    comm = proc_comm(pid)
    exe = proc_exe(pid) or ""
    base0 = os.path.basename(cmdline[0]) if cmdline else ""

    # The Claude rpc daemon lives under the claude tree but is not an agent:
    #   ~/.claude/remote/srv/<hash>/server --serve --socket ...
    # Matched on the enclosing remote/ directory as well as the name, so an
    # unrelated binary that happens to be called "server" is still inspected.
    if os.path.basename(exe) == "server" and "/remote/" in exe:
        return None

    handlers = {inst.handler for inst in registry}
    by_name = {h.name: h for h in handlers}

    # Build the set of binary paths to inspect, expanding node/bun/deno
    # wrappers to also consider argv[1] (the JS entry point — which is the
    # actual agent for things like /usr/bin/gemini).
    binary_paths = [exe, cmdline[0]]
    is_nodey = (
        comm in ("node", "bun", "deno")
        or os.path.basename(exe) in ("node", "bun", "deno")
        or base0 in ("node", "bun", "deno")
    )
    if is_nodey and len(cmdline) >= 2:
        binary_paths.append(cmdline[1])

    if comm in by_name:
        return by_name[comm]
    for bp in binary_paths:
        bn = os.path.basename(bp) if bp else ""
        if bn in by_name:
            return by_name[bn]

    # Substring match. Longest substring wins so /.claude-api/ beats /.claude/
    # if both are configured (they don't actually overlap, but be safe).
    matches: list[tuple[int, Handler]] = []
    for inst in registry:
        for sub in inst.detect_substrings:
            for bp in binary_paths:
                if bp and sub in bp:
                    matches.append((len(sub), inst.handler))
    if matches:
        matches.sort(reverse=True)
        return matches[0][1]

    if loose:
        for inst in registry:
            if any(os.path.basename(a) == inst.name for a in cmdline):
                return inst.handler
    return None


def instance_for_pid(handler: Handler, registry: Iterable[AgentInstance],
                     cwd: str | None, started, pid: int | None = None,
                     argv: list[str] | None = None
                     ) -> tuple[AgentInstance | None, Path | None]:
    """Given the handler that owns this PID, pick which AgentInstance (variant)
    holds the live session. A session the process is known to hold wins over
    the cwd guess. Falls back to the first instance with this handler when no
    session matches."""
    registry = list(registry)
    if pid is not None:
        for inst in registry:
            if inst.handler is not handler:
                continue
            sess = handler.session_from_process(inst, pid, argv or [])
            if sess is not None:
                return inst, sess
    fallback: AgentInstance | None = None
    for inst in registry:
        if inst.handler is not handler:
            continue
        if fallback is None:
            fallback = inst
        sess = handler.session_for_pid(inst, cwd, started)
        if sess is not None:
            return inst, sess
    return fallback, None


# Session files and folders the caller may not read (a sandbox that hides another
# project's transcripts, a chmod-000 file). Each is skipped and only counted:
# its name is somebody else's business, and one of them must never end a listing.
_unreadable = [0]


def note_unreadable(n: int = 1) -> None:
    _unreadable[0] += n


def take_unreadable() -> int:
    """The count since the last call, and reset it."""
    n, _unreadable[0] = _unreadable[0], 0
    return n
