"""Health checks.

GET /health/live      public liveness: the process answers. No details.
GET /health/database  database readiness, for signed-in users only, so the
                      state of the database is not disclosed to anyone else.
"""

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.service import AuthenticatedSession
from app.auth.web import current_session
from app.database.session import get_db

router = APIRouter()


@router.get("/health/live")
def liveness():
    return {"status": "ok"}


@router.get("/health/database")
def database_health(_: AuthenticatedSession = Depends(current_session), db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))

    return {
        "database": "connected",
        "status": "healthy"
    }
