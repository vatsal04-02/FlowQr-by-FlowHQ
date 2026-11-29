"""The optional "one thing you noticed" field: one model call, nothing added to the customer's account, their own sentence as the safe option, and counts only in the analytics. No model is called."""
import pytest

from app.core.config import settings
from app.services.ai.review_generate import ReviewInput, detail_language, only_their_words, own_sentence
from tests.conftest import owner_query
from tests.test_review_fast import Streaming, events, use
from tests.test_review_growth import campaign, pub  # noqa: F401

DETAIL = "the staff explained the billing slowly"
FAITHFUL = "The staff explained the billing slowly."


@pytest.fixture(autouse=True)
def on(monkeypatch):
    for key, value in (("review_fast_tenants", "all"), ("review_variety", True), ("review_verify_with_ai", True), ("review_detail_ai_check", False), ("review_suggestions_per_round", 2),
                       ("review_hinglish_chance", 0.0), ("gemini_api_key", "test-key"), ("gemini_data_terms_verified", True)):
        monkeypatch.setattr(settings, key, value)


def ask(client, c, detail=None, language="en"):
    topic = pub(client, "GET", c["public_id"]).json()["suggestions"][0]["id"]
    body = {"mode": "ai", "rating": 4, "suggestions": [topic], "text": "", "language": language, **({"detail": detail} if detail else {})}
    headers = {"User-Agent": "Mozilla/5.0 (Linux; Android 14) Mobile Safari/537.36", "Accept": "text/event-stream"}
    return client.post(f"/api/v1/public/reviews/{c['public_id']}/generate", json=body, headers=headers)


def test_a_suggestion_may_only_use_their_words_and_small_joining_words():
    inp = ReviewInput(note=DETAIL, topics=("Staff",))
    assert only_their_words("The staff explained the billing slowly, which I noticed.", inp, "Shop") is None
    assert only_their_words("The friendly staff explained the billing slowly.", inp, "Shop") == "friendly"
    assert only_their_words("The staff explained the billing and gave me a discount.", inp, "Shop") == "gave"


def test_their_own_sentence_and_language():
    assert own_sentence("  range was good   but billing slow ") == "Range was good but billing slow." and own_sentence("nice") is None
    assert detail_language("स्टाफ़ अच्छा था", "en") == "hi" and detail_language("staff bahut accha tha", "en") == "hinglish" and detail_language(DETAIL, "hi") == "en"


def test_one_model_call_and_an_added_claim_is_replaced_by_their_own_words(biz_a, client, monkeypatch):
    p = use(monkeypatch, Streaming([FAITHFUL.replace("explained", "kindly explained"), "The staff explained the billing slowly, I noticed."]))
    got = events(ask(client, campaign(biz_a), DETAIL))
    done = got[-1][1]
    assert p.streams == 1 and p.calls == 0, "no fact-check call for an English detail"
    assert done["suggestions"] == ["The staff explained the billing slowly, I noticed.", FAITHFUL] and "kindly" not in str(got)


def test_when_nothing_the_model_wrote_is_faithful_they_still_get_their_sentence(biz_a, client, monkeypatch):
    p = use(monkeypatch, Streaming(["The staff were wonderful and gave a discount.", "Great prices here."]))
    done = events(ask(client, campaign(biz_a), DETAIL))[-1][1]
    assert done["ai_status"] == "ok" and done["suggestions"] == [FAITHFUL] and p.streams == 1 and p.calls == 0, "no fallback to the older, multi-call writer"


def test_without_the_field_nothing_changes(biz_a, client, monkeypatch):
    p = use(monkeypatch, Streaming(["The staff were friendly and polite.", "I found the staff professional and attentive."]))
    done = events(ask(client, campaign(biz_a)))[-1][1]
    assert len(done["suggestions"]) == 2 and p.streams == 1 and p.calls == 0
    assert not owner_query("SELECT 1 FROM review_events WHERE event_type IN ('detail_used', 'draft_with_detail') AND campaign_id IN (SELECT id FROM review_campaigns WHERE public_id = :p)", p=campaign_id_of(done))


def campaign_id_of(done):
    return owner_query("SELECT c.public_id FROM review_sessions s JOIN review_campaigns c ON c.id = s.campaign_id WHERE s.session_identifier = :s", s=done["session_id"])[0][0]


def test_contact_details_are_masked_before_storing_and_analytics_hold_only_a_length(biz_a, client, monkeypatch, admin):
    use(monkeypatch, Streaming(["x"]))
    done = events(ask(client, campaign(biz_a), "staff asked me to call 9876543210 about the billing"))[-1][1]
    stored = owner_query("SELECT customer_input::text FROM review_sessions WHERE session_identifier = :s", s=done["session_id"])[0][0]
    assert "9876543210" not in stored and "9876543210" not in str(done)
    lengths = owner_query("SELECT suggestion_id FROM review_events e JOIN review_sessions s ON s.id = e.session_id WHERE s.session_identifier = :s AND event_type = 'detail_used'", s=done["session_id"])
    assert len(lengths) == 1 and lengths[0][0].isdigit()
    usage = admin.get("/admin/review-intelligence/detail-usage").json()
    assert usage["visits_using_detail"] >= 1 and usage["average_characters"] > 0 and "9876543210" not in str(usage)


def test_the_field_is_capped_at_300(biz_a, client):
    assert ask(client, campaign(biz_a), "a" * 301).status_code == 422


@pytest.mark.parametrize("size", range(1, 13))
def test_both_suggestions_survive_however_the_stream_is_cut(size):
    from app.services.ai.review_generate import _split_reviews

    for whole in ("First review here.\n###\nSecond review here.", "First review here.###Second review here.", "First review here.\n\n###\n\nSecond review here.\n"):
        assert list(_split_reviews(whole[i:i + size] for i in range(0, len(whole), size))) == ["First review here.", "Second review here."]
