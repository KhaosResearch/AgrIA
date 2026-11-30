import structlog
from langchain_core.messages import AIMessage

from ...config.constants import CAP_FORMS_PATH
from ...models.chat_models import LocalChat
from ...models.state_models import AgrIAState
from ...utils.chat_utils import get_recent_history
from ...utils.nodes_utils import load_prompt_asset

logger = structlog.get_logger(__name__)


def cap_application_assist_node(state: AgrIAState, client, model_name: str) -> dict:
    """LangGraph Node: combined eco-regime + CAP application assist.

    Runs right after the parcel report passes validation, but only when the user
    opted in via the "Eco-regime + PAC application assist" checkbox (which sets
    ``state["cap_assist"]``). Unlike ``cap_application_node`` (a multi-turn,
    slot-driven form workflow), this node is a one-shot advisor: it reads the
    freshly generated ``assessment_report``, the parcel ``crop_metadata`` (which
    already carries the land-use / irrigation / slope values the user confirmed
    in the chat form) and the redacted CAP form examples, and produces a single
    bilingual-friendly answer that (a) summarises the eco-regime outcome and
    (b) walks the farmer through which fields of the Solicitud Única to fill in
    to claim it.

    The node resets ``cap_assist`` to ``False`` so the assist is a one-shot per
    report: the farmer re-enables it by re-checking the box and re-confirming the
    parcel.
    """
    lang = state.get("lang", "es")
    logger.info("cap_application_assist_node: starting", lang=lang)

    # The parcel metadata already merges the user's chat-form values (land use,
    # surface, irrigation coefficient and slope) into the SIGPAC data upstream,
    # so it is the single source of truth for the numbers the assist references.
    crop_metadata = state.get("crop_metadata") or {}
    assessment_report = state.get("assessment_report") or ""

    # Guard: the assist needs parcel context. When the farmer triggers it with
    # an empty thread (no parcel loaded and no form submitted yet) we answer
    # with a short, deterministic prompt instead of running an empty LLM call.
    if not crop_metadata and not assessment_report:
        no_data_message = (
            "Para poder ayudarte a rellenar tu solicitud de ayudas de "
            "Ecorregímenes necesito los datos de tu parcela. Rellena el "
            "formulario de datos de parcela (uso de suelo, superficie, "
            "regadío y pendiente) y vuelve a pulsar «Rellenar solicitud»."
            if lang == "es"
            else "To help you fill in your Eco-scheme aid application I need "
            "your parcel data. Fill in the parcel data form (land use, "
            "surface, irrigation and slope) and press «Fill in application» "
            "again."
        )
        logger.info(
            "cap_application_assist_node: no parcel context available, "
            "returning deterministic no-data prompt."
        )
        return {
            "messages": [AIMessage(content=no_data_message)],
            "cap_assist": False,
        }

    # Load the dedicated assist prompt (language-specific, root fallback).
    system_instruction = load_prompt_asset("CAP_ASSIST.md", lang)

    # Build the dynamic context block from the available state.
    context_parts = []
    if crop_metadata:
        context_parts.append(f"<crop_metadata>\n{crop_metadata}\n</crop_metadata>")
    if assessment_report:
        context_parts.append(
            f"<assessment_report>\n{assessment_report}\n</assessment_report>"
        )
    context_block = (
        "\n\n".join(context_parts)
        if context_parts
        else ("(No parcel metadata or assessment report is available yet.)")
    )

    # Inject the redacted CAP application form as a structural reference so the
    # assistant can point to the exact sections/fields the farmer must complete.
    cap_form_path = CAP_FORMS_PATH / "cap_form_redacted_JM.md"
    cap_form_context = ""
    if cap_form_path.exists():
        cap_form_context = (
            f"\n\n<cap_form_reference>\n{cap_form_path.read_text(encoding='utf-8')}\n"
            "</cap_form_reference>"
        )
        logger.debug("cap_application_assist_node: injected CAP form reference")

    # Keep the recent conversational context so the assist can acknowledge the
    # farmer's latest words (e.g. the trigger that started the report).
    # Filter out the ###CAP_ASSIST### trigger message itself: it carries no
    # semantic content and would only confuse the LLM.
    raw_history = state.get("messages", [])[:-1]
    filtered_history = [
        m for m in raw_history if "###CAP_ASSIST###" not in str(m.content)
    ]
    history_init = get_recent_history(filtered_history, max_turns=6)

    cap_chat = LocalChat(
        client=client,
        model_name=model_name,
        system_instruction=system_instruction,
        history_init=history_init,
        max_context_tokens=30000,
    )

    # Language-aware prompt: the system instruction already sets the language,
    # but the user prompt must also be in the correct language so the LLM
    # does not default to English when the context is sparse.
    if lang == "es":
        user_prompt = (
            f"Aquí está el contexto de la parcela que acabo de evaluar:\n{context_block}\n\n"
            f"{cap_form_context}\n\n"
            "Basándote en el informe de evaluación y los datos de la parcela anteriores, "
            "dame la asistencia combinada de ecorregímenes + solicitud PAC: resume para "
            "cuál(es) ecorregímen(es) es elegible mi parcela y el pago esperado, y luego "
            "dime exactamente qué campos de la Solicitud Única necesito rellenar para "
            "solicitarlo. Señala cualquier dato que parezca inconsistente o faltante. "
            "Responde SIEMPRE en español."
        )
    else:
        user_prompt = (
            f"Here is the parcel context I just assessed:\n{context_block}\n\n"
            f"{cap_form_context}\n\n"
            "Based on the assessment report and the parcel data above, give me the "
            "combined eco-regime + CAP application assist: summarise which eco-scheme(s) "
            "my parcel qualifies for and the expected payment, then tell me exactly which "
            "fields of the Solicitud Única I need to fill in to claim it. Flag any data "
            "that looks inconsistent or missing."
        )

    response = cap_chat.send_message(user_prompt)
    logger.info(
        "cap_application_assist_node: completed",
        response_length=len(response.text),
    )

    return {
        "messages": [AIMessage(content=response.text)],
        # One-shot: clear the flag so a later report does not re-trigger the
        # assist unless the farmer opts in again.
        "cap_assist": False,
    }
