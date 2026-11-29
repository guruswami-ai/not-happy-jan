# Improvement Proposals (paste-ready GitHub issues)

Drafted 2026-11-29 from the repo audit. Each section below is a standalone,
copy-paste-ready issue for https://github.com/guruswami-ai/not-happy-jan/issues/new
(suggested title + labels included). Claims verified against `main` @ 32d0f48.

---

## Issue 1 — Gradually widen the Ruff rule set beyond E/F

**Suggested title:** `Enhancement: expand Ruff lint rules (UP, B, SIM, TRY, RET, ARG) with an incremental rollout plan`
**Labels:** enhancement, tech-debt, good first issue

### Problem
`[tool.ruff.lint] select = ["E4", "E7", "E9", "F"]` (pyproject.toml, per the
policy documented in issue #56) keeps us safe on correctness but misses whole
classes of findings that are cheap to fix and prevent future bugs:

* **UP** (pyupgrade) — we target py311 but still write pre-3.10 idioms
  (`Optional[X]`, `Union[X, Y]`, `%`-style formatting in places).
* **B** (bugbear) — loop-variable capture in closures, mutable default args,
  `raise ... from` omissions: real bug patterns, not style.
* **SIM / RET / ARG** — simplify-able conditionals, redundant returns, unused
  function arguments; all mechanical cleanups.
* **TRY** — exception-handling hygiene (currently ~120 bare-ish
  `except Exception` sites in `src/nhj/` with no policy enforcement).

### Proposed solution
Don't flip everything on at once (the explicit-select comment in pyproject.toml
warns about exactly that drift). Instead:

1. Run `ruff check --select UP,B,SIM,RET,ARG,TRY src/ tests/` and triage.
2. Enable rules one family per PR, smallest-diff first (`ARG` → `RET` → `SIM`
   → `UP` → `B` → `TRY`), using `--fix` where autofixable.
3. For any rule with too many hits to fix in one PR, add per-file-ignores as a
   stepping stone and remove them incrementally.
4. Update the lint-policy comment block in pyproject.toml as each family lands.

### Acceptance criteria
* [ ] Triage report posted (counts per rule family, autofix ratio)
* [ ] At least `ARG`, `RET`, `UP` enabled in `select` with CI green
* [ ] Rollout order documented in the pyproject.toml policy comment

---

## Issue 2 — Audit silent `except Exception` handlers in hook/worker paths

**Suggested title:** `Bug/Enhancement: ~120 blanket "except Exception" sites swallow errors silently — adopt a suppression/logging convention`
**Labels:** bug candidate, enhancement, tech-debt

### Problem
`grep -rn "except Exception" src/nhj | wc -l` reports **120** sites. Many are
deliberate (a notification hook must never break Claude Code), but there is no
convention distinguishing *intentional* suppression from *forgotten* error
handling. When a LaMetric/MQTT/haptics adapter silently stops working, users
see "no sound/no lights" and we have nothing to debug from.

### Proposed solution
1. Adopt a three-tier convention:
   * **Intentional ignore** → rewrite as `with contextlib.suppress(SpecificError):`
     (narrows the exception type and self-documents).
   * **Best-effort with diagnostics** → route through a shared `_log` helper
     (see Issue 4) so the failure lands in the rotating log file.
   * **Must-not-fail boundary** (top of every hook entry point) → keep
     `except Exception` but require a trailing `# noqa: BLE001`-style marker or
     an allowlist comment explaining why.
2. Add a Ruff `BLE`/`TRY302` selection pass (pairs with Issue 1) to catch new
   offenders at review time.
3. Prioritize the hot paths first: `hook.py`, `notify_hook.py`, `prompt_hook.py`,
   `adapters/*`.

### Acceptance criteria
* [ ] Convention documented in CONTRIBUTING.md / AGENTS.md
* [ ] All adapters + hooks audited; every remaining blanket handler annotated
* [ ] Count of unannotated `except Exception:` in `src/nhj/` is zero

---

## Issue 3 — Split `cli.py` (1,863 lines) into Typer sub-apps

**Suggested title:** `Refactor: decompose src/nhj/cli.py into focused command modules`
**Labels:** refactor, tech-debt

### Problem
`src/nhj/cli.py` is **1,863 lines** covering setup wizards, media management,
server control, tuning, status/diagnostics, and uninstall. It's the largest
module in the package, it accumulates late imports to keep cold-start cheap
(E402 ignores exist for this), and it makes unrelated PRs collide in one file.

### Proposed solution
Split by user-facing noun using Typer sub-apps (`app.add_typer(...)`):

```
src/nhj/cli/__init__.py      # root app, main(), global callbacks
src/nhj/cli/setup.py         # nhj setup*, doctor
src/nhj/cli/media.py         # nhj setup-media, voices/clips management
src/nhj/cli/service.py       # nhj start/stop/status/logs (serverctl glue)
src/nhj/cli/tune.py          # volume/mode/scene knobs
src/nhj/cli/_common.py       # shared console, exit helpers, lazy-import utils
```

Rules of thumb:
* Keep `nhj.cli:main` import path stable (entry point in pyproject.toml and any
  shell completions reference it).
* Preserve lazy imports per-module so `nhj --help` stays fast.
* Pure move-refactor first (no behavior change) in one PR; polish in follow-ups.

### Acceptance criteria
* [ ] No file in `src/nhj/cli/` exceeds ~400 lines
* [ ] `nhj --help` output and all subcommand behavior unchanged (snapshot test)
* [ ] Cold-start time unchanged or better (`time python -m nhj.cli --help`)

---

## Issue 4 — Replace ad-hoc prints/file writes with structured logging

**Suggested title:** `Enhancement: unified logging via stdlib logging (rotation, NHJ_LOG_LEVEL, single _log helper)`
**Labels:** enhancement, observability

### Problem
Diagnostics today are scattered: direct `print()`/rich console writes, bespoke
file appends in several modules, and swallowed exceptions (Issue 2). There's no
rotation, no level control, and hook processes (which run per-event, short
lived) interleave writes to the same files without coordination.

### Proposed solution
1. Add `src/nhj/log.py`: one `get_logger(name)` built on stdlib `logging`,
   configured once from env: `NHJ_LOG_LEVEL` (default WARNING for hooks,
   INFO for servers), `NHJ_LOG_FILE` (RotatingFileHandler, e.g. 1 MB × 3).
2. Route every existing manual log write through it; keep rich-console output
   for interactive CLI UX (that's presentation, not logging).
3. Register `NHJ_LOG_LEVEL` / `NHJ_LOG_FILE` in `env_registry.py` and
   `.env.example` so they're discoverable.
4. This helper is the destination for Issue 2's "best-effort with diagnostics"
   tier — land together or immediately before it.

### Acceptance criteria
* [ ] No module under `src/nhj/` opens a log file directly
* [ ] `tail`-able, rotated log exists for hook + server failures
* [ ] Levels documented in docs/ and .env.example

---

## Issue 5 — Close CI gaps: coverage, Python 3.13, type checking

**Suggested title:** `CI: add coverage reporting, Python 3.13 to the matrix, and a static type-check job`
**Labels:** ci, testing, tech-debt

### Problem
Verified against current `main`:
* `.github/workflows/ci.yml` test matrix runs **only 3.11 and 3.12**, but
  pyproject classifiers advertise **3.13** — advertised support is untested.
* No coverage measurement anywhere (`grep -ri cov pyproject.toml .github/workflows`
  is empty), so we can't see regressions in exercised code.
* Type hints exist throughout the codebase but nothing checks them; hint rot
  is invisible until runtime.

### Proposed solution
1. **Matrix**: add `"3.13"` to both test jobs in ci.yml (or drop the classifier
   if MLX/av wheels block it — decide explicitly either way).
2. **Coverage**: add `pytest-cov` to `dev` extras, run
   `pytest --cov=nhj --cov-report=term-missing`, publish the % as a PR comment
   (e.g. `MishaKav/pytest-coverage-comment`). Set a ratchet floor slightly
   below current coverage and raise it over time rather than picking a magic number.
3. **Type check**: add a non-blocking-then-blocking mypy (or pyright) job,
   starting with `--follow-imports=skip` + a permissive config and a strict list
   for core modules (`event.py`, `config_schema.py`, `queue_manager.py`).
4. Optional hygiene while in there: pin the `uv` version installed in CI
   (`setup-uv@vX with uv-version: ...`) so toolchain drift doesn't surprise us.

### Acceptance criteria
* [ ] CI green on 3.11 / 3.12 / 3.13 (or classifier updated)
* [ ] Coverage reported on every PR with a ratchet floor
* [ ] Type-check job runs on PRs; core modules strict

---

## Issue 6 — `nhj doctor`: preflight checks before downloads & service start

**Suggested title:** `Feature: nhj doctor — verify disk/RAM/network/platform before setup-media and server start`
**Labels:** enhancement, ux

### Problem
`nhj setup-media` downloads model weights and voice packs; the Qwen3-TTS warm
server needs significant RAM on Apple Silicon. Today, failures surface as
mid-download errors or a worker that dies on OOM with no clear message
(observability gap compounded by Issues 2/4). Linux/Windows users get partial
support (MLX is Darwin/arm64-only) discovered only at runtime.

### Proposed solution
Add `nhj doctor` (fits naturally in `cli/setup.py` from Issue 3) with checks:
* Platform gate: warn early on non-Darwin/arm64 that local TTS is unavailable
  and suggest `TTS_ENGINE=none`.
* Disk space vs. required download size before `setup-media` starts.
* Free RAM vs. the mlx-audio model footprint before server start.
* Reachability probes for optional devices (LaMetric LAN auth, MQTT broker).
* Config validation via the existing `config_schema.py`.
Wire it into `install.sh` end-of-run and into the bug_report.yml intake ("please
run nhj doctor and paste output").

### Acceptance criteria
* [ ] `nhj doctor` exits nonzero when a blocking condition is found
* [ ] setup-media and server start call the relevant subset as a preflight
* [ ] Documented in README troubleshooting + bug report template

---

## Issue 7 — Simplify the module-level `__getattr__` trick in hook.py

**Suggested title:** `Refactor: replace lazy module __getattr__ compat shim in nhj.hook with plain functions`
**Labels:** refactor, good first issue

### Problem
`src/nhj/hook.py` declares compatibility names at module scope (comment at
line ~33: *"Compatibility declarations only; module __getattr__ resolves these
on access"*; `def __getattr__(name)` at line ~48). This hides dependencies from
readers, linters, and IDE navigation for marginal import-time savings in a
process whose cost is dominated by subprocess spawn anyway.

### Proposed solution
Measure first (`python -X importtime -c "import nhj.hook"`); if the deferred
imports don't materially affect hook latency (likely — hooks already lazy-load
what matters), replace the shim with explicit accessor functions or top-level
imports. If some deferral *is* justified, keep only those names and document
each one's reason inline.

### Acceptance criteria
* [ ] Hook latency measured before/after and posted
* [ ] Either the shim is gone, or each remaining lazy name has a documented reason
* [ ] `rg "__getattr__" src/nhj` returns nothing unjustified
