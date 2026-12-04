# CIO Redis keys

CIO uses Redis only for short-lived coordination state. Every key below is written with a TTL and
can be lost without losing business state. Durable state (auto-resume pause entries, decisions,
audit) goes through data-manager, never directly to Redis. `AsyncRedisCache` has no hash API on purpose.

| Key family | Owner (code) | TTL | Why ephemeral |
|---|---|---|---|
| `arbiter:dedup:{symbol}:{action}` | `cio/core/arbiter.py` (`_DEDUP_TTL_SECONDS`) | 60s | Suppresses a repeated signal for one minute; losing it allows one duplicate at worst. |
| `arbiter:bias:{symbol}` | `cio/core/arbiter.py` (`_CONFLICT_TTL_SECONDS`) | 300s | Conflict window between opposing signals; stale after five minutes by design. |
| `cio:auto_resume:lock:{strategy_id}` | `cio/core/auto_resume.py` (`LOCK_TTL_SECONDS`) | 120s | Mutex so one pod resumes a strategy per tick; expires if the holder dies. |
| `cio:freeze:{strategy_id}` | `cio/core/router.py`, `cio/core/context_gate.py` | 1800s default (`CIO_CONTEXT_GATE_FREEZE_TTL_S`); router uses the upstream retry-after or 300s after a validation error | Bounded retry freeze; the strategy is reconsidered when it expires. |
| `cio:context_healthy_streak:{strategy_id}` | `cio/core/context_gate.py` | 1800s (same as the freeze) | Counter for early unfreeze; meaningless once the freeze expires. |
| `regime:{strategy_id}`, `strategy:{strategy_id}` | `cio/core/orchestrator.py` | 900s | Caches of LLM persona results; recomputed on a miss. |

Tests: `tests/unit/test_redis_coordination_ttls_445.py` (arbiter, guard, this table),
`tests/unit/test_auto_resume.py` (lock), `tests/unit/test_context_gate.py` (freeze, streak),
`tests/unit/test_orchestrator_persona_concurrency.py` (LLM caches), `tests/unit/test_router_rest.py` (freeze).
