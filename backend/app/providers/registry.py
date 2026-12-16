from dataclasses import dataclass
from typing import Literal

AuthKind = Literal["api_key", "env"]


@dataclass(frozen=True)
class ProviderInfo:
    key: str
    label: str
    default_model: str
    # True: a 429 proves the key authenticated (provider validates before throttling) —
    # save it with a soft warning instead of rejecting.
    accept_on_rate_limit: bool = False
    # "api_key": credential is a single key string stored encrypted (entered in the admin
    # panel). "env": credential(s) come from environment variables (e.g. a Vertex AI
    # service-account JSON) — nothing is pasted or stored in the config DB.
    auth_kind: AuthKind = "api_key"
    # Extra kwargs spread into the litellm.acompletion call for this provider (e.g. Vertex's
    # temperature/reasoning_effort). None = no extras. A dict field makes the frozen instance
    # unhashable, which is fine: ProviderInfo objects are only stored as dict VALUES.
    request_params: dict[str, object] | None = None


# "gemini" = direct API-key auth. "vertex" = Gemini via Vertex AI with env-based
# service-account auth (VERTEX_CREDENTIALS_JSON / VERTEX_PROJECT / VERTEX_LOCATION),
# injected by the litellm adapter for vertex_ai/* models — no key is pasted or stored.
# "nvidia" = NVIDIA's hosted model (LiteLLM's nvidia_nim/ prefix, default api_base
# https://integrate.api.nvidia.com/v1), api-key auth: the owner pastes an nvapi-... key in the
# admin panel. Unlike vertex, nvidia_nim rejects a TOP-LEVEL reasoning_effort kwarg
# (litellm.UnsupportedParamsError), so its effort budget rides inside extra_body, which litellm
# forwards verbatim to the provider; temperature is a supported top-level param on both.
# accept_on_rate_limit=True: NVIDIA NIM free-tier keys (nvapi-...) are valid credentials but the
# free allocation throttles quickly, so a 429 from NIM means NVIDIA recognised and accepted the
# key -- save it rather than reject a good key. AUTH failures (401/403) are always rejected
# regardless of this flag. temperature 0.3 keeps replies focused; reasoning_effort "medium"
# gives enough thinking budget.
PROVIDERS: dict[str, ProviderInfo] = {
    "gemini": ProviderInfo("gemini", "Gemini", "gemini/gemini-flash-latest"),
    "vertex": ProviderInfo(
        "vertex",
        "Gemini (Vertex AI)",
        "vertex_ai/gemini-3.5-flash",
        auth_kind="env",
        request_params={"temperature": 0.3, "reasoning_effort": "medium"},
    ),
    "nvidia": ProviderInfo(
        "nvidia",
        "NVIDIA (inkling-2-mini)",
        "nvidia_nim/thinkingmachines/inkling-2-mini",
        accept_on_rate_limit=True,
        request_params={"temperature": 0.3, "extra_body": {"reasoning_effort": "medium"}},
    ),
}


def get_provider(key: str) -> ProviderInfo | None:
    return PROVIDERS.get(key)


def list_providers() -> list[ProviderInfo]:
    return list(PROVIDERS.values())
