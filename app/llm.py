"""Language model backends behind one interface: a local model in-process, or any OpenAI-compatible API."""

import json
import threading
import urllib.error
import urllib.request
from typing import Any, Protocol

from app.config import Settings


class LLMError(Exception):
    """The model was unreachable, timed out, or returned something unusable."""


class LLMBusyError(LLMError):
    """Too many questions are already waiting for the model."""


class LLM(Protocol):
    def complete(self, messages: list[dict[str, str]]) -> str: ...


class BoundedLLM:
    """Refuses new questions at once when `max_pending` are already running or waiting.

    Each waiting question holds one of the API's worker threads, so an unlimited queue for a slow model
    would leave none for product and search requests.
    """

    def __init__(self, inner: LLM, max_pending: int) -> None:
        self.inner = inner
        self._slots = threading.BoundedSemaphore(max_pending)

    def complete(self, messages: list[dict[str, str]]) -> str:
        if not self._slots.acquire(blocking=False):
            raise LLMBusyError("too many questions are waiting for the model")
        try:
            return self.inner.complete(messages)
        finally:
            self._slots.release()


class OpenAICompatibleLLM:
    """Calls POST {base_url}/chat/completions. Works with Ollama, vLLM, Hugging Face and hosted APIs."""

    def __init__(self, base_url: str, model: str, timeout: float, api_key: str | None = None) -> None:
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self.timeout = timeout
        self.api_key = api_key

    def complete(self, messages: list[dict[str, str]]) -> str:
        body = {
            "model": self.model,
            "messages": messages,
            # Deterministic output: the same question and products give the same answer.
            "temperature": 0,
            "response_format": {"type": "json_object"},
        }
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(self.url, data=json.dumps(body).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload: dict[str, Any] = json.loads(response.read())
            return str(payload["choices"][0]["message"]["content"])
        except urllib.error.HTTPError as e:
            # The provider's message says why (no credits, missing permission, unknown model).
            detail = e.read()[:300].decode(errors="replace")
            raise LLMError(f"model call failed: HTTP {e.code}: {detail}") from e
        except (urllib.error.URLError, TimeoutError, KeyError, IndexError, ValueError) as e:
            raise LLMError(f"model call failed: {e}") from e


class LocalLLM:
    """A small chat model run in this process with transformers. Loaded on first use, then kept in memory."""

    def __init__(self, model_name: str, device: str, max_new_tokens: int) -> None:
        self.model_name = model_name
        self.device = device
        self.max_new_tokens = max_new_tokens
        # Any: transformers' return types are unions the type checker can't narrow.
        self._model: Any = None
        self._tokenizer: Any = None
        # One generation at a time: parallel runs would only fight over the same CPU or GPU.
        self._lock = threading.Lock()

    def _load(self) -> tuple[Any, Any]:
        if self._model is None or self._tokenizer is None:
            # Imported here: loading transformers and the weights takes seconds and most requests never need it.
            from transformers import AutoModelForCausalLM, AutoTokenizer

            self._tokenizer = AutoTokenizer.from_pretrained(self.model_name)
            model: Any = AutoModelForCausalLM.from_pretrained(self.model_name)
            self._model = model.to(self.device).eval()
        return self._model, self._tokenizer

    def complete(self, messages: list[dict[str, str]]) -> str:
        import torch

        with self._lock:
            try:
                model, tokenizer = self._load()
                inputs = tokenizer.apply_chat_template(
                    messages, add_generation_prompt=True, return_tensors="pt", return_dict=True
                ).to(self.device)
                with torch.inference_mode():
                    # Greedy decoding: the same question and products give the same answer.
                    output = model.generate(**inputs, max_new_tokens=self.max_new_tokens, do_sample=False)
            except (OSError, RuntimeError, ValueError) as e:
                raise LLMError(f"local model failed: {e}") from e
        prompt_length = inputs["input_ids"].shape[1]
        return str(tokenizer.decode(output[0][prompt_length:], skip_special_tokens=True))


LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "host.docker.internal"}


def create_llm(settings: Settings) -> LLM | None:
    """None means "not configured": no URL, or a remote URL without an API key (every call would fail)."""
    if settings.llm_provider == "local":
        local = LocalLLM(settings.llm_local_model, settings.llm_device, settings.llm_max_new_tokens)
        return BoundedLLM(local, settings.llm_max_pending)
    url = settings.llm_base_url
    if url is None:
        return None
    key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else ""
    if not key and url.host not in LOCAL_HOSTS:
        return None
    remote = OpenAICompatibleLLM(str(url), settings.llm_model, settings.llm_timeout_seconds, key or None)
    return BoundedLLM(remote, settings.llm_max_pending)
