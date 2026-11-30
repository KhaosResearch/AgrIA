from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage

from src.endpoints import chat
from src.services import chat_service


def test_hello_world(client):
    # --- ARRANGE --- #
    # Prepare mockups
    MOCK_RESPONSE = "Hello, World!"

    # Prepare inputs
    # NONE. This is a GET method

    # --- ACT --- #
    response = client.get("/hello-world")

    # --- ASSERT --- #
    assert response.status_code == 200
    assert response.json()["response"] == MOCK_RESPONSE


def test_send_user_input_waits_for_async_service(client, monkeypatch):
    async def async_generate_user_response(*args, **kwargs):
        return "Async service reply"

    monkeypatch.setattr(chat, "generate_user_response", async_generate_user_response)

    response = client.post(
        "/send-user-input",
        data={"userMessage": "Hello", "lang": "en"},
    )

    assert response.status_code == 200
    assert response.json()["response"] == "Async service reply"


@pytest.mark.anyio
async def test_generate_user_response_uses_async_graph(monkeypatch):
    async def fake_ainvoke(inputs, config=None):
        return {"messages": [AIMessage(content="Async graph reply")]}

    monkeypatch.setattr(chat_service.agent_graph, "ainvoke", fake_ainvoke)
    monkeypatch.setattr(
        chat_service, "get_image_description", lambda *args, **kwargs: (["ok"], "ctx")
    )

    response = await chat_service.generate_user_response("Hello", "en")

    assert response == "Async graph reply"


@pytest.mark.parametrize(
    "test_name, user_message, image, lang, expected_status, expected_response",
    [
        pytest.param(
            "Successful reply all inputs (200)",
            "Normal user input",
            "image.png",  # Mock file is inside test. We only need the `is image` flag to be true
            "en",
            200,
            "Normal mock reply.",
            id="Success_AllInputs",
        ),
        pytest.param(
            "Successful reply missing image data (200)",
            "Normal user input",
            None,
            "es",
            200,
            "Normal mock reply.",
            id="Success_MissingImageData",
        ),
        pytest.param(
            "Failure: No user input (400)",
            None,
            "",
            "es",
            400,
            "No user input provided",
            id="Failure_NoInput",
        ),
    ],
)
def test_send_user_input_scenarios(
    client,
    monkeypatch,
    test_name,
    user_message,
    image,
    lang,
    expected_status,
    expected_response,
):
    # --- ARRANGE --- #
    # Prepare mockups
    monkeypatch.setattr(
        chat, "generate_user_response", lambda *args, **kwargs: expected_response
    )

    # Prepare inputs
    data = {
        "userMessage": user_message,
        "lang": lang,
    }
    files = None
    if image:
        files = {
            "image": (
                image,
                b"fake image bytes",
                "image/png",
            )
        }

    # --- ACT --- #
    response = client.post("/send-user-input", data=data, files=files)

    # --- ASSERT --- #
    assert response.status_code == expected_status
    if expected_status != 200:
        assert response.json()["error"] == expected_response
    else:
        assert response.json()["response"] == expected_response


@pytest.mark.parametrize(
    "test_name, input_data, expected_status, expected_response",
    [
        # 1. Success Case (Happy Path) - Detailed Description
        pytest.param(
            "Success: Full Detailed Description",
            {
                "imageDate": "01/01/2024",
                "landUses": '["olive", "vine"]',
                "query": '{"type": "eco_regimen"}',  # Optional field
                "imageFilename": "test_parcel_image.png",
                "lang": "en",
            },
            200,
            "This is a detailed description mock response.",  # Mock return value
            id="Success_Detailed",
        ),
        # 2. Edge Case - Minimal Input (e.g., no query, basic description)
        pytest.param(
            "Success: Minimal Input, Basic Description",
            {
                "imageDate": "01/01/2024",
                "landUses": '["olive"]',
                "query": '{"type": "eco_regimen"}',
                "imageFilename": "test_parcel_image_small.png",
                "lang": "es",
            },
            200,
            "Respuesta breve sobre la parcela.",  # Mock return value,
            id="Success_Basic",
        ),
        # 3. Failure: Missing a crucial field (Assuming 'imageDate' is required)
        pytest.param(
            "Failure: Missing Image Date (400)",
            {
                # 'imageDate' is missing
                "landUses": '["olive", "vine"]',
                "query": '{"type": "eco_regimen"}',
                "imageFilename": "test_parcel_image.png",
                "lang": "en",
            },
            400,
            "No image date provided",  # The expected 400 error message
            id="Failure_MissingDate",
        ),
        # 4. Failure: Missing all fields ('imageDate' is checked first and will jump before checking the others)
        pytest.param(
            "Failure: Missing all data (400)",
            {},
            400,
            "No image date provided",  # The expected 400 error message
            id="Failure_NoData",
        ),
    ],
)
def test_send_parcel_info_to_chat_scenarios(
    client, monkeypatch, test_name, input_data, expected_status, expected_response
):
    """Tests various scenarios for the /load-parcel-data-to-chat endpoint."""

    # --- ARRANGE --- #
    monkeypatch.setattr(
        chat, "get_parcel_description", lambda *args, **kwargs: expected_response
    )

    # --- ACT --- #
    response = client.post("/load-parcel-data-to-chat", data=input_data)

    # --- ASSERT --- #
    assert response.status_code == expected_status
    response_json = response.json()

    if expected_status == 200:
        assert response_json["response"] == expected_response
    else:
        assert response_json["error"] == expected_response


def test_load_parcel_data_to_chat_propagates_thread_id(client, monkeypatch):
    """Verify that the thread_id form field is forwarded to get_parcel_description.

    Regression test: the parcel description / report was being saved to the
    default session instead of the frontend's persistent thread, so the report
    and the (tagged) user message never appeared in the loaded chat history.
    """
    # --- ARRANGE --- #
    captured = {}

    def mock_get_parcel_description(*args, **kwargs):
        captured.update(kwargs)
        return {"text": "mock report", "imageDesc": {"es": "ctx"}}

    monkeypatch.setattr(chat, "get_parcel_description", mock_get_parcel_description)

    data = {
        "imageDate": "01/01/2024",
        "landUses": '["olive"]',
        "query": '{"type": "eco_regimen"}',
        "imageFilename": "test.png",
        "lang": "es",
        "thread_id": "session_abc123",
    }

    # --- ACT --- #
    response = client.post("/load-parcel-data-to-chat", data=data)

    # --- ASSERT --- #
    assert response.status_code == 200
    assert captured.get("thread_id") == "session_abc123"


def test_load_parcel_data_to_chat_defaults_thread_id(client, monkeypatch):
    """When no thread_id is sent, the endpoint falls back to 'default_session'."""
    captured = {}

    def mock_get_parcel_description(*args, **kwargs):
        captured.update(kwargs)
        return {"text": "mock report", "imageDesc": {"es": "ctx"}}

    monkeypatch.setattr(chat, "get_parcel_description", mock_get_parcel_description)

    data = {
        "imageDate": "01/01/2024",
        "landUses": '["olive"]',
        "query": '{"type": "eco_regimen"}',
        "imageFilename": "test.png",
        "lang": "es",
    }

    response = client.post("/load-parcel-data-to-chat", data=data)

    assert response.status_code == 200
    assert captured.get("thread_id") == "default_session"


@pytest.mark.parametrize(
    "test_name, history_data, input_data, expected_status, expected_response",
    [
        pytest.param(
            "Success: Got suggestion",
            "A list of past messages in the chat.",
            {"lang": "en", "thread_id": "test_thread_123"},
            200,
            "A mock suggestion from the LLM.",
            id="Success_GotSuggestion",
        ),
        pytest.param(
            "Failure: No valid history provided",
            None,
            {"lang": "en", "thread_id": "test_thread_123"},
            400,
            "No valid history provided.",
            id="Failure_NoHistory",
        ),
    ],
)
def test_get_input_suggestion_scenarios(
    client,
    monkeypatch,
    test_name,
    history_data,
    input_data,
    expected_status,
    expected_response,
):
    # --- ARRANGE --- #
    # Prepare the mockups

    # 1. Create a Mock Chat Object
    # We use MagicMock to simulate the 'chat' instance
    mock_chat_instance = MagicMock()

    # Configure the mock instance to return the MOCK_HISTORY when get_history() is called
    mock_chat_instance.get_history.return_value = history_data

    # 2. Patch the global 'chat' variable in the endpoint module with our mock instance
    # This prevents the AttributeError: 'NoneType' has no attribute 'get_history'
    monkeypatch.setattr(chat, "chat", mock_chat_instance)

    # 4. Prepare mock for the service function (as you did before)
    def mock_get_suggestion_for_chat(chat_history, lang):
        # We can also add an assertion here to check if the history was passed correctly
        assert chat_history == history_data
        return expected_response

    monkeypatch.setattr(chat, "get_suggestion_for_chat", mock_get_suggestion_for_chat)

    # --- ACT --- #
    response = client.post("/get-input-suggestion", data=input_data)

    # --- ASSERT --- #
    assert response.status_code == expected_status
    if expected_status != 200:
        assert response.json()["error"] == expected_response
    else:
        assert response.json()["response"] == expected_response


def test_get_input_suggestion_propagates_thread_id(client, monkeypatch):
    """Verify that thread_id from FormData is forwarded to get_state.

    Regression test: thread_id was declared as a plain str instead of Form(),
    so FastAPI ignored the FormData field and always used 'default_session'.
    This caused 'No valid history' when the frontend sent a persistent threadId.
    """
    # --- ARRANGE --- #
    captured_config = {}

    # Use a simple object that only has get_state (no get_history),
    # forcing the endpoint to use the get_state(config) branch.
    class MockGraph:
        def get_state(self, config):
            captured_config.update(config)

            class MockState:
                def __init__(self):
                    self.values = {"messages": [AIMessage(content="test")]}

            return MockState()

    mock_graph = MockGraph()
    monkeypatch.setattr(chat, "chat", mock_graph)

    def mock_get_suggestion_for_chat(chat_history, lang):
        return "mock suggestion"

    monkeypatch.setattr(chat, "get_suggestion_for_chat", mock_get_suggestion_for_chat)

    data = {"lang": "es", "thread_id": "session_abc123"}

    # --- ACT --- #
    response = client.post("/get-input-suggestion", data=data)

    # --- ASSERT --- #
    assert response.status_code == 200
    assert captured_config.get("configurable", {}).get("thread_id") == "session_abc123"


@pytest.mark.parametrize(
    "test_name, history_data, expected_status, expected_response",
    [
        pytest.param(
            "Success: History loaded",
            "A list of past messages in the chat.",
            200,
            "History loaded correctly!.",
            id="Success_HistoryLoaded",
        ),
        pytest.param(
            "Success: Auto-seeds welcome message on empty history",
            None,
            200,
            "History loaded correctly!.",
            id="Success_EmptyHistoryAutoSeeded",
        ),
    ],
)
def test_load_active_chat_history_scenarios(
    client, monkeypatch, test_name, history_data, expected_status, expected_response
):
    # --- ARRANGE --- #
    # Prepare mockups
    mock_chat_instance = MagicMock()
    mock_chat_instance.get_history.return_value = history_data
    monkeypatch.setattr(chat, "chat", mock_chat_instance)

    def mock_get_role_and_content(user_input):
        return expected_response

    monkeypatch.setattr(chat, "get_role_and_content", mock_get_role_and_content)

    # Prepare inputs
    # No need for input. This is a GET method. History is fetched directly from chat

    # --- ACT --- #
    response = client.get("/load-active-chat-history")

    # --- ASSERT --- #
    assert response.status_code == expected_status
    if expected_status != 200:
        assert response.json()["error"] == expected_response
    else:
        assert response.json()["response"] == expected_response


# ---------------------------------------------------------------------------
# _validate_form_land_uses unit tests
# ---------------------------------------------------------------------------


class TestValidateFormLandUses:
    """Unit tests for the _validate_form_land_uses sanitiser."""

    def test_drops_empty_uso_sigpac(self):
        from src.endpoints.chat import _validate_form_land_uses

        rows = [
            {
                "uso_sigpac": "",
                "superficie_admisible": 1.0,
                "coef_regadio": 50,
                "pendiente_media": 3,
            },
        ]
        result = _validate_form_land_uses(rows)
        assert result == []

    def test_drops_placeholder_uso_sigpac(self):
        from src.endpoints.chat import _validate_form_land_uses

        rows = [
            {
                "uso_sigpac": "-",
                "superficie_admisible": 1.0,
                "coef_regadio": 50,
                "pendiente_media": 3,
            },
        ]
        result = _validate_form_land_uses(rows)
        assert result == []

    def test_keeps_valid_row(self):
        from src.endpoints.chat import _validate_form_land_uses

        rows = [
            {
                "uso_sigpac": "OV",
                "superficie_admisible": 4.2,
                "coef_regadio": 30,
                "pendiente_media": 5,
            },
        ]
        result = _validate_form_land_uses(rows)
        assert len(result) == 1
        assert result[0]["uso_sigpac"] == "OV"
        assert result[0]["superficie_admisible"] == 4.2
        assert result[0]["coef_regadio"] == 30
        assert result[0]["pendiente_media"] == 5

    def test_coerces_string_numbers_to_float(self):
        from src.endpoints.chat import _validate_form_land_uses

        rows = [
            {
                "uso_sigpac": "TA",
                "superficie_admisible": "3.5",
                "coef_regadio": "20",
                "pendiente_media": None,
            },
        ]
        result = _validate_form_land_uses(rows)
        assert result[0]["superficie_admisible"] == 3.5
        assert result[0]["coef_regadio"] == 20.0
        assert result[0]["pendiente_media"] is None

    def test_clamps_negative_values_to_zero(self):
        from src.endpoints.chat import _validate_form_land_uses

        rows = [
            {
                "uso_sigpac": "VI",
                "superficie_admisible": -5.0,
                "coef_regadio": -10,
                "pendiente_media": -2,
            },
        ]
        result = _validate_form_land_uses(rows)
        assert result[0]["superficie_admisible"] == 0.0
        assert result[0]["coef_regadio"] == 0.0
        assert result[0]["pendiente_media"] == 0.0

    def test_unparseable_numbers_become_none(self):
        from src.endpoints.chat import _validate_form_land_uses

        rows = [
            {
                "uso_sigpac": "CF",
                "superficie_admisible": "abc",
                "coef_regadio": "xyz",
                "pendiente_media": "N/A",
            },
        ]
        result = _validate_form_land_uses(rows)
        assert result[0]["superficie_admisible"] is None
        assert result[0]["coef_regadio"] is None
        assert result[0]["pendiente_media"] is None

    def test_mixed_valid_and_invalid_rows(self):
        from src.endpoints.chat import _validate_form_land_uses

        rows = [
            {
                "uso_sigpac": "OV",
                "superficie_admisible": 4.2,
                "coef_regadio": 30,
                "pendiente_media": 5,
            },
            {
                "uso_sigpac": "-",
                "superficie_admisible": 1.0,
                "coef_regadio": 50,
                "pendiente_media": 3,
            },
            {
                "uso_sigpac": "",
                "superficie_admisible": 2.0,
                "coef_regadio": 40,
                "pendiente_media": 2,
            },
            {
                "uso_sigpac": "TA",
                "superficie_admisible": 3.5,
                "coef_regadio": 20,
                "pendiente_media": None,
            },
        ]
        result = _validate_form_land_uses(rows)
        assert len(result) == 2
        assert result[0]["uso_sigpac"] == "OV"
        assert result[1]["uso_sigpac"] == "TA"


# ---------------------------------------------------------------------------
# /send-form-land-uses endpoint validation tests
# ---------------------------------------------------------------------------


def test_send_form_land_uses_filters_empty_rows(client, monkeypatch):
    """Rows with empty or placeholder uso_sigpac are dropped before injection."""
    captured = {}

    async def mock_send_form_land_uses(form_land_uses, lang, thread_id):
        captured["form_land_uses"] = form_land_uses
        return {"injected": True}

    monkeypatch.setattr(chat, "send_form_land_uses", mock_send_form_land_uses)

    data = {
        "form_land_uses": (
            '[{"uso_sigpac": "OV", "superficie_admisible": 4.2, "coef_regadio": 30, "pendiente_media": 5},'
            ' {"uso_sigpac": "-", "superficie_admisible": 1.0, "coef_regadio": 50, "pendiente_media": 3},'
            ' {"uso_sigpac": "", "superficie_admisible": 2.0, "coef_regadio": 40, "pendiente_media": 2}]'
        ),
        "thread_id": "test_thread",
        "lang": "es",
    }
    response = client.post("/send-form-land-uses", data=data)

    assert response.status_code == 200
    # Only the valid "OV" row should have been passed through.
    assert len(captured["form_land_uses"]) == 1
    assert captured["form_land_uses"][0]["uso_sigpac"] == "OV"


def test_send_form_land_uses_validates_numeric_data(client, monkeypatch):
    """Malformed numeric values are coerced or set to None, preventing 500s."""
    captured = {}

    async def mock_send_form_land_uses(form_land_uses, lang, thread_id):
        captured["form_land_uses"] = form_land_uses
        return {"injected": True}

    monkeypatch.setattr(chat, "send_form_land_uses", mock_send_form_land_uses)

    data = {
        "form_land_uses": (
            '[{"uso_sigpac": "TA", "superficie_admisible": "abc", "coef_regadio": -5, "pendiente_media": "N/A"}]'
        ),
        "thread_id": "test_thread",
        "lang": "es",
    }
    response = client.post("/send-form-land-uses", data=data)

    assert response.status_code == 200
    row = captured["form_land_uses"][0]
    assert row["superficie_admisible"] is None  # "abc" is unparseable
    assert row["coef_regadio"] == 0.0  # -5 clamped to 0
    assert row["pendiente_media"] is None  # "N/A" is unparseable


def test_send_form_land_uses_rejects_non_array_json(client, monkeypatch):
    """A JSON object (not array) returns 400."""
    data = {
        "form_land_uses": '{"uso_sigpac": "OV"}',
        "thread_id": "test_thread",
        "lang": "es",
    }
    response = client.post("/send-form-land-uses", data=data)
    assert response.status_code == 400
