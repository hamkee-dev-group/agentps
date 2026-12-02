"""Command-line entry point. Argparse, dispatch, and the non-TUI printers."""

from __future__ import annotations

import argparse
import json
import locale
import signal
import sys
from pathlib import Path

from . import __version__
from .actions import attach, delete, kill, resume
from .core import all_instances, load_config
from .discovery import discover_all
from .format import BAR, fmt_date, fmt_idle, fmt_pid, short_session, shorten
from . import format as fmt_mod


_TRACES_LIMIT = 15


def print_table(rows) -> None:
    if not rows:
        print("No CLI agents found.")
        return
    header = ["AGENT", "PID", "S", "USER", "LAST_USED", "AGE", "IDLE", "CWD",
              "SESSION", "WHERE", "TITLE"]
    out = [header]
    split_at = None  # row index where missing-cwd block begins
    for a in rows:
        if split_at is None and a.get("cwd_missing"):
            split_at = len(out)
        out.append([
            a["agent"],
            fmt_pid(a),
            a.get("state") or "-",
            a["user"],
            fmt_date(a.get("last_used")),
            a.get("age") or "-",
            fmt_idle(a.get("last_used")),
            a["cwd"],
            short_session(a["session"]),
            shorten(a["where"], 28),
            a.get("title") or "-",
        ])
    widths = [max(len(r[i]) for r in out) for i in range(len(out[0]))]
    line = "  ".join(f"{{:<{w}}}" for w in widths)
    total = sum(widths) + 2 * (len(widths) - 1)
    for i, r in enumerate(out):
        if i == split_at:
            label = " sessions whose cwd no longer exists "
            pad = max(0, total - len(label))
            print(BAR * (pad // 2) + label + BAR * (pad - pad // 2))
        print(line.format(*r))
        if i == 0:
            print("  ".join("-" * w for w in widths))


def print_traces(registry) -> None:
    """Per-instance recent-sessions dump. Uses each handler's trace_entries."""
    print()
    print("# Recent agent sessions (config-dir scan)")
    for inst in registry:
        print(f"\n## {inst.name}  ({inst.config_dir})")
        if not inst.config_dir.exists():
            print("  (no config dir)")
            continue
        if not inst.sessions_dir.exists():
            print("  (no sessions dir)")
            continue
        emitted = 0
        for line in inst.handler.trace_entries(inst, _TRACES_LIMIT):
            print(line)
            emitted += 1
        if emitted == 0:
            print("  (empty)")


def _add_global_flags(parser, suppress: bool = False) -> None:
    """Flags accepted both before and after the subcommand. On the subcommand
    copies, defaults are suppressed so they only speak when actually passed."""
    d = argparse.SUPPRESS if suppress else None
    parser.add_argument("--traces", action="store_true", default=d,
                        help="also show recent sessions in agent config dirs")
    parser.add_argument("--json", action="store_true", default=d,
                        help="emit JSON instead of a table")
    parser.add_argument("--all", action="store_true", default=d,
                        help="loosen detection (more matches, more false "
                             "positives)")
    parser.add_argument("-d", "--delay", type=float, default=d,
                        metavar="SECONDS",
                        help="TUI auto-refresh interval in seconds "
                             "(default: 60; 0 disables auto-refresh)")
    parser.add_argument("--config", type=Path, default=d, metavar="PATH",
                        help="path to config file "
                             "(default: ~/.config/agentps/config.toml)")


def main() -> int:
    if not Path("/proc").is_dir():
        print("agentps requires Linux: /proc not found.", file=sys.stderr)
        return 2

    # Make `agentps … | head` exit cleanly.
    try:
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    except (AttributeError, ValueError):
        pass

    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass

    p = argparse.ArgumentParser(
        prog="agentps",
        description="ps-like inventory of CLI coding agents",
    )
    p.add_argument("--version", action="version",
                   version=f"agentps {__version__}")
    _add_global_flags(p)

    # The same flags again on every subcommand, so both `agentps --json list`
    # and `agentps list --json` work. SUPPRESS keeps an unused subcommand flag
    # from overwriting the value already parsed from the main parser.
    common = argparse.ArgumentParser(add_help=False)
    _add_global_flags(common, suppress=True)

    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("top", parents=[common],
                   help="interactive TUI (default mode)")
    sub.add_parser("list", parents=[common],
                   help="print the table to stdout")
    rp = sub.add_parser("resume", parents=[common],
                        help="cd to the session's dir and launch the agent")
    rp.add_argument("prefix", help="session id (or 8+ char prefix)")
    rp.add_argument("--print", dest="print_only", action="store_true",
                    help="print the resume command instead of running it")
    dp = sub.add_parser("delete", parents=[common],
                        help="delete one or more sessions")
    dp.add_argument("prefix", nargs="*", metavar="ID-OR-PATH",
                    help="session id (or 8+ char prefix), or a path "
                         "(deletes every session at or under that cwd)")
    dp.add_argument("--orphans", action="store_true",
                    help="delete every session whose cwd no longer exists")
    dp.add_argument("--dupes", action="store_true",
                    help="delete duplicates (same id present in multiple "
                         "config dirs)")
    dp.add_argument("-y", "--yes", action="store_true",
                    help="skip the confirmation prompt")
    kp = sub.add_parser("kill", parents=[common],
                        help="signal the processes behind a session")
    kp.add_argument("prefix", nargs="+", metavar="ID-OR-PATH",
                    help="session id (or 8+ char prefix), or a path "
                         "(signals every live agent at or under that cwd)")
    kp.add_argument("-9", "--force", action="store_true",
                    help="send SIGKILL instead of SIGTERM")
    kp.add_argument("-y", "--yes", action="store_true",
                    help="skip the confirmation prompt")
    ap = sub.add_parser("attach", parents=[common],
                        help="switch to the tmux pane an agent runs in")
    ap.add_argument("prefix", help="session id (or 8+ char prefix)")
    args = p.parse_args()

    if args.config is not None and not args.config.is_file():
        print(f"agentps: config not found: {args.config}", file=sys.stderr)
        return 2
    cfg = load_config(args.config)

    if cfg.ui.date:
        fmt_mod.DATE_FMT = cfg.ui.date
    delay = args.delay if args.delay is not None else cfg.ui.delay
    sort_default = cfg.ui.sort or "date"

    # Built once from the resolved config, then passed down, so --config
    # governs which agent instances exist and not just the UI settings.
    registry = all_instances(cfg)

    if args.cmd == "resume":
        return resume(args.prefix, print_only=args.print_only,
                      registry=registry)
    if args.cmd == "delete":
        if not args.orphans and not args.dupes and not args.prefix:
            dp.error("specify at least one prefix, or use --orphans/--dupes")
        return delete(args.prefix, force=args.yes,
                      orphans=args.orphans, dupes=args.dupes,
                      registry=registry)
    if args.cmd == "kill":
        return kill(args.prefix, force=args.force, yes=args.yes,
                    registry=registry)
    if args.cmd == "attach":
        return attach(args.prefix, registry=registry)

    if args.cmd == "list" or args.json or args.traces:
        rows = discover_all(registry, loose=args.all)
        from . import discovery
        if discovery.last_unreadable:
            print(f"agentps: {discovery.last_unreadable} unreadable session file(s) or "
                  f"folder(s) skipped", file=sys.stderr)
        if args.json:
            if args.traces:
                print("agentps: --traces has no JSON form; ignored",
                      file=sys.stderr)
            print(json.dumps(rows, indent=2, default=str))
            return 0
        print_table(rows)
        if args.traces:
            print_traces(registry)
        return 0

    from .tui import tui
    return tui(delay=delay, sort_default=sort_default, registry=registry)
