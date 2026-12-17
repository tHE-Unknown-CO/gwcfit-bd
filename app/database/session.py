from collections.abc import Generator
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings


def build_engine_kwargs(settings_obj: Settings) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"pool_pre_ping": True}
    if not settings_obj.database_url.startswith("sqlite"):
        kwargs["pool_recycle"] = 1800
        kwargs["pool_size"] = settings_obj.db_pool_size
        kwargs["max_overflow"] = settings_obj.db_max_overflow
        kwargs["pool_timeout"] = settings_obj.db_pool_timeout_seconds
        kwargs["connect_args"] = {
            "connect_timeout": settings_obj.db_connect_timeout_seconds,
            "options": f"-c statement_timeout={settings_obj.db_statement_timeout_ms}",
        }
    return kwargs


settings = get_settings()
engine = create_engine(settings.database_url, **build_engine_kwargs(settings))
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)


def get_pool_status(target_engine=None) -> dict[str, int]:
    pool = (target_engine or engine).pool
    def _safe_metric(attr: str) -> int:
        fn = getattr(pool, attr, None)
        if callable(fn):
            try:
                return int(fn())
            except Exception:
                return 0
        return 0

    return {
        "pool_size": _safe_metric("size"),
        "checked_in": _safe_metric("checkedin"),
        "checked_out": _safe_metric("checkedout"),
        "overflow": _safe_metric("overflow"),
    }


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
