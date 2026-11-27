import json
from inspect import isawaitable

import structlog
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from langchain_core.messages import AIMessage

from src.agent.graph import AGRIA_GRAPH as agent_graph
from src.config.constants import WELCOME_MESSAGE
from src.services.chat_service import (
    generate_user_response,
    get_parcel_description,
    get_role_and_content,
    get_suggestion_for_chat,
)

logger = structlog.get_logger()
router = APIRouter()
chat = agent_graph


async def _await_if_needed(result):
    if isawaitable(result):
        return await result
    return result


@router.get("/hello-world")
async def hello_world():
    return {"response": "Hello, World!"}


@router.post("/send-user-input")
async def send_user_input(
    userMessage: str = Form(...),
    image: UploadFile | str | None = File(None),  # noqa: B008
    lang: str = Form("en"),
    thread_id: str = Form("default_session"),
):
    try:
        if image is not None and not isinstance(image, str):
            file, filename = image.file, image.filename
        else:
            file, filename = None, None
        if userMessage is not None and len(userMessage) > 0:
            response_text = await _await_if_needed(
                generate_user_response(
                    userMessage,
                    lang,
                    file,
                    filename,
                    thread_id=thread_id,
                )
            )
            return {"response": response_text}
        else:
            msg = "No user input provided"
            ve = ValueError(msg)
            logger.error(str(ve))
            raise HTTPException(status_code=400, detail=msg)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/load-parcel-data-to-chat")
async def send_parcel_info_to_chat(
    imageDate: str = Form(...),
    landUses: str = Form(...),
    query: str = Form(...),
    imageFilename: str | None = Form(None),
    capAssist: str = Form("false"),
    formLandUses: str = Form("[]"),
    lang: str = Form("es"),
    thread_id: str = Form("default_session"),
):
    try:
        image_date = imageDate.split("/")[-1]
        parsed_land_uses = json.loads(landUses)
        parsed_query = json.loads(query)
        cap_assist = "true" in capAssist.lower()
        try:
            parsed_form_land_uses = json.loads(formLandUses) if formLandUses else []
        except json.JSONDecodeError:
            parsed_form_land_uses = []

        response = await _await_if_needed(
            get_parcel_description(
                image_date,
                parsed_land_uses,
                parsed_query,
                imageFilename,
                lang,
                thread_id=thread_id,
                cap_assist=cap_assist,
                form_land_uses=parsed_form_land_uses,
            )
        )
        return {"response": response}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        import traceback

        tb = traceback.extract_tb(e.__traceback__)
        frame = tb[-1]

        logger.error(
            "Error loading parcel to chat:",
            error=str(e),
            file=frame.filename,
            line=frame.lineno,
            function=frame.name,
        )

        raise HTTPException(status_code=500, detail=str(e))


@router.post("/get-input-suggestion")
async def get_input_suggestion(
    lang: str = Form("es"),
    thread_id: str = Form("default_session"),
):
    try:
        if hasattr(chat, "get_history"):
            chat_history = chat.get_history()
        else:
            config = {"configurable": {"thread_id": thread_id}}
            current_state = chat.get_state(config)
            chat_history = current_state.values.get("messages", [])

        if not chat_history:
            raise ValueError("No valid history provided.")
        response = await _await_if_needed(get_suggestion_for_chat(chat_history, lang))
        return {"response": response}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("Error getting suggestion:\n")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/load-active-chat-history")
async def load_active_chat_history(thread_id: str = "default_session"):
    try:
        config = {"configurable": {"thread_id": thread_id}}
        if hasattr(chat, "get_history"):
            chat_history = chat.get_history()
        else:
            current_state = chat.get_state(config)
            chat_history = current_state.values.get("messages", [])

        if not chat_history:
            welcome_msg = AIMessage(content=WELCOME_MESSAGE)
            if not hasattr(chat, "get_history"):
                agent_graph.update_state(config, {"messages": [welcome_msg]})
            chat_history = [welcome_msg]
        response = get_role_and_content(chat_history)

        return {"response": response}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("Error getting history:\n")
        raise HTTPException(status_code=500, detail=str(e))
