"""SWE pipeline custom triggers and actions plugin.

Provides custom trigger callables and action handlers specific to the SWE pipeline,
referenced from pipeline JSON configs via "callable": "cronpypeline.plugins.swe_plugin.xxx".
"""

import json
import os
import re
import shlex
import shutil
import subprocess  # nosec B404 - subprocess is used by design to run git commands for pipeline state detection
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request

from cronpypeline.actions import (
    ActionResult,
    ActionSpec,
    NoRedirectHandler,
    TickContext,
)
from cronpypeline.io_utils import write_json_atomic, write_text_atomic
from cronpypeline.plugins import spellbook_app as sb
from cronpypeline.plugins.git_auth import auth_config_args, auth_env
from cronpypeline.plugins.issue_store import (
    create_issue,
    issue_filename,
    load_issues,
    parse_frontmatter,
    set_issue_status,
)
from cronpypeline.plugins.swe_diagnostics import ruff_target_version_args
from cronpypeline.reporting import update_latest_symlink, write_report

PHASE_A_BRANCH = "swe-pipeline/phase-a-hygiene"
PHASE_A_GIT_AUTHOR_NAME = "Valyrian SWE Pipeline"
PHASE_A_GIT_AUTHOR_EMAIL = "swe-pipeline@valyrian.tech"

GITHUB_RECHECK_SECONDS = 10 * 60
PR_POLL_COOLDOWN_SECONDS = 15 * 60
PR_POLL_MAX_COOLDOWN_SECONDS = 60 * 60
SWE_SUBDIR = ".SWE"
GITHUB_SESSION_FILE = f"{SWE_SUBDIR}/github_session.json"

SWE_WORKSPACE_DIR = Path("/spellbook_data/Serendipity/swe/workspace")
TASKS_DIR = SWE_WORKSPACE_DIR / "tasks"
REVIEW_RANKING_MARKER = f"{SWE_SUBDIR}/markers/review_ranked.json"

GIT_BIN = shutil.which("git") or "git"


_GH_OPENER = urllib.request.build_opener(NoRedirectHandler())


class _GhPostAccepted:
    """Sentinel returned by :func:`_gh_api_post` for an accepted-but-unparseable POST.

    Indicates the server returned an expected (2xx) status but the response
    body could not be JSON-decoded. It is distinct from ``None`` (a definite
    failure), so callers can tell an accepted request apart from one that is
    safe to retry.
    """


_GH_POST_ACCEPTED = _GhPostAccepted()


def _parse_utc_datetime(s: str) -> datetime | None:
    """Parse an ISO datetime string, normalizing naive datetimes to UTC.

    :param s: ISO datetime string.
    :returns: Timezone-aware datetime in UTC, or None if unparseable.
    """
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


def detect_open_issue(context: dict[str, Any]) -> bool:
    """Trigger: detect if there's an open issue to work on.

    Scans ``.SWE/issues/*.md`` files with YAML frontmatter for ``status: open``.

    :param context: Trigger context dict with ``target_dir``.
    :returns: True if at least one open issue exists.
    """
    target_dir = Path(context.get("target_dir", "."))
    issues = load_issues(target_dir)
    return any(issue.status == "open" for issue in issues)


def detect_deadcode_trigger(context: dict[str, Any]) -> bool:
    """Trigger: fire if deadcode report is missing AND skip_deadcode is not set.

    :param context: Trigger context dict with ``target_dir`` and ``target_config``.
    :returns: True if the deadcode report is missing and skip_deadcode is not true.
    """
    target_config = context.get("target_config", {})
    if target_config.get("skip_deadcode"):
        return False
    target_dir = Path(context.get("target_dir", "."))
    if not (target_dir / ".SWE" / "repo_briefing.md").exists():
        return False
    return not (target_dir / ".SWE" / "reports" / "deadcode" / "latest.md").exists()


def _registry_file_from_context(context: TickContext) -> Path:
    """Resolve the repos.json registry path from the pipeline's target spec.

    :param context: Tick context carrying the pipeline instance.
    :returns: The registry file path, or the SWE default when unavailable.
    """
    pipeline = getattr(context, "pipeline", None)
    spec = getattr(getattr(pipeline, "config", None), "targets", None)
    file = getattr(spec, "file", None)
    if file:
        return Path(file)
    return SWE_WORKSPACE_DIR.parent / "repos.json"


def run_repo_init(action: ActionSpec, context: TickContext) -> ActionResult:
    """Custom action: clone and initialize a repo into the SWE workspace.

    Derives the git URL from the target's registry ``slug`` (or an explicit
    ``git_url`` param), then runs the standalone
    :func:`cronpypeline.plugins.initialize_repo.initialize_repo` helper. When
    ``context.force`` is set (manual reinit), the repo dir, its task dirs, and
    all markers are removed before re-cloning.

    :param action: Action spec (params may override ``git_url``, ``repos_dir``,
        ``tasks_dir``, ``registry_file``, ``python``, and carry pipeline-level
        ``spellbook`` defaults).
    :param context: Tick context with the target and per-target config.
    :returns: ActionResult with the init summary in ``data``.
    """
    from cronpypeline.plugins import initialize_repo as init_mod

    params = action.params
    target_config = context.target_config or {}

    git_url = params.get("git_url") or target_config.get("git_url")
    if not git_url:
        slug = target_config.get("slug")
        if not slug:
            return ActionResult(
                success=False,
                stderr="No git_url or slug in target config; cannot initialize repo",
            )
        git_url = f"https://github.com/{slug}.git"

    repos_dir = Path(params.get("repos_dir") or context.workspace_dir)
    tasks_dir = Path(params.get("tasks_dir") or (repos_dir.parent / "tasks"))
    registry_file = params.get("registry_file")
    if registry_file:
        registry_file = Path(registry_file)
    else:
        registry_file = _registry_file_from_context(context)

    python = params.get("python") or target_config.get("python")
    spellbook_defaults = params.get("spellbook") or {}

    if context.dry_run:
        return ActionResult(
            success=True,
            dry_run=True,
            command=f"initialize_repo {git_url}" + (" --force" if context.force else ""),
        )

    try:
        summary = init_mod.initialize_repo(
            git_url,
            force=context.force,
            python=python,
            repos_dir=repos_dir,
            tasks_dir=tasks_dir,
            registry_file=registry_file,
            spellbook_defaults=spellbook_defaults,
        )
    except FileExistsError as exc:
        return ActionResult(success=False, stderr=str(exc))
    except subprocess.CalledProcessError as exc:
        return ActionResult(
            success=False,
            stderr=f"command failed: {exc}",
            exit_code=exc.returncode,
        )
    except Exception as exc:  # noqa: BLE001
        return ActionResult(success=False, stderr=f"{type(exc).__name__}: {exc}")

    return ActionResult(success=True, data=summary)


def _spellbook_spec(action: ActionSpec, context: TickContext) -> tuple[sb.SpellbookSpec, Path]:
    """Resolve the Spellbook spec and per-target root for a target.

    :param action: Action spec carrying optional pipeline-level ``spellbook`` defaults.
    :param context: Tick context with the target and per-target config.
    :returns: Tuple of (spec, per-target root directory).
    :raises ValueError: If the target is not a Spellbook app.
    """
    defaults = dict(action.params.get("spellbook") or {})
    spec = sb.SpellbookSpec.from_config(context.target_config or {}, defaults)
    if spec is None:
        raise ValueError(
            "target is not a spellbook app (set spellbook.app in the registry entry)"
        )
    root = sb.target_root(sb.spellbook_dir(context.workspace_dir), context.target)
    return spec, root


def run_spellbook_ensure_server(action: ActionSpec, context: TickContext) -> ActionResult:
    """Custom action: ensure the target's Spellbook server is running.

    Idempotent: reuses a live server, replaces a stale one, and otherwise
    installs the shared framework base (once), allocates a port, writes the
    per-target conf and starts a detached server. Later stages call this before
    exercising the app's HTTP endpoints.

    :param action: Action spec carrying optional pipeline-level ``spellbook`` defaults.
    :param context: Tick context with the target and per-target config.
    :returns: ActionResult with ``url``, ``port``, ``root`` and ``server`` in ``data``.
    """
    if context.dry_run:
        return ActionResult(success=True, dry_run=True, command="spellbook_ensure_server")

    try:
        spec, root = _spellbook_spec(action, context)
        python_exe = sb.base_python(sb.base_dir(sb.spellbook_dir(context.workspace_dir)), spec)
        server = sb.ensure_server(root, spec, python_exe)
    except Exception as exc:  # noqa: BLE001
        return ActionResult(success=False, stderr=f"{type(exc).__name__}: {exc}")

    port = int(server.get("port", 0))
    return ActionResult(
        success=True,
        data={
            "url": sb.server_url(port),
            "port": port,
            "root": str(root),
            "server": server,
        },
    )


def run_spellbook_stop_server(action: ActionSpec, context: TickContext) -> ActionResult:
    """Custom action: stop the target's Spellbook server.

    :param action: Action spec carrying optional pipeline-level ``spellbook`` defaults.
    :param context: Tick context with the target and per-target config.
    :returns: ActionResult with ``stopped`` and ``root`` in ``data``.
    """
    if context.dry_run:
        return ActionResult(success=True, dry_run=True, command="spellbook_stop_server")

    try:
        _spec, root = _spellbook_spec(action, context)
        stopped = sb.stop_server(root)
    except Exception as exc:  # noqa: BLE001
        return ActionResult(success=False, stderr=f"{type(exc).__name__}: {exc}")

    return ActionResult(success=True, data={"stopped": stopped, "root": str(root)})


def _resolve_latest_report(target_dir: Path, subdir: str) -> Path | None:
    """Resolve the latest.md symlink in a report subdir to the actual report file.

    :param target_dir: Target repo directory.
    :param subdir: Report subdirectory name under ``.SWE/reports/``.
    :returns: Resolved report Path, or None if not found.
    """
    latest = target_dir / ".SWE" / "reports" / subdir / "latest.md"
    if not (latest.exists() or latest.is_symlink()):
        return None
    report_path = latest.resolve() if latest.is_symlink() else latest
    if not report_path.exists():
        return None
    return report_path


def detect_lint_fail(context: dict[str, Any]) -> bool:
    """Trigger: fire when lint report shows errors that need a fix agent.

    - Lint report must exist (latest.md in .SWE/reports/lint/)
    - Error count > 0
    - Auto-fixable count == 0, OR autofix was already attempted (applied_for marker exists)
    - No existing ``queued_for_{stem}.marker`` in .SWE/markers/

    :param context: Trigger context dict with ``target_dir``.
    :returns: True if a lint fix agent should be queued.
    """
    target_dir = Path(context.get("target_dir", "."))
    report_path = _resolve_latest_report(target_dir, "lint")
    if report_path is None:
        return False
    try:
        text = report_path.read_text(encoding="utf-8")
    except OSError:
        return False
    m_errors = re.search(r'\*\*errors\*\*:\s*(\d+)', text)
    if not m_errors:
        m_errors = re.search(r'(\d+)\s+error\(s\)', text)
    errors = int(m_errors.group(1)) if m_errors else 0
    m_fixable = re.search(r'\*\*fixable\*\*:\s*(\d+)', text)
    if not m_fixable:
        m_fixable = re.search(r'(\d+)\s+auto-fixable', text)
    fixable = int(m_fixable.group(1)) if m_fixable else 0
    if errors <= 0:
        return False
    if fixable > 0:
        autofix_marker = target_dir / ".SWE" / "reports" / "lint-autofix" / f"applied_for_{report_path.stem}.marker"
        if not autofix_marker.exists():
            return False
    marker = target_dir / ".SWE" / "markers" / f"queued_for_{report_path.stem}.marker"
    return not marker.exists()


def _detect_report_fail(target_dir: Path, report_subdir: str) -> bool:
    """Check if a report shows FAIL and no dedup marker exists.

    :param target_dir: Target repo directory.
    :param report_subdir: Report subdirectory name under .SWE/reports/.
    :returns: True if report first line contains '— FAIL' and no dedup marker.
    """
    report_path = _resolve_latest_report(target_dir, report_subdir)
    if report_path is None:
        return False
    try:
        first_line = report_path.read_text(encoding="utf-8").splitlines()[0]
    except (OSError, IndexError):
        return False
    if "— FAIL" not in first_line:
        return False
    marker = target_dir / ".SWE" / "markers" / f"queued_for_{report_path.stem}.marker"
    return not marker.exists()


def detect_docstring_fail(context: dict[str, Any]) -> bool:
    """Trigger: fire when docstring report shows FAIL.

    :param context: Trigger context dict with ``target_dir``.
    :returns: True if a docstring fix agent should be queued.
    """
    target_dir = Path(context.get("target_dir", "."))
    return _detect_report_fail(target_dir, "docstrings")


def detect_typecheck_fail(context: dict[str, Any]) -> bool:
    """Trigger: fire when typecheck report shows FAIL.

    :param context: Trigger context dict with ``target_dir``.
    :returns: True if a typecheck fix agent should be queued.
    """
    target_dir = Path(context.get("target_dir", "."))
    return _detect_report_fail(target_dir, "typecheck")


def detect_security_fail(context: dict[str, Any]) -> bool:
    """Trigger: fire when security report shows FAIL.

    :param context: Trigger context dict with ``target_dir``.
    :returns: True if a security fix agent should be queued.
    """
    target_dir = Path(context.get("target_dir", "."))
    return _detect_report_fail(target_dir, "security")


def detect_coverage_fail(context: dict[str, Any]) -> bool:
    """Trigger: fire when coverage report shows FAIL (below threshold).

    :param context: Trigger context dict with ``target_dir``.
    :returns: True if a coverage fix agent should be queued.
    """
    target_dir = Path(context.get("target_dir", "."))
    return _detect_report_fail(target_dir, "coverage")


def detect_vulture_fail(context: dict[str, Any]) -> bool:
    """Trigger: fire when deadcode report shows FAIL.

    Mirrors the old pipeline's ``detect_a6_fix_agent`` logic:
    - Deadcode report must exist (latest.md in .SWE/reports/deadcode/)
    - First line contains "— FAIL"
    - No existing ``queued_for_{stem}.marker`` in .SWE/markers/

    :param context: Trigger context dict with ``target_dir``.
    :returns: True if a deadcode fix agent should be queued.
    """
    target_dir = Path(context.get("target_dir", "."))
    report_path = _resolve_latest_report(target_dir, "deadcode")
    if report_path is None:
        return False
    try:
        first_line = report_path.read_text(encoding="utf-8").splitlines()[0]
    except (OSError, IndexError):
        return False
    if "— FAIL" not in first_line:
        return False
    marker = target_dir / ".SWE" / "markers" / f"queued_for_{report_path.stem}.marker"
    return not marker.exists()


def detect_session_complete(context: dict[str, Any]) -> bool:
    """Trigger: fire when a GitHub session's issue is terminal and no PR will follow.

    Mirrors the old pipeline's ``detect_c_github_session_terminal`` logic:
    - GitHub session is active
    - No PR was ever published (pr_published.json doesn't exist)
    - The session's issue has status 'discarded', or 'done' with nothing left
      to publish

    A ``done`` issue is not terminal by itself: the GATE marks an issue done as
    soon as the fix is verified and merged into the integration branch, which
    happens *before* ``C-pr-title``/``C-publish`` open the PR.  Finalizing the
    session at that point would close the GitHub issue as "not actionable"
    while its fix is still waiting to be published, so ``done`` only counts as
    terminal when the integration branch has no unpublished commits.

    :param context: Trigger context dict with ``target_dir``.
    :returns: True if the session should be finalized.
    """
    target_dir = Path(context.get("target_dir", "."))
    session_file = target_dir / ".SWE" / "github_session.json"
    if not session_file.exists():
        return False
    try:
        session = json.loads(session_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not session.get("active"):
        return False
    pr_marker = target_dir / ".SWE" / "pr_published.json"
    if pr_marker.exists():
        return False
    issue_id = session.get("issue_id", "")
    if not issue_id:
        return False
    try:
        issue_path = target_dir / ".SWE" / "issues" / f"{issue_filename(issue_id)}.md"
    except ValueError:
        return False
    if not issue_path.exists():
        return False
    try:
        fm, _ = parse_frontmatter(issue_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    status = fm.get("status")
    if status == "discarded":
        return True
    if status != "done":
        return False
    # ``done`` means "the fix is in the integration branch", not "no PR is
    # coming".  Only finalize when there is nothing left to publish.
    target_config = context.get("target_config") or {}
    if (target_config.get("delivery") or "").strip() != "open_pr":
        return True
    default_branch = target_config.get("default_branch") or "main"
    return _integration_ahead_by(target_dir, default_branch) == 0


def select_issue(action: ActionSpec, context: TickContext) -> tuple[bool, str]:
    """Select the first open issue and mark it as triaged.

    If a ``review_ranked.json`` marker exists, the issue listed there is
    selected first. Otherwise the first open issue by filename is selected.

    :param action: Action spec (no special params needed).
    :param context: Tick context with target directory.
    :returns: Tuple of (success, message).
    """
    target_dir = context.target_dir
    issues = load_issues(target_dir)
    open_issues = [i for i in issues if i.status == "open" and i.id is not None]
    if not open_issues:
        return False, "No open issues to select"

    ranking_marker = target_dir / SWE_SUBDIR / "markers" / "review_ranked.json"
    if ranking_marker.exists():
        try:
            data = json.loads(ranking_marker.read_text(encoding="utf-8"))
            ranked_id = data.get("issue_id")
            if ranked_id:
                for issue in open_issues:
                    if str(issue.id) == str(ranked_id):
                        set_issue_status(target_dir, issue.id, "triaged")
                        return True, f"Selected issue {issue.id}"
        except (OSError, json.JSONDecodeError):
            pass

    open_issues.sort(key=lambda i: str(i.id))
    selected = open_issues[0]
    set_issue_status(target_dir, selected.id, "triaged")
    return True, f"Selected issue {selected.id}"


def finalize_session(action: ActionSpec, context: TickContext) -> ActionResult:
    """Finalize a completed GitHub session.

    Mirrors the original ``detect_c_github_session_terminal`` execute logic:
    - Post a comment on the GitHub issue explaining the discard
    - Close the GitHub issue via API
    - Mark the session as inactive and completed

    :param action: Action spec (no special params needed).
    :param context: Tick context with target directory and config.
    :returns: ActionResult indicating success.
    """
    if context.dry_run:
        return ActionResult(success=True, dry_run=True)

    target_dir = context.target_dir
    target_config = context.target_config
    session_file = target_dir / ".SWE" / "github_session.json"
    if not session_file.exists():
        return ActionResult(success=False, stderr="No session file found")
    try:
        session = json.loads(session_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ActionResult(success=False, stderr="Failed to read session file")

    issue_id = session.get("issue_id", "")
    issue_path = None
    try:
        issue_path = target_dir / ".SWE" / "issues" / f"{issue_filename(issue_id)}.md"
    except ValueError:
        issue_path = None
    gh_number = 0
    if issue_path is not None and issue_path.exists():
        try:
            fm, _ = parse_frontmatter(issue_path.read_text(encoding="utf-8"))
            gh_number = int(fm.get("github_number", 0))
        except (OSError, ValueError):
            pass

    token = _load_github_token(target_config)
    slug = (target_config.get("slug") or "").strip()

    closed_ok = True
    if gh_number and token and "/" in slug:
        owner, gh_repo_name = slug.split("/", 1)
        msg = (
            "The SWE pipeline reviewed this issue and determined no code "
            "changes are needed — the issue appears to already be addressed "
            "or is not actionable. Closing."
        )
        posted = _gh_api_post(
            owner, gh_repo_name, f"issues/{gh_number}/comments",
            {"body": msg}, token, expected_statuses=(200, 201),
        )
        closed = _gh_api_patch(
            owner, gh_repo_name, f"issues/{gh_number}",
            {"state": "closed"}, token,
        )
        closed_ok = posted is not None and closed is not None

    if closed_ok:
        session["active"] = False
        session["completed"] = True
        session["completed_at"] = datetime.now(timezone.utc).isoformat()
    else:
        session["gh_close_pending"] = True
    write_json_atomic(session_file, session)
    return ActionResult(success=True, data={"gh_number": gh_number})


def detect_agent_forgot_marker(context: dict[str, Any]) -> bool:
    """Trigger: detect if agent forgot to write completion marker.

    Fires when: queue is empty + git commits exist on branch but no completion marker.

    :param context: Trigger context dict with ``target_dir`` and optional ``queue_dir``.
    :returns: True if the agent likely forgot to write the completion marker.
    """
    target_dir = Path(context.get("target_dir", "."))

    # Check if coding_complete.marker is missing
    if (target_dir / "coding_complete.marker").exists():
        return False

    # Check if task.json exists (active task)
    task_file = target_dir / "task.json"
    if not task_file.exists():
        return False

    # Check if there are git commits on the current branch
    git_bin = shutil.which("git")
    if git_bin is None:
        return False
    try:
        result = subprocess.run(  # nosec B603 - git_bin is resolved to an absolute path via shutil.which; args are a static list
            [git_bin, "log", "--oneline", "-1"],
            cwd=str(target_dir),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode != 0:
            return False
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False

    # Check if queue is empty
    queue_dir = context.get("queue_dir")
    if queue_dir:
        queue_path = Path(queue_dir)
        if queue_path.exists() and any(queue_path.iterdir()):
            return False

    return True


TASK_BRANCH_PREFIX = "swe-pipeline/task_"


def cleanup_git_branch(action: ActionSpec, context: TickContext) -> tuple[bool, str]:
    """Clean up git branch after failure.

    The task branch is validated before any destructive command is run: it
    must start with ``TASK_BRANCH_PREFIX`` (the canonical ``swe-pipeline/task_``
    prefix produced by ``_task_branch_name``). If it does not, the function
    returns early with ``(False, "Refusing to delete unexpected branch: ...")``
    and no git command is run at all. This check prevents accidental
    force-deletion of unrelated branches — including ``INTEGRATION_BRANCH``
    itself (which does not carry the task prefix) and option-like names that
    begin with ``-``.

    Otherwise it runs ``git checkout {INTEGRATION_BRANCH}`` (i.e.
    ``git checkout swe-pipeline/integration``), ignoring ``TimeoutExpired`` and
    ``FileNotFoundError``, then ``git branch -D -- {task_branch}`` — the ``--``
    separator ensures a branch name that looks like an option is not treated as
    a flag. If the delete command exits non-zero, it returns
    ``(False, stderr-or-fallback-message)``; on success it returns
    ``(True, "Cleaned up branch {task_branch}")``.

    :param action: Action spec with optional ``task_branch`` param.
    :param context: Tick context with target directory.
    :returns: Tuple of (success, message).
    """
    target_dir = context.target_dir
    task_branch = action.params.get("task_branch", f"{TASK_BRANCH_PREFIX}branch")

    if not task_branch.startswith(TASK_BRANCH_PREFIX):
        return False, f"Refusing to delete unexpected branch: {task_branch}"

    try:
        subprocess.run(  # nosec B603 - commands are static lists passed without a shell
            [GIT_BIN, "checkout", INTEGRATION_BRANCH],
            cwd=str(target_dir), capture_output=True, timeout=30, check=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass

    try:
        result = subprocess.run(  # nosec B603 - commands are static lists passed without a shell
            [GIT_BIN, "branch", "-D", "--", task_branch],
            cwd=str(target_dir), capture_output=True, text=True, timeout=30, check=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False, f"Failed to delete branch {task_branch}"

    if result.returncode != 0:
        return False, result.stderr.strip() or f"Failed to delete branch {task_branch}"

    return True, f"Cleaned up branch {task_branch}"


def reset_issue_status(action: ActionSpec, context: TickContext) -> tuple[bool, str]:
    """Reset issue status to 'open' after failure.

    Updates the issue's frontmatter status field back to 'open'.

    :param action: Action spec with ``issue_id`` param.
    :param context: Tick context with target directory.
    :returns: Tuple of (success, message).
    """
    target_dir = context.target_dir
    issue_id = action.params.get("issue_id")

    result = set_issue_status(target_dir, issue_id, "open")
    if result:
        return True, f"Reset issue {issue_id} to open"
    return False, f"Issue {issue_id} not found"


def _git(repo_dir: Path, *args: str, check: bool = True, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    """Run a git command in the given repo directory.

    :param repo_dir: Target repo directory.
    :param args: Git command arguments.
    :param check: If True, raise on non-zero exit.
    :param timeout: Timeout in seconds for the git command.
    :returns: CompletedProcess result.
    """
    try:
        return subprocess.run(
            [GIT_BIN, "-C", str(repo_dir), *args],
            capture_output=True, text=True, check=check, timeout=timeout,
        )  # nosec B603 - args are controlled by the plugin
    except subprocess.TimeoutExpired as e:
        raise subprocess.TimeoutExpired(
            cmd=e.cmd, timeout=timeout,
            output=(e.stdout or b"").decode() if isinstance(e.stdout, bytes) else e.stdout,
            stderr=(e.stderr or b"").decode() if isinstance(e.stderr, bytes) else e.stderr,
        ) from e


def _git_push_with_token(
    repo_dir: Path,
    token: str,
    *,
    set_upstream: bool = False,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    """Push the integration branch authenticated with an explicit token.

    The token is handed to git through a one-shot credential helper that reads
    it from the environment, so it never appears in the process argument list
    (visible via ``ps``) nor in git's error output.  Ambient credential helpers
    are cleared first, so a stale entry in ``~/.git-credentials`` can never
    override the configured token — otherwise a rotated token would keep
    failing the push with a 403 naming whichever account the stale entry
    belongs to, while every GitHub API call (which uses the configured token)
    kept succeeding.

    :param repo_dir: Target repo directory.
    :param token: GitHub token used to authenticate the push.
    :param set_upstream: If True, pass ``--set-upstream``.
    :param timeout: Timeout in seconds for the push.
    :returns: CompletedProcess result.
    """
    args = [GIT_BIN, "-C", str(repo_dir), *auth_config_args(), "push"]
    if set_upstream:
        args.append("--set-upstream")
    args += ["origin", INTEGRATION_BRANCH]
    return subprocess.run(
        args, capture_output=True, text=True, timeout=timeout, check=False,
        env=auth_env(token),
    )  # nosec B603 - git push with fixed args


def ensure_phase_a_branch(repo_dir: Path, verbose: bool = False) -> bool:
    """Ensure repo is on PHASE_A_BRANCH and .SWE/ is gitignored.

    Creates the branch from current HEAD if missing. Idempotent.

    :param repo_dir: Target repo directory.
    :param verbose: If True, print progress.
    :returns: True on success, False if not a git repo.
    """
    try:
        _git(repo_dir, "rev-parse", "--git-dir")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False

    try:
        cur = _git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if cur != PHASE_A_BRANCH:
            existing = _git(
                repo_dir, "branch", "--list", PHASE_A_BRANCH, check=False,
            ).stdout.strip()
            if existing:
                _git(repo_dir, "checkout", PHASE_A_BRANCH)
            else:
                _git(repo_dir, "checkout", "-b", PHASE_A_BRANCH)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False

    gitignore = repo_dir / ".gitignore"
    needs_add = True
    existing_content = ""
    if gitignore.exists():
        existing_content = gitignore.read_text(encoding="utf-8")
        for line in existing_content.splitlines():
            if line.strip() in (".SWE/", ".SWE"):
                needs_add = False
                break

    if needs_add:
        sep = "" if (not existing_content or existing_content.endswith("\n")) else "\n"
        gitignore.write_text(existing_content + sep + ".SWE/\n", encoding="utf-8")
        commit_phase_a_change(repo_dir, "chore(swe): gitignore SWE pipeline artifacts", paths=[".gitignore"])

    return True


def commit_phase_a_change(
    repo_dir: Path, message: str, paths: list[str] | None = None,
) -> str | None:
    """Stage and commit changes on PHASE_A_BRANCH. No-op if tree is clean.

    :param repo_dir: Target repo directory.
    :param message: Commit message.
    :param paths: Optional list of paths to stage (default: git add -A).
    :returns: Commit SHA, or None on no-op/failure.
    """
    try:
        if paths:
            _git(repo_dir, "add", "--", *paths)
        else:
            _git(repo_dir, "add", "-A")

        staged = _git(repo_dir, "diff", "--cached", "--name-only").stdout.strip()
        if not staged:
            return None

        env = os.environ.copy()
        env["GIT_AUTHOR_NAME"] = PHASE_A_GIT_AUTHOR_NAME
        env["GIT_AUTHOR_EMAIL"] = PHASE_A_GIT_AUTHOR_EMAIL
        env["GIT_COMMITTER_NAME"] = PHASE_A_GIT_AUTHOR_NAME
        env["GIT_COMMITTER_EMAIL"] = PHASE_A_GIT_AUTHOR_EMAIL
        subprocess.run(
            [GIT_BIN, "-C", str(repo_dir), "commit", "-m", message],
            check=True, env=env, capture_output=True, text=True, timeout=60,
        )  # nosec B603 - static args
        return _git(repo_dir, "rev-parse", "HEAD").stdout.strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def detect_lint_autofix(context: dict[str, Any]) -> bool:
    """Trigger: fire when lint report has auto-fixable errors and no prior autofix marker.

    Mirrors the original ``detect_a2_autofix`` logic:
    - Lint report must exist (latest.md in .SWE/reports/lint/)
    - Auto-fixable count > 0
    - No existing ``applied_for_{stem}.marker`` in .SWE/reports/lint-autofix/

    :param context: Trigger context dict with ``target_dir``.
    :returns: True if autofix should run.
    """
    target_dir = Path(context.get("target_dir", "."))
    report_path = _resolve_latest_report(target_dir, "lint")
    if report_path is None:
        return False
    try:
        text = report_path.read_text(encoding="utf-8")
    except OSError:
        return False
    m_fixable = re.search(r"\*\*fixable\*\*:\s*(\d+)", text)
    if not m_fixable:
        m_fixable = re.search(r"(\d+)\s+auto-fixable", text)
    fixable = int(m_fixable.group(1)) if m_fixable else 0
    if fixable <= 0:
        return False
    autofix_dir = target_dir / ".SWE" / "reports" / "lint-autofix"
    marker = autofix_dir / f"applied_for_{report_path.stem}.marker"
    return not marker.exists()


def run_lint_autofix(action: ActionSpec, context: TickContext) -> ActionResult:
    """Run ruff --fix, write report, commit, and invalidate A2 latest.md.

    Mirrors the original ``detect_a2_autofix`` execute logic:
    - Switches to PHASE_A_BRANCH
    - Runs ``ruff check --fix .``
    - Writes timestamped report to .SWE/reports/lint-autofix/
    - Creates applied_for_{stem}.marker
    - Commits changes if any fixes were applied
    - Deletes A2 latest.md so it regenerates on next tick

    :param action: Action spec with optional ``command`` param (default: ruff check --fix .).
    :param context: Tick context with target directory.
    :returns: ActionResult indicating success/failure.
    """
    if context.dry_run:
        return ActionResult(success=True, dry_run=True)

    target_dir = context.target_dir
    report_path = _resolve_latest_report(target_dir, "lint")
    if report_path is None:
        return ActionResult(success=False, stderr="No lint report found")

    ensure_phase_a_branch(target_dir)

    command = action.params.get("command", "ruff check --fix .")
    started_at = datetime.now(timezone.utc).isoformat()
    t0 = datetime.now(timezone.utc)
    try:
        cmd_args = shlex.split(command)
    except ValueError as e:
        return ActionResult(success=False, stderr=f"Invalid command: {e}")
    if not cmd_args:
        return ActionResult(success=False, stderr="Empty command string")
    target_version_args = ruff_target_version_args(target_dir, cmd_args)
    if target_version_args:
        cmd_args += target_version_args
        command = " ".join(cmd_args)
    try:
        proc = subprocess.run(  # nosec B603 - arg list, no shell
            cmd_args, cwd=str(target_dir),
            capture_output=True, text=True, timeout=600, check=False,
        )
        stdout, stderr, exit_code = proc.stdout, proc.stderr, proc.returncode
    except subprocess.TimeoutExpired:
        return ActionResult(success=False, stderr="ruff --fix timed out (600s)")
    except (FileNotFoundError, OSError):
        return ActionResult(success=False, stderr=f"Command not found: {cmd_args[0]}")
    duration_s = (datetime.now(timezone.utc) - t0).total_seconds()

    combined = stdout + "\n" + stderr
    m = re.search(r"\((\d+)\s+fixed", combined) or re.search(r"Fixed\s+(\d+)\s+errors?", combined)
    fixed_count = int(m.group(1)) if m else 0

    autofix_dir = target_dir / ".SWE" / "reports" / "lint-autofix"
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    report_name = f"{ts}.md"
    content = "\n".join([
        f"# Lint Autofix — applied {fixed_count} fix(es)",
        "",
        f"- **Repo:** `{target_dir.name}`",
        f"- **Started at:** {started_at}",
        f"- **Duration:** {duration_s:.2f}s",
        f"- **Command:** `{command}`",
        f"- **Exit code:** {exit_code}",
        f"- **Source A2 report:** `{report_path.name}`",
        f"- **Fixes applied (parsed):** {fixed_count}",
        "",
        "## Stdout",
        "",
        "```",
        stdout.strip() or "(empty)",
        "```",
        "",
        "## Stderr",
        "",
        "```",
        stderr.strip() or "(empty)",
        "```",
        "",
    ])
    write_report(autofix_dir, report_name, content)
    update_latest_symlink(autofix_dir, "latest.md", report_name)

    if fixed_count > 0:
        commit_phase_a_change(target_dir, f"style: apply ruff safe auto-fixes ({fixed_count})")

    marker = autofix_dir / f"applied_for_{report_path.stem}.marker"
    write_text_atomic(marker, f"autofix applied at {started_at} -> {report_name}\n")

    if fixed_count > 0:
        a2_latest = target_dir / ".SWE" / "reports" / "lint" / "latest.md"
        try:
            if a2_latest.exists() or a2_latest.is_symlink():
                a2_latest.unlink()
        except OSError:
            pass

    return ActionResult(success=True, data={"fixed_count": fixed_count})


# ─── GitHub API helpers ─────────────────────────────────────────────────────


_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _parse_env_file(path: Path) -> dict[str, str]:
    """Parse a .env file into a dict without mutating os.environ.

    Simple line-based parser: skips blank lines, comment lines (starting with
    ``#``), and lines without an ``=``.  Strips keys and values, strips
    matching surrounding single or double quotes from values, and only keeps
    entries whose key is a valid environment-variable name
    (``^[A-Za-z_][A-Za-z0-9_]*$``).

    An unreadable or non-UTF-8 file yields an empty dict.

    :param path: Path to the .env file.
    :returns: Dict mapping environment-variable names to values.
    """
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        if key and _ENV_KEY_RE.match(key):
            values[key] = val
    return values


def _load_env_token(env_file: Path, keys: tuple[str, ...]) -> str | None:
    """Read a token value from a .env file without mutating os.environ.

    Uses ``dotenv_values`` from python-dotenv if available, otherwise falls
    back to :func:`_parse_env_file`.  Returns the first truthy (post-strip)
    value among ``keys``, in order, or None if none is present.  This is a
    best-effort convenience layer: an unreadable or non-UTF-8 ``.env`` file is
    treated as having no matching value rather than raising.

    :param env_file: Path to the .env file.
    :param keys: Environment-variable names to look for, in priority order.
    :returns: Token string, or None.
    """
    try:
        from dotenv import dotenv_values  # type: ignore[import-not-found]
        values = dotenv_values(env_file)
    except ImportError:
        values = _parse_env_file(env_file)
    except (OSError, UnicodeDecodeError):
        values = {}
    for key in keys:
        val = values.get(key)
        if val is None:
            continue
        val = val.strip()
        if val:
            return val
    return None


def _load_github_token(target_config: dict[str, Any]) -> str | None:
    """Load a GitHub token from target_config or environment.

    Resolution order: per-repo ``github_token`` → ``SWE_GITHUB_TOKEN`` →
    ``GITHUB_TOKEN`` → ``.env`` file (via python-dotenv, if installed).

    ``SWE_GITHUB_TOKEN`` / ``GITHUB_TOKEN`` are the canonical and recommended
    token sources.  The ``.env`` fallback is deliberately restricted to
    pipeline-owned locations to avoid loading credentials from untrusted
    directories:

    * ``$SWE_ENV_FILE`` — an explicit opt-in path to a ``.env`` file, honoured
      only if the environment variable is set and non-empty, and
    * ``SWE_WORKSPACE_DIR/.env`` — the pipeline-owned workspace directory.

    Ancestor directories and ``~/.env`` are intentionally NOT searched.

    The ``.env`` file is read directly (never loaded into ``os.environ``), so
    this function never mutates the process environment.

    :param target_config: Per-target config dict.
    :returns: Token string, or None.
    """
    token = (target_config.get("github_token") or "").strip()
    if token:
        return token
    for key in ("SWE_GITHUB_TOKEN", "GITHUB_TOKEN"):
        val = os.environ.get(key, "")
        if val:
            return val
    # Fallback: read a .env file from an explicit override or the workspace dir.
    env_candidates: list[Path] = []
    env_file_override = os.environ.get("SWE_ENV_FILE", "").strip()
    if env_file_override:
        env_candidates.append(Path(env_file_override))
    env_candidates.append(SWE_WORKSPACE_DIR / ".env")
    for env_file in env_candidates:
        if not env_file.exists():
            continue
        token = _load_env_token(env_file, ("SWE_GITHUB_TOKEN", "GITHUB_TOKEN"))
        if token:
            return token
    return None


def _load_env_file(path: Path) -> None:
    """Load environment variables from a .env file into ``os.environ``.

    Deprecated: retained only for backwards compatibility with callers and
    tests that monkeypatch ``_load_env_file``.  The production code path no
    longer calls this function; :func:`_load_github_token` now reads ``.env``
    files directly via :func:`_load_env_token` without mutating the process
    environment.

    :param path: Path to the .env file.
    """
    for key, val in _parse_env_file(path).items():
        if key not in os.environ:
            os.environ[key] = val


def _gh_log_failure(method: str, endpoint: str, error: Exception) -> None:
    """Log a GitHub API failure to stderr.

    :param method: HTTP method (GET/POST/PATCH).
    :param endpoint: API endpoint that failed.
    :param error: The exception that caused the failure.
    """
    code = getattr(error, "code", "")
    body = ""
    read = getattr(error, "read", None)
    if callable(read):
        try:
            raw = read()
            if isinstance(raw, bytes):
                body = raw.decode("utf-8", "replace")
            elif isinstance(raw, str):
                body = raw
        except OSError:
            body = ""
    print(
        f"[gh] {method} {endpoint} failed: {code} {body[:200]}".rstrip(),
        file=sys.stderr,
    )


def _gh_api_get_list(
    owner: str, gh_repo: str, endpoint: str, token: str,
    params: dict[str, str] | None = None,
) -> list[dict[str, Any]] | None:
    """GET from the GitHub REST API, expecting a JSON list.

    :param owner: Repo owner.
    :param gh_repo: Repo name.
    :param endpoint: API endpoint (e.g. "issues").
    :param token: GitHub auth token.
    :param params: Optional query parameters.
    :returns: List of dicts, or None on error.
    """
    url = f"https://api.github.com/repos/{owner}/{gh_repo}/{endpoint}"
    if params:
        url += "?" + urlencode(params)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        req = Request(url, headers=headers, method="GET")
        with _GH_OPENER.open(req, timeout=30) as resp:  # nosec B310 - HTTPS URL to GitHub API
            data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, list):
                return data
            return None
    except (HTTPError, URLError, OSError) as e:
        _gh_log_failure("GET", endpoint, e)
        return None


def _gh_api_get_all_pages(
    owner: str, gh_repo: str, endpoint: str, token: str,
    params: dict[str, str] | None = None,
    max_pages: int = 10,
) -> list[dict[str, Any]]:
    """GET all pages from a paginated GitHub REST API list endpoint.

    Follows pagination by requesting ``per_page=100`` and incrementing ``page``
    until the endpoint is exhausted (a page returns fewer than 100 items or an
    empty chunk) or ``max_pages`` is reached.

    Like :func:`_gh_api_get_all_pages_raise`, but swallows the underlying
    ``HTTPError``/``URLError``/``OSError`` and returns ``[]`` instead of
    raising, so a caller can treat a failed fetch as an empty result.

    :param owner: Repo owner.
    :param gh_repo: Repo name.
    :param endpoint: API endpoint (e.g. "issues").
    :param token: GitHub auth token.
    :param params: Optional base query parameters.
    :param max_pages: Safety cap on the number of pages fetched.
    :returns: Aggregated list of dicts across all fetched pages.
    """
    try:
        return _gh_api_get_all_pages_raise(
            owner, gh_repo, endpoint, token,
            params=params, max_pages=max_pages,
        )
    except (HTTPError, URLError, OSError) as e:
        _gh_log_failure("GET", endpoint, e)
        return []


def _gh_api_get_all_pages_raise(
    owner: str, gh_repo: str, endpoint: str, token: str,
    params: dict[str, str] | None = None,
    max_pages: int = 10,
) -> list[dict[str, Any]]:
    """GET all pages from a paginated GitHub REST API list endpoint.

    Like :func:`_gh_api_get_all_pages`, but RAISES the underlying
    ``HTTPError``/``URLError``/``OSError`` instead of swallowing them, so a
    caller can distinguish a failed fetch from a legitimately empty list.

    :param owner: Repo owner.
    :param gh_repo: Repo name.
    :param endpoint: API endpoint (e.g. "pulls/7/reviews").
    :param token: GitHub auth token.
    :param params: Optional base query parameters.
    :param max_pages: Safety cap on the number of pages fetched.
    :returns: Aggregated list of dicts across all fetched pages.
    :raises HTTPError: On a non-2xx response.
    :raises URLError: On a network-level failure.
    :raises OSError: On a lower-level socket/stream failure.
    """
    results: list[dict[str, Any]] = []
    page = 1
    while page <= max_pages:
        p = dict(params or {})
        p.update({"per_page": "100", "page": str(page)})
        url = f"https://api.github.com/repos/{owner}/{gh_repo}/{endpoint}"
        if p:
            url += "?" + urlencode(p)
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        req = Request(url, headers=headers, method="GET")
        with _GH_OPENER.open(req, timeout=30) as resp:  # nosec B310 - HTTPS URL to GitHub API
            chunk = json.loads(resp.read().decode("utf-8"))
        if not chunk:
            break
        results.extend(chunk)
        if len(chunk) < 100:
            break
        page += 1
    return results


def _gh_api_post(
    owner: str, gh_repo: str, endpoint: str, payload: dict, token: str,
    expected_statuses: tuple[int, ...] = (201,),
) -> dict[str, Any] | _GhPostAccepted | None:
    """POST to the GitHub REST API.

    :param owner: Repo owner.
    :param gh_repo: Repo name.
    :param endpoint: API endpoint.
    :param payload: JSON body dict.
    :param token: GitHub auth token.
    :param expected_statuses: HTTP status codes considered success.
    :returns: Response JSON dict on a successful decode, ``None`` when the
        request failed (an exception was raised) or the server returned an
        unexpected status, or :data:`_GH_POST_ACCEPTED` when the server
        returned an expected status but the response body could not be
        JSON-decoded (e.g. a body-less 200/201). The sentinel reflects that
        the server-side side-effect of the POST has still occurred.
    """
    url = f"https://api.github.com/repos/{owner}/{gh_repo}/{endpoint}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
    }
    try:
        body = json.dumps(payload).encode("utf-8")
        req = Request(url, data=body, headers=headers, method="POST")
        with _GH_OPENER.open(req, timeout=30) as resp:  # nosec B310 - HTTPS URL to GitHub API
            if resp.status not in expected_statuses:
                return None
            raw = resp.read()
            try:
                return json.loads(raw.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                print(
                    f"[gh] POST {endpoint} accepted (status {resp.status}) "
                    "but response body could not be JSON-decoded; "
                    "treating as accepted",
                    file=sys.stderr,
                )
                return _GH_POST_ACCEPTED
    except (HTTPError, URLError, OSError) as e:
        _gh_log_failure("POST", endpoint, e)
        return None


def _gh_api_patch(
    owner: str, gh_repo: str, endpoint: str, payload: dict, token: str,
) -> dict[str, Any] | None:
    """PATCH to the GitHub REST API.

    :param owner: Repo owner.
    :param gh_repo: Repo name.
    :param endpoint: API endpoint.
    :param payload: JSON body dict.
    :param token: GitHub auth token.
    :returns: Response JSON dict, or None on error.
    """
    url = f"https://api.github.com/repos/{owner}/{gh_repo}/{endpoint}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
    }
    try:
        body = json.dumps(payload).encode("utf-8")
        req = Request(url, data=body, headers=headers, method="PATCH")
        with _GH_OPENER.open(req, timeout=30) as resp:  # nosec B310 - HTTPS URL to GitHub API
            return json.loads(resp.read().decode("utf-8"))
    except (HTTPError, URLError, OSError) as e:
        _gh_log_failure("PATCH", endpoint, e)
        return None


def _read_github_session(target_dir: Path) -> dict[str, Any] | None:
    """Read the GitHub session marker.

    :param target_dir: Target repo directory.
    :returns: Session dict, or None if absent/unparseable.
    """
    path = target_dir / GITHUB_SESSION_FILE
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _git_issue_type_from_labels(labels: list[dict[str, Any]]) -> str:
    """Map GitHub labels to issue type values.

    :param labels: List of label dicts from GitHub API.
    :returns: Issue type string.
    """
    for label in labels:
        name = (label.get("name") or "").lower()
        if name == "bug":
            return "bug"
        if name == "enhancement":
            return "enhancement"
        if name == "refactor":
            return "refactor"
    return "enhancement"


def _git_issue_already_ingested(target_dir: Path, gh_number: int) -> bool:
    """Check if a GitHub issue with this number already exists in .SWE/issues/.

    :param target_dir: Target repo directory.
    :param gh_number: GitHub issue number.
    :returns: True if already ingested.
    """
    issues_dir = target_dir / SWE_SUBDIR / "issues"
    if not issues_dir.is_dir():
        return False
    for path in sorted(issues_dir.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        fm, _ = parse_frontmatter(text)
        if not fm:
            continue
        if fm.get("source") != "github":
            continue
        if str(fm.get("github_number", "")) == str(gh_number):
            return True
    return False


# ─── B1: GitHub issue intake ────────────────────────────────────────────────


def detect_b1_issue_gathering(context: dict[str, Any]) -> bool:
    """Trigger: fire when GitHub issue intake should run.

    Mirrors the original ``detect_b1_issue_gathering`` logic:
    - No active GitHub session
    - No published PR awaiting a terminal state
    - Idle or completed session (or recheck interval elapsed)
    - Token available
    - Slug configured (contains '/')
    - Target has not been finalized (C-finalize marker absent)

    :param context: Trigger context dict with ``target_dir`` and ``target_config``.
    :returns: True if B1 should run.
    """
    target_dir = Path(context.get("target_dir", "."))
    target_config = context.get("target_config", {})

    # Short-circuit: if the target has been finalized after PR merge, stop polling
    if (target_dir / SWE_SUBDIR / "markers" / "c_finalize.marker").exists():
        return False

    # A published PR that has not reached a terminal state still owns the
    # current work.  Starting a new session now would overwrite the session the
    # PR belongs to, so the merge would be credited to the wrong issue.
    pr_marker = target_dir / SWE_SUBDIR / "pr_published.json"
    if pr_marker.exists():
        try:
            pr_data = json.loads(pr_marker.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pr_data = {}
        if pr_data.get("pr_number") and pr_data.get("pr_state", "open") not in ("merged", "rejected"):
            return False

    session = _read_github_session(target_dir)
    if session is not None:
        if session.get("active"):
            return False
        # Determine the recheck reference timestamp.
        # Completed sessions use completed_at; idle sessions use checked_at.
        recheck_at = session.get("completed_at", "") or session.get("checked_at", "")
        if recheck_at:
            last = _parse_utc_datetime(recheck_at)
            if last is not None:
                ago = (datetime.now(timezone.utc) - last).total_seconds()
                if ago < GITHUB_RECHECK_SECONDS:
                    return False

    token = _load_github_token(target_config)
    if not token:
        return False

    slug = (target_config.get("slug") or "").strip()
    return "/" in slug


def _strip_newlines(value: str) -> str:
    """Remove newline and carriage-return characters from a string.

    Externally-sourced fields that end up in issue frontmatter (e.g. GitHub
    label names, repo names, or URLs) must not contain newlines, because
    :func:`cronpypeline.plugins.issue_store.serialize_frontmatter` rejects any
    string value containing ``\\n`` or ``\\r``. Values without newlines are
    returned unchanged.

    :param value: String to sanitize.
    :returns: The string with all newline characters removed.
    """
    return value.replace("\n", "").replace("\r", "")


def _start_github_session(session_path: Path, gh_number: Any, issue_id: str) -> None:
    """Write a new active GitHub session and reset the session-terminal marker.

    ``C-session-terminal``'s completion marker is a plain file marker, so it
    would otherwise stay on disk forever and prevent every later session from
    being finalized.

    :param session_path: Path to the target's ``.SWE/github_session.json``.
    :param gh_number: GitHub issue number.
    :param issue_id: Issue store ID.
    """
    write_json_atomic(session_path, {
        "active": True,
        "github_number": gh_number,
        "issue_id": issue_id,
        "started_at": datetime.now(timezone.utc).isoformat(),
    })
    terminal_marker = session_path.parent / "markers" / "session_finalized.marker"
    try:
        terminal_marker.unlink(missing_ok=True)
    except OSError:
        pass


def run_b1_issue_gathering(action: ActionSpec, context: TickContext) -> ActionResult:
    """Fetch oldest open GitHub issue with configured label and ingest it.

    Mirrors the original ``detect_b1_issue_gathering`` execute logic:
    - Calls GitHub API for open issues with the configured label
    - If no issues: writes idle session marker with checked_at timestamp
    - If issues found: picks oldest, writes issue file, creates active session
    - If issue already ingested: creates session pointing to existing issue

    If the GitHub API fetch fails, returns ``ActionResult(success=False)`` and
    does not write an idle session marker.

    :param action: Action spec (no special params needed).
    :param context: Tick context with target directory and config.
    :returns: ActionResult indicating success/failure.
    """
    if context.dry_run:
        return ActionResult(success=True, dry_run=True)

    target_dir = context.target_dir
    target_config = context.target_config
    token = _load_github_token(target_config)
    if not token:
        return ActionResult(success=False, stderr="No GitHub token available")

    slug = (target_config.get("slug") or "").strip()
    if "/" not in slug:
        return ActionResult(success=False, stderr=f"Invalid slug: {slug}")
    owner, gh_repo_name = slug.split("/", 1)

    issue_label = (target_config.get("issue_label") or "swe-pipeline").strip()
    repo_name = _strip_newlines(context.target)

    try:
        issues = _gh_api_get_all_pages_raise(
            owner, gh_repo_name, "issues", token,
            params={"state": "open", "labels": issue_label},
        )
    except (HTTPError, URLError, OSError) as e:
        _gh_log_failure("GET", "issues", e)
        return ActionResult(success=False, stderr=f"Failed to fetch GitHub issues: {e}")
    issues = [i for i in issues if "pull_request" not in i]

    session_path = target_dir / GITHUB_SESSION_FILE
    session_path.parent.mkdir(parents=True, exist_ok=True)

    if not issues:
        write_json_atomic(session_path, {
            "active": False,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        })
        return ActionResult(success=True, data={"issues_found": 0})

    oldest = min(issues, key=lambda i: i.get("created_at", ""))
    gh_number = oldest.get("number")
    if not gh_number:
        return ActionResult(success=False, stderr="No issue number in GitHub response")

    if _git_issue_already_ingested(target_dir, gh_number):
        _start_github_session(session_path, gh_number, f"github-{gh_number}")
        return ActionResult(success=True, data={"issue_id": f"github-{gh_number}", "already_ingested": True})

    issue_id = f"github-{gh_number}"
    title = oldest.get("title", f"GitHub Issue #{gh_number}")
    body = oldest.get("body") or ""
    gh_url = _strip_newlines(oldest.get("html_url", "") or "")
    gh_labels = [_strip_newlines(l.get("name", "")) for l in oldest.get("labels", [])]
    issue_type = _strip_newlines(_git_issue_type_from_labels(oldest.get("labels", [])))

    try:
        create_issue(
            target_dir,
            issue_data={
                "id": issue_id,
                "status": "open",
                "source": "github",
                "type": issue_type,
                "repo": repo_name,
                "labels": gh_labels,
                "github_number": gh_number,
                "github_url": gh_url,
            },
            body=f"# {title}\n\n{body}",
        )
    except ValueError as exc:
        return ActionResult(
            success=False,
            stderr=f"Failed to create issue from GitHub data: {exc}",
        )

    _start_github_session(session_path, gh_number, issue_id)

    return ActionResult(success=True, data={"issue_id": issue_id, "gh_number": gh_number})


# ─── Task detection helper ──────────────────────────────────────────────────


def _find_active_task(repo_name: str) -> Path | None:
    """Return the most recent unfinished task dir for this repo, if any.

    A task is "unfinished" when its task.json exists but no gate.json has been
    written yet. Scans all date buckets in TASKS_DIR.

    :param repo_name: Repo name to match in task.json.
    :returns: Path to the active task dir, or None.
    """
    if not TASKS_DIR.is_dir():
        return None
    candidates: list[Path] = []
    for date_dir in sorted(TASKS_DIR.iterdir()):
        if not date_dir.is_dir():
            continue
        for task_dir in date_dir.iterdir():
            if not task_dir.is_dir():
                continue
            if not (task_dir / "task.json").exists():
                continue
            if (task_dir / "gate.json").exists():
                continue
            try:
                task = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if task.get("repo_name") == repo_name:
                candidates.append(task_dir)
    if not candidates:
        return None

    def _task_mtime(p: Path) -> tuple[float, str]:
        """Return a sort key for a task dir based on its task.json mtime.

        :param p: Task directory path.
        :returns: Tuple of (mtime, dir name) used as a ``max`` key.
        """
        try:
            return (p / "task.json").stat().st_mtime, str(p)
        except OSError:
            return (0.0, str(p))  # Treat missing file as oldest

    return max(candidates, key=_task_mtime)


def _count_open_review_issues(target_dir: Path) -> int:
    """Count open review-sourced issues.

    :param target_dir: Target repo directory.
    :returns: Count of open review issues.
    """
    count = 0
    issues_dir = target_dir / SWE_SUBDIR / "issues"
    if not issues_dir.is_dir():
        return 0
    for path in sorted(issues_dir.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        fm, _ = parse_frontmatter(text)
        if not fm:
            continue
        if fm.get("status") != "open":
            continue
        if fm.get("source") != "review":
            continue
        count += 1
    return count


# ─── C-review-ranking: Queue agent to pick most important review issue ───────


def detect_c_review_ranking(context: dict[str, Any]) -> bool:
    """Trigger: fire when there are >=2 open review issues to triage.

    Conditions:
    - No active GitHub session
    - No active task
    - >= 2 open review-sourced issues
    - No review_ranked.json marker (pipeline completion marker handles this)

    :param context: Trigger context dict with ``target_dir`` and ``target``.
    :returns: True if the triage agent should be queued.
    """
    target_dir = Path(context.get("target_dir", "."))
    repo_name = context.get("target", "")

    session = _read_github_session(target_dir)
    if session is not None and session.get("active"):
        return False

    if _find_active_task(repo_name) is not None:
        return False

    open_review = _count_open_review_issues(target_dir)
    return open_review >= 2


def run_c_review_ranking(action: ActionSpec, context: TickContext) -> ActionResult:
    """Queue an agent to review open issues and pick the most important one.

    The agent reads all open review-sourced issues from ``.SWE/issues/``,
    evaluates their importance, and writes the chosen issue ID to
    ``.SWE/markers/review_ranked.json`` (the stage's completion marker).

    :param action: Action spec (no special params needed).
    :param context: Tick context with target directory and name.
    :returns: ActionResult indicating success, with ``async`` data for the
        pipeline to create a processing marker.
    """
    if context.dry_run:
        return ActionResult(success=True, dry_run=True)

    from cronpypeline.plugins.swe_prompts import _build_queue_handler

    target_dir = context.target_dir
    repo_name = context.target

    issues = load_issues(target_dir)
    open_review = [
        i for i in issues
        if i.status == "open" and i.source == "review" and i.id is not None
    ]
    if not open_review:
        return ActionResult(success=False, stderr="No open review issues to triage")

    issue_list = "\n".join(
        f"- **{i.id}**: {i.body.splitlines()[0] if i.body.strip() else '(no description)'}"
        for i in sorted(open_review, key=lambda x: str(x.id))
    )

    marker_path = target_dir / SWE_SUBDIR / "markers" / "review_ranked.json"

    prompt = f"""You are triaging issues for repository: {repo_name}

## Open Review Issues

The following issues were filed by a code review agent. Read each issue file
under ``{target_dir / SWE_SUBDIR / 'issues'}/`` for full details.

{issue_list}

## Task

1. Read each issue file listed above (use ReadFile).
2. Evaluate which issue is the most important to fix first — consider severity,
   impact, and whether it blocks other work.
3. Write your choice to ``{marker_path}`` using WriteFile with this exact format:

   {{"issue_id": "<the-issue-id>"}}

   Replace ``<the-issue-id>`` with the id of the issue you picked.
   Write ONLY the JSON — no extra text.
"""

    handler = _build_queue_handler({}, context)
    queue_action = ActionSpec(
        type=action.type,
        params={
            "agent": "IssueTriageAgent",
            "prompt": prompt,
        },
    )
    result = handler.execute(queue_action, context)
    if result.success and not result.dry_run:
        result.data = {**result.data, "async": True}
    return result


# ─── C-issue-fix: SELECT/GATE state machine ─────────────────────────────────


def detect_c_issue_fix(context: dict[str, Any]) -> bool:
    """Trigger: fire when there's an active task or an open issue to work on.

    Mirrors the original ``detect_c_issue_fix`` logic:
    - Active task exists (C-gate/C-stale/C-wait), OR
    - Open issue exists (C-select)
    - No active GitHub session (Phase C runs in default mode)

    When the issues-per-PR batch is full, only open coverage issues are
    eligible for selection (verification must complete before PR). Other
    open issues are left for the next cycle after a fresh clone.

    :param context: Trigger context dict with ``target_dir`` and ``target``.
    :returns: True if the issue-fix state machine should run.
    """
    target_dir = Path(context.get("target_dir", "."))
    repo_name = context.get("target", "")
    target_config = context.get("target_config", {})

    # Active task takes priority — but only fire if there's actionable work.
    # If the task is just waiting on an agent (no marker, not stale, no
    # commits to gate), return False so the pipeline can move to other
    # targets instead of monopolising every tick.
    active = _find_active_task(repo_name)
    if active is not None:
        from cronpypeline.plugins.issue_fix import (
            CODING_COMPLETE_MARKER,
            _is_task_stale,
            _read_task,
            _task_created_at,
        )
        # Gate: agent wrote coding_complete.marker
        if (active / CODING_COMPLETE_MARKER).exists():
            return True
        # Stale: cleanup + re-select needed
        if _is_task_stale(active):
            return True
        # Corrupted task.json: cleanup needed
        task = _read_task(active)
        if task is None:
            return True
        # Agent-finished-but-forgot-marker: gate needed
        issue_type = (task.get("issue_type") or "").lower()
        task_age = (datetime.now(timezone.utc) -
                    _task_created_at(active, task)).total_seconds() / 60
        if task_age >= 2 and issue_type != "review":
            # Non-review: check if agent committed but forgot marker
            branch = task.get("branch", "")
            if branch:
                try:
                    result = _git(target_dir, "log", "--oneline",
                                  f"{INTEGRATION_BRANCH}..{branch}", check=False)
                    if result.stdout.strip():
                        return True
                except OSError:
                    pass
        # Task is waiting on an agent — no actionable work this tick
        return False

    session = _read_github_session(target_dir)
    if session is not None and session.get("active"):
        # Allow the session's own issue to be selected (it hasn't been
        # started yet), and allow revision issues (from PR review change
        # requests) during an active GitHub session.
        session_issue_id = session.get("issue_id")
        issues = load_issues(target_dir)
        session_issue_open = session_issue_id and any(
            str(i.id) == str(session_issue_id) and i.status == "open" for i in issues
        )
        has_revision = any(i.status == "open" and (i.type or "") == "revision" for i in issues)
        if not session_issue_open and not has_revision:
            return False

    if _batch_is_full(target_dir, target_config):
        if _has_open_coverage_issues(target_dir):
            return True
        # Revision issues (from PR review change requests) must be processed
        # even when the batch is full — they are part of the PR review cycle.
        issues = load_issues(target_dir)
        return any(i.status == "open" and (i.type or "") == "revision" for i in issues)

    issues = load_issues(target_dir)
    return any(i.status == "open" for i in issues)


def run_c_issue_fix(action: ActionSpec, context: TickContext) -> ActionResult:
    """Drive the SELECT/GATE state machine for issue fixes.

    Calls the native ``issue_fix`` module which auto-detects whether to gate
    an active task or select a new issue.

    :param action: Action spec (no special params needed).
    :param context: Tick context with target directory and name.
    :returns: ActionResult indicating success/failure.
    """
    from cronpypeline.plugins.issue_fix import run_issue_fix_state_machine

    repo_name = context.target
    repo_dir = context.target_dir
    target_config = context.target_config

    try:
        ok = run_issue_fix_state_machine(
            repo_dir, repo_name, target_config, context,
            dry_run=context.dry_run, verbose=context.verbose,
        )
    except Exception as exc:  # noqa: BLE001
        return ActionResult(success=False, stderr=f"Issue fix failed: {exc}")

    if not ok and not context.dry_run:
        return ActionResult(success=False, stderr="Issue fix state machine returned False")

    return ActionResult(success=True, dry_run=context.dry_run, data={"stage": "c-issue-fix"})


# ─── C-phase shared helpers ─────────────────────────────────────────────────

INTEGRATION_BRANCH = "swe-pipeline/integration"
COVERAGE_TARGET = 100.0


def _coverage_target(target_config: dict[str, Any]) -> float:
    """Return the per-target coverage threshold, defaulting to COVERAGE_TARGET."""
    return float(target_config.get("coverage_threshold", COVERAGE_TARGET))


MAX_REVIEW_GENERATIONS = 3
MAX_REVIEW_ISSUES_PER_GENERATION = 3
MAX_PR_REVIEW_CYCLES = 3
DOC_SYNC_MARKER = "doc_sync.json"
DOC_SYNC_QUEUED_MARKER = "doc_sync_queued.json"
BATCH_MARKER_NAME = "issues_fixed_batch.json"
DEFAULT_ISSUES_PER_PR = 1


def integration_head_sha(target_dir: Path, default_branch: str) -> str | None:
    """Return the integration branch HEAD sha, or default branch tip.

    :param target_dir: Target repo directory.
    :param default_branch: Default branch name (e.g. 'main').
    :returns: SHA string, or None if neither branch resolves.
    """
    for ref in (INTEGRATION_BRANCH, default_branch):
        try:
            res = _git(target_dir, "rev-parse", "--verify", ref, check=False)
        except subprocess.TimeoutExpired:
            return None
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    return None


def _integration_ahead_by(target_dir: Path, default_branch: str) -> int:
    """Return how many commits the integration branch is ahead of the default branch.

    :param target_dir: Target repo directory.
    :param default_branch: Default branch name (e.g. 'main').
    :returns: Commit count, or 0 when it cannot be determined.
    """
    try:
        res = subprocess.run(
            [GIT_BIN, "-C", str(target_dir), "rev-list", "--count",
             f"{default_branch}..{INTEGRATION_BRANCH}"],
            capture_output=True, text=True, check=False, timeout=60,
        )  # nosec B603 - git with fixed args
        return int((res.stdout or "").strip() or "0")
    except (ValueError, subprocess.TimeoutExpired):
        return 0


def _sha_is_ancestor(target_dir: Path, ancestor_sha: str, descendant_ref: str) -> bool:
    """Check whether *ancestor_sha* is an ancestor of *descendant_ref*.

    Uses ``git merge-base --is-ancestor``.  Returns ``False`` on any git
    error or when *ancestor_sha* is empty.

    :param target_dir: Target repo directory.
    :param ancestor_sha: Potential ancestor commit SHA.
    :param descendant_ref: Ref (or SHA) to check ancestry against.
    :returns: True if *ancestor_sha* is reachable from *descendant_ref*.
    """
    if not ancestor_sha:
        return False
    try:
        res = subprocess.run(
            [GIT_BIN, "-C", str(target_dir), "merge-base", "--is-ancestor",
             ancestor_sha, descendant_ref],
            capture_output=True, check=False, timeout=60,
        )  # nosec B603 - git with fixed args
        return res.returncode == 0
    except subprocess.TimeoutExpired:
        return False


def _open_issue_count(target_dir: Path) -> int:
    """Count open issues under .SWE/issues/.

    When a GitHub session is active, only github-sourced issues are counted.

    :param target_dir: Target repo directory.
    :returns: Number of open issues.
    """
    session = _read_github_session(target_dir)
    github_only = session is not None and session.get("active", False)
    count = 0
    issues_dir = target_dir / SWE_SUBDIR / "issues"
    if not issues_dir.is_dir():
        return 0
    for path in sorted(issues_dir.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        fm, _ = parse_frontmatter(text)
        if not fm:
            continue
        if fm.get("status") != "open":
            continue
        if github_only and fm.get("source") != "github":
            continue
        count += 1
    return count


def _batch_marker_path(target_dir: Path) -> Path:
    """Return the path to the issues-fixed batch marker.

    :param target_dir: Target repo directory.
    :returns: Path to the batch marker file.
    """
    return target_dir / SWE_SUBDIR / "markers" / BATCH_MARKER_NAME


def _read_batch_marker(target_dir: Path) -> dict[str, Any] | None:
    """Read the issues-fixed batch marker, if it exists.

    :param target_dir: Target repo directory.
    :returns: Batch marker dict, or None if not present.
    """
    path = _batch_marker_path(target_dir)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _write_batch_marker(target_dir: Path, data: dict[str, Any]) -> None:
    """Write the issues-fixed batch marker.

    :param target_dir: Target repo directory.
    :param data: Batch marker data to write.
    """
    path = _batch_marker_path(target_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, data)


def _batch_fixed_count(target_dir: Path) -> int:
    """Return the number of successfully fixed issues in the current batch.

    :param target_dir: Target repo directory.
    :returns: Fixed count, or 0 if no batch marker exists.
    """
    marker = _read_batch_marker(target_dir)
    if marker is None:
        return 0
    return int(marker.get("fixed_count", 0))


def _issues_per_pr(target_config: dict[str, Any]) -> int:
    """Return the per-target issues-per-PR limit.

    :param target_config: Per-target config dict from repos.json.
    :returns: Maximum number of issues to fix before publishing a PR.
    """
    return int(target_config.get("issues_per_pr", DEFAULT_ISSUES_PER_PR))


def _batch_is_full(target_dir: Path, target_config: dict[str, Any]) -> bool:
    """Check if the current batch has reached the issues-per-PR limit.

    :param target_dir: Target repo directory.
    :param target_config: Per-target config dict from repos.json.
    :returns: True if the batch is full (fixed_count >= issues_per_pr).
    """
    return _batch_fixed_count(target_dir) >= _issues_per_pr(target_config)


def _increment_batch_fixed_count(target_dir: Path) -> int:
    """Increment the batch fixed count and return the new value.

    Creates the batch marker if it doesn't exist.

    :param target_dir: Target repo directory.
    :returns: The new fixed_count value.
    """
    marker = _read_batch_marker(target_dir)
    if marker is None:
        marker = {
            "fixed_count": 0,
            "batch_started_at": datetime.now(timezone.utc).isoformat(),
        }
    fixed_count = int(marker.get("fixed_count", 0)) + 1
    marker["fixed_count"] = fixed_count
    _write_batch_marker(target_dir, marker)
    return fixed_count


def _has_open_coverage_issues(target_dir: Path) -> bool:
    """Check if there are any open issues with type 'coverage'.

    :param target_dir: Target repo directory.
    :returns: True if at least one open coverage issue exists.
    """
    issues_dir = target_dir / SWE_SUBDIR / "issues"
    if not issues_dir.is_dir():
        return False
    for path in sorted(issues_dir.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        fm, _ = parse_frontmatter(text)
        if not fm:
            continue
        if fm.get("status") != "open":
            continue
        if str(fm.get("type", "")).strip().lower() == "coverage":
            return True
    return False


def _should_block_on_open_issues(target_dir: Path,
                                 target_config: dict[str, Any]) -> bool:
    """Check whether open issues should block downstream stages.

    When the batch is not full, any open issue blocks (original behavior).
    When the batch is full, only open coverage issues block (verification
    must complete before PR); other open issues are left for the next cycle.

    :param target_dir: Target repo directory.
    :param target_config: Per-target config dict from repos.json.
    :returns: True if open issues should block the calling stage.
    """
    if _batch_is_full(target_dir, target_config):
        return _has_open_coverage_issues(target_dir)
    return _open_issue_count(target_dir) > 0


def _a1_is_pass(target_dir: Path) -> bool:
    """Check if the A1 test-infra report shows PASS.

    :param target_dir: Target repo directory.
    :returns: True if A1 report first line contains '— PASS'.
    """
    latest = target_dir / SWE_SUBDIR / "reports" / "test-infra" / "latest.md"
    target = latest.resolve() if latest.is_symlink() else latest
    if not target.exists():
        return False
    try:
        return "— PASS" in target.read_text(encoding="utf-8").splitlines()[0]
    except (OSError, IndexError):
        return False


def _a7_coverage_pct(target_dir: Path) -> float | None:
    """Read the total coverage % from the latest A7 report.

    :param target_dir: Target repo directory.
    :returns: Coverage percentage, or None.
    """
    report = _resolve_latest_report(target_dir, "coverage")
    if report is None:
        return None
    try:
        text = report.read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r"\*\*[Cc]overage:?\*?\*?:?\s*([\d.]+)%?", text)
    return float(m.group(1)) if m else None


def _find_issue_by_id(target_dir: Path, issue_id: str) -> Path | None:
    """Return the issue file path if it exists.

    :param target_dir: Target repo directory.
    :param issue_id: Issue ID to find.
    :returns: Path to the issue file, or None.
    """
    path = target_dir / SWE_SUBDIR / "issues" / f"{issue_filename(issue_id)}.md"
    return path if path.exists() else None


def _write_pipeline_issue(
    target_dir: Path, repo_name: str, issue_id: str,
    issue_type: str, title: str, body: str,
    labels: list[str] | None = None,
    extra: list[tuple[str, Any]] | None = None,
) -> Path:
    """Write a pipeline-generated issue via the issue store.

    :param target_dir: Target repo directory.
    :param repo_name: Repo name.
    :param issue_id: Issue ID.
    :param issue_type: Issue type (coverage, review, revision, etc.).
    :param title: Issue title.
    :param body: Issue markdown body.
    :param labels: Optional list of labels.
    :param extra: Optional extra frontmatter fields.
    :returns: Path to the written issue file.
    """
    issue_data: dict[str, Any] = {
        "id": issue_id,
        "status": "open",
        "source": "pipeline",
        "type": issue_type,
        "repo": repo_name,
        "labels": labels or ["pipeline"],
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    if extra:
        for key, value in extra:
            issue_data[key] = value
    create_issue(target_dir, issue_data=issue_data, body=f"# {title}\n\n{body}")
    return target_dir / SWE_SUBDIR / "issues" / f"{issue_filename(issue_id)}.md"


def _close_and_comment_github_issue(
    owner: str, gh_repo: str, gh_issue_number: int,
    pr_number: int, pr_url: str, token: str,
    merged: bool,
) -> bool:
    """Post a comment on the GitHub issue and close it (if merged).

    :param owner: Repo owner.
    :param gh_repo: Repo name.
    :param gh_issue_number: GitHub issue number.
    :param pr_number: PR number.
    :param pr_url: PR URL.
    :param token: GitHub auth token.
    :param merged: Whether the PR was merged.
    :returns: True if the comment/close were both applied, False otherwise.
    """
    if merged:
        comment = (
            f"Fixed by PR [#{pr_number}]({pr_url}). "
            f"The SWE pipeline has addressed this issue and the fix has been "
            f"merged into the default branch."
        )
    else:
        comment = (
            f"The PR [#{pr_number}]({pr_url}) was closed without merging. "
            f"This issue remains open."
        )
    posted = _gh_api_post(
        owner, gh_repo, f"issues/{gh_issue_number}/comments",
        {"body": comment}, token, expected_statuses=(200, 201),
    )
    if posted is None:
        return False
    # A _GH_POST_ACCEPTED sentinel means the comment POST returned an expected
    # 2xx status (the comment was posted server-side) but its body couldn't be
    # JSON-decoded. Treat that as a successful post so a retry does NOT
    # re-post a duplicate comment.
    if merged:
        closed = _gh_api_patch(
            owner, gh_repo, f"issues/{gh_issue_number}",
            {"state": "closed"}, token,
        )
        if closed is None:
            return False
    return True


def _count_done_issues(target_dir: Path) -> tuple[int, int, int]:
    """Count done issues by type from the issue store.

    :param target_dir: Target repo directory.
    :returns: Tuple of (bug_count, refactor_count, enhance_count).
    """
    bug_count = refactor_count = enhance_count = 0
    issues_dir = target_dir / SWE_SUBDIR / "issues"
    if issues_dir.is_dir():
        for path in sorted(issues_dir.glob("*.md")):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            fm, _ = parse_frontmatter(text)
            if not fm:
                continue
            if fm.get("status") != "done":
                continue
            itype = fm.get("type", "")
            if itype == "bug":
                bug_count += 1
            elif itype == "refactor":
                refactor_count += 1
            elif itype == "enhancement":
                enhance_count += 1
    return bug_count, refactor_count, enhance_count


def _build_pr_body(target_dir: Path, repo_name: str, default_branch: str) -> str:
    """Build the PR description summarising the pipeline's work.

    :param target_dir: Target repo directory.
    :param repo_name: Repo name.
    :param default_branch: Default branch name.
    :returns: PR body markdown string.
    """
    bug_count, refactor_count, enhance_count = _count_done_issues(target_dir)

    done_count = bug_count + refactor_count + enhance_count
    pct = _a7_coverage_pct(target_dir) or 100.0
    sha = integration_head_sha(target_dir, default_branch) or "unknown"

    return "\n".join([
        "## SWE Pipeline — Automated Code Improvements",
        "",
        ("This pull request was automatically generated by the "
         "[SWE Pipeline](https://github.com/ValyrianTech/spellbook)."),
        "",
        "### Summary",
        "",
        (f"- **{done_count} issues fixed**: {bug_count} bugs, {refactor_count} "
         f"refactors, {enhance_count} enhancements"),
        f"- **Coverage**: {pct:.0f}%",
        "- **Tests**: all passing",
        "",
        "### What changed",
        "",
        (f"See the commit history on the `{INTEGRATION_BRANCH}` branch for "
         "the full list of changes."),
        "",
        "### Review",
        "",
        ("The pipeline performed multiple code reviews and all issues found "
         f"were addressed. The codebase is at {pct:.0f}% test coverage with "
         "a green test suite."),
        "---",
        f"*Automatically generated at commit `{sha[:8]}`.*",
    ])


def _build_doc_sync_prompt(
    target_dir: Path, repo_name: str, default_branch: str, sha: str,
) -> str:
    """Build the prompt for the DocumentationSyncAgent.

    The agent only commits; pushing the integration branch is the pipeline's
    job (the ``C-push`` stage), so the agent never has to authenticate to
    GitHub itself.

    :param target_dir: Target repo directory.
    :param repo_name: Repo name.
    :param default_branch: Default branch name.
    :param sha: Integration HEAD SHA.
    :returns: Prompt string.
    """
    marker_path = target_dir / SWE_SUBDIR / DOC_SYNC_MARKER

    return (
        f"Sync documentation for the locally cloned repo at:\n"  # nosec B608 - builds an AI agent prompt, not a SQL query
        f"  {target_dir}\n\n"
        f"## Your task\n\n"
        f"You are a Documentation Synchronization AI. Your job is to update "
        f"standalone documentation files (README, CHANGELOG, files under "
        f"`docs/`) to reflect recent code changes. Do NOT edit source-code "
        f"docstrings — those are handled separately by the pipeline.\n\n"
        f"## Step 1 — understand the changes\n\n"
        f"Use the Progress tool to plan your steps. Then read the repo "
        f"briefing and examine recent changes:\n"
        f"  read {target_dir}/.SWE/repo_briefing.md\n"
        f"  cd {shlex.quote(str(target_dir))} && git log {default_branch}..{INTEGRATION_BRANCH} --oneline\n"
        f"  cd {shlex.quote(str(target_dir))} && git diff --stat {default_branch}...{INTEGRATION_BRANCH}\n\n"
        f"Use ReadFile to examine existing documentation files in the repo.\n\n"
        f"## Step 2 — update documentation\n\n"
        f"Use OpenCode to update documentation files. Pass repo_name="
        f"'{repo_name}'. Focus on:\n"
        f"- **README.md**: update feature descriptions, usage examples, "
        f"or setup instructions if the changes affect them\n"
        f"- **CHANGELOG.md**: add entries for notable changes (bug fixes, "
        f"new features, breaking changes)\n"
        f"- **docs/** files: update API docs, architecture docs, or any "
        f"other documentation that should reflect the latest code\n\n"
        f"Be concise and accurate. Only document changes that are actually "
        f"in the commit history. Do NOT invent or assume features that "
        f"are not in the diff.\n\n"
        f"## Step 3 — verify and commit\n\n"
        f"Run the test suite to make sure your doc-only changes "
        f"don't break anything:\n"
        f"  cd {shlex.quote(str(target_dir))} && .venv/bin/pytest -q\n\n"
        f"Commit your changes on the `{INTEGRATION_BRANCH}` branch:\n"
        f"  cd {shlex.quote(str(target_dir))} && git add -A && "
        f"git -c user.name='{PHASE_A_GIT_AUTHOR_NAME}' "
        f"-c user.email='{PHASE_A_GIT_AUTHOR_EMAIL}' "
        f"commit -m \"docs: sync documentation with latest changes\"\n\n"
        f"If `cd {shlex.quote(str(target_dir))} && git status --porcelain` shows no changes, "
        f"skip the commit (nothing to update is fine) and proceed.\n\n"
        f"Write the completion marker as your LAST step using the WriteFile "
        f"tool. Write this exact JSON content to:\n"
        f"  {marker_path}\n"
        f"{{\n"
        f'  "sha": "{sha}",\n'
        f'  "completed_at": "<current ISO timestamp>",\n'
        f'  "changes_made": true\n'
        f"}}\n"
        f"Replace `<current ISO timestamp>` with the actual current time "
        f"in ISO format (e.g. 2026-06-23T12:00:00Z). If you made no "
        f"documentation changes, set `\"changes_made\": false`.\n\n"
        f"## Important notes\n\n"
        f"- Always use the Progress tool to track your steps.\n"
        f"- Do NOT modify source code — only documentation files.\n"
        f"- Do NOT change the branch — stay on `{INTEGRATION_BRANCH}`.\n"
        f"- Write the completion marker EVEN IF no changes were needed — "
        f"the pipeline needs it to proceed.\n"
    )


def _build_pr_review_prompt(
    target_dir: Path, repo_name: str, default_branch: str, sha: str,
    pr_number: int, owner: str, gh_repo_name: str,
    review_cycle: int = 0, max_cycles: int = 0,
    python: str | None = None,
) -> str:
    """Build the prompt for the PRReviewAgent.

    :param target_dir: Target repo directory.
    :param repo_name: Repo name.
    :param default_branch: Default branch name.
    :param sha: Integration HEAD sha.
    :param pr_number: PR number.
    :param owner: Repo owner.
    :param gh_repo_name: Repo name on GitHub.
    :param review_cycle: Current review cycle number.
    :param max_cycles: Maximum review cycles.
    :param python: The repo's configured base interpreter (the registry
        ``python`` key), used to create its ``.venv``. Only used to
        describe the environment in the prompt.
    :returns: Prompt string.
    """
    marker_path = target_dir / SWE_SUBDIR / "pr_reviewed.json"
    reviewer_cmd_base = (
        f"{sys.executable} -m cronpypeline.plugins.pr_review {repo_name} "
        f"--pr-number {pr_number} --body-file /tmp/pr_review.md"
    )

    python_note = (
        f"## Python environment\n\n"
        f"Use the repo's virtualenv for any Python command — the system "
        f"`python` may be a different version and will fail to import the "
        f"project (e.g. `ImportError: cannot import name 'UTC' from "
        f"'datetime'` on Python 3.10):\n"
        f"  cd {shlex.quote(str(target_dir))} && .venv/bin/python -m pytest -q\n"
    )
    if python:
        python_note += f"\nThis repo's `.venv` was created with `{python}`.\n"
    python_note += "\n"

    cycle_guidance = ""
    if max_cycles > 0:
        remaining = max_cycles - review_cycle
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(review_cycle % 10, "th")
        if 11 <= review_cycle % 100 <= 13:
            suffix = "th"
        cycle_guidance += (
            f"\n\n## Review Cycle Context\n\n"
            f"This is the **{review_cycle}{suffix}** "
        )
        if remaining <= 0:
            cycle_guidance += "and **final** "
        cycle_guidance += (
            f"round of automated review for this PR (max {max_cycles} cycles). "
            f"The pipeline will stop fixing issues after this round and a "
            f"human will take over.\n\n"
        )
        if review_cycle >= 2:
            cycle_guidance += (
                "This code has already been reviewed and fixed multiple times. "
                "File only **critical issues** that affect correctness, "
                "security, or reliability — NOT style nits, refactors, or "
                "minor improvements. If the PR is acceptable, prefer COMMENT "
                "over REQUEST_CHANGES.\n\n"
            )
        if review_cycle >= 3:
            cycle_guidance += (
                "This is a late-stage review. Request changes ONLY for "
                "**showstopper bugs or regressions** that would break the "
                "application. If you are unsure, lean toward COMMENT.\n"
            )

    return (
        f"You are reviewing GitHub PR #{pr_number} for the repo at:\n"
        f"  {target_dir}\n\n"
        f"PR URL:    https://github.com/{owner}/{gh_repo_name}/pull/{pr_number}\n"
        f"Branch:    {INTEGRATION_BRANCH}\n"
        f"Target:    {default_branch}\n"
        f"Commit:    {sha[:12]}\n\n"
        f"## Your task\n\n"
        f"Review this PR and post a review. Since this PR was opened by the "
        f"pipeline's own GitHub token, GitHub does not allow REQUEST_CHANGES "
        f"on your own pull request — always post as **COMMENT**. The pipeline "
        f"detects change requests from the review body text, so what matters "
        f"is the Recommendation section content, not the review event type. "
        f"Be thorough but fair. Do NOT use APPROVE (that is for humans)."
        f"{cycle_guidance}\n"
        f"{python_note}"
        f"## Step 1 — gather context\n\n"
        f"Use RunCommand to understand the changes. Start small:\n"
        f"  cd {shlex.quote(str(target_dir))} && git log {default_branch}..{INTEGRATION_BRANCH} --oneline\n"
        f"  cd {shlex.quote(str(target_dir))} && git diff --stat {default_branch}...{INTEGRATION_BRANCH}\n\n"
        f"## Step 2 — review the changes\n\n"
        f"Use the Progress tool to plan your review steps. For each major "
        f"changed file, read the file from the repo directory and assess:\n\n"
        f"- **Correctness**: Do the changes fix real bugs without introducing new ones?\n"
        f"- **Cohesion**: Do the changes make sense together as a unit?\n"
        f"- **Regressions**: Could any existing behaviour be broken?\n"
        f"- **Test coverage**: Are the right things tested? Any gaps?\n"
        f"- **Code quality**: Clear names, no dead code, consistent style?\n"
        f"- **PR hygiene**: Are commit messages clear? Does the diff match "
        f"the description?\n\n"
        f"## Step 3 — post the review\n\n"
        f"Write your review as markdown to `/tmp/pr_review.md`, using this "
        f"structure:\n\n"
        f"### Summary\n"
        f"1-2 paragraph high-level assessment of the overall change.\n\n"
        f"### Changes Overview\n"
        f"What was changed, grouped by area (e.g. module names, test files)."
        f"\n\n"
        f"### Issues & Concerns\n"
        f"Specific problems found. If you found issues that should block "
        f"merging, list each one clearly so the pipeline can fix them "
        f"individually. Start each item with a plain numbered line (1. / 2. "
        f"/ 3.) — do NOT wrap it in bold (**) or markdown headings (###). "
        f"Leave a blank line after the title, then write a detailed "
        f"description paragraph.\n\n"
        f"If the changes look clean, write \"No issues identified.\"\n\n"
        f"### Recommendation\n"
        f"Clear recommendation: either \"Ready to merge\" or \"Changes needed "
        f"before merging\" (with the specific problems listed above). The "
        f"pipeline uses this text to decide whether to file revision issues, "
        f"so be explicit.\n\n"
        f"Then post it with RunCommand:\n\n"
        f"  Always post as COMMENT (the pipeline detects change requests from "
        f"the Recommendation text above). Run it from the repo directory — "
        f"not the agent workspace, which may contain a stale `cronpypeline/` "
        f"directory that shadows the installed package:\n"
        f"    cd {shlex.quote(str(target_dir))} && {reviewer_cmd_base} --event COMMENT\n\n"
        f"CRITICAL: The RunCommand output MUST show \"Posted ... review\" before "
        f"you proceed. If the post fails, read the error and fix the problem. "
        f"Do NOT write the completion marker until the post succeeds.\n\n"
        f"## Step 4 — close the loop (do this LAST)\n\n"
        f"After a SUCCESSFUL post (verified by RunCommand output), write a "
        f"completion marker with WriteFile to:\n"
        f"  {marker_path}\n"
        f"Content (replace placeholder values):\n"
        f'  {{"pr_number": {pr_number}, "reviewed_at": "<ISO timestamp>", '
        f'"verdict": "<approve or changes_requested>", '
        f'"change_requests": [<list of change request strings>]}}\n\n'
        f"The \"verdict\" field MUST be exactly \"approve\" (if the PR is ready "
        f"to merge) or \"changes_requested\" (if fixes are needed before "
        f"merging). The \"change_requests\" field is a JSON array of "
        f"individual change request strings — one per issue listed in the "
        f"Issues & Concerns section. Use an empty array [] when the verdict "
        f"is \"approve\".\n\n"
        f"Do NOT modify any source code and do NOT commit anything.\n"
    )


# ─── C-pr-status: Poll GitHub PR ────────────────────────────────────────────


def detect_c_pr_status(context: dict[str, Any]) -> bool:
    """Trigger: fire when a PR has been published and needs status polling.

    Includes a cooldown (``PR_POLL_COOLDOWN_SECONDS``) so that between polls
    the trigger returns False.  This prevents the markerless stage from
    monopolising the pipeline in default mode — other targets get a chance
    to run while waiting for the next poll interval.

    :param context: Trigger context dict.
    :returns: True if PR status should be polled.
    """
    target_dir = Path(context.get("target_dir", "."))
    target_config = context.get("target_config", {})

    pr_marker = target_dir / SWE_SUBDIR / "pr_published.json"
    if not pr_marker.exists():
        return False
    try:
        pr_data = json.loads(pr_marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not pr_data.get("pr_number"):
        return False
    pr_state = pr_data.get("pr_state", "open")
    if pr_state in ("merged", "rejected"):
        session = _read_github_session(target_dir)
        if not (session is not None and session.get("active") and session.get("gh_close_pending")):
            return False

    # Cooldown: don't poll more often than the effective interval.  The
    # effective interval grows with consecutive failures so an unreachable
    # API is backed off instead of hammered on every tick.
    last_polled = pr_data.get("last_polled_at", "")
    if last_polled:
        last = _parse_utc_datetime(last_polled)
        if last is not None:
            ago = (datetime.now(timezone.utc) - last).total_seconds()
            if ago < _effective_poll_cooldown(pr_data):
                return False

    token = _load_github_token(target_config)
    if not token:
        return False

    slug = (target_config.get("slug") or "").strip()
    return "/" in slug


def _retry_pending_github_close(
    target_dir: Path, target_config: dict[str, Any], token: str,
    owner: str, gh_repo_name: str,
) -> ActionResult | None:
    """Retry a previously-failed GitHub issue close for a terminal PR.

    Reads the GitHub session; when ``gh_close_pending`` is set and the PR
    marker records a terminal state (``merged``/``rejected``), re-attempts
    the comment + close. Returns an ActionResult when it handled the retry
    (whether the close succeeded or not), or None when there is nothing to
    retry so the caller can continue with normal status handling.

    :param target_dir: Target repo directory.
    :param target_config: Per-target config dict (unused; kept for symmetry).
    :param token: GitHub auth token.
    :param owner: Repo owner.
    :param gh_repo_name: Repo name on GitHub.
    :returns: ActionResult if a retry was attempted, else None.
    """
    session = _read_github_session(target_dir)
    if session is None or not session.get("active"):
        return None
    if not session.get("gh_close_pending"):
        return None

    pr_marker = target_dir / SWE_SUBDIR / "pr_published.json"
    if not pr_marker.exists():
        return None
    try:
        pr_data = json.loads(pr_marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    pr_state = pr_data.get("pr_state", "open")
    if pr_state not in ("merged", "rejected"):
        return None

    gh_issue_number = pr_data.get("github_number") or session.get("github_number")
    if not gh_issue_number:
        session["active"] = False
        session["completed"] = True
        session["completed_at"] = datetime.now(timezone.utc).isoformat()
        session.pop("gh_close_pending", None)
        write_json_atomic(target_dir / GITHUB_SESSION_FILE, session)
        return ActionResult(success=True, data={"pr_state": pr_state, "retried_close": True})

    pr_number = pr_data.get("pr_number")
    pr_url = pr_data.get("pr_url", "")
    closed = _close_and_comment_github_issue(
        owner, gh_repo_name, gh_issue_number, pr_number, pr_url, token,
        merged=pr_state == "merged",
    )
    if closed:
        session["active"] = False
        session["completed"] = True
        session["completed_at"] = datetime.now(timezone.utc).isoformat()
        session.pop("gh_close_pending", None)
    write_json_atomic(target_dir / GITHUB_SESSION_FILE, session)
    return ActionResult(
        success=True,
        data={"pr_state": pr_state, "retried_close": True, "close_succeeded": closed},
    )


def _effective_poll_cooldown(pr_data: dict[str, Any]) -> float:
    """Return the cooldown (seconds) before the next PR poll is allowed.

    The base cooldown is ``PR_POLL_COOLDOWN_SECONDS``.  When previous poll
    attempts have failed (``pr_poll_failures`` counter in the PR marker) the
    cooldown grows exponentially -- ``base * 2**failures`` -- capped at
    ``PR_POLL_MAX_COOLDOWN_SECONDS`` so a sustained GitHub outage does not
    translate into a per-tick retry storm.  The failure counter is saturated
    (capped) before the exponentiation so a huge on-disk value cannot cause a
    large big-integer allocation.  A malformed counter is treated as zero so a
    corrupt marker can never wedge the trigger permanently.

    :param pr_data: Parsed ``pr_published.json`` contents.
    :returns: Effective cooldown in seconds.
    """
    failures = pr_data.get("pr_poll_failures", 0)
    if not isinstance(failures, int) or failures < 0:
        failures = 0
    failures = min(failures, 16)
    cooldown = PR_POLL_COOLDOWN_SECONDS * (2 ** failures)
    return min(cooldown, PR_POLL_MAX_COOLDOWN_SECONDS)


def _finalize_pr_issue(
    target_dir: Path, pr_data: dict[str, Any], pr_info: dict[str, Any],
    owner: str, gh_repo_name: str, pr_number: Any, token: str, merged: bool,
) -> None:
    """Close the GitHub issue a PR was published for and retire its session.

    The issue number is taken from the PR marker (recorded at publish time)
    rather than from the live session, so a session started for a *different*
    issue after the PR was opened can neither be credited with the PR nor
    closed by it.  The session is only retired when it belongs to the PR's
    issue; otherwise it is left running for its own issue.

    :param target_dir: Target repo directory.
    :param pr_data: Parsed ``pr_published.json`` contents.
    :param pr_info: GitHub PR payload (used for ``html_url``).
    :param owner: Repo owner.
    :param gh_repo_name: Repo name on GitHub.
    :param pr_number: PR number.
    :param token: GitHub auth token.
    :param merged: Whether the PR was merged.
    """
    session = _read_github_session(target_dir)
    gh_issue_number = pr_data.get("github_number")
    if not gh_issue_number and session is not None:
        gh_issue_number = session.get("github_number")

    if gh_issue_number:
        closed = _close_and_comment_github_issue(
            owner, gh_repo_name, gh_issue_number, pr_number,
            pr_info.get("html_url", ""), token, merged=merged,
        )
    else:
        closed = True

    if session is None or not session.get("active"):
        return
    if gh_issue_number is not None and str(session.get("github_number")) != str(gh_issue_number):
        # The session belongs to a different issue — leave it running for it.
        return
    if closed:
        session["active"] = False
        session["completed"] = True
        session["completed_at"] = datetime.now(timezone.utc).isoformat()
    else:
        session["gh_close_pending"] = True
    write_json_atomic(target_dir / GITHUB_SESSION_FILE, session)


def run_c_pr_status(action: ActionSpec, context: TickContext) -> ActionResult:
    """Poll GitHub PR for merge/reject/changes-requested.

    :param action: Action spec.
    :param context: Tick context.
    :returns: ActionResult indicating success.
    """
    if context.dry_run:
        return ActionResult(success=True, dry_run=True)

    target_dir = context.target_dir
    target_config = context.target_config
    pr_marker = target_dir / SWE_SUBDIR / "pr_published.json"
    if not pr_marker.exists():
        return ActionResult(success=False, stderr="PR marker file not found")
    try:
        pr_data = json.loads(pr_marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ActionResult(success=False, stderr="Failed to read PR marker")
    pr_number = pr_data.get("pr_number")
    if not pr_number:
        return ActionResult(success=False, stderr="PR marker missing pr_number")

    token = _load_github_token(target_config)
    if token is None:
        return ActionResult(success=False, stderr="No GitHub token configured")
    slug = (target_config.get("slug") or "").strip()
    if "/" not in slug:
        return ActionResult(success=False, stderr=f"Invalid slug: {slug}")
    owner, gh_repo_name = slug.split("/", 1)

    # Fetch PR info
    url = f"https://api.github.com/repos/{owner}/{gh_repo_name}/pulls/{pr_number}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    def _flush() -> None:
        """Persist the current in-memory PR marker data to disk."""
        write_json_atomic(pr_marker, pr_data)

    def _record_poll_failure() -> None:
        """Bump the poll failure counter (in memory only).

        Growing ``pr_poll_failures`` on a *failed* attempt ensures a GitHub
        outage is rate-limited rather than retried on every pipeline tick.
        The mutation is persisted by a subsequent ``_flush`` call.
        """
        failures = pr_data.get("pr_poll_failures", 0)
        if not isinstance(failures, int) or failures < 0:
            failures = 0
        pr_data["pr_poll_failures"] = failures + 1

    # Advance the poll time on the *attempt* so that a failing API is also
    # rate-limited by the cooldown instead of being retried on every tick.
    # The value is mutated in memory and persisted by the flush below.
    pr_data["last_polled_at"] = datetime.now(timezone.utc).isoformat()

    # Record SHA drift on the marker here — this action legitimately owns
    # pr_published.json. The trigger (`_publish_preconditions_met`) must stay
    # read-only, so the write happens on the action side instead.
    default_branch = target_config.get("default_branch") or "main"
    current_sha = integration_head_sha(target_dir, default_branch)
    if current_sha and pr_data.get("sha") != current_sha:
        pr_data["sha"] = current_sha

    # Deferred GitHub issue close: if a previous close failed (``gh_close_pending``
    # flag on the session) and the PR is terminal, retry the close before polling
    # the API again.  The poll timestamp is advanced above and the failure counter
    # is bumped on a failed close so a sustained GitHub outage backs off the retry
    # instead of hammering the API on every tick.
    retry_result = _retry_pending_github_close(
        target_dir, target_config, token, owner, gh_repo_name,
    )
    if retry_result is not None:
        if not (retry_result.data or {}).get("close_succeeded", True):
            _record_poll_failure()
        write_json_atomic(pr_marker, pr_data)
        return retry_result

    try:
        req = Request(url, headers=headers, method="GET")
        with _GH_OPENER.open(req, timeout=30) as resp:  # nosec B310 - HTTPS GitHub API
            pr_info = json.loads(resp.read().decode("utf-8"))
    except (HTTPError, URLError, OSError):
        _record_poll_failure()
        _flush()
        return ActionResult(success=False, stderr="Failed to fetch PR info")

    gh_state = pr_info.get("state", "open")
    merged = pr_info.get("merged", False)

    # Successful fetch — clear any accumulated backoff so the next poll uses
    # the base cooldown again.
    pr_data["pr_poll_failures"] = 0

    def _update_marker(new_state: str, **kwargs: Any) -> None:
        """Update the in-memory PR marker data with a new state.

        The mutation is persisted by a subsequent ``_flush`` call.

        :param new_state: The new PR state to record (e.g. 'merged', 'rejected', 'open').
        :param kwargs: Additional fields to merge into the PR marker data.
        """
        pr_data["pr_state"] = new_state
        pr_data.update(kwargs)

    # Terminal: merged
    if gh_state == "closed" and merged:
        _update_marker("merged", merged_at=pr_info.get("merged_at", ""))
        _flush()
        _finalize_pr_issue(
            target_dir, pr_data, pr_info, owner, gh_repo_name, pr_number,
            token, merged=True,
        )
        return ActionResult(success=True, data={"pr_state": "merged"})

    # Terminal: rejected
    if gh_state == "closed" and not merged:
        _update_marker("rejected", closed_at=pr_info.get("closed_at", ""))
        _flush()
        _finalize_pr_issue(
            target_dir, pr_data, pr_info, owner, gh_repo_name, pr_number,
            token, merged=False,
        )
        return ActionResult(success=True, data={"pr_state": "rejected"})

    # Still open — check for changes-requested / approved reviews
    try:
        reviews = _gh_api_get_all_pages_raise(
            owner, gh_repo_name, f"pulls/{pr_number}/reviews", token,
        )
    except (HTTPError, URLError, OSError) as e:
        # Refreshed attempt time + failure counter so the reviews outage is
        # backed off just like the PR-info fetch above.
        _record_poll_failure()
        _flush()
        return ActionResult(
            success=False,
            stderr=f"Failed to fetch PR reviews: {e}",
        )

    # The `>=` comparator makes the later review in API list order win when
    # submitted_at values are equal (or missing/None, normalized to "" via
    # `rev.get("submitted_at") or ""`). This relies on the GitHub reviews
    # endpoint returning ascending id order (newest last), so among reviews
    # with equal/absent submitted_at the last one encountered is chosen.
    # This is why the comparator is NOT silently changed to `>`.
    latest_terminal = None
    latest_comment = None
    for rev in reviews:
        state = rev.get("state", "")
        if state in ("APPROVED", "CHANGES_REQUESTED"):
            if latest_terminal is None or (rev.get("submitted_at") or "") >= (latest_terminal.get("submitted_at") or ""):
                latest_terminal = rev
        elif state == "COMMENTED":
            latest_comment = rev

    # Defensive fallback: treat COMMENTED review as CHANGES_REQUESTED/APPROVED
    # when appropriate.  Prefer the structured verdict from pr_reviewed.json
    # (written by the PRReviewAgent) over regex parsing of the review body.
    # Only synthesize a terminal review when no real terminal review exists.
    if latest_terminal is None and latest_comment is not None:
        reviewed_marker = target_dir / SWE_SUBDIR / "pr_reviewed.json"
        marker_verdict = None
        marker_change_requests: list[str] | None = None
        if reviewed_marker.exists():
            try:
                reviewed_data = json.loads(
                    reviewed_marker.read_text(encoding="utf-8"))
                marker_verdict = reviewed_data.get("verdict")
                marker_change_requests = reviewed_data.get("change_requests")
            except (OSError, json.JSONDecodeError):
                pass

        if marker_verdict == "changes_requested":
            latest_terminal = dict(latest_comment)
            latest_terminal["state"] = "CHANGES_REQUESTED"
            if marker_change_requests is not None:
                latest_terminal["_structured_change_requests"] = (
                    marker_change_requests)
        elif marker_verdict == "approve":
            latest_terminal = dict(latest_comment)
            latest_terminal["state"] = "APPROVED"
        elif marker_verdict is None:
            # No structured verdict — fall back to regex for backward compat
            body = latest_comment.get("body", "")
            if re.search(
                r"(?:changes?\s*(?:needed|required)\s*before\s*merg|"
                r"request\s*changes?\b)",
                body, re.IGNORECASE,
            ):
                latest_terminal = dict(latest_comment)
                latest_terminal["state"] = "CHANGES_REQUESTED"

    pr_state = pr_data.get("pr_state", "open")
    pr_cycles = pr_data.get("pr_review_cycles", 0)
    max_cycles = target_config.get("max_pr_review_cycles", MAX_PR_REVIEW_CYCLES)

    # --- Changes requested ---
    if latest_terminal is not None and latest_terminal.get("state") == "CHANGES_REQUESTED":
        review_id = latest_terminal.get("id")
        already_handled = pr_data.get("last_review_id")

        # New review we haven't seen yet → file revision issues
        if already_handled != review_id:
            # Cycle limit — stop filing issues, idle for human review
            if max_cycles > 0 and pr_cycles >= max_cycles:
                _update_marker("changes_requested",
                               last_review_id=review_id,
                               filed_issues=[],
                               pr_review_cycles=pr_cycles)
                _flush()
                return ActionResult(success=True, data={"pr_state": "changes_requested"})

            pr_cycles += 1
            structured_requests = latest_terminal.get("_structured_change_requests")
            if structured_requests:
                requests_list = list(structured_requests)
            else:
                body = latest_terminal.get("body", "")
                from cronpypeline.plugins.swe_prompts import _parse_change_requests
                requests_list = _parse_change_requests(body)
                if not requests_list:
                    requests_list = [body.strip()] if body.strip() else []

            filed_issues: list[str] = []
            if requests_list:
                prefix = f"pr-revision-{pr_number}-"
                issues_dir = target_dir / SWE_SUBDIR / "issues"
                existing_max = 0
                if issues_dir.is_dir():
                    for path in issues_dir.glob(f"{prefix}*.md"):
                        try:
                            num = int(path.stem[len(prefix):])
                            existing_max = max(existing_max, num)
                        except ValueError:
                            pass
                for i, req_text in enumerate(requests_list, start=existing_max + 1):
                    issue_id = f"{prefix}{i}"
                    if not _find_issue_by_id(target_dir, issue_id):
                        title = req_text if len(req_text) <= 120 else req_text[:117] + "..."
                        issue_body = (
                            f"# PR #{pr_number} — Change Request {i}\n\n"
                            f"A reviewer requested changes on PR #{pr_number}. "
                            f"Address this request and push an update.\n\n"
                            f"## Request\n\n{req_text}\n"
                        )
                        _write_pipeline_issue(
                            target_dir, context.target, issue_id, "revision",
                            title, issue_body, ["revision", "pr-review"],
                        )
                    filed_issues.append(issue_id)

            _update_marker("changes_requested",
                           last_review_id=review_id,
                           filed_issues=filed_issues,
                           pr_review_cycles=pr_cycles)
            _flush()
            return ActionResult(success=True, data={"pr_state": "changes_requested"})

        # Already handled — check if all filed issues are done → push
        if pr_state == "changes_requested":
            all_done = True
            for issue_id in pr_data.get("filed_issues", []):
                try:
                    issue_path = target_dir / SWE_SUBDIR / "issues" / f"{issue_filename(issue_id)}.md"
                except ValueError:
                    all_done = False
                    break
                if issue_path.exists():
                    fm, _ = parse_frontmatter(issue_path.read_text(encoding="utf-8"))
                    if fm.get("status") not in ("done", "discarded"):
                        all_done = False
                        break
                else:
                    all_done = False
                    break

            if all_done and pr_data.get("filed_issues"):
                default_branch = target_config.get("default_branch") or "main"
                sha = integration_head_sha(target_dir, default_branch)
                if sha:
                    push_result = _git_push_with_token(target_dir, token)
                    if push_result.returncode == 0:
                        _update_marker("open", last_review_id=review_id, filed_issues=[])
                        _flush()
                        # Delete review markers so C-pr-review re-triggers
                        for marker_name in ("pr_reviewed.json", "pr_review_queued.json"):
                            marker_path = target_dir / SWE_SUBDIR / marker_name
                            try:
                                marker_path.unlink(missing_ok=True)
                            except OSError:
                                pass
                        return ActionResult(success=True, data={"pr_state": "open"})
                    else:
                        _flush()
                        return ActionResult(success=False, stderr=f"Push failed: {push_result.stderr}")

        # Already handled, still working on fixes
        _flush()
        return ActionResult(success=True, data={"pr_state": "open"})

    # --- Approved ---
    if latest_terminal is not None and latest_terminal.get("state") == "APPROVED":
        review_id = latest_terminal.get("id")
        if pr_data.get("last_review_id") != review_id:
            _update_marker("approved", last_review_id=review_id)
            _flush()
            return ActionResult(success=True, data={"pr_state": "approved"})

    # Nothing actionable — but if the marker still says "changes_requested"
    # and there's no CHANGES_REQUESTED review anymore, clear it so stale
    # revision issues don't keep being processed.
    if pr_state == "changes_requested" and (latest_terminal is None or latest_terminal.get("state") != "CHANGES_REQUESTED"):
        _update_marker("open", filed_issues=[])
        _flush()
        return ActionResult(success=True, data={"pr_state": "open"})

    _flush()
    return ActionResult(success=True, data={"pr_state": "open"})


# ─── C-finalize: Post-merge cleanup ─────────────────────────────────────────


def detect_c_finalize(context: dict[str, Any]) -> bool:
    """Trigger: fire once after the PR has been merged.

    Checks that:
    - ``pr_published.json`` exists with ``pr_state`` set to ``"merged"``
    - The finalize marker (``c_finalize.marker``) does not yet exist

    The issue comment with the PR link is already posted synchronously
    inside ``run_c_pr_status`` when the merge is detected, so by the time
    ``pr_state`` becomes ``"merged"`` the comment is guaranteed to be posted.

    :param context: Trigger context dict with ``target_dir``.
    :returns: True if the finalize stage should run.
    """
    target_dir = Path(context.get("target_dir", "."))
    pr_marker = target_dir / SWE_SUBDIR / "pr_published.json"
    if not pr_marker.exists():
        return False
    try:
        pr_data = json.loads(pr_marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if pr_data.get("pr_state") != "merged":
        return False
    finalize_marker = target_dir / SWE_SUBDIR / "markers" / "c_finalize.marker"
    return not finalize_marker.exists()


def run_c_finalize(action: ActionSpec, context: TickContext) -> ActionResult:
    """Finalize the pipeline for a target after PR merge.

    Writes a completion marker so that:
    - This stage never fires again
    - ``detect_b1_issue_gathering`` short-circuits and stops polling

    :param action: Action spec.
    :param context: Tick context.
    :returns: ActionResult indicating success.
    """
    if context.dry_run:
        return ActionResult(success=True, dry_run=True)

    target_dir = context.target_dir
    markers_dir = target_dir / SWE_SUBDIR / "markers"
    markers_dir.mkdir(parents=True, exist_ok=True)
    finalize_marker = markers_dir / "c_finalize.marker"
    write_json_atomic(
        finalize_marker,
        {"finalized_at": datetime.now(timezone.utc).isoformat()},
    )
    return ActionResult(success=True)


# ─── C-coverage: Create coverage issue ──────────────────────────────────────


def detect_c_coverage_issue(context: dict[str, Any]) -> bool:
    """Trigger: fire when coverage < target and queue is empty.

    When the issues-per-PR batch is full, only open coverage issues block
    this stage (other open issues are left for the next cycle).

    :param context: Trigger context dict.
    :returns: True if a coverage issue should be created.
    """
    target_dir = Path(context.get("target_dir", "."))
    target_config = context.get("target_config", {})

    if _should_block_on_open_issues(target_dir, target_config):
        return False
    if not _a1_is_pass(target_dir):
        return False
    pct = _a7_coverage_pct(target_dir)
    if pct is None or pct >= _coverage_target(target_config):
        return False

    # Defer if PR published but not reviewed
    pr_marker = target_dir / SWE_SUBDIR / "pr_published.json"
    if pr_marker.exists():
        reviewed_marker = target_dir / SWE_SUBDIR / "pr_reviewed.json"
        if not reviewed_marker.exists():
            return False

    default_branch = target_config.get("default_branch", "main")
    sha = integration_head_sha(target_dir, default_branch)
    if not sha:
        return False

    issue_id = f"coverage-{sha[:8]}"
    existing = _find_issue_by_id(target_dir, issue_id)
    if existing is not None:
        try:
            text = existing.read_text(encoding="utf-8")
            fm, _ = parse_frontmatter(text)
            if fm.get("status") not in (None, "discarded"):
                return False
        except OSError:
            pass

    return True


def run_c_coverage_issue(action: ActionSpec, context: TickContext) -> ActionResult:
    """Create a coverage issue file.

    :param action: Action spec.
    :param context: Tick context.
    :returns: ActionResult.
    """
    if context.dry_run:
        return ActionResult(success=True, dry_run=True)

    target_dir = context.target_dir
    target_config = context.target_config
    repo_name = context.target
    default_branch = target_config.get("default_branch", "main")
    sha = integration_head_sha(target_dir, default_branch)
    if sha is None:
        return ActionResult(success=False, stderr="Failed to determine integration head SHA")
    issue_id = f"coverage-{sha[:8]}"
    pct = _a7_coverage_pct(target_dir) or 0.0
    coverage_target = _coverage_target(target_config)

    # Parse per-file coverage gaps from the A7 report
    report = _resolve_latest_report(target_dir, "coverage")
    gap_lines = "- See the coverage report for per-file detail."
    if report is not None:
        try:
            report_text = report.read_text(encoding="utf-8")
            # Extract the stdout section from the markdown report
            stdout_match = re.search(r"## stdout\n```\n(.*?)```", report_text, re.DOTALL)
            stdout_text = stdout_match.group(1) if stdout_match else report_text
            files: list[dict[str, Any]] = []
            for fm in re.finditer(
                r"^(\S+\.py)\s+(\d+)\s+(\d+)\s+(\d+)%(?:\s+(.+))?$",
                stdout_text, re.MULTILINE,
            ):
                if fm.group(1) == "TOTAL":
                    continue
                files.append({
                    "file": fm.group(1),
                    "stmts": int(fm.group(2)),
                    "miss": int(fm.group(3)),
                    "cover": int(fm.group(4)),
                    "missing": fm.group(5).strip() if fm.group(5) else "",
                })
            below = [f for f in files if f["cover"] < coverage_target]
            if below:
                gap_lines = "\n".join(
                    f"- `{f['file']}` — {f['cover']}% ({f['miss']} missed): {f['missing']}"
                    for f in sorted(below, key=lambda x: x["cover"])
                )
        except OSError:
            pass

    title = f"Increase test coverage to {coverage_target:.0f}% (currently {pct:.0f}%)"
    body = (
        f"Overall coverage for `{repo_name}` is **{pct:.0f}%**, below the "
        f"pipeline target of {coverage_target:.0f}%. Add tests so every "
        f"reachable line/branch is covered. Genuinely unreachable lines may "
        f"be marked with `# pragma: no cover` with a short justification.\n\n"
        f"## Coverage gaps\n\n{gap_lines}\n\n"
        f"## Source\n\n"
        f"Generated by SWE pipeline (Phase C coverage check). "
        f"See `.SWE/reports/coverage/latest.md`.\n"
    )
    _write_pipeline_issue(
        target_dir, repo_name, issue_id, "coverage", title, body,
        ["coverage", "tests"],
    )
    return ActionResult(success=True, data={"issue_id": issue_id})


# ─── A9: Dependency audit with issue creation ────────────────────────────────


SWE_TOOLING_PACKAGES = frozenset({
    "pip", "ruff", "interrogate", "mypy", "bandit", "vulture",
    "pip-audit", "pytest-cov", "radon",
    "py", "mypy-extensions", "pbr", "stevedore", "mando",
    "pip-api", "pip-requirements-parser", "cyclonedx-python-lib",
    "boolean-py", "license-expression", "packageurl-python",
    "coverage",
})


def _normalize_pkg_name(name: str) -> str:
    """Normalize a distribution name for comparison (PEP 503-ish)."""
    return re.sub(r"[-_.]+", "-", name.strip().lower())


def _slugify(text: str) -> str:
    """Lowercase, collapse non-alphanumerics to single hyphens, strip ends."""
    return re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")


def _parse_pip_audit_vulnerabilities(output: str) -> list[dict[str, Any]]:
    """Extract individual vulnerability rows from pip-audit's text table.

    :param output: Raw stdout from pip-audit.
    :returns: List of dicts with keys: name, version, id, fix_versions.
    """
    vulns: list[dict[str, Any]] = []
    lines = output.splitlines()

    header_idx = None
    for i, line in enumerate(lines):
        if re.search(r"\bName\b", line) and re.search(r"\bVersion\b", line) \
                and re.search(r"\bID\b", line):
            header_idx = i
            break
    if header_idx is None:
        return vulns

    start = header_idx + 2 if (header_idx + 1) < len(lines) else len(lines)
    for line in lines[start:]:
        if not line.strip():
            break
        if re.search(r"Found\s+\d+\s+known\s+vulnerabilit", line) \
                or "No known vulnerabilities found" in line \
                or line.startswith(("WARNING", "INFO")):
            break
        if set(line.strip()) <= {"-", " "}:
            continue
        tokens = line.split()
        if len(tokens) < 3:
            continue
        name, version, vuln_id = tokens[0], tokens[1], tokens[2]
        fix_raw = " ".join(tokens[3:]) if len(tokens) > 3 else ""
        fix_versions = [v for v in re.split(r"[,\s]+", fix_raw) if v]
        vulns.append({
            "name": name,
            "version": version,
            "id": vuln_id,
            "fix_versions": fix_versions,
        })
    return vulns


def _venv_binary(target_dir: Path, name: str) -> str:
    """Resolve a binary path, checking .venv/bin and .venv/Scripts first.

    :param target_dir: Target repo directory.
    :param name: Binary name (e.g. 'bandit', 'radon', 'pip-audit').
    :returns: Path string — venv binary if found, else bare name.
    """
    for c in (target_dir / ".venv" / "bin" / name,
              target_dir / ".venv" / "Scripts" / f"{name}.exe"):
        if c.exists():
            return str(c)
    return name


def run_a7_coverage(action: ActionSpec, context: TickContext) -> ActionResult:
    """Run coverage with target-config threshold and 600s timeout.

    Reads ``coverage_threshold`` from target_config (default 80.0) and
    overrides the parser_kwargs threshold accordingly. Uses a 600s timeout
    instead of the default 300s, matching the original pipeline.

    :param action: Action spec.
    :param context: Tick context.
    :returns: ActionResult from run_diagnostic.
    """
    from cronpypeline.plugins.swe_diagnostics import run_diagnostic

    target_config = context.target_config
    threshold = float(target_config.get("coverage_threshold", 80.0))

    command = (target_config.get("coverage_cmd") or "").strip()
    if not command:
        command = f"{_venv_binary(context.target_dir, 'pytest')} --cov=cronpypeline --cov-report=term-missing"

    params = {**action.params, "command": command}
    parser_kwargs = dict(params.get("parser_kwargs", {}))
    parser_kwargs["threshold"] = threshold
    params["parser_kwargs"] = parser_kwargs

    action = ActionSpec(
        type=action.type,
        params=params,
        timeout_seconds=action.timeout_seconds,
        produces=action.produces,
    )

    if not getattr(context, "dry_run", False):
        try:
            (context.target_dir / ".coverage").unlink(missing_ok=True)
        except OSError:
            pass
        try:
            for shard in context.target_dir.glob(".coverage.*"):
                shard.unlink(missing_ok=True)
        except OSError:
            pass

    return run_diagnostic(action, context)


def run_a5_bandit(action: ActionSpec, context: TickContext) -> ActionResult:
    """Run bandit with venv-aware command resolution.

    Resolution order: ``security_cmd`` in target_config → ``.venv/bin/bandit`` → ``bandit``.

    :param action: Action spec.
    :param context: Tick context.
    :returns: ActionResult from run_diagnostic.
    """
    from cronpypeline.plugins.swe_diagnostics import run_diagnostic

    target_config = context.target_config
    command = (target_config.get("security_cmd") or "").strip()
    if not command:
        target = context.target if context.target_dir.is_dir() else "."
        command = f"{_venv_binary(context.target_dir, 'bandit')} -r {target} -f txt"

    action = ActionSpec(
        type=action.type,
        params={**action.params, "command": command},
        timeout_seconds=action.timeout_seconds,
        produces=action.produces,
    )
    return run_diagnostic(action, context)


def run_a6_vulture(action: ActionSpec, context: TickContext) -> ActionResult:
    """Run vulture with venv-aware command resolution.

    Resolution order: ``deadcode_cmd`` in target_config → ``.venv/bin/vulture`` → ``vulture``.

    :param action: Action spec.
    :param context: Tick context.
    :returns: ActionResult from run_diagnostic.
    """
    from cronpypeline.plugins.swe_diagnostics import run_diagnostic

    target_config = context.target_config
    command = (target_config.get("deadcode_cmd") or "").strip()
    if not command:
        target = context.target if context.target_dir.is_dir() else "."
        command = f"{_venv_binary(context.target_dir, 'vulture')} {target}"

    action = ActionSpec(
        type=action.type,
        params={**action.params, "command": command},
        timeout_seconds=action.timeout_seconds,
        produces=action.produces,
    )
    return run_diagnostic(action, context)


def run_a8_radon(action: ActionSpec, context: TickContext) -> ActionResult:
    """Run radon with venv-aware command resolution.

    Resolution order: ``complexity_cmd`` in target_config → ``.venv/bin/radon`` → ``radon``.

    :param action: Action spec.
    :param context: Tick context.
    :returns: ActionResult from run_diagnostic.
    """
    from cronpypeline.plugins.swe_diagnostics import run_diagnostic

    target_config = context.target_config
    command = (target_config.get("complexity_cmd") or "").strip()
    if not command:
        target = context.target if context.target_dir.is_dir() else "."
        command = f"{_venv_binary(context.target_dir, 'radon')} cc {target} -s -a"

    action = ActionSpec(
        type=action.type,
        params={**action.params, "command": command},
        timeout_seconds=action.timeout_seconds,
        produces=action.produces,
    )
    return run_diagnostic(action, context)


def run_a9_dep_audit(action: ActionSpec, context: TickContext) -> ActionResult:
    """Run pip-audit and create issues for vulnerabilities.

    Wraps the standard run_diagnostic, then parses the pip-audit output
    table and creates one issue per vulnerability (excluding SWE tooling
    packages).

    :param action: Action spec with command, report_dir, parser, etc.
    :param context: Tick context.
    :returns: ActionResult with report path and issues_created count.
    """
    from cronpypeline.plugins.swe_diagnostics import run_diagnostic

    target_config = context.target_config
    command = (target_config.get("dep_audit_cmd") or "").strip()
    if not command:
        command = _venv_binary(context.target_dir, "pip-audit")
    action = ActionSpec(
        type=action.type,
        params={**action.params, "command": command},
        timeout_seconds=action.timeout_seconds,
        produces=action.produces,
    )

    result = run_diagnostic(action, context)
    if context.dry_run:
        return result

    stdout = result.stdout or ""
    parsed = result.data.get("parsed", {}) if result.data else {}
    status = parsed.get("status", "UNKNOWN")

    if status != "FAIL":
        return result

    target_dir = context.target_dir
    repo_name = context.target
    vulnerabilities = _parse_pip_audit_vulnerabilities(stdout)
    report_path = result.data.get("report_path", "") if result.data else ""

    issues_created = 0
    for vuln in vulnerabilities:
        name = vuln["name"]
        version = vuln["version"]
        vuln_id = vuln["id"]
        fix_versions = vuln.get("fix_versions") or []

        if _normalize_pkg_name(name) in SWE_TOOLING_PACKAGES:
            continue

        issue_id = f"dep-audit-{_slugify(name)}-{_slugify(vuln_id)}"
        if _find_issue_by_id(target_dir, issue_id) is not None:
            continue

        title = f"Vulnerable dependency: {name} {version} ({vuln_id})"

        if fix_versions:
            fix_sentence = (
                "Upgrade to one of the fixed versions: "
                + ", ".join(f"`{v}`" for v in fix_versions) + "."
            )
        else:
            fix_sentence = (
                "No fixed version is listed by the advisory yet — "
                "consider pinning away from the affected package, "
                "removing it, or tracking upstream for a fix."
            )

        body = (
            f"# {title}\n\n"
            f"The dependency audit (`pip-audit`) flagged a known vulnerability "
            f"in an installed dependency of `{repo_name}`.\n\n"
            f"## Details\n\n"
            f"- **Package:** `{name}`\n"
            f"- **Installed version:** `{version}`\n"
            f"- **Advisory ID:** `{vuln_id}`\n"
            f"- **Fix versions:** "
            f'{", ".join(f"`{v}`" for v in fix_versions) if fix_versions else "_none listed_"}\n\n'
            f"## Remediation\n\n"
            f"{fix_sentence}\n\n"
            f"## Source\n\n"
            f"Generated by SWE pipeline stage A9 (dependency audit). "
            f"See the full report at `{report_path}`.\n"
        )

        _write_pipeline_issue(
            target_dir, repo_name, issue_id, "security",
            title, body, ["security", "dependencies"],
            extra=[
                ("package", name),
                ("version", version),
                ("vulnerability_id", vuln_id),
                ("fix_versions", fix_versions),
            ],
        )
        issues_created += 1

    if result.data:
        result.data["issues_created"] = issues_created
    if issues_created > 0 or vulnerabilities:
        # Issues were created, OR the audit found vulnerabilities that were
        # all either tooling packages or already represented by existing issues.
        # Either way, the audit's purpose was fulfilled.
        result.success = True
    else:
        # Audit failed and no vulnerabilities were parsed from the output -
        # this is a genuine error.
        result.success = False
        result.stderr = (result.stderr or "") + "\nNo vulnerability issues could be created from failed audit output"
    return result


# ─── C-review: Create review issue ──────────────────────────────────────────


def _count_done_review_issues(
    target_dir: Path,
    since_dt: datetime | None = None,
) -> int:
    """Count done review meta-issues.

    :param target_dir: Target repo directory.
    :param since_dt: If given, only count reviews with created_at >= since_dt.
    :returns: Count of done review issues.
    """
    count = 0
    issues_dir = target_dir / SWE_SUBDIR / "issues"
    if not issues_dir.is_dir():
        return 0
    for path in sorted(issues_dir.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        fm, _ = parse_frontmatter(text)
        if not fm:
            continue
        if fm.get("status") != "done":
            continue
        if fm.get("type") != "review":
            continue
        if since_dt is not None:
            created_raw = fm.get("created_at")
            if created_raw:
                created = _parse_utc_datetime(str(created_raw).strip())
                if created is not None and created < since_dt:
                    continue
        count += 1
    return count


def _find_previous_review_sha(
    target_dir: Path,
    since_dt: datetime | None = None,
) -> str | None:
    """Extract the SHA from the most recent done review issue.

    :param target_dir: Target repo directory.
    :param since_dt: If given, only consider reviews with created_at >= since_dt,
        and pick the most recent by created_at.
    :returns: 8-char SHA prefix, or None.
    """
    best_path: Path | None = None
    best_created: datetime | None = None
    if since_dt is not None:
        best_created = datetime.min.replace(tzinfo=timezone.utc)
    issues_dir = target_dir / SWE_SUBDIR / "issues"
    if not issues_dir.is_dir():
        return None
    for path in sorted(issues_dir.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        fm, _ = parse_frontmatter(text)
        if not fm:
            continue
        if fm.get("status") != "done":
            continue
        if fm.get("type") != "review":
            continue
        if since_dt is not None:
            created_raw = fm.get("created_at")
            if created_raw:
                created = _parse_utc_datetime(str(created_raw).strip())
                if created is None:
                    continue
                if created < since_dt or (best_created is not None and created <= best_created):
                    continue
                best_created = created
                best_path = path
            else:
                continue
        else:
            best_path = path
    if best_path:
        m = re.search(r"review-([0-9a-f]{8})$", best_path.stem)
        if m:
            return m.group(1)
    return None


def _ordinal_suffix(n: int) -> str:
    """Return the ordinal suffix for an integer (1st, 2nd, 3rd, 4th, …)."""
    if 11 <= (n % 100) <= 13:
        return "th"
    return {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


def _compute_review_generation(
    target_dir: Path,
    target_config: dict[str, Any],
    default_branch: str,
) -> tuple[int, str | None, bool]:
    """Compute review generation, prev_sha, and max-gens-exceeded flag.

    Handles GitHub session logic: when a session is active, reviews are
    scoped to those created since the session started, and the first
    session review is delta-based (gen 2) against the default branch.

    :param target_dir: Target repo directory.
    :param target_config: Per-target config dict.
    :param default_branch: Default branch name.
    :returns: (review_gen, prev_sha, max_gens_exceeded).
    """
    max_gens = target_config.get("max_review_generations", MAX_REVIEW_GENERATIONS)
    github_session = _read_github_session(target_dir)

    if github_session is not None and github_session.get("active"):
        session_start = github_session.get("started_at", "")
        session_start_dt = _parse_utc_datetime(session_start)
        done_reviews = _count_done_review_issues(target_dir, since_dt=session_start_dt)
        review_gen = done_reviews + 1
        review_gen = max(review_gen, 2)
        if max_gens > 0 and review_gen > max_gens:
            return (review_gen, None, True)
        if done_reviews == 0:
            try:
                prev_result = subprocess.run(
                    [GIT_BIN, "-C", str(target_dir), "rev-parse", default_branch],
                    capture_output=True, text=True, timeout=10, check=False,
                )  # nosec B603 - default_branch is a trusted config value; git_bin is absolute
                prev_sha = prev_result.stdout.strip() if prev_result.returncode == 0 else None
            except (subprocess.TimeoutExpired, OSError):
                prev_sha = None
            if not prev_sha:
                review_gen = 1
        else:
            prev_sha = _find_previous_review_sha(target_dir, since_dt=session_start_dt)
    else:
        review_gen = _count_done_review_issues(target_dir) + 1
        if max_gens > 0 and review_gen > max_gens:
            return (review_gen, None, True)
        prev_sha = _find_previous_review_sha(target_dir)

    return (review_gen, prev_sha, False)


def detect_c_review_issue(context: dict[str, Any]) -> bool:
    """Trigger: fire when coverage >= target and queue is empty.

    Does not fire when the issues-per-PR batch is full — review issues are
    for the next cycle after a fresh clone.

    :param context: Trigger context dict.
    :returns: True if a review issue should be created.
    """
    target_dir = Path(context.get("target_dir", "."))
    target_config = context.get("target_config", {})

    if _batch_is_full(target_dir, target_config):
        return False
    if _open_issue_count(target_dir) > 0:
        return False
    if not _a1_is_pass(target_dir):
        return False
    pct = _a7_coverage_pct(target_dir)
    if pct is None or pct < _coverage_target(target_config):
        return False

    default_branch = target_config.get("default_branch", "main")
    sha = integration_head_sha(target_dir, default_branch)
    if not sha:
        return False

    issue_id = f"review-{sha[:8]}"
    existing = _find_issue_by_id(target_dir, issue_id)
    if existing is not None:
        try:
            text = existing.read_text(encoding="utf-8")
            fm, _ = parse_frontmatter(text)
            if fm.get("status") not in (None, "discarded"):
                return False
        except OSError:
            pass

    _review_gen, _prev_sha, max_gens_exceeded = _compute_review_generation(
        target_dir, target_config, default_branch,
    )
    return not max_gens_exceeded


def run_c_review_issue(action: ActionSpec, context: TickContext) -> ActionResult:
    """Create a review issue file.

    :param action: Action spec.
    :param context: Tick context.
    :returns: ActionResult.
    """
    if context.dry_run:
        return ActionResult(success=True, dry_run=True)

    target_dir = context.target_dir
    target_config = context.target_config
    repo_name = context.target
    default_branch = target_config.get("default_branch", "main")
    sha = integration_head_sha(target_dir, default_branch)
    if sha is None:
        return ActionResult(success=False, stderr="Failed to determine integration head SHA")
    issue_id = f"review-{sha[:8]}"

    review_gen, prev_sha, max_gens_exceeded = _compute_review_generation(
        target_dir, target_config, default_branch,
    )
    if max_gens_exceeded:
        return ActionResult(success=False, stderr="Max review generations reached")

    extra: list[tuple[str, Any]] = [("review_generation", review_gen)]
    if prev_sha:
        extra.append(("previous_review_sha", prev_sha))

    if review_gen == 1 or not prev_sha:
        scope = "- Review the full tree, not just recent changes."
    else:
        scope = (
            f"- Review the **changes** since the previous review at "
            f"`{prev_sha}`. Use `git diff {prev_sha}..{sha}` to see what "
            f"has changed."
        )

    guidance = ""
    if review_gen >= 2:
        guidance += (
            f"\n\n## Review Context\n\n"
            f"This is the **{review_gen}{_ordinal_suffix(review_gen)}**"
            f" full review of this codebase. Many issues have already been "
            f"identified and fixed through previous reviews. Only file issues "
            f"that affect correctness, reliability, security, or user-facing "
            f"behavior. If the codebase is in good shape, it is appropriate "
            f"to file nothing."
        )
    if review_gen >= 3:
        guidance += (
            " File **only bugs** — do not file refactors or enhancements."
        )

    title = f"Code review of {repo_name} @ {sha[:8]}"
    body = (
        f"## Review Scope\n\n{scope}\n\n"
        f"## Instructions\n\n"
        f"Review the codebase and file issues for any problems found. "
        f"Use the CodeReviewAgent to perform a thorough review.\n\n"
        f"## Source\n\n"
        f"Generated by SWE pipeline (Phase C review check).\n"
        f"{guidance}"
    )
    _write_pipeline_issue(
        target_dir, repo_name, issue_id, "review", title, body,
        ["review", "pipeline"], extra=extra,
    )
    return ActionResult(success=True, data={"issue_id": issue_id, "review_generation": review_gen})


# ─── C-doc-sync: Queue DocumentationSyncAgent ───────────────────────────────


def detect_c_doc_sync(context: dict[str, Any]) -> bool:
    """Trigger: fire when documentation needs syncing before PR.

    When the issues-per-PR batch is full, only open coverage issues block
    this stage (other open issues are left for the next cycle).

    :param context: Trigger context dict.
    :returns: True if doc sync should be queued.
    """
    target_dir = Path(context.get("target_dir", "."))
    target_config = context.get("target_config", {})

    if _should_block_on_open_issues(target_dir, target_config):
        return False
    if not _a1_is_pass(target_dir):
        return False
    pct = _a7_coverage_pct(target_dir)
    if pct is None or pct < _coverage_target(target_config):
        return False

    default_branch = target_config.get("default_branch", "main")
    sha = integration_head_sha(target_dir, default_branch)
    if not sha:
        return False

    # Check integration is ahead of default
    try:
        behind = subprocess.run(
            [GIT_BIN, "-C", str(target_dir), "rev-list", "--count",
             f"{default_branch}..{INTEGRATION_BRANCH}"],
            capture_output=True, text=True, check=False, timeout=60,
        )  # nosec B603 - git with fixed args
        ahead_by = int((behind.stdout or "").strip() or "0")
    except (ValueError, subprocess.TimeoutExpired):
        ahead_by = 0
    if ahead_by == 0:
        return False

    if (target_config.get("delivery") or "").strip() != "open_pr":
        return False

    token = _load_github_token(target_config)
    if not token:
        return False

    slug = (target_config.get("slug") or "").strip()
    if "/" not in slug:
        return False

    # Idempotency: already synced for this SHA (or an ancestor of it)?
    # The doc-sync agent may commit on top of the queued SHA, advancing
    # HEAD — the marker still counts as done for the current branch tip.
    done_marker = target_dir / SWE_SUBDIR / DOC_SYNC_MARKER
    if done_marker.exists():
        try:
            data = json.loads(done_marker.read_text(encoding="utf-8"))
            ds_sha = data.get("sha")
            if ds_sha == sha or _sha_is_ancestor(target_dir, ds_sha, INTEGRATION_BRANCH):
                return False
        except (OSError, json.JSONDecodeError):
            pass

    # Re-queue guard
    queued_marker = target_dir / SWE_SUBDIR / DOC_SYNC_QUEUED_MARKER
    if queued_marker.exists():
        try:
            data = json.loads(queued_marker.read_text(encoding="utf-8"))
            queued_at = _parse_utc_datetime(data.get("queued_at", ""))
            if queued_at is not None:
                age_mins = (datetime.now(timezone.utc) - queued_at).total_seconds() / 60
                if age_mins > 30:
                    queued_marker.unlink(missing_ok=True)
                else:
                    return False
        except (OSError, json.JSONDecodeError, ValueError):
            queued_marker.unlink(missing_ok=True)

    return True


def run_c_doc_sync(action: ActionSpec, context: TickContext) -> ActionResult:
    """Queue DocumentationSyncAgent.

    :param action: Action spec with queue params.
    :param context: Tick context.
    :returns: ActionResult.
    """
    if context.dry_run:
        return ActionResult(success=True, dry_run=True)

    target_dir = context.target_dir
    target_config = context.target_config
    repo_name = context.target
    default_branch = target_config.get("default_branch", "main")
    sha = integration_head_sha(target_dir, default_branch)
    if sha is None:
        return ActionResult(success=False, stderr="Failed to determine integration head SHA")

    # Checkout integration branch
    try:
        _git(target_dir, "checkout", INTEGRATION_BRANCH)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return ActionResult(success=False, stderr=f"Failed to checkout {INTEGRATION_BRANCH}")

    prompt = _build_doc_sync_prompt(target_dir, repo_name, default_branch, sha)

    # Queue via conversation queue handler
    from cronpypeline.plugins.swe_prompts import _build_queue_handler
    params = action.params
    handler = _build_queue_handler(params, context)
    queue_action = ActionSpec(
        type=action.type,
        params={
            "agent": "DocumentationSyncAgent",
            "prompt": prompt,
        },
    )
    result = handler.execute(queue_action, context)
    if not result.success:
        return result

    # Write queued marker
    queued_marker = target_dir / SWE_SUBDIR / DOC_SYNC_QUEUED_MARKER
    queued_marker.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(queued_marker, {
        "sha": sha,
        "queued_at": datetime.now(timezone.utc).isoformat(),
    })

    result.data = {**result.data, "async": True}
    return result


# ─── C-push: Push integration updates to an open PR ─────────────────────────


def _remote_integration_sha(target_dir: Path) -> str | None:
    """Return the sha of the remote-tracking integration branch.

    :param target_dir: Target repo directory.
    :returns: SHA string, or None when the branch has never been pushed.
    """
    try:
        res = _git(
            target_dir, "rev-parse", "--verify", "--quiet",
            f"origin/{INTEGRATION_BRANCH}", check=False,
        )
    except subprocess.TimeoutExpired:
        return None
    sha = (res.stdout or "").strip()
    return sha or None


def detect_c_push(context: dict[str, Any]) -> bool:
    """Trigger: fire when an open PR's branch has unpushed commits.

    Every issue fix merged into the integration branch advances it, and the
    doc-sync agent commits documentation changes on top of it.  Once a PR is
    open those commits must reach GitHub to update it, but ``C-publish`` only
    runs while no PR exists yet.  The check compares the integration HEAD
    against the remote-tracking ref, which a successful push updates, so the
    stage stops firing once the branch is back in sync.

    :param context: Trigger context dict.
    :returns: True if the integration branch should be pushed.
    """
    target_dir = Path(context.get("target_dir", "."))
    target_config = context.get("target_config", {})

    if (target_config.get("delivery") or "").strip() != "open_pr":
        return False

    pr_marker = target_dir / SWE_SUBDIR / "pr_published.json"
    if not pr_marker.exists():
        return False
    try:
        pr_data = json.loads(pr_marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not pr_data.get("pr_number"):
        return False

    if not _load_github_token(target_config):
        return False

    default_branch = target_config.get("default_branch") or "main"
    sha = integration_head_sha(target_dir, default_branch)
    if not sha:
        return False
    return sha != _remote_integration_sha(target_dir)


def run_c_push(action: ActionSpec, context: TickContext) -> ActionResult:
    """Push integration branch updates to the open PR.

    :param action: Action spec.
    :param context: Tick context.
    :returns: ActionResult.
    """
    if context.dry_run:
        return ActionResult(success=True, dry_run=True)

    token = _load_github_token(context.target_config)
    if token is None:
        return ActionResult(success=False, stderr="No GitHub token configured")
    try:
        push_result = _git_push_with_token(context.target_dir, token)
    except subprocess.TimeoutExpired:
        return ActionResult(success=False, stderr="Git push timed out")
    if push_result.returncode != 0:
        return ActionResult(success=False, stderr=f"Git push failed: {push_result.stderr}")
    return ActionResult(success=True, data={"pushed": True})


# ─── C-pr-title: Queue PRReviewAgent to generate PR title and body ──────────

PR_TITLE_MARKER = "pr_meta.json"
PR_TITLE_PROCESSING = ".processing_c_pr_title"


def _build_pr_title_prompt(
    target_dir: Path, repo_name: str, default_branch: str, sha: str,
) -> str:
    """Build the prompt for PRReviewAgent to generate a PR title and body.

    :param target_dir: Target repo directory.
    :param repo_name: Repo name.
    :param default_branch: Default branch name.
    :param sha: Integration HEAD sha.
    :returns: Prompt string.
    """
    meta_marker = target_dir / SWE_SUBDIR / PR_TITLE_MARKER
    return (
        f"You are generating a pull request title and body for the repo at:\n"
        f"  {target_dir}\n\n"
        f"Branch:    {INTEGRATION_BRANCH}\n"
        f"Target:    {default_branch}\n"
        f"Commit:    {sha[:12]}\n\n"
        f"## Your task\n\n"
        f"Examine the changes on the `{INTEGRATION_BRANCH}` branch and write a "
        f"concise, descriptive PR title that summarises what the PR actually "
        f"does. The title MUST start with the prefix ``SWE Pipeline: `` "
        f"followed by a short summary of the work (e.g. "
        f"``SWE Pipeline: fix login bug and add rate limiting``).\n\n"
        f"You must also write a well-structured PR body in Markdown format "
        f"that accurately describes what the PR does, including the sections "
        f"``Summary``, ``Changes`` and ``Testing``.\n\n"
        f"## Step 1 — understand the changes\n\n"
        f"Use RunCommand to examine the diff:\n"
        f"  cd {shlex.quote(str(target_dir))} && git log {default_branch}..{INTEGRATION_BRANCH} --oneline\n"
        f"  cd {shlex.quote(str(target_dir))} && git diff --stat {default_branch}...{INTEGRATION_BRANCH}\n"
        f"  cd {shlex.quote(str(target_dir))} && git diff {default_branch}...{INTEGRATION_BRANCH} --no-color\n\n"
        f"Use ReadFile to examine specific changed files if needed for context.\n\n"
        f"## Step 2 — write the title and body\n\n"
        f"Based on the changes, write a fitting title and body. Title rules:\n"
        f"- Start with ``SWE Pipeline: ``\n"
        f"- Keep it under 72 characters total\n"
        f"- Describe the actual changes, not generic boilerplate\n"
        f"- Use imperative mood (e.g. ``fix`` not ``fixes``)\n\n"
        f"Body rules:\n"
        f"- Use Markdown formatting\n"
        f"- Include a ``Summary`` section describing what the PR does\n"
        f"- Include a ``Changes`` section listing the actual changes made\n"
        f"- Include a ``Testing`` section describing how the changes were tested\n"
        f"- Describe the actual changes, not generic boilerplate\n\n"
        f"Write the title and body to a JSON file using WriteFile:\n"
        f"  Path: {meta_marker}\n"
        f'  Content: {{"title": "<your title here>", "body": "<your markdown body here>"}}\n'
    )


def detect_c_pr_title(context: dict[str, Any]) -> bool:
    """Trigger: fire when pipeline is ready to publish but no PR title/body yet.

    Same preconditions as ``detect_c_pr_publish``, but also requires that
    ``pr_meta.json`` does not already exist and that the title agent is
    not already processing.

    :param context: Trigger context dict.
    :returns: True if the title-generation agent should be queued.
    """
    target_dir = Path(context.get("target_dir", "."))

    # Reuse the publish preconditions — if publish wouldn't fire, no point
    # generating a title.
    if not _publish_preconditions_met(context):
        return False

    # Already have a title?
    meta_marker = target_dir / SWE_SUBDIR / PR_TITLE_MARKER
    if meta_marker.exists():
        return False

    # Already processing?
    processing = target_dir / SWE_SUBDIR / "markers" / PR_TITLE_PROCESSING
    return not processing.exists()


def run_c_pr_title(action: ActionSpec, context: TickContext) -> ActionResult:
    """Queue PRReviewAgent to generate a PR title and body from the diff.

    :param action: Action spec with optional queue params.
    :param context: Tick context.
    :returns: ActionResult.
    """
    if context.dry_run:
        return ActionResult(success=True, dry_run=True)

    target_dir = context.target_dir
    target_config = context.target_config
    repo_name = context.target
    default_branch = target_config.get("default_branch", "main")
    sha = integration_head_sha(target_dir, default_branch)

    if sha is None:
        return ActionResult(success=False, stderr="Failed to determine integration head SHA")

    prompt = _build_pr_title_prompt(target_dir, repo_name, default_branch, sha)

    from cronpypeline.plugins.swe_prompts import _build_queue_handler
    params = action.params
    handler = _build_queue_handler(params, context)
    queue_action = ActionSpec(
        type=action.type,
        params={
            "agent": "PRReviewAgent",
            "prompt": prompt,
        },
    )
    result = handler.execute(queue_action, context)
    if not result.success:
        return result

    result.data = {**result.data, "async": True}
    return result


# ─── C-publish: Push integration and open PR ────────────────────────────────


def _publish_preconditions_met(context: dict[str, Any]) -> bool:
    """Check all publish preconditions except pr_meta.json existence.

    Shared by detect_c_pr_title (which runs before the title exists) and
    detect_c_pr_publish (which requires the title to exist).

    :param context: Trigger context dict.
    :returns: True if all preconditions for publishing are met.
    """
    target_dir = Path(context.get("target_dir", "."))
    target_config = context.get("target_config", {})

    if _should_block_on_open_issues(target_dir, target_config):
        return False
    if not _a1_is_pass(target_dir):
        return False
    pct = _a7_coverage_pct(target_dir)
    if pct is None or pct < _coverage_target(target_config):
        return False

    default_branch = target_config.get("default_branch", "main")
    sha = integration_head_sha(target_dir, default_branch)
    if not sha:
        return False

    # Integration must be ahead of default
    if _integration_ahead_by(target_dir, default_branch) == 0:
        return False

    # No existing PR
    pr_marker = target_dir / SWE_SUBDIR / "pr_published.json"
    if pr_marker.exists():
        try:
            pr_data = json.loads(pr_marker.read_text(encoding="utf-8"))
            if pr_data.get("pr_number"):
                return False
        except (OSError, json.JSONDecodeError):
            pass

    if (target_config.get("delivery") or "").strip() != "open_pr":
        return False

    token = _load_github_token(target_config)
    if not token:
        return False

    slug = (target_config.get("slug") or "").strip()
    if "/" not in slug:
        return False

    # Doc sync must be done for this SHA (or an ancestor of it).  The
    # doc-sync agent may commit on top of the queued SHA, advancing HEAD.
    doc_sync_marker = target_dir / SWE_SUBDIR / DOC_SYNC_MARKER
    if not doc_sync_marker.exists():
        return False
    try:
        ds_data = json.loads(doc_sync_marker.read_text(encoding="utf-8"))
        ds_sha = ds_data.get("sha")
        if ds_sha != sha and not _sha_is_ancestor(target_dir, ds_sha, INTEGRATION_BRANCH):
            return False
    except (OSError, json.JSONDecodeError):
        return False

    return True


def detect_c_pr_publish(context: dict[str, Any]) -> bool:
    """Trigger: fire when pipeline is complete and PR should be published.

    When the issues-per-PR batch is full, only open coverage issues block
    this stage (other open issues are left for the next cycle).

    :param context: Trigger context dict.
    :returns: True if PR should be published.
    """
    if not _publish_preconditions_met(context):
        return False

    # PR title/body meta must have been generated by the title agent
    target_dir = Path(context.get("target_dir", "."))
    meta_marker = target_dir / SWE_SUBDIR / PR_TITLE_MARKER
    return meta_marker.exists()


def _recover_existing_pr(owner: str, gh_repo_name: str, token: str, base_branch: str) -> dict[str, Any] | None:
    """Look up an already-open PR for the integration branch.

    Used to recover the PR when the POST failed (e.g. a 422 because the PR
    already exists) or when the POST was accepted but its response body could
    not be parsed.

    The lookup is filtered by the PR `base` branch (the branch the PR would be
    merged into). Among any returned PRs, the one whose `base.ref` matches
    `base_branch` is preferred, falling back to the first entry (relying on
    GitHub's default ordering) when no base ref is available or matching.

    :param owner: Repo owner.
    :param gh_repo_name: Repo name.
    :param token: GitHub auth token.
    :param base_branch: The base branch the PR would be merged into.
    :returns: The existing PR dict if found, else None.
    """
    existing = _gh_api_get_list(
        owner, gh_repo_name, "pulls", token,
        params={"head": f"{owner}:{INTEGRATION_BRANCH}", "state": "open", "base": base_branch},
    )
    if existing:
        for pr in existing:
            if (pr.get("base") or {}).get("ref") == base_branch:
                return pr
        return existing[0]
    return None


def run_c_pr_publish(action: ActionSpec, context: TickContext) -> ActionResult:
    """Push integration branch and create PR via GitHub API.

    If the PR already exists (the POST fails, e.g. with a 422), or the POST
    response is unparseable, an existing open PR for the integration branch is
    recovered via the head-branch lookup and recorded as published.

    :param action: Action spec.
    :param context: Tick context.
    :returns: ActionResult.
    """
    if context.dry_run:
        return ActionResult(success=True, dry_run=True)

    target_dir = context.target_dir
    target_config = context.target_config
    repo_name = context.target
    default_branch = target_config.get("default_branch", "main")
    sha = integration_head_sha(target_dir, default_branch)

    token = _load_github_token(target_config)
    if token is None:
        return ActionResult(success=False, stderr="No GitHub token configured")
    slug = (target_config.get("slug") or "").strip()
    owner, gh_repo_name = slug.split("/", 1)

    # Push integration branch
    try:
        push_result = _git_push_with_token(target_dir, token, set_upstream=True)
    except subprocess.TimeoutExpired:
        return ActionResult(success=False, stderr="Git push timed out")

    if push_result.returncode != 0:
        return ActionResult(success=False, stderr=f"Git push failed: {push_result.stderr}")

    # Read agent-generated title and body
    meta_marker = target_dir / SWE_SUBDIR / PR_TITLE_MARKER
    try:
        meta_data = json.loads(meta_marker.read_text(encoding="utf-8"))
        title = meta_data.get("title", "").strip()
        body = meta_data.get("body", "").strip()
    except (OSError, json.JSONDecodeError):
        title = ""
        body = ""
    if not title:
        title = f"SWE Pipeline: Automated code improvements for {repo_name}"
    if not body:
        body = _build_pr_body(target_dir, repo_name, default_branch)

    pr_data = _gh_api_post(
        owner, gh_repo_name, "pulls",
        {"title": title, "head": INTEGRATION_BRANCH, "base": default_branch, "body": body},
        token,
    )
    if pr_data is None:
        pr_data = _recover_existing_pr(owner, gh_repo_name, token, default_branch)
        if pr_data is None:
            return ActionResult(success=False, stderr="Failed to create PR")
    if isinstance(pr_data, _GhPostAccepted):
        pr_data = _recover_existing_pr(owner, gh_repo_name, token, default_branch)
        if pr_data is None:
            return ActionResult(
                success=False,
                stderr="PR created but response unparseable and PR could not be recovered",
            )

    pr_number = pr_data.get("number")
    if pr_number is None:
        return ActionResult(success=False, stderr="Failed to determine PR number")
    pr_url = pr_data.get("html_url", "")
    pr_marker = target_dir / SWE_SUBDIR / "pr_published.json"
    pr_marker.parent.mkdir(parents=True, exist_ok=True)
    marker_data: dict[str, Any] = {
        "sha": sha,
        "pr_number": pr_number,
        "pr_url": pr_url,
        "published_at": datetime.now(timezone.utc).isoformat(),
    }
    # Record which issue this PR was published for.  ``C-pr-status`` closes the
    # issue named here rather than whatever session happens to be current when
    # the PR is merged, so a later session cannot be credited with this PR.
    session = _read_github_session(target_dir)
    if session is not None:
        if session.get("issue_id"):
            marker_data["issue_id"] = session["issue_id"]
        if session.get("github_number"):
            marker_data["github_number"] = session["github_number"]
    write_json_atomic(pr_marker, marker_data)

    return ActionResult(success=True, data={"pr_number": pr_number, "pr_url": pr_url})


# ─── C-pr-review: Queue PRReviewAgent ───────────────────────────────────────


def detect_c_pr_review(context: dict[str, Any]) -> bool:
    """Trigger: fire when a PR is published but not yet reviewed.

    :param context: Trigger context dict.
    :returns: True if PR review agent should be queued.
    """
    target_dir = Path(context.get("target_dir", "."))
    target_config = context.get("target_config", {})

    pr_marker = target_dir / SWE_SUBDIR / "pr_published.json"
    if not pr_marker.exists():
        return False
    try:
        pr_data = json.loads(pr_marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    pr_number = pr_data.get("pr_number")
    if not pr_number:
        return False

    # Already reviewed for this PR?
    reviewed_marker = target_dir / SWE_SUBDIR / "pr_reviewed.json"
    if reviewed_marker.exists():
        try:
            reviewed_data = json.loads(reviewed_marker.read_text(encoding="utf-8"))
            if reviewed_data.get("pr_number") == pr_number:
                return False
        except (OSError, json.JSONDecodeError):
            pass

    # Re-queue guard
    queued_marker = target_dir / SWE_SUBDIR / "pr_review_queued.json"
    if queued_marker.exists():
        try:
            data = json.loads(queued_marker.read_text(encoding="utf-8"))
            queued_at = _parse_utc_datetime(data.get("queued_at", ""))
            if queued_at is not None:
                age_mins = (datetime.now(timezone.utc) - queued_at).total_seconds() / 60
                if age_mins > 30:
                    queued_marker.unlink(missing_ok=True)
                else:
                    return False
        except (OSError, json.JSONDecodeError, ValueError):
            queued_marker.unlink(missing_ok=True)

    # Cycle limit
    pr_cycles = pr_data.get("pr_review_cycles", 0)
    max_cycles = target_config.get("max_pr_review_cycles", MAX_PR_REVIEW_CYCLES)
    if max_cycles > 0 and pr_cycles >= max_cycles:
        return False

    if (target_config.get("delivery") or "").strip() != "open_pr":
        return False

    token = _load_github_token(target_config)
    return bool(token)


def run_c_pr_review(action: ActionSpec, context: TickContext) -> ActionResult:
    """Queue PRReviewAgent for the published PR.

    :param action: Action spec with queue params.
    :param context: Tick context.
    :returns: ActionResult.
    """
    if context.dry_run:
        return ActionResult(success=True, dry_run=True)

    target_dir = context.target_dir
    target_config = context.target_config
    repo_name = context.target
    default_branch = target_config.get("default_branch", "main")
    sha = integration_head_sha(target_dir, default_branch)

    pr_marker = target_dir / SWE_SUBDIR / "pr_published.json"
    if not pr_marker.exists():
        return ActionResult(success=False, stderr="PR marker file not found")
    try:
        pr_data = json.loads(pr_marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ActionResult(success=False, stderr="Failed to read PR marker")
    pr_number = pr_data.get("pr_number")
    if not pr_number:
        return ActionResult(success=False, stderr="PR marker missing pr_number")
    pr_cycles = pr_data.get("pr_review_cycles", 0)
    max_cycles = target_config.get("max_pr_review_cycles", MAX_PR_REVIEW_CYCLES)

    if sha is None:
        return ActionResult(success=False, stderr="Failed to determine integration head SHA")

    slug = (target_config.get("slug") or "").strip()
    if "/" not in slug:
        return ActionResult(success=False, stderr=f"Invalid slug: {slug}")
    owner, gh_repo_name = slug.split("/", 1)

    prompt = _build_pr_review_prompt(
        target_dir, repo_name, default_branch, sha,
        pr_number, owner, gh_repo_name,
        review_cycle=pr_cycles + 1, max_cycles=max_cycles,
        python=target_config.get("python"),
    )

    # Queue via conversation queue handler
    from cronpypeline.plugins.swe_prompts import _build_queue_handler
    params = action.params
    handler = _build_queue_handler(params, context)
    queue_action = ActionSpec(
        type=action.type,
        params={
            "agent": "PRReviewAgent",
            "prompt": prompt,
        },
    )
    result = handler.execute(queue_action, context)
    if not result.success:
        return result

    # Write queued marker
    queued_marker = target_dir / SWE_SUBDIR / "pr_review_queued.json"
    queued_marker.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(queued_marker, {
        "pr_number": pr_number,
        "sha": sha,
        "queued_at": datetime.now(timezone.utc).isoformat(),
    })

    result.data = {**result.data, "async": True}
    return result


def sync_session_mode(context: dict[str, Any], mode_file: str | None = None) -> bool:
    """Pre-tick hook: sync .SWE/github_session.json to the pipeline mode_file.

    Reads the GitHub session file from the target's ``.SWE`` directory. If the session
    is active (and not completed), writes ``{"mode": "github"}`` to the mode_file.
    Otherwise (including completed sessions) writes ``{"mode": "default"}``.

    The mode_file path is resolved in this order:
    1. the explicit ``mode_file`` argument,
    2. ``context["mode_file"]`` (the pipeline-level resolved mode file),
    3. ``context["target_config"]["mode_file"]`` (backwards compatibility).

    Relative paths are resolved against ``context["workspace_dir"]``.

    :param context: Hook context dict with ``target_dir``, ``target_config``,
        and optionally ``mode_file`` and ``workspace_dir``.
    :param mode_file: Optional explicit path to the mode file.
    :returns: True to allow the tick to proceed.
    """
    target_dir = Path(context.get("target_dir", "."))
    session_file = target_dir / ".SWE" / "github_session.json"

    # Resolve mode_file path
    if mode_file is None:
        mode_file = context.get("mode_file")
    if mode_file is None:
        target_config = context.get("target_config", {})
        mode_file = target_config.get("mode_file")

    if mode_file is None:
        return True  # No mode_file configured, nothing to sync

    mode_path = Path(mode_file)
    if not mode_path.is_absolute():
        mode_path = Path(context.get("workspace_dir", ".")) / mode_path

    # Determine mode from session file
    mode = "default"
    if session_file.exists():
        try:
            session_data = json.loads(session_file.read_text())
            # A completed session is no longer active
            if session_data.get("active") is True and session_data.get("completed") is not True:
                mode = "github"
        except (json.JSONDecodeError, OSError):
            pass

    # Write mode file
    mode_path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(mode_path, {"mode": mode}, indent=None)

    return True
