"""FastAPI application factory."""

from fastapi import FastAPI

from sheet_to_midi.config import Settings


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    app = FastAPI(title="Sheet to MIDI")
    app.state.settings = settings

    @app.get("/health")
    def health() -> dict[str, object]:
        return {"status": "ok", "audiveris": settings.audiveris_bin is not None}

    return app


app = create_app()
