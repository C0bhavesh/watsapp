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
    # NVIDIA NIM free-tier nvapi- keys throttle quickly; a 429 means the key authenticated, so
    # it is saved (cafe precedent). 401/403 are still rejected regardless of this flag.
    assert p.accept_on_rate_limit is True


def test_list_providers_returns_all_three() -> None:
    keys = {p.key for p in list_providers()}
    assert {"gemini", "vertex", "nvidia"} <= keys
