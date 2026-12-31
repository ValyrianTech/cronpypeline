# Valyrian News Network (VNN) Pipeline

> How the VNN pipeline turns raw news from local sources into published articles.

## Overview

The VNN pipeline turns raw news from local sources into published articles on the
Valyrian News Network website. It runs on **cronpypeline**, a filesystem-state-driven
pipeline runner: every tick re-derives state from the filesystem, so the pipeline is
crash-safe and needs no database.

The pipeline is **country-scoped**. Every country is a *target*: a directory inside the
VNN workspace that holds all of that country's state. Everything that grows without
bound is partitioned by day, so a country directory stays navigable after a year of
operation.

```
<workspace>/
├── countries.json                                  # country registry (pipeline targets)
├── .VNN/
│   ├── execution_log.jsonl                         # pipeline tick log
│   ├── pipeline.lock                               # pipeline lock
│   └── pipeline_config.json                        # enable/disable toggle
└── <country>/
    ├── rankings/<YYYY>/<MM>/<DD>/ranking.json      # ranked compiled stories + their state
    ├── compiled_stories/<YYYY>/<MM>/<DD>/          # story_<id>.json produced by the compiler
    ├── stories/<YYYY>/<MM>/<DD>/<story_id>/        # research.md, article.md, published.json, ...
    ├── news_links/<YYYY>/<MM>/<DD>/                # archived links waiting to be compiled
    ├── .active_story                               # story currently being worked on
    ├── .processing_<stage>                         # per-stage processing marker
    ├── compilation_metadata.json                   # written when a compilation finishes
    └── gather_state.json                           # today's gather attempts (cost cap)
```

Story ids stay date-free: the day lives in the path, so ids embedded in published
article front matter never change. Each ranking entry records the day its story was
compiled, which is what lets a story directory be located without scanning the tree.

The workspace is whatever the config's `workspace_dir` says; nothing in the pipeline
assumes a particular location. The config is `configs/vnn_pipeline.json`.

### Stages

```
┌────────────┐   ┌─────────────┐   ┌──────────┐   ┌─────────┐   ┌─────────┐   ┌────────────┐   ┌──────────┐
│  GATHERING │──▶│ COMPILATION │──▶│ RANKING  │──▶│RESEARCH │──▶│ WRITING │──▶│ PUBLISHING │──▶│ REVISION │
│NewsGatherer│   │NewsCompiler │   │RankingAg.│   │NewsRes. │   │Writer   │   │Publisher   │   │Revision  │
└────────────┘   └─────────────┘   └──────────┘   └─────────┘   └─────────┘   └────────────┘   └──────────┘
                                                                                     │ reject        ▲
                                                                                     └───────────────┘
```

Stages are evaluated in the order they appear in the config (`gathering`, `ranking`,
`compilation`, `research`, `writing`, `publishing`, `revision`); the first stage whose
trigger fires dispatches one agent. `target_lock: true` means only one stage runs per
country at a time.

The diagram above shows the *data* flow, which is not quite the config order: `ranking`
is listed before `compilation`, but its trigger needs unranked compiled stories, so on a
country with no compiled stories yet only compilation can fire. The triggers make the
data order self-enforcing.

| Stage | Trigger | Agent | Completion marker | Processing marker |
|-------|---------|-------|-------------------|-------------------|
| `gathering` | `gather_time` (UTC) passed, today's links < `gather_target_links`, attempts < `gather_max_attempts` | `NewsGathererAgent` | none (self-limiting via the daily quota) | `.processing_gathering` |
| `ranking` | ≥ `min_new_stories` (default 1) unranked compiled stories | `RankingAgent` | `ranking.json` in `{ranking_dir}` | `.processing_ranking` |
| `compilation` | ≥ `min_links` (10) links, or ≥ `min_new_links` (5) links not yet compiled | `NewsCompilerAgent` | `compilation_metadata.json` | `.processing_compilation` |
| `research` | active story has no `research.md` | `NewsResearchAgent` | `research.md` in `{active_story_dir}` | `.processing_research` |
| `writing` | active story has research but no article | `ArticleWriterAgent` | `article.md` in `{active_story_dir}` | `.processing_writing` |
| `publishing` | active story has an article, not published | `ArticlePublisherAgent` | `published.json` in `{active_story_dir}` | `.processing_publishing` |
| `revision` | active story rejected, rejection count < `max_rejections` (5) | `ArticleRevisionAgent` | none (the revised `article.md` moves the lock back to `publishing`) | `.processing_revision` |

Every stage declares its own processing marker, so a marker left behind by an agent
that died only gates that stage's triggers. A marker is treated as stale (not
processing) once it is older than the stage's `timeout_minutes`, or when its
`queue_file` is gone and no reminder is waiting in the queue directory. That
queue-file rule is what normally clears a stage: the queue monitor deletes the entry
as soon as the agent's conversation ends, so the marker goes stale and the stage is
re-evaluated on the next tick. (The skill scripts still unlink a legacy `.processing`
marker, which the pipeline no longer writes; it is harmless.)

The `{active_story_dir}` and `{ranking_dir}` marker variables come from the
`marker_context` hook (`vnn_marker_context`), which resolves the story the pipeline
should work on and the date partition of the current ranking.

### Story states

`ranking.json` records each story's progress:

```
pending → researching → writing → publishing → published
                                              ↘ discarded (terminal)
```

The pipeline never rolls a state back; `sync_story_states` only promotes. A story that
exhausts its rejection budget gets a `.gave_up` marker and is discarded, so it stops
pinning the country's `.active_story` lock.

### Enabling and disabling

The config sets `config_file: .VNN/pipeline_config.json`. Writing
`{"enabled": false}` there makes every tick return `DISABLED` without touching the
workspace; a missing or unreadable file means enabled. The dashboard's pause/resume
button writes exactly this file.

---

## Running it

In the Serendipity container the pipeline runs from cron, once a minute:

```cron
* * * * * . /etc/container.env; cd /cronpypeline && .venv/bin/python -m cronpypeline --config configs/vnn_pipeline.json >> /var/log/cronpypeline_vnn.log 2>&1
```

Locally:

```bash
cd /path/to/cronpypeline
.venv/bin/python -m cronpypeline --config configs/vnn_pipeline.json --verbose
.venv/bin/python -m cronpypeline --config configs/vnn_pipeline.json --status
.venv/bin/python -m cronpypeline --config configs/vnn_pipeline.json --dry-run
```

The pipeline config lives at `cronpypeline/configs/vnn_pipeline.json`.

---

## Stage 1: News Gathering

**Trigger:** `detect_gathering_needed` — the country's daily gather time has passed
**Agent:** `NewsGathererAgent`
**Skill:** `news-gatherer` (Serendipity)

### Purpose

Collect current news links from local sources for each country. Simulates the "front
page" that a resident would see in their daily news feed.

Gathering is the pipeline's entry point: it replaces the per-country scheduled tasks
that used to kick the news gatherer off at a fixed time. The stage fires once the
country's `gather_time` (UTC) has passed and stops firing once the day's link quota is
met, so it is self-limiting without needing a completion marker. A country without a
`gather_time` never gathers, which is how targets with no news sources (e.g.
`international`) stay inert.

The attempt cap (`gather_max_attempts`, default 3) bounds the cost of a gatherer that
keeps failing. The stage deliberately has no give-up marker — a permanent wedge would
stop a daily stage forever — so without the cap the trigger would re-queue the agent on
every tick. Attempts are counted in `gather_state.json`, which is date-stamped and
resets on the next UTC day.

### Schedule (UTC)

Per country, from the registry (`countries.json`):

| Country | `gather_time` | Language(s) |
|---------|---------------|-------------|
| China | 04:00 | Mandarin Chinese (Simplified) |
| Belgium | 11:00 | Dutch (Flemish), French, German |
| United States | 17:00 | English |
| International | — | (no gathering) |

### Workflow

1. Agent receives the queued prompt with country and language
2. Uses browser tool to scrape local news websites
3. Extracts headlines, URLs, categories
4. Checks for duplicates via `list_saved_links.py`
5. Saves new links via `save_news_link.py`

### Output

```
<workspace>/<country>/news_links/<YYYY>/<MM>/<DD>/
├── abc123def_142536.json
└── xyz789ghi_152637.json
```

### Helper Scripts

| Script | Purpose |
|--------|---------|
| `save_news_link.py` | Save a news link with metadata |
| `list_saved_links.py` | List links or check for duplicates |

---

## Stage 2: Ranking

**Trigger:** `detect_ranking_needed` — enough unranked compiled stories
**Agent:** `RankingAgent`
**Skill:** `news-ranking` (Serendipity)

### Purpose

Order the country's compiled stories from most to least newsworthy. A single agent does
the sorting; there is no multi-agent consensus step.

### Workflow

1. The pipeline builds a prompt listing the unranked compiled stories
2. The agent decides the order
3. `save_ranking.py --country <country> --order <id>,<id>,...` validates the order and
   writes `rankings/<YYYY>/<MM>/<DD>/ranking.json`

### Output

```json
{
  "date": "20261021",
  "country": "belgium",
  "version": 1,
  "last_updated": "2026-10-21T09:00:00+00:00",
  "stories": [
    {
      "rank": 1,
      "story_id": "story_ac03c622",
      "date": "20261021",
      "title_en": "...",
      "summary_en": "...",
      "category": "politics",
      "article_count": 3,
      "file_path": "<country>/compiled_stories/2026/10/21/story_ac03c622.json",
      "state": "pending",
      "ranked_at": "2026-10-21T09:00:00+00:00"
    }
  ]
}
```

`save_ranking.py` refuses unknown, duplicated or missing story ids, and preserves the
`state` of stories that were already ranked so a re-rank never resets article progress.
Rankings are kept per day, so yesterday's ranking is preserved instead of being
overwritten; `load_ranking` prefers the requested day and falls back to the most recent
earlier ranking, so a story still in progress after midnight is not lost.

### Helper Scripts

| Script | Purpose |
|--------|---------|
| `save_ranking.py` | Validate and write the country's `ranking.json` |

---

## Stage 3: News Compiling

**Trigger:** `detect_compilation_needed` — enough archived links
**Agent:** `NewsCompilerAgent`
**Skill:** `news-compiler` (Serendipity)

### Purpose

Group archived links into stories. Each story is a cluster of articles covering the
same specific event.

A first compilation needs `min_links` (10) links; a recompilation needs `min_new_links`
(5) links that were not part of the previous compilation. The stage is skipped while
its own agent is still running: the pending-link count only drops once the agent writes
`compilation_metadata.json`, so without that gate the retry budget would be exhausted
and the stage would give up before the agent could finish.

### Workflow

1. `load_articles.py --country <country>` reads the links not yet compiled
2. The agent groups related links into stories
3. `save_story.py` writes each story to `compiled_stories/<YYYY>/<MM>/<DD>/story_<id>.json`
4. The agent writes `compilation_metadata.json` to mark the compilation complete

### Output

```
<workspace>/<country>/compiled_stories/<YYYY>/<MM>/<DD>/
├── story_ac03c622.json
└── story_3260b7f5.json
```

### Helper Scripts

| Script | Purpose |
|--------|---------|
| `load_articles.py` | Load archived links (excludes already-compiled ones) |
| `save_story.py` | Save a compiled story |
| `list_stories.py` | List compiled stories (`--unranked` for new ones) |
| `add_articles_to_story.py` | Add articles to an existing story |
| `merge_stories.py` | Merge two stories |
| `remove_article.py` | Remove an article by URL |

---

## Stage 4: Research

**Trigger:** `detect_research_needed` — active story has no `research.md`
**Agent:** `NewsResearchAgent`
**Skill:** `news-research` (Serendipity)

### Workflow

1. `load_next_story.py --country <country>` picks the highest-ranked story that still
   needs work, creates `stories/<YYYY>/<MM>/<DD>/<story_id>/`, copies the compiled story
   into it and claims `.active_story`
2. The agent researches the story
3. `save_research.py --complete` writes `research.md`

### Helper Scripts

| Script | Purpose |
|--------|---------|
| `load_next_story.py` | Load (and claim) the next story to research |
| `save_research.py` | Append or edit `research.md` |
| `save_media_link.py` | Record an image/video URL in `media_links.json` |
| `discard_story.py` | Remove a bad story from the ranking and delete its directory |

---

## Stage 5: Writing

**Trigger:** `detect_writing_needed` — active story has research but no article
**Agent:** `ArticleWriterAgent`
**Skill:** `article-writer` (Serendipity)

### Workflow

1. `load_story.py --country <country>` reads the active story, its research and media
2. The agent writes the article
3. `save_article.py` writes `article.md` and advances the lock to the `publishing`
   stage

### Helper Scripts

| Script | Purpose |
|--------|---------|
| `load_story.py` | Load the active story + research |
| `save_article.py` | Save `article.md` (+ optional SEO metadata) |
| `reset_story.py` | Remove generated files so a story can be re-processed |

---

## Stage 6: Publishing

**Trigger:** `detect_publishing_needed` — active story has an article, not published
**Agent:** `ArticlePublisherAgent`
**Skill:** `article-publisher` (Serendipity)

### Workflow

1. `load_article.py --country <country>` reads the active article
2. The agent reviews it against the quality bar
3. Accept → `publish_article.py` posts to the VNN Publish API, writes `published.json`,
   releases `.active_story` and marks the story `published`
4. Reject → `reject_article.py` renames the article to `rejected-article.md`, writes
   `revision-notes.md`, appends to `rejection_log.json` and moves the lock to `revision`

A story whose article was copied into the content repository but whose commit failed
(so `published.json` was never written) is recognised by the `posts_dir` reconciliation
in `_is_finished`, which writes the missing marker instead of re-queueing the publisher
forever.

### Helper Scripts

| Script | Purpose |
|--------|---------|
| `load_article.py` | Load the active article |
| `publish_article.py` | Publish via the VNN Publish API |
| `reject_article.py` | Reject an article with a reason |

---

## Stage 7: Revision

**Trigger:** `detect_revision_needed` — active story rejected, below `max_rejections`
**Agent:** `ArticleRevisionAgent`
**Skill:** `article-revision` (Serendipity)

### Workflow

1. `load_rejected_article.py --country <country>` reads the rejected article, the
   revision notes, the research and the rejection history
2. The agent addresses every point raised by the publisher
3. `save_revised_article.py` writes `article.md`, removes the rejection files and moves
   the lock back to `publishing`

Once a story reaches `max_rejections` (default 5) the revision stage stops firing.
`discard_exhausted_stories_hook` then writes `.gave_up`, the ranking sync derives
`discarded`, and the `.active_story` lock is released — all within the same tick — so
the story cannot pin the country forever.

### Helper Scripts

| Script | Purpose |
|--------|---------|
| `load_rejected_article.py` | Load the rejected article + context |
| `save_revised_article.py` | Save the revised article |

---

## Pipeline Hooks

| Hook | Purpose |
|------|---------|
| `vnn_pre_tick` | Composite: skips the tick while the conversation queue has entries (`queue_empty_global`), discards stories whose rejection budget is exhausted, reconciles `ranking.json` with the story directories (`sync_story_states`), releases a lock left behind by a finished story, and resolves stories that have both `article.md` and `rejected-article.md` (by mtime) |
| `vnn_post_tick` | Appends to the active story's `rejection_log.json` when it has a `rejected-article.md` |
| `vnn_marker_context` | Supplies `{active_story}`, `{active_story_dir}` and `{ranking_dir}` to the stage markers |

---

## Shared Path Helpers

Two modules implement the same layout, one on each side of the queue:

- **Pipeline side:** `cronpypeline/plugins/vnn_ranking.py` — `ranking_path`,
  `stories_dir`, `compiled_dir`, `news_links_dir`, `active_story_path`, `story_dir`,
  `find_story_dir`, `load_ranking`, `write_ranking`, `ranking_stories`,
  `set_story_state`, `load_active_story`, `write_active_story`, `clear_active_story`,
  `story_artifacts`, `derive_story_state`, `rejection_count`.
- **Agent side:** `apps/Serendipity/skills/vnn_paths.py` in the Spellbook repo — the
  same paths and ranking helpers for the skill scripts that run inside the agents.

---

## Dashboard

The VNN dashboard lives in this repository (`VNN-webui/`), next to the pipeline it
monitors. It reads the pipeline config (`configs/vnn_pipeline.json`) for the workspace,
targets, stages, log file and toggle, derives per-stage state with
`cronpypeline.state.PipelineState`, and reads the country/story layout through
`cronpypeline.plugins.vnn_ranking`. See `VNN-webui/README.md`.
