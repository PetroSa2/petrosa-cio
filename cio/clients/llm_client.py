import asyncio
import json
import logging
import math
import os
import time
from abc import ABC, abstractmethod
from collections import deque
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ValidationError
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_random_exponential,
)

from cio.models import SAFE_DEFAULTS, RawLLMResponse

logger = logging.getLogger(__name__)

# #234 AC2 — per-call timeout for individual litellm.acompletion calls,
# independent of NurseEnforcer's umbrella AUDIT_TIMEOUT_SECONDS. Previously
# no timeout was passed to litellm at all, so a single hanging provider
# call had no bound of its own and could (with the primary+fallback retry
# path) consume the entire audit budget by itself. Configurable via
# LLM_CALL_TIMEOUT_MS (default: 7000ms = 7s).
LLM_CALL_TIMEOUT_SECONDS: float = (
    int(os.environ.get("LLM_CALL_TIMEOUT_MS", "7000")) / 1000.0
)
LLM_RETRY_ATTEMPTS = 2
LLM_RETRY_MAX_BACKOFF_SECONDS = 3.0
# When a distinct fallback route is configured, a primary timeout moves
# straight to the fallback instead of re-queuing on the same (slow) route.
# Live 2026-09-28 the NVIDIA free-tier primary was bimodal (~1-3s or 11-20s),
# so retrying the same route after a 7s timeout mostly bought a second
# timeout; with the fallback the per-call worst case stays <= 2 x timeout.
# Override with LLM_PRIMARY_ATTEMPTS_WITH_FALLBACK.
LLM_PRIMARY_ATTEMPTS_WITH_FALLBACK_DEFAULT = 1
CIRCUIT_BREAKER_FAILURE_THRESHOLD = 5
CIRCUIT_BREAKER_COOLDOWN_SECONDS = 60


# petrosa-cio#439: the LLM gateway reads the caller's remaining budget from this header and
# refuses or expires a queued request it cannot start in time, instead of spending a scarce
# provider slot on an answer CIO has stopped waiting for. Only when CIO calls the gateway
# (LLM_VIA_GATEWAY=true): on a direct provider path the header means nothing and the SDK's own
# transient-error retries are the primary leg's only retries (review of #440).
GATEWAY_DEADLINE_HEADER = "x-petrosa-deadline-ms"


# petrosa-cio#393: the decision the running LLM calls belong to. The gateway copies a body
# `metadata.decision_id` into its call record, and data-manager groups usage by it. Set by
# NurseEnforcer in the task that runs the decision; unset outside a decision, so no field is sent.
DECISION_ID: ContextVar[str | None] = ContextVar("cio_decision_id", default=None)


def _via_gateway() -> bool:
    return os.environ.get("LLM_VIA_GATEWAY", "false").strip().lower() == "true"


# petrosa-cio#432: the decision's audit deadline (a ``time.monotonic()`` instant), set by
# NurseEnforcer for the task that runs the decision. Every call's timeout is clipped to the time
# left, so no leg (overload retry, schema-fallback) can outlive the audit umbrella. Unset outside
# an audit (tests, tools): the fixed timeouts apply unchanged.
AUDIT_DEADLINE: ContextVar[float | None] = ContextVar(
    "cio_audit_deadline", default=None
)
# A call given less than this is skipped: it would time out before a provider can answer.
LLM_MIN_CALL_SECONDS = 1.0


class LLMBudgetExhausted(Exception):
    """No time is left in the decision's audit budget for this LLM call."""


def set_audit_deadline(seconds: float) -> None:
    AUDIT_DEADLINE.set(time.monotonic() + seconds)


def _budgeted_timeout(own: float, *, leg: str, reserve: float = 0.0) -> float:
    """min(own, time left - reserve); raises ``LLMBudgetExhausted`` when that is below the minimum."""
    deadline = AUDIT_DEADLINE.get()
    if deadline is None:
        return own
    left = deadline - time.monotonic()
    timeout = min(own, left - reserve)
    if timeout < LLM_MIN_CALL_SECONDS:
        logger.warning(
            f"LLM_BUDGET_SKIP leg={leg} reason=audit_budget_exhausted left_s={left:.2f}"
        )
        raise LLMBudgetExhausted(f"{leg}: {left:.2f}s left in the audit budget")
    return timeout


async def _acompletion_with_timeout(
    litellm_module: Any, *, call_timeout: float | None = None, **kwargs: Any
) -> Any:
    timeout = LLM_CALL_TIMEOUT_SECONDS if call_timeout is None else call_timeout
    if _via_gateway():
        headers = dict(kwargs.pop("extra_headers", None) or {})
        headers[GATEWAY_DEADLINE_HEADER] = str(max(1, int(timeout * 1000)))
        kwargs["extra_headers"] = headers
        decision_id = DECISION_ID.get()
        if decision_id:
            extra_body = dict(kwargs.get("extra_body") or {})
            extra_body["metadata"] = {
                **(extra_body.get("metadata") or {}),
                "decision_id": decision_id,
            }
            kwargs["extra_body"] = extra_body
        # The SDK would resend the same deadline after part of it is spent; CIO's own retry and
        # fallback legs re-enter this wrapper with a fresh budget instead.
        kwargs.setdefault("max_retries", 0)
    return await asyncio.wait_for(
        litellm_module.acompletion(
            **kwargs,
            timeout=timeout,
        ),
        timeout=timeout,
    )


# petrosa-cio#427: the primary route's timeout follows its measured latency (operator rule:
# dynamic parameters). The constants below are labelled fallbacks and bounds, not the value.
PRIMARY_TIMEOUT_WINDOW = 50  # recent successful primary calls kept, per prompt
PRIMARY_TIMEOUT_MIN_SAMPLES = (
    20  # below this, LLM_CALL_TIMEOUT_SECONDS applies (fallback)
)
PRIMARY_TIMEOUT_QUANTILE = 0.95
PRIMARY_TIMEOUT_MARGIN = 1.25
PRIMARY_TIMEOUT_BUDGET_SHARE = 0.95  # headroom inside the audit budget
PRIMARY_TIMEOUT_LOG_STEP_SECONDS = 0.5


def _primary_timeout_max_seconds() -> float:
    """The largest primary timeout that keeps the audit-budget invariant (#427).

    The invariant (``tests/unit/test_llm_budget_fits_audit_umbrella.py``) is, per sequential LLM
    stage, primary timeout x attempts + backoff x (attempts - 1) + one fallback call, times the
    stages, below NurseEnforcer's audit timeout. Solved for the primary timeout with the larger of
    the duplicate-route and configured with-fallback attempts.

    Not covered here (they exceed the per-stage budget already at the fixed timeout): the
    fallback's overload retry and the schema-fallback leg. The audit deadline (#432,
    ``AUDIT_DEADLINE``) bounds those: each call's timeout is clipped to the time left.
    """
    try:
        # Late imports: both modules import this one.
        from cio.apps.nurse.enforcer import AUDIT_TIMEOUT_SECONDS
        from cio.core.orchestrator import SEQUENTIAL_LLM_STAGES
    except Exception as exc:
        logger.warning(
            "LLM_PRIMARY_TIMEOUT budget unavailable; using the fixed timeout "
            f"exc_type={type(exc).__name__}"
        )
        return LLM_CALL_TIMEOUT_SECONDS
    attempts = max(LLM_RETRY_ATTEMPTS, _primary_attempts(True))
    per_stage = (
        PRIMARY_TIMEOUT_BUDGET_SHARE
        * AUDIT_TIMEOUT_SECONDS
        / max(SEQUENTIAL_LLM_STAGES, 1)
    )
    room = (
        per_stage
        - LLM_RETRY_MAX_BACKOFF_SECONDS * (attempts - 1)
        - LLM_CALL_TIMEOUT_SECONDS
    )
    return max(LLM_CALL_TIMEOUT_SECONDS, room / attempts)


class PrimaryTimeout:
    """The primary route's call timeout from its recent successful latencies, per prompt (#427).

    Only successful calls are samples (a timed-out call's latency is unknown; counting it at its
    timeout would ratchet the value to the maximum on a fast/slow route). The value is the p95 of
    the prompt's last calls x the margin, within the bounds; until the prompt has enough samples
    ``LLM_CALL_TIMEOUT_SECONDS`` applies.
    """

    def __init__(self) -> None:
        self._samples: dict[str, deque[float]] = {}
        self._logged: dict[str, float] = {}

    def reset(self) -> None:
        self._samples.clear()
        self._logged.clear()

    def record(self, prompt_id: str, seconds: float) -> None:
        if seconds > 0:
            self._samples.setdefault(
                prompt_id, deque(maxlen=PRIMARY_TIMEOUT_WINDOW)
            ).append(seconds)

    def current(self, prompt_id: str) -> float:
        samples = self._samples.get(prompt_id)
        if samples is None or len(samples) < PRIMARY_TIMEOUT_MIN_SAMPLES:
            return LLM_CALL_TIMEOUT_SECONDS
        ordered = sorted(samples)
        index = min(
            len(ordered) - 1, math.ceil(PRIMARY_TIMEOUT_QUANTILE * len(ordered)) - 1
        )
        p95 = ordered[index]
        upper = _primary_timeout_max_seconds()
        # Floored at the fixed timeout: the value only lengthens. Successes are the only
        # samples, so a value below the fixed timeout could never learn that the route slowed.
        value = min(upper, max(LLM_CALL_TIMEOUT_SECONDS, p95 * PRIMARY_TIMEOUT_MARGIN))
        logged = self._logged.get(prompt_id)
        if logged is None or abs(value - logged) >= PRIMARY_TIMEOUT_LOG_STEP_SECONDS:
            self._logged[prompt_id] = value
            logger.info(
                f"LLM_PRIMARY_TIMEOUT prompt_id={prompt_id} derived_s={value:.2f} "
                f"p95_s={p95:.2f} samples={len(ordered)} max_s={upper:.2f}"
            )
        return value


PRIMARY_TIMEOUT = PrimaryTimeout()


# A fast "Service temporarily overloaded" (503) / 429 from the fallback is
# worth one short retry; a timeout is not (it would double the call budget).
FALLBACK_OVERLOAD_RETRY_DELAY_SECONDS = 0.5


async def _fallback_completion_with_timeout(litellm_module: Any, **kwargs: Any) -> Any:
    from litellm.exceptions import RateLimitError, ServiceUnavailableError

    leg = kwargs.pop("leg", "fallback")
    try:
        return await _acompletion_with_timeout(
            litellm_module,
            call_timeout=_budgeted_timeout(LLM_CALL_TIMEOUT_SECONDS, leg=leg),
            **kwargs,
        )
    except (ServiceUnavailableError, RateLimitError) as exc:
        if _is_gateway_deadline_refusal(exc):
            raise
        logger.warning(
            "LLM fallback overloaded; retrying once "
            f"error={_transport_error_summary(exc)}"
        )
        await asyncio.sleep(FALLBACK_OVERLOAD_RETRY_DELAY_SECONDS)
        return await _acompletion_with_timeout(
            litellm_module,
            call_timeout=_budgeted_timeout(
                LLM_CALL_TIMEOUT_SECONDS, leg=f"{leg}_overload_retry"
            ),
            **kwargs,
        )


def _transient_llm_exceptions() -> tuple[type[BaseException], ...]:
    from litellm.exceptions import RateLimitError, ServiceUnavailableError

    exceptions: list[type[BaseException]] = [
        RateLimitError,
        ServiceUnavailableError,
        asyncio.TimeoutError,
    ]
    try:
        from litellm.exceptions import (
            APIConnectionError,
            BadGatewayError,
            InternalServerError,
            Timeout,
        )
    except ImportError:
        pass
    else:
        exceptions.extend(
            [Timeout, APIConnectionError, InternalServerError, BadGatewayError]
        )
    return tuple(dict.fromkeys(exceptions))


def _describe_exception(exc: BaseException) -> str:
    detail = str(exc)
    if not detail:
        return type(exc).__name__
    return f"{type(exc).__name__}: {detail}"[:300]


def _transport_error_summary(exc: BaseException) -> str:
    status_code = getattr(exc, "status_code", None)
    if not isinstance(status_code, int):
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
    error_class = _classify_transport_error(exc, status_code)
    status = f" status={status_code}" if isinstance(status_code, int) else ""
    return f"error_class={error_class} exception={type(exc).__name__}{status}"


def _classify_transport_error(
    exc: BaseException, status_code: int | None = None
) -> str:
    if status_code == 404 or "notfound" in type(exc).__name__.lower():
        return "missing_endpoint"
    if isinstance(exc, asyncio.TimeoutError | TimeoutError):
        return "timeout"
    if _is_gateway_deadline_refusal(exc):
        return "timeout"
    name = type(exc).__name__.lower()
    if status_code in {429, 500, 502, 503, 504} or any(
        marker in name for marker in ("ratelimit", "serviceunavailable", "badgateway")
    ):
        return "transient"
    return "unavailable"


def _gateway_503_has(exc: BaseException, code: str) -> bool:
    if getattr(exc, "status_code", None) != 503:
        return False
    parts = [str(exc), str(getattr(exc, "body", "") or "")]
    response = getattr(exc, "response", None)
    parts.append(str(getattr(response, "text", "") or ""))
    return any(code in part for part in parts)


def _is_gateway_throttle(exc: BaseException) -> bool:
    """True for the gateway's account-throttled answers: any 429, or a 503 whose
    body error is account_throttled. Other 503 codes (queue_full, ...) are not."""
    if getattr(exc, "status_code", None) == 429:
        return True
    return _gateway_503_has(exc, "account_throttled")


def _is_gateway_deadline_refusal(exc: BaseException) -> bool:
    """True for a gateway 503 that says the call's deadline has passed (#439).

    Only meaningful in gateway mode. It is a timeout, and is never retried here: a
    retry would spend the provider slot the deadline header exists to save.
    """
    return _via_gateway() and any(
        _gateway_503_has(exc, code) for code in ("deadline_unmeetable", "queue_expired")
    )


def _record_llm_call(route: str, outcome: str) -> None:
    try:
        from cio.core.metrics import LLM_CALLS

        LLM_CALLS.add(1, {"route": route, "outcome": outcome})
    except ImportError:
        pass


def _env_bool(name: str, default: bool = True) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _get_model_prefix() -> str:
    return os.getenv("LLM_MODEL_PREFIX", "openai/")


def _build_routing_model(model: str, api_base: str | None) -> str:
    if not api_base:
        return model
    prefix = _get_model_prefix()
    if not prefix:
        return model
    # Avoid openai/openai/... when env already uses provider-prefixed model ids.
    if model.startswith(prefix):
        return model
    return f"{prefix}{model}"


def _resolve_llm_routes() -> tuple[str, str, str | None, str, str, str | None]:
    primary_model = os.getenv("LLM_MODEL", DEFAULT_PRIMARY_MODEL)
    fallback_model = os.getenv("LLM_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL)
    api_base = os.getenv("LLM_API_BASE")
    fallback_api_base = os.getenv("LLM_FALLBACK_API_BASE", api_base)
    routing_primary = _build_routing_model(primary_model, api_base)
    routing_fallback = _build_routing_model(fallback_model, fallback_api_base)
    return (
        primary_model,
        routing_primary,
        api_base,
        fallback_model,
        routing_fallback,
        fallback_api_base,
    )


def _has_distinct_fallback(
    routing_primary: str,
    api_base: str | None,
    routing_fallback: str,
    fallback_api_base: str | None,
) -> bool:
    return routing_primary != routing_fallback or api_base != fallback_api_base


def _primary_attempts(has_distinct_fallback: bool) -> int:
    if not has_distinct_fallback:
        return LLM_RETRY_ATTEMPTS
    raw = os.getenv("LLM_PRIMARY_ATTEMPTS_WITH_FALLBACK")
    if raw is None:
        return LLM_PRIMARY_ATTEMPTS_WITH_FALLBACK_DEFAULT
    try:
        return max(1, int(raw))
    except ValueError:
        logger.warning(
            f"Invalid LLM_PRIMARY_ATTEMPTS_WITH_FALLBACK={raw!r}; using "
            f"{LLM_PRIMARY_ATTEMPTS_WITH_FALLBACK_DEFAULT}"
        )
        return LLM_PRIMARY_ATTEMPTS_WITH_FALLBACK_DEFAULT


def _extra_body_from_env(name: str) -> dict[str, Any] | None:
    """A JSON object from env ``name``, forwarded to litellm as ``extra_body``.

    For example ``{"chat_template_kwargs": {"enable_thinking": false}}``, so a
    reasoning-capable NVIDIA NIM model answers in ~1-2s instead of spending
    8-18s thinking (live-measured 2026-09-28). Invalid JSON is logged and
    ignored rather than breaking the route.
    """
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        value = None
    if not isinstance(value, dict):
        logger.error(f"{name} must be a JSON object; ignoring it")
        return None
    return value


def _fallback_extra_body() -> dict[str, Any] | None:
    """Provider-specific request fields for the fallback route (``LLM_FALLBACK_EXTRA_BODY``)."""
    return _extra_body_from_env("LLM_FALLBACK_EXTRA_BODY")


def _fallback_call_kwargs() -> dict[str, Any]:
    extra_body = _fallback_extra_body()
    return {"extra_body": extra_body} if extra_body else {}


def _primary_call_kwargs() -> dict[str, Any]:
    """Provider-specific request fields for the primary route (``LLM_EXTRA_BODY``).

    petrosa-cio#362: only the fallback could disable thinking, so the reasoning
    primary timed out on ~99% of calls while the fallback answered.
    """
    extra_body = _extra_body_from_env("LLM_EXTRA_BODY")
    return {"extra_body": extra_body} if extra_body else {}


def _summarize_validation_error(exc: BaseException) -> str:
    """Compact, log-line-safe description of a schema validation failure.

    The JSON log formatter drops ``extra`` fields, so the reason a response
    failed validation has to live in the message itself to be diagnosable.
    """
    if isinstance(exc, ValidationError):
        parts = []
        for err in exc.errors()[:3]:
            loc = ".".join(str(item) for item in err.get("loc", ())) or "<root>"
            parts.append(f"{loc}:{err.get('type')}")
        return ",".join(parts)[:200]
    return type(exc).__name__


def _supports_json_mode(litellm_module: Any, routing_model: str) -> bool:
    if not _env_bool("LLM_SUPPORTS_JSON_MODE", default=True):
        return False
    try:
        supported_params = litellm_module.get_supported_openai_params(routing_model)
    except Exception:
        return False
    return "json_object" in (supported_params or [])


# Persona prompts whose JSON may omit thought_trace when LLM_CAPABILITY_PROFILE=minimal.
_PROMPTS_OPTIONAL_THOUGHT_TRACE = frozenset(
    {
        "PETROSA_PROMPT_ACTION_CLASSIFIER",
        "PETROSA_PROMPT_REGIME_CLASSIFIER",
        "PETROSA_PROMPT_STRATEGY_ASSESSOR",
    }
)


def _inject_minimal_thought_trace_json(
    json_text: str, prompt_id: str, capability_profile: str
) -> str:
    """
    For minimal profile only, allow LLM JSON without thought_trace by injecting ""
    before Pydantic validation. Standard profile keeps thought_trace required so
    missing fields still trigger validation → schema fallback / SAFE_DEFAULTS.
    """
    if (
        capability_profile != "minimal"
        or prompt_id not in _PROMPTS_OPTIONAL_THOUGHT_TRACE
    ):
        return json_text
    try:
        data = json.loads(json_text)
    except json.JSONDecodeError:
        return json_text
    if isinstance(data, dict) and "thought_trace" not in data:
        data["thought_trace"] = ""
    return json.dumps(data)


def _extract_balanced_json(text: str) -> str | None:
    """Extract the first balanced ``{...}`` JSON object substring from ``text``.

    Defends against LLM responses that wrap the required JSON object in
    conversational prose (e.g. ``"Sure, here's the decision: {...}"``)
    despite the system prompt's "ONLY a JSON object" instruction — a
    failure mode observed with less schema-disciplined / newly-swapped
    models (see #187: CIO's LLM was pinned to an untested vision-instruct
    model as an emergency EOL replacement in #1009, with no live
    verification that it reliably emits bare JSON). Returns ``None`` when
    no balanced object can be found so callers can fall through to
    existing handling unchanged.
    """
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_string = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None


def _nested_model(annotation: Any) -> type[BaseModel] | None:
    """Return the BaseModel in ``Model`` or ``Model | None``, else ``None``."""
    for candidate in (annotation, *getattr(annotation, "__args__", ())):
        if isinstance(candidate, type) and issubclass(candidate, BaseModel):
            return candidate
    return None


def _clamp_string_fields_to_schema(
    raw: dict[str, Any], response_model: type[BaseModel]
) -> dict[str, Any]:
    """Clamp string field values to their Pydantic ``max_length`` constraint.

    LLM responses (especially from smaller / less schema-disciplined
    models) routinely produce cosmetic text fields (``justification``,
    ``thought_trace``) that overrun the prompt's stated character budget
    while the DECISION-CRITICAL fields (the ``action`` enum, numeric
    fields) remain perfectly valid. Rejecting the whole response over one
    overlong string forces a ``SAFE_DEFAULTS`` (SKIP/FAIL_SAFE) fallback
    despite a structurally sound decision being trivially recoverable by
    truncation. Only ever shortens existing ``str`` values — never invents,
    reinterprets, or touches non-string / enum / numeric fields, so no
    safety-relevant semantics change.
    """
    clamped = dict(raw)
    for name, field in response_model.model_fields.items():
        value = clamped.get(name)
        nested = _nested_model(field.annotation)
        if nested is not None and isinstance(value, dict):
            # #464: free-text fields nested in a sub-object (for example
            # param_change.reason) overrun their budget the same way.
            clamped[name] = _clamp_string_fields_to_schema(value, nested)
            continue
        if not isinstance(value, str):
            continue
        max_len = None
        for meta in getattr(field, "metadata", []) or []:
            candidate = getattr(meta, "max_length", None)
            if candidate is not None:
                max_len = candidate
                break
        if max_len is not None and len(value) > max_len:
            clamped[name] = value[:max_len]
    return clamped


def _extract_reported_error(content: str) -> str | None:
    """Detect the model's own documented ``{"error": "..."}`` sentinel.

    Every CIO prompt (regime classifier, strategy assessor, action
    classifier) instructs the model under "ABSOLUTE RULES" #4: *"If
    required input data is missing, output: {"error": "MISSING_INPUT"}"*.
    None of the corresponding Pydantic response models (``RegimeResult``,
    ``StrategyResult``, ``ActionResult``) define an ``error`` field, so a
    model that correctly follows this documented contract still fails
    generic Pydantic validation — indistinguishable, pre-#189, from a
    genuinely malformed response (see #189: live-reproduced against
    meta/llama-3.2-11b-vision-instruct — a sparse/incomplete
    ``user_context`` deterministically returns ``{"error":
    "MISSING_INPUT"}``). Because the schema-fallback leg re-sends the
    SAME (incomplete) context to the SAME model, it reliably repeats the
    identical self-reported error, producing the observed "schema
    fallback also failed" -> ``LLM_PARSE_FAILURE_SKIP`` pattern even
    though the model behaved exactly as instructed. Returns the reported
    error string (e.g. ``"MISSING_INPUT"``) when this sentinel is
    detected, else ``None`` so callers fall through to existing handling
    unchanged.
    """
    candidate = _extract_balanced_json(content) or content
    try:
        raw = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    if not isinstance(raw, dict):
        return None
    error = raw.get("error")
    if isinstance(error, str) and error:
        return error
    return None


def _recover_validated_response(
    content: str, response_model: type[BaseModel]
) -> BaseModel | None:
    """Best-effort, non-raising recovery for content that failed strict
    ``model_validate_json()``.

    Tries: (1) extract an embedded JSON object in case the model wrapped
    it in prose, (2) clamp any overlong string fields to their schema
    ``max_length``, (3) re-validate. Returns ``None`` (never raises) if
    recovery isn't possible, in which case callers fall through to the
    existing schema-fallback / ``SAFE_DEFAULTS`` path unchanged.
    """
    candidate = _extract_balanced_json(content) or content
    try:
        raw = json.loads(candidate)
    except json.JSONDecodeError:
        repaired = _close_truncated_json(content)
        if repaired is None:
            return None
        try:
            raw = json.loads(repaired)
        except json.JSONDecodeError:
            return None
    if not isinstance(raw, dict):
        return None
    raw = _hoist_misplaced_cosmetic_fields(raw, response_model)
    clamped = _clamp_string_fields_to_schema(raw, response_model)
    try:
        return response_model.model_validate(clamped)
    except ValidationError:
        return None


# Top-level free-text fields a model sometimes emits one level too deep.
_HOISTABLE_COSMETIC_FIELDS = ("thought_trace",)


def _close_truncated_json(text: str) -> str | None:
    """Append the closing brackets missing from a truncated JSON object.

    Live-reproduced 2026-09-28 against meta/llama-3.2-11b-vision-instruct on
    PETROSA_PROMPT_STRATEGY_ASSESSOR: the model nests ``thought_trace`` inside
    ``param_change`` and then stops without closing the outer object, e.g.
    ``{"health": "degraded", ..., "param_change": {..., "thought_trace":
    "..."}`` -> pydantic ``json_invalid: EOF while parsing an object``.
    Only repairs output that ends cleanly between values (not inside a string,
    not after a dangling ``,`` or ``:``) so no value is ever invented; returns
    ``None`` when the text is not such a truncation.
    """
    start = text.find("{")
    if start == -1:
        return None
    stack: list[str] = []
    in_string = False
    escape = False
    for ch in text[start:]:
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if not stack or stack.pop() != ch:
                return None
            if not stack:
                # Already balanced — nothing to repair here.
                return None
    body = text[start:].rstrip()
    if in_string or not stack or body.endswith((",", ":", "{", "[")):
        return None
    return body + "".join(reversed(stack))


def _hoist_misplaced_cosmetic_fields(
    raw: dict[str, Any], response_model: type[BaseModel]
) -> dict[str, Any]:
    """Move a free-text field the model nested one level too deep back to the top.

    Only touches the cosmetic ``thought_trace`` field, only when the response
    model defines it at the top level, it is absent there, and exactly one
    nested object carries it. Decision-critical enum/numeric fields are never
    moved or rewritten, so an invalid decision still fails validation.
    """
    hoisted = dict(raw)
    for name in _HOISTABLE_COSMETIC_FIELDS:
        if name not in response_model.model_fields or name in hoisted:
            continue
        carriers = [
            key
            for key, value in hoisted.items()
            if isinstance(value, dict) and isinstance(value.get(name), str)
        ]
        if len(carriers) != 1:
            continue
        nested = dict(hoisted[carriers[0]])
        hoisted[name] = nested.pop(name)
        hoisted[carriers[0]] = nested
    return hoisted


def resolve_llm_capability_profile() -> str:
    """
    CIO LLM tier: ``minimal`` (small models, no JSON mode / stripped prompts) or
    ``standard`` (full schema + optional json_object). Read from ``LLM_CAPABILITY_PROFILE``.
    """
    raw = os.getenv("LLM_CAPABILITY_PROFILE", "standard").strip().lower()
    if raw not in ("minimal", "standard"):
        raise ValueError(
            f"LLM_CAPABILITY_PROFILE must be 'minimal' or 'standard'; got {raw!r}"
        )
    return raw


class CIO_LLM_Client(ABC):
    """
    Abstract base class for LLM client implementations.
    Provides the core interface for both real and mock clients.
    """

    def __init__(self) -> None:
        self._capability_profile = resolve_llm_capability_profile()

    @property
    def capability_profile(self) -> str:
        return self._capability_profile

    @abstractmethod
    async def complete(
        self, prompt_id: str, system_prompt: str, user_context: dict[str, Any]
    ) -> RawLLMResponse:
        """
        Base completion call. Must handle transport errors by returning
        a RawLLMResponse with the 'error' field populated instead of raising.
        """
        pass

    @abstractmethod
    async def embed(self, text: str) -> list[float]:
        """
        Generates a vector embedding for the given text.
        """
        pass

    async def _schema_fallback(
        self, prompt_id: str, system_prompt: str, user_context: dict[str, Any]
    ) -> "RawLLMResponse | None":
        """
        Override in subclass to provide a fallback LLM call on schema validation failure.
        Returns None if no fallback is available.
        """
        return None

    async def complete_with_schema(
        self,
        prompt_id: str,
        system_prompt: str,
        user_context: dict[str, Any],
        response_model: type[BaseModel],
    ) -> BaseModel:
        """
        Wraps complete() with automated Pydantic validation and safe defaults.
        This is the primary method used by all persona calls.
        """
        # 1. Base call
        raw = await self.complete(prompt_id, system_prompt, user_context)

        # 2. Check for transport errors
        if raw.error:
            logger.error(
                f"LLM transport error prompt_id={prompt_id} error={raw.error}",
                extra={"prompt_id": prompt_id, "error": raw.error},
            )
            try:
                from cio.core.metrics import LLM_FALLBACK_SKIPS

                LLM_FALLBACK_SKIPS.add(
                    1, {"prompt_id": prompt_id, "reason": "transport_error"}
                )
            except ImportError:
                pass
            logger.error(
                f"LLM_TRANSPORT_FAILURE_SKIP prompt_id={prompt_id} reason=transport_error "
                f"error={raw.error}",
                extra={
                    "prompt_id": prompt_id,
                    "reason": "transport_error",
                    "error": raw.error,
                },
            )
            return SAFE_DEFAULTS[prompt_id]

        # 3. Pydantic validation + JSON parsing
        try:
            content = raw.content.strip()
            # Handle potential markdown wrapping
            if content.startswith("```"):
                lines = content.splitlines()
                # Drop opening fence line, then closing fence only if present
                inner = lines[1:]
                if inner and inner[-1].strip() == "```":
                    inner = inner[:-1]
                content = "\n".join(inner)

            content = _inject_minimal_thought_trace_json(
                content, prompt_id, self._capability_profile
            )
            return response_model.model_validate_json(content)
        except (ValidationError, json.JSONDecodeError) as e:
            # Record metric
            try:
                from cio.core.metrics import LLM_VALIDATION_FAILURES

                LLM_VALIDATION_FAILURES.add(
                    1, {"prompt_id": prompt_id, "model": raw.model}
                )
            except ImportError:
                pass

            # 3a (#189): the model may be correctly following its own
            # documented input contract ("if required input is missing,
            # output {"error": "MISSING_INPUT"}") rather than failing to
            # produce schema-valid JSON. This is NOT a parse failure, and
            # retrying against the fallback model is guaranteed to repeat
            # the identical self-reported error since the underlying
            # context is unchanged. Short-circuit straight to
            # SAFE_DEFAULTS with a distinct metric/log line so this
            # expected, self-diagnosed condition never masquerades as
            # LLM_PARSE_FAILURE_SKIP or burns a wasted fallback call.
            reported_error = _extract_reported_error(content)
            if reported_error is not None:
                try:
                    from cio.core.metrics import LLM_MISSING_INPUT_SKIPS

                    LLM_MISSING_INPUT_SKIPS.add(
                        1, {"prompt_id": prompt_id, "reported_error": reported_error}
                    )
                except ImportError:  # pragma: no cover — defensive
                    pass
                logger.warning(
                    "LLM self-reported an input-contract violation "
                    "(not a schema parse failure) — returning safe default",
                    extra={
                        "prompt_id": prompt_id,
                        "reported_error": reported_error,
                        "model": raw.model,
                    },
                )
                logger.error(
                    f"LLM_MISSING_INPUT_SKIP prompt_id={prompt_id} "
                    f"reported_error={reported_error}",
                    extra={"prompt_id": prompt_id, "reported_error": reported_error},
                )
                return SAFE_DEFAULTS[prompt_id]

            # 3b (#187): before paying for a fallback model call, try a
            # cheap local recovery — the content may be schema-valid JSON
            # wrapped in prose, or have a cosmetic string field that
            # overruns its max_length. Never masks a genuine action/enum
            # mismatch — only rescues structurally-sound decisions.
            recovered = _recover_validated_response(content, response_model)
            if recovered is not None:
                try:
                    from cio.core.metrics import LLM_RESPONSE_RECOVERED

                    LLM_RESPONSE_RECOVERED.add(1, {"prompt_id": prompt_id})
                except (
                    ImportError
                ):  # pragma: no cover — defensive, metrics always importable
                    pass
                logger.info(
                    "LLM response recovered via brace-extraction/field-clamping "
                    "— skipping fallback/SAFE_DEFAULTS",
                    extra={"prompt_id": prompt_id, "model": raw.model},
                )
                return recovered

            logger.warning(
                "LLM response validation failed — attempting schema fallback",
                extra={
                    "prompt_id": prompt_id,
                    "error": str(e),
                    "content_preview": raw.content[:200],
                },
            )

            # 4. Schema-failure fallback: retry with fallback model
            fallback_raw = await self._schema_fallback(
                prompt_id, system_prompt, user_context
            )
            if fallback_raw and not fallback_raw.error:
                try:
                    fb_content = fallback_raw.content.strip()
                    if fb_content.startswith("```"):
                        lines = fb_content.splitlines()
                        # Drop opening fence line, then closing fence only if present
                        inner = lines[1:]
                        if inner and inner[-1].strip() == "```":
                            inner = inner[:-1]
                        fb_content = "\n".join(inner)
                    fb_content = _inject_minimal_thought_trace_json(
                        fb_content, prompt_id, self._capability_profile
                    )

                    # 3a-fallback (#189): the fallback leg re-sends the SAME
                    # (frequently incomplete) context, so it is equally
                    # likely to repeat the model's own self-reported
                    # MISSING_INPUT sentinel. Classify it the same way as
                    # the primary leg instead of falling through to the
                    # generic "schema fallback also failed" path.
                    fb_reported_error = _extract_reported_error(fb_content)
                    if fb_reported_error is not None:
                        try:
                            from cio.core.metrics import LLM_MISSING_INPUT_SKIPS

                            LLM_MISSING_INPUT_SKIPS.add(
                                1,
                                {
                                    "prompt_id": prompt_id,
                                    "reported_error": fb_reported_error,
                                    "leg": "fallback",
                                },
                            )
                        except ImportError:  # pragma: no cover — defensive
                            pass
                        logger.warning(
                            "LLM fallback self-reported an input-contract "
                            "violation (not a schema parse failure) — "
                            "returning safe default",
                            extra={
                                "prompt_id": prompt_id,
                                "reported_error": fb_reported_error,
                                "model": fallback_raw.model,
                            },
                        )
                        logger.error(
                            f"LLM_MISSING_INPUT_SKIP prompt_id={prompt_id} "
                            f"reported_error={fb_reported_error} leg=fallback",
                            extra={
                                "prompt_id": prompt_id,
                                "reported_error": fb_reported_error,
                                "leg": "fallback",
                            },
                        )
                        return SAFE_DEFAULTS[prompt_id]

                    return response_model.model_validate_json(fb_content)
                except (ValidationError, json.JSONDecodeError) as fb_e:
                    fb_recovered = _recover_validated_response(
                        fb_content, response_model
                    )
                    if fb_recovered is not None:
                        try:
                            from cio.core.metrics import LLM_RESPONSE_RECOVERED

                            LLM_RESPONSE_RECOVERED.add(
                                1, {"prompt_id": prompt_id, "leg": "fallback"}
                            )
                        except (
                            ImportError
                        ):  # pragma: no cover — defensive, metrics always importable
                            pass
                        logger.info(
                            "LLM fallback response recovered via "
                            "brace-extraction/field-clamping — skipping SAFE_DEFAULTS",
                            extra={"prompt_id": prompt_id, "model": fallback_raw.model},
                        )
                        return fb_recovered
                    try:
                        from cio.core.metrics import LLM_VALIDATION_FAILURES

                        LLM_VALIDATION_FAILURES.add(
                            1, {"prompt_id": prompt_id, "model": fallback_raw.model}
                        )
                    except ImportError:
                        pass
                    logger.warning(
                        "LLM schema fallback also failed — returning safe default",
                        extra={"prompt_id": prompt_id, "error": str(fb_e)},
                    )

            logger.warning(
                "LLM response validation failed — returning safe default",
                extra={"prompt_id": prompt_id},
            )
            try:
                from cio.core.metrics import LLM_FALLBACK_SKIPS

                LLM_FALLBACK_SKIPS.add(
                    1, {"prompt_id": prompt_id, "reason": "validation_error"}
                )
            except ImportError:
                pass
            logger.error(
                f"LLM_PARSE_FAILURE_SKIP prompt_id={prompt_id} reason=validation_error "
                f"model={raw.model} detail={_summarize_validation_error(e)}",
                extra={
                    "prompt_id": prompt_id,
                    "reason": "validation_error",
                    "error": str(e),
                },
            )
            return SAFE_DEFAULTS[prompt_id]

    @abstractmethod
    async def get_cached(self, cache_key: str) -> str | None:
        """Retrieve a raw result from the cache if available."""
        pass

    @abstractmethod
    async def put_cached(
        self, cache_key: str, data: str, ttl_seconds: int | None = None
    ):
        """Store a raw result in the cache."""
        pass


# Default Model Pins (Fix 5)
DEFAULT_PRIMARY_MODEL = "anthropic/claude-3-haiku-20240307"
DEFAULT_FALLBACK_MODEL = "openai/gpt-4o-mini"


class LiteLLMClient(CIO_LLM_Client):
    """Concrete implementation using litellm for multi-provider access."""

    def __init__(self):
        super().__init__()
        try:
            import litellm

            litellm.suppress_debug_info = True
        except ImportError:
            pass
        # Circuit Breaker state
        self._failure_count = 0
        self._last_failure_time = 0.0
        self._breaker_open_until = 0.0
        (
            primary_model,
            routing_primary,
            api_base,
            _fallback_model,
            routing_fallback,
            fallback_api_base,
        ) = _resolve_llm_routes()
        if not _has_distinct_fallback(
            routing_primary, api_base, routing_fallback, fallback_api_base
        ):
            # A config problem, not an operating mode: every primary failure
            # becomes a SAFE_DEFAULTS skip/pause. Set LLM_FALLBACK_MODEL (and/or
            # LLM_FALLBACK_API_BASE) to a route distinct from the primary.
            logger.error(
                "LLM_FALLBACK_DISABLED LLM_FALLBACK_NOT_CONFIGURED primary and "
                "fallback resolve to the same route — a primary failure is retried "
                "on the same route only and then skipped; configure a distinct "
                "LLM_FALLBACK_MODEL"
            )

    def _response_format_for_completion(
        self, litellm_module: Any, routing_model: str
    ) -> dict[str, str] | None:
        if self._capability_profile == "minimal":
            return None
        if _supports_json_mode(litellm_module, routing_model):
            return {"type": "json_object"}
        return None

    def _check_circuit_breaker(self) -> str | None:
        """Check if the circuit breaker is open."""
        now = time.time()
        if self._breaker_open_until > now:
            return "CIRCUIT_BREAKER_OPEN"

        if self._breaker_open_until:
            self._breaker_open_until = 0.0
            self._failure_count = 0

        # Reset failure count if last failure was more than 5 minutes ago
        if now - self._last_failure_time > 300:
            self._failure_count = 0

        return None

    def _record_failure(self):
        """Record a failure and potentially open the circuit breaker."""
        now = time.time()
        self._last_failure_time = now
        self._failure_count += 1

        if self._failure_count >= CIRCUIT_BREAKER_FAILURE_THRESHOLD:
            self._breaker_open_until = now + CIRCUIT_BREAKER_COOLDOWN_SECONDS
            recovery_in_seconds = int(max(self._breaker_open_until - now, 0))
            logger.error(
                "LLM Circuit Breaker tripped",
                extra={
                    "breaker_state": "open",
                    "failure_count": self._failure_count,
                    "recovery_in_seconds": recovery_in_seconds,
                    "recovery_at_epoch": int(self._breaker_open_until),
                },
            )

    def _record_success(self):
        """Record a success and reset the failure count."""
        self._failure_count = 0

    async def complete(
        self, prompt_id: str, system_prompt: str, user_context: dict[str, Any]
    ) -> RawLLMResponse:
        """
        Executes an LLM completion using litellm.acompletion with retries,
        circuit breaker, and fallback model. Supports Requesty proxy via api_base.
        """
        import litellm

        transient_exceptions = _transient_llm_exceptions()

        # 1. Check Circuit Breaker
        breaker_error = self._check_circuit_breaker()
        if breaker_error:
            return RawLLMResponse(
                prompt_id=prompt_id,
                content="",
                error=breaker_error,
                model="circuit-breaker",
                input_tokens=0,
                output_tokens=0,
                latency_ms=0,
                timestamp=datetime.now(UTC),
            )

        (
            primary_model,
            routing_primary,
            api_base,
            fallback_model,
            routing_fallback,
            fallback_api_base,
        ) = _resolve_llm_routes()

        start_time = time.perf_counter()
        has_distinct_fallback = _has_distinct_fallback(
            routing_primary, api_base, routing_fallback, fallback_api_base
        )

        # 2. Retry Loop for Primary Model
        # #234 AC3 — reduced from stop_after_attempt(3)/max=10 to
        # stop_after_attempt(2)/max=3: NurseEnforcer already provides a
        # RETRY_SAFE fail-safe on the outer AUDIT_TIMEOUT_SECONDS umbrella,
        # so unbounded backoff sleep here (previously up to ~20s across 3
        # attempts, on top of request latency) was redundant with — and
        # actively fighting — that fail-safe design.
        try:
            async for attempt in AsyncRetrying(
                retry=retry_if_exception(
                    lambda exc: isinstance(exc, transient_exceptions)
                    and not _is_gateway_deadline_refusal(exc)
                ),
                wait=wait_random_exponential(
                    multiplier=1, max=LLM_RETRY_MAX_BACKOFF_SECONDS
                ),
                stop=stop_after_attempt(_primary_attempts(has_distinct_fallback)),
                reraise=True,
                before_sleep=lambda retry_state: logger.warning(
                    f"Retrying LLM call (attempt {retry_state.attempt_number})",
                    extra={
                        "prompt_id": prompt_id,
                        "exception": _transport_error_summary(
                            retry_state.outcome.exception()
                        ),
                    },
                ),
            ):
                with attempt:
                    primary_timeout = _budgeted_timeout(
                        PRIMARY_TIMEOUT.current(prompt_id),
                        leg="primary",
                        # One fallback call stays reserved, as the invariant assumes.
                        reserve=LLM_CALL_TIMEOUT_SECONDS
                        if has_distinct_fallback
                        else 0.0,
                    )
                    call_started = time.perf_counter()
                    response = await _acompletion_with_timeout(
                        litellm,
                        call_timeout=primary_timeout,
                        model=routing_primary,
                        api_base=api_base,
                        messages=[
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": json.dumps(user_context)},
                        ],
                        response_format=self._response_format_for_completion(
                            litellm, routing_primary
                        ),
                        **_primary_call_kwargs(),
                    )
                    PRIMARY_TIMEOUT.record(
                        prompt_id, time.perf_counter() - call_started
                    )

            # Success on primary
            self._record_success()
            _record_llm_call("primary", "success")
            return self._process_response(
                prompt_id, response, int((time.perf_counter() - start_time) * 1000)
            )

        except Exception as primary_error:
            # Gateway throttle (#393): the fallback shares the throttled account, so
            # fail deterministically. The breaker counts it as one failure, as today.
            if _via_gateway() and _is_gateway_throttle(primary_error):
                self._record_failure()
                _record_llm_call("primary", "account_throttled")
                logger.warning(
                    "Gateway account throttled; fallback skipped "
                    f"prompt_id={prompt_id} "
                    f"primary_error={_transport_error_summary(primary_error)}",
                    extra={"prompt_id": prompt_id, "route_class": "throttled"},
                )
                return RawLLMResponse(
                    prompt_id=prompt_id,
                    content="",
                    error=(
                        f"Primary: {_transport_error_summary(primary_error)} | "
                        "Fallback skipped: account_throttled"
                    ),
                    model=fallback_model,
                    input_tokens=0,
                    output_tokens=0,
                    latency_ms=int((time.perf_counter() - start_time) * 1000),
                    timestamp=datetime.now(UTC),
                )
            # 3. Fallback Attempt
            if not has_distinct_fallback:
                self._record_failure()
                latency_ms = int((time.perf_counter() - start_time) * 1000)
                logger.warning(
                    "LLM fallback skipped because it resolves to the failed primary "
                    f"route prompt_id={prompt_id} "
                    f"primary_error={_transport_error_summary(primary_error)}",
                    extra={
                        "prompt_id": prompt_id,
                        "route_class": "duplicate",
                    },
                )
                return RawLLMResponse(
                    prompt_id=prompt_id,
                    content="",
                    error=(
                        f"Primary: {_transport_error_summary(primary_error)} | "
                        "Fallback skipped: duplicate route"
                    ),
                    model=fallback_model,
                    input_tokens=0,
                    output_tokens=0,
                    latency_ms=latency_ms,
                    timestamp=datetime.now(UTC),
                )

            _record_llm_call("primary", "failure")
            logger.warning(
                "Primary LLM failed; attempting fallback: "
                f"{_transport_error_summary(primary_error)}",
                extra={
                    "prompt_id": prompt_id,
                    "error": _transport_error_summary(primary_error),
                },
            )

            try:
                fallback_response = await _fallback_completion_with_timeout(
                    litellm,
                    model=routing_fallback,
                    api_base=fallback_api_base,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": json.dumps(user_context)},
                    ],
                    response_format=self._response_format_for_completion(
                        litellm, routing_fallback
                    ),
                    **_fallback_call_kwargs(),
                )

                # Success on fallback
                self._record_success()
                _record_llm_call("fallback", "success")
                return self._process_response(
                    prompt_id,
                    fallback_response,
                    int((time.perf_counter() - start_time) * 1000),
                )

            except Exception as fallback_error:
                # Total failure
                self._record_failure()
                _record_llm_call("fallback", "failure")
                latency_ms = int((time.perf_counter() - start_time) * 1000)
                logger.error(
                    f"LLM Fallback failed for {prompt_id}: "
                    f"{_transport_error_summary(fallback_error)}"
                )

                return RawLLMResponse(
                    prompt_id=prompt_id,
                    content="",
                    error=(
                        f"Primary: {_transport_error_summary(primary_error)} | "
                        f"Fallback: {_transport_error_summary(fallback_error)}"
                    ),
                    model=fallback_model,
                    input_tokens=0,
                    output_tokens=0,
                    latency_ms=latency_ms,
                    timestamp=datetime.now(UTC),
                )

    async def _schema_fallback(
        self, prompt_id: str, system_prompt: str, user_context: dict[str, Any]
    ) -> "RawLLMResponse | None":
        """
        Retries with the fallback model when the primary model returns invalid JSON.
        Called by complete_with_schema on ValidationError / JSONDecodeError.
        """
        import litellm

        (
            _primary_model,
            routing_primary,
            api_base,
            fallback_model,
            routing_fallback,
            fallback_api_base,
        ) = _resolve_llm_routes()
        if not _has_distinct_fallback(
            routing_primary, api_base, routing_fallback, fallback_api_base
        ):
            # Re-sending the same prompt to the same model that just produced
            # schema-invalid output only adds latency (~3.3s per
            # STRATEGY_ASSESSOR validation_error observed on 2026-09-28).
            logger.warning(
                f"Schema fallback skipped: duplicate route prompt_id={prompt_id} "
                f"model={fallback_model}"
            )
            return None

        logger.info(
            "Schema fallback: retrying with fallback model",
            extra={"prompt_id": prompt_id, "model": fallback_model},
        )

        try:
            start_time = time.perf_counter()
            response = await _fallback_completion_with_timeout(
                litellm,
                leg="schema_fallback",
                model=routing_fallback,
                api_base=fallback_api_base,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(user_context)},
                ],
                response_format=self._response_format_for_completion(
                    litellm, routing_fallback
                ),
                **_fallback_call_kwargs(),
            )
            return self._process_response(
                prompt_id, response, int((time.perf_counter() - start_time) * 1000)
            )
        except Exception as e:
            logger.warning(
                "Schema fallback call failed",
                extra={"prompt_id": prompt_id, "error": str(e)},
            )
            return None

    async def embed(self, text: str) -> list[float]:
        """Generates real embeddings via litellm.embedding."""
        import litellm

        embedding_model = os.getenv("EMBEDDING_MODEL", "openai/text-embedding-3-small")
        api_base = os.getenv("LLM_API_BASE")

        routing_model = _build_routing_model(embedding_model, api_base)

        try:
            response = await litellm.aembedding(
                model=routing_model, input=[text], api_base=api_base
            )
            return response.data[0]["embedding"]
        except Exception as e:
            logger.error(f"Embedding generation failed: {e}")
            # Fallback to zero vector to prevent hard crashes in async audit loops
            return [0.0] * 1536

    def _process_response(
        self, prompt_id: str, response: Any, latency_ms: int
    ) -> RawLLMResponse:
        """Helper to process a successful litellm response."""
        content = response.choices[0].message.content or ""
        usage = response.usage

        cached_tokens = 0
        if hasattr(usage, "prompt_tokens_details") and usage.prompt_tokens_details:
            cached_tokens = getattr(usage.prompt_tokens_details, "cached_tokens", 0)

        # Record Metrics
        try:
            from cio.core.metrics import LLM_LATENCY, LLM_TOKENS

            LLM_LATENCY.record(
                latency_ms / 1000.0,
                {"prompt_id": prompt_id, "model": response.model},
            )
            LLM_TOKENS.add(
                usage.prompt_tokens,
                {
                    "prompt_id": prompt_id,
                    "model": response.model,
                    "token_type": "input",
                },
            )
            LLM_TOKENS.add(
                usage.completion_tokens,
                {
                    "prompt_id": prompt_id,
                    "model": response.model,
                    "token_type": "output",
                },
            )
            if cached_tokens > 0:
                LLM_TOKENS.add(
                    cached_tokens,
                    {
                        "prompt_id": prompt_id,
                        "model": response.model,
                        "token_type": "cached",
                    },
                )
        except ImportError:
            pass

        # FR63: record spend for ceiling tracking.
        try:
            from cio.core.spend_tracker import LlmSpendTracker

            LlmSpendTracker.instance().record(
                prompt_id, usage.prompt_tokens, usage.completion_tokens
            )
        except Exception:
            pass

        return RawLLMResponse(
            prompt_id=prompt_id,
            content=content,
            model=response.model,
            input_tokens=usage.prompt_tokens,
            output_tokens=usage.completion_tokens,
            cached_tokens=cached_tokens,
            latency_ms=latency_ms,
            timestamp=datetime.now(UTC),
        )

    async def get_cached(self, cache_key: str) -> str | None:
        """S5: Placeholder for Redis/Distributed cache."""
        return None

    async def put_cached(
        self, cache_key: str, data: str, ttl_seconds: int | None = None
    ):
        """S5: Placeholder for Redis/Distributed cache."""
        pass


class MockLLMClient(CIO_LLM_Client):
    """Behaviorally honest mock client for testing and local development."""

    def __init__(self, prompts_dir: str | None = None):
        super().__init__()
        import glob

        import yaml

        self._cache: dict[str, str] = {}
        self._prompts: dict[str, dict[str, Any]] = {}

        # 1. Load prompts from YAML files
        if prompts_dir is None:
            # Default to relative path from this file
            base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            prompts_dir = os.path.join(base_dir, "prompts")

        if os.path.exists(prompts_dir):
            for yaml_file in glob.glob(os.path.join(prompts_dir, "*.yaml")):
                try:
                    with open(yaml_file) as f:
                        data = yaml.safe_load(f)
                        if "prompt_id" in data:
                            self._prompts[data["prompt_id"]] = data
                except Exception as e:
                    logger.error(f"Failed to load mock prompt {yaml_file}: {e}")
        else:
            logger.warning(f"Mock prompts directory not found: {prompts_dir}")

    async def complete(
        self, prompt_id: str, system_prompt: str, user_context: dict[str, Any]
    ) -> RawLLMResponse:
        """
        Mock completion that validates context and simulates model behavior.
        Includes failure injection for testing safety nets.
        """
        start_time = time.perf_counter()

        # 0. Failure Injection (S4)
        mock_fail = user_context.get("mock_fail")
        if mock_fail:
            latency_ms = int((time.perf_counter() - start_time) * 1000)
            if mock_fail == "transport":
                return RawLLMResponse(
                    prompt_id=prompt_id,
                    content="",
                    error="SIMULATED_TRANSPORT_FAILURE",
                    model="mock-failure-injector",
                    input_tokens=0,
                    output_tokens=0,
                    latency_ms=latency_ms,
                    timestamp=datetime.now(UTC),
                )
            elif mock_fail == "malformed":
                return RawLLMResponse(
                    prompt_id=prompt_id,
                    content="INTERNAL_SERVER_ERROR: JSON_PARSE_FAILED (Not actually JSON)",
                    model="mock-failure-injector",
                    input_tokens=150,
                    output_tokens=20,
                    latency_ms=latency_ms,
                    timestamp=datetime.now(UTC),
                )
            elif mock_fail == "invalid_schema":
                return RawLLMResponse(
                    prompt_id=prompt_id,
                    content='{"unexpected_field": "hallucination", "thought_trace": "oops"}',
                    model="mock-failure-injector",
                    input_tokens=150,
                    output_tokens=30,
                    latency_ms=latency_ms,
                    timestamp=datetime.now(UTC),
                )

        # 1. Look up prompt metadata for validation
        prompt_meta = self._prompts.get(prompt_id)
        if not prompt_meta:
            logger.warning(f"No mock metadata found for prompt_id: {prompt_id}")
        else:
            # 2. Validate required context fields
            required_fields = prompt_meta.get("required_context_fields", [])
            for field in required_fields:
                if field not in user_context:
                    latency_ms = int((time.perf_counter() - start_time) * 1000)
                    error_msg = f"MISSING_CONTEXT_FIELD: {field}"
                    logger.error(f"Mock validation failed for {prompt_id}: {error_msg}")
                    return RawLLMResponse(
                        prompt_id=prompt_id,
                        content="",
                        error=error_msg,
                        model="mock-validator",
                        input_tokens=0,
                        output_tokens=0,
                        latency_ms=latency_ms,
                        timestamp=datetime.now(UTC),
                    )

        # 3. Simulate success with scenario-based logic
        content = self._simulate_classification(prompt_id, user_context)

        latency_ms = int((time.perf_counter() - start_time) * 1000)

        # 4. Record Metrics (Epic 5)
        try:
            from cio.core.metrics import LLM_LATENCY, LLM_TOKENS

            model = "mock-claude-3-haiku"
            LLM_LATENCY.record(
                latency_ms / 1000.0,
                {"prompt_id": prompt_id, "model": model},
            )
            LLM_TOKENS.add(
                150,
                {"prompt_id": prompt_id, "model": model, "token_type": "input"},
            )
            LLM_TOKENS.add(
                50,
                {"prompt_id": prompt_id, "model": model, "token_type": "output"},
            )
            LLM_TOKENS.add(
                240,
                {"prompt_id": prompt_id, "model": model, "token_type": "cached"},
            )
        except ImportError:
            pass

        return RawLLMResponse(
            prompt_id=prompt_id,
            content=content,
            model="mock-claude-3-haiku",
            input_tokens=150,
            output_tokens=50,
            cached_tokens=240,
            latency_ms=max(latency_ms, 50),  # At least 50ms for realism
            timestamp=datetime.now(UTC),
        )

    async def embed(self, text: str) -> list[float]:
        """Behaviorally honest mock embedding (deterministic for same text)."""
        import hashlib

        # Create a semi-random but deterministic vector based on input text
        hash_val = int(
            hashlib.md5(text.encode(), usedforsecurity=False).hexdigest(), 16
        )  # noqa: S324
        return [(hash_val % (i + 1)) / float(hash_val % 100 + 1) for i in range(1536)]

    def _simulate_classification(self, prompt_id: str, context: dict[str, Any]) -> str:
        """
        Simulates LLM classification based on input context values.
        Returns a valid JSON string matching the expected domain model.
        """
        if prompt_id == "PETROSA_PROMPT_REGIME_CLASSIFIER":
            vol = context.get("volatility_percentile", 0.5)
            trend = context.get("trend_strength", 0.0)

            if vol > 0.9:
                regime, conf = "high_volatility", "high"
                trace = f"Volatility percentile {vol} is extreme; classifying as high_volatility."
            elif trend > 0.8:
                regime, conf = "trending_bull", "high"
                trace = f"Trend strength {trend} is strongly positive."
            elif trend < -0.8:
                regime, conf = "trending_bear", "high"
                trace = f"Trend strength {trend} is strongly negative."
            elif -0.2 <= trend <= 0.2:
                regime, conf = "ranging", "medium"
                trace = f"Trend strength {trend} is near zero; classifying as ranging."
            else:
                regime, conf = "choppy", "low"
                trace = "Signals are mixed or weak; defaulting to choppy/low."

            payload = {
                "regime": regime,
                "regime_confidence": conf,
                "volatility_level": "medium",  # Mock default
                "primary_signal": f"mock_vol_{vol}_trend_{trend}",
            }
            if self._capability_profile != "minimal":
                payload["thought_trace"] = trace
            return json.dumps(payload)

        if prompt_id == "PETROSA_PROMPT_STRATEGY_ASSESSOR":
            losses = context.get("consecutive_losses", 0) or 0
            delta = context.get("win_rate_delta", 0.0) or 0.0

            if losses >= 3:
                health, fit, rec = "failing", "poor", "pause"
                trace = f"Strategy has {losses} consecutive losses; emergency pause recommended."
            elif delta < -0.1:
                health, fit, rec = "degraded", "neutral", "reduce"
                trace = f"Win rate delta {delta} is significantly negative; reducing exposure."
            else:
                health, fit, rec = "healthy", "good", "run"
                trace = "Strategy health signals are within normal parameters."

            payload = {
                "health": health,
                "regime_fit": fit,
                "activation_recommendation": rec,
                "param_change": None,
            }
            if self._capability_profile != "minimal":
                payload["thought_trace"] = trace
            return json.dumps(payload)

        if prompt_id == "PETROSA_PROMPT_ACTION_CLASSIFIER":
            hard_blocked = context.get("hard_blocked", False)
            health = context.get("health")
            rec = context.get("activation_recommendation")
            gross_ev = context.get("gross_ev", 0.0) or 0.0

            if hard_blocked:
                action, just = "block", "Hard blocked by engine limits."
                trace = "Code Engine safety gate triggered. Bypassing all logic."
            elif health == "failing" or rec == "pause":
                action, just = (
                    "pause_strategy",
                    "Strategy is failing or pause recommended.",
                )
                trace = f"Strategy health {health} / activation {rec} requires pause."
            elif health == "healthy" and gross_ev > 0:
                action, just = "execute", "Healthy strategy with positive EV."
                trace = f"Positive EV {gross_ev} on healthy strategy. Execution recommended."
            else:
                action, just = "skip", "Mixed signals or low conviction."
                trace = "Defaulting to skip as no strong execute/pause signals met."

            payload = {"action": action, "justification": just}
            if self._capability_profile != "minimal":
                payload["thought_trace"] = trace
            return json.dumps(payload)

        return "{}"

    async def get_cached(self, cache_key: str) -> str | None:
        """Retrieves result from in-memory cache."""
        return self._cache.get(cache_key)

    async def put_cached(
        self, cache_key: str, data: str, ttl_seconds: int | None = None
    ):
        """Stores result in in-memory cache."""
        self._cache[cache_key] = data

    def seed_cache(self, cache_key: str, data: str):
        """S5: Explicit API for seeding the mock's cache for HOT path tests."""
        self._cache[cache_key] = data
