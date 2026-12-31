"""VNN dashboard data layer.

Reads the Valyrian News Network pipeline state through cronpypeline instead of
re-deriving it: the pipeline config supplies the workspace, the targets and the
stages, :class:`cronpypeline.state.PipelineState` derives per-stage state from
the filesystem markers, and :mod:`cronpypeline.plugins.vnn_ranking` owns the
country/story layout.

Workspace layout (see ``cronpypeline/plugins/vnn_ranking.py``)::

    <workspace>/
        countries.json                              # country registry (targets)
        .VNN/execution_log.jsonl                    # pipeline tick log
        .VNN/pipeline_config.json                   # enable/disable toggle
        <country>/
            rankings/<YYYY>/<MM>/<DD>/ranking.json  # ranked stories + state
            compiled_stories/<YYYY>/<MM>/<DD>/      # story_<id>.json
            stories/<YYYY>/<MM>/<DD>/<story_id>/    # research.md, article.md, ...
            news_links/<YYYY>/<MM>/<DD>/            # archived links
            .active_story                           # story being worked on
            .processing_<stage>                     # per-stage processing marker
            compilation_metadata.json               # written when a compilation finishes
"""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cronpypeline.config import PipelineConfig
from cronpypeline.plugins import vnn_ranking as vr
from cronpypeline.state import PipelineState, StageState, TargetState
from cronpypeline.targets import Target, load_targets_with_config
from cronpypeline.triggers import resolve_custom_callable

COMPILATION_MARKER = "compilation_metadata.json"

#: Status presentation for each story state.
STATE_DISPLAY = {
    vr.STATE_PENDING: ("pending", "🔍", "Pending"),
    vr.STATE_RESEARCHING: ("researching", "📚", "Researching"),
    vr.STATE_WRITING: ("writing", "✍️", "Writing"),
    vr.STATE_PUBLISHING: ("publishing", "📤", "Publishing"),
    vr.STATE_PUBLISHED: ("published", "✅", "Published"),
    vr.STATE_DISCARDED: ("discarded", "⛔", "Discarded"),
}

#: Fallback agent name per stage id, used when neither the stage config nor the
#: queued conversation filename names the agent.
STAGE_AGENTS = {
    "gathering": "NewsGathererAgent",
    "ranking": "RankingAgent",
    "compilation": "NewsCompilerAgent",
    "research": "NewsResearchAgent",
    "writing": "ArticleWriterAgent",
    "publishing": "ArticlePublisherAgent",
    "revision": "ArticleRevisionAgent",
}

#: How much of the execution log tail is read to find recent ticks.
LOG_TAIL_BYTES = 512 * 1024


def _read_json(path: Path) -> Any:
    """Read a JSON file, returning None when absent or malformed.

    :param path: Path to the JSON file.
    :returns: The parsed value, or None.
    """
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def _read_text(path: Path) -> str | None:
    """Read a text file, returning None when absent or unreadable.

    :param path: Path to the text file.
    :returns: The file contents, or None.
    """
    if not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _display_country(country: str) -> str:
    """Convert a country slug to a display name.

    :param country: Country slug, e.g. ``"united_states"``.
    :returns: Title-cased name, e.g. ``"United States"``.
    """
    return country.replace("_", " ").strip().title()


def _agent_from_queue_file(queue_file: Any) -> str | None:
    """Extract the agent name from a conversation queue filename.

    Queue files are named ``<AgentName>_<YYYYmmdd>_<HHMMSS>_<micro>.json``.

    :param queue_file: Queue file path recorded in a processing marker.
    :returns: The agent name, or None when it cannot be determined.
    """
    if not queue_file:
        return None
    name = Path(str(queue_file)).name
    if not name.endswith(".json"):
        return None
    parts = name[: -len(".json")].split("_")
    if len(parts) < 4:
        return None
    return "_".join(parts[:-3]) or None


def _iso_from_timestamp(value: Any) -> str:
    """Convert an epoch timestamp to an ISO-8601 UTC string.

    :param value: Epoch seconds (int/float) or an existing ISO string.
    :returns: ISO-8601 string, or an empty string when it cannot be converted.
    """
    if value is None or value == "":
        return ""
    if isinstance(value, str) and not value.replace(".", "", 1).isdigit():
        return value
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return ""


def _normalise_rejection_log(data: Any) -> list[dict[str, Any]] | None:
    """Normalise a story's ``rejection_log.json`` for the templates.

    ``vnn_plugin.log_rejection`` records ``timestamp`` (epoch seconds) while the
    story template renders ``rejected_at``, so the two are reconciled here.

    :param data: Parsed ``rejection_log.json``.
    :returns: List of ``{rejected_at, reason, stage_id}`` dicts, or None.
    """
    if not isinstance(data, list):
        return None
    entries: list[dict[str, Any]] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        entries.append({
            "rejected_at": entry.get("rejected_at") or _iso_from_timestamp(entry.get("timestamp")),
            "reason": entry.get("reason", ""),
            "stage_id": entry.get("stage_id", ""),
        })
    return entries


def _tail_lines(path: Path, max_bytes: int = LOG_TAIL_BYTES) -> list[str]:
    """Return the last lines of a file without reading all of it.

    The VNN execution log grows to megabytes and is rotated, so only its tail is
    read. A partial first line (the read started mid-line) is dropped.

    :param path: Path to the file.
    :param max_bytes: Maximum number of trailing bytes to read.
    :returns: The trailing lines, oldest first. Empty when unreadable.
    """
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - max_bytes)
            f.seek(start)
            data = f.read()
    except OSError:
        return []
    lines = data.decode("utf-8", errors="replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]
    return lines


class VNNService:
    """Read-only view over the VNN pipeline state, plus the enable/disable toggle."""

    def __init__(self, config_path: str | Path):
        """Load the pipeline config the dashboard reads from.

        :param config_path: Path to the cronpypeline VNN pipeline config JSON.
        :raises FileNotFoundError: If the config file does not exist.
        :raises ValueError: If the config cannot be parsed.
        """
        self.config_path = Path(config_path)
        self.config = PipelineConfig.from_file(self.config_path)
        self.workspace = Path(self.config.workspace_dir)

    # ─── Pipeline toggle ────────────────────────────────────────────────────

    def _toggle_path(self) -> Path | None:
        """Resolve the pipeline's enable/disable toggle file.

        :returns: Absolute toggle path, or None when the config sets no
            ``config_file``.
        """
        if not self.config.config_file:
            return None
        path = Path(self.config.config_file)
        if not path.is_absolute():
            path = self.workspace / path
        return path

    def get_pipeline_config(self) -> dict[str, Any]:
        """Read the pipeline toggle file.

        :returns: The toggle document, defaulting to enabled.
        """
        path = self._toggle_path()
        data = _read_json(path) if path is not None else None
        if isinstance(data, dict):
            return data
        return {"enabled": True}

    def is_pipeline_enabled(self) -> bool:
        """Return whether the pipeline is enabled.

        A missing or unreadable toggle file means enabled, matching the tick
        loop's behaviour.

        :returns: True when the pipeline may run.
        """
        return self.get_pipeline_config().get("enabled") is not False

    def set_pipeline_enabled(self, enabled: bool) -> dict[str, Any]:
        """Enable or disable the pipeline by writing its toggle file.

        :param enabled: Desired enabled state.
        :returns: The written toggle document.
        :raises RuntimeError: If the config sets no ``config_file``.
        """
        path = self._toggle_path()
        if path is None:
            raise RuntimeError("This pipeline has no config_file toggle")
        config = self.get_pipeline_config()
        config["enabled"] = enabled
        config["updated_at"] = datetime.now(timezone.utc).isoformat()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        return config

    # ─── Targets and derived state ──────────────────────────────────────────

    def _targets(self) -> list[Target]:
        """Load the pipeline targets (countries) with their per-country config.

        Falls back to the workspace directories when the registry cannot be
        loaded, so the dashboard still renders something useful.

        :returns: List of targets.
        """
        try:
            return load_targets_with_config(self.config.targets)
        except (OSError, ValueError, KeyError):
            pass
        if not self.workspace.is_dir():
            return []
        return [
            Target(name=path.name, config={})
            for path in sorted(self.workspace.iterdir())
            if path.is_dir() and not path.name.startswith(".")
        ]

    def _target_dir(self, target: str) -> Path:
        """Return a target's directory.

        :param target: Target (country) name.
        :returns: Path to ``<workspace>/<target>``.
        """
        return self.workspace / target

    @staticmethod
    def _resolve_target(country: str) -> str:
        """Normalise a country name from the URL to a target name.

        Targets are directory names, so the slug form is the target name. An
        unknown country simply resolves to a target with no data.

        :param country: Country name or slug from the request.
        :returns: The normalised country slug.
        """
        return country.strip().lower().replace(" ", "_")

    def _active_stages(self) -> list:
        """Return the stages the pipeline may run.

        :returns: Enabled stages that are active in the current mode.
        """
        mode = None
        if self.config.mode_file:
            mode_path = Path(self.config.mode_file)
            if not mode_path.is_absolute():
                mode_path = self.workspace / mode_path
            data = _read_json(mode_path)
            if isinstance(data, dict):
                mode = data.get("mode")
        active = []
        for stage in self.config.stages:
            if not stage.enabled:
                continue
            if stage.modes and (mode is None or mode not in stage.modes):
                continue
            active.append(stage)
        return active

    def _derive(self, targets: list[Target]) -> PipelineState:
        """Derive per-target, per-stage state from the filesystem markers.

        The derivation is strictly read-only (``cleanup_orphans=False``) and
        resolves the configured marker-context hook, so the dashboard sees the
        same state a tick would.

        :param targets: Targets to derive state for.
        :returns: The derived pipeline state.
        """
        hook = None
        if self.config.marker_context is not None:
            try:
                hook = resolve_custom_callable(self.config.marker_context.callable)
            except (ImportError, AttributeError, ValueError):
                hook = None
        state = PipelineState(
            workspace_dir=self.workspace,
            stages=self._active_stages(),
            target_lock=self.config.target_lock,
        )
        state.derive(
            [t.name for t in targets],
            target_configs={t.name: t.config for t in targets},
            cleanup_orphans=False,
            marker_context_hook=hook,
        )
        return state

    @staticmethod
    def _active_processing(target_state: TargetState | None) -> tuple[str, StageState] | None:
        """Return the stage a target is currently running, if any.

        A stale processing marker means the agent is gone, so it does not count
        as running.

        :param target_state: Derived state for one target.
        :returns: ``(stage_id, stage_state)``, or None.
        """
        if target_state is None:
            return None
        for stage_id, stage_state in target_state.stage_states.items():
            if stage_state.is_processing and not stage_state.is_stale:
                return stage_id, stage_state
        return None

    def _agent_for_stage(self, stage_id: str) -> str | None:
        """Return the agent a stage dispatches.

        :param stage_id: Stage id.
        :returns: The configured agent name, the fallback for the stage id, or
            None.
        """
        for stage in self.config.stages:
            if stage.id == stage_id:
                agent = stage.action.params.get("agent")
                if isinstance(agent, str) and agent:
                    return agent
                break
        return STAGE_AGENTS.get(stage_id)

    # ─── Country-level readers ──────────────────────────────────────────────

    def _gathered_count(self, target: str) -> int:
        """Count the news links archived for a country today (UTC).

        The gatherer's quota is per country per day, and links are partitioned
        by the day they were saved, so only today's directory is counted.

        :param target: Target (country) name.
        :returns: Number of link files saved today.
        """
        directory = vr.news_links_dir(self._target_dir(target), vr.today_utc())
        if not directory.is_dir():
            return 0
        return sum(1 for path in directory.glob("*.json") if not path.name.startswith("."))

    def _compiled_count(self, target: str) -> int:
        """Count the stories compiled for a country today (UTC).

        :param target: Target (country) name.
        :returns: Number of compiled story files for today.
        """
        return len(vr.load_compiled_stories(self._target_dir(target), vr.today_utc()))

    def _compilation_marker(self, target: str) -> dict[str, Any] | None:
        """Return a country's compilation marker, if present.

        :param target: Target (country) name.
        :returns: The marker dict, or None.
        """
        data = _read_json(self._target_dir(target) / COMPILATION_MARKER)
        return data if isinstance(data, dict) else None

    def _ranked_stories(self, target: str) -> list[dict[str, Any]]:
        """Return the stories of a country's current ranking.

        ``load_ranking`` returns today's ranking or the most recent earlier one,
        which is exactly the set the pipeline is working through, so no
        same-day filter is applied.

        :param target: Target (country) name.
        :returns: Ranking story entries in rank order.
        """
        return vr.ranking_stories(vr.load_ranking(self._target_dir(target)))

    # ─── Story-level readers ────────────────────────────────────────────────

    def _story_state(
        self,
        target: str,
        story: dict[str, Any],
        active_story_id: str = "",
        active: tuple[str, StageState] | None = None,
    ) -> dict[str, Any]:
        """Build the dashboard state dict for one ranked story.

        :param target: Target (country) name.
        :param story: Story entry from ``ranking.json``.
        :param active_story_id: Story the country's active lock points at.
        :param active: The country's running stage, if any.
        :returns: A dict describing the story's state and artefacts.
        """
        story_id = str(story.get("story_id", ""))
        day = str(story.get("date") or "")
        target_dir = self._target_dir(target)

        path = vr.find_story_dir(target_dir, story_id, day or None)
        if path is None:
            path = vr.story_dir(target_dir, story_id, day or None)

        if path.is_dir():
            found = vr.story_artifacts(path)
            state = vr.story_state(story)
            derived = vr.derive_story_state(path)
            if vr.state_priority(derived) > vr.state_priority(state):
                state = derived
            rejection_count = vr.rejection_count(path)
        else:
            found = {"research": False, "article": False, "rejected": False,
                     "published": False, "gave_up": False}
            state = vr.story_state(story)
            rejection_count = 0

        status, status_icon, status_label = STATE_DISPLAY.get(
            state, STATE_DISPLAY[vr.STATE_PENDING]
        )

        is_processing = active is not None and active_story_id == story_id
        processing_info = active[1].processing_data if active is not None and is_processing else None

        return {
            "story_id": story_id,
            "path": str(path),
            "country": target,
            "title": story.get("title_en") or story_id,
            "summary": story.get("summary_en", ""),
            "category": story.get("category", ""),
            "rank": story.get("rank") or 0,
            "article_count": story.get("article_count", 0),
            "state": state,
            "state_updated_at": story.get("state_updated_at", ""),
            "status": status,
            "status_icon": status_icon,
            "status_label": status_label,
            "has_research": found["research"],
            "has_article": found["article"],
            "has_rejected": found["rejected"],
            "has_published": found["published"],
            "has_gave_up": found["gave_up"],
            "is_processing": is_processing,
            "processing_info": processing_info if isinstance(processing_info, dict) else None,
            "rejection_count": rejection_count,
        }

    def _country_stories(
        self,
        target: str,
        target_state: TargetState | None = None,
    ) -> list[dict[str, Any]]:
        """Return the dashboard state for every ranked story of a country.

        :param target: Target (country) name.
        :param target_state: Derived state for the target, when already known.
        :returns: Story state dicts in rank order.
        """
        active = self._active_processing(target_state)
        lock = vr.load_active_story(self._target_dir(target)) or {}
        active_story_id = str(lock.get("story_id", "")) if active is not None else ""
        return [
            self._story_state(target, story, active_story_id, active)
            for story in self._ranked_stories(target)
        ]

    # ─── Active agent and recent ticks ──────────────────────────────────────

    def _active_agent(
        self,
        targets: list[Target],
        state: PipelineState,
    ) -> dict[str, Any] | None:
        """Describe the agent the pipeline is currently running, if any.

        A country's per-stage processing marker means an async agent is running.
        The marker does not record the agent name, so it is recovered from the
        stage config or the queued conversation filename; the story comes from
        ``.active_story``.

        :param targets: Pipeline targets.
        :param state: Derived pipeline state.
        :returns: The active agent dict, or None.
        """
        for target in targets:
            active = self._active_processing(state.target_states.get(target.name))
            if active is None:
                continue
            stage_id, stage_state = active
            data = stage_state.processing_data or {}
            agent = (
                _agent_from_queue_file(data.get("queue_file"))
                or self._agent_for_stage(stage_id)
                or "Unknown"
            )
            lock = vr.load_active_story(self._target_dir(target.name)) or {}
            story_id = str(lock.get("story_id", ""))
            stage = str(lock.get("stage", "")) or stage_id
            title = f"{_display_country(target.name)} — {stage or 'pipeline'}"

            if story_id:
                story = next(
                    (s for s in self._country_stories(target.name, state.target_states.get(target.name))
                     if s["story_id"] == story_id),
                    None,
                )
                if story is not None:
                    title = story["title"]

            started_at = lock.get("locked_at") or _iso_from_timestamp(data.get("timestamp"))

            return {
                "agent": agent,
                "country": target.name,
                "country_name": _display_country(target.name),
                "stage": stage,
                "story_id": story_id,
                "story_title": title,
                "started_at": started_at,
            }
        return None

    def _log_path(self) -> Path | None:
        """Resolve the pipeline's execution log path.

        :returns: Absolute log path, or None when the config sets no
            ``log_file``.
        """
        if not self.config.log_file:
            return None
        path = Path(self.config.log_file)
        if not path.is_absolute():
            path = self.workspace / path
        return path

    def _recent_ticks(self, limit: int = 10) -> list[dict[str, Any]]:
        """Return the most recent pipeline tick summaries from the execution log.

        :param limit: Maximum number of ticks to return.
        :returns: Tick dicts, newest first.
        """
        path = self._log_path()
        if path is None or not path.is_file():
            return []

        ticks: list[dict[str, Any]] = []
        for line in reversed(_tail_lines(path)):
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or event.get("event") != "tick_end":
                continue
            target = str(event.get("target", ""))
            ticks.append({
                "tick_id": event.get("tick_id", ""),
                "target": target,
                "target_name": "all" if target == "*" else _display_country(target),
                "stages_checked": event.get("stages_checked", 0),
                "actions_executed": event.get("actions_executed", 0),
                "failures": event.get("failures", 0),
                "final_status": event.get("final_status", ""),
                "final_stage_id": event.get("final_stage_id", ""),
                "duration_ms": event.get("total_duration_ms", 0),
                "timestamp": event.get("timestamp", ""),
            })
            if len(ticks) >= limit:
                break
        return ticks

    # ─── Public API ─────────────────────────────────────────────────────────

    def get_pipeline_overview(self) -> dict[str, Any]:
        """Get an overview of the whole pipeline across all countries.

        :returns: The dashboard overview dict.
        """
        targets = self._targets()
        state = self._derive(targets)
        countries: dict[str, Any] = {}
        all_stories: list[dict[str, Any]] = []

        for target in targets:
            target_state = state.target_states.get(target.name)
            stories = self._country_stories(target.name, target_state)
            all_stories.extend(stories)

            counts = {story_state: 0 for story_state in STATE_DISPLAY}
            for story in stories:
                counts[story["state"]] = counts.get(story["state"], 0) + 1

            marker = self._compilation_marker(target.name) or {}
            lock = vr.load_active_story(self._target_dir(target.name)) or {}

            countries[target.name] = {
                "name": target.config.get("display_name") or _display_country(target.name),
                "key": target.name,
                "enabled": target.config.get("enabled", True),
                "gathered": self._gathered_count(target.name),
                "compiled": self._compiled_count(target.name),
                "ranked": len(stories),
                "researched": sum(1 for s in stories if s["has_research"]),
                "written": sum(1 for s in stories if s["has_article"] or s["has_published"]),
                "published": counts.get(vr.STATE_PUBLISHED, 0),
                "discarded": counts.get(vr.STATE_DISCARDED, 0),
                "rejected": sum(1 for s in stories if s["has_rejected"]),
                "processing": sum(1 for s in stories if s["is_processing"]),
                "counts": counts,
                "compiled_at": marker.get("compiled_at", ""),
                "active_story": lock.get("story_id", ""),
                "stories": sorted(stories, key=lambda s: (s["rank"], s["story_id"])),
            }

        total = len(all_stories)
        published = sum(1 for s in all_stories if s["state"] == vr.STATE_PUBLISHED)
        discarded = sum(1 for s in all_stories if s["state"] == vr.STATE_DISCARDED)
        processing = sum(1 for s in all_stories if s["is_processing"])
        rejected = sum(1 for s in all_stories if s["has_rejected"])

        return {
            "current_time": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "workspace": str(self.workspace),
            "countries": countries,
            "active_agent": self._active_agent(targets, state),
            "recent_ticks": self._recent_ticks(),
            "stats": {
                "total_stories": total,
                "published": published,
                "discarded": discarded,
                "rejected": rejected,
                "processing": processing,
                "pending": total - published - discarded,
                "total_rejection_count": sum(s["rejection_count"] for s in all_stories),
            },
        }

    def get_country_detail(self, country: str) -> dict[str, Any]:
        """Get the detailed view for a single country.

        :param country: Country name or slug.
        :returns: The country detail dict.
        """
        targets = self._targets()
        target = self._resolve_target(country)
        state = self._derive(targets)
        target_state = state.target_states.get(target)
        stories = self._country_stories(target, target_state)
        marker = self._compilation_marker(target) or {}
        active = self._active_processing(target_state)

        return {
            "country": target,
            "country_name": _display_country(target),
            "gathered": self._gathered_count(target),
            "compiled": self._compiled_count(target),
            "ranked": len(stories),
            "compiled_at": marker.get("compiled_at", ""),
            "compiled_links": marker.get("link_count", 0),
            "active_story": vr.load_active_story(self._target_dir(target)),
            "processing": active[1].processing_data if active is not None else None,
            "stories": sorted(stories, key=lambda s: (s["rank"], s["story_id"])),
        }

    def get_story_detail(self, story_id: str, country: str | None = None) -> dict[str, Any]:
        """Get the detailed view for a single story.

        :param story_id: Story identifier (exact, or a unique suffix).
        :param country: Optional country slug to disambiguate the lookup.
        :returns: The story detail dict, or ``{"error": ...}`` when not found.
        """
        targets = self._targets()
        candidates = (
            [self._resolve_target(country)] if country
            else [t.name for t in targets]
        )
        state = self._derive(targets)

        story = None
        for target in candidates:
            stories = self._country_stories(target, state.target_states.get(target))
            story = next((s for s in stories if s["story_id"] == story_id), None)
            if story is None:
                matches = [s for s in stories if s["story_id"].endswith(story_id)]
                if len(matches) == 1:
                    story = matches[0]
            if story is not None:
                break

        if story is None:
            return {"error": f"Story not found: {story_id}"}

        story_dir = Path(story["path"])
        published = _read_json(story_dir / "published.json")

        return {
            "story": story,
            "story_json": _read_json(story_dir / "story.json"),
            "article_metadata": _read_json(story_dir / "article_metadata.json"),
            "published": published if isinstance(published, dict) else None,
            "research_content": _read_text(story_dir / "research.md"),
            "article_content": _read_text(story_dir / "article.md"),
            "rejected_content": _read_text(story_dir / "rejected-article.md"),
            "revision_notes": _read_text(story_dir / "revision-notes.md"),
            "rejection_log": _normalise_rejection_log(_read_json(story_dir / "rejection_log.json")),
        }
