"""Not-Happy-Jan CLI — nhj <command>"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from nhj import resources

app     = Console()
cli     = typer.Typer(help="Not-Happy-Jan — multi-sensory agent feedback")
_ROOT   = Path(__file__).resolve().parents[2]   # checkout root (for .venv detection / launchd cwd)
_VENV   = _ROOT / ".venv"
_PYTHON = _VENV / "bin" / "python" if (_VENV / "bin" / "python").exists() else Path(sys.executable)


@cli.callback()
def _bootstrap() -> None:
    """Load .env once before any CLI command reads environment settings."""
    resources.load_env()


@cli.command()
def test(
    intent: str = typer.Argument("ok", help="Intent: ok|err|warn|attn|celebrate|step"),
    message: str = typer.Option("", "--message", "-m"),
):
    """Fire a test vibe."""
    from nhj.queue_manager import QueueManager
    qm = QueueManager()
    qm.add(intent=intent, message=message)
    qm.start_worker_if_needed()
    app.print(f"[green]✓[/green] Queued [bold]{intent}[/bold]" + (f": {message}" if message else ""))


def _stdin_json() -> dict:
    """The JSON payload an agent CLI's hook pipes to stdin ({} when run by hand, from cron, or on
    a platform where select() cannot poll stdin). Never blocks: a quiet stdin returns at once."""
    import select
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        try:
            ready, _, _ = select.select([sys.stdin], [], [], 0.3)
            if not ready:
                return {}
        except (ValueError, OSError, TypeError):      # stdin cannot be polled (Windows, in-memory streams)
            pass                                       # -> a plain read; hooks always pipe data or close stdin
        data = json.loads(sys.stdin.read() or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _hook_identity(source: str, payload: dict) -> tuple[str, str]:
    """(source label, session id) for a hook-driven command: explicit --source wins, then the
    payload's cwd, then the process cwd; the session id comes from the payload or the label."""
    from nhj.hook import source_label
    label = source or source_label(str(payload.get("cwd") or payload.get("workspaceRoot") or Path.cwd()))
    sid = str(payload.get("session_id") or payload.get("sessionId") or payload.get("conversation_id") or label or "cli")
    return label, sid


@cli.command()
def vibe(
    intent: str = typer.Argument("ok", help="Intent: ok|err|warn|attn|celebrate|step"),
    message: str = typer.Option("", "--message", "-m"),
    source: str = typer.Option("", "--source", "-s",
                               help="who is speaking (default: the project folder, from the hook's cwd)"),
    character: str = typer.Option("", "--character", "-c", help="explicit character (jan|bazza|karren)"),
):
    """Fire a vibe from any agent or script (agent CLI hooks, plugins, cron, a shell one-liner).

    Reads the hook's JSON payload from stdin when there is one (for the project folder), prints
    nothing, and always exits 0 on success so it is safe inside CLIs that parse hook output.
    """
    from nhj import event
    from nhj.queue_manager import QueueManager
    source, _ = _hook_identity(source, _stdin_json())
    try:
        ev = event.validate(intent, message=message, character=character, source=source)
    except event.VibeValidationError as e:
        app.print(f"[red]{e}[/red]")
        raise typer.Exit(2)
    qm = QueueManager()
    qm.add(**ev.to_kwargs())
    qm.start_worker_if_needed()


@cli.command()
def busy(
    session: str = typer.Option("", "--session", help="session id (default: from the hook payload, else the project)"),
    source: str = typer.Option("", "--source", "-s", help="project label (default: from the payload cwd)"),
):
    """Mark an agent session as working: starts the hold music (and joins the multi-agent policy).

    For CLIs whose hooks cannot run NHJ's Python modules: call it from their prompt-submitted /
    agent-start hook, and `nhj idle` from their stop hook. Respects `nhj voice off`.
    """
    from nhj import gate, inference_muzak
    from nhj.state import get_flag
    label, sid = _hook_identity(source, _stdin_json())
    if get_flag("muzak", True) and gate.voice_allowed(label):
        inference_muzak.mark_busy(session or sid)


@cli.command()
def idle(
    session: str = typer.Option("", "--session", help="session id (default: from the hook payload, else the project)"),
    source: str = typer.Option("", "--source", "-s", help="project label (default: from the payload cwd)"),
):
    """Mark an agent session as finished (pairs with `nhj busy`); the music pauses when all are idle."""
    from nhj import inference_muzak
    _, sid = _hook_identity(source, _stdin_json())
    inference_muzak.mark_idle(session or sid)


@cli.command()
def finish(
    intent: str = typer.Argument("ok", help="Intent: ok|err|warn|attn|celebrate|step"),
    message: str = typer.Option("", "--message", "-m"),
    source: str = typer.Option("", "--source", "-s", help="project label (default: from the payload cwd)"),
):
    """End a session's turn and announce it: `nhj idle` then `nhj vibe`, in that order, in ONE process.

    Use this from a stop / error hook instead of `nhj idle; nhj vibe ...`: the hook's JSON payload is
    on stdin only once, so a second command would lose the project and session. Doing the idle first
    also guarantees a lone session's result is spoken, not chimed.
    """
    from nhj import event, inference_muzak
    from nhj.queue_manager import QueueManager
    label, sid = _hook_identity(source, _stdin_json())
    inference_muzak.mark_idle(sid)
    try:
        ev = event.validate(intent, message=message, source=label)
    except event.VibeValidationError as e:
        app.print(f"[red]{e}[/red]")
        raise typer.Exit(2)
    qm = QueueManager()
    qm.add(**ev.to_kwargs())
    qm.start_worker_if_needed()


# NHJ's five Claude Code hooks (Notification catches a session blocked on you). Stop = the [vibes:] voice/feedback; StopFailure =
# immediate idle mark on API errors; UserPromptSubmit + SessionEnd = the inference-muzak
# busy-set (ref-counted across sessions) + secret guard.
# Module names — run via `python -m`, so hooks work from a checkout OR a wheel
# install (no src/nhj/*.py path baked into settings.json).
_HOOK_WIRING = {
    "Stop":             "nhj.hook",
    "Notification":     "nhj.notify_hook",
    "StopFailure":      "nhj.prompt_hook",
    "UserPromptSubmit": "nhj.prompt_hook",
    "SessionEnd":       "nhj.prompt_hook",
}
# Per-event metadata for exec-form hook entries.
# Stop timeout covers NHJ_HOOK_WAIT (default 3 s) plus dispatch overhead.
# UserPromptSubmit is kept short because it blocks every prompt submission.
# SessionEnd matches Claude Code's own short cleanup window.
_HOOK_META = {
    "Stop":             {"description": "NHJ: speak [vibes:] markers and pause inference muzak",
                         "timeout": 30},
    "Notification":     {"description": "NHJ: permission prompts, questions and idle reminders",
                         "timeout": 10},
    "StopFailure":      {"description": "NHJ: mark session idle after Claude Code API errors",
                         "timeout": 10},
    "UserPromptSubmit": {"description": "NHJ: start inference muzak and scan for leaked secrets",
                         "timeout": 10},
    "SessionEnd":       {"description": "NHJ: mark session idle for inference muzak",
                         "timeout": 10},
}
# Commands NHJ replaces when it installs (its own old entries + the legacy AgentVibes
# Stop hook — same [vibes:] markers, so leaving it in would double-fire).
# Match BOTH the new exec-form args (`-m nhj.`), the old shell-form command string, and
# the legacy src/ path form (`/…/nhj/hook.py`), so re-installing supersedes old entries
# instead of duplicating them.
_SUPERSEDED = ("not-happy-jan", "/nhj/", "-m nhj.", "haptic-wakey-wakey",
               "vibes_marker_hook", "agentvibes")


def _is_superseded(h: dict) -> bool:
    """Return True if a hook entry is an NHJ or legacy-AgentVibes entry."""
    cmd = h.get("command", "")
    args_text = " ".join(h.get("args") or [])
    full_text = f"{cmd} {args_text}"
    return any(s in full_text for s in _SUPERSEDED)


def _strip_superseded(blocks: list) -> list:
    """Remove NHJ/legacy-AgentVibes hook commands from an event's blocks."""
    for b in blocks:
        b["hooks"] = [h for h in b.get("hooks", []) if not _is_superseded(h)]
    return [b for b in blocks if b.get("hooks")]


@cli.command("install-hook")
def install_hook(
    settings: Path = typer.Option(
        Path.home() / ".claude" / "settings.json",
        help="Path to Claude Code settings.json",
    ),
):
    """Install NHJ's Claude Code hooks (Stop, StopFailure, UserPromptSubmit, SessionEnd).

    Supersedes the legacy AgentVibes / haptic-wakey-wakey Stop hook (shared [vibes:]
    markers). A timestamped backup of settings.json is written alongside it.
    """
    py = str(_PYTHON)
    cfg: dict = {}
    if settings.exists():
        raw = settings.read_text()
        try:
            cfg = json.loads(raw)
        except json.JSONDecodeError:
            pass
        bak = settings.with_suffix(".json.pre-nhj.bak")
        if not bak.exists():
            bak.write_text(raw)
            os.chmod(bak, 0o600)      # the backup carries the same tokens as the live file
            app.print(f"[dim]backup → {bak.name}[/dim]")

    hooks = cfg.setdefault("hooks", {})
    for event, mod in _HOOK_WIRING.items():
        meta = _HOOK_META[event]
        hook_entry = {
            "type": "command",
            "command": py,
            "args": ["-m", mod],
            "description": meta["description"],
            "timeout": meta["timeout"],
        }
        blocks = _strip_superseded(hooks.setdefault(event, []))   # idempotent + drop legacy
        blocks.append({"matcher": "", "hooks": [hook_entry]})
        hooks[event] = blocks

    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps(cfg, indent=2))
    os.chmod(settings, 0o600)         # may carry NHJ_SHARED_SECRET as a Bearer header
    app.print(f"[green]✓[/green] Installed NHJ hooks: {', '.join(_HOOK_WIRING)}")
    app.print(f"  [dim]→ {settings}  ·  verify with /hooks · restart Claude Code to activate[/dim]")


@cli.command("install-skill")
def install_skill(
    destination: Path = typer.Option(
        resources.claude_skill_install_path(),
        help="Destination path for the Claude Code skill file",
    ),
):
    """Install NHJ's Claude Code skill for non-checkout / wheel users."""
    source = resources.claude_skill_file()
    if not source.exists():
        app.print("[red]Bundled skill file not found. This may indicate a packaging issue.[/red]")
        raise typer.Exit(1)
    target = destination.expanduser()
    body = source.read_text()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and target.read_text() == body:
        app.print(f"[green]✓[/green] NHJ skill already installed at [dim]{target}[/dim]")
        return
    if target.exists():
        backup = target.with_suffix(".md.pre-nhj.bak")
        backup.write_text(target.read_text())
        app.print(f"[dim]Backed up existing skill → {backup}[/dim]")
    target.write_text(body)
    app.print("[green]✓[/green] Installed NHJ Claude Code skill")
    app.print(f"  [dim]→ {target}[/dim]")


@cli.command("remove-hook")
def remove_hook(
    settings: Path = typer.Option(
        Path.home() / ".claude" / "settings.json",
        help="Path to Claude Code settings.json",
    ),
):
    """Remove NHJ's hooks from Claude Code settings (all three events)."""
    if not settings.exists():
        app.print("[yellow]settings.json not found[/yellow]")
        return
    cfg = json.loads(settings.read_text())
    hooks = cfg.get("hooks", {})
    for event in _HOOK_WIRING:
        if event in hooks:
            hooks[event] = _strip_superseded(hooks[event])
    settings.write_text(json.dumps(cfg, indent=2))
    app.print("[green]✓[/green] NHJ hooks removed. "
              "[dim](legacy AgentVibes not restored — see settings.json.pre-nhj.bak)[/dim]")


# The Stop hook only fires if Claude actually emits [Jan:ok|…] markers, so NHJ must
# also teach Claude to emit them. We do that by writing a managed block into the user's
# CLAUDE.md (always-on, idempotent, cleanly removable) — without it the hooks are inert.
_MARKERS_START = "<!-- not-happy-jan:start (managed by `nhj install-markers`) -->"
_MARKERS_END = "<!-- not-happy-jan:end -->"


def _markers_block() -> str:
    body = resources.bundled("hooks/markers.md").read_text().strip()
    return f"{_MARKERS_START}\n{body}\n{_MARKERS_END}"


@cli.command("install-markers")
def install_markers(
    claude_md: Path = typer.Option(
        Path.home() / ".claude" / "CLAUDE.md",
        help="Path to Claude's user CLAUDE.md",
    ),
):
    """Teach Claude to emit task-status markers so the Stop hook can speak them.

    Writes a managed block into CLAUDE.md (idempotent — re-running replaces it).
    Without this the hooks never fire from normal Claude activity.
    """
    import re
    block = _markers_block()
    claude_md = claude_md.expanduser()
    claude_md.parent.mkdir(parents=True, exist_ok=True)
    existing = claude_md.read_text() if claude_md.exists() else ""
    if _MARKERS_START in existing and _MARKERS_END in existing:
        new = re.sub(re.escape(_MARKERS_START) + r".*?" + re.escape(_MARKERS_END),
                     lambda _m: block, existing, count=1, flags=re.S)
    else:
        if existing and not existing.endswith("\n"):
            existing += "\n"
        new = (existing + "\n" if existing else "") + block + "\n"
        if claude_md.exists():                       # back up once before first append
            bak = claude_md.with_suffix(".md.pre-nhj.bak")
            if not bak.exists():
                bak.write_text(existing)
    claude_md.write_text(new)
    app.print(f"[green]✓[/green] Installed NHJ task-status markers → {claude_md}")
    app.print("  [dim]Claude will emit [Jan:ok|…] / [Karren:err|…] markers; the Stop hook speaks them.[/dim]")


@cli.command("remove-markers")
def remove_markers(
    claude_md: Path = typer.Option(
        Path.home() / ".claude" / "CLAUDE.md",
        help="Path to Claude's user CLAUDE.md",
    ),
):
    """Remove NHJ's managed marker block from CLAUDE.md."""
    import re
    claude_md = claude_md.expanduser()
    if not claude_md.exists():
        app.print("[yellow]CLAUDE.md not found[/yellow]")
        return
    text = claude_md.read_text()
    new = re.sub(r"\n*" + re.escape(_MARKERS_START) + r".*?" + re.escape(_MARKERS_END) + r"\n*",
                 "\n", text, flags=re.S)
    claude_md.write_text(new)
    app.print("[green]✓[/green] NHJ marker block removed from CLAUDE.md")


def _stop_nhj_services() -> list[str]:
    """Best-effort stop of NHJ's optional services so nothing is left running/orphaned:
    unload the TTS / LLM / MCP LaunchAgents, remove their plists, and kill any on-demand
    processes (worker, servers, muzak, the ocker-bogan-nano llama-server). macOS launchctl;
    a no-op on other platforms. Returns the plist filenames removed (for reporting)."""
    import shutil as _sh
    removed: list[str] = []
    la_dir = Path.home() / "Library" / "LaunchAgents"
    labels = (_TTS_LABEL, _LLM_LABEL, _MCP_LABEL, *_LEGACY_LLM_LABELS)
    if _sh.which("launchctl"):
        uid = os.getuid()
        for lbl in labels:                                    # unload running agents
            subprocess.run(["launchctl", "bootout", f"gui/{uid}/{lbl}"], capture_output=True)
    for lbl in labels:                                        # remove the plists
        for p in (la_dir / f"{lbl}.plist", la_dir / f"{lbl}.plist.disabled"):
            if p.exists():
                p.unlink(missing_ok=True)
                removed.append(p.name)
    unit = Path.home() / ".config" / "systemd" / "user" / _MCP_UNIT
    if _sh.which("systemctl") and unit.exists():              # Linux: stop + remove the user unit
        subprocess.run(["systemctl", "--user", "disable", "--now", _MCP_UNIT], capture_output=True)
        unit.unlink(missing_ok=True)
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
        removed.append(unit.name)
    if _sh.which("pkill"):                                    # kill stray on-demand procs
        # Anchored patterns: an unanchored "nhj.tts_server" also matches any cmdline
        # merely containing that path (an editor, a tail -f). The muzak/LLM processes
        # rename themselves via setproctitle, so match their titles too.
        for pat in (r"python[0-9.]* -m nhj\.tts_server",
                    r"python[0-9.]* -m nhj\.mcp_server",
                    r"python[0-9.]* -m nhj\.worker",
                    r"python[0-9.]* -m nhj\.inference_muzak",
                    "NHJ muzak", "NHJ LLM",
                    r"llama-server.*ocker-bogan-nano"):
            subprocess.run(["pkill", "-f", pat], capture_output=True)
    return removed


@cli.command()
def uninstall(
    yes: bool = typer.Option(False, "--yes", "-y", help="skip the confirmation prompt"),
):
    """Remove Not-Happy-Jan completely.

    Strips the Claude hooks/MCP/markers/skill, then deletes the runtime, config (.env),
    downloaded models + media, caches/logs, and the `nhj` launcher. Your Claude install
    itself is left untouched (only NHJ's own entries are removed).
    """
    import shutil
    home = Path.home()
    settings = home / ".claude" / "settings.json"
    claude_md = home / ".claude" / "CLAUDE.md"
    bin_link = Path(os.environ.get("NHJ_BIN_DIR") or home / ".local" / "bin") / "nhj"
    skill_dir = resources.claude_skill_install_path().expanduser().parent

    # All platform roots NHJ may have written (deduped): runtime/config/state/cache/logs/media.
    dirs: list[Path] = []
    for fn in (resources.app_support_dir, resources.data_dir, resources.config_dir,
               resources.state_dir, resources.cache_dir, resources.log_dir):
        try:
            p = fn(create=False)
        except Exception:
            continue
        if p and p not in dirs:
            dirs.append(p)
    # SAFETY: never delete a source checkout. In a dev checkout data_dir() resolves to
    # the repo root; skip anything that looks like a source tree (pyproject.toml / .git).
    existing = [p for p in dirs
                if p.exists() and not (p / "pyproject.toml").exists() and not (p / ".git").exists()]

    app.print("[bold]This will remove Not-Happy-Jan:[/bold]")
    for p in existing:
        app.print(f"  - {p}")
    if skill_dir.exists():
        app.print(f"  - {skill_dir}")
    if bin_link.is_symlink() or bin_link.exists():
        app.print(f"  - {bin_link}")
    app.print("  - stop + remove NHJ services (TTS / LLM / MCP LaunchAgents) and processes")
    app.print("  - NHJ hooks + MCP from settings.json, marker block from CLAUDE.md")
    if not yes:
        typer.confirm("Proceed?", abort=True)

    # 1. Stop the optional services FIRST so nothing keeps running or is left orphaned.
    stopped = _stop_nhj_services()
    if stopped:
        app.print(f"[dim]stopped services / removed LaunchAgents: {', '.join(stopped)}[/dim]")
    # 2. Claude integration (best-effort — files may already be gone)
    for fn, arg in ((remove_hook, settings), (remove_mcp, settings), (remove_markers, claude_md)):
        try:
            fn(arg)
        except Exception:
            pass
    # 3. skill + launcher
    if skill_dir.exists():
        shutil.rmtree(skill_dir, ignore_errors=True)
    if bin_link.is_symlink() or bin_link.exists():
        bin_link.unlink(missing_ok=True)
    # 4. runtime / config / caches / media (this removes the venv we're running from —
    #    fine: the interpreter is already loaded; the process finishes and exits).
    for p in existing:
        shutil.rmtree(p, ignore_errors=True)
    # 5. transient on-disk queue (best-effort)
    import glob as _glob
    for q in _glob.glob("/tmp/nhj-vibe-queue-*"):
        shutil.rmtree(q, ignore_errors=True)

    app.print("[green]✓[/green] Not-Happy-Jan uninstalled. Your Claude install is untouched.")


@cli.command()
def voices():
    """List available voice characters.

    A voice speaks if EITHER channel is present: the bundled/built pre-rendered bank
    (no model, no download — the minimal-install contract) or a live-TTS reference clip
    (ref.wav, for fresh synthesis). They're reported separately so a clean minimal install
    reads as usable, not broken.
    """
    from nhj.characters import Character
    from nhj.adapters.audio import bank_clip_count
    t = Table(title="NHJ Voices", show_header=True)
    t.add_column("Name"); t.add_column("Voice"); t.add_column("Tier")
    t.add_column("Bank (bare markers)"); t.add_column("Live ref (synthesis)")
    t.add_column("Status"); t.add_column("Triggers")
    for d in sorted(resources.character_defs_dir().iterdir()):
        if not d.is_dir():
            continue
        try:
            c = Character.load(d.name)
            n = bank_clip_count(c.voice)
            has_ref = c.ref_wav() is not None
            bank = f"[green]✓ {n} clips[/green]" if n else "[dim]— none[/dim]"
            ref = "[green]✓ ref.wav[/green]" if has_ref else "[yellow]✗ missing[/yellow]"
            status = ("[green]ready[/green]" if (n or has_ref)
                      else "[red]unavailable[/red]")
            t.add_row(c.name, c.voice, c.model_tier, bank, ref, status,
                      ", ".join(c.triggers_on) or "all")
        except Exception:
            t.add_row(d.name, "?", "?", "?", "?", "?", "?")
    Console().print(t)
    Console().print(
        "[dim]Bank = pre-rendered clips (speaks with no model). "
        "Live ref = ref.wav for fresh TTS synthesis. A voice is ready if either is present; "
        "run [/dim][cyan]nhj setup-media[/cyan][dim] to add live references.[/dim]")


@cli.command()
def devices():
    """List configured notification adapters."""
    from nhj.adapters import load_adapters
    from nhj.config import ADAPTER_ORDER
    adapters = load_adapters(ADAPTER_ORDER)
    t = Table(title="NHJ Adapters", show_header=True)
    t.add_column("Adapter"); t.add_column("Status")
    for a in adapters:
        t.add_row(a.__class__.__name__, "[green]ready[/green]")
    if not adapters:
        Console().print("[yellow]No adapters available — check .env configuration[/yellow]")
    else:
        Console().print(t)


@cli.command("build-bank")
def build_bank(
    voice: str = typer.Option("jan", "--voice", "-v"),
    max_takes: int = typer.Option(5, "--max-takes"),
    tts_url: str = typer.Option("http://localhost:9992", "--tts-url"),
):
    """Pre-render audio bank clips for a voice character."""
    from nhj.characters import Character
    from nhj.adapters.audio import synth_qwen, _CLIPS_ROOT

    try:
        char = Character.load(voice)
    except FileNotFoundError:
        app.print(f"[red]No character {voice!r} found in voices/[/red]")
        raise typer.Exit(1)

    total = 0
    for intent, phrases in char.phrases.items():
        out_dir = _CLIPS_ROOT / char.voice / intent
        out_dir.mkdir(parents=True, exist_ok=True)
        for i, phrase in enumerate(phrases):
            out_path = out_dir / f"{i:02d}-{phrase[:30].replace(' ','-').lower()}.wav"
            if out_path.exists():
                app.print(f"  [dim]skip[/dim] {out_path.name}")
                continue
            app.print(f"  synth [{intent}] {phrase[:50]!r}...")
            wav = synth_qwen(phrase, tts_url, voice=char.voice,
                             model_tier=char.model_tier)
            if wav:
                out_path.write_bytes(wav)
                total += 1
            else:
                app.print("    [red]failed[/red]")
    app.print(f"[green]✓[/green] Built {total} clips for [bold]{voice}[/bold]")


@cli.command("start-server")
def start_server(
    port: int = typer.Option(9992, "--port"),
    tier: str = typer.Option("fast", "--tier"),
):
    """Start the Qwen3-TTS server (runs in foreground)."""
    subprocess.run([str(_PYTHON), "-m", "nhj.tts_server",
                    "--port", str(port), "--load", tier])


# ---------------------------------------------------------------------------
# Live settings — change without editing config or restarting (worker reads on
# the next vibe). Backed by nhj.state (platform state dir, with legacy read fallback).
# ---------------------------------------------------------------------------
def _resolve_dial(dial: str, value: int):
    """Thin wrapper around state.resolve_dial (single source of truth)."""
    from nhj.state import resolve_dial
    return resolve_dial(dial, value)


@cli.command("set")
def set_dial_cmd(
    key: str = typer.Argument(..., help="char.dial — jan.ockerism|competence, bazza.stress|competence, karren.karren"),
    value: int = typer.Argument(..., help="intensity 1-11, competence 1-10"),
):
    """Set a character dial live, e.g. `nhj set jan.ockerism 11` or `nhj set jan.competence 3`."""
    from nhj.state import set_dial
    if "." not in key:
        app.print("[red]key must be <character>.<dial> (e.g. jan.ockerism)[/red]"); raise typer.Exit(1)
    char, dial = key.split(".", 1)
    field, stored, shown = _resolve_dial(dial, int(value))
    set_dial(char, field, stored)
    extra = " (swearing — bleeped unless `nhj censor off`)" if field == "level" and stored >= 11 else ""
    app.print(f"[green]✓[/green] {char}.{dial.lower()} = [bold]{shown}[/bold]{extra} (applies on the next vibe)")


def _rave_display(on: bool) -> None:
    """Toggle the AWTRIX party animation for rave mode (best-effort; no-op if no displays)."""
    try:
        from nhj.adapters.ulanzi import UlanziAdapter
        UlanziAdapter().set_rave(on)
    except Exception:
        pass


@cli.command()
def muzak(action: str = typer.Argument("status", help="on | continuous | rave | off | start | stop | status")):
    """Inference muzak — plays while the agent is busy, pauses to speak. ON by default.

    on = on-hold mode (silence when idle, 'hold please' then music while busy, pause to
    speak); continuous = true background music (never auto-pauses); rave = MUZAK RAVE PARTY
    (continuous, full volume — only ducks under TTS alerts — plus a party animation on the
    displays); off = silent. start/stop drive the player directly.
    """
    from nhj.state import set_flag
    from nhj import inference_muzak as im
    a = action.lower()
    if a in ("on", "true", "1", "yes"):
        set_flag("muzak", True); set_flag("muzak_continuous", False); set_flag("muzak_rave", False)
        _rave_display(False); im.enable()                    # clear any leftover stop flag (off→on wedge)
        app.print("[green]✓[/green] inference muzak [bold]ON[/bold] (on-hold: silence when idle, music while busy)")
    elif a in ("continuous", "cont", "background", "bg"):
        set_flag("muzak", True); set_flag("muzak_continuous", True); set_flag("muzak_rave", False)
        _rave_display(False); im.enable()                    # clear stop + start the bed now (continuous)
        app.print("[green]✓[/green] inference muzak [bold]CONTINUOUS[/bold] (background — never auto-pauses)")
    elif a in ("rave", "party"):
        from nhj import modes as M
        M.apply_mode("rave")
        app.print("[magenta]🎉 MUZAK RAVE PARTY[/magenta] (= [bold]nhj mode rave[/bold]) — full-volume grab-bag "
                  "(still ducks under alerts) + display party mode. Run [bold]nhj mode normal[/bold] to stop.")
    elif a in ("off", "false", "0", "no"):
        set_flag("muzak", False); set_flag("muzak_continuous", False); set_flag("muzak_rave", False)
        _rave_display(False); im.stop()
        app.print("[green]✓[/green] inference muzak [bold]OFF[/bold]")
    elif a == "start":
        app.print("[green]♪[/green] inference muzak started (manual)" if im.start()
                  else "[red]no tracks found[/red] (add audio to audio/music/ or set NHJ_MUZAK_DIR)")
    elif a == "stop":
        im.stop();   app.print("[green]⏹[/green] stopped")
    else:
        s = im.status()
        state = "playing" if s["playing"] else "running (idle)" if s["running"] else "stopped"
        app.print(f"[bold]inference muzak:[/bold] {state}  ·  {s['sessions']} busy session(s)  ·  {s['tracks']} tracks")


@cli.command()
def scenes(action: str = typer.Argument("status", help="on | off | list | status")):
    """Easter-egg hold scenes — every so often Jan goes off on a vignette (pub, party, durry)
    with an ambient bed instead of a plain 'hold please'. Rare by design; on by default."""
    from nhj.state import set_flag, get_flag
    from nhj import scenes as sc
    a = action.lower()
    if a in ("on", "true", "1", "yes"):
        set_flag("scenes", True); app.print("[green]✓[/green] hold scenes [bold]ON[/bold] (rare; set NHJ_SCENES_PROB to tune)")
    elif a in ("off", "false", "0", "no"):
        set_flag("scenes", False); app.print("[green]✓[/green] hold scenes [bold]OFF[/bold]")
    elif a == "list":
        for s in sc.SCENES:
            has = "✓" if sc.scene_clip(s["key"]) else "—"
            app.print(f"  [{has}] [bold]{s['key']}[/bold] ({s['ambient'] or 'no bed'}): {s['line']}")
    else:
        on = get_flag("scenes", True)
        rendered = sum(1 for s in sc.SCENES if sc.scene_clip(s["key"]))
        app.print(f"[bold]hold scenes:[/bold] {'on' if on else 'off'}  ·  {rendered}/{len(sc.SCENES)} rendered")


@cli.command("build-scenes")
def build_scenes(
    voice: str = typer.Option("jan", "--voice", "-v"),
    tts_url: str = typer.Option("http://localhost:9992", "--tts-url"),
    beds: bool = typer.Option(True, "--beds/--no-beds", help="fill in MISSING placeholder ambient beds"),
    force_beds: bool = typer.Option(False, "--force-beds", help="overwrite ALL beds with placeholders (destroys real recordings)"),
):
    """Render the scene lines (in `voice`); fill in any missing placeholder ambient beds.

    By default this never overwrites an existing bed — drop real recordings into
    audio/ambient/ and they survive re-renders. Use --force-beds only to
    regenerate the synthetic placeholders from scratch.
    """
    from nhj import scenes as sc
    app.print("Rendering scene lines…")
    n = sc.render_lines(tts_url=tts_url, voice=voice, verbose=True)
    app.print(f"[green]✓[/green] {n} scene line(s) → audio/voice/scenes/")
    if beds or force_beds:
        m = sc.generate_placeholder_beds(overwrite=force_beds, verbose=True)
        m += sc.generate_callcentre_bed(overwrite=force_beds, verbose=True)
        kind = "regenerated" if force_beds else "missing"
        app.print(f"[green]✓[/green] {m} placeholder bed(s) {kind} → audio/ambient/  (real recordings preserved)")


_MODE_BLURB = {
    "normal": "full hold-music, normal voice, default dials.",
    "rave": "full-volume party muzak + display animation.",
    "call-centre": "phone-line voice, tinny hold music, and a looping call-centre room bed.",
    "quiet": "no music, displays off — haptic-only heads-down focus.",
    "special-forces": "whispered comms voice + simple haptics, plus a looping radio bed.",
    "went-full-bogan": "max UNBLEEPED swearing, razor-sharp, no stupid questions — friendly & playful.",
}


@cli.command()
def mode(value: str = typer.Argument("status", help="normal | rave | call-centre | quiet | special-forces | went-full-bogan | status")):
    """Switch the whole experience at once. A MODE is a macro that sets muzak, audio FX,
    persona, dials, the displays, the voice and the haptics together — and clears whatever
    the last mode left behind (so rave and call-centre can't stack). Presets live in
    config/default.yaml `modes:`. Granular commands (`nhj set`, `nhj muzak`) tweak within a mode.
    """
    from nhj import modes as M
    v = M.canonical(value)
    if v in ("status", ""):
        cur = M.current_mode()
        app.print(f"[bold]mode:[/bold] {cur}  ·  available: {', '.join(M.list_modes())}")
        return
    try:
        M.apply_mode(v)
    except KeyError:
        app.print(f"[red]unknown mode {value!r}[/red] — {', '.join(M.list_modes())}")
        raise typer.Exit(1)
    app.print(f"[green]✓[/green] mode [bold]{v}[/bold] — {_MODE_BLURB.get(v, 'applied')} (next vibe)")


@cli.command()
def callcentre(action: str = typer.Argument("on", help="on | off")):
    """Government Call Centre Mode — phone-compressed audio + tinny hold music + a bored,
    apathetic, mildly rude operator who can't really help and is plainly annoyed you rang.
    Alias for `nhj mode call-centre`. `off` restores `nhj mode normal`.
    """
    from nhj import modes as M
    if action.lower() in ("off", "false", "0", "no"):
        M.apply_mode("normal")
        app.print("[green]✓[/green] Government Call Centre Mode [bold]OFF[/bold] — back to normal.")
    else:
        M.apply_mode("call-centre")
        app.print("[cyan]☎️  Government Call Centre Mode [bold]ON[/bold][/cyan] (= [bold]nhj mode call-centre[/bold]) — "
                  "'your call is important to us…' Phone-line audio + looping room tone + tinny hold music, maximum "
                  "incompetence, minimal enthusiasm. (needs NHJ_DYNAMIC for the full apathetic persona)")


@cli.command()
def mute():
    """Silence all feedback until `nhj unmute`."""
    from nhj.state import set_flag
    set_flag("mute", True); app.print("[yellow]🔇 muted[/yellow] — run `nhj unmute` to restore")


@cli.command("audio-devices")
def audio_devices():
    """List audio OUTPUT devices and which one the mixer will use (NHJ_OUTPUT_DEVICE)."""
    import sounddevice as sd
    from nhj import duck_player
    devs = sd.query_devices()
    chosen = duck_player.output_device(devs)
    default = sd.default.device[1]
    for i, d in enumerate(devs):
        if d["max_output_channels"] > 0:
            tag = "→ USED" if i == (chosen if chosen is not None else default) else ""
            app.print(f"{i:3d}  {d['name']}  [dim]{'(system default)' if i == default else ''}[/dim] [green]{tag}[/green]")
    app.print("[dim]choose with NHJ_OUTPUT_DEVICE=<index or name part> in .env, "
              "or playback.output_device in config.yaml[/dim]")


@cli.command()
def voice(
    action: str = typer.Argument("status", help="on | off | clear | status"),
    project: str = typer.Option("", "--project", "-p", help="project name (or host:project)"),
    here: bool = typer.Option(False, "--here", help="the current directory's project (default)"),
    global_: bool = typer.Option(False, "--global", "-g", help="the global rule instead of a project"),
):
    """Opt a project in or out of the voice channel (TTS + hold music).

    Silent channels (Vestaboard, displays, haptics) are unaffected. Precedence: project rule
    > global rule > config `voice.default`. `nhj voice` shows the current rules.
    """
    from nhj import gate
    action = action.lower()
    if action == "status":
        d = gate.describe()
        app.print(f"default: [bold]{d['default']}[/bold]   global: [bold]{d['global'] or '-'}[/bold]")
        for k, v in sorted(d["projects"].items()):
            app.print(f"  {k}: {v}")
        here_name = Path.cwd().name
        app.print(f"here ({here_name}): voice is [bold]{'ON' if gate.voice_allowed(here_name) else 'off'}[/bold]")
        return
    if action not in ("on", "off", "clear"):
        app.print("[red]action must be on | off | clear | status[/red]")
        raise typer.Exit(2)
    target = None if global_ else (project or Path.cwd().name)
    gate.set_rule(None if action == "clear" else action, target)
    app.print(f"[green]✓[/green] voice {action} for {'ALL (global)' if global_ else target}")


@cli.command()
def unmute():
    """Restore feedback after a mute."""
    from nhj.state import set_flag
    set_flag("mute", False); app.print("[green]🔊 unmuted[/green]")


@cli.command()
def swearing(state: str = typer.Argument("on", help="on | off")):
    """Full swearing bogan = Jan's ockerism 11. Swears are bleeped unless `nhj censor off`."""
    from nhj.state import set_dial
    on = state.lower() in ("on", "true", "1", "yes")
    set_dial("jan", "level", 11 if on else 10)
    app.print(f"[green]✓[/green] Jan ockerism = [bold]{'11 (swearing)' if on else '10'}[/bold]")


@cli.command()
def censor(mode: str = typer.Argument("quack", help="quack | beep | honk | off")):
    """Bleep strong swears with a spoken token (default quack). `off` = raw swears."""
    from nhj.state import set_setting
    m = mode.lower()
    if m not in ("quack", "beep", "honk", "off"):
        app.print("[red]mode must be quack | beep | honk | off[/red]"); raise typer.Exit(1)
    set_setting("censor", m)
    note = " — swears spoken raw" if m == "off" else f" — strong swears become “{m}”"
    app.print(f"[green]✓[/green] censor = [bold]{m}[/bold]{note}")


@cli.command()
def status():
    """Show current effective settings."""
    from nhj.state import load
    from nhj.characters import Character, _dial_for, _cfg
    st = load(); flags = st.get("flags", {})
    cfg_chars = _cfg().get("characters", {})
    settings = st.get("settings", {})
    t = Table(title="Not-Happy-Jan")
    t.add_column("setting", style="cyan"); t.add_column("value")
    from nhj.modes import current_mode, list_modes
    t.add_row("mode", f"[bold magenta]{current_mode()}[/bold magenta]  "
                      f"[dim]({', '.join(list_modes())})[/dim]")
    t.add_row("mute", "[yellow]ON[/yellow]" if flags.get("mute") else "off")
    audio_mode = settings.get("audio_mode", "normal")
    extras = []
    if audio_mode != "normal":
        extras.append(f"audio [bold]{audio_mode}[/bold]")
    if (settings.get("display", "normal") or "normal") != "normal":
        extras.append(f"display [bold]{settings['display']}[/bold]")
    if settings.get("voice_override"):
        extras.append(f"voice [bold]{settings['voice_override']}[/bold]")
    if settings.get("ambient_mode"):
        extras.append(f"ambient [bold]{settings['ambient_mode']}[/bold]")
    if (settings.get("haptic_style", "full") or "full") != "full":
        extras.append(f"haptic [bold]{settings['haptic_style']}[/bold]")
    if extras:
        t.add_row("scene overrides", "  ·  ".join(extras))
    if flags.get("muzak_rave"):
        _muzak_state = "[magenta]RAVE PARTY 🎉[/magenta]"
    elif flags.get("muzak_continuous"):
        _muzak_state = "[green]CONTINUOUS[/green]"
    elif flags.get("muzak", True):          # on by default
        _muzak_state = "[yellow]ON[/yellow]"
    else:
        _muzak_state = "off"
    t.add_row("inference muzak", _muzak_state)
    from nhj import censor as _censor
    t.add_row("censor", _censor.mode())
    if os.getenv("NHJ_DYNAMIC", "").strip().lower() in ("1", "true", "yes", "on"):
        t.add_row("dynamic", f"[green]ON[/green] · {os.getenv('NHJ_DYNAMIC_MODEL', 'local')}"
                             f" @ {os.getenv('NHJ_DYNAMIC_BASE_URL', 'localhost')}")
    else:
        t.add_row("dynamic", "off (static phrase banks)")
    friendly = {"jan": ("ockerism", "competence"),
                "bazza": ("stress", "competence"),
                "karren": ("karren", None)}
    for name in ("jan", "bazza", "karren"):
        try:
            ch = Character.load(name)
            lvl = _dial_for(name, cfg_chars, "level", ch.level)
            iname, cname = friendly[name]
            row = f"{iname} {lvl}" + (" [yellow](swearing)[/yellow]" if lvl >= 11 else "")
            if cname:
                comp = 10 - _dial_for(name, cfg_chars, "chaos", ch.chaos)
                row += f"  ·  {cname} {comp}"
            t.add_row(name, row)
        except Exception:
            pass
    app.print(t)


@cli.command()
def stats(
    json_out: bool = typer.Option(False, "--json", help="machine-readable output instead of tables"),
    check: bool = typer.Option(False, "--check",
                               help="exit 1 when a budget or the regression gate is missed"),
    save_baseline: bool = typer.Option(
        False, "--save-baseline",
        help="record the current window as this host's regression baseline"),
    reset: bool = typer.Option(False, "--reset",
                               help="drop the retained samples, the mixer snapshot and the baseline"),
):
    """What the two audible paths actually cost — the mixer's realtime callback and the voice ladder.

    `SPEC.md` §9 has promised a bank/chime voice within 300 ms and live voice within 2 s for as long as
    those numbers have been written down, and nothing measured either one. The mixer had no underrun
    counter, so "the audio is fine" meant "nobody has complained". This reads what the mixer publishes
    about its own callback and what each spoken vibe recorded about the rung that served it.

    The voice numbers are ladder decision to mixer hand-off, not ear time; the tables say so on screen
    rather than letting a percentile look like more than it is.

    Exit status: 0 normally, 1 with --check when something measured is over budget or has regressed more
    than the gate (10 %) past `--save-baseline`, and 1 if a baseline could not be written. With --json,
    stdout is one parseable document and --check complaints go to stderr.
    """
    from nhj import stats as S

    if reset:
        removed = S.reset()
        app.print("[green]cleared[/green] " + (", ".join(removed) if removed else "nothing to clear"))
        return

    summ = S.summarise()

    if save_baseline:
        try:
            payload = S.save_baseline(summ["mixer"], summ["voice"])
        except OSError as e:
            # Arming the gate is the whole point of this flag. Saying "saved" over a failed write leaves
            # a host passing --check because it has no baseline to compare against.
            app.print(f"[red]baseline NOT saved[/red] {escape(str(e))}")
            raise typer.Exit(1)
        if not payload["numbers"]:
            app.print("[yellow]nothing to record[/yellow] — no measured numbers in the window yet.")
            raise typer.Exit(1)
        # escape(): these are measurement keys, and engine keys are spelled `render[audiocpp]_p95_ms`.
        # rich reads the brackets as a style tag and silently prints `render_p95_ms`.
        app.print(f"[green]baseline saved[/green] {len(payload['numbers'])} figure(s): "
                  f"{escape(', '.join(sorted(payload['numbers'])))}")
        return

    if json_out:
        typer.echo(json.dumps(summ, indent=2, sort_keys=True))
    else:
        for block in S.render(summ):
            app.print(block)

    if check:
        fails = list(summ["budget_failures"]) + list(summ["regression_failures"])
        for f in fails:
            # In --json the stdout contract is "one parseable document", which is exactly when a
            # consumer most needs to read it. Diagnostics go to stderr; the exit status still carries
            # the verdict.
            if json_out:
                typer.echo(f"BUDGET {f}", err=True)
            else:
                app.print(f"[red]BUDGET[/red] {escape(f)}")
        if fails:
            raise typer.Exit(1)


@cli.command("dynamic-test")
def dynamic_test(
    message: str = typer.Option("the build passed", "--message", "-m"),
    intent: str = typer.Option("ok", "--intent", "-i"),
    character: str = typer.Option("jan", "--character", "-c"),
    base_url: str = typer.Option("", "--base-url", help="override NHJ_DYNAMIC_BASE_URL"),
    model: str = typer.Option("", "--model", help="override NHJ_DYNAMIC_MODEL"),
):
    """Sanity-check a dynamic LLM endpoint: generate one in-character line and show it."""
    import time
    if base_url:
        os.environ["NHJ_DYNAMIC_BASE_URL"] = base_url
    if model:
        os.environ["NHJ_DYNAMIC_MODEL"] = model
    os.environ["NHJ_DYNAMIC"] = "1"  # force-enable for this test

    from nhj import boganify, censor
    from nhj.characters import Character, _dial_for, _cfg, SWEAR_LEVEL
    try:
        ch = Character.load(character)
    except Exception:
        app.print(f"[red]no such character: {character}[/red]"); raise typer.Exit(1)
    cfg_chars = _cfg().get("characters", {})
    ch.level = _dial_for(ch.name, cfg_chars, "level", ch.level)
    ch.chaos = _dial_for(ch.name, cfg_chars, "chaos", ch.chaos)
    swearing = ch.level >= SWEAR_LEVEL

    ep = f"{os.getenv('NHJ_DYNAMIC_MODEL', 'local')} @ {os.getenv('NHJ_DYNAMIC_BASE_URL', 'http://localhost:9991/v1')}"
    app.print(f"[dim]endpoint:[/dim] {ep}")
    app.print(f"[dim]character:[/dim] {ch.name} (level {ch.level}, competence {10 - ch.chaos}, swearing {'on' if swearing else 'off'})  ·  intent {intent}  ·  \"{message}\"")
    t0 = time.monotonic()
    text = boganify.generate(ch, intent, message, ch.level, swearing, ch._band().instruct, ch.chaos)
    dt = time.monotonic() - t0
    if text:
        spoken = censor.apply(text)
        app.print(f"[green]✓ generated[/green] ({dt:.1f}s):  [bold]{text}[/bold]")
        if spoken != text:
            app.print(f"  [dim]spoken (censor={censor.mode()}):[/dim] [bold]{spoken}[/bold]")
    else:
        app.print(f"[red]✗ no response[/red] ({dt:.1f}s) — NHJ would fall back to the static bank. Check the endpoint/model are up.")


def _set_env_vars(env_path: Path, kv: dict) -> None:
    """Idempotently set KEY=value lines in .env (replace in place or append)."""
    env_path.parent.mkdir(parents=True, exist_ok=True)   # the user config dir may not exist yet
    lines = env_path.read_text().splitlines() if env_path.exists() else []
    for key, val in kv.items():
        repl = f"{key}={val}"
        for i, ln in enumerate(lines):
            if ln.strip().startswith(f"{key}=") or ln.strip().startswith(f"# {key}="):
                lines[i] = repl
                break
        else:
            lines.append(repl)
    env_path.write_text("\n".join(lines) + "\n")
    os.chmod(env_path, 0o600)         # device API keys live here; never world-readable


_LLM_LABEL = "com.guruswami.nhj-llm"
# Pre-rename label (the service was once named after the model it serves). Cleaned up on
# (re)install and uninstall so an upgrader never ends up running both the old and new agent.
_LEGACY_LLM_LABELS = ("com.guruswami.nhj-ocker-bogan-nano",)


def _retire_legacy_llm_agents(uid: str) -> None:
    """Unload + delete any pre-rename LLM LaunchAgent so it can't linger beside nhj-llm."""
    la_dir = Path.home() / "Library" / "LaunchAgents"
    for lbl in _LEGACY_LLM_LABELS:
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{lbl}"], capture_output=True)
        (la_dir / f"{lbl}.plist").unlink(missing_ok=True)


def _install_llm_launchagent(gguf_path: str, port: int) -> Path:
    """Write + (re)load the LaunchAgent serving the local LLM (ocker-bogan-nano) via
    llama-server on the given port. Named ``nhj-llm`` for consistency with ``nhj-tts`` /
    ``nhj-mcp``; the model alias served on the API stays ``ocker-bogan-nano``."""
    import shutil
    import sys
    llama = shutil.which("llama-server") or "/opt/homebrew/bin/llama-server"
    # Launch llama-server under nhj.llm_server so the supervised process shows as
    # "NHJ LLM" (not the generic "llama-server") in Activity Monitor / login items.
    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{_LLM_LABEL}</string>
  <key>ProgramArguments</key><array>
    <string>{sys.executable}</string>
    <string>-m</string><string>nhj.llm_server</string>
    <string>{llama}</string>
    <string>-m</string><string>{gguf_path}</string>
    <string>--alias</string><string>ocker-bogan-nano</string>
    <string>--host</string><string>127.0.0.1</string>
    <string>--port</string><string>{port}</string>
    <string>-c</string><string>2048</string>
    <string>--no-webui</string>
  </array>
  <key>WorkingDirectory</key><string>{resources.data_dir()}</string>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>{resources.log_dir() / "llm.log"}</string>
  <key>StandardErrorPath</key><string>{resources.log_dir() / "llm.log"}</string>
</dict></plist>
"""
    dest = Path.home() / "Library" / "LaunchAgents" / f"{_LLM_LABEL}.plist"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(plist)
    uid = str(os.getuid())
    _retire_legacy_llm_agents(uid)                   # migrate off the old nhj-ocker-bogan-nano agent
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{_LLM_LABEL}"],
                   capture_output=True)  # ignore "not loaded"
    import time; time.sleep(1)                        # let the old job fully tear down (avoid bootstrap race)
    subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(dest)], capture_output=True)
    return dest


_TTS_LABEL = "com.guruswami.nhj-tts"


def _install_tts_launchagent(port: int) -> Path:
    """Write + (re)load a LaunchAgent running the Qwen3-TTS server (nhj.tts_server), bound to
    127.0.0.1 on the given port. Paths are COMPUTED (this venv's python + the repo root) — no
    static install path is baked in, so it works wherever the repo lives."""
    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{_TTS_LABEL}</string>
  <key>ProgramArguments</key><array>
    <string>{_PYTHON}</string>
    <string>-m</string><string>nhj.tts_server</string>
    <string>--host</string><string>127.0.0.1</string>
    <string>--port</string><string>{port}</string>
  </array>
  <key>WorkingDirectory</key><string>{resources.data_dir()}</string>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>{resources.log_dir() / "tts.log"}</string>
  <key>StandardErrorPath</key><string>{resources.log_dir() / "tts.log"}</string>
</dict></plist>
"""
    dest = Path.home() / "Library" / "LaunchAgents" / f"{_TTS_LABEL}.plist"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(plist)
    uid = str(os.getuid())
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{_TTS_LABEL}"], capture_output=True)
    import time; time.sleep(1)                        # let the old job fully tear down (avoid bootstrap race)
    subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(dest)], capture_output=True)
    return dest


@cli.command("install-tts")
def install_tts(
    port: int = typer.Option(int(os.getenv("NHJ_TTS_PORT", "9992")), "--port"),
):
    """Install the Qwen3-TTS voice server as a LaunchAgent (auto-start + KeepAlive, macOS).

    Generates the plist from computed paths (this venv's python + the repo root) and binds
    127.0.0.1 — no static path to edit. Apple Silicon only (the voice model is MLX).
    """
    import platform
    if platform.system() != "Darwin":
        app.print("[yellow]The persistent TTS LaunchAgent is macOS-only.[/yellow] "
                  "Run it yourself instead: [bold]nhj start-server[/bold].")
        raise typer.Exit(1)
    dest = _install_tts_launchagent(port)
    _set_env_vars(resources.env_file(), {"NHJ_TTS_URL": f"http://127.0.0.1:{port}"})
    app.print(f"[green]✓[/green] TTS LaunchAgent loaded ({dest.name}) — 127.0.0.1:{port}, "
              f"starts on login + now")
    app.print("test it:  [bold]nhj test ok[/bold]")


@cli.command("install-model")
def install_model(
    repo: str = typer.Option("guruswami-ai/ocker-bogan-nano", "--repo",
                             help="Hugging Face repo for the ocker-bogan-nano GGUF model"),
    gguf: str = typer.Option("ocker-bogan-nano-Q4_K_M.gguf", "--gguf",
                             help="GGUF filename within the repo"),
    port: int = typer.Option(9991, "--port"),
    service: bool = typer.Option(True, "--service/--no-service",
                                 help="install a LaunchAgent so the server is always up (macOS)"),
    external: bool = typer.Option(False, "--external-server",
                                  help="you serve the GGUF yourself (Docker, another host): skip the "
                                       "llama-server check and the service install"),
):
    """Install ocker-bogan-nano — NHJ's bundled fine-tuned voice brain for dynamic mode.

    A ~1.5B Qwen2.5-abliterated fine-tune (~940 MB, Q4_K_M GGUF) that rephrases each
    notification in character. Downloads it from Hugging Face, points .env at a local
    llama.cpp server, and (macOS) installs a LaunchAgent so the endpoint is always running.
    Cross-platform — needs `llama-server` (brew install llama.cpp, or build llama.cpp).
    """
    import shutil
    if not external and not shutil.which("llama-server"):
        app.print("[yellow]llama-server (llama.cpp) not found.[/yellow] Install it with "
                  "[bold]brew install llama.cpp[/bold] (macOS) or build from "
                  "https://github.com/ggml-org/llama.cpp — then re-run.")
        raise typer.Exit(1)

    cache = resources.llm_model_dir()
    app.print(f"[cyan]↓[/cyan] downloading [bold]{repo}/{gguf}[/bold] → {cache} …")
    try:
        from huggingface_hub import hf_hub_download
        model_path = hf_hub_download(repo_id=repo, filename=gguf, local_dir=str(cache))
    except Exception as e:
        app.print(f"[red]download failed:[/red] {str(e)[:120]}")
        app.print("[dim]Private/not-published yet? Point NHJ_DYNAMIC_* at your own "
                  "OpenAI-compatible endpoint — see docs/dynamic-voices.md.[/dim]")
        raise typer.Exit(1)

    _set_env_vars(resources.env_file(), {
        "NHJ_DYNAMIC": "1",
        "NHJ_DYNAMIC_BASE_URL": f"http://127.0.0.1:{port}/v1",
        "NHJ_DYNAMIC_MODEL": "ocker-bogan-nano",
    })
    app.print(f"[green]✓[/green] model ready  ·  [green]✓[/green] .env → dynamic mode on (:{port})")

    import platform
    if external:
        app.print(f"[dim]external server: serve {model_path} as 'ocker-bogan-nano' on :{port} "
                  f"(see docs/linux.md)[/dim]")
    elif service and platform.system() == "Darwin":
        dest = _install_llm_launchagent(model_path, port)
        app.print(f"[green]✓[/green] LaunchAgent loaded ({dest.name}) — starts on login + now")
    else:
        if service:        # --service requested on a non-macOS host (LaunchAgents are macOS-only)
            app.print("[yellow]--service is macOS-only (LaunchAgent); run the server yourself "
                      "or use your platform's service manager:[/yellow]")
        app.print(f"[dim]serve it:  llama-server -m {model_path} --alias ocker-bogan-nano "
                  f"--host 127.0.0.1 --port {port} -c 2048[/dim]")
    app.print("test it:  [bold]nhj dynamic-test[/bold]")


def _safe_extract_tar(tf: tarfile.TarFile, destination: Path) -> None:
    """Extract regular files/directories without allowing archive path escapes."""
    root = destination.resolve()
    root.mkdir(parents=True, exist_ok=True)
    members = tf.getmembers()
    for member in members:
        target = (root / member.name).resolve()
        if target != root and root not in target.parents:
            raise ValueError(f"unsafe archive path: {member.name}")
        if not (member.isfile() or member.isdir()):
            raise ValueError(f"unsupported archive member: {member.name}")
    # The `data` filter strips archive-controlled metadata (modes/ownership/special bits) —
    # the safe default on 3.12+, backported to recent 3.10/3.11. Fall back where unavailable.
    try:
        tf.extractall(root, members=members, filter="data")
    except TypeError:
        tf.extractall(root, members=members)


@cli.command("setup-media")
def setup_media(
    base: str = typer.Option("", "--base", help="media base URL (default: $NHJ_MEDIA_BASE or the GitHub release assets)"),
    force: bool = typer.Option(False, "--force", help="re-download even if already present"),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="exit non-zero if any media bundle cannot be installed",
    ),
):
    """Download the bundled media — character voices + audio (music/sfx/beds).

    Voices (~3 MB) and the audio bundle (~250 MB) aren't in git; they're attached as
    assets on the GitHub release. This pulls + extracts them into voices/ and audio/. Idempotent.

    The plain asset URL works once the repo (or NHJ_MEDIA_BASE) is public. While the repo
    is PRIVATE the URL 404s (release assets need auth), so this falls back to
    `gh release download` when gh is installed and authenticated.
    """
    import re
    import shutil
    import tempfile
    import urllib.error
    import urllib.request
    base = (base or os.getenv("NHJ_MEDIA_BASE")
            or "https://github.com/guruswami-ai/not-happy-jan/releases/download/media").rstrip("/")
    # Parse owner/repo + tag from a GitHub release base, for the authenticated fallback.
    m = re.match(r"https://github\.com/([^/]+)/([^/]+)/releases/download/([^/]+)", base)
    gh_repo, gh_tag = (f"{m.group(1)}/{m.group(2)}", m.group(3)) if m else (None, None)
    gh = shutil.which("gh")

    data_root = resources.data_dir()                   # repo root in a checkout, else the platform data dir
    bundles = [
        ("voices.tar.gz",  resources.voices_dir(),  resources.voices_dir() / "jan" / "ref.wav"),
        ("audio.tar.gz",   resources.audio_dir(),   resources.audio_dir() / "music"),
    ]
    failures = 0
    for name, dest, sentinel in bundles:
        if sentinel.exists() and not force:
            app.print(f"[dim]✓ {name} already present ({sentinel.name}) — skip (use --force to refresh)[/dim]")
            continue
        with tempfile.TemporaryDirectory() as td:
            tarpath = Path(td) / name
            got = False
            url = f"{base}/{name}"
            app.print(f"[cyan]↓[/cyan] {url} …")
            try:                                       # 1) plain URL — public repo / public NHJ_MEDIA_BASE
                urllib.request.urlretrieve(url, tarpath)
                got = True
            except urllib.error.HTTPError as e:
                if e.code in (401, 403, 404) and gh and gh_repo:   # 2) private repo → authenticated gh
                    app.print(f"[dim]  HTTP {e.code} (private repo?) — retrying via gh release download…[/dim]")
                    r = subprocess.run([gh, "release", "download", gh_tag, "-R", gh_repo,
                                        "-p", name, "-D", td, "--clobber"],
                                       capture_output=True, text=True)
                    got = (r.returncode == 0 and tarpath.exists())
                    if not got:
                        app.print(f"[red]  gh fallback failed:[/red] {(r.stderr or '').strip()[:160]}")
                else:
                    app.print(f"[red]failed:[/red] HTTP {e.code}")
            except Exception as e:
                app.print(f"[red]failed:[/red] {str(e)[:120]}")

            if not got:
                hint = ("install + authenticate `gh` (gh auth login)" if (gh_repo and not gh)
                        else "set NHJ_MEDIA_BASE to a public host, or make the repo public")
                app.print(f"[dim]  Could not fetch {name} — {hint}. NHJ still runs without media "
                          f"(nhj muzak off; add voices/<name>/ref.{{wav,txt}} manually).[/dim]")
                failures += 1
                continue
            dest.mkdir(parents=True, exist_ok=True)
            with tarfile.open(tarpath) as tf:
                _safe_extract_tar(tf, data_root)       # bundles are rooted at voices/ or audio/
            app.print(f"[green]✓[/green] {name} → {dest.relative_to(data_root)}/")
    if strict and failures:
        raise typer.Exit(code=1)
    app.print("done — [bold]nhj voices[/bold] to confirm, [bold]nhj test ok[/bold] to hear it.")


@cli.command("servers")
def servers_cmd(choice: str = typer.Argument("status", help="persistent | on-demand | status")):
    """Choose how the TTS/LLM model servers run.

    persistent — always warm (KeepAlive LaunchAgents; ~3.2 GB resident, instant replies).
    on-demand  — start on the first vibe, unload after idle (RAM only while NHJ is talking).
    status     — show the current mode and which servers are up.
    """
    import platform
    from nhj import servers as S
    from nhj.state import get_setting, set_setting

    choice = choice.strip().lower().replace("ondemand", "on-demand")
    if choice in ("persistent", "on-demand"):
        set_setting("servers", choice)
        labels = (_TTS_LABEL, _LLM_LABEL, *_LEGACY_LLM_LABELS)
        if platform.system() == "Darwin":
            uid = str(os.getuid())
            if choice == "on-demand":
                for lbl in labels:                          # free the model RAM now
                    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{lbl}"], capture_output=True)
                app.print("[green]✓[/green] on-demand — daemons stopped; the TTS/LLM start on the "
                          "next vibe and unload after idle (NHJ_SERVER_IDLE, default 600s).")
            else:
                for lbl in labels:                          # bring the always-warm daemons back
                    plist = Path.home() / "Library" / "LaunchAgents" / f"{lbl}.plist"
                    if plist.exists():
                        subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist)],
                                       capture_output=True)
                app.print("[green]✓[/green] persistent — daemons (re)loaded; always warm.")
        else:
            app.print(f"[green]✓[/green] servers = {choice}")
        return

    app.print(f"servers mode: [bold]{get_setting('servers', 'persistent')}[/bold]")
    for name in ("tts", "llm"):
        app.print(f"  {name:<4} {'[green]up[/green]' if S.is_up(name) else '[dim]down[/dim]'}")


# ---------------------------------------------------------------------------
# MCP server registration with Claude Code
# ---------------------------------------------------------------------------
_MCP_SERVER_NAME = "not-happy-jan"
_MCP_LABEL = "com.guruswami.nhj-mcp"
_VALID_TRANSPORTS = ("stdio", "sse", "streamable-http")


def _install_mcp_launchagent(listen: str, port: int) -> Path:
    """Write and load the persistent streamable-HTTP MCP LaunchAgent."""
    import plistlib

    resources.log_dir()
    payload = {
        "Label": _MCP_LABEL,
        "ProgramArguments": [str(_PYTHON), "-m", "nhj.mcp_server"],
        "WorkingDirectory": str(resources.data_dir()),
        "EnvironmentVariables": {
            "NHJ_TRANSPORT": "streamable-http",
            "NHJ_HOST": listen,
            "NHJ_PORT": str(port),
        },
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Interactive",
        "StandardOutPath": str(resources.log_dir() / "mcp.log"),
        "StandardErrorPath": str(resources.log_dir() / "mcp.log"),
    }
    dest = Path.home() / "Library" / "LaunchAgents" / f"{_MCP_LABEL}.plist"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False))

    uid = str(os.getuid())
    subprocess.run(
        ["launchctl", "bootout", f"gui/{uid}/{_MCP_LABEL}"],
        capture_output=True,
    )
    loaded = subprocess.run(
        ["launchctl", "bootstrap", f"gui/{uid}", str(dest)],
        capture_output=True,
        text=True,
    )
    if loaded.returncode != 0:
        raise RuntimeError((loaded.stderr or loaded.stdout or "launchctl bootstrap failed").strip())
    return dest


_MCP_UNIT = "nhj-mcp.service"


def _mcp_unit_text(python: str, listen: str, port: int, workdir: str, log: str) -> str:
    """systemd --user unit for the persistent streamable-HTTP MCP ingest daemon (Linux)."""
    return f"""[Unit]
Description=Not-Happy-Jan MCP ingest (streamable-http on {listen}:{port})
After=network.target

[Service]
ExecStart={python} -m nhj.mcp_server
WorkingDirectory={workdir}
Environment=NHJ_TRANSPORT=streamable-http
Environment=NHJ_HOST={listen}
Environment=NHJ_PORT={port}
Restart=on-failure
RestartSec=3
StandardOutput=append:{log}
StandardError=append:{log}

[Install]
WantedBy=default.target
"""


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)


def _install_mcp_systemd(listen: str, port: int) -> Path:
    unit = Path.home() / ".config" / "systemd" / "user" / _MCP_UNIT
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(_mcp_unit_text(str(_PYTHON), listen, port, str(resources.data_dir()),
                                   str(resources.log_dir() / "mcp.log")))
    for step in (("daemon-reload",), ("enable", "--now", _MCP_UNIT)):
        r = _systemctl(*step)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout or f"systemctl {step[0]} failed").strip())
    return unit


@cli.command("install-mcp-service")
def install_mcp_service(
    listen: str = typer.Option(
        "127.0.0.1",
        "--listen",
        help="Bind address (default 127.0.0.1; network exposure is explicit).",
    ),
    port: int = typer.Option(8765, "--port"),
):
    """Install a persistent streamable-HTTP MCP service (LaunchAgent on macOS, systemd --user on Linux)."""
    import platform
    import shutil as _sh

    if platform.system() == "Darwin":
        install, kind = _install_mcp_launchagent, "LaunchAgent"
    elif _sh.which("systemctl"):
        install, kind = _install_mcp_systemd, "systemd user service"
    else:
        app.print("[yellow]No supported service manager (launchd or systemd) found.[/yellow]")
        raise typer.Exit(1)
    try:
        dest = install(listen, port)
    except (OSError, RuntimeError) as exc:
        app.print(f"[red]MCP {kind} installation failed:[/red] {exc}")
        raise typer.Exit(1)
    app.print(
        f"[green]✓[/green] MCP {kind} loaded ({dest.name}) — "
        f"streamable-http on {listen}:{port}"
    )
    if listen not in ("127.0.0.1", "::1", "localhost"):
        app.print(
            f"[yellow]Warning:[/yellow] MCP is open on the network at {listen}. "
            "Anyone who can reach it can queue speech and display updates. "
            "Set NHJ_SHARED_SECRET. Clients send it as Authorization: Bearer "
            "or the X-NHJ-Token header."
        )


@cli.command("serve-mcp")
def serve_mcp():
    """Start the NHJ MCP server (stdio transport; for use by OpenCode and other agents)."""
    from nhj import mcp_server
    mcp_server.run()


# ---------------------------------------------------------------------------
# OpenCode MCP integration
# ---------------------------------------------------------------------------
_OPENCODE_CONFIG_KEY = "not-happy-jan"
_OPENCODE_DEFAULT_CONFIG = Path.home() / ".config" / "opencode" / "opencode.json"


@cli.command("install-opencode")
def install_opencode(
    config: Path = typer.Option(
        _OPENCODE_DEFAULT_CONFIG,
        help="Path to OpenCode config file (default: ~/.config/opencode/opencode.json)",
    ),
):
    """Register the NHJ MCP server with OpenCode.

    Merges the NHJ stdio MCP entry into ~/.config/opencode/opencode.json.
    Idempotent — re-running updates the entry without creating duplicates.
    """
    cfg: dict = {}
    if config.exists():
        try:
            cfg = json.loads(config.read_text())
        except json.JSONDecodeError:
            pass
        bak = config.with_suffix(".json.pre-nhj.bak")
        if not bak.exists():
            bak.write_text(config.read_text())
            app.print(f"[dim]backup → {bak.name}[/dim]")

    mcp_block = cfg.setdefault("mcp", {})
    mcp_block[_OPENCODE_CONFIG_KEY] = {
        "type": "local",
        "command": ["nhj", "serve-mcp"],
        "enabled": True,
    }

    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps(cfg, indent=2))
    app.print("[green]✓[/green] NHJ MCP server registered with OpenCode:")
    app.print('  [dim]command:[/dim] ["nhj", "serve-mcp"]')
    app.print(f"  [dim]→ {config}[/dim]")
    app.print("test it:  [bold]nhj test ok[/bold]")


@cli.command("remove-opencode")
def remove_opencode(
    config: Path = typer.Option(
        _OPENCODE_DEFAULT_CONFIG,
        help="Path to OpenCode config file",
    ),
):
    """Remove the NHJ MCP server registration from OpenCode config."""
    if not config.exists():
        app.print("[yellow]OpenCode config not found[/yellow]")
        return
    cfg = json.loads(config.read_text())
    mcp_block = cfg.get("mcp", {})
    if _OPENCODE_CONFIG_KEY in mcp_block:
        del mcp_block[_OPENCODE_CONFIG_KEY]
        config.write_text(json.dumps(cfg, indent=2))
        app.print(f"[green]✓[/green] NHJ MCP server removed from {config.name}")
    else:
        app.print(f"[dim]NHJ MCP server not found in {config.name}[/dim]")


def _network_mcp_headers() -> dict[str, str] | None:
    """Bearer header for a Claude network MCP entry, when the secret is set.

    The command is often run from a shell that has not sourced ``.env``. The
    CLI callback normally loads it; this idempotent call also covers direct
    calls to the installer helpers.
    """
    from nhj.lan_auth import secret

    resources.load_env()
    token = secret()
    if not token:
        return None
    return {"Authorization": f"Bearer {token}"}


@cli.command("install-mcp")
def install_mcp(
    settings: Path = typer.Option(
        Path.home() / ".claude" / "settings.json",
        help="Path to Claude Code settings.json",
    ),
    transport: str = typer.Option(
        "stdio",
        "--transport",
        help="MCP transport: stdio (default, local) | sse | streamable-http",
    ),
    listen: str = typer.Option(
        "127.0.0.1",
        "--listen",
        help="Bind address for network transports (default 127.0.0.1). "
             "Use 0.0.0.0 only with explicit intent to expose to the network.",
    ),
    port: int = typer.Option(8765, "--port", help="Port for network transports."),
):
    """Register the NHJ MCP server with Claude Code.

    stdio is correct for local Claude Code sessions (on-demand, per-session).
    sse/streamable-http is for a persistent network daemon — still bound to
    127.0.0.1 by default. Network exposure (0.0.0.0 or LAN address) requires
    an explicit --listen flag.
    """
    t = transport.lower().strip()
    if t not in _VALID_TRANSPORTS:
        app.print(f"[red]unknown transport {transport!r}[/red] — "
                  f"use one of: {', '.join(_VALID_TRANSPORTS)}")
        raise typer.Exit(1)

    cfg: dict = {}
    if settings.exists():
        try:
            cfg = json.loads(settings.read_text())
        except json.JSONDecodeError:
            pass
        bak = settings.with_suffix(".json.pre-nhj-mcp.bak")
        if not bak.exists():
            bak.write_text(settings.read_text())
            os.chmod(bak, 0o600)      # the backup carries the same tokens as the live file
            app.print(f"[dim]backup → {bak.name}[/dim]")

    mcp_servers = cfg.setdefault("mcpServers", {})

    if t == "stdio":
        py = str(_PYTHON)
        mcp_servers[_MCP_SERVER_NAME] = {
            "command": py,
            "args": ["-m", "nhj.mcp_server"],
        }
        app.print("[green]✓[/green] MCP server registered (stdio, local):")
        app.print(f"  [dim]command:[/dim] {py} -m nhj.mcp_server")
    else:
        # Network transport — 127.0.0.1 by default; LAN requires deliberate --listen
        url = f"http://{listen}:{port}"
        if t == "sse":
            url_path = f"{url}/sse"
        else:
            url_path = f"{url}/mcp"
        headers = _network_mcp_headers()
        entry: dict = {"transport": t, "url": url_path}
        if headers:
            entry["headers"] = headers
        mcp_servers[_MCP_SERVER_NAME] = entry
        app.print(f"[green]✓[/green] MCP server registered ({t}, {listen}:{port}):")
        app.print(f"  [dim]url:[/dim] {url_path}")
        if headers:
            app.print("  [dim]auth:[/dim] Authorization: Bearer written")
        if listen not in ("127.0.0.1", "::1", "localhost"):
            if headers:
                app.print(
                    f"  [yellow]Warning:[/yellow] MCP is open on the network at {listen}. "
                    "This entry carries NHJ_SHARED_SECRET as Authorization: Bearer."
                )
            else:
                app.print(
                    f"  [yellow]Warning:[/yellow] MCP is open on the network at {listen}. "
                    "Anyone who can reach it can queue speech and display updates. "
                    "Set NHJ_SHARED_SECRET and re-run install-mcp so this entry gets "
                    "Authorization: Bearer. The Stop hook sends the same header on "
                    "NHJ_REMOTE_URL. X-NHJ-Token is also accepted."
                )

    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps(cfg, indent=2))
    os.chmod(settings, 0o600)         # may carry NHJ_SHARED_SECRET as a Bearer header
    app.print(f"  [dim]→ {settings}  ·  restart Claude Code to activate[/dim]")


@cli.command("remove-mcp")
def remove_mcp(
    settings: Path = typer.Option(
        Path.home() / ".claude" / "settings.json",
        help="Path to Claude Code settings.json",
    ),
):
    """Remove the NHJ MCP server registration from Claude Code settings."""
    if not settings.exists():
        app.print("[yellow]settings.json not found[/yellow]")
        return
    cfg = json.loads(settings.read_text())
    mcp_servers = cfg.get("mcpServers", {})
    if _MCP_SERVER_NAME in mcp_servers:
        del mcp_servers[_MCP_SERVER_NAME]
        settings.write_text(json.dumps(cfg, indent=2))
        app.print(f"[green]✓[/green] NHJ MCP server removed from {settings.name}")
    else:
        app.print(f"[dim]NHJ MCP server not found in {settings.name}[/dim]")


config_cli = typer.Typer(help="Inspect configuration")
cli.add_typer(config_cli, name="config")


@config_cli.command("check")
def config_check():
    """Load and schema-validate the merged config; exit 1 with the error if invalid."""
    from nhj import config
    try:
        cfg = config.reload(force_validate=True)
    except config.ConfigError as e:
        app.print(f"[red]✗[/red] {e}")
        raise typer.Exit(1)
    app.print(f"[green]✓[/green] config valid ({len(cfg)} top-level sections)")


# ---- generative hold music (#63) -------------------------------------------------------------
music_cli = typer.Typer(help="Generative hold music (opt-in: music.mode: generative)")
cli.add_typer(music_cli, name="music")


def _need_audio_extra() -> None:
    """The music package needs numpy/scipy ([audio] extra); say so instead of a traceback."""
    try:
        import numpy  # noqa: F401
        import scipy  # noqa: F401
    except ImportError:
        app.print("[red]generative music needs the audio extra:[/red] pip install 'not-happy-jan[audio]'")
        raise typer.Exit(1)


@music_cli.command("build-pack")
def music_build_pack(dest: str = typer.Option("", "--dest", help="default: the data dir's music_packs/default")):
    """Render the bundled synth's stem pack (a few seconds of CPU)."""
    _need_audio_extra()
    from nhj.music import runtime, synth
    path = Path(dest).expanduser() if dest else runtime.default_pack_dir()
    synth.build_default_pack(path)
    app.print(f"[green]✓[/green] pack written to {path}")


@music_cli.command("status")
def music_status():
    """Mode, pack and continuation settings as the controller will see them."""
    _need_audio_extra()
    from nhj.music import runtime
    from nhj.music.pack import PackError, load_pack
    cfg = runtime.settings()
    app.print(f"mode: {cfg.get('mode', 'recorded')}   (set music.mode: generative or NHJ_MUSIC_MODE=generative)")
    from nhj.state import get_flag
    if get_flag("muzak", True):
        app.print("hold music: on")
    else:
        app.print("hold music: [red]OFF[/red]; no music of any kind plays until you run `nhj muzak on`")
    dest = runtime.pack_dir(cfg)
    try:
        p = load_pack(dest)
        app.print(f"pack: {p.name}  {p.bpm:g} BPM  {p.bars} bars  layers: {', '.join(sorted(p.layers))}  ({dest})")
    except PackError as e:
        app.print(f"pack: none ({e}); run `nhj music build-pack`")
    cont = cfg.get("continuation") or {}
    app.print(f"continuation: {'on' if cont.get('enabled') and cont.get('command') else 'off'}")


@music_cli.command("accent")
def music_accent(intent: str = typer.Argument("err", help="err (4-bar breakdown) | ok (1-bar release)")):
    """Ask the running controller for a musical accent."""
    _need_audio_extra()
    from nhj import inference_muzak
    from nhj.music import runtime
    runtime.note_accent(inference_muzak, intent)


@music_cli.command("demo")
def music_demo(
    out: str = typer.Option("music-demo.wav", "--out", "-o"),
    pack_dir: str = typer.Option("", "--pack", help="default: the configured pack (built on demand)"),
    continuation: bool = typer.Option(False, "--continuation", help="prime continuation sections (needs music.continuation configured)"),
):
    """Render a scripted timeline offline: 1, 2, 3, 4 sessions busy, a long turn, an error, recovery."""
    _need_audio_extra()
    import wave
    import numpy as np
    from nhj.music import runtime, synth
    from nhj.music.continuation import Composer
    from nhj.music.director import Director
    from nhj.music.pack import PackError, load_pack
    from nhj.music.source import render_timeline
    cfg = runtime.settings()
    dest = Path(pack_dir).expanduser() if pack_dir else runtime.pack_dir(cfg)
    try:
        pack = load_pack(dest)
    except PackError:
        synth.build_default_pack(dest)
        pack = load_pack(dest)
    director = Director(long_after_s=8, long_ramp_s=12)
    composer = None
    if continuation:
        composer = Composer(pack, cfg.get("continuation") or {})
        if not composer.enabled:
            app.print("[red]continuation is not configured (music.continuation.enabled + command)[/red]")
            raise typer.Exit(1)
        for layers in ({"kick", "bass", "hats", "clap", "arp", "pad"},):
            if not composer.prime(frozenset(layers)):
                app.print(f"[red]continuation failed: {composer.last_error}[/red]")
                raise typer.Exit(1)
    bar_s = 4 * 60.0 / pack.bpm
    script = [(4 * bar_s, 1, 0.0, None), (4 * bar_s, 2, 0.0, None), (4 * bar_s, 3, 0.0, None),
              (8 * bar_s, 4, 0.0, None), (8 * bar_s, 4, 12.0, None), (8 * bar_s, 4, 22.0, None),
              (4 * bar_s, 4, 0.0, "err"), (4 * bar_s, 4, 0.0, "ok"), (4 * bar_s, 2, 0.0, None)]
    audio, log = render_timeline(pack, director, script, composer,
                                 accent_gain=float(cfg.get("accent_gain", runtime.DEFAULT_ACCENT_GAIN)))
    pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2")
    with wave.open(out, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(pcm.tobytes())
    labels = []
    for bar, label in log:
        if not labels or labels[-1][1] != label:
            labels.append((bar, label))
    app.print(f"[green]✓[/green] {out}  ({len(audio) / 48000:.1f} s)   plan: " + " → ".join(f"bar {b}: {name}" for b, name in labels))


@cli.command("say", context_settings={"allow_interspersed_args": False})
def say_cmd(
    text: list[str] = typer.Argument(..., help='the words to speak, or "-" to read them from stdin'),
    severity: str = typer.Option("info", "--severity", "-s",
                                 help="success | info | warning | error | attention | celebrate (or ok|step|warn|err|attn)"),
    character: str = typer.Option("", "--character", "-c", help="explicit character (jan|bazza|karren)"),
    rewrite: bool = typer.Option(False, "--rewrite", help="let the character rephrase it (default: speak exactly this text)"),
    wait: bool = typer.Option(False, "--wait", help="block until the worker has dispatched it (default: return at once)"),
    timeout: float = typer.Option(30.0, "--timeout", help="seconds to wait with --wait; then status 124"),
    strict: bool = typer.Option(False, "--strict", help="status 10 when it cannot be spoken (muted, voice off, no engine)"),
    max_chars: int = typer.Option(240, "--max-chars", help="refuse longer text (at most 500)"),
):
    """Speak exactly this text, in a character's voice. For scripts, cron and CI.

    The words are only ever the ones you give (arguments, or stdin with "-"); the character picks the
    voice and delivery, not the words. Statuses: 0 delivered, 2 usage/bounds, 10 undeliverable
    (--strict, or rejected), 124 --wait timed out. Muted, headless or voice-off calls print the text
    to stderr instead, so the message is never lost.
    """
    import sys
    from nhj import event, resources, say
    try:
        resources.load_env()                           # TTS_ENGINE etc. from the checkout's .env
    except Exception:
        pass
    try:
        intent = say.intent_for(severity)
        words = say.read_text(text, sys.stdin, max_chars)
    except say.SayError as e:
        print(f"nhj say: {e}", file=sys.stderr)
        raise typer.Exit(say.EXIT_USAGE)
    source, _ = _hook_identity("", {})
    try:
        ev = event.validate(intent, message=words, character=character, source=source, literal=not rewrite)
    except event.VibeValidationError as e:
        print(f"nhj say: {e}", file=sys.stderr)
        raise typer.Exit(say.EXIT_USAGE)
    def _cached() -> bool:                            # literal text already cached -> playable with no engine
        try:
            from nhj.adapters import audio
            from nhj.characters import character_by_name, resolve_character
            ch = character_by_name(character, intent) if character else resolve_character(intent)
            return audio.literal_clip_cached(ch, intent, words)
        except Exception:
            return False
    speak = say.can_speak(source, None if rewrite else _cached)
    if not speak.ok:
        print(words, file=sys.stderr)                 # muted / voice off / no engine: the text still reaches you
    from nhj.queue_manager import QueueManager
    try:
        qm = QueueManager()
        name = qm.add(**ev.to_kwargs())
        qm.start_worker_if_needed()
    except Exception as e:
        print(f"nhj say: could not queue the message ({type(e).__name__})", file=sys.stderr)
        raise typer.Exit(say.EXIT_UNDELIVERED)
    if wait:
        outcome = say.wait_processed(qm.queue_dir, name, timeout)
        if outcome == "timeout":
            raise typer.Exit(say.EXIT_TIMEOUT)
        if outcome == "rejected":
            print("nhj say: the worker rejected the message", file=sys.stderr)
            raise typer.Exit(say.EXIT_UNDELIVERED)
    if strict and not speak.ok:
        print(f"nhj say: not spoken: {speak.reason}", file=sys.stderr)
        raise typer.Exit(say.EXIT_UNDELIVERED)


@cli.command("run", context_settings={"allow_interspersed_args": False, "ignore_unknown_options": True})
def run_cmd(
    command: list[str] = typer.Argument(..., help="the command to run, e.g. `nhj run -- make build`"),
    label: str = typer.Option("", "--label", "-l", help="name to speak (default: the command's basename, never its arguments)"),
    min_seconds: float = typer.Option(10.0, "--min-seconds", "-m",
                                      help="announce a success only if it took at least this long (failures always speak)"),
    only_failures: bool = typer.Option(False, "--only-failures", help="stay silent unless the command fails"),
    character: str = typer.Option("", "--character", "-c", help="explicit character (jan|bazza|karren)"),
):
    """Run a command and announce how it ended; its exit status passes through unchanged.

    Prints nothing itself. Success -> `ok` ("make finished in 12 seconds"), failure -> `err`
    ("make failed with status 3"), interruption -> `warn`. Arguments and output are never spoken.
    """
    from nhj import runwrap
    name = runwrap.clean_label(label) if label else runwrap.clean_label(runwrap.default_label(command))
    returncode, seconds = runwrap.run_command(command)
    try:
        outcome = runwrap.decide(returncode, seconds, name, min_seconds, only_failures)
        if outcome:
            source, _ = _hook_identity("", {})
            runwrap.announce(outcome, source, character)
    except Exception:
        pass                                   # NHJ's own failure never replaces the command's status
    raise typer.Exit(runwrap.exit_status(returncode))


def main():
    cli()


if __name__ == "__main__":
    main()

