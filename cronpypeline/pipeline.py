"""Pipeline — core orchestration class for cronpypeline.

Each tick:
1. Acquire lock
2. Check enabled
3. Derive state from filesystem
4. Walk stages in order → first match executes one action
5. Chain if configured + mechanical
6. Release lock → exit
"""

import datetime
import json
import logging
import random
import string
import sys
import time
import traceback
from dataclasses import dataclass, replace
from dataclasses import field as dc_field
from enum import Enum
from pathlib import Path
from typing import Any

from cronpypeline.actions import (
    ActionHandler,
    TickContext,
    execute_action,
    scrub_secrets,
)
from cronpypeline.config import ActionType, PipelineConfig, Stage
from cronpypeline.lock import FileLock
from cronpypeline.markers import (
    MarkerType,
    create_marker,
    delete_marker,
    marker_exists,
    read_marker,
)
from cronpypeline.state import PipelineState, StageState, TargetState
from cronpypeline.targets import load_targets_with_config
from cronpypeline.template_safety import flatten_target_config
from cronpypeline.triggers import evaluate_trigger, resolve_custom_callable

logger = logging.getLogger(__name__)


def _validate_target_name(target: str) -> str:
    """Validate a target name to prevent path traversal.

    Rejects empty or whitespace-only names, names containing '..' segments,
    or absolute paths.

    :param target: Target name to validate.
    :returns: The validated target name.
    :raises ValueError: If the target name is invalid.
    """
    if not target.strip():
        raise ValueError(f"Invalid target name: {target!r}")
    t = Path(target)
    if ".." in t.parts or t.is_absolute():
        raise ValueError(f"Invalid target name: {target!r}")
    return target


class TickResultStatus(str, Enum):
    """Status values for a tick result."""

    ACTION_EXECUTED = "action_executed"
    ACTION_FAILED = "action_failed"
    NO_WORK = "no_work"
    DRY_RUN = "dry_run"
    GAVE_UP = "gave_up"
    LOCK_FAILED = "lock_failed"
    DISABLED = "disabled"


@dataclass
class TickResult:
    """Result of a single tick for a single target.

    :ivar target: Target name.
    :ivar stage_id: Stage ID that was executed, or None.
    :ivar status: Tick result status.
    :ivar message: Human-readable result message.
    :ivar stdout: Captured stdout from the action.
    :ivar stderr: Captured stderr from the action.
    :ivar chained_stages: List of stage IDs chained through in this tick.
    :ivar failed_chained_stages: List of chained stage IDs whose actions failed.
    """

    target: str
    stage_id: str | None
    status: TickResultStatus
    message: str = ""
    stdout: str = ""
    stderr: str = ""
    chained_stages: list[str] = dc_field(default_factory=list)
    failed_chained_stages: list[str] = dc_field(default_factory=list)

    def __str__(self) -> str:
        """Return a human-readable string representation of the tick result.

        :returns: A string in the format ``"<target> | <stage> -> <status> | <message>"``.
        :rtype: str
        """
        stage = self.stage_id or "-"
        base = f"{self.target} | {stage} -> {self.status.value} | {self.message}"
        if self.stderr:
            return f"{base}\n{scrub_secrets(self.stderr)}"
        return base


#: Sentinel distinguishing "hook not resolved yet" from "resolved to None".
_UNSET: Any = object()


class PipelineTickError(Exception):
    """Raised when _tick_single fails for a specific target, carrying the target name."""

    def __init__(self, target: str, original: Exception) -> None:
        """Initialize the error with the target name and original exception.

        :param target: Target name that failed.
        :param original: The original exception that caused the failure.
        """
        self.target = target
        self.original = original
        super().__init__(f"{type(original).__name__}: {original}")


def _instantiate_action_handler(handler_type: str, params: dict[str, Any]) -> ActionHandler:
    """Instantiate an action handler from config type + params.

    :param handler_type: Handler type identifier (e.g. ``"conversation_queue"``).
    :param params: Handler-specific parameters.
    :returns: Instantiated action handler.
    :raises ValueError: If the handler type is unknown.
    """
    if handler_type == "conversation_queue":
        from cronpypeline.plugins.conversation_queue import ConversationQueueHandler
        return ConversationQueueHandler(**params)
    raise ValueError(f"Unknown action handler type: {handler_type}")


def _build_marker_context(
    target: str,
    target_dir: Path,
    workspace_dir: Path,
    target_config: dict[str, Any],
    marker_context_hook: Any = None,
) -> dict[str, Any]:
    """Build context dict for marker template substitution.

    Flattens target_config keys into the top-level context so they can be
    used directly in templates (e.g. {slug} instead of {target_config[slug]}).
    The ``target_config`` key and any secret-bearing keys (as determined by
    :func:`cronpypeline.template_safety.is_sensitive_key`) are excluded from
    the flattened namespace so secrets never reach marker filenames,
    directories, or logs. The raw ``target_config`` dict remains available
    under the ``target_config`` key for backward compatibility.

    When ``marker_context_hook`` is configured, it is called with the base
    context and may return a dict of extra template variables. This lets a
    plugin expose domain-specific values (for example the id of the record it
    is currently working on) to marker path templates without the pipeline
    knowing anything about that domain.

    :param target: Target name.
    :param target_dir: Full path to target directory.
    :param workspace_dir: Full path to workspace.
    :param target_config: Per-target configuration dict.
    :param marker_context_hook: Optional callable contributing extra variables.
    :returns: Context dict with flattened keys for template substitution.
    """
    ctx = {
        "target": target,
        "target_dir": str(target_dir),
        "workspace_dir": str(workspace_dir),
        "target_config": target_config,
    }
    flatten_target_config(ctx, target_config)
    if marker_context_hook is not None:
        extra = marker_context_hook(ctx)
        if isinstance(extra, dict):
            ctx.update(extra)
    return ctx


def _re_derive_after_invalidation(
    target_state: TargetState,
    stage: Stage,
    target_dir: Path,
    marker_ctx: dict[str, Any],
) -> None:
    """Re-derive state so stages invalidated by this stage become actionable again.

    Only needed when markers from other stages were actually invalidated:
    re-deriving would otherwise discard in-memory overrides such as the
    rejection re-process flag.

    :param target_state: Target state to re-derive.
    :param stage: Stage that may have invalidated other stages' markers.
    :param target_dir: Full path to the target directory.
    :param marker_ctx: Marker template substitution context.
    """
    if stage.invalidates:
        target_state.derive(target_dir, context=marker_ctx)


class Pipeline:
    """Cron-friendly pipeline orchestrator.

    :param config: Pipeline configuration loaded from JSON.
    """

    def __init__(self, config: PipelineConfig) -> None:
        """Initialize a pipeline from a configuration.

        :param config: Pipeline configuration loaded from JSON.
        :type config: PipelineConfig
        """
        self.config = config
        self.workspace_dir = Path(config.workspace_dir)

        # Cached resolution of the optional marker_context hook. _UNSET means
        # "not resolved yet"; None means "resolved, but no hook configured".
        self._marker_context_hook_cached: Any = _UNSET

        # Per-pipeline action handler registry. This holds only per-instance
        # overrides (the config-wired action_handler); unset action types fall
        # back to the module-global registry, which supplies the built-ins and
        # any register_handler() overrides.
        self._handlers: dict[ActionType, ActionHandler] = {}

        self.lock = FileLock(
            self.workspace_dir / config.lock_file,
            dry_run=False,
        )

        self.mode_file = Path(config.mode_file) if config.mode_file else None
        if self.mode_file and not self.mode_file.is_absolute():
            self.mode_file = self.workspace_dir / self.mode_file

        self.config_file = Path(config.config_file) if config.config_file else None
        if self.config_file and not self.config_file.is_absolute():
            self.config_file = self.workspace_dir / self.config_file

        # Wire action handler from config if present. The handler is stored on
        # this Pipeline instance only -- it must NOT mutate the module-global
        # registry, otherwise constructing a second Pipeline would clobber the
        # handler used by the first one (and leak across webui configs/tests).
        if config.action_handler:
            handler = _instantiate_action_handler(
                config.action_handler.type,
                config.action_handler.params,
            )
            from cronpypeline.plugins.conversation_queue import ConversationQueueHandler
            if isinstance(handler, ConversationQueueHandler):
                qd = Path(handler.queue_dir)
                if not str(qd).strip():
                    raise ValueError(f"queue_dir is required: {handler.queue_dir}")
                if ".." in qd.parts:
                    raise ValueError(f"queue_dir contains path traversal: {handler.queue_dir}")
            self._handlers[ActionType.QUEUE_AGENT] = handler

        # Execution log setup
        self.log_file_path: Path | None = None
        if config.log_file:
            log_path = Path(config.log_file)
            if not log_path.is_absolute():
                log_path = self.workspace_dir / log_path
            self.log_file_path = log_path
            self.log_file_path.parent.mkdir(parents=True, exist_ok=True)

        self._current_tick_id: str | None = None
        self._current_tick_target: str | None = None
        self._current_tick_dry_run: bool = False
        self._current_tick_start_time: float | None = None
        self._current_tick_stages_checked: int = 0
        self._current_tick_logged_stage_ids: set[str] = set()
        self._current_tick_actions_executed: int = 0
        self._current_tick_failures: int = 0
        self._current_tick_mode: str | None = None

    @classmethod
    def from_config(cls, path: Path | str | None = None) -> "Pipeline":
        """Create a Pipeline from a JSON config file.

        :param path: Path to the JSON config file.
        :returns: A :class:`Pipeline` instance.
        """
        config = PipelineConfig.from_file(path)
        return cls(config)

    def _log(self, entry: dict[str, Any]) -> None:
        """Write a JSONL log entry with rotation."""
        if not self.log_file_path:
            return
        entry.setdefault("timestamp", datetime.datetime.now(datetime.timezone.utc).isoformat())
        try:
            with open(self.log_file_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
            self._rotate_log()
        except OSError:
            pass

    def _rotate_log(self) -> None:
        """Rotate the log file if it exceeds max_bytes."""
        if not self.log_file_path:
            return
        max_bytes = 10 * 1024 * 1024  # 10 MB
        max_backups = 5
        try:
            if self.log_file_path.stat().st_size < max_bytes:
                return
        except OSError:
            return
        # Shift backups: .N -> .N+1
        for i in range(max_backups - 1, 0, -1):
            src = Path(f"{self.log_file_path}.{i}")
            dst = Path(f"{self.log_file_path}.{i + 1}")
            try:
                if src.exists():
                    if dst.exists():
                        dst.unlink()
                    src.rename(dst)
            except OSError:
                pass
        # Rotate current file to .1
        backup = Path(f"{self.log_file_path}.1")
        try:
            if backup.exists():
                backup.unlink()
            self.log_file_path.rename(backup)
        except OSError:
            pass
        # Delete oldest backup beyond max_backups
        oldest = Path(f"{self.log_file_path}.{max_backups + 1}")
        try:
            if oldest.exists():
                oldest.unlink()
        except OSError:
            pass

    def _generate_tick_id(self) -> str:
        """Generate a unique tick ID: YYYYMMDD-HHMMSS-XXXXXX."""
        now = datetime.datetime.now(datetime.timezone.utc)
        suffix = "".join(random.choices(string.hexdigits.lower(), k=6))  # nosec B311 - log ID, not crypto
        return f"{now.strftime('%Y%m%d-%H%M%S')}-{suffix}"

    def _log_tick_start(self, target: str, dry_run: bool) -> None:
        """Log the start of a tick for a target."""
        self._current_tick_id = self._generate_tick_id()
        self._current_tick_target = target
        self._current_tick_dry_run = dry_run
        self._current_tick_start_time = time.monotonic()
        self._current_tick_stages_checked = 0
        self._current_tick_logged_stage_ids = set()
        self._current_tick_actions_executed = 0
        self._current_tick_failures = 0
        self._current_tick_mode = self._get_current_mode()
        self._log({
            "event": "tick_start",
            "tick_id": self._current_tick_id,
            "target": target,
            "dry_run": dry_run,
        })

    def _log_tick_end(self, result: TickResult) -> None:
        """Log the end of a tick for a target."""
        if not self._current_tick_id:
            return
        total_ms = 0
        if self._current_tick_start_time:
            total_ms = int((time.monotonic() - self._current_tick_start_time) * 1000)
        self._log({
            "event": "tick_end",
            "tick_id": self._current_tick_id,
            "target": self._current_tick_target or result.target,
            "total_duration_ms": total_ms,
            "stages_checked": self._current_tick_stages_checked,
            "actions_executed": self._current_tick_actions_executed,
            "failures": self._current_tick_failures,
            "final_status": result.status.value,
            "final_stage_id": result.stage_id,
        })
        self._current_tick_id = None
        self._current_tick_target = None
        self._current_tick_start_time = None

    def _log_stage(self, stage: Stage, result: str, duration_ms: int = 0,
                   stdout: str = "", stderr: str = "", action_command: str = "",
                   chained: bool = False) -> None:
        """Log a stage evaluation."""
        if not self._current_tick_id:
            return
        if stage.id not in self._current_tick_logged_stage_ids:
            self._current_tick_logged_stage_ids.add(stage.id)
            self._current_tick_stages_checked += 1
        entry = {
            "event": "stage",
            "tick_id": self._current_tick_id,
            "target": self._current_tick_target or "",
            "stage_id": stage.id,
            "stage_name": stage.name,
            "trigger_type": stage.trigger.type.value,
            "action_type": stage.action.type.value,
            "result": result,
            "duration_ms": duration_ms,
            "dry_run": self._current_tick_dry_run,
            "chained": chained,
        }
        if action_command:
            entry["action_command"] = scrub_secrets(action_command)
        if stdout:
            entry["stdout"] = scrub_secrets(stdout)
        if stderr:
            entry["stderr"] = scrub_secrets(stderr)
        if self._current_tick_mode:
            entry["mode"] = self._current_tick_mode
        self._log(entry)

    def tick(
        self,
        target: str | None = None,
        dry_run: bool = False,
        verbose: bool = False,
    ) -> TickResult:
        """Execute one tick of the pipeline.

        :param target: Limit to a single target. If None, picks first target with work.
        :param dry_run: Show planned action without executing.
        :param verbose: Verbose output.
        :returns: TickResult describing what happened.
        """
        # Determine targets with config
        try:
            target_objs = load_targets_with_config(self.config.targets)
        except Exception as e:  # noqa: BLE001
            result = TickResult(
                target=target or "*",
                stage_id=None,
                status=TickResultStatus.ACTION_FAILED,
                message=f"Unhandled {type(e).__name__}: {e}",
                stderr=traceback.format_exc(),
            )
            self._log_tick_start(target or "*", dry_run)
            self._log_tick_end(result)
            return result

        if target is None:
            targets = [t.name for t in target_objs]
            for name in targets:
                _validate_target_name(name)
            target_config_map = {t.name: t.config for t in target_objs}
        else:
            _validate_target_name(target)
            targets = [target]
            target_config_map = {target: {}}
            # Try to enrich config from registry
            for t in target_objs:
                if t.name == target:
                    target_config_map[target] = t.config
                    break

        # Acquire lock (skip in dry-run)
        self.lock.dry_run = dry_run
        if not self.lock.acquire():
            result = TickResult(
                target=target or "*",
                stage_id=None,
                status=TickResultStatus.LOCK_FAILED,
                message="Could not acquire lock",
            )
            self._log_tick_start(target or "*", dry_run)
            self._log_tick_end(result)
            return result

        try:
            return self._tick_inner(targets, target_config_map, dry_run, verbose)
        except PipelineTickError as e:
            result = TickResult(
                target=e.target,
                stage_id=None,
                status=TickResultStatus.ACTION_FAILED,
                message=f"Unhandled {type(e.original).__name__}: {e.original}",
                stderr=traceback.format_exc(),
            )
            self._log_tick_end(result)
            return result
        except Exception as e:  # noqa: BLE001
            result = TickResult(
                target=target or "*",
                stage_id=None,
                status=TickResultStatus.ACTION_FAILED,
                message=f"Unhandled {type(e).__name__}: {e}",
                stderr=traceback.format_exc(),
            )
            self._log_tick_end(result)
            return result
        finally:
            self.lock.release()

    def tick_all(
        self,
        dry_run: bool = False,
        verbose: bool = False,
    ) -> list[TickResult]:
        """Execute one tick per target (all targets with work).

        :param dry_run: Show planned actions without executing.
        :param verbose: Verbose output.
        :returns: List of :class:`TickResult`, one per target that had work.
        """
        try:
            target_objs = load_targets_with_config(self.config.targets)
        except Exception as e:  # noqa: BLE001
            result = TickResult(
                target="*",
                stage_id=None,
                status=TickResultStatus.ACTION_FAILED,
                message=f"Unhandled {type(e).__name__}: {e}",
                stderr=traceback.format_exc(),
            )
            self._log_tick_start("*", dry_run)
            self._log_tick_end(result)
            return [result]
        targets = [t.name for t in target_objs]
        for name in targets:
            _validate_target_name(name)
        target_config_map = {t.name: t.config for t in target_objs}

        self.lock.dry_run = dry_run
        if not self.lock.acquire():
            result = TickResult(
                target="*",
                stage_id=None,
                status=TickResultStatus.LOCK_FAILED,
                message="Could not acquire lock",
            )
            self._log_tick_start("*", dry_run)
            self._log_tick_end(result)
            return [result]

        try:
            results = []
            for t in targets:
                try:
                    result = self._tick_single(t, target_config_map.get(t, {}), dry_run, verbose)
                    if result.status != TickResultStatus.NO_WORK:
                        results.append(result)
                except Exception as e:  # noqa: BLE001
                    result = TickResult(
                        target=t,
                        stage_id=None,
                        status=TickResultStatus.ACTION_FAILED,
                        message=f"Unhandled {type(e).__name__}: {e}",
                        stderr=traceback.format_exc(),
                    )
                    self._log_tick_end(result)
                    results.append(result)
            return results
        finally:
            self.lock.release()

    def _tick_inner(
        self,
        targets: list[str],
        target_config_map: dict[str, dict[str, Any]],
        dry_run: bool,
        verbose: bool,
    ) -> TickResult:
        """Inner tick logic after lock is acquired.

        :param targets: List of target names.
        :param target_config_map: Mapping of target name to config dict.
        :param dry_run: Whether this is a dry run.
        :param verbose: Whether verbose output is enabled.
        :returns: TickResult for the selected target.
        """
        # Check config_file enabled toggle
        if self.config_file:
            toggle_path = self.config_file
            if toggle_path.exists():
                try:
                    toggle_data = json.loads(toggle_path.read_text())
                    if toggle_data.get("enabled") is False:
                        result = TickResult(
                            target="*",
                            stage_id=None,
                            status=TickResultStatus.DISABLED,
                            message="Pipeline disabled by config_file",
                        )
                        self._log_tick_start("*", dry_run)
                        self._log_tick_end(result)
                        return result
                except (json.JSONDecodeError, OSError):
                    pass  # Treat unreadable config as enabled

        if not targets:
            result = TickResult(
                target="*",
                stage_id=None,
                status=TickResultStatus.NO_WORK,
                message="No targets configured",
            )
            self._log_tick_start("*", dry_run)
            self._log_tick_end(result)
            return result

        # If multiple targets, pick the first one with work
        if len(targets) > 1:
            current_mode = self._get_current_mode()
            active_stages = []
            for stage in self.config.stages:
                if not stage.enabled:
                    continue
                if stage.modes and (current_mode is None or current_mode not in stage.modes):
                    continue
                active_stages.append(stage)
            state = PipelineState(workspace_dir=self.workspace_dir, stages=active_stages, target_lock=self.config.target_lock)
            state.derive(
                targets,
                target_configs=target_config_map,
                cleanup_orphans=not dry_run,
                marker_context_hook=self._marker_context_hook(),
            )
            target = state.get_target_with_work(targets)
            if target is None:
                result = TickResult(
                    target="*",
                    stage_id=None,
                    status=TickResultStatus.NO_WORK,
                    message="No targets with pending work",
                )
                self._log_tick_start("*", dry_run)
                self._log_tick_end(result)
                return result
        else:
            target = targets[0]

        try:
            return self._tick_single(target, target_config_map.get(target, {}), dry_run, verbose)
        except Exception as e:
            raise PipelineTickError(target, e) from e

    def _tick_single(
        self,
        target: str,
        target_config: dict[str, Any],
        dry_run: bool,
        verbose: bool,
    ) -> TickResult:
        """Execute a tick for a single target, with pre/post hooks.

        :param target: Target name.
        :param target_config: Per-target configuration dict.
        :param dry_run: Whether this is a dry run.
        :param verbose: Whether verbose output is enabled.
        :returns: TickResult for the target.
        """
        _validate_target_name(target)
        target_dir = self.workspace_dir / target
        target_dir.mkdir(parents=True, exist_ok=True)

        hook_context = {
            "target": target,
            "target_dir": str(target_dir),
            "workspace_dir": str(self.workspace_dir),
            "target_config": target_config,
            "stage_id": None,
            "mode_file": str(self.mode_file) if self.mode_file else None,
            "queue_dir": self._configured_queue_dir(),
        }

        # Pre-tick hook
        if self.config.pre_tick:
            hook_fn = resolve_custom_callable(self.config.pre_tick.callable)
            proceed = hook_fn(hook_context)
            if proceed is False:
                result = TickResult(
                    target=target,
                    stage_id=None,
                    status=TickResultStatus.NO_WORK,
                    message="Tick skipped by pre_tick hook",
                )
                self._log_tick_start(target, dry_run)
                self._log_tick_end(result)
                return result

        result = self._tick_single_inner(target, target_config, dry_run, verbose)

        # Post-tick hook
        if self.config.post_tick:
            hook_context["stage_id"] = result.stage_id
            hook_fn = resolve_custom_callable(self.config.post_tick.callable)
            hook_fn(hook_context, result)

        return result

    def _get_current_mode(self) -> str | None:
        """Read the current mode from mode_file.

        :returns: Current mode string, or None if no mode_file or unreadable.
        """
        if not self.mode_file:
            return None
        mode_path = self.mode_file
        if not mode_path.exists():
            return None
        try:
            data = json.loads(mode_path.read_text())
            return data.get("mode")
        except (json.JSONDecodeError, OSError):
            return None

    def _configured_queue_dir(self) -> str | None:
        """Return the queue directory configured for the action handler.

        Hooks (e.g. a global queue-empty gate) need to know which queue the
        stages write to. The value is read from the pipeline's
        ``action_handler`` config so it always matches the handler the stages
        actually use.

        :returns: The configured queue directory, or None when unset.
        """
        handler_config = self.config.action_handler
        if handler_config is None:
            return None
        queue_dir = handler_config.params.get("queue_dir")
        if not queue_dir:
            return None
        return str(queue_dir)

    def _marker_context_hook(self) -> Any:
        """Resolve the configured ``marker_context`` hook callable.

        The hook lets a plugin contribute extra template variables to marker
        paths (for example the id of the record it is currently working on)
        without the pipeline knowing anything about that domain. The resolved
        callable is cached on the instance so repeated marker context builds
        do not re-import the module.

        :returns: The hook callable, or None when no hook is configured.
        """
        if self._marker_context_hook_cached is not _UNSET:
            return self._marker_context_hook_cached
        hook_config = self.config.marker_context
        resolved = None
        if hook_config is not None:
            resolved = resolve_custom_callable(hook_config.callable)
        self._marker_context_hook_cached = resolved
        return resolved

    def _tick_single_inner(
        self,
        target: str,
        target_config: dict[str, Any],
        dry_run: bool,
        verbose: bool,
    ) -> TickResult:
        """Execute a tick for a single target (without hooks).

        :param target: Target name.
        :param target_config: Per-target configuration dict.
        :param dry_run: Whether this is a dry run.
        :param verbose: Whether verbose output is enabled.
        :returns: TickResult for the target.
        """
        target_dir = self.workspace_dir / target
        target_dir.mkdir(parents=True, exist_ok=True)
        self._log_tick_start(target, dry_run)

        # Derive state
        current_mode = self._get_current_mode()
        active_stages = []
        for stage in self.config.stages:
            if not stage.enabled:
                continue
            if stage.modes and (current_mode is None or current_mode not in stage.modes):
                continue
            active_stages.append(stage)

        state = PipelineState(workspace_dir=self.workspace_dir, stages=active_stages, target_lock=self.config.target_lock)
        state.derive(
            [target],
            target_configs={target: target_config},
            cleanup_orphans=not dry_run,
            marker_context_hook=self._marker_context_hook(),
        )
        target_state = state.target_states.get(target)

        if target_state is None:
            result = TickResult(
                target=target,
                stage_id=None,
                status=TickResultStatus.NO_WORK,
                message="No state derived",
            )
            self._log_tick_end(result)
            return result

        # Check for rejection give-up (rejection_count >= max_rejections)
        for ss in target_state.stage_states.values():
            if ss.is_rejected and ss.stage.max_rejections > 0:
                marker_ctx = _build_marker_context(
                    target, target_dir, self.workspace_dir, target_config,
                    self._marker_context_hook(),
                )
                if ss.rejection_count >= ss.stage.max_rejections:
                    # Give up
                    if "give_up" in ss.stage.markers:
                        create_marker(ss.stage.markers["give_up"], target_dir, context=marker_ctx)
                    if "rejection" in ss.stage.markers:
                        delete_marker(ss.stage.markers["rejection"], target_dir, context=marker_ctx)
                    result = TickResult(
                        target=target,
                        stage_id=ss.stage.id,
                        status=TickResultStatus.GAVE_UP,
                        message=f"Stage {ss.stage.id} gave up after {ss.rejection_count} rejections",
                    )
                    self._log_stage(ss.stage, "gave_up")
                    self._log_tick_end(result)
                    return result
                else:
                    # Below max — only increment if the stage's trigger actually fires
                    # (i.e., the stage will actually be re-processed this tick)
                    trigger_context = {
                        "target": target,
                        "target_dir": str(target_dir),
                        "workspace_dir": str(self.workspace_dir),
                        "target_config": target_config,
                    }
                    if (
                        not ss.is_complete
                        and not ss.is_processing
                        and not ss.is_given_up
                        and evaluate_trigger(ss.stage.trigger, target_dir, context=trigger_context)
                    ):
                        # Increment rejection count and keep the marker so the count accumulates
                        if "rejection" in ss.stage.markers:
                            rej_spec = ss.stage.markers["rejection"]
                            if rej_spec.type == MarkerType.JSON:
                                _rej = read_marker(rej_spec, target_dir, context=marker_ctx)
                                rej_data = _rej if isinstance(_rej, dict) else {}
                                rej_data["rejection_count"] = ss.rejection_count + 1
                                create_marker(replace(rej_spec, content=rej_data), target_dir, context=marker_ctx)
                            else:
                                delete_marker(rej_spec, target_dir, context=marker_ctx)
                        ss.is_rejected = False  # Allow re-processing
                        ss._rejection_override = True  # Preserve this override across re-derivation

        # Check for stale processing markers and handle them
        # Skip stages that are already complete — a leftover processing marker
        # (e.g. agent finished and produced completion) should not trigger re-queue.
        for ss in target_state.stage_states.values():
            if ss.is_stale and ss.is_processing and not ss.is_complete:
                result = self._handle_stale(ss, target, target_dir, target_config, target_state, active_stages, dry_run, verbose)
                self._log_tick_end(result)
                return result

        # Find first actionable stage whose trigger condition is met
        trigger_context = {
            "target": target,
            "target_dir": str(target_dir),
            "workspace_dir": str(self.workspace_dir),
            "target_config": target_config,
        }
        stage_state: StageState | None = None
        # If target_lock is enabled, no stage is actionable while any stage is actively processing.
        # Stale-only processing markers don't block (stale handler already ran above).
        if not (self.config.target_lock and target_state.has_active_processing):
            for stage in active_stages:
                candidate: StageState | None = target_state.stage_states.get(stage.id)
                if candidate is None:
                    self._log_stage(stage, "no_state")
                    continue
                if not candidate.is_actionable:
                    if candidate.is_complete:
                        self._log_stage(stage, "complete")
                    elif candidate.is_processing:
                        self._log_stage(stage, "processing")
                    elif candidate.is_given_up:
                        self._log_stage(stage, "given_up")
                    else:
                        self._log_stage(stage, "blocked")
                    continue
                if evaluate_trigger(stage.trigger, target_dir, context={**trigger_context, "stage": stage}):
                    stage_state = candidate
                    self._log_stage(stage, "trigger_fired")
                    break
                else:
                    self._log_stage(stage, "skipped")
        else:
            for stage in active_stages:
                candidate = target_state.stage_states.get(stage.id)
                if candidate is None:
                    self._log_stage(stage, "no_state")
                    continue
                if candidate.is_complete:
                    self._log_stage(stage, "complete")
                elif candidate.is_processing:
                    self._log_stage(stage, "processing")
                elif candidate.is_given_up:
                    self._log_stage(stage, "given_up")
                else:
                    self._log_stage(stage, "blocked")
        if stage_state is None:
            result = TickResult(
                target=target,
                stage_id=None,
                status=TickResultStatus.NO_WORK,
                message="All stages complete or blocked",
            )
            self._log_tick_end(result)
            return result

        # Dry run
        if dry_run:
            result = TickResult(
                target=target,
                stage_id=stage_state.stage.id,
                status=TickResultStatus.DRY_RUN,
                message=f"Would execute {stage_state.stage.name}",
            )
            self._log_stage(stage_state.stage, "dry_run")
            self._log_tick_end(result)
            return result

        # Create processing marker for async actions (queue_agent)
        stage = stage_state.stage
        marker_ctx = _build_marker_context(
            target, target_dir, self.workspace_dir, target_config,
            self._marker_context_hook(),
        )
        if stage.action.type == ActionType.QUEUE_AGENT and "processing" in stage.markers:
            # Preserve retry count if re-queueing
            retry_count = 0
            if isinstance(stage_state.processing_data, dict) and "retry_count" in stage_state.processing_data:
                retry_count = stage_state.processing_data["retry_count"]
            processing_spec = replace(stage.markers["processing"], content={
                **stage.markers["processing"].content,
                "retry_count": retry_count,
            })
            create_marker(processing_spec, target_dir, context=marker_ctx)

        # Execute action
        ctx = TickContext(
            target=target,
            workspace_dir=self.workspace_dir,
            dry_run=dry_run,
            verbose=verbose,
            target_config=target_config,
            pipeline=self,
            handlers=self._handlers,
        )
        start_time = time.monotonic()
        action_result = execute_action(stage.action, ctx)
        duration_ms = int((time.monotonic() - start_time) * 1000)

        if action_result.success:
            self._current_tick_actions_executed += 1
            self._log_stage(stage, "action_executed", duration_ms=duration_ms,
                            stdout=action_result.stdout, stderr=action_result.stderr,
                            action_command=action_result.command)
        else:
            self._current_tick_failures += 1
            self._log_stage(stage, "action_failed", duration_ms=duration_ms,
                            stdout=action_result.stdout, stderr=action_result.stderr,
                            action_command=action_result.command)

        # Update processing marker with result data (for stale detection and tracking)
        if stage.action.type == ActionType.QUEUE_AGENT and "processing" in stage.markers and action_result.success and action_result.data:
            processing_spec = replace(stage.markers["processing"], content={
                **stage.markers["processing"].content,
                "retry_count": retry_count,
                **action_result.data,
            })
            create_marker(processing_spec, target_dir, context=marker_ctx)

        if not action_result.success:
            # Clean up processing marker on failure
            if stage.action.type == ActionType.QUEUE_AGENT and "processing" in stage.markers:
                delete_marker(stage.markers["processing"], target_dir, context=marker_ctx)
            # Run on_fail if configured
            if stage.on_fail:
                fail_ctx = TickContext(
                    target=target,
                    workspace_dir=self.workspace_dir,
                    dry_run=dry_run,
                    verbose=verbose,
                    target_config=target_config,
                    pipeline=self,
                    handlers=self._handlers,
                )
                execute_action(stage.on_fail, fail_ctx)
            detail: str | None = scrub_secrets(action_result.stderr or action_result.stdout)
            result_tick = TickResult(
                target=target,
                stage_id=stage.id,
                status=TickResultStatus.ACTION_FAILED,
                message=f"Action failed: {detail}",
                stdout=scrub_secrets(action_result.stdout),
                stderr=scrub_secrets(action_result.stderr),
            )
            self._log_tick_end(result_tick)
            return result_tick

        # Create produced markers
        for marker_spec in stage.action.produces:
            create_marker(marker_spec, target_dir, context=marker_ctx)

        # Create completion marker for sync actions (command, subprocess, custom)
        # Skip if the marker is a symlink with no target — the action created it
        # (e.g. run_diagnostic creates the symlink as part of its work).
        # Skip when the action reported it did no work (see _handle_stale).
        if (
            stage.action.type != ActionType.QUEUE_AGENT
            and "completion" in stage.markers
            and not action_result.data.get("async", False)
            and not action_result.data.get("skipped", False)
            and not (
                stage.markers["completion"].type == MarkerType.SYMLINK
                and stage.markers["completion"].target is None
                and marker_exists(stage.markers["completion"], target_dir, context=marker_ctx)
            )
        ):
            create_marker(stage.markers["completion"], target_dir, context=marker_ctx)
            # Clear rejection marker only when the work is actually completed
            if "rejection" in stage.markers:
                delete_marker(stage.markers["rejection"], target_dir, context=marker_ctx)

        # Create processing marker for async custom actions (non-chained)
        if (
            stage.action.type == ActionType.CUSTOM
            and "processing" in stage.markers
            and action_result.success
            and action_result.data.get("async", False)
        ):
            processing_spec = replace(stage.markers["processing"], content={
                **stage.markers["processing"].content,
                "retry_count": 0,
                **action_result.data,
            })
            create_marker(processing_spec, target_dir, context=marker_ctx)

        # Invalidate markers from other stages
        for inv_spec in stage.invalidates:
            delete_marker(inv_spec, target_dir, context=marker_ctx)

        _re_derive_after_invalidation(target_state, stage, target_dir, marker_ctx)

        # Handle chaining
        chained: list[str] = []
        if (
            stage.chain
            and stage.action.type != ActionType.QUEUE_AGENT
            and not action_result.data.get("async", False)
        ):
            chained_result = self._try_chain(target, target_dir, target_config, target_state, active_stages, dry_run, verbose, stage)
            if chained_result:
                final_stage_id, chained, failed_stage_id, failed_result = chained_result
                if failed_stage_id is not None:
                    detail = scrub_secrets(failed_result.stderr or failed_result.stdout) if failed_result else None
                    result_tick = TickResult(
                        target=target,
                        stage_id=failed_stage_id,
                        status=TickResultStatus.ACTION_FAILED,
                        message=f"Chained stage {failed_stage_id} failed: {detail}" if detail else f"Chained stage {failed_stage_id} failed",
                        stdout=scrub_secrets(failed_result.stdout) if failed_result else "",
                        stderr=scrub_secrets(failed_result.stderr) if failed_result else "",
                        chained_stages=chained,
                        failed_chained_stages=[failed_stage_id],
                    )
                    self._log_tick_end(result_tick)
                    return result_tick
                result_tick = TickResult(
                    target=target,
                    stage_id=final_stage_id,
                    status=TickResultStatus.ACTION_EXECUTED,
                    message="Chained through stages",
                    chained_stages=chained,
                )
                self._log_tick_end(result_tick)
                return result_tick

        result_tick = TickResult(
            target=target,
            stage_id=stage.id,
            status=TickResultStatus.ACTION_EXECUTED,
            message=f"Executed {stage.name}",
            stdout=action_result.stdout,
            chained_stages=chained,
        )
        self._log_tick_end(result_tick)
        return result_tick

    def _try_chain(
        self,
        target: str,
        target_dir: Path,
        target_config: dict[str, Any],
        target_state: TargetState,
        active_stages: list[Stage],
        dry_run: bool,
        verbose: bool,
        completed_stage: Stage,
    ) -> tuple[str, list[str], str | None, Any | None] | None:
        """Attempt to chain to the next stage in the same tick.

        Re-evaluates from the top of the stage list after each mechanical stage
        completes, matching the original pipeline's behavior of calling
        plan_next_action() in a loop. Skips stages whose trigger doesn't fire
        (continues to next stage) and stops when a non-mechanical stage fires.

        :param target: Target name.
        :param target_dir: Target directory path.
        :param target_config: Per-target configuration dict.
        :param active_stages: Mode-filtered list of active stages.
        :param dry_run: Whether this is a dry run.
        :param verbose: Whether verbose output is enabled.
        :param completed_stage: The stage that just completed.
        :returns: Tuple of (final_stage_id, list_of_chained_stage_ids,
            failed_stage_id, failed_result), or None if nothing chained.
        """
        chained: list[str] = []
        current_stage = completed_stage
        executed_ids: set[str] = {completed_stage.id}

        _MAX_CHAIN = 100  # safety cap
        for _ in range(_MAX_CHAIN):
            # Re-evaluate from the top of the stage list
            next_stage: Stage | None = None
            for stage in active_stages:
                if stage.id in executed_ids:
                    continue
                # Skip stages that are not actionable (complete, processing,
                # or given up) — same check as the normal detector chain.
                candidate_state = target_state.stage_states.get(stage.id)
                if candidate_state is not None and not candidate_state.is_actionable:
                    continue
                trigger_context = {
                    "target": target,
                    "target_dir": str(target_dir),
                    "workspace_dir": str(self.workspace_dir),
                    "target_config": target_config,
                    "stage": stage,
                }
                if not evaluate_trigger(stage.trigger, target_dir, context=trigger_context):
                    continue
                next_stage = stage
                break

            if next_stage is None:
                break

            # Only chain mechanical (non-queue_agent) actions
            if next_stage.action.type == ActionType.QUEUE_AGENT:
                break

            ctx = TickContext(
                target=target,
                workspace_dir=self.workspace_dir,
                dry_run=dry_run,
                verbose=verbose,
                target_config=target_config,
                pipeline=self,
                handlers=self._handlers,
            )
            start_time = time.monotonic()
            result = execute_action(next_stage.action, ctx)
            duration_ms = int((time.monotonic() - start_time) * 1000)

            if not result.success:
                self._current_tick_failures += 1
                self._log_stage(next_stage, "action_failed", duration_ms=duration_ms,
                                stdout=result.stdout, stderr=result.stderr,
                                action_command=result.command, chained=True)
                if next_stage.on_fail:
                    fail_ctx = TickContext(
                        target=target,
                        workspace_dir=self.workspace_dir,
                        dry_run=dry_run,
                        verbose=verbose,
                        target_config=target_config,
                        pipeline=self,
                        handlers=self._handlers,
                    )
                    fail_result = execute_action(next_stage.on_fail, fail_ctx)
                    if not fail_result.success:
                        on_fail_err = fail_result.stderr or fail_result.stdout
                        result.stderr = (result.stderr + "\n[on_fail] " + on_fail_err).strip() if on_fail_err else result.stderr
                return (current_stage.id, chained, next_stage.id, result)

            self._current_tick_actions_executed += 1
            self._log_stage(next_stage, "action_executed", duration_ms=duration_ms,
                            stdout=result.stdout, stderr=result.stderr,
                            action_command=result.command, chained=True)

            marker_ctx = _build_marker_context(
                target, target_dir, self.workspace_dir, target_config,
                self._marker_context_hook(),
            )

            # Create produced markers
            for marker_spec in next_stage.action.produces:
                create_marker(marker_spec, target_dir, context=marker_ctx)

            # Create completion marker
            # Skip if the marker is a symlink with no target — the action created it.
            # Skip when the action reported it did no work (see _handle_stale).
            if (
                "completion" in next_stage.markers
                and not result.data.get("async", False)
                and not result.data.get("skipped", False)
                and not (
                    next_stage.markers["completion"].type == MarkerType.SYMLINK
                    and next_stage.markers["completion"].target is None
                    and marker_exists(next_stage.markers["completion"], target_dir, context=marker_ctx)
                )
            ):
                create_marker(next_stage.markers["completion"], target_dir, context=marker_ctx)
                # Clear rejection marker only when the work is actually completed
                if "rejection" in next_stage.markers:
                    delete_marker(next_stage.markers["rejection"], target_dir, context=marker_ctx)

            # Create processing marker for async chained stages
            if result.data.get("async", False) and "processing" in next_stage.markers:
                processing_spec = replace(next_stage.markers["processing"], content={
                    **next_stage.markers["processing"].content,
                    "retry_count": 0,
                    **result.data,
                })
                create_marker(processing_spec, target_dir, context=marker_ctx)

            # Invalidate markers from other stages
            for inv_spec in next_stage.invalidates:
                delete_marker(inv_spec, target_dir, context=marker_ctx)

            _re_derive_after_invalidation(target_state, next_stage, target_dir, marker_ctx)

            chained.append(next_stage.id)
            executed_ids.add(next_stage.id)
            current_stage = next_stage

            # Stop chaining if this stage doesn't allow further chaining
            if not next_stage.chain:
                break

            # Stop if the action was async (agent queued)
            if result.data.get("async", False):
                break

        if chained:
            return (current_stage.id, chained, None, None)
        return None

    def _handle_stale(
        self,
        stage_state: StageState,
        target: str,
        target_dir: Path,
        target_config: dict[str, Any],
        target_state: TargetState,
        active_stages: list[Stage],
        dry_run: bool,
        verbose: bool,
    ) -> TickResult:
        """Handle a stale processing marker.

        :param stage_state: State of the stale stage.
        :param target: Target name.
        :param target_dir: Target directory path.
        :param target_config: Per-target configuration dict.
        :param target_state: State of the target being processed.
        :param active_stages: Mode-filtered list of active stages.
        :param dry_run: Whether this is a dry run.
        :param verbose: Whether verbose output is enabled.
        :returns: TickResult — either GAVE_UP, DRY_RUN, ACTION_EXECUTED, or
            ACTION_FAILED.
        """
        stage = stage_state.stage
        retry_count = stage_state.retry_count

        if dry_run:
            if stage.action.type not in (ActionType.QUEUE_AGENT, ActionType.CUSTOM):
                message = f"Would give up on stale stage {stage.id} (sync action with processing marker)"
                self._log_stage(stage, "would_give_up")
            elif retry_count >= stage.max_retries:
                message = f"Would give up on stale stage {stage.id} (retry {retry_count} >= max {stage.max_retries})"
                self._log_stage(stage, "would_give_up")
            else:
                message = f"Would re-queue stale stage {stage.id} (retry {retry_count + 1})"
                self._log_stage(stage, "would_requeue")
            return TickResult(
                target=target,
                stage_id=stage.id,
                status=TickResultStatus.DRY_RUN,
                message=message,
            )

        # Clean up stale marker
        marker_ctx = _build_marker_context(
            target, target_dir, self.workspace_dir, target_config,
            self._marker_context_hook(),
        )
        if "processing" in stage.markers:
            delete_marker(stage.markers["processing"], target_dir, context=marker_ctx)

        # Sync actions (COMMAND, SUBPROCESS, HTTP_REQUEST) should never have
        # processing markers in the normal path. If one exists (e.g., from a
        # previous bug, manual intervention, or a custom action that created one),
        # the action may have already been executed. Do NOT re-execute it - that
        # could cause duplicate side effects. Instead, clean up and give up.
        if stage.action.type not in (ActionType.QUEUE_AGENT, ActionType.CUSTOM):
            if "give_up" in stage.markers:
                create_marker(stage.markers["give_up"], target_dir, context=marker_ctx)
            self._log_stage(stage, "gave_up")
            return TickResult(
                target=target,
                stage_id=stage.id,
                status=TickResultStatus.GAVE_UP,
                message=f"Stage {stage.id} gave up: sync action with stale processing marker",
            )

        if retry_count >= stage.max_retries:
            # Give up
            if "give_up" in stage.markers:
                create_marker(stage.markers["give_up"], target_dir, context=marker_ctx)
            self._log_stage(stage, "gave_up")
            return TickResult(
                target=target,
                stage_id=stage.id,
                status=TickResultStatus.GAVE_UP,
                message=f"Stage {stage.id} gave up after {retry_count} retries",
            )

        # Create new processing marker with incremented retry count
        if "processing" in stage.markers:
            processing_spec = replace(stage.markers["processing"], content={
                **stage.markers["processing"].content,
                "retry_count": retry_count + 1,
            })
            create_marker(processing_spec, target_dir, context=marker_ctx)

        # Re-execute the action
        ctx = TickContext(
            target=target,
            workspace_dir=self.workspace_dir,
            dry_run=dry_run,
            verbose=verbose,
            target_config=target_config,
            retry_count=retry_count + 1,
            retry_data=stage_state.processing_data,
            pipeline=self,
            handlers=self._handlers,
        )
        start_time = time.monotonic()
        action_result = execute_action(stage.action, ctx)
        duration_ms = int((time.monotonic() - start_time) * 1000)

        if action_result.success:
            self._current_tick_actions_executed += 1
            self._log_stage(stage, "action_executed", duration_ms=duration_ms,
                            stdout=action_result.stdout, stderr=action_result.stderr,
                            action_command=action_result.command)
        else:
            self._current_tick_failures += 1
            self._log_stage(stage, "action_failed", duration_ms=duration_ms,
                            stdout=action_result.stdout, stderr=action_result.stderr,
                            action_command=action_result.command)

        if not action_result.success:
            # Clean up processing marker on failure
            if "processing" in stage.markers:
                delete_marker(stage.markers["processing"], target_dir, context=marker_ctx)
            # Run on_fail if configured
            if stage.on_fail:
                fail_ctx = TickContext(
                    target=target,
                    workspace_dir=self.workspace_dir,
                    dry_run=dry_run,
                    verbose=verbose,
                    target_config=target_config,
                    pipeline=self,
                    handlers=self._handlers,
                )
                execute_action(stage.on_fail, fail_ctx)
            return TickResult(
                target=target,
                stage_id=stage.id,
                status=TickResultStatus.ACTION_FAILED,
                message=f"Action failed: {scrub_secrets(action_result.stderr or action_result.stdout)}",
                stdout=scrub_secrets(action_result.stdout),
                stderr=scrub_secrets(action_result.stderr),
            )

        # Update processing marker with result data, or delete it for sync actions
        if action_result.success and "processing" in stage.markers:
            is_async = (
                stage.action.type == ActionType.QUEUE_AGENT
                or (stage.action.type == ActionType.CUSTOM and action_result.data.get("async", False))
            )
            if is_async:
                # NOTE: _handle_stale only runs for a *re-queue* of an already
                # dispatched (stale) stage; the initial dispatch that sets
                # retry_count to 0 lives in _tick_single_inner. The counter must
                # therefore always advance here for both QUEUE_AGENT and async
                # CUSTOM actions -- otherwise max_retries is never reached and
                # the stage is re-queued forever.
                new_retry_count = retry_count + 1
                processing_spec = replace(stage.markers["processing"], content={
                    **stage.markers["processing"].content,
                    "retry_count": new_retry_count,
                    **action_result.data,
                })
                create_marker(processing_spec, target_dir, context=marker_ctx)
            else:
                # Sync actions never have processing markers in the normal path.
                # Delete the leftover processing marker after successful re-execution.
                delete_marker(stage.markers["processing"], target_dir, context=marker_ctx)

        # Create produced markers
        for marker_spec in stage.action.produces:
            create_marker(marker_spec, target_dir, context=marker_ctx)

        # Create completion marker for sync actions (command, subprocess, custom)
        # Skip if the marker is a symlink with no target — the action created it
        # (e.g. run_diagnostic creates the symlink as part of its work).
        # Skip when the action reported it did no work: a skipped action must not
        # mark the stage complete, or a stage that correctly declines to run
        # (e.g. the VNN publisher finding the story needs no publishing) would
        # still have its completion marker touched into existence.
        if (
            stage.action.type != ActionType.QUEUE_AGENT
            and "completion" in stage.markers
            and not action_result.data.get("async", False)
            and not action_result.data.get("skipped", False)
            and not (
                stage.markers["completion"].type == MarkerType.SYMLINK
                and stage.markers["completion"].target is None
                and marker_exists(stage.markers["completion"], target_dir, context=marker_ctx)
            )
        ):
            create_marker(stage.markers["completion"], target_dir, context=marker_ctx)
            # Clear rejection marker only when the work is actually completed
            if "rejection" in stage.markers:
                delete_marker(stage.markers["rejection"], target_dir, context=marker_ctx)

        # Invalidate markers from other stages
        for inv_spec in stage.invalidates:
            delete_marker(inv_spec, target_dir, context=marker_ctx)

        _re_derive_after_invalidation(target_state, stage, target_dir, marker_ctx)

        # Handle chaining
        chained: list[str] = []
        if (
            stage.chain
            and stage.action.type != ActionType.QUEUE_AGENT
            and not action_result.data.get("async", False)
        ):
            chained_result = self._try_chain(target, target_dir, target_config, target_state, active_stages, dry_run, verbose, stage)
            if chained_result:
                final_stage_id, chained, failed_stage_id, failed_result = chained_result
                if failed_stage_id is not None:
                    detail = scrub_secrets(failed_result.stderr or failed_result.stdout) if failed_result else None
                    return TickResult(
                        target=target,
                        stage_id=failed_stage_id,
                        status=TickResultStatus.ACTION_FAILED,
                        message=f"Chained stage {failed_stage_id} failed: {detail}" if detail else f"Chained stage {failed_stage_id} failed",
                        stdout=scrub_secrets(failed_result.stdout) if failed_result else "",
                        stderr=scrub_secrets(failed_result.stderr) if failed_result else "",
                        chained_stages=chained,
                        failed_chained_stages=[failed_stage_id],
                    )
                return TickResult(
                    target=target,
                    stage_id=final_stage_id,
                    status=TickResultStatus.ACTION_EXECUTED,
                    message="Chained through stages",
                    chained_stages=chained,
                )

        return TickResult(
            target=target,
            stage_id=stage.id,
            status=TickResultStatus.ACTION_EXECUTED,
            message=f"Re-queued stale stage (retry {retry_count + 1})",
            stdout=action_result.stdout,
            chained_stages=chained,
        )

    def status(self, targets: list[str] | None = None) -> dict[str, Any]:
        """Get pipeline state snapshot without executing actions.

        :param targets: Optional list of target names to check. If None, checks all.
        :returns: Dict mapping target names to stage state dicts.
        """
        if targets is not None:
            for name in targets:
                _validate_target_name(name)

        # Resolve per-target config so flattened template vars (e.g. {slug})
        # resolve exactly like they do on a tick. The registry is loaded exactly
        # once; if it cannot be loaded (missing file, missing key, or malformed
        # JSON), a warning is printed to stderr and status degrades to a safe
        # snapshot (an empty target list / config map).
        target_configs: dict[str, dict[str, Any]] = {}
        target_names: list[str] = list(targets) if targets is not None else []
        try:
            registry_targets = load_targets_with_config(self.config.targets)
        except (OSError, KeyError, ValueError) as e:
            print(f"Warning: could not load target registry: {e}", file=sys.stderr)
            logger.warning("Could not load target registry %r: %s", self.config.targets, e)
            registry_targets = []
        for t in registry_targets:
            target_configs[t.name] = t.config
        if targets is None:
            target_names = [t.name for t in registry_targets]
            for name in target_names:
                _validate_target_name(name)

        current_mode = self._get_current_mode()
        active_stages = []
        for stage in self.config.stages:
            if not stage.enabled:
                continue
            if stage.modes and (current_mode is None or current_mode not in stage.modes):
                continue
            active_stages.append(stage)

        state = PipelineState(workspace_dir=self.workspace_dir, stages=active_stages)
        # Status is a read-only snapshot and must not mutate processing markers.
        state.derive(
            target_names,
            target_configs=target_configs,
            cleanup_orphans=False,
            marker_context_hook=self._marker_context_hook(),
        )

        result = {}
        for target, ts in state.target_states.items():
            stages = {}
            for stage_id, ss in ts.stage_states.items():
                stages[stage_id] = {
                    "complete": ss.is_complete,
                    "processing": ss.is_processing,
                    "given_up": ss.is_given_up,
                    "stale": ss.is_stale,
                    "retry_count": ss.retry_count,
                }
            result[target] = stages
        return result

    def _resolve_target_config(self, target: str) -> dict[str, Any]:
        """Resolve a target's per-target config dict from the registry.

        :param target: Target name to resolve.
        :returns: The matching target's config dict, or ``{}`` if the target is
            not found or the registry cannot be loaded.
        """
        try:
            targets = load_targets_with_config(self.config.targets)
        except (OSError, KeyError, ValueError) as e:
            logger.warning("Could not load target registry %r: %s", self.config.targets, e)
            return {}
        for t in targets:
            if t.name == target:
                return t.config
        return {}

    def run_init(
        self,
        target: str,
        force: bool = False,
        dry_run: bool = False,
        verbose: bool = False,
    ) -> TickResult:
        """Run the pipeline's configured init action for a target.

        This is the manual "kick off" / "reset and restart" entry point used by
        the CLI (``--init`` / ``--reinit``) and the dashboard. It runs the
        ``init`` action configured on the pipeline (see
        :class:`cronpypeline.config.InitConfig`), passing ``force`` through the
        tick context so the action can reset the target before re-initializing.

        :param target: Target name to initialize.
        :param force: When True, request a full reset. The init action decides
            how to reset (e.g. delete the repo dir, clean task dirs, clear
            markers) — the flag is exposed on the tick context as ``force``.
        :param dry_run: Show the planned action without executing it.
        :param verbose: Verbose output.
        :returns: TickResult describing what happened.
        """
        _validate_target_name(target)

        if self.config.init is None:
            return TickResult(
                target=target,
                stage_id=None,
                status=TickResultStatus.ACTION_FAILED,
                message="No init action configured for this pipeline",
            )

        target_config = self._resolve_target_config(target)

        self.lock.dry_run = dry_run
        if not self.lock.acquire():
            return TickResult(
                target=target,
                stage_id=None,
                status=TickResultStatus.LOCK_FAILED,
                message="Could not acquire lock",
            )

        try:
            ctx = TickContext(
                target=target,
                workspace_dir=self.workspace_dir,
                dry_run=dry_run,
                verbose=verbose,
                target_config=target_config,
                pipeline=self,
                handlers=self._handlers,
                force=force,
            )
            action_result = execute_action(self.config.init.action, ctx)
        finally:
            self.lock.release()

        if action_result.success:
            status = TickResultStatus.DRY_RUN if dry_run else TickResultStatus.ACTION_EXECUTED
            message = "Would run init action" if dry_run else "Init action executed"
        else:
            status = TickResultStatus.ACTION_FAILED
            message = "Init action failed"

        return TickResult(
            target=target,
            stage_id=None,
            status=status,
            message=message,
            stdout=scrub_secrets(action_result.stdout),
            stderr=scrub_secrets(action_result.stderr),
        )
