"""Valyrian News Network dashboard.

FastAPI + Jinja2 dashboard over the VNN news pipeline. All state is read
through cronpypeline (``cronpypeline.plugins.vnn_ranking`` for the country and
story layout, ``cronpypeline.state`` for per-stage marker state), so the
dashboard shows exactly what a pipeline tick sees.

Run with:
    /cronpypeline/.venv/bin/python /cronpypeline/VNN-webui/app.py --port 8766
"""

import argparse
import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from services.vnn_service import VNNService

HERE = Path(__file__).resolve().parent

#: Pipeline config the dashboard reads. Overridable with ``--config`` or the
#: ``VNN_PIPELINE_CONFIG`` environment variable.
CONFIG_PATH = Path(
    os.environ.get("VNN_PIPELINE_CONFIG", HERE.parent / "configs" / "vnn_pipeline.json")
)

app = FastAPI(
    title="Valyrian News Network Dashboard",
    description="Monitor the VNN news pipeline",
    version="2.0.0",
)

app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")

_service: VNNService | None = None
_service_config: Path | None = None


def get_service() -> VNNService:
    """Return the process-wide service, rebuilding it when the config changes.

    The service is built lazily so importing this module (e.g. from a test)
    does not require the pipeline config to exist.

    :returns: The VNN service for the configured pipeline.
    """
    global _service, _service_config
    if _service is None or _service_config != CONFIG_PATH:
        _service = VNNService(CONFIG_PATH)
        _service_config = CONFIG_PATH
    return _service


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    """Main dashboard showing pipeline overview."""
    service = get_service()
    overview = service.get_pipeline_overview()
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "overview": overview,
            "countries": overview["countries"],
            "active_agent": overview["active_agent"],
            "stats": overview["stats"],
            "pipeline_enabled": service.is_pipeline_enabled(),
        },
    )


@app.get("/country/{country}", response_class=HTMLResponse)
async def country_detail(request: Request, country: str):
    """Detail view for a specific country."""
    country_data = get_service().get_country_detail(country)
    return templates.TemplateResponse(
        request,
        "country.html",
        {
            "country": country,
            "data": country_data,
        },
    )


@app.get("/story/{story_id}", response_class=HTMLResponse)
async def story_detail(request: Request, story_id: str, country: str | None = None):
    """Detail view for a specific story."""
    story_data = get_service().get_story_detail(story_id, country)
    return templates.TemplateResponse(
        request,
        "story.html",
        {
            "story_id": story_id,
            "story": story_data,
        },
    )


@app.get("/api/overview")
async def api_overview():
    """JSON API endpoint for pipeline overview."""
    return get_service().get_pipeline_overview()


@app.get("/api/country/{country}")
async def api_country(country: str):
    """JSON API endpoint for country detail."""
    return get_service().get_country_detail(country)


@app.get("/api/story/{story_id}")
async def api_story(story_id: str, country: str | None = None):
    """JSON API endpoint for story detail."""
    return get_service().get_story_detail(story_id, country)


@app.get("/api/pipeline/config")
async def api_pipeline_config():
    """Get pipeline configuration."""
    return get_service().get_pipeline_config()


@app.post("/api/pipeline/toggle")
async def api_pipeline_toggle():
    """Toggle pipeline enabled state."""
    service = get_service()
    return service.set_pipeline_enabled(not service.is_pipeline_enabled())


@app.post("/api/pipeline/enable")
async def api_pipeline_enable():
    """Enable the pipeline."""
    return get_service().set_pipeline_enabled(True)


@app.post("/api/pipeline/disable")
async def api_pipeline_disable():
    """Disable the pipeline."""
    return get_service().set_pipeline_enabled(False)


def main() -> None:
    """Run the dashboard server."""
    global CONFIG_PATH

    import uvicorn

    parser = argparse.ArgumentParser(description="Valyrian News Network dashboard")
    parser.add_argument(
        "--config",
        default=str(CONFIG_PATH),
        help="cronpypeline VNN pipeline config JSON",
    )
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()

    CONFIG_PATH = Path(args.config).resolve()
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
