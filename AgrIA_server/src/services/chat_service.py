import asyncio
import io
import os

import pdfplumber
import structlog
from google.genai import Client as GeminiGenAIClient
from google.genai.types import Content
from langchain_core.messages import HumanMessage
from PIL import Image
from run_agent import AIAgent

from ..agent.graph import AGRIA_GRAPH as agent_graph
from ..config.constants import (
    PDF_CONTEXT_HEADER,
    SHORT_DESC_TRIGGER,
    TEMP_DIR,
)
from ..config.llm_client import client, vlm_client
from ..models.satellite_analyzer import SatelliteImageAnalyzer
from ..utils.chat_utils import (
    generate_image_context_data,
    merge_form_land_uses,
    save_image_and_get_path,
)
from ..utils.llm_utils import get_aux_image_description
from ..utils.nodes_utils import load_prompt_asset
from .ecoscheme_payments.main import get_ecoscheme_payments_data

logger = structlog.getLogger()


def _generate_user_response_sync(
    user_input: str,
    lang: str,
    file=None,
    filename: str | None = None,
    thread_id: str = "default_session",
) -> str:
    """
    Sends user input to chat and retrieves output.
    Args:
        user_input (str): User input fron frontend.
        file: File content in bytes.
        filename (str): Name of the image file.
    Returns:
        response.text (str): Response from model.
    """
    try:
        final_input = user_input
        if None not in [file, filename]:
            ext = os.path.splitext(filename)[-1]
            if ext in [".png", ".jpg", ".jpeg"]:
                input_for_llm, image_context_prompt = get_image_description(
                    file, filename, lang
                )
                final_input = str(
                    "\n\n".join(
                        [image_context_prompt, "\n".join(input_for_llm), user_input]
                    )
                )
            elif ext == ".pdf":
                pdf_payload = extract_structured_pdf_content(file, filename, lang)
                final_input = f"{user_input}\n---\n{pdf_payload}"

        inputs = {
            "lang": lang,
            "messages": [HumanMessage(content=final_input)],
        }
        config = {"configurable": {"thread_id": thread_id}}
        invoke_method = getattr(agent_graph, "ainvoke", None)
        if invoke_method is not None:
            output_state = asyncio.run(invoke_method(inputs, config=config))
        else:
            output_state = agent_graph.invoke(inputs, config=config)
        response = str(output_state["messages"][-1].content)
        return response
    except Exception as e:
        import traceback

        tb = traceback.extract_tb(e.__traceback__)
        frame = tb[-1]

        logger.error(
            "Error while generating response",
            error=str(e),
            file=frame.filename,
            line=frame.lineno,
            function=frame.name,
        )

        raise


async def generate_user_response(
    user_input: str,
    lang: str,
    file=None,
    filename: str | None = None,
    thread_id: str = "default_session",
) -> str:
    return await asyncio.to_thread(
        _generate_user_response_sync,
        user_input,
        lang,
        file,
        filename,
        thread_id,
    )


def get_image_description(file, filename, lang):
    """
    Handles the image upload and description generation.
    """
    filepath = save_image_and_get_path(file, filename)
    filepath = filepath.replace("\\", "/")  # Ensure consistent path format
    image = Image.open(filepath)
    image_context_prompt = {
        "en": "DATE: *No Data*\nLAND USE: *No Data*",
        "es": "FECHA: *Sin datos*\nCULTIVO: *Sin datos*",
    }
    image_desc_prompt = SHORT_DESC_TRIGGER

    image_desc_prompt += f"\n```{image_context_prompt[lang]}\n```"

    if vlm_client is not None:
        image_path = TEMP_DIR / str(filename).split("?")[0]
        image = Image.open(image_path)

        logger.info(
            "Analyzing image layout using auxiliary Multi-modal Language Model engine..."
        )

        # Trigger your auxiliary vision model
        extracted_visual_description = get_aux_image_description(
            image_obj=image, lang=lang
        )

        # Reconstruct the text chain to Hermes using the extracted description string
        llm_payload = [
            f"Visual Analysis Report of Parcel: {extracted_visual_description}",
            image_desc_prompt,
        ]
        input_for_llm = llm_payload
    else:
        text = {
            "es": "Lo siento, no puedo procesa imágenes directamente sin mis funcionalidades auxiliares de lectura de archivos.\nSi necesitas que te ayude a evaluar una parcela, por favor, usa el módulo de **Buscador de Parcelas**.",
            "en": "Sorry, I can't process images directly without my file reading auxiliary features.\nIf you need help assessing a parcel, please use the **Parcel Finder** module.",
        }
        input_for_llm = text[lang]

    return input_for_llm, image_context_prompt[lang]


def extract_structured_pdf_content(file, filename, lang) -> str:
    """
    Reads a SpooledTemporaryFile stream of an administrative form PDF,
    extracting clean text, checkboxes, and tables as structured Markdown.
    """
    try:
        # Seek to start and read into memory
        file.seek(0)
        pdf_bytes = io.BytesIO(file.read())
        file.seek(0)  # Always reset stream cursor back to start

        pages_output = []

        with pdfplumber.open(pdf_bytes) as pdf:
            for page_idx, page in enumerate(pdf.pages):
                page_lines = []
                page_lines.append(f"### PAGE {page_idx + 1}\n")

                # 1. Extract tables formatted as Markdown Tables
                tables = page.extract_tables()
                if tables:
                    for table in tables:
                        if not table or len(table) < 1:
                            continue

                        # Process table header
                        header = [
                            str(cell).strip().replace("\n", " ") if cell else ""
                            for cell in table[0]
                        ]
                        page_lines.append("| " + " | ".join(header) + " |")
                        page_lines.append(
                            "| " + " | ".join(["---"] * len(header)) + " |"
                        )

                        # Process table rows
                        for row in table[1:]:
                            cleaned_row = [
                                str(cell).strip().replace("\n", " ") if cell else ""
                                for cell in row
                            ]
                            page_lines.append("| " + " | ".join(cleaned_row) + " |")

                        page_lines.append("")  # Blank line after table

                # 2. Extract regular page text (preserves unicode checkboxes like ☑ and ☐)
                text = page.extract_text(layout=False)
                if text:
                    # Clean double blank lines while keeping line integrity
                    cleaned_text = "\n".join(
                        [line.strip() for line in text.splitlines() if line.strip()]
                    )
                    page_lines.append(cleaned_text)

                pages_output.append("\n".join(page_lines))

        # Format PDF payload to LLM
        pdf_text = "\n\n---\n\n".join(pages_output)
        header = PDF_CONTEXT_HEADER.get(lang, PDF_CONTEXT_HEADER["en"]).format(
            filename=filename
        )
        pdf_payload = f"{header}```markdown\n{pdf_text}\n```"

        return pdf_payload

    except Exception as e:  # noqa: BLE001
        logger.error(f"Error parsing structured PDF with pdfplumber: {e}")
        return f"[PDF Parsing Error: Unable to parse document due to {e!s}]"


def _get_parcel_description_sync(
    image_date: str,
    land_uses: list[dict],
    query: list[dict],
    image_filename: str,
    lang: str = "es",
    thread_id: str = "default_session",
    cap_assist: bool = False,
    form_land_uses: list[dict] | None = None,
) -> dict:
    """
    Handles the parcel information reading and description.
    Args:
        image_date (str): Date of the image.
        land_uses (list[dict]): List of land uses present in the state.
        query (list[dict]): List all parcels' detailed info. present in the state.
        image_filename (str): Name of the image file.
        lang (str): Current interface language (`es`/ `en`).
        thread_id (str): Conversation thread id.
        cap_assist (bool): If True, the graph runs the combined eco-regime +
            CAP application assist right after the report passes validation.
        form_land_uses (list[dict] | None): User values from the chat form
            (land use, surface, irrigation, slope) that override SIGPAC data.
    Returns:
        response (dict:{text:str, imagedesc:str}): Contains the text response and image description.
    """
    try:
        logger.info("Retrieveing parcel data...")
        # The farmer's chat-form values are the source of truth for the assist:
        # merge them into the SIGPAC land uses / query before building context.
        land_uses, query = merge_form_land_uses(land_uses, query, form_land_uses)
        cleaned_land_uses = []
        for lu in land_uses:
            lu["uso_sigpac"] = lu.get("uso_sigpac", "").split("-")[0].strip()
            cleaned_land_uses.append(lu)
        image_context_data = generate_image_context_data(
            image_date, cleaned_land_uses, query
        )
        json_data = get_ecoscheme_payments_data(image_context_data[lang], lang)
        with open(TEMP_DIR / "ecoscheme_data.json", "w") as f:
            import json

            json.dump(json_data, f, indent=4)

        # Insert image context prompt and read image desc file
        desc_trigger = SHORT_DESC_TRIGGER
        image_desc_prompt = f"\n```{image_context_data[lang]}\n```"

        image_indication_options = {
            "es": "Estas son las características de la parcela cuya imagen te paso. Tenlo en cuenta para tu descripción en español:",
            "en": "These are the parcel's features whose image I am sending you. Take them into account for your description in English:",
        }
        image_indication_prompt = str(
            f"{desc_trigger}\n{image_indication_options[lang]}\n"
        )
        # Open image from path
        image_path = TEMP_DIR / str(image_filename).split("?")[0]

        if isinstance(vlm_client, AIAgent):
            logger.info(
                "Analyzing image layout using Hermes Agent with satellite-image-analysis skill..."
            )

            # 1. Execute analyzer in native Python (Instant < 100ms)
            analyzer = SatelliteImageAnalyzer(image_path)
            metrics = analyzer.analyze_patterns()
            logger.debug(
                "Satellite image analysis metrics:\n%s", json.dumps(metrics, indent=2)
            )

            # 2. Build direct text prompt for Hermes (No tool-call loop required)
            prompt = (
                f"Synthesize the following satellite imagery metrics and land use data into an organic, 50-60 word visual description.\n\n"
                f"Visual Analysis Metrics:\n{json.dumps(metrics, indent=2)}\n\n"
                f"SIGPAC Land Use Data:\n{json.dumps(cleaned_land_uses, indent=2)}\n\n"
                f"Instructions:\n"
                f"- Classify the landscape naturally (e.g., agricultural field / bare soil parcel).\n"
                f"- Mention the dominant color tones (e.g., warm light-ochre, earthy brown) and any subtle patchiness.\n"
                f"- Connect the absence of green vegetation (<1%) with the SIGPAC overexploited/agricultural status.\n"
                f"- Do not infer any crop types/names from SIGPAC land use identifiers, use them as.is.\n"
                f"- Output ONLY the final 50-60 word narrative paragraph."
            )

            # 3. Call Hermes with pure text (Fast single-turn response)
            response = vlm_client.run_conversation(user_message=prompt)
            extracted_visual_description = response["final_response"]

            logger.debug("VLM image description:\n%s", extracted_visual_description)

        elif isinstance(vlm_client, GeminiGenAIClient):
            logger.info(
                "Analyzing image layout using auxiliary Multi-modal Language Model engine..."
            )
            # Trigger your auxiliary vision model
            image = Image.open(image_path)
            extracted_visual_description = get_aux_image_description(
                image_obj=image, lang=lang
            )

        # Reconstruct the text chain to model using the extracted description string
        if extracted_visual_description:
            model_payload = "\n".join(
                [
                    image_indication_prompt,
                    f"Visual Analysis Report of Parcel: {extracted_visual_description}",
                    image_desc_prompt,
                ]
            )
        else:
            logger.info(
                "No auxiliary Multi-modal Language Model engine detected. Using only image context data for description generation..."
            )
            model_payload = f"{image_indication_prompt}\n{image_desc_prompt}"

        inputs = {
            "crop_metadata": json_data,
            "lang": lang,
            "messages": [HumanMessage(content=model_payload)],
            "visual_description": extracted_visual_description,
            # A new parcel invalidates the previous assessment: clear it so
            # cap_application does not inject a stale report from another parcel.
            "assessment_report": None,
            # One-shot opt-in for the combined eco-regime + CAP application
            # assist (consumed and reset by the cap_application_assist node).
            "cap_assist": cap_assist,
        }
        config = {"configurable": {"thread_id": thread_id}}
        output_state = agent_graph.invoke(inputs, config=config)
        response = str(output_state["messages"][-1].content)

        response = {
            "text": response,
            "imageDesc": image_context_data,
        }

        return response
    except Exception as e:
        logger.error(f"Error while getting parcel description:\t{e}")
        raise


async def get_parcel_description(
    image_date: str,
    land_uses: list[dict],
    query: list[dict],
    image_filename: str,
    lang: str = "es",
    thread_id: str = "default_session",
    cap_assist: bool = False,
    form_land_uses: list[dict] | None = None,
) -> dict:
    return await asyncio.to_thread(
        _get_parcel_description_sync,
        image_date,
        land_uses,
        query,
        image_filename,
        lang,
        thread_id,
        cap_assist,
        form_land_uses,
    )


def _send_form_land_uses_sync(
    form_land_uses: list[dict],
    lang: str = "es",
    thread_id: str = "default_session",
) -> dict:
    """Inject the farmer's chat-form parcel data into the thread's state.

    Used when the farmer fills in the chat parcel form *without* having loaded a
    parcel from the parcel finder (e.g. they could not find their parcel). It
    builds the same ``crop_metadata`` the parcel-description flow produces
    (eco-scheme payments data derived from the land uses / irrigation / slope
    values) and stores it in the thread via ``update_state``. The
    ``cap_application_assist`` node then reads ``crop_metadata`` as usual when
    the farmer presses "Rellenar solicitud".

    Args:
        form_land_uses (list[dict]): User values from the chat form, each with
            ``uso_sigpac``, ``superficie_admisible``, ``coef_regadio`` and
            ``pendiente_media``.
        lang (str): Current interface language (`es`/`en`).
        thread_id (str): Conversation thread id.

    Returns:
        dict: ``{"injected": bool}`` — whether the data was stored.
    """
    if not form_land_uses:
        return {"injected": False}

    # Reuse the same land-use / query merge the parcel flow uses so the form
    # values become the source of truth (they override any SIGPAC data).
    land_uses, query = merge_form_land_uses([], [], form_land_uses)
    cleaned_land_uses = []
    for lu in land_uses:
        lu["uso_sigpac"] = lu.get("uso_sigpac", "").split("-")[0].strip()
        cleaned_land_uses.append(lu)

    image_context_data = generate_image_context_data("N/A", cleaned_land_uses, query)
    json_data = get_ecoscheme_payments_data(image_context_data[lang], lang)

    config = {"configurable": {"thread_id": thread_id}}
    agent_graph.update_state(
        config,
        {
            "crop_metadata": json_data,
            # A manual form entry invalidates any previous assessment so the
            # assist does not inject a stale report from another parcel.
            "assessment_report": None,
        },
    )
    logger.info(
        "send_form_land_uses: injected crop_metadata for thread",
        thread_id=thread_id,
        land_uses=len(cleaned_land_uses),
    )
    return {"injected": True}


async def send_form_land_uses(
    form_land_uses: list[dict],
    lang: str = "es",
    thread_id: str = "default_session",
) -> dict:
    return await asyncio.to_thread(
        _send_form_land_uses_sync,
        form_land_uses,
        lang,
        thread_id,
    )


def _get_suggestion_for_chat_sync(chat_history: list[Content], lang: str):
    """
    Provides a suggested input for the model's last chat output.
    Args:
        last_chat_output (str): Model's last chat output.
    Returns:
        suggestion (str): Suggestion for the user to input.
    """
    try:
        last_message = chat_history[-1].content if chat_history[-1] else ""
        summarised_chat = (
            "### CHAT_SUMMARY_START ###\n"
            + get_summarised_chat(chat_history)
            + "\n### CHAT_SUMMARY_END ###"
        )
        last_chat_output = (
            "### LAST_OUTPUT_START ###\n"
            + str(last_message)
            + "### LAST_OUTPUT_END ###"
        )
        # Load System Instructions
        raw_instruction = load_prompt_asset("SUGGESTION.md")
        system_instruction = raw_instruction.replace(
            "{lang}", "Spanish" if lang == "es" else "English"
        )

        msg = [
            ("system", system_instruction),
            (
                "human",
                f"Summarised chat:\n{summarised_chat}\nLast chat entry:\n{last_chat_output}",
            ),
        ]
        suggestion = client.invoke(msg)

        return suggestion.text
    except Exception as e:
        logger.error(f"Error getting suggestion:\t{e}")
        raise


async def get_suggestion_for_chat(chat_history: list[Content], lang: str):
    return await asyncio.to_thread(_get_suggestion_for_chat_sync, chat_history, lang)


def get_summarised_chat(chat_history):
    """
    Provides a summary of the chat history.
    Args:
        chat_history (list[genai.types.Content]): Chat history.
    Returns:
        summarised_chat.text (str): The summary of the history.
    """
    try:
        chat_message_history = get_role_and_content(chat_history)
        system_prompt = "You are an expert chat summarizer. Retain the most important parts and higlight all nuances needed to carry on with a conversation."
        instruction = "Summarise this chat history in 100-200 words aprox. Make emphasis on the last 5 chat entries:"
        msg = [
            ("system", system_prompt),
            ("human", "\n".join([instruction, str(chat_message_history)])),
        ]
        summarised_chat = client.invoke(msg)

        return summarised_chat.text
    except Exception as e:
        logger.error(f"Error while summarising chat:\t{e}")
        raise


def get_role_and_content(chat_history):
    """Extracts role and text content of the local chat history.

    Args:
        chat_history (list): List of LangChain Message objects (SystemMessage,
          HumanMessage, AIMessage).

    Returns:
        chat_message_history (list[dict:{role:str, content:str}]): Chat history
          formatted.
    """
    chat_message_history = []

    # Map LangChain internal types back to Google's standard roles
    role_mapping = {
        "human": "user",
        "ai": "model",
        "system": "system",  # If your frontend doesn't show system prompts, you can filter this out
    }

    for message in chat_history:
        # Determine the role string
        role = role_mapping.get(message.type, "unknown")

        # Skip system instructions if your UI code only expects 'user' and 'model'
        if role == "system":
            continue

        # Extract content
        if isinstance(message.content, str):
            # Normal text message
            if message.content.strip():
                chat_message_history.append({"role": role, "content": message.content})

        elif isinstance(message.content, list):
            # Multimodal message (contains text blocks and image base64 blocks)
            combined_text = []
            for block in message.content:
                if isinstance(block, dict) and block.get("type") == "text":
                    combined_text.append(block.get("text", ""))

            if combined_text:
                text_content = "\n".join(combined_text)
                chat_message_history.append({"role": role, "content": text_content})

    return chat_message_history
