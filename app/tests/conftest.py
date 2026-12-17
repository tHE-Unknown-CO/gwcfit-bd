import pytest


def _reset_rate_limit_state() -> None:
    """Keep security tests independent without changing production middleware."""
    from app.main import app

    layer = app.middleware_stack
    while layer is not None:
        storage = getattr(layer, "storage", None)
        if storage is not None and hasattr(storage, "clear_in_memory"):
            storage.clear_in_memory()
        else:
            in_memory = getattr(storage, "in_memory", None)
            if in_memory is not None:
                in_memory.requests.clear()
                in_memory.last_seen.clear()
                if hasattr(in_memory, "blocked_until"):
                    in_memory.blocked_until.clear()
        layer = getattr(layer, "app", None)


@pytest.fixture(autouse=True)
def isolate_rate_limit_state(monkeypatch):
    # Unit/integration tests must never share counters with a developer's local
    # Redis instance. Production configuration and middleware remain unchanged.
    from app.core.config import get_settings
    from app.services.cache import reset_cache_state
    from app.services.token_revocation import token_revocation_store

    monkeypatch.setattr(get_settings(), "rate_limit_redis_enabled", False)
    monkeypatch.setattr(get_settings(), "cache_redis_enabled", False)
    reset_cache_state()
    token_revocation_store.clear_in_memory()
    _reset_rate_limit_state()
    yield
    reset_cache_state()
    token_revocation_store.clear_in_memory()
    _reset_rate_limit_state()
