"""AI/ML API: one key (AIMLAPI_API_KEY), models from many labs.

Spec `aimlapi:<provider/model>`, e.g. `aimlapi:google/gemini-3.1-flash-lite`.
The service speaks OpenAI Chat Completions at https://api.aimlapi.com/v1, so
this is the shared OpenAI-compatible adapter with a pinned key host.
`stardive models --provider aimlapi --vision --tools` lists the chat models
that take images and call tools.

The key goes only to https://api.aimlapi.com. A base URL override that points
anywhere else (FREEFALL_AIMLAPI_BASE_URL, [base_urls] aimlapi) is refused
before any request, so an AI/ML API key never reaches another host. Redirects
are not followed by the provider HTTP client.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from .base import ProviderError
from .openai_compatible import OpenAICompatibleProvider

BASE_URL = "https://api.aimlapi.com/v1"
KEY_ENV = "AIMLAPI_API_KEY"
# Exact hosts that may receive the key: no subdomains, no lookalikes.
KEY_HOSTS = frozenset({"api.aimlapi.com"})


def key_host_ok(base_url: str) -> bool:
    """True when `base_url` is https to one of KEY_HOSTS (default port)."""
    try:
        parts = urlsplit(base_url)
        port = parts.port
    except ValueError:
        return False
    return parts.scheme == "https" and (parts.hostname or "") in KEY_HOSTS and port in (None, 443)


class AimlapiProvider(OpenAICompatibleProvider):
    vendor = "aimlapi"

    def headers(self) -> dict[str, str]:
        if not self._key:
            raise ProviderError(f"no AI/ML API key (set {KEY_ENV})")
        if not key_host_ok(self.base_url):
            # Never echo the URL: it may hold a credential.
            raise ProviderError("the AI/ML API key is sent only to https://api.aimlapi.com; check the aimlapi base URL")
        return super().headers()


def create(model: str, config) -> AimlapiProvider:
    return AimlapiProvider(model, config.api_key("aimlapi"), config.base_url("aimlapi") or BASE_URL)
