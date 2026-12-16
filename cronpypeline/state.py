"""PipelineState — filesystem-derived state for all targets and stages.

State is derived fresh on each tick from the filesystem. No in-memory state
persists between ticks. This makes the pipeline fully crash-safe.
"""

from dataclasses import dataclass
from dataclasses import field as dc_field
from pathlib import Path
from typing import Any

from cronpypeline.config import Stage
from cronpypeline.markers import (
    delete_marker,
    marker_age_seconds,
    marker_exists,
    read_marker,
)
from cronpypeline.template_safety import flatten_target_config
from cronpypeline.triggers import evaluate_trigger


@dataclass
class StageState:
    """Derived state for a single stage of a single target.

    :ivar stage: The :class:`Stage` this state belongs to.
    :ivar is_complete: Whether the completion marker exists.
    :ivar is_processing: Whether the processing marker exists.
    :ivar is_given_up: Whether the give-up marker exists.
    :ivar is_stale: Whether the processing marker is stale (timeout or queue file gone).
    :ivar retry_count: Number of retries so far (from processing marker).
    :ivar processing_data: Raw data from the processing marker, if present.
    :ivar processing_age_seconds: Age of the processing marker in seconds, or None when not processing or the marker has no readable mtime.
    :ivar rejection_count: Number of rejections so far (from rejection marker).
    :ivar is_rejected: Whether the rejection marker exists.
    """

    stage: Stage
    is_complete: bool = False
    is_processing: bool = False
    is_given_up: bool = False
    is_stale: bool = False
    retry_count: int = 0
    processing_data: dict[str, Any] | None = None
    processing_age_seconds: float | None = None
    rejection_count: int = 0
    is_rejected: bool = False
    _rejection_override: bool = dc_field(default=False, repr=False)

    def derive(self, base_dir: Path, context: dict[str, Any] | None = None) -> None:
        """Derive state from the filesystem.

        :param base_dir: Target directory to check markers in.
        :param context: Optional context dict for marker template substitution.
        """
        from pathlib import Path as _P

        markers = self.stage.markers
        ctx = context or {}

        # Reset per-derivation fields before recomputing so that values from a
        # previous cycle do not leak through when their marker has since been
        # removed. TargetState.derive() reuses StageState instances in place to
        # preserve the _rejection_override flag, so any field that is only
        # *set* (never cleared) below would otherwise go stale. is_rejected is
        # still recomputed from the rejection marker below unless the override
        # is set, so resetting it here is safe. The boolean completion /
        # processing / give-up flags are likewise reset so a removed marker
        # (or a stage whose marker role is absent) clears them instead of
        # leaking a stale True.
        self.is_complete = False
        self.is_processing = False
        self.is_given_up = False
        self.is_rejected = False
        self.rejection_count = 0
        self.retry_count = 0
        self.processing_data = None
        self.is_stale = False
        self.processing_age_seconds = None

        # Completion check
        if "completion" in markers:
            self.is_complete = marker_exists(markers["completion"], base_dir, context=ctx)

        # Give-up check
        if "give_up" in markers:
            self.is_given_up = marker_exists(markers["give_up"], base_dir, context=ctx)

        # Rejection check
        if "rejection" in markers:
            rej_exists = marker_exists(markers["rejection"], base_dir, context=ctx)
            if not self._rejection_override:
                self.is_rejected = rej_exists
            if rej_exists:
                rej_data = read_marker(markers["rejection"], base_dir, context=ctx)
                if isinstance(rej_data, dict) and "rejection_count" in rej_data:
                    self.rejection_count = rej_data["rejection_count"]

        # Processing check
        if "processing" in markers:
            self.is_processing = marker_exists(markers["processing"], base_dir, context=ctx)
            if self.is_processing:
                data = read_marker(markers["processing"], base_dir, context=ctx)
                self.processing_data = data if isinstance(data, dict) else None
                if isinstance(data, dict) and "retry_count" in data:
                    self.retry_count = data["retry_count"]

                # Compute the processing marker age once for all processing
                # stages so the web UI can display a live countdown even when
                # queue-file-based staleness is used (which does not otherwise
                # compute age).
                age = marker_age_seconds(markers["processing"], base_dir, context=ctx)
                self.processing_age_seconds = age

                # Age-based timeout always applies, even when queue_file is present.
                if age is not None:
                    self.is_stale = age >= self.stage.timeout_minutes * 60
                # Queue-file-based staleness: if queue_file is gone, agent finished
                # but didn't produce completion → immediately stale.
                # Exception: reminder files in the queue directory mean the agent
                # was cut off and is being restarted by the reminder system.
                if isinstance(data, dict) and "queue_file" in data and not _P(data["queue_file"]).exists():
                    queue_dir = _P(data["queue_file"]).parent
                    try:
                        has_reminder = queue_dir.exists() and any(
                            "_reminder_" in f.name for f in queue_dir.iterdir()
                        )
                    except OSError:
                        # An unreadable queue directory (or a race removing it between
                        # exists() and iterdir()) must not abort the whole tick. Treat
                        # the directory as having no reminder so the stage is marked
                        # stale and the stale handler can recover it.
                        has_reminder = False
                    self.is_stale = self.is_stale or not has_reminder
                # Completion-signal staleness: a recurring stage has no permanent
                # completion marker, so a leftover processing marker would look
                # like a running agent until the timeout expires. When the stage
                # declares a ``completion_signal`` artifact and that artifact is
                # newer than the processing marker, the agent already finished.
                if "completion_signal" in markers:
                    signal_age = marker_age_seconds(
                        markers["completion_signal"], base_dir, context=ctx
                    )
                    if signal_age is not None and age is not None and signal_age < age:
                        self.is_stale = True
            else:
                self.processing_age_seconds = None

    @property
    def is_actionable(self) -> bool:
        """Whether this stage can be acted upon (not complete, not processing, not given up).

        A stale processing marker does not block: the agent is gone, so the
        stage must stay actionable for the stale handler to re-queue or give up
        on it. Treating it as blocking would make the stage unreachable — the
        stale handler only runs for a stage that target selection picked.

        A rejected stage is actionable unless rejection tracking is enabled (max_rejections > 0).
        """
        if self.is_complete or self.is_given_up:
            return False
        if self.is_processing and not self.is_stale:
            return False
        # Rejection only blocks if rejection tracking is enabled
        return not (self.is_rejected and self.stage.max_rejections > 0)


@dataclass
class TargetState:
    """Derived state for all stages of a single target.

    :ivar target: Target name.
    :ivar stages: List of :class:`Stage` objects for this target.
    :ivar stage_states: Mapping of stage ID to :class:`StageState`.
    :ivar target_lock: Whether cross-stage target locking is enabled.
    """

    target: str
    stages: list[Stage]
    stage_states: dict[str, StageState] = dc_field(default_factory=dict)
    target_lock: bool = False
    target_dir: Path | None = None
    context: dict[str, Any] | None = None
    _orphan_cleanup_done: bool = dc_field(default=False, repr=False)

    def derive(
        self,
        base_dir: Path,
        context: dict[str, Any] | None = None,
        cleanup_orphans: bool = True,
    ) -> None:
        """Derive state for all stages.

        Updates existing StageState objects in-place when they already exist so
        that in-memory overrides (e.g. the rejection re-process flag) are
        preserved across re-derivation calls within the same tick.

        :param base_dir: Target directory to check markers in.
        :param context: Optional context dict for marker template substitution.
        :param cleanup_orphans: If True (default), orphaned processing markers
            are cleaned up after derivation. Read-only callers (e.g. the webui
            ``/api/status`` endpoint or ``Pipeline.status()``) must pass
            ``cleanup_orphans=False`` so derivation never mutates the
            filesystem.
        """
        self.target_dir = base_dir
        self.context = context
        for stage in self.stages:
            if not stage.enabled:
                continue
            ss = self.stage_states.get(stage.id)
            if ss is None:
                ss = StageState(stage=stage)
                self.stage_states[stage.id] = ss
            ss.derive(base_dir, context=context)

        if cleanup_orphans:
            self.cleanup_orphans()

    def cleanup_orphans(self) -> None:
        """Delete orphaned processing markers for completed stages.

        When a queue_agent action completes externally (the agent creates the
        completion marker), the pipeline-created processing marker is left
        behind. This orphans the target when target_lock is enabled
        (has_processing stays True forever). Delete the stale processing
        marker so downstream stages can proceed.

        This is an explicit mutation intended for the pipeline tick path only.
        Read-only callers must not invoke it, since it deletes processing
        markers from the filesystem.

        Only run once per TargetState instance — re-derivations (e.g. after
        invalidation) must not trigger cleanup, because a processing marker
        created by the current tick's action could belong to a different stage
        that shares the same marker name.
        """
        if self._orphan_cleanup_done:
            return
        target_dir = self.target_dir
        if target_dir is None:
            return
        for ss in self.stage_states.values():
            if ss.is_complete and ss.is_processing and "processing" in ss.stage.markers:
                delete_marker(ss.stage.markers["processing"], target_dir, context=self.context)
                ss.is_processing = False
        self._orphan_cleanup_done = True

    @property
    def has_processing(self) -> bool:
        """Whether any stage is currently processing."""
        return any(ss.is_processing for ss in self.stage_states.values())

    @property
    def has_active_processing(self) -> bool:
        """Whether any stage is processing and not stale.

        Stale processing markers indicate the agent is gone — they should
        not block target selection under target_lock, since the stale
        handler will re-queue or give up on the next tick.
        """
        return any(ss.is_processing and not ss.is_stale for ss in self.stage_states.values())

    @property
    def first_actionable_stage(self) -> StageState | None:
        """Return the first stage that can be acted upon, or None.

        If target_lock is enabled, no stage is actionable while any stage is
        actively processing. Stale-only processing markers do not block, which
        keeps this consistent with :attr:`first_stage_with_work`.
        """
        if self.target_lock and self.has_active_processing:
            return None
        for stage in self.stages:
            if not stage.enabled:
                continue
            ss = self.stage_states.get(stage.id)
            if ss and ss.is_actionable:
                return ss
        return None

    @property
    def first_stage_with_work(self) -> StageState | None:
        """Return the first stage whose trigger actually fires, or None.

        Like first_actionable_stage but also evaluates trigger conditions,
        so markerless stages whose triggers return False are correctly
        excluded.  Requires derive() to have been called (which stores
        target_dir and context).
        """
        if self.target_lock and self.has_active_processing:
            return None
        if self.target_dir is None:
            return None
        for stage in self.stages:
            if not stage.enabled:
                continue
            ss = self.stage_states.get(stage.id)
            if ss and ss.is_actionable and evaluate_trigger(
                stage.trigger,
                self.target_dir,
                context={**(self.context or {}), "stage": stage},
            ):
                return ss
        return None


@dataclass
class PipelineState:
    """Derived state for all targets in the pipeline.

    :ivar workspace_dir: Root workspace directory.
    :ivar stages: List of :class:`Stage` objects in the pipeline.
    :ivar target_states: Mapping of target name to :class:`TargetState`.
    :ivar target_lock: Whether cross-stage target locking is enabled.
    """

    workspace_dir: Path
    stages: list[Stage]
    target_states: dict[str, TargetState] = dc_field(default_factory=dict)
    target_lock: bool = False

    def derive(
        self,
        targets: list[str],
        target_configs: dict[str, dict[str, Any]] | None = None,
        cleanup_orphans: bool = True,
        marker_context_hook: Any = None,
    ) -> None:
        """Derive state for all targets.

        :param targets: List of target names.
        :param target_configs: Optional mapping of target name to per-target config dict.
        :param cleanup_orphans: If True (default), orphaned processing markers
            are cleaned up after derivation. Read-only callers (e.g. the webui
            ``/api/status`` endpoint or ``Pipeline.status()``) must pass
            ``cleanup_orphans=False`` so derivation never mutates the
            filesystem.
        :param marker_context_hook: Optional callable contributing extra
            template variables to marker path substitution. It receives the
            base context dict and returns a dict of additional variables.
        """
        self.target_states = {}
        target_configs = target_configs or {}
        for target in targets:
            target_dir = self.workspace_dir / target
            target_config = target_configs.get(target, {})
            ctx = {
                "target": target,
                "target_dir": str(target_dir),
                "workspace_dir": str(self.workspace_dir),
                "target_config": target_config,
            }
            flatten_target_config(ctx, target_config)
            if marker_context_hook is not None:
                extra = marker_context_hook(ctx)
                if isinstance(extra, dict):
                    ctx.update(extra)
            target_state = TargetState(target=target, stages=self.stages, target_lock=self.target_lock)
            target_state.derive(target_dir, context=ctx, cleanup_orphans=cleanup_orphans)
            self.target_states[target] = target_state

    def get_target_with_work(self, targets: list[str]) -> str | None:
        """Return the first target that has actionable work, or None.

        Evaluates trigger conditions (not just marker state) so that
        markerless stages whose triggers return False are correctly
        excluded.

        :param targets: List of target names to check.
        :returns: First target name with work, or None.
        """
        for target in targets:
            ts = self.target_states.get(target)
            if ts and ts.first_stage_with_work is not None:
                return target
        return None

    def get_all_targets_with_work(self, targets: list[str]) -> list[str]:
        """Return all targets that have actionable work.

        Evaluates trigger conditions (not just marker state) so that
        markerless stages whose triggers return False are correctly
        excluded.

        :param targets: List of target names to check.
        :returns: List of target names with work.
        """
        result = []
        for target in targets:
            ts = self.target_states.get(target)
            if ts and ts.first_stage_with_work is not None:
                result.append(target)
        return result
