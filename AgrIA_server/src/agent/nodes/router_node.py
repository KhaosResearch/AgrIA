import json
from typing import Literal

import structlog
from langchain_core.messages import AIMessage

from ...models.chat_models import LocalChat
from ...models.state_models import INTENT_REGISTRY, AgrIAState
from ...utils.chat_utils import get_recent_history
from ...utils.nodes_utils import load_prompt_asset

logger = structlog.get_logger(__name__)

# Backwards-compatible alias. The canonical set lives in `state_models`
# (`INTENT_REGISTRY`) so the graph edge map and the classifier share one source.
VALID_INTENTS = Literal[tuple(INTENT_REGISTRY)]  # type: ignore[valid-type]

# A pending CAP slot question outranks every other intent: the farmer is
# answering a field, so the message must reach the guard, not the LLM router.
CAP_SLOT_PREFIX = "AWAITING_SLOT:"

# Below this classifier confidence we do not trust a single label: the turn is
# routed to `basic_chat`, which is instructed to ask one clarifying question
# instead of guessing. This turns a silent misroute into a recoverable one.
ROUTER_CONFIDENCE_THRESHOLD = 0.55


def _log_routing(
    source: str,
    primary: str,
    confidence: float | None,
    secondary: str | None = None,
    **extra,
) -> None:
    """Single telemetry point for every routing decision.

    A misroute used to be invisible: the model could return `basic_chat` and the
    classifier could crash, and both looked identical downstream. Logging the
    source (fast-path vs llm vs fallback), the confidence and any secondary
    intent makes every decision auditable and gives the eval harness a hook.
    """
    logger.info(
        "router_decision",
        source=source,
        primary=primary,
        confidence=confidence,
        secondary=secondary,
        **extra,
    )


def _clarification_message(lang: str) -> str:
    """Bilingual nudge used when the classifier is not confident enough."""
    if lang == "en":
        return (
            "I want to make sure I help you with the right thing. Could you tell me "
            "whether you'd like to (a) check the rules or requirements of an "
            "eco-scheme, (b) find out the payment rates, (c) start or continue "
            "filling in your CAP application, or (d) generate a parcel report?"
        )
    return (
        "Quiero asegurarme de ayudarte con lo correcto. ¿Podrías indicarme si quieres "
        "(a) consultar las normas o requisitos de un ecorregímen, (b) conocer los "
        "importes de pago, (c) empezar o continuar rellenando tu solicitud CAP, o "
        "(d) generar un informe de tu parcela?"
    )


def _parse_router_json(response_text: str) -> dict:
    """Extract the router JSON object, tolerating code fences and prose."""
    candidate = response_text.strip()
    if candidate.startswith("```"):
        candidate = candidate.split("```")[1]
        if candidate.lstrip().lower().startswith("json"):
            candidate = candidate.lstrip()[4:]
    start, end = candidate.find("{"), candidate.rfind("}")
    if start == -1 or end <= start:
        return {}
    try:
        parsed = json.loads(candidate[start : end + 1])
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _valid_intent(value: object) -> str | None:
    """Return `value` if it is a known intent, else None (single source check)."""
    if isinstance(value, str) and value in INTENT_REGISTRY:
        return value
    return None


def route_with_confidence(state: AgrIAState, client, model_name: str) -> dict:
    """Hybrid router that also exposes the classifier's confidence and token usage.

    Returns a dict with:
      - ``route``: the node name to run (identical to what the graph expects).
      - ``primary``: the raw primary intent the classifier produced, *before* the
        confidence threshold is applied, so eval harnesses can re-threshold.
      - ``confidence``: classifier confidence in [0, 1]; None for fast-paths that
        are confident by construction and for the empty/error paths.
      - ``source``: ``fast_path`` | ``llm`` | ``llm_invalid`` | ``llm_error`` | ``empty``.
      - ``usage``: the LLM call's ``usage_metadata`` (token counts) or None when no
        LLM round-trip happened.

    ``deterministic_router`` is a thin wrapper over this that returns only
    ``route``, so the graph keeps its exact signature and behaviour.
    """
    messages = state.get("messages", [])
    if not messages:
        _log_routing("empty", "basic_chat", None)
        return {
            "route": "basic_chat",
            "primary": "basic_chat",
            "confidence": None,
            "source": "empty",
            "usage": None,
        }

    pending_action = state.get("pending_action") or ""

    # The guard decides whether the message answers the pending field or shifts
    # topic; routing is deterministic and language-agnostic by construction.
    if pending_action.startswith(CAP_SLOT_PREFIX):
        _log_routing("fast_path", "cap_slot_guard", 1.0, slot=pending_action)
        return {
            "route": "cap_slot_guard",
            "primary": "cap_slot_guard",
            "confidence": 1.0,
            "source": "fast_path",
            "usage": None,
        }

    last_msg = messages[-1]
    text_content = str(last_msg.content).strip()

    # Fast-Path 1: Empty input check
    if not text_content:
        _log_routing("fast_path", "basic_chat", 1.0)
        return {
            "route": "basic_chat",
            "primary": "basic_chat",
            "confidence": 1.0,
            "source": "fast_path",
            "usage": None,
        }

    # Fast-Path 2: System tag check for report generation (both variants)
    if (
        "###DESCRIBE_SHORT_IMAGE###" in text_content
        or "###DESCRIBE_LONG_IMAGE###" in text_content
    ):
        _log_routing("fast_path", "report_generator", 1.0)
        return {
            "route": "report_generator",
            "primary": "report_generator",
            "confidence": 1.0,
            "source": "fast_path",
            "usage": None,
        }

    # Fast-Path 3: CAP workflow command tags (injected by UI action buttons)
    # These bypass the LLM classifier entirely for deterministic routing.
    if "###CAP_STATUS###" in text_content:
        _log_routing("fast_path", "cap_form_status", 1.0)
        return {
            "route": "cap_form_status",
            "primary": "cap_form_status",
            "confidence": 1.0,
            "source": "fast_path",
            "usage": None,
        }
    if "###CAP_PAUSE###" in text_content:
        _log_routing("fast_path", "cap_slot_guard", 1.0)
        return {
            "route": "cap_slot_guard",
            "primary": "cap_slot_guard",
            "confidence": 1.0,
            "source": "fast_path",
            "usage": None,
        }
    if "###CAP_CANCEL###" in text_content:
        _log_routing("fast_path", "clear_cap_workflow", 1.0)
        return {
            "route": "clear_cap_workflow",
            "primary": "clear_cap_workflow",
            "confidence": 1.0,
            "source": "fast_path",
            "usage": None,
        }
    if "###CAP_ASSIST###" in text_content:
        _log_routing("fast_path", "cap_application_assist", 1.0)
        return {
            "route": "cap_application_assist",
            "primary": "cap_application_assist",
            "confidence": 1.0,
            "source": "fast_path",
            "usage": None,
        }

    # Fallback: LLM Intent Classifier
    try:
        system_instruction = load_prompt_asset("INTENT.md")

        classifier_chat = LocalChat(
            client=client,
            model_name=model_name,
            system_instruction=system_instruction,
            history_init=get_recent_history(messages[:-1], max_turns=6),
            max_context_tokens=25000,
        )

        user_prompt = (
            f"Classify the intent of the last message in this context:\n"
            f"<last_user_message>\n{text_content}\n</last_user_message>"
        )

        response_wrapper = classifier_chat.send_message(user_prompt)
        usage = getattr(response_wrapper, "usage_metadata", None)
        data = _parse_router_json(response_wrapper.text)

        primary = _valid_intent(data.get("intent"))
        if primary is None:
            # Unknown label: treat as a low-signal turn rather than a valid route.
            _log_routing("llm_invalid", "basic_chat", None, raw=str(data.get("intent")))
            state["secondary_intent"] = None
            return {
                "route": "basic_chat",
                "primary": None,
                "confidence": None,
                "source": "llm_invalid",
                "usage": usage,
            }

        try:
            confidence = float(data.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        confidence = max(0.0, min(1.0, confidence))

        # Secondary intent: only kept when valid and different from the primary.
        secondary = _valid_intent(data.get("secondary_intent"))
        if secondary == primary:
            secondary = None

        _log_routing("llm", primary, confidence, secondary=secondary)

        if confidence < ROUTER_CONFIDENCE_THRESHOLD:
            # Not confident enough to commit to a label: ask, don't guess.
            state["secondary_intent"] = None
            return {
                "route": "clarify",
                "primary": primary,
                "confidence": confidence,
                "source": "llm",
                "usage": usage,
            }

        state["secondary_intent"] = secondary
        return {
            "route": primary,
            "primary": primary,
            "confidence": confidence,
            "source": "llm",
            "usage": usage,
        }

    except Exception as e:  # noqa: BLE001
        # Distinguish a crash from a low-confidence verdict in the logs.
        logger.warning("router_classifier_failed", error=str(e))
        _log_routing("llm_error", "basic_chat", None, error=str(e))
        state["secondary_intent"] = None
        return {
            "route": "basic_chat",
            "primary": "basic_chat",
            "confidence": None,
            "source": "llm_error",
            "usage": None,
        }


def deterministic_router(state: AgrIAState, client, model_name: str) -> str:
    """Hybrid Graph Router — returns only the node name to run.

    Thin wrapper over :func:`route_with_confidence`, which also exposes the
    classifier's confidence and token usage. The graph edge function only needs
    the route, so it keeps its original ``-> str`` signature and behaviour.
    """
    return route_with_confidence(state, client, model_name)["route"]


def clear_cap_workflow(state: AgrIAState) -> dict:
    """LangGraph Node: drop a CAP workflow when the farmer cancels or changes topic.

    Clears all CAP workflow state (form data, pending action, alignment, rates)
    and generates a confirmation message so the user knows the application was
    cancelled. The farmer can start a new application at any time.
    """
    lang = state.get("lang", "es")
    logger.info("cap_workflow_cleared", pending_action=state.get("pending_action"))
    confirmation = (
        "Tu solicitud de ecorregímenes ha sido cancelada. "
        "Puedes comenzar una nueva solicitud cuando quieras."
        if lang == "es"
        else "Your eco-scheme application has been cancelled. "
        "You can start a new application whenever you like."
    )
    return {
        "pending_action": None,
        "cap_workflow": None,
        "cap_alignment": None,
        "cap_form_data": None,
        "cap_rates": None,
        "messages": [AIMessage(content=confirmation)],
    }


def cap_guard_edge(state: AgrIAState) -> str:
    """Separate interruption intents from normal CAP field extraction.

    Returns one of: "cap_interruption", "cap_application", "clear_cap_workflow".
    The cancel classification routes to `clear_cap_workflow` so the node is
    actually reachable in the graph (it was previously dead code).
    """

    alignment = state.get("cap_alignment") or {}
    classification = alignment.get("classification")

    if classification == "cancel":
        return "clear_cap_workflow"

    if classification in {"topic_change", "pause", "resume"}:
        return "cap_interruption"

    return "cap_application"
