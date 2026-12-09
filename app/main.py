import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.errors import register_error_handlers
from app.api.routes.auth import router as auth_router
from app.api.routes.health import router as health_router
from app.api.routes.queries import router as queries_router
from app.api.routes.ui import install_ui
from app.auth import passwords
from app.auth.web import BrowserSecurityMiddleware, get_auth_settings
from app.core import config
from app.core.config import AuthConfigError

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup check of the authentication settings. An invalid value stops
    startup; a missing one only disables sign-in (503), like other optional
    configuration, so the error is visible but the process still answers."""
    get_auth_settings.cache_clear()
    try:
        get_auth_settings()
    except AuthConfigError as exc:
        if not exc.missing:
            raise RuntimeError(f"Invalid authentication settings: {exc}") from None
        logger.error("Sign-in is disabled until configured: %s", exc)
    else:
        passwords.verify_against_dummy("")  # prepare the dummy hash now, not during a login
    yield


app = FastAPI(
    title="QueryMind",
    description="AI-powered Natural Language Database Assistant",
    version="0.1.0",
    lifespan=lifespan,
    # Interactive API docs are off unless QUERYMIND_ENABLE_DOCS=true.
    docs_url="/docs" if config.ENABLE_API_DOCS else None,
    redoc_url="/redoc" if config.ENABLE_API_DOCS else None,
    openapi_url="/openapi.json" if config.ENABLE_API_DOCS else None,
)

app.add_middleware(BrowserSecurityMiddleware)  # Host, Origin and default security headers
app.include_router(auth_router)
app.include_router(queries_router)
app.include_router(health_router)
register_error_handlers(app)
install_ui(app)  # browser interface at /ui and /login (static files, same origin)


@app.get("/")
def home():
    return {
        "message": "Welcome to QueryMind",
        "status": "operational"
    }
