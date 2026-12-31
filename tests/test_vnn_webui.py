"""Tests for the VNN dashboard data layer (``VNN-webui/services/vnn_service.py``)."""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

WEBUI_DIR = Path(__file__).resolve().parents[1] / "VNN-webui"
if str(WEBUI_DIR) not in sys.path:
    sys.path.insert(0, str(WEBUI_DIR))

from services import vnn_service
from services.vnn_service import VNNService

from cronpypeline.plugins.vnn_ranking import today_utc

STAGES = [
    {
        "id": "gathering",
        "name": "Gathering",
        "trigger": {"type": "custom", "callable": "cronpypeline.plugins.vnn_plugin.detect_gathering_needed"},
        "action": {"type": "custom", "params": {"callable": "cronpypeline.plugins.vnn_prompts.queue_gather_agent", "agent": "NewsGathererAgent"}},
        "markers": {"processing": {"type": "json", "name": ".processing_gathering", "content": {}}},
        "timeout_minutes": 30,
        "max_retries": 3,
    },
    {
        "id": "ranking",
        "name": "Ranking",
        "trigger": {"type": "custom", "callable": "cronpypeline.plugins.vnn_plugin.detect_ranking_needed"},
        "action": {"type": "custom", "params": {"callable": "cronpypeline.plugins.vnn_prompts.queue_ranking_agent", "agent": "RankingAgent"}},
        "markers": {
            "completion_signal": {"type": "file", "name": "ranking.json", "directory": "{ranking_dir}"},
            "processing": {"type": "json", "name": ".processing_ranking", "content": {}},
        },
        "timeout_minutes": 20,
        "max_retries": 3,
    },
    {
        "id": "research",
        "name": "Research",
        "trigger": {"type": "custom", "callable": "cronpypeline.plugins.vnn_plugin.detect_research_needed"},
        "action": {"type": "custom", "params": {"callable": "cronpypeline.plugins.vnn_prompts.queue_research_agent", "agent": "NewsResearchAgent"}},
        "markers": {
            "completion": {"type": "file", "name": "research.md", "directory": "{active_story_dir}"},
            "processing": {"type": "json", "name": ".processing_research", "content": {}},
        },
        "timeout_minutes": 20,
        "max_retries": 3,
    },
    {
        "id": "publishing",
        "name": "Publishing",
        "trigger": {"type": "custom", "callable": "cronpypeline.plugins.vnn_plugin.detect_publishing_needed"},
        "action": {"type": "custom", "params": {"callable": "cronpypeline.plugins.vnn_prompts.queue_publishing_agent", "agent": "ArticlePublisherAgent"}},
        "markers": {
            "completion": {"type": "file", "name": "published.json", "directory": "{active_story_dir}"},
            "processing": {"type": "json", "name": ".processing_publishing", "content": {}},
        },
        "timeout_minutes": 20,
        "max_retries": 3,
    },
]


def _config(workspace: Path, **overrides) -> dict:
    """Build a VNN pipeline config dict pointing at a temporary workspace."""
    config = {
        "name": "vnn-test",
        "workspace_dir": str(workspace),
        "lock_file": ".VNN/pipeline.lock",
        "log_file": ".VNN/execution_log.jsonl",
        "config_file": ".VNN/pipeline_config.json",
        "target_lock": True,
        "marker_context": {"callable": "cronpypeline.plugins.vnn_plugin.vnn_marker_context"},
        "targets": {
            "type": "registry",
            "file": str(workspace / "countries.json"),
            "key": "countries",
            "filter": {"enabled": True},
        },
        "stages": STAGES,
    }
    config.update(overrides)
    return config


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """Create a VNN workspace with a country registry."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    no_posts = str(tmp_path / "no-posts")
    (ws / "countries.json").write_text(json.dumps({"countries": [
        {"name": "belgium", "display_name": "Belgium", "enabled": True,
         "posts_dir": no_posts, "max_rejections": 99},
        {"name": "china", "display_name": "China", "enabled": True,
         "posts_dir": no_posts, "max_rejections": 99},
        {"name": "disabled_country", "display_name": "Disabled", "enabled": False},
    ]}), encoding="utf-8")
    return ws


@pytest.fixture
def service(workspace: Path) -> VNNService:
    """Build a service over the temporary workspace."""
    config_path = workspace.parent / "vnn_pipeline.json"
    config_path.write_text(json.dumps(_config(workspace)), encoding="utf-8")
    return VNNService(config_path)


def _write_ranking(workspace: Path, country: str, day: str, stories: list[dict]) -> Path:
    """Write a country's ranking file for a day."""
    path = workspace / country / "rankings" / day[:4] / day[4:6] / day[6:8] / "ranking.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "date": day, "country": country, "version": 1, "stories": stories,
    }), encoding="utf-8")
    return path


def _story_dir(workspace: Path, country: str, day: str, story_id: str) -> Path:
    """Create and return a story directory for a day."""
    path = workspace / country / "stories" / day[:4] / day[4:6] / day[6:8] / story_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def _story(story_id: str, day: str, state: str = "pending", **fields) -> dict:
    """Build a ranking story entry."""
    return {
        "rank": fields.pop("rank", 1),
        "story_id": story_id,
        "date": day,
        "title_en": fields.pop("title_en", f"Title {story_id}"),
        "summary_en": fields.pop("summary_en", "Summary"),
        "category": fields.pop("category", "Politics"),
        "article_count": fields.pop("article_count", 2),
        "state": state,
        **fields,
    }


# ─── Pure helpers ───────────────────────────────────────────────────────────


def test_agent_from_queue_file():
    """The agent name is recovered from the queued conversation filename."""
    assert vnn_service._agent_from_queue_file(
        "/q/ArticlePublisherAgent_20261203_115803_357484.json"
    ) == "ArticlePublisherAgent"
    assert vnn_service._agent_from_queue_file("/q/NewsResearchAgent_20261203_115803_1.json") == "NewsResearchAgent"
    assert vnn_service._agent_from_queue_file("/q/broken.json") is None
    assert vnn_service._agent_from_queue_file(None) is None


def test_iso_from_timestamp():
    """Epoch timestamps and ISO strings both normalise to ISO-8601."""
    assert vnn_service._iso_from_timestamp(0) == "1970-01-01T00:00:00+00:00"
    assert vnn_service._iso_from_timestamp("2026-12-03T11:00:00+00:00") == "2026-12-03T11:00:00+00:00"
    assert vnn_service._iso_from_timestamp(None) == ""
    assert vnn_service._iso_from_timestamp("not-a-number") == "not-a-number"


def test_normalise_rejection_log_maps_timestamp_to_rejected_at():
    """``log_rejection`` writes ``timestamp``; the template renders ``rejected_at``."""
    log = vnn_service._normalise_rejection_log([
        {"timestamp": 0, "reason": "too short", "stage_id": "publishing", "story_id": "story_a"},
    ])
    assert log == [{
        "rejected_at": "1970-01-01T00:00:00+00:00",
        "reason": "too short",
        "stage_id": "publishing",
    }]
    assert vnn_service._normalise_rejection_log(None) is None
    assert vnn_service._normalise_rejection_log({"not": "a list"}) is None


def test_tail_lines_drops_partial_first_line(tmp_path: Path):
    """A tail read that starts mid-line must not yield a truncated entry."""
    path = tmp_path / "log.jsonl"
    path.write_text("".join(f'{{"n": {i}}}\n' for i in range(50)), encoding="utf-8")
    lines = vnn_service._tail_lines(path, max_bytes=40)
    assert lines
    for line in lines:
        json.loads(line)
    assert lines[-1] == '{"n": 49}'


# ─── Overview ───────────────────────────────────────────────────────────────


def test_overview_uses_ranking_from_an_earlier_day(service: VNNService, workspace: Path):
    """A ranking from a previous day is still the ranking the pipeline works on."""
    day = "20261230"
    _write_ranking(workspace, "belgium", day, [
        _story("story_a", day, "published", rank=1),
        _story("story_b", day, "pending", rank=2),
    ])

    overview = service.get_pipeline_overview()

    assert overview["countries"]["belgium"]["ranked"] == 2
    assert overview["stats"]["total_stories"] == 2
    assert [s["story_id"] for s in overview["countries"]["belgium"]["stories"]] == ["story_a", "story_b"]


def test_overview_skips_disabled_countries(service: VNNService):
    """The registry's ``enabled: true`` filter is honoured."""
    countries = service.get_pipeline_overview()["countries"]
    assert set(countries) == {"belgium", "china"}
    assert countries["belgium"]["name"] == "Belgium"


def test_overview_counts_todays_links_and_compiled_stories(service: VNNService, workspace: Path):
    """Gathered and compiled counts are scoped to today (UTC)."""
    today = today_utc()
    links = workspace / "belgium" / "news_links" / today[:4] / today[4:6] / today[6:8]
    links.mkdir(parents=True)
    (links / "link1.json").write_text("{}", encoding="utf-8")
    (links / "link2.json").write_text("{}", encoding="utf-8")
    compiled = workspace / "belgium" / "compiled_stories" / today[:4] / today[4:6] / today[6:8]
    compiled.mkdir(parents=True)
    (compiled / "story_c.json").write_text(json.dumps({"story_id": "story_c"}), encoding="utf-8")

    belgium = service.get_pipeline_overview()["countries"]["belgium"]

    assert belgium["gathered"] == 2
    assert belgium["compiled"] == 1


# ─── Story state ────────────────────────────────────────────────────────────


def test_story_state_reads_the_storys_own_day(service: VNNService, workspace: Path):
    """A story ranked on an earlier day resolves to that day's directory."""
    day = "20261230"
    _write_ranking(workspace, "belgium", day, [_story("story_a", day, "writing")])
    path = _story_dir(workspace, "belgium", day, "story_a")
    (path / "research.md").write_text("# research", encoding="utf-8")
    (path / "article.md").write_text("# article", encoding="utf-8")

    story = service.get_country_detail("belgium")["stories"][0]

    assert story["path"] == str(path)
    assert story["has_research"] is True
    assert story["has_article"] is True
    # article.md present → the filesystem says publishing, ahead of "writing"
    assert story["state"] == "publishing"
    assert story["status_label"] == "Publishing"


def test_published_story_keeps_its_ranking_state(service: VNNService, workspace: Path):
    """A published story is not downgraded by the artefacts on disk."""
    day = "20261230"
    _write_ranking(workspace, "belgium", day, [_story("story_a", day, "published")])
    path = _story_dir(workspace, "belgium", day, "story_a")
    (path / "article.md").write_text("# article", encoding="utf-8")
    (path / "published.json").write_text(json.dumps({"published_at": "2026-12-30T10:00:00+00:00"}), encoding="utf-8")

    story = service.get_country_detail("belgium")["stories"][0]

    assert story["state"] == "published"
    assert story["has_published"] is True


def test_story_without_directory_is_pending(service: VNNService, workspace: Path):
    """A ranked story that has not been started yet still renders."""
    day = "20261230"
    _write_ranking(workspace, "belgium", day, [_story("story_a", day, "pending")])

    story = service.get_country_detail("belgium")["stories"][0]

    assert story["state"] == "pending"
    assert story["has_research"] is False
    assert story["rejection_count"] == 0


# ─── Active agent ───────────────────────────────────────────────────────────


def _start_processing(workspace: Path, country: str, day: str, story_id: str, stage: str) -> Path:
    """Write a per-stage processing marker and the active story lock."""
    queue_dir = workspace / "queue"
    queue_dir.mkdir(exist_ok=True)
    queue_file = queue_dir / "ArticlePublisherAgent_20261231_120000_000001.json"
    queue_file.write_text("{}", encoding="utf-8")
    (workspace / country / f".processing_{stage}").write_text(json.dumps({
        "retry_count": 0,
        "queue_file": str(queue_file),
        "entry_id": queue_file.name,
        "async": True,
        "timestamp": datetime.now(timezone.utc).timestamp(),
    }), encoding="utf-8")
    (workspace / country / ".active_story").write_text(json.dumps({
        "story_id": story_id,
        "story_dir": str(_story_dir(workspace, country, day, story_id)),
        "story_date": day,
        "stage": stage,
        "locked_at": "2026-12-31T12:00:00+00:00",
    }), encoding="utf-8")
    return queue_file


def test_active_agent_comes_from_the_processing_marker(service: VNNService, workspace: Path):
    """The running stage and its queued agent are surfaced on the dashboard."""
    day = "20261230"
    _write_ranking(workspace, "belgium", day, [_story("story_a", day, "pending")])
    _story_dir(workspace, "belgium", day, "story_a")
    _start_processing(workspace, "belgium", day, "story_a", "publishing")

    overview = service.get_pipeline_overview()

    assert overview["active_agent"] == {
        "agent": "ArticlePublisherAgent",
        "country": "belgium",
        "country_name": "Belgium",
        "stage": "publishing",
        "story_id": "story_a",
        "story_title": "Title story_a",
        "started_at": "2026-12-31T12:00:00+00:00",
    }
    assert overview["countries"]["belgium"]["processing"] == 1
    assert overview["countries"]["belgium"]["stories"][0]["is_processing"] is True


def test_stale_processing_marker_is_not_an_active_agent(service: VNNService, workspace: Path):
    """A marker whose queue file is gone means the agent finished."""
    day = "20261230"
    _write_ranking(workspace, "belgium", day, [_story("story_a", day, "pending")])
    _story_dir(workspace, "belgium", day, "story_a")
    queue_file = _start_processing(workspace, "belgium", day, "story_a", "publishing")
    queue_file.unlink()

    overview = service.get_pipeline_overview()

    assert overview["active_agent"] is None
    assert overview["countries"]["belgium"]["processing"] == 0


# ─── Recent ticks ───────────────────────────────────────────────────────────


def test_recent_ticks_are_read_newest_first(service: VNNService, workspace: Path):
    """Only ``tick_end`` events are listed, newest first."""
    log = workspace / ".VNN" / "execution_log.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text("\n".join(json.dumps(entry) for entry in [
        {"event": "tick_start", "tick_id": "t1", "target": "belgium"},
        {"event": "tick_end", "tick_id": "t1", "target": "belgium", "final_status": "no_work",
         "stages_checked": 4, "actions_executed": 0, "failures": 0, "total_duration_ms": 12,
         "timestamp": "2026-12-31T10:00:00+00:00"},
        {"event": "tick_end", "tick_id": "t2", "target": "*", "final_status": "action_executed",
         "stages_checked": 4, "actions_executed": 1, "failures": 0, "total_duration_ms": 34,
         "final_stage_id": "publishing", "timestamp": "2026-12-31T11:00:00+00:00"},
    ]) + "\n", encoding="utf-8")

    ticks = service.get_pipeline_overview()["recent_ticks"]

    assert [t["tick_id"] for t in ticks] == ["t2", "t1"]
    assert ticks[0]["target_name"] == "all"
    assert ticks[0]["final_stage_id"] == "publishing"
    assert ticks[1]["target_name"] == "Belgium"
    assert ticks[1]["duration_ms"] == 12


# ─── Toggle ─────────────────────────────────────────────────────────────────


def test_toggle_defaults_to_enabled_without_a_file(service: VNNService):
    """A missing toggle file means enabled, matching the tick loop."""
    assert service.is_pipeline_enabled() is True
    assert service.get_pipeline_config() == {"enabled": True}


def test_toggle_writes_the_config_file(service: VNNService, workspace: Path):
    """Enabling and disabling writes the pipeline's config_file."""
    service.set_pipeline_enabled(False)

    toggle = workspace / ".VNN" / "pipeline_config.json"
    assert json.loads(toggle.read_text(encoding="utf-8"))["enabled"] is False
    assert service.is_pipeline_enabled() is False

    service.set_pipeline_enabled(True)
    assert json.loads(toggle.read_text(encoding="utf-8"))["enabled"] is True
    assert service.is_pipeline_enabled() is True


def test_toggle_without_config_file_raises(workspace: Path):
    """A pipeline without a config_file cannot be toggled."""
    config_path = workspace.parent / "no-toggle.json"
    config_path.write_text(json.dumps(_config(workspace, config_file=None)), encoding="utf-8")

    with pytest.raises(RuntimeError):
        VNNService(config_path).set_pipeline_enabled(False)


# ─── Story detail ───────────────────────────────────────────────────────────


def test_story_detail_reads_artefacts_and_rejection_log(service: VNNService, workspace: Path):
    """The story detail view exposes the article, research and rejection history."""
    day = "20261230"
    _write_ranking(workspace, "belgium", day, [_story("story_a", day, "writing")])
    path = _story_dir(workspace, "belgium", day, "story_a")
    (path / "research.md").write_text("# research", encoding="utf-8")
    (path / "article.md").write_text("# article", encoding="utf-8")
    (path / "rejected-article.md").write_text("# rejected", encoding="utf-8")
    (path / "revision-notes.md").write_text("too short", encoding="utf-8")
    (path / "rejection_log.json").write_text(json.dumps([
        {"timestamp": 0, "reason": "too short", "stage_id": "publishing", "story_id": "story_a"},
    ]), encoding="utf-8")

    detail = service.get_story_detail("story_a", "belgium")

    assert detail["article_content"] == "# article"
    assert detail["research_content"] == "# research"
    assert detail["rejected_content"] == "# rejected"
    assert detail["revision_notes"] == "too short"
    assert detail["rejection_log"] == [{
        "rejected_at": "1970-01-01T00:00:00+00:00",
        "reason": "too short",
        "stage_id": "publishing",
    }]
    assert detail["story"]["rejection_count"] == 1


def test_story_detail_accepts_a_unique_suffix(service: VNNService, workspace: Path):
    """A partial story id resolves when it is unambiguous."""
    day = "20261230"
    _write_ranking(workspace, "belgium", day, [_story("story_abc123", day, "pending")])

    detail = service.get_story_detail("abc123", "belgium")

    assert detail["story"]["story_id"] == "story_abc123"


def test_story_detail_returns_an_error_when_missing(service: VNNService):
    """An unknown story id yields an error dict, not an exception."""
    assert service.get_story_detail("story_nope", "belgium") == {"error": "Story not found: story_nope"}


def test_country_detail_for_an_unknown_country_is_empty(service: VNNService):
    """An unknown country renders an empty detail view."""
    detail = service.get_country_detail("atlantis")

    assert detail["country"] == "atlantis"
    assert detail["stories"] == []
    assert detail["ranked"] == 0
