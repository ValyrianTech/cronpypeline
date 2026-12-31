# VNN dashboard

A FastAPI + Jinja2 dashboard for the Valyrian News Network pipeline.

It is a read-only view over the pipeline's filesystem state, plus one
interaction: an **enable/disable toggle** that writes `{"enabled": true|false}`
to the pipeline's `config_file` — the same toggle the tick loop checks.

All state is read through cronpypeline, so the dashboard shows exactly what a
tick sees:

- `cronpypeline.config.PipelineConfig` — workspace, targets, stages, log file
- `cronpypeline.state.PipelineState` — per-stage complete / processing / stale /
  given-up / rejected, derived from the configured markers
- `cronpypeline.plugins.vnn_ranking` — the country and story layout
  (`rankings/<YYYY>/<MM>/<DD>/ranking.json`, `stories/<YYYY>/<MM>/<DD>/<story_id>/`,
  `compiled_stories/`, `news_links/`, `.active_story`, `rejection_log.json`)

## Features

- **Pipeline overview**: every country with its gathered / compiled / ranked /
  researched / written / published counts and a progress bar
- **Active agent**: which agent is running, on which country and story, and
  since when — derived from the stage's `.processing_<stage>` marker and the
  `.active_story` lock
- **Recent ticks**: the last 10 `tick_end` events from the pipeline's
  `log_file`, read from the tail of the file (the log grows to megabytes and is
  rotated)
- **Country detail**: per-country stats, the active story lock, and every
  ranked story with its artefact progress
- **Story detail**: research, article, rejected article, revision notes,
  rejection history and the publication record
- **Pipeline toggle**: pause or resume the pipeline from the dashboard
- **Auto-refresh**: the dashboard reloads every 30 seconds

## Setup

```bash
cd VNN-webui
pip install -r requirements.txt
# cronpypeline itself must be importable (e.g. installed with `pip install -e ..`)
```

## Run

```bash
# Default: reads ../configs/vnn_pipeline.json on http://0.0.0.0:8766
python app.py

# Custom config / host / port
python app.py --config /path/to/vnn_pipeline.json --host 127.0.0.1 --port 8766
```

The config path can also be set with the `VNN_PIPELINE_CONFIG` environment
variable.

In the Serendipity container it runs from the cronpypeline virtualenv:

```bash
/cronpypeline/.venv/bin/python /cronpypeline/VNN-webui/app.py --port 8766
```

## Data source

Everything comes from the pipeline config, so there is nothing to configure
twice. For `configs/vnn_pipeline.json` that means:

| Config field | Used for |
|--------------|----------|
| `workspace_dir` | root of the country tree |
| `targets` | the country registry (`countries.json`, key `countries`, `enabled: true` filter) |
| `stages` | stage ids, timeouts, marker names, and the agent each stage dispatches |
| `log_file` | recent ticks (`.VNN/execution_log.jsonl`) |
| `config_file` | the enable/disable toggle (`.VNN/pipeline_config.json`) |
| `marker_context` | resolves `{active_story_dir}` / `{ranking_dir}` in marker paths |

Story state comes from `ranking.json` (`pending`, `researching`, `writing`,
`publishing`, `published`, `discarded`), reconciled with the artefacts in the
story directory (`research.md`, `article.md`, `rejected-article.md`,
`published.json`, `.gave_up`) the same way the pipeline's `sync_story_states`
does.

## API endpoints

| Endpoint | Description |
|----------|-------------|
| `GET /` | Dashboard HTML |
| `GET /country/{country}` | Country detail HTML |
| `GET /story/{story_id}` | Story detail HTML (optional `?country=` to disambiguate) |
| `GET /api/overview` | Pipeline overview JSON |
| `GET /api/country/{country}` | Country detail JSON |
| `GET /api/story/{story_id}` | Story detail JSON (optional `?country=`) |
| `GET /api/pipeline/config` | Pipeline toggle document JSON |
| `POST /api/pipeline/toggle` | Toggle pipeline enabled state |
| `POST /api/pipeline/enable` | Enable the pipeline |
| `POST /api/pipeline/disable` | Disable the pipeline |

## Notes

- The dashboard never executes pipeline actions and never acquires the pipeline
  lock. State derivation passes `cleanup_orphans=False`, so it never deletes or
  modifies processing markers.
- A missing or unreadable toggle file means *enabled*, matching the tick loop.
- A stale processing marker (older than the stage's `timeout_minutes`, or whose
  queue file is gone) is not shown as a running agent.
- The ranking shown is the one the pipeline is working through: today's, or the
  most recent earlier one when today has no ranking yet.

## Tech stack

- **FastAPI** — web framework
- **Jinja2** — templating
- **Tailwind CSS** — styling (via CDN)
- **Alpine.js** — interactivity (via CDN)

## Directory structure

```
VNN-webui/
├── app.py                    # FastAPI application
├── requirements.txt
├── services/
│   └── vnn_service.py        # cronpypeline-backed data layer
├── templates/
│   ├── base.html             # Base template
│   ├── dashboard.html        # Main overview
│   ├── country.html          # Country detail
│   └── story.html            # Story detail
└── static/                   # Static assets (if needed)
```
