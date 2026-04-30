"""
Redis-backed global state store for Semantic Epoch Preemption.

Epoch: monotonically increasing counter. Incremented on every user interrupt.
Active project: the currently running pipeline project.

A PRD is only posted to #general if its project_id matches the active project.
"""

import redis

_r = redis.Redis(host='localhost', port=6379, decode_responses=True)

EPOCH_KEY = "news_to_prd:epoch"
ACTIVE_PROJECT_HASH = "news_to_prd:active_project"


def get_epoch() -> dict:
    """Get the current global epoch counter."""
    val = _r.get(EPOCH_KEY)
    epoch = int(val) if val else 0
    return {"epoch": epoch}


def increment_epoch() -> dict:
    """Atomically increment the epoch counter. Call when user interrupts."""
    new_epoch = _r.incr(EPOCH_KEY)
    return {"epoch": new_epoch}


def set_active_project(project_id: str, epoch: int) -> dict:
    """Record the currently active project and the epoch it started at."""
    _r.hset(ACTIVE_PROJECT_HASH, mapping={
        "project_id": project_id,
        "epoch": str(epoch),
    })
    _r.expire(ACTIVE_PROJECT_HASH, 7200)  # 2-hour TTL auto-cleanup
    return {"project_id": project_id, "epoch": epoch, "status": "stored"}


def get_active_project() -> dict:
    """Get the currently active project. Returns project_id=None if none active."""
    data = _r.hgetall(ACTIVE_PROJECT_HASH)
    if not data:
        return {"project_id": None, "epoch": 0}
    return {
        "project_id": data.get("project_id"),
        "epoch": int(data.get("epoch", 0)),
    }


def clear_active_project() -> dict:
    """Clear the active project (called after interrupt or completion)."""
    _r.delete(ACTIVE_PROJECT_HASH)
    return {"cleared": True}


CANCEL_SIGNAL_KEY = "news_to_prd:cancel_signal"


def set_cancel_signal() -> dict:
    """Broadcast a global cancellation signal. All running agent react tasks will abort within 50ms."""
    _r.set(CANCEL_SIGNAL_KEY, "1", ex=5)  # 5-second TTL, auto-expires
    return {"signal_set": True}
