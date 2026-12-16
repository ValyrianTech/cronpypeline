"""Tests for cronpypeline.state — PipelineState, marker resolution."""

import json
import os
import time
from pathlib import Path

from cronpypeline.config import (
    ActionSpec,
    ActionType,
    MarkerSpec,
    Stage,
    TriggerCondition,
    TriggerType,
)
from cronpypeline.markers import MarkerType, create_marker, delete_marker
from cronpypeline.state import PipelineState, StageState, TargetState


class TestStageState:
    """Tests for StageState — per-stage derived state."""

    def test_stage_not_started(self, tmp_path):
        stage = Stage(
            id="A0",
            name="Onboarding",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="briefing.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={"completion": MarkerSpec(name="briefing.md", type=MarkerType.FILE)},
        )
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_complete is False
        assert state.is_processing is False
        assert state.is_given_up is False
        assert state.retry_count == 0

    def test_stage_complete(self, tmp_path):
        stage = Stage(
            id="A0",
            name="Onboarding",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="briefing.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={"completion": MarkerSpec(name="briefing.md", type=MarkerType.FILE)},
        )
        (tmp_path / "briefing.md").touch()
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_complete is True

    def test_stage_processing(self, tmp_path):
        stage = Stage(
            id="A0",
            name="Onboarding",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="briefing.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={
                "completion": MarkerSpec(name="briefing.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )
        create_marker(stage.markers["processing"], tmp_path)
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.is_complete is False

    def test_processing_age_seconds_set_when_processing(self, tmp_path):
        """processing_age_seconds should be a float when the processing marker exists."""
        stage = Stage(
            id="A0",
            name="Onboarding",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="briefing.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            timeout_minutes=30,
            markers={
                "completion": MarkerSpec(name="briefing.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )
        create_marker(stage.markers["processing"], tmp_path)
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is True
        assert isinstance(state.processing_age_seconds, float)
        assert state.processing_age_seconds >= 0

    def test_processing_age_seconds_none_when_not_processing(self, tmp_path):
        """processing_age_seconds should be None when not processing."""
        stage = Stage(
            id="A0",
            name="Onboarding",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="briefing.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={"completion": MarkerSpec(name="briefing.md", type=MarkerType.FILE)},
        )
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is False
        assert state.processing_age_seconds is None

    def test_processing_age_seconds_set_with_queue_file(self, tmp_path):
        """processing_age_seconds should be set even when queue-file staleness is used."""
        stage = Stage(
            id="A0",
            name="Onboarding",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="briefing.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            timeout_minutes=30,
            markers={
                "completion": MarkerSpec(name="briefing.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )
        queue_file = tmp_path / "queue" / "entry.json"
        queue_file.parent.mkdir()
        queue_file.touch()
        (tmp_path / ".processing").write_text(json.dumps({"queue_file": str(queue_file)}))
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.is_stale is False
        assert isinstance(state.processing_age_seconds, float)

    def test_stage_given_up(self, tmp_path):
        stage = Stage(
            id="A0",
            name="Onboarding",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="briefing.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={
                "completion": MarkerSpec(name="briefing.md", type=MarkerType.FILE),
                "give_up": MarkerSpec(name=".gave_up", type=MarkerType.FILE),
            },
        )
        (tmp_path / ".gave_up").touch()
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_given_up is True

    def test_stage_retry_count_from_processing_marker(self, tmp_path):
        stage = Stage(
            id="A0",
            name="Onboarding",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="briefing.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={
                "completion": MarkerSpec(name="briefing.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )
        data = {"retry_count": 2, "timestamp": time.time()}
        (tmp_path / ".processing").write_text(json.dumps(data))
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.retry_count == 2

    def test_stage_retry_count_defaults_to_zero(self, tmp_path):
        stage = Stage(
            id="A0",
            name="Onboarding",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="briefing.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={
                "completion": MarkerSpec(name="briefing.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )
        create_marker(stage.markers["processing"], tmp_path)
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.retry_count == 0

    def test_stage_is_stale(self, tmp_path):
        stage = Stage(
            id="A0",
            name="Onboarding",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="briefing.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            timeout_minutes=30,
            markers={
                "completion": MarkerSpec(name="briefing.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )
        create_marker(stage.markers["processing"], tmp_path)
        # Set processing marker mtime to 60 minutes ago
        old_time = time.time() - 3600
        os.utime(tmp_path / ".processing", (old_time, old_time))
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_stale is True

    def test_stage_not_stale_when_recent(self, tmp_path):
        stage = Stage(
            id="A0",
            name="Onboarding",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="briefing.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            timeout_minutes=30,
            markers={
                "completion": MarkerSpec(name="briefing.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )
        create_marker(stage.markers["processing"], tmp_path)
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_stale is False

    def test_stage_not_stale_without_processing_marker(self, tmp_path):
        stage = Stage(
            id="A0",
            name="Onboarding",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="briefing.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            timeout_minutes=30,
            markers={"completion": MarkerSpec(name="briefing.md", type=MarkerType.FILE)},
        )
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_stale is False

    def _recurring_stage(self) -> Stage:
        """Build a recurring stage: no completion marker, artifact as signal."""
        return Stage(
            id="compilation",
            name="Compilation",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="never.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo c"}),
            timeout_minutes=60,
            markers={
                "completion_signal": MarkerSpec(name="compilation_metadata.json", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )

    def test_completion_signal_marks_finished_stage_stale(self, tmp_path):
        """Artifact newer than the processing marker means the agent finished.

        A recurring stage has no completion marker, so without this signal a
        leftover processing marker would look like a running agent until the
        timeout expires.
        """
        stage = self._recurring_stage()
        queue_file = tmp_path / "queue" / "entry.json"
        queue_file.parent.mkdir()
        queue_file.touch()
        (tmp_path / ".processing").write_text(json.dumps({"queue_file": str(queue_file)}))
        started = time.time() - 300
        os.utime(tmp_path / ".processing", (started, started))
        finished = time.time() - 60
        (tmp_path / "compilation_metadata.json").write_text("{}")
        os.utime(tmp_path / "compilation_metadata.json", (finished, finished))

        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.is_stale is True

    def test_completion_signal_keeps_running_stage_fresh(self, tmp_path):
        """Artifact older than the processing marker means the agent is still running."""
        stage = self._recurring_stage()
        queue_file = tmp_path / "queue" / "entry.json"
        queue_file.parent.mkdir()
        queue_file.touch()
        (tmp_path / ".processing").write_text(json.dumps({"queue_file": str(queue_file)}))
        started = time.time() - 300
        os.utime(tmp_path / ".processing", (started, started))
        previous = started - 100
        (tmp_path / "compilation_metadata.json").write_text("{}")
        os.utime(tmp_path / "compilation_metadata.json", (previous, previous))

        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.is_stale is False

    def test_completion_signal_absent_keeps_stage_fresh(self, tmp_path):
        """No artifact yet means the agent has not finished."""
        stage = self._recurring_stage()
        queue_file = tmp_path / "queue" / "entry.json"
        queue_file.parent.mkdir()
        queue_file.touch()
        (tmp_path / ".processing").write_text(json.dumps({"queue_file": str(queue_file)}))
        started = time.time() - 300
        os.utime(tmp_path / ".processing", (started, started))

        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.is_stale is False

    def test_completion_signal_does_not_mark_stage_complete(self, tmp_path):
        """The signal must not make the stage permanently complete."""
        stage = self._recurring_stage()
        (tmp_path / "compilation_metadata.json").write_text("{}")
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_complete is False
        assert state.is_actionable is True


class TestTargetState:
    """Tests for TargetState — all stages for one target."""

    def test_derive_all_stages(self, tmp_path):
        stages = [
            Stage(
                id="A0",
                name="Step 1",
                trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
                action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo a"}),
                markers={"completion": MarkerSpec(name="a.md", type=MarkerType.FILE)},
            ),
            Stage(
                id="A1",
                name="Step 2",
                trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="b.md"),
                action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo b"}),
                markers={"completion": MarkerSpec(name="b.md", type=MarkerType.FILE)},
            ),
        ]
        # A0 is complete, A1 is not
        (tmp_path / "a.md").touch()
        target_state = TargetState(target="my-repo", stages=stages)
        target_state.derive(tmp_path)
        assert target_state.stage_states["A0"].is_complete is True
        assert target_state.stage_states["A1"].is_complete is False

    def test_first_actionable_stage(self, tmp_path):
        stages = [
            Stage(
                id="A0",
                name="Step 1",
                trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
                action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo a"}),
                markers={"completion": MarkerSpec(name="a.md", type=MarkerType.FILE)},
            ),
            Stage(
                id="A1",
                name="Step 2",
                trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="b.md"),
                action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo b"}),
                markers={"completion": MarkerSpec(name="b.md", type=MarkerType.FILE)},
            ),
        ]
        # A0 is complete, A1 is not → first actionable is A1
        (tmp_path / "a.md").touch()
        target_state = TargetState(target="my-repo", stages=stages)
        target_state.derive(tmp_path)
        first = target_state.first_actionable_stage
        assert first is not None
        assert first.stage.id == "A1"

    def test_no_actionable_stage_when_all_complete(self, tmp_path):
        stages = [
            Stage(
                id="A0",
                name="Step 1",
                trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
                action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo a"}),
                markers={"completion": MarkerSpec(name="a.md", type=MarkerType.FILE)},
            ),
        ]
        (tmp_path / "a.md").touch()
        target_state = TargetState(target="my-repo", stages=stages)
        target_state.derive(tmp_path)
        assert target_state.first_actionable_stage is None

    def test_first_stage_with_work_returns_none_without_derive(self, tmp_path):
        stages = [
            Stage(
                id="A0",
                name="Step 1",
                trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
                action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo a"}),
                markers={"completion": MarkerSpec(name="a.md", type=MarkerType.FILE)},
            ),
        ]
        target_state = TargetState(target="my-repo", stages=stages)
        assert target_state.first_stage_with_work is None

    def test_skips_given_up_stages(self, tmp_path):
        stages = [
            Stage(
                id="A0",
                name="Step 1",
                trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
                action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo a"}),
                markers={
                    "completion": MarkerSpec(name="a.md", type=MarkerType.FILE),
                    "give_up": MarkerSpec(name=".gave_up", type=MarkerType.FILE),
                },
            ),
            Stage(
                id="A1",
                name="Step 2",
                trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="b.md"),
                action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo b"}),
                markers={"completion": MarkerSpec(name="b.md", type=MarkerType.FILE)},
            ),
        ]
        (tmp_path / ".gave_up").touch()
        target_state = TargetState(target="my-repo", stages=stages)
        target_state.derive(tmp_path)
        first = target_state.first_actionable_stage
        assert first is not None
        assert first.stage.id == "A1"

    def test_skips_processing_stages(self, tmp_path):
        stages = [
            Stage(
                id="A0",
                name="Step 1",
                trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
                action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo a"}),
                markers={
                    "completion": MarkerSpec(name="a.md", type=MarkerType.FILE),
                    "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
                },
            ),
        ]
        create_marker(stages[0].markers["processing"], tmp_path)
        target_state = TargetState(target="my-repo", stages=stages)
        target_state.derive(tmp_path)
        # Stage is processing, not actionable
        assert target_state.first_actionable_stage is None


class TestPipelineState:
    """Tests for PipelineState — all targets, all stages."""

    def test_derive_single_target(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        target_dir = workspace / "my-repo"
        target_dir.mkdir()

        stages = [
            Stage(
                id="A0",
                name="Step 1",
                trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
                action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo a"}),
                markers={"completion": MarkerSpec(name="a.md", type=MarkerType.FILE)},
            ),
        ]
        state = PipelineState(workspace_dir=workspace, stages=stages)
        state.derive(["my-repo"])
        assert "my-repo" in state.target_states
        assert state.target_states["my-repo"].stage_states["A0"].is_complete is False

    def test_derive_multiple_targets(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        for t in ["repo1", "repo2"]:
            (workspace / t).mkdir()

        stages = [
            Stage(
                id="A0",
                name="Step 1",
                trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
                action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo a"}),
                markers={"completion": MarkerSpec(name="a.md", type=MarkerType.FILE)},
            ),
        ]
        state = PipelineState(workspace_dir=workspace, stages=stages)
        state.derive(["repo1", "repo2"])
        assert "repo1" in state.target_states
        assert "repo2" in state.target_states

    def test_get_target_with_work(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        for t in ["repo1", "repo2"]:
            (workspace / t).mkdir()

        stages = [
            Stage(
                id="A0",
                name="Step 1",
                trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
                action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo a"}),
                markers={"completion": MarkerSpec(name="a.md", type=MarkerType.FILE)},
            ),
        ]
        # repo1 is complete, repo2 is not
        (workspace / "repo1" / "a.md").touch()

        state = PipelineState(workspace_dir=workspace, stages=stages)
        state.derive(["repo1", "repo2"])
        target = state.get_target_with_work(["repo1", "repo2"])
        assert target == "repo2"

    def test_get_target_with_work_returns_none_when_all_done(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "repo1").mkdir()
        (workspace / "repo1" / "a.md").touch()

        stages = [
            Stage(
                id="A0",
                name="Step 1",
                trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
                action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo a"}),
                markers={"completion": MarkerSpec(name="a.md", type=MarkerType.FILE)},
            ),
        ]
        state = PipelineState(workspace_dir=workspace, stages=stages)
        state.derive(["repo1"])
        assert state.get_target_with_work(["repo1"]) is None

    def test_get_all_targets_with_work(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        for t in ["repo1", "repo2", "repo3"]:
            (workspace / t).mkdir()

        stages = [
            Stage(
                id="A0",
                name="Step 1",
                trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
                action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo a"}),
                markers={"completion": MarkerSpec(name="a.md", type=MarkerType.FILE)},
            ),
        ]
        # repo1 is complete
        (workspace / "repo1" / "a.md").touch()

        state = PipelineState(workspace_dir=workspace, stages=stages)
        state.derive(["repo1", "repo2", "repo3"])
        targets = state.get_all_targets_with_work(["repo1", "repo2", "repo3"])
        assert "repo2" in targets
        assert "repo3" in targets
        assert "repo1" not in targets


class TestStageStateRejectionCount:
    """Tests for rejection_count derivation from rejection marker."""

    def test_rejection_count_read_from_marker(self, tmp_path):
        """rejection_count should be read from rejection marker JSON data."""
        stage = Stage(
            id="A0",
            name="Review",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="done.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={
                "completion": MarkerSpec(name="done.md", type=MarkerType.FILE),
                "rejection": MarkerSpec(name=".rejection", type=MarkerType.JSON, content={}),
            },
        )
        # Create rejection marker with rejection_count
        create_marker(stage.markers["rejection"], tmp_path)
        import json
        rej_path = tmp_path / ".rejection"
        rej_path.write_text(json.dumps({"rejection_count": 3, "reason": "bad"}))

        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_rejected is True
        assert state.rejection_count == 3

    def test_rejection_marker_blocks_actionable_when_tracking_enabled(self, tmp_path):
        """A rejection marker should make the stage non-actionable when max_rejections > 0."""
        stage = Stage(
            id="A0",
            name="Review",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="done.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={
                "completion": MarkerSpec(name="done.md", type=MarkerType.FILE),
                "rejection": MarkerSpec(name=".rejection", type=MarkerType.JSON, content={}),
            },
            max_rejections=5,
        )
        create_marker(stage.markers["rejection"], tmp_path)
        (tmp_path / ".rejection").write_text(json.dumps({"rejection_count": 1}))

        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_rejected is True
        assert state.is_actionable is False

    def test_rejection_marker_does_not_block_when_tracking_disabled(self, tmp_path):
        """A rejection marker should NOT block the stage when max_rejections == 0 (disabled)."""
        stage = Stage(
            id="A0",
            name="Review",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="done.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={
                "completion": MarkerSpec(name="done.md", type=MarkerType.FILE),
                "rejection": MarkerSpec(name=".rejection", type=MarkerType.JSON, content={}),
            },
            max_rejections=0,
        )
        create_marker(stage.markers["rejection"], tmp_path)
        (tmp_path / ".rejection").write_text(json.dumps({"rejection_count": 1}))

        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_rejected is True
        assert state.is_actionable is True


class TestStageStateProcessingQueueFile:
    """Tests for processing staleness with queue_file."""

    def test_processing_with_nonexistent_queue_file_is_stale(self, tmp_path):
        """Processing marker with queue_file that doesn't exist should be stale."""
        stage = Stage(
            id="A0",
            name="Agent",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="done.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={
                "completion": MarkerSpec(name="done.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )
        import json
        proc_path = tmp_path / ".processing"
        proc_path.write_text(json.dumps({"queue_file": "/nonexistent/queue/entry.json"}))

        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.is_stale is True

    def test_processing_with_existing_queue_file_not_stale(self, tmp_path):
        """Processing marker with queue_file that exists should not be stale."""
        stage = Stage(
            id="A0",
            name="Agent",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="done.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={
                "completion": MarkerSpec(name="done.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )
        queue_file = tmp_path / "queue" / "entry.json"
        queue_file.parent.mkdir()
        queue_file.touch()

        import json
        proc_path = tmp_path / ".processing"
        proc_path.write_text(json.dumps({"queue_file": str(queue_file)}))

        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.is_stale is False

    def test_processing_with_existing_queue_file_and_expired_age_is_stale(self, tmp_path):
        """Processing marker with an existing queue_file but expired age should be stale."""
        stage = Stage(
            id="A0",
            name="Agent",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="done.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            timeout_minutes=30,
            markers={
                "completion": MarkerSpec(name="done.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )
        queue_file = tmp_path / "queue" / "entry.json"
        queue_file.parent.mkdir()
        queue_file.touch()

        import json
        proc_path = tmp_path / ".processing"
        proc_path.write_text(json.dumps({"queue_file": str(queue_file)}))
        # Set processing marker mtime to 60 minutes ago
        old_time = time.time() - 3600
        os.utime(proc_path, (old_time, old_time))

        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.is_stale is True

    def test_processing_with_existing_queue_file_and_fresh_age_not_stale(self, tmp_path):
        """Processing marker with an existing queue_file and fresh age should not be stale."""
        stage = Stage(
            id="A0",
            name="Agent",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="done.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            timeout_minutes=30,
            markers={
                "completion": MarkerSpec(name="done.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )
        queue_file = tmp_path / "queue" / "entry.json"
        queue_file.parent.mkdir()
        queue_file.touch()

        import json
        proc_path = tmp_path / ".processing"
        proc_path.write_text(json.dumps({"queue_file": str(queue_file)}))

        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.is_stale is False

    def test_processing_with_gone_queue_file_and_reminder_not_stale(self, tmp_path):
        """Queue file gone but reminder file exists → agent restarted, not stale."""
        stage = Stage(
            id="A0",
            name="Agent",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="done.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={
                "completion": MarkerSpec(name="done.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )
        queue_dir = tmp_path / "queue"
        queue_dir.mkdir()
        # Queue file is gone, but a reminder file exists
        (queue_dir / "20260903104701585888_reminder_1.json").touch()

        import json
        proc_path = tmp_path / ".processing"
        proc_path.write_text(json.dumps({"queue_file": str(queue_dir / "entry.json")}))

        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.is_stale is False


class TestStageStateQueueDirIterdirError:
    """Queue-dir inspection must not abort the tick when iterdir() raises.

    ``queue_dir.exists()`` can be True while ``iterdir()`` still raises OSError
    (an unreadable queue directory, or a race removing it between ``exists()``
    and ``iterdir()``). That exception must not propagate out of ``derive()``
    and abort the whole tick; the directory is treated as having no reminder so
    the stage is marked stale and the stale handler can recover it.
    """

    def _stage(self) -> Stage:
        return Stage(
            id="A0",
            name="Agent",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="done.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={
                "completion": MarkerSpec(name="done.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )

    def test_processing_queue_dir_iterdir_permission_error(self, tmp_path, monkeypatch):
        """iterdir() raising PermissionError must be swallowed (fail-safe stale)."""
        queue_dir = tmp_path / "queue"
        queue_dir.mkdir()
        (tmp_path / ".processing").write_text(
            json.dumps({"queue_file": str(queue_dir / "entry.json")})
        )

        def raiser(self):
            raise PermissionError("denied")

        monkeypatch.setattr(Path, "iterdir", raiser)

        state = StageState(stage=self._stage())
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.is_stale is True

    def test_processing_queue_dir_iterdir_file_not_found(self, tmp_path, monkeypatch):
        """iterdir() raising FileNotFoundError (removal race) must be swallowed."""
        queue_dir = tmp_path / "queue"
        queue_dir.mkdir()
        (tmp_path / ".processing").write_text(
            json.dumps({"queue_file": str(queue_dir / "entry.json")})
        )

        def raiser(self):
            raise FileNotFoundError("removed between exists() and iterdir()")

        monkeypatch.setattr(Path, "iterdir", raiser)

        state = StageState(stage=self._stage())
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.is_stale is True


class TestStageStateStaleProcessingActionable:
    """A stale processing marker must not make the stage unreachable.

    The stale handler only runs for a stage that target selection picked, so a
    stale marker that blocks ``is_actionable`` would wedge the target forever.
    """

    def _stage(self) -> Stage:
        return Stage(
            id="A0",
            name="Agent",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="done.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={
                "completion": MarkerSpec(name="done.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )

    def test_stale_processing_marker_is_actionable(self, tmp_path):
        """A processing marker whose queue_file is gone leaves the stage actionable."""
        (tmp_path / ".processing").write_text(
            json.dumps({"queue_file": "/nonexistent/queue/entry.json"})
        )

        state = StageState(stage=self._stage())
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.is_stale is True
        assert state.is_actionable is True

    def test_live_processing_marker_is_not_actionable(self, tmp_path):
        """A live processing marker still blocks the stage."""
        queue_file = tmp_path / "queue" / "entry.json"
        queue_file.parent.mkdir()
        queue_file.touch()
        (tmp_path / ".processing").write_text(json.dumps({"queue_file": str(queue_file)}))

        state = StageState(stage=self._stage())
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.is_stale is False
        assert state.is_actionable is False

    def test_target_with_only_stale_processing_has_work(self, tmp_path):
        """Target selection must pick a target whose only marker is stale."""
        (tmp_path / ".processing").write_text(
            json.dumps({"queue_file": "/nonexistent/queue/entry.json"})
        )
        target_state = TargetState(target="t", stages=[self._stage()], target_lock=True)
        target_state.derive(tmp_path)

        assert target_state.has_active_processing is False
        assert target_state.first_stage_with_work is not None

    def test_first_actionable_stage_agrees_with_first_stage_with_work(self, tmp_path):
        """Both selectors must ignore stale-only processing markers."""
        (tmp_path / ".processing").write_text(
            json.dumps({"queue_file": "/nonexistent/queue/entry.json"})
        )
        target_state = TargetState(target="t", stages=[self._stage()], target_lock=True)
        target_state.derive(tmp_path)

        assert target_state.first_actionable_stage is not None
        assert target_state.first_actionable_stage.stage.id == "A0"
        assert target_state.first_stage_with_work is not None
        assert target_state.first_stage_with_work.stage.id == "A0"


class TestTargetStateDisabledStage:
    """Tests for disabled stages in TargetState."""

    def test_disabled_stage_skipped_in_derive(self, tmp_path):
        """Disabled stages should not appear in stage_states."""
        stage1 = Stage(
            id="A0",
            name="Disabled",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo a"}),
            markers={"completion": MarkerSpec(name="a.md", type=MarkerType.FILE)},
            enabled=False,
        )
        stage2 = Stage(
            id="A1",
            name="Active",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="b.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo b"}),
            markers={"completion": MarkerSpec(name="b.md", type=MarkerType.FILE)},
        )
        ts = TargetState(target="repo", stages=[stage1, stage2])
        ts.derive(tmp_path)
        assert "A0" not in ts.stage_states
        assert "A1" in ts.stage_states

    def test_disabled_stage_skipped_in_first_actionable(self, tmp_path):
        """Disabled stages should be skipped in first_actionable_stage."""
        stage1 = Stage(
            id="A0",
            name="Disabled",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo a"}),
            markers={"completion": MarkerSpec(name="a.md", type=MarkerType.FILE)},
            enabled=False,
        )
        stage2 = Stage(
            id="A1",
            name="Active",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="b.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo b"}),
            markers={"completion": MarkerSpec(name="b.md", type=MarkerType.FILE)},
        )
        ts = TargetState(target="repo", stages=[stage1, stage2])
        ts.derive(tmp_path)
        first = ts.first_actionable_stage
        assert first is not None
        assert first.stage.id == "A1"

    def test_disabled_stage_skipped_in_first_stage_with_work(self, tmp_path):
        """Disabled stages should be skipped in first_stage_with_work."""
        stage1 = Stage(
            id="A0",
            name="Disabled",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo a"}),
            markers={"completion": MarkerSpec(name="a.md", type=MarkerType.FILE)},
            enabled=False,
        )
        stage2 = Stage(
            id="A1",
            name="Active",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="b.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo b"}),
            markers={"completion": MarkerSpec(name="b.md", type=MarkerType.FILE)},
        )
        ts = TargetState(target="repo", stages=[stage1, stage2])
        ts.derive(tmp_path)
        first = ts.first_stage_with_work
        assert first is not None
        assert first.stage.id == "A1"


class TestTargetStateTargetLock:
    """Tests for target_lock behavior."""

    def test_target_lock_blocks_actionable_when_processing(self, tmp_path):
        """With target_lock, no stage should be actionable while any stage is processing."""
        stage1 = Stage(
            id="A0",
            name="Agent",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo a"}),
            markers={
                "completion": MarkerSpec(name="a.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )
        stage2 = Stage(
            id="A1",
            name="Next",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="b.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo b"}),
            markers={"completion": MarkerSpec(name="b.md", type=MarkerType.FILE)},
        )
        # Create processing marker
        create_marker(stage1.markers["processing"], tmp_path)

        ts = TargetState(target="repo", stages=[stage1, stage2], target_lock=True)
        ts.derive(tmp_path)
        assert ts.has_processing is True
        assert ts.first_actionable_stage is None

    def test_active_processing_blocks_first_stage_with_work(self, tmp_path):
        """With target_lock, an actively processing (non-stale) stage should
        cause first_stage_with_work to return None."""
        stage1 = Stage(
            id="A0",
            name="Async step",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
            action=ActionSpec(type=ActionType.QUEUE_AGENT, params={"agent": "test", "prompt": "do"}),
            markers={
                "completion": MarkerSpec(name="a.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing_a", type=MarkerType.JSON, content={}),
            },
            timeout_minutes=30,
        )
        stage2 = Stage(
            id="B0",
            name="Next step",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="b.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo b"}),
            markers={"completion": MarkerSpec(name="b.md", type=MarkerType.FILE)},
        )
        # A0 is not complete, processing marker exists and is fresh → active
        create_marker(stage1.markers["processing"], tmp_path)

        ts = TargetState(target="repo", stages=[stage1, stage2], target_lock=True)
        ts.derive(tmp_path)
        assert ts.stage_states["A0"].is_processing is True
        assert ts.stage_states["A0"].is_stale is False
        assert ts.has_active_processing is True
        assert ts.first_stage_with_work is None


class TestTargetStateOrphanedProcessingCleanup:
    """Tests for orphaned processing marker cleanup during derivation."""

    def test_orphaned_processing_marker_cleaned_up(self, tmp_path):
        """When a stage is complete but its processing marker is still on disk,
        derive() should delete it and clear is_processing so target_lock
        doesn't block downstream stages."""
        stage1 = Stage(
            id="A0",
            name="Async step",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
            action=ActionSpec(type=ActionType.QUEUE_AGENT, params={"agent": "test", "prompt": "do"}),
            markers={
                "completion": MarkerSpec(name="a.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing_a", type=MarkerType.JSON, content={}),
            },
            timeout_minutes=30,
        )
        stage2 = Stage(
            id="B0",
            name="Next step",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="b.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo b"}),
            markers={"completion": MarkerSpec(name="b.md", type=MarkerType.FILE)},
        )
        # Simulate: agent completed (a.md exists) but processing marker left behind
        (tmp_path / "a.md").touch()
        create_marker(stage1.markers["processing"], tmp_path)

        ts = TargetState(target="repo", stages=[stage1, stage2], target_lock=True)
        ts.derive(tmp_path)
        # Processing marker should be cleaned up
        assert ts.stage_states["A0"].is_complete is True
        assert ts.stage_states["A0"].is_processing is False
        assert not (tmp_path / ".processing_a").exists()
        # target_lock should not block downstream stages
        assert ts.has_processing is False
        assert ts.first_actionable_stage is not None
        assert ts.first_actionable_stage.stage.id == "B0"

    def test_orphaned_processing_cleanup_in_multi_target_selection(self, tmp_path):
        """When target_lock is enabled and a target has an orphaned processing
        marker, get_target_with_work should still find it (the marker is
        cleaned up during derivation, before selection)."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        for t in ["repo1", "repo2"]:
            (workspace / t).mkdir()

        stage1 = Stage(
            id="A0",
            name="Async step",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
            action=ActionSpec(type=ActionType.QUEUE_AGENT, params={"agent": "test", "prompt": "do"}),
            markers={
                "completion": MarkerSpec(name="a.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing_a", type=MarkerType.JSON, content={}),
            },
            timeout_minutes=30,
        )
        stage2 = Stage(
            id="B0",
            name="Next step",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="b.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo b"}),
            markers={"completion": MarkerSpec(name="b.md", type=MarkerType.FILE)},
        )
        # repo1: A0 complete, orphaned processing marker
        (workspace / "repo1" / "a.md").touch()
        create_marker(stage1.markers["processing"], workspace / "repo1")
        # repo2: A0 not complete (no markers at all)
        state = PipelineState(
            workspace_dir=workspace, stages=[stage1, stage2], target_lock=True
        )
        state.derive(["repo1", "repo2"])
        # repo1 should have work (B0 actionable after orphan cleanup)
        target = state.get_target_with_work(["repo1", "repo2"])
        assert target == "repo1"

    def test_derive_cleanup_orphans_false_leaves_orphan(self, tmp_path):
        """derive(cleanup_orphans=False) must not delete the orphaned processing
        marker and must leave is_processing True."""
        stage1 = Stage(
            id="A0",
            name="Async step",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
            action=ActionSpec(type=ActionType.QUEUE_AGENT, params={"agent": "test", "prompt": "do"}),
            markers={
                "completion": MarkerSpec(name="a.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing_a", type=MarkerType.JSON, content={}),
            },
            timeout_minutes=30,
        )
        (tmp_path / "a.md").touch()
        create_marker(stage1.markers["processing"], tmp_path)

        ts = TargetState(target="repo", stages=[stage1], target_lock=True)
        ts.derive(tmp_path, cleanup_orphans=False)
        assert ts.stage_states["A0"].is_complete is True
        assert ts.stage_states["A0"].is_processing is True
        assert (tmp_path / ".processing_a").exists()

    def test_cleanup_orphans_explicit_deletes_and_idempotent(self, tmp_path):
        """cleanup_orphans() deletes the orphaned marker, clears is_processing,
        and is a no-op on the second call (_orphan_cleanup_done guard)."""
        stage1 = Stage(
            id="A0",
            name="Async step",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
            action=ActionSpec(type=ActionType.QUEUE_AGENT, params={"agent": "test", "prompt": "do"}),
            markers={
                "completion": MarkerSpec(name="a.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing_a", type=MarkerType.JSON, content={}),
            },
            timeout_minutes=30,
        )
        (tmp_path / "a.md").touch()
        create_marker(stage1.markers["processing"], tmp_path)

        ts = TargetState(target="repo", stages=[stage1], target_lock=True)
        ts.derive(tmp_path, cleanup_orphans=False)
        assert ts._orphan_cleanup_done is False

        ts.cleanup_orphans()
        assert ts._orphan_cleanup_done is True
        assert ts.stage_states["A0"].is_processing is False
        assert not (tmp_path / ".processing_a").exists()

        # Second call is a no-op and must not raise.
        ts.cleanup_orphans()

    def test_cleanup_orphans_noop_when_target_dir_none(self, tmp_path):
        """cleanup_orphans() on a TargetState that has not been derived
        (target_dir is None) returns early without raising and without
        setting _orphan_cleanup_done."""
        stage1 = Stage(
            id="A0",
            name="Async step",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
            action=ActionSpec(type=ActionType.QUEUE_AGENT, params={"agent": "test", "prompt": "do"}),
            markers={
                "completion": MarkerSpec(name="a.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing_a", type=MarkerType.JSON, content={}),
            },
            timeout_minutes=30,
        )

        ts = TargetState(target="repo", stages=[stage1], target_lock=True)
        # No derive() call, so target_dir is None.
        assert ts.target_dir is None
        assert ts._orphan_cleanup_done is False

        ts.cleanup_orphans()

        # The target_dir is None branch returns before the flag is set.
        assert ts._orphan_cleanup_done is False

    def test_pipeline_state_derive_cleanup_orphans_false(self, tmp_path):
        """PipelineState.derive(cleanup_orphans=False) must not delete orphaned
        markers, while the default True does."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "repo1").mkdir()

        stage1 = Stage(
            id="A0",
            name="Async step",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
            action=ActionSpec(type=ActionType.QUEUE_AGENT, params={"agent": "test", "prompt": "do"}),
            markers={
                "completion": MarkerSpec(name="a.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing_a", type=MarkerType.JSON, content={}),
            },
            timeout_minutes=30,
        )
        # Orphaned marker in repo1
        (workspace / "repo1" / "a.md").touch()
        create_marker(stage1.markers["processing"], workspace / "repo1")

        state = PipelineState(workspace_dir=workspace, stages=[stage1], target_lock=True)
        state.derive(["repo1"], cleanup_orphans=False)
        assert (workspace / "repo1" / ".processing_a").exists()
        assert state.target_states["repo1"].stage_states["A0"].is_processing is True

        # Default True cleans it up
        state.derive(["repo1"])
        assert not (workspace / "repo1" / ".processing_a").exists()
        assert state.target_states["repo1"].stage_states["A0"].is_processing is False


class TestPipelineStateFlattenConfig:
    """Tests for PipelineState flattening target_config into context."""

    def test_stale_processing_does_not_block_target_selection(self, tmp_path):
        """When target_lock is enabled and the only processing stage is stale,
        first_stage_with_work should still find work — stale markers indicate
        the agent is gone and should not block target selection."""
        stage1 = Stage(
            id="A0",
            name="Async step",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
            action=ActionSpec(type=ActionType.QUEUE_AGENT, params={"agent": "test", "prompt": "do"}),
            markers={
                "completion": MarkerSpec(name="a.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing_a", type=MarkerType.JSON, content={}),
            },
            timeout_minutes=30,
        )
        stage2 = Stage(
            id="B0",
            name="Next step",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="b.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo b"}),
            markers={"completion": MarkerSpec(name="b.md", type=MarkerType.FILE)},
        )
        # A0 is not complete, processing marker exists but is old → stale
        create_marker(stage1.markers["processing"], tmp_path)
        # Make it stale by setting the file mtime in the past
        import os as _os
        import time as _time
        old_ts = _time.time() - 3600  # 1 hour ago, well past timeout
        _os.utime(tmp_path / ".processing_a", (old_ts, old_ts))

        ts = TargetState(target="repo", stages=[stage1, stage2], target_lock=True)
        ts.derive(tmp_path)
        # A0 should be stale
        assert ts.stage_states["A0"].is_stale is True
        assert ts.stage_states["A0"].is_processing is True
        # has_active_processing should be False (only stale processing)
        assert ts.has_active_processing is False
        # first_stage_with_work should find A0 itself: the stale stage must stay
        # selectable so the stale handler can re-queue or give up on it.
        fsw = ts.first_stage_with_work
        assert fsw is not None
        assert fsw.stage.id == "A0"

    def test_flatten_target_config_keys_into_context(self, tmp_path):
        """Target config keys should be flattened into the derivation context."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "repo1").mkdir()

        stage = Stage(
            id="A0",
            name="Step 1",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo a"}),
            markers={"completion": MarkerSpec(name="a.md", type=MarkerType.FILE)},
        )
        state = PipelineState(workspace_dir=workspace, stages=[stage])
        state.derive(["repo1"], target_configs={"repo1": {"test_cmd": "pytest", "threshold": 90}})
        # The target state should exist
        assert "repo1" in state.target_states

    def test_sensitive_target_config_keys_excluded_from_context(self, tmp_path):
        """Sensitive target_config keys should not be flattened into the context."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "t").mkdir()

        stages = [
            Stage(
                id="A0",
                name="Step 1",
                trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="a.md"),
                action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo a"}),
                markers={"completion": MarkerSpec(name="a.md", type=MarkerType.FILE)},
            ),
        ]
        state = PipelineState(workspace_dir=workspace, stages=stages)
        state.derive(["t"], target_configs={"t": {"api_token": "SECRET", "slug": "x"}})
        ctx = state.target_states["t"].context
        assert ctx is not None
        assert "api_token" not in ctx
        assert ctx["slug"] == "x"
        assert ctx["target_config"] == {"api_token": "SECRET", "slug": "x"}


class TestStageStateRederiveResets:
    """Re-deriving the same StageState must clear stale per-derivation fields.

    TargetState.derive() reuses StageState instances in place so in-memory
    overrides survive re-derivation, which means fields that are only ever
    *set* (never cleared) would leak values from a previous cycle when their
    marker has since been removed.
    """

    def _processing_stage(self) -> Stage:
        return Stage(
            id="A0",
            name="Agent",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="done.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={
                "completion": MarkerSpec(name="done.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )

    def _rejection_stage(self) -> Stage:
        return Stage(
            id="A0",
            name="Review",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="done.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={
                "completion": MarkerSpec(name="done.md", type=MarkerType.FILE),
                "rejection": MarkerSpec(name=".rejection", type=MarkerType.JSON, content={}),
            },
        )

    def test_retry_count_and_processing_data_reset_on_rederive(self, tmp_path):
        """retry_count and processing_data must clear when the processing marker is gone."""
        stage = self._processing_stage()
        (tmp_path / ".processing").write_text(
            json.dumps({"retry_count": 2, "agent": "coder", "extra": True})
        )
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.retry_count == 2
        assert state.processing_data is not None

        delete_marker(stage.markers["processing"], tmp_path)
        state.derive(tmp_path)
        assert state.is_processing is False
        assert state.retry_count == 0
        assert state.processing_data is None

    def test_rejection_count_and_is_rejected_reset_on_rederive(self, tmp_path):
        """rejection_count and is_rejected must clear when the rejection marker is gone."""
        stage = self._rejection_stage()
        (tmp_path / ".rejection").write_text(
            json.dumps({"rejection_count": 3, "reason": "bad"})
        )
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_rejected is True
        assert state.rejection_count == 3

        delete_marker(stage.markers["rejection"], tmp_path)
        state.derive(tmp_path)
        assert state.is_rejected is False
        assert state.rejection_count == 0

    def test_rejection_override_survives_reset(self, tmp_path):
        """The in-memory rejection override must survive re-derivation while
        rejection_count still re-derives from the marker."""
        stage = self._rejection_stage()
        (tmp_path / ".rejection").write_text(json.dumps({"rejection_count": 3}))
        state = StageState(stage=stage)
        state._rejection_override = True
        state.derive(tmp_path)
        assert state.is_rejected is False
        assert state.rejection_count == 3

    def test_is_stale_reset_on_rederive_when_processing_removed(self, tmp_path):
        """is_stale must clear when a stale processing marker is removed."""
        stage = self._processing_stage()
        (tmp_path / ".processing").write_text(
            json.dumps({"queue_file": "/nonexistent/queue/entry.json"})
        )
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.is_stale is True

        delete_marker(stage.markers["processing"], tmp_path)
        state.derive(tmp_path)
        assert state.is_processing is False
        assert state.is_stale is False

    def _completion_stage(self) -> Stage:
        return Stage(
            id="A0",
            name="Onboarding",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="done.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={"completion": MarkerSpec(name="done.md", type=MarkerType.FILE)},
        )

    def test_is_complete_reset_on_rederive_when_completion_removed(self, tmp_path):
        """is_complete must clear when the completion marker is removed."""
        stage = self._completion_stage()
        (tmp_path / "done.md").touch()
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_complete is True

        delete_marker(stage.markers["completion"], tmp_path)
        state.derive(tmp_path)
        assert state.is_complete is False

    def test_is_given_up_reset_on_rederive_when_give_up_removed(self, tmp_path):
        """is_given_up must clear when the give_up marker is removed."""
        stage = Stage(
            id="A0",
            name="Agent",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="done.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={
                "completion": MarkerSpec(name="done.md", type=MarkerType.FILE),
                "give_up": MarkerSpec(name=".gave_up", type=MarkerType.FILE),
            },
        )
        (tmp_path / ".gave_up").touch()
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_given_up is True

        delete_marker(stage.markers["give_up"], tmp_path)
        state.derive(tmp_path)
        assert state.is_given_up is False

    def test_is_processing_reset_on_rederive_when_processing_removed(self, tmp_path):
        """is_processing must clear when the processing marker is removed."""
        stage = self._processing_stage()
        create_marker(stage.markers["processing"], tmp_path)
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is True

        delete_marker(stage.markers["processing"], tmp_path)
        state.derive(tmp_path)
        assert state.is_processing is False

    def test_processing_age_seconds_reset_on_rederive_when_processing_removed(self, tmp_path):
        """processing_age_seconds must clear to None when the processing marker is removed."""
        stage = self._processing_stage()
        create_marker(stage.markers["processing"], tmp_path)
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is True
        assert isinstance(state.processing_age_seconds, float)

        delete_marker(stage.markers["processing"], tmp_path)
        state.derive(tmp_path)
        assert state.is_processing is False
        assert state.processing_age_seconds is None

    def test_boolean_flags_reset_when_marker_roles_absent_from_stage(self, tmp_path):
        """is_complete/is_processing/is_given_up must clear when the re-derived
        stage has none of those marker roles (role absent from stage config)."""
        stage = Stage(
            id="A0",
            name="Agent",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="done.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={
                "completion": MarkerSpec(name="done.md", type=MarkerType.FILE),
                "give_up": MarkerSpec(name=".gave_up", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )
        (tmp_path / "done.md").touch()
        (tmp_path / ".gave_up").touch()
        create_marker(stage.markers["processing"], tmp_path)

        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_complete is True
        assert state.is_given_up is True
        assert state.is_processing is True

        stage_without_markers = Stage(
            id="A0",
            name="Agent",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="done.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={"completion_signal": MarkerSpec(name="signal.md", type=MarkerType.FILE)},
        )
        state.stage = stage_without_markers
        state.derive(tmp_path)
        assert state.is_complete is False
        assert state.is_given_up is False
        assert state.is_processing is False


class TestStageStateNonDictJsonMarkers:
    """JSON markers whose decoded value is not a dict must not crash derivation.

    ``read_marker`` for JSON markers returns ``json.loads(...)``, which can be
    any JSON value (int, float, str, list, bool, null). These tests ensure the
    state derivation tolerates non-dict content by treating it as absent.
    """

    def _processing_stage(self, timeout_minutes: int = 30) -> Stage:
        return Stage(
            id="A0",
            name="Agent",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="done.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            timeout_minutes=timeout_minutes,
            markers={
                "completion": MarkerSpec(name="done.md", type=MarkerType.FILE),
                "processing": MarkerSpec(name=".processing", type=MarkerType.JSON, content={}),
            },
        )

    def _rejection_stage(self) -> Stage:
        return Stage(
            id="A0",
            name="Review",
            trigger=TriggerCondition(type=TriggerType.FILE_MISSING, path="done.md"),
            action=ActionSpec(type=ActionType.COMMAND, params={"command": "echo hi"}),
            markers={
                "completion": MarkerSpec(name="done.md", type=MarkerType.FILE),
                "rejection": MarkerSpec(name=".rejection", type=MarkerType.JSON, content={}),
            },
        )

    def test_processing_marker_non_dict_int(self, tmp_path):
        """A JSON int processing marker leaves processing_data None and retry_count 0."""
        stage = self._processing_stage()
        (tmp_path / ".processing").write_text("123")
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.processing_data is None
        assert state.retry_count == 0

    def test_processing_marker_non_dict_list(self, tmp_path):
        """A JSON list processing marker leaves processing_data None."""
        stage = self._processing_stage()
        (tmp_path / ".processing").write_text("[1, 2, 3]")
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.processing_data is None
        assert state.retry_count == 0

    def test_rejection_marker_non_dict_string(self, tmp_path):
        """A JSON string rejection marker leaves rejection_count 0 but is_rejected True."""
        stage = self._rejection_stage()
        (tmp_path / ".rejection").write_text('"foo"')
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_rejected is True
        assert state.rejection_count == 0

    def test_processing_marker_non_dict_stale(self, tmp_path):
        """A non-dict processing marker past timeout is still marked stale."""
        stage = self._processing_stage(timeout_minutes=30)
        proc_path = tmp_path / ".processing"
        proc_path.write_text("123")
        old_time = time.time() - 3600
        os.utime(proc_path, (old_time, old_time))
        state = StageState(stage=stage)
        state.derive(tmp_path)
        assert state.is_processing is True
        assert state.processing_data is None
        assert state.is_stale is True
