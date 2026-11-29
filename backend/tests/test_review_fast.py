"""The fast path: one streamed AI call per round, only checked text sent to the page, switched on per business. The AI is a labelled test double; routes, guardrails and the database are real."""
import json

import httpx
import pytest

from app.core.config import settings
from app.services.ai.base import AIUnavailable
from app.services.ai.openrouter import OpenRouterProvider
from tests.test_review_growth import campaign, pub  # noqa: F401

A = "The staff were friendly and polite."
B = "I found the staff professional and attentive."


class Streaming:
    name, model, usage = "scripted", "m", None

    def __init__(self, texts, break_after=None):
        self.texts, self.break_after, self.streams, self.calls = texts, break_after, 0, 0

    def stream(self, system, user, **kw):
        self.streams += 1
        whole = "\n###\n".join(self.texts)
        for i in range(0, len(whole), 7):
            if self.break_after is not None and i >= self.break_after:
                raise AIUnavailable("dropped", code="provider_error")
            yield whole[i:i + 7]

    def generate(self, system, user, **kw):
        self.calls += 1
        return "OK" if system.startswith("You are a strict fact-checker") else A


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(settings, "review_suggestions_per_round", 2)
    monkeypatch.setattr(settings, "review_hinglish_chance", 0.0)
    monkeypatch.setattr(settings, "review_verify_with_ai", True)
    monkeypatch.setattr(settings, "review_fast_tenants", "all")
    monkeypatch.setattr(settings, "gemini_api_key", "test-key")
    monkeypatch.setattr(settings, "gemini_data_terms_verified", True)


def use(monkeypatch, provider):
    monkeypatch.setattr("app.api.v1.review_public.get_provider", lambda: provider)
    return provider


def ask(client, c, text="", stream=True):
    topic = pub(client, "GET", c["public_id"]).json()["suggestions"][0]["id"]
    headers = {"User-Agent": "Mozilla/5.0 (Linux; Android 14) Mobile Safari/537.36", **({"Accept": "text/event-stream"} if stream else {})}
    return client.post(f"/api/v1/public/reviews/{c['public_id']}/generate", json={"mode": "ai", "rating": 5, "suggestions": [topic], "text": text, "language": "en"}, headers=headers)


def events(response):
    return [(b.split("\n")[0][7:], json.loads(b.split("\n")[1][6:])) for b in response.text.strip().split("\n\n")]


def test_one_streamed_call_sends_each_suggestion_then_the_usual_body(biz_a, client, monkeypatch):
    p = use(monkeypatch, Streaming([A, B]))
    r = ask(client, campaign(biz_a))
    assert r.headers["content-type"].startswith("text/event-stream")
    got = events(r)
    assert [n for n, _ in got] == ["suggestion", "suggestion", "done"] and got[0][1]["text"] == A
    assert got[2][1]["suggestions"] == [A, B] and got[2][1]["ai_status"] == "ok" and got[2][1]["session_id"] == got[0][1]["session_id"]
    assert p.streams == 1 and p.calls == 0  # tapped topics in English: no second model checks the first


def test_a_page_that_does_not_ask_for_a_stream_gets_the_same_answer_as_json(biz_a, client, monkeypatch):
    p = use(monkeypatch, Streaming([A, B]))
    assert ask(client, campaign(biz_a), stream=False).json()["suggestions"] == [A, B] and p.streams == 1


def test_a_business_not_switched_on_keeps_the_old_path(biz_a, client, monkeypatch):
    monkeypatch.setattr(settings, "review_fast_tenants", "00000000-0000-0000-0000-000000000000")
    p = use(monkeypatch, Streaming([A, B]))
    r = ask(client, campaign(biz_a))
    assert r.json()["ai_status"] == "ok" and p.streams == 0 and p.calls > 0


def test_an_invented_claim_is_never_sent(biz_a, client, monkeypatch):
    use(monkeypatch, Streaming(["I waited 20 minutes and the staff were friendly.", B]))
    got = events(ask(client, campaign(biz_a)))
    assert [d["text"] for n, d in got if n == "suggestion"] == [B] and "20" not in json.dumps(got)


def test_typed_words_are_still_fact_checked(biz_a, client, monkeypatch):
    p = use(monkeypatch, Streaming(["The staff were friendly and showed me the models.", "I was shown the models by friendly staff."]))
    ask(client, campaign(biz_a), text="staff were friendly and showed me the models")
    assert p.calls >= 1


def test_a_stream_that_drops_keeps_what_was_finished_and_never_a_half_sentence(biz_a, client, monkeypatch):
    use(monkeypatch, Streaming([A, B], break_after=len(A) + 14))
    got = events(ask(client, campaign(biz_a)))
    assert got[-1][0] == "done" and got[-1][1]["suggestions"] == [A]


def test_a_stream_that_fails_before_anything_gives_the_usual_unavailable_answer(biz_a, client, monkeypatch):
    use(monkeypatch, Streaming([A, B], break_after=0))
    got = events(ask(client, campaign(biz_a)))
    assert [n for n, _ in got] == ["done"] and got[0][1]["ai_status"] == "unavailable"


def provider(lines, status=200):
    transport = httpx.MockTransport(lambda request: httpx.Response(status, text="".join(f"data: {line}\n\n" for line in lines)))
    return OpenRouterProvider("k", "m", http=httpx.Client(transport=transport))


def test_the_provider_reads_a_stream_and_its_token_counts():
    used = {}
    lines = [json.dumps({"choices": [{"delta": {"content": "Hel"}}]}), json.dumps({"choices": [{"delta": {"content": "lo"}}]}),
             json.dumps({"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 2}}), "[DONE]"]
    assert "".join(provider(lines).stream("s", "u", usage_out=used)) == "Hello" and used == {"prompt_tokens": 9, "completion_tokens": 2}


@pytest.mark.parametrize("lines", [[json.dumps({"choices": [{"delta": {"content": "Hel"}}]})], ["not json"]])
def test_a_cut_or_garbled_stream_is_an_error(lines):
    with pytest.raises(AIUnavailable):
        list(provider(lines).stream("s", "u"))
