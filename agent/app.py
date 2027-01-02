"""A13: Minimal FastAPI liveness entrypoint for the GridTrace Agent service (port 8001).

Exposes ONLY GET /health for dependency-free liveness probing. Does not connect
to any database, MQTT broker, or downstream HTTP service, does not spoof
downstream health, does not expose secrets, and adds no control or public
submission endpoints. Existing CLIs (agent.main, agent.query) remain unchanged.
"""
from fastapi import FastAPI

DEFAULT_PORT = 8001


def make_app():
    """Create the minimal Agent FastAPI app with only GET /health."""
    application = FastAPI(
        title="GridTrace Agent",
        version="0.2",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @application.get("/health")
    def health():
        return {
            "status": "ok",
            "service": "agent",
            "schema_version": "1.0",
            "downstream_checked": False,
        }

    return application


app = make_app()
