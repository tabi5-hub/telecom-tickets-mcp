"""Model resilience for the agent: retry with backoff, then a fallback model, then a friendly
message. The pattern from project 2 (kyc-due-diligence-agent), copied, not imported.

Order for one model call:
1. The primary model (`TT_MODEL`) is called with retries and exponential backoff on HTTP 429
   and 503 (google-genai does this inside the call, see `primary_model` and `generate_config`).
2. If it still fails with a temporary error (429, 500, 502, 503, 504), `ModelFallback` (the
   agent's `on_model_error_callback`) calls the fallback model (`TT_FALLBACK_MODEL`).
3. If that fails too, the user gets a short message, never the raw error JSON.
Any other error (bad request, bad key) is not hidden: it is raised as before.

The retry settings, the fallback default and the transient codes are the same as ask_tickets
uses, so they come from `telecom_tickets.text_to_sql`. Which model answered is written to the
call_llm span (`tt.answered_by_model`, `tt.model_fallback_used`, plus the Langfuse metadata
attributes) and to the log.
"""

import logging
import os

from google.adk.models import Gemini
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from opentelemetry import trace

from telecom_tickets.text_to_sql import fallback_name, is_transient, retry_options

logger = logging.getLogger(__name__)

FRIENDLY_MESSAGE = ("The AI model is very busy right now, so I could not finish this answer. "
                    "Nothing was changed. Please try again in a minute.")
MARK = "tt_answered_by_model"
LANGFUSE_META = "langfuse.observation.metadata."


def generate_config(**kwargs) -> types.GenerateContentConfig:
    """The agent's generate_content_config, with our retry options on every request.

    `adk eval` adds its own retry options (7 tries) to any request that has none, and
    google-genai lets request options win over client options. With ours on the request,
    `adk web` and `adk eval` retry the same way."""
    return types.GenerateContentConfig(**kwargs,
                                       http_options=types.HttpOptions(retry_options=retry_options()))


def primary_model(name: str) -> Gemini:
    return Gemini(model=name, retry_options=retry_options())


def _tag_span(model_name: str, fallback_used: bool) -> None:
    span = trace.get_current_span()
    span.set_attribute("tt.answered_by_model", model_name)
    span.set_attribute("tt.model_fallback_used", fallback_used)
    # Langfuse shows only these prefixed attributes as the observation's metadata.
    span.set_attribute(LANGFUSE_META + "answered_by_model", model_name)
    span.set_attribute(LANGFUSE_META + "model_fallback_used", fallback_used)


def _friendly() -> LlmResponse:
    return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=FRIENDLY_MESSAGE)]),
                       custom_metadata={MARK: None, "tt_model_unavailable": True})


class ModelFallback:
    """on_model_error_callback. `factory(name)` builds the fallback model (a test passes a fake)."""

    def __init__(self, factory=primary_model):
        self._factory = factory

    async def __call__(self, callback_context, llm_request, error) -> LlmResponse | None:
        if not is_transient(error):
            return None
        name = fallback_name()
        logger.warning("Primary model failed (%s %s). Trying fallback model %s.",
                       type(error).__name__, getattr(error, "code", ""), name)
        try:
            request = llm_request.model_copy(deep=True)
            request.model = name
            last = None
            async for response in self._factory(name).generate_content_async(request, stream=False):
                last = response
            if last is None or last.error_code or not (last.content and last.content.parts):
                raise RuntimeError("fallback model returned no usable answer")
        except Exception as fallback_error:  # noqa: BLE001 - any failure here ends in the friendly text
            logger.error("Fallback model %s failed too: %s", name, type(fallback_error).__name__)
            _tag_span("none", True)
            return _friendly()
        logger.warning("Fallback model %s answered.", name)
        _tag_span(name, True)
        last.custom_metadata = {**(last.custom_metadata or {}), MARK: name}
        return last


def record_primary_answer(callback_context, llm_response) -> None:
    """after_model_callback: tag the span with the primary model when it answered itself."""
    if not (llm_response.custom_metadata or {}).get(MARK) and not llm_response.partial:
        _tag_span(os.environ.get("TT_MODEL", ""), False)
    return None
