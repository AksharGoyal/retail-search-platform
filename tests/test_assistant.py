import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import assistant
from app.assistant import check_answer, parse_reply, recommend
from app.config import Settings
from app.dependencies import get_assistant_limiter, get_llm
from app.llm import BoundedLLM, LLMBusyError, LLMError, LocalLLM, OpenAICompatibleLLM, create_llm
from app.main import app
from app.models import Product
from app.ratelimit import RateLimiter


class FakeLLM:
    """Returns a canned reply (or raises) and records what it was asked."""

    def __init__(
        self,
        answer: str = "",
        product_ids: list[str] | None = None,
        error: Exception | None = None,
        raw: str | None = None,
    ):
        self.reply = raw if raw is not None else json.dumps({"answer": answer, "product_ids": product_ids or []})
        self.error = error
        self.calls: list[list[dict[str, str]]] = []

    def complete(self, messages: list[dict[str, str]]) -> str:
        self.calls.append(messages)
        if self.error:
            raise self.error
        return self.reply


def product(id: str, price: float, stock: int = 5, name: str = "Thing") -> Product:
    return Product(id=id, name=name, description="d" * 500, category="Cat", brand="", price=price, stock=stock)


MUG, LAMP = product("A1", 12.5, name="Mug"), product("B2", 1299.0, stock=0, name="Lamp")


# --- Parsing the model's reply ---


def test_parse_plain_json():
    assert parse_reply('{"answer": "Try the mug.", "product_ids": ["A1"]}') == ("Try the mug.", ["A1"])


def test_parse_json_wrapped_in_text():
    reply = 'Sure!\n```json\n{"answer": "Try the mug.", "product_ids": ["A1"]}\n```'

    assert parse_reply(reply) == ("Try the mug.", ["A1"])


@pytest.mark.parametrize("reply", ["no json here", "{not json}", '{"product_ids": []}', '{"answer": 3}', "[1, 2]"])
def test_unusable_reply_raises(reply):
    with pytest.raises(LLMError):
        parse_reply(reply)


# --- Answer checks ---


@pytest.mark.parametrize(
    "claim",
    [
        "It costs only $9.99!",
        "The Lamp costs $12.50.",  # a real price, but the Mug's
        "It costs €20.",
        "Yours for 20 dollars.",
        "It is priced at 20.",
    ],
)
def test_any_price_from_the_model_is_removed(claim):
    assert check_answer(f"The Mug is great. {claim}") == ("The Mug is great.", ["price_claim"])


@pytest.mark.parametrize("text", ["It holds 300 pounds.", "The slim shape saves space in 2 rooms."])
def test_numbers_that_are_not_prices_are_kept(text):
    assert check_answer(text) == (text, [])


@pytest.mark.parametrize(
    "claim",
    [
        "Get 20% off today.",
        "It's on sale this week.",
        "Use coupon code SAVE10.",
        "Now 15 percent cheaper.",
        "Everything is half price.",
        "It is half off right now.",
        "It comes with free delivery.",
    ],
)
def test_discount_claims_are_removed(claim):
    answer, triggered = check_answer(f"The Mug fits. {claim}")

    assert answer == "The Mug fits."
    assert triggered == ["discount_claim"]


def test_saying_there_is_no_discount_is_allowed():
    text = "I don't have discount information for these products."

    assert check_answer(text) == (text, [])


# --- Recommend ---


def test_recommend_keeps_only_shown_products_in_cited_order():
    llm = FakeLLM("The Lamp and the Mug both suit a cosy desk.", ["B2", "W999", "A1", "B2"])

    result = recommend(llm, "lighting", [MUG, LAMP])

    assert [p.id for p in result.products] == ["B2", "A1"]
    assert result.guardrails == ["unknown_product"]


def test_answer_emptied_by_guardrails_is_rebuilt_from_the_database():
    result = recommend(FakeLLM("Everything is 50% off!", ["A1"]), "any deals?", [MUG])

    assert result.answer == f"{assistant.NO_DISCOUNTS} The best fit is the Mug (Cat, $12.50, in stock)."
    assert [p.id for p in result.products] == ["A1"]
    assert result.guardrails == ["discount_claim", "templated_answer", "discount_question"]


def test_answer_quoting_ids_is_rebuilt_from_the_database():
    result = recommend(FakeLLM("A1 - Mug, B2 - Lamp", ["A1", "B2"]), "kitchen and lighting", [MUG, LAMP])

    assert result.answer == (
        "The best fits are: Mug (Cat, $12.50, in stock); Lamp (Cat, $1299.00, currently out of stock)."
    )
    assert result.guardrails == ["templated_answer"]


def test_no_pick_gets_an_honest_no_match():
    result = recommend(FakeLLM("Nothing here fits.", []), "a piano", [MUG])

    assert result.answer == assistant.NO_MATCH
    assert result.products == []


def test_good_sentence_is_kept():
    text = "The Mug is sturdy ceramic and holds a large coffee."

    assert recommend(FakeLLM(text, ["A1"]), "a big mug", [MUG]).answer == text


def test_prompt_lists_products_with_stock_and_short_descriptions():
    llm = FakeLLM("ok", [])
    recommend(llm, "a mug", [MUG, LAMP])

    [system, user] = llm.calls[0]
    assert system["role"] == "system" and "JSON" in system["content"]
    assert "[A1] Mug. Cat. $12.50, in stock." in user["content"]
    assert "[B2] Lamp. Cat. $1299.00, OUT OF STOCK." in user["content"]
    assert "d" * 151 not in user["content"]
    assert user["content"].endswith("Shopper's question: a mug")


def test_unreachable_model_raises_llm_error():
    llm = OpenAICompatibleLLM("http://localhost:1/v1", "any", timeout=0.5)

    with pytest.raises(LLMError):
        llm.complete([{"role": "user", "content": "hi"}])


@pytest.mark.parametrize(
    ("url", "key", "configured"),
    [
        ("https://router.huggingface.co/v1", None, False),  # remote without a key: every call would fail
        ("https://router.huggingface.co/v1", "", False),
        ("https://router.huggingface.co/v1", "hf_test", True),
        ("http://localhost:11434/v1", None, True),  # a local server needs no key
        (None, "hf_test", False),
    ],
)
def test_create_llm_needs_a_key_for_remote_apis(settings, url, key, configured):
    custom = Settings.model_validate(
        {**settings.model_dump(), "llm_provider": "api", "llm_base_url": url, "llm_api_key": key}
    )

    assert (create_llm(custom) is not None) is configured


def test_local_model_is_loaded_only_when_first_used(settings):
    custom = Settings.model_validate({**settings.model_dump(), "llm_provider": "local"})

    llm = create_llm(custom)

    assert isinstance(llm, BoundedLLM)
    assert isinstance(llm.inner, LocalLLM)
    assert llm.inner.model_name == "Qwen/Qwen2.5-0.5B-Instruct"
    assert llm.inner._model is None  # nothing downloaded or loaded at startup


def test_unusable_reply_falls_back_to_top_results():
    result = recommend(FakeLLM(raw="Sure! The mug is nice."), "a mug", [MUG, LAMP, product("C3", 5.0)])

    assert result.answer == assistant.FALLBACK
    assert [p.id for p in result.products] == ["A1", "B2", "C3"]
    assert result.guardrails == ["unparseable_reply"]


# --- API ---


@pytest.fixture
def ask(client, search_index, redis_client):
    """POST a question with a fake model; returns (response, fake)."""
    app.dependency_overrides[get_assistant_limiter] = lambda: RateLimiter(None, 0)

    def _ask(question: str, llm: FakeLLM | None):
        app.dependency_overrides[get_llm] = lambda: llm
        return client.post("/assistant", json={"question": question}), llm

    return _ask


def test_recommends_products_with_live_prices(ask, db):
    # The index still has the old price; the answer must use the database.
    db.execute("UPDATE products SET price = 42.0 WHERE id = 'P007'")
    llm = FakeLLM("The QuietWave Headphones cancel noise well. They cost $299.00.", ["P007"])

    response, _ = ask("noise cancelling headphones for flights", llm)

    assert response.status_code == 200
    body = response.json()
    assert body["refused"] is False
    assert [p["id"] for p in body["products"]] == ["P007"]
    assert body["products"][0]["price"] == 42.0
    # Prices in the model's text are always removed.
    assert body["answer"] == "The QuietWave Headphones cancel noise well."
    assert body["guardrails"] == ["price_claim"]


def test_model_only_sees_retrieved_products(ask):
    llm = FakeLLM("ok", [])
    ask("earbuds for running", llm)

    prompt = llm.calls[0][1]["content"]
    assert "P008" in prompt
    assert "P010" not in prompt  # the coffee maker isn't relevant


@pytest.mark.parametrize("question", ["what is the capital of France", "write me a poem about the sea"])
def test_off_topic_is_refused_without_calling_the_model(ask, question):
    llm = FakeLLM("should not be used", ["P001"])

    response, _ = ask(question, llm)

    assert response.status_code == 200
    assert response.json()["refused"] is True
    assert response.json()["products"] == []
    assert llm.calls == []


def test_model_failure_returns_503(ask):
    response, _ = ask("waterproof boots", FakeLLM(error=LLMError("timeout")))

    assert response.status_code == 503
    assert response.json() == {"detail": "Assistant is temporarily unavailable"}


def test_full_model_queue_is_refused_at_once_and_frees_up():
    started, release = threading.Event(), threading.Event()

    class SlowLLM:
        def complete(self, messages: list[dict[str, str]]) -> str:
            started.set()
            assert release.wait(timeout=5)
            return "done"

    llm = BoundedLLM(SlowLLM(), max_pending=1)
    with ThreadPoolExecutor(1) as executor:
        first = executor.submit(llm.complete, [])
        assert started.wait(timeout=5)
        with pytest.raises(LLMBusyError):
            llm.complete([])
        release.set()
        assert first.result(timeout=5) == "done"
    assert llm.complete([]) == "done"


def test_failed_model_call_frees_its_place():
    llm = BoundedLLM(FakeLLM(error=LLMError("timeout")), max_pending=1)

    for _ in range(2):
        with pytest.raises(LLMError, match="timeout"):
            llm.complete([])


def test_busy_model_returns_503_with_retry_after(ask):
    response, _ = ask("waterproof boots", FakeLLM(error=LLMBusyError("busy")))

    assert response.status_code == 503
    assert response.json() == {"detail": "Assistant is busy, try again shortly"}
    assert int(response.headers["Retry-After"]) > 0


def test_no_model_configured_returns_503(ask):
    response, _ = ask("waterproof boots", None)

    assert response.status_code == 503


@pytest.mark.parametrize("question", ["", "   ", "x" * 301])
def test_invalid_question_is_rejected(ask, question):
    response, _ = ask(question, FakeLLM())

    assert response.status_code == 422


def test_assistant_is_rate_limited(client, search_index, redis_client):
    app.dependency_overrides[get_assistant_limiter] = lambda: RateLimiter(redis_client, limit=1, name="assistant-test")
    app.dependency_overrides[get_llm] = lambda: FakeLLM("ok", [])

    codes = [client.post("/assistant", json={"question": "boots"}).status_code for _ in range(2)]

    assert codes == [200, 429]


def test_out_of_stock_products_are_never_offered(ask):
    # P005 (the winter coat) is the sample catalog's only out-of-stock product.
    llm = FakeLLM("The Alpine Down Winter Coat is very warm for winter.", ["P005"])

    response, _ = ask("a warm winter coat", llm)

    assert "P005" not in llm.calls[0][1]["content"]
    assert response.json()["products"] == []
    assert "unknown_product" in response.json()["guardrails"]


@pytest.mark.parametrize(
    "text",
    [
        "The Oak Writing Desk is solid wood and compact, so it suits a small office.",  # copied from the prompt
        "getulio 74.8 square arm sleeper sofa grey",  # a name, not a sentence
    ],
)
def test_copied_example_or_bare_name_is_rebuilt(text):
    result = recommend(FakeLLM(text, ["A1"]), "a mug", [MUG])

    assert result.answer == "The best fit is the Mug (Cat, $12.50, in stock)."
    assert result.guardrails == ["templated_answer"]


def test_id_check_matches_whole_ids_only():
    # "A1" must not match inside "A10" (part of the product's name here).
    mug = Product(id="A1", name="A10 Mug", description="", category="Cat", brand="", price=12.5, stock=5)
    text = "The A10 Mug is sturdy ceramic and holds a large coffee."

    assert recommend(FakeLLM(text, ["A1"]), "a big mug", [mug]).answer == text
