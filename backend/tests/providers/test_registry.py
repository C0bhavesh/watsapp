from app.providers.registry import get_provider, list_providers


def test_gemini_is_api_key_auth() -> None:
    p = get_provider("gemini")
    assert p is not None
    assert p.auth_kind == "api_key"


def test_vertex_is_env_auth_with_request_params() -> None:
    p = get_provider("vertex")
    assert p is not None
    assert p.label == "Gemini (Vertex AI)"
    assert p.default_model == "vertex_ai/gemini-3.5-flash"
    assert p.auth_kind == "env"
    assert p.request_params == {"temperature": 0.3, "reasoning_effort": "medium"}


def test_nvidia_is_api_key_auth_with_extra_body_reasoning_effort() -> None:
    p = get_provider("nvidia")
    assert p is not None
    assert p.label == "NVIDIA (inkling-2-mini)"
    assert p.default_model == "nvidia_nim/thinkingmachines/inkling-2-mini"
    assert p.auth_kind == "api_key"
    # nvidia_nim rejects a top-level reasoning_effort (UnsupportedParamsError), so the effort
    # budget must ride inside extra_body; temperature stays a supported top-level param.
    assert p.request_params == {"temperature": 0.3, "extra_body": {"reasoning_effort": "medium"}}
    # accept_on_rate_limit stays False: for OpenAI-compatible providers litellm infers
    # RATE_LIMIT from the error TEXT, so a 429-mentioning error could save+activate an
    # unverified key. The owner simply retries the save instead (security review).
    assert p.accept_on_rate_limit is False


def test_list_providers_returns_all_three() -> None:
    keys = {p.key for p in list_providers()}
    assert {"gemini", "vertex", "nvidia"} <= keys
