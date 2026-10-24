"""Discover agent sessions from the CLI and the desktop app.

Each adapter answers one question: what sessions exist, and where is each
one's transcript? Neither reads transcript contents.
"""
import glob
import json
import os
import time
import sys
import traceback

from .types import RawSession
from .timeutil import ms_to_epoch, iso_to_epoch

DEFAULT_HOME = os.path.expanduser("~")
DEFAULT_APP_SUPPORT = os.path.expanduser(
    "~/Library/Application Support/Claude"
)
# Both roots are machine-specific, so both are redirectable without editing
# source: a second Claude install, a non-standard layout, or a copy of another
# machine's data. Read per-instance rather than at import, so setting the
# variable after this module is imported still takes effect.
HOME_ENV = "AGENT_FLEET_HOME"
APP_SUPPORT_ENV = "AGENT_FLEET_APP_SUPPORT"
CODEX_HOME_ENV = "AGENT_FLEET_CODEX_HOME"


def _env_path(name, fallback):
    """An exported-but-empty variable means "unset", not "scan from ''"."""
    value = (os.environ.get(name) or "").strip()
    return os.path.expanduser(value) if value else fallback
# Exited CLI sessions stay on the board this long, matching the spec's 24h
# fleet scope. Beyond it they are not even constructed.
ORPHAN_WINDOW = 86400.0

# The desktop app keeps sessions under two sibling trees.
DESKTOP_TREES = ("claude-code-sessions", "local-agent-mode-sessions")


def _load_json(path):
    try:
        with open(path) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _newest(paths):
    newest, newest_mtime = None, -1.0
    for path in paths:
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if mtime > newest_mtime:
            newest, newest_mtime = path, mtime
    return newest


class CliAdapter:
    """~/.claude/sessions/<PID>.json plus ~/.claude/projects/**/<sessionId>.jsonl

    Two discovery passes, because the registry only describes LIVE processes.
    `~/.claude/sessions/<PID>.json` is deleted when a session exits, but its
    transcript remains — so a registry-only scan can never satisfy the spec's
    "alive now, plus anything active in the last 24 hours". A session that ran
    an hour ago and quit was not being aged into `stale`; it was never found.
    The second pass sweeps recent transcripts and emits the ones the registry
    does not already account for.
    """

    source = "cli"

    def __init__(self, home=None):
        self.home = home or _env_path(HOME_ENV, DEFAULT_HOME)

    def discover(self):
        live = self._from_registry()
        seen = set(s.id for s in live)
        return live + self._orphan_transcripts(seen)

    def _from_registry(self):
        sessions_dir = os.path.join(self.home, ".claude", "sessions")
        projects_dir = os.path.join(self.home, ".claude", "projects")
        out = []
        for path in sorted(glob.glob(os.path.join(sessions_dir, "*.json"))):
            data = _load_json(path)
            if not data or not data.get("sessionId"):
                continue
            session_id = data["sessionId"]
            transcript = _newest(
                glob.glob(os.path.join(projects_dir, "*", f"{session_id}.jsonl"))
            )
            cwd = data.get("cwd") or ""
            out.append(
                RawSession(
                    id=session_id,
                    source=self.source,
                    name=data.get("name") or os.path.basename(cwd) or session_id[:8],
                    cwd=cwd,
                    transcript_path=transcript,
                    status_hint=data.get("status"),
                    pid=data.get("pid"),
                    model=None,          # not recorded here; transcript supplies it
                    effort=None,
                    started_at=ms_to_epoch(data.get("startedAt")),
                    last_activity_at=ms_to_epoch(data.get("updatedAt")),
                )
            )
        return out

    def _orphan_transcripts(self, seen):
        """Recent transcripts with no live registry entry — i.e. exited sessions.

        Bounded to ORPHAN_WINDOW so a machine with months of history does not
        build hundreds of cards the scope filter would only discard again.
        `pid=None` is deliberate: the status ladder reads that as "cannot prove
        liveness" and renders `stale`, which is exactly what these are.
        """
        projects_dir = os.path.join(self.home, ".claude", "projects")
        cutoff = time.time() - ORPHAN_WINDOW
        out = []
        for path in glob.glob(os.path.join(projects_dir, "*", "*.jsonl")):
            session_id = os.path.basename(path)[: -len(".jsonl")]
            if session_id in seen:
                continue
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if mtime < cutoff:
                continue
            cwd = _transcript_cwd(path)
            out.append(
                RawSession(
                    id=session_id,
                    source=self.source,
                    name=_orphan_name(cwd, session_id),
                    cwd=cwd,
                    transcript_path=path,
                    status_hint=None,       # no registry entry to hint with
                    pid=None,               # exited: liveness cannot be proven
                    model=None,             # the transcript supplies it
                    effort=None,
                    started_at=None,
                    last_activity_at=mtime,
                )
            )
        return out


def _orphan_name(cwd, session_id):
    """`code-a1f2` — directory plus a stable suffix from the session id.

    Several sessions commonly run in the same directory (often `$HOME`), and
    without a suffix they render as a row of identical cards. This is NOT the
    name Claude derived for the live session — that lived in the registry file
    which is deleted on exit — so it only has to be stable and distinguishable.
    """
    base = os.path.basename(cwd)
    if not base:
        return session_id[:8]
    return "%s-%s" % (base, session_id[:4])


def _transcript_cwd(path, max_lines=30):
    """Recover the working directory from the head of a transcript.

    The directory name is a slugged path (`-Users-me-Code-thing`) that cannot
    be reversed unambiguously — a dash in a real directory name is
    indistinguishable from a separator — so the value recorded inside the file
    is read instead.
    """
    try:
        with open(path, "r", errors="replace") as fh:
            for _ in range(max_lines):
                line = fh.readline()
                if not line:
                    break
                try:
                    record = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if isinstance(record, dict) and record.get("cwd"):
                    return record["cwd"]
    except OSError:
        pass
    return ""


class DesktopAdapter:
    """Desktop app sessions, whose transcripts live in a sandboxed HOME.

    `cliSessionId` looks like a join key into ~/.claude/projects but resolves
    for only 1 of 27 observed sessions. Do not use it. The transcript is found
    inside the session's own sandbox directory instead.
    """

    source = "app"

    def __init__(self, app_support=None):
        self.app_support = app_support or _env_path(
            APP_SUPPORT_ENV, DEFAULT_APP_SUPPORT)

    def discover(self):
        out = []
        for tree in DESKTOP_TREES:
            pattern = os.path.join(self.app_support, tree, "*", "*", "local_*.json")
            for path in sorted(glob.glob(pattern)):
                data = _load_json(path)
                if not data or not data.get("sessionId"):
                    continue
                if data.get("isArchived"):
                    continue
                cwd = data.get("cwd") or ""
                out.append(
                    RawSession(
                        id=data["sessionId"],
                        source=self.source,
                        name=data.get("title")
                        or os.path.basename(cwd)
                        or data["sessionId"][:14],
                        cwd=cwd,
                        transcript_path=self._transcript_for(path),
                        status_hint=None,      # no heartbeat exists for this source
                        pid=None,
                        model=data.get("model"),
                        effort=data.get("effort"),
                        started_at=ms_to_epoch(data.get("createdAt")),
                        last_activity_at=ms_to_epoch(data.get("lastActivityAt")),
                    )
                )
        return out

    def _transcript_for(self, session_json_path):
        sandbox = session_json_path[: -len(".json")]
        return _newest(
            glob.glob(
                os.path.join(sandbox, ".claude", "projects", "*", "*.jsonl")
            )
        )


class CodexAdapter:
    """OpenAI Codex rollouts: ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl

    Codex has no per-session registry and no per-session process — every
    thread runs inside one shared app-server daemon — so discovery is a sweep
    of recent rollouts, like the CLI adapter's orphan pass. Rollouts are
    zstd-compressed (`.jsonl.zst`) once they go cold; only the plain `.jsonl`
    ones are live enough to matter, and the standard library cannot read the
    compressed ones anyway.

    The root is AGENT_FLEET_CODEX_HOME if set, else `<home>/.codex` when the
    dashboard's home is redirected, else Codex's own CODEX_HOME, else ~/.codex.
    """

    source = "codex"

    def __init__(self, codex_home=None, home=None):
        # An explicit home (a test, or AGENT_FLEET_HOME pointing at another
        # machine's data) carries its .codex with it, ahead of CODEX_HOME.
        home = home or (os.environ.get(HOME_ENV) or "").strip()
        fallback = (
            os.path.join(os.path.expanduser(home), ".codex") if home
            else _env_path("CODEX_HOME", os.path.join(DEFAULT_HOME, ".codex"))
        )
        self.codex_home = codex_home or _env_path(CODEX_HOME_ENV, fallback)

    def discover(self):
        pattern = os.path.join(
            self.codex_home, "sessions", "*", "*", "*", "rollout-*.jsonl")
        cutoff = time.time() - ORPHAN_WINDOW
        titles = None
        out = []
        for path in sorted(glob.glob(pattern)):
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if mtime < cutoff:
                continue
            meta = _rollout_meta(path)
            session_id = meta.get("id") or _rollout_id(path)
            if titles is None:
                titles = self._thread_titles()
            cwd = meta.get("cwd") or ""
            out.append(
                RawSession(
                    id=session_id,
                    source=self.source,
                    name=titles.get(session_id) or _orphan_name(cwd, session_id),
                    cwd=cwd,
                    transcript_path=path,
                    status_hint=None,       # derived from turn state instead
                    pid=None,               # one shared daemon, not per session
                    model=None,             # turn_context supplies it
                    effort=None,
                    started_at=iso_to_epoch(meta.get("timestamp")),
                    last_activity_at=mtime,
                )
            )
        return out

    def _thread_titles(self):
        """id -> thread_name from session_index.jsonl; later lines win (renames)."""
        titles = {}
        path = os.path.join(self.codex_home, "session_index.jsonl")
        try:
            with open(path, "r", errors="replace") as fh:
                for line in fh:
                    try:
                        record = json.loads(line)
                    except (ValueError, TypeError):
                        continue
                    if (isinstance(record, dict) and record.get("id")
                            and record.get("thread_name")):
                        titles[record["id"]] = record["thread_name"]
        except OSError:
            pass
        return titles


def _rollout_id(path):
    """`rollout-2026-10-23T18-20-15-<uuid>.jsonl` -> `<uuid>` (last 5 dash groups)."""
    stem = os.path.basename(path)[: -len(".jsonl")]
    return "-".join(stem.split("-")[-5:])


def _rollout_meta(path):
    """The `session_meta` payload, which Codex writes as the first record.

    That line embeds the full base instructions and can run to tens of KB,
    so it is read whole rather than truncated.
    """
    try:
        with open(path, "r", errors="replace") as fh:
            record = json.loads(fh.readline())
    except (OSError, ValueError, TypeError):
        return {}
    if isinstance(record, dict) and record.get("type") == "session_meta":
        payload = record.get("payload")
        if isinstance(payload, dict):
            return payload
    return {}


def discover_all(home=None, app_support=None, codex_home=None):
    """Every session from every adapter. One failing adapter never kills the rest."""
    sessions = []
    for adapter in (CliAdapter(home), DesktopAdapter(app_support),
                    CodexAdapter(codex_home, home)):
        try:
            sessions.extend(adapter.discover())
        except Exception:
            traceback.print_exc(file=sys.stderr)
            continue
    return sessions
