"""Live-process discovery + on-disk session enumeration. Generic; iterates
over the AgentInstance registry and lets each handler do the work."""

from __future__ import annotations

import os
import pwd
import stat
from pathlib import Path

from .core import (AgentInstance, all_instances, detect_handler, instance_for_pid,
                   note_unreadable, take_unreadable)
from .format import fmt_age
from .proc import (parent_chain, proc_cmdline, proc_cwd, proc_environ,
                   proc_start_ticks, proc_starttime, proc_state, proc_status,
                   tmux_panes)


def _user_for_uid(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return "?"


# Ancestors that only tell you a shell was involved, never who started the run.
_TRANSPARENT_PARENTS = {
    "bash", "sh", "zsh", "fish", "dash", "ksh", "csh", "tcsh",
    "su", "sudo", "env", "nohup", "setsid", "timeout", "xargs",
}


def _where_from_chain(pid: int, panes: dict[int, str]) -> tuple[str, str | None]:
    """(display, tmux_target). Falls back to naming whatever launched the agent
    — systemd, cron, a script — because a headless run has no pane to report
    and '-' answers nothing."""
    # An agent started as the pane's own command (`tmux new-window claude`) is
    # the pane process itself, so it never appears among its ancestors.
    if pid in panes:
        return f"tmux:{panes[pid]}", panes[pid]
    chain = parent_chain(pid)
    for ppid, pcomm in chain:
        if ppid in panes:
            return f"tmux:{panes[ppid]}", panes[ppid]
        if pcomm.startswith("tmux"):
            return "tmux", None
        if pcomm in ("screen", "SCREEN"):
            return "screen", None
        if pcomm == "sshd":
            return "ssh", None
    for _, pcomm in chain:
        if pcomm and pcomm not in _TRANSPARENT_PARENTS:
            return f"via:{pcomm}", None
    return "-", None


def discover(registry: list[AgentInstance] | None = None,
             loose: bool = False) -> list[dict]:
    """Walk /proc and return one row per live agent process."""
    registry = registry if registry is not None else all_instances()
    panes = tmux_panes()
    rows: list[dict] = []
    pid_to_handler: dict[int, object] = {}
    pid_to_ppid: dict[int, int] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)

        handler = detect_handler(pid, registry, loose=loose)
        if handler is None:
            continue
        argv = proc_cmdline(pid)
        if not handler.is_agent_process(argv):
            continue

        cwd = proc_cwd(pid)
        start = proc_starttime(pid)
        st = proc_status(pid)
        try:
            uid = int(st.get("Uid", "0").split()[0])
        except ValueError:
            uid = 0
        user = _user_for_uid(uid)
        try:
            ppid = int(st.get("PPid", "0"))
        except ValueError:
            ppid = 0

        # A session we may not read is counted and left out of this row,
        # never allowed to end the whole listing.
        try:
            instance, sess = instance_for_pid(handler, registry, cwd, start,
                                              pid=pid, argv=argv)
        except OSError:
            note_unreadable()
            instance, sess = None, None
        agent_name = instance.name if instance else handler.name
        last_used = None
        details = {}
        try:
            if sess and instance:
                last_used, _ = instance.handler.session_stat(instance, str(sess))
            if instance:
                details = instance.handler.live_details(instance, pid)
        except OSError:
            note_unreadable()
        where, pane = _where_from_chain(pid, panes)
        if details.get("bg_id") and not pane:
            where = f"bg:{details['bg_id']}"
        rows.append({
            "agent": agent_name,
            "pid": pid,
            "user": user,
            "cwd": cwd or "?",
            "start": start.isoformat() if start else None,
            "age": fmt_age(start),
            "state": proc_state(pid),
            "session": sess.name if sess else None,
            "session_path": str(sess) if sess else None,
            "last_used": last_used,
            "title": None,
            "where": where,
            "pane": pane,
            "live_argv": argv or None,
            "start_ticks": proc_start_ticks(pid),
            **details,
        })
        pid_to_handler[pid] = handler
        pid_to_ppid[pid] = ppid

    rows = [r for r in rows
            if not _is_relaunch_child(r, pid_to_handler, pid_to_ppid)]
    rows = _merge_by_session(rows)
    rows.sort(key=lambda a: (a["agent"], a["pid"]))
    return rows


# Gemini's bootstrap re-executes itself as a child, so parent and child are
# both gemini and stand for one user-facing session. The child is marked by
# GEMINI_CLI_NO_RELAUNCH in its environment; the heap flag is only added when
# the machine has memory to spare, so it is a fallback for unreadable environ.
# Requiring the parent to be the same agent keeps a genuinely nested session —
# an agent launched from inside another agent's shell — from being swallowed.
_RELAUNCH_ENV = "GEMINI_CLI_NO_RELAUNCH"
_RELAUNCH_FLAG = "--max-old-space-size"


def _is_relaunch_child(row, pid_to_handler, pid_to_ppid) -> bool:
    pid = row["pid"]
    parent = pid_to_ppid.get(pid, 0)
    if pid_to_handler.get(parent) is not pid_to_handler.get(pid):
        return False
    if proc_environ(pid).get(_RELAUNCH_ENV) == "true":
        return True
    return any(_RELAUNCH_FLAG in a for a in (row.get("live_argv") or []))


# Most-active-wins, so a session with one running process reads as running.
# Reporting only the lowest PID's state would call a busy session idle.
_STATE_RANK = {"R": 5, "D": 4, "S": 3, "T": 2, "Z": 1}


def _busiest(a: str | None, b: str | None) -> str:
    return max((a or ""), (b or ""), key=lambda s: _STATE_RANK.get(s, 0))


def _merge_by_session(rows: list[dict]) -> list[dict]:
    """Collapse processes sharing one session into a single row. opencode opens
    a process per attached client, so one session can show three PIDs. Rows with
    no session resolved stay separate — they are distinct unknowns."""
    merged: dict[str, dict] = {}
    out: list[dict] = []
    # Lowest PID first, so the row we keep and the PID we show describe the
    # same process — its cwd, tmux pane and cmdline stay consistent.
    for r in sorted(rows, key=lambda r: r["pid"]):
        key = r.get("session_path")
        r["pid_ticks"] = {r["pid"]: r.pop("start_ticks", None)}
        if not key:
            r["pids"] = [r["pid"]]
            out.append(r)
            continue
        first = merged.get(key)
        if first is None:
            r["pids"] = [r["pid"]]
            merged[key] = r
            out.append(r)
        else:
            first["pids"].append(r["pid"])
            first["pid_ticks"].update(r["pid_ticks"])
            first["state"] = _busiest(first.get("state"), r.get("state"))
            # Details may come from any process of the session: a background
            # claude session's registry entry is the worker's, while the row
            # kept is its lower-numbered pty host.
            for k in ("bg_id", "name"):
                if r.get(k) and not first.get(k):
                    first[k] = r[k]
            if first.get("bg_id") and not first.get("pane"):
                first["where"] = f"bg:{first['bg_id']}"
    for r in out:
        r["pids"].sort()
        r["pid"] = r["pids"][0]
    return out


def enumerate_sessions(registry: list[AgentInstance] | None = None
                       ) -> list[dict]:
    """Every session artifact on disk, regardless of whether a process is
    alive."""
    registry = registry if registry is not None else all_instances()
    out: list[dict] = []
    for inst in registry:
        try:
            for s in inst.handler.find_sessions(inst):
                out.append({
                    "agent": inst.name,
                    **s,
                })
        except OSError:
            note_unreadable()       # the rest of this agent's store is unreadable to us
    return out


# How many session files or folders the last discover_all() could not read and
# skipped. A count only: never their names.
last_unreadable = 0


def _cwd_missing(cwd: str | None) -> bool:
    """True only when the recorded cwd is known to be gone. An unrecorded cwd
    ('?') or one we merely cannot stat (permissions, a hung mount) is not
    evidence the project is gone, and --orphans deletes on this answer."""
    if not cwd or cwd == "?":
        return False
    try:
        st = os.stat(cwd)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return not stat.S_ISDIR(st.st_mode)


# The fields of a discover_all() row: the part of agentps another program may rely on.
# Every row has every key; a value the source does not record is None. Live-only keys
# (pid_ticks, pids, live_argv, name) appear only on rows with a running process.
ROW_FIELDS = {
    "agent": "handler name: claude, codex, gemini, opencode, or a user handler's",
    "pid": "the agent's process id, or None for a session on disk with no process",
    "user": "owner of the process, or of the session file; '?' when unknown",
    "cwd": "the session's working directory as the agent recorded it",
    "cwd_missing": "True when that directory no longer exists",
    "start": "process start time (HH:MM, or a date when older); None without a process",
    "age": "how long the process has run; '-' without a process",
    "state": "the process state ('' without a process)",
    "session": "the session's file name (or id) in the agent's own store",
    "session_path": ("the session's stable key: its file on disk for claude, codex and "
                     "gemini. opencode keeps every session in one database, so for it this "
                     "is a synthetic path under its data dir that does not exist; use "
                     "last_used for its time, never stat() it"),
    "last_used": "mtime of the artifact, seconds since the epoch",
    "title": "what the session is about: the agent's own title, else the last prompt",
    "entrypoint": ("what started the session, in the agent's own words (claude's "
                   "entrypoint: cli, sdk-cli, claude-desktop, ...; codex's originator: "
                   "codex_exec, Codex Desktop, ...); None when the agent records none"),
    "where": "where it runs: a tmux pane, a terminal, 'via:<parent>', or '-'",
    "pane": "its tmux pane id, or None",
}
LIVE_FIELDS = ("pid_ticks", "pids", "live_argv", "name")


def discover_all(registry: list[AgentInstance] | None = None,
                 loose: bool = False) -> list[dict]:
    """Live processes + on-disk sessions, deduped by session_path. Live wins.
    Each row's keys are documented in ROW_FIELDS (and LIVE_FIELDS)."""
    global last_unreadable
    registry = registry if registry is not None else all_instances()
    take_unreadable()
    live = discover(registry, loose=loose)
    live_by_path = {a["session_path"]: a for a in live if a.get("session_path")}

    by_name = {inst.name: inst for inst in registry}
    rows = list(live)
    for s in enumerate_sessions(registry):
        held = live_by_path.get(s["session_path"])
        if held is not None:
            # A running session's title is in its artifact like any other's.
            held["title"] = s.get("title")
            held["entrypoint"] = s.get("entrypoint")
            continue
        inst = by_name.get(s["agent"])
        uid = None
        if inst is not None:
            _, uid = inst.handler.session_stat(inst, s["session_path"])
        user = _user_for_uid(uid) if uid is not None else "?"
        rows.append({
            "agent": s["agent"],
            "pid": None,
            "user": user,
            "cwd": s["cwd"],
            "start": None,
            "age": "-",
            "session": s["session"],
            "session_path": s["session_path"],
            "last_used": s["last_used"],
            "title": s.get("title"),
            "entrypoint": s.get("entrypoint"),
            "where": "-",
            "pane": None,
            "state": "",
        })

    for r in rows:
        r.setdefault("entrypoint", None)
        r["cwd_missing"] = _cwd_missing(r.get("cwd"))

    rows.sort(key=lambda r: (r["cwd_missing"], -(r.get("last_used") or 0)))
    last_unreadable = take_unreadable()
    return rows
