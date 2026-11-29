"""The review knowledge base: 50 records, retrieval that respects what the customer gave, feedback events, and administrator changes. No model is called."""
import pytest

from app.core.config import settings
from app.services.ai import review_knowledge as kb
from app.services.ai import review_style as st
from app.services.ai.review_generate import ReviewInput
from tests.conftest import owner_exec, owner_query
from tests.test_review_fast import A, B, Streaming, ask, events, use
from tests.test_review_growth import campaign, pub  # noqa: F401

TAPPED = ReviewInput(rating=5, sentiment="good", topics=("Product range",))
ADMIN = "/admin/review-intelligence"


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(settings, "review_variety", True)
    yield
    owner_exec("DELETE FROM platform_controls WHERE key IN ('review_dictionary', 'review_patterns')")
    kb.refresh(force=True)
    kb._RECENT.clear()
    st.set_active(None)


def test_fifty_synthetic_records_with_every_field():
    rows = kb.seed()
    assert len(rows) == 50 and len({r["id"] for r in rows}) == 50
    for r in rows:
        assert r["source"] == "synthetic" and r["approval"] == "approved" and r["style"] in kb.STYLES and r["shape"] in kb.SHAPES
        assert all(r[k] for k in ("category", "sentence_structure", "opening_pattern", "length", "language", "tone", "keyword_position", "training_text", "created", "version"))


def test_tapped_topics_only_never_get_a_pattern_that_needs_an_account_of_the_visit():
    for i in range(20):
        found = kb.retrieve(TAPPED, key="k", seed_text=str(i))
        assert 3 <= len(found) <= 5 and all(not {"words", "first_time", "returning", "compare", "concern", "recommend", "neutral"} & set(r["requires"]) for r in found)
        assert len({r["shape"] for r in found}) == len(found)


def test_what_the_customer_typed_unlocks_matching_patterns_and_the_same_input_gives_the_same_answer():
    typed = ReviewInput(rating=5, sentiment="good", topics=("Staff",), note="first time here, went to buy a watch and compared two other options")
    assert {"first_time", "compare", "reason", "words", "people"} <= kb.given_flags(typed)
    found = kb.retrieve(typed, key="k2", seed_text="s")
    assert any(r["requires"] for r in found) and found == kb.retrieve(typed, key="k2", seed_text="s")


def test_category_patterns_come_first_and_recent_shapes_come_last():
    own = [{**kb.seed()[2], "id": "HR-001", "category": "retail", "shape": "measured"}, *kb.seed()]
    assert kb.retrieve(TAPPED, key="k3", category="retail", pool=own)[0]["id"] == "HR-001"
    first = [r["shape"] for r in kb.pick("k4", kb.retrieve(TAPPED, key="k4"), 2)]
    assert not set(first) & {r["shape"] for r in kb.pick("k4", kb.retrieve(TAPPED, key="k4"), 2)}


def test_feedback_is_classified_without_keeping_text():
    offered = [{"text": "The product range is good.", "pattern": "UKB-05"}]
    assert kb.classify_feedback("The product range is good!", offered) == ("suggestion_accepted", "UKB-05")
    assert kb.classify_feedback("The product range is really good.", offered) == ("suggestion_edited", "UKB-05")
    assert kb.classify_feedback("My watch strap was replaced in five minutes.", offered) == ("suggestion_replaced", None)
    assert kb.classify_feedback("anything", []) is None


def test_a_confirmed_suggestion_records_its_pattern_and_the_page_never_sees_it(biz_a, client, monkeypatch):
    monkeypatch.setattr(settings, "review_fast_tenants", "all")
    monkeypatch.setattr(settings, "gemini_api_key", "test-key")
    monkeypatch.setattr(settings, "gemini_data_terms_verified", True)
    use(monkeypatch, Streaming([A, B]))
    c = campaign(biz_a)
    got = events(ask(client, c))
    assert "UKB-" not in str(got)
    done = got[-1][1]
    r = pub(client, "POST", f"{c['public_id']}/approve", json={"session_id": done["session_id"], "final_text": done["suggestions"][0]})
    assert r.status_code == 200, r.text
    rows = owner_query("SELECT event_type, suggestion_id FROM review_events WHERE event_type LIKE 'suggestion\\_%' AND event_type <> 'suggestion_selected'")
    assert len(rows) == 1 and rows[0][0] == "suggestion_accepted" and rows[0][1].startswith("UKB-")


def test_only_platform_administrators_reach_the_knowledge_base(biz_a):
    assert biz_a.get(f"{ADMIN}/dictionary").status_code == 403 and biz_a.get(f"{ADMIN}/patterns").status_code == 403


def test_dictionary_changes_are_versioned_and_can_be_rolled_back(admin):
    start = admin.get(f"{ADMIN}/dictionary").json()["active_version"]
    added = admin.post(f"{ADMIN}/dictionary", json={"action": "add", "phrase": "second to none", "category": "generic_praise", "severity": "high", "reason": "test"})
    assert added.status_code == 200, added.text
    assert added.json()["active_version"] == start + 1 and st.find("It was second to none", "en")
    assert admin.post(f"{ADMIN}/dictionary", json={"action": "add", "phrase": "second to none", "category": "closing", "reason": "again"}).status_code == 422
    assert admin.post(f"{ADMIN}/dictionary/rollback", json={"version": start}).status_code == 200 and not st.find("It was second to none", "en")
    body = admin.get(f"{ADMIN}/dictionary").json()
    assert body["active_version"] == start and len(body["versions"]) == 2 and "seen_in_recent_visits" in body["entries"][0]


def test_a_retired_pattern_is_not_used_and_an_added_one_waits_for_approval(admin):
    assert admin.post(f"{ADMIN}/patterns/UKB-05/approval", json={"approval": "retired"}).status_code == 200
    assert all(r["id"] != "UKB-05" for i in range(20) for r in kb.retrieve(TAPPED, key="k5", seed_text=str(i)))
    new = admin.post(f"{ADMIN}/patterns", json={"category": "retail", "style": "product_focused", "shape": "thing_first", "note": "reviewed shape"}).json()
    assert new["approval"] == "pending" and new["id"] not in [r["id"] for r in kb.retrieve(TAPPED, key="k6", category="retail")]
    admin.post(f"{ADMIN}/patterns/{new['id']}/approval", json={"approval": "approved"})
    assert kb.retrieve(TAPPED, key="k7", category="retail")[0]["id"] == new["id"]


MIXED = ReviewInput(rating=4, sentiment="good", topics=("Product range",), note="product range was good but billing was slow")


def check(text, inp):
    from app.services.ai.review_generate import validate_draft

    validate_draft(text, inp, language="en", style="natural", business_name="Shop")


def test_a_complaint_the_customer_typed_cannot_disappear():
    from app.services.ai.review_generate import ReviewDraftRejected

    with pytest.raises(ReviewDraftRejected, match="complaint"):
        check("I liked the product range, it was good.", MIXED)
    check("The product range was good but billing was slow.", MIXED)


def test_quality_nobody_mentioned_is_a_claim():
    from app.services.ai.review_generate import ReviewDraftRejected

    with pytest.raises(ReviewDraftRejected, match="quality"):
        check("I liked the product range. The items were of good quality.", TAPPED)


def test_a_trailing_claim_about_what_was_available_is_cut_and_the_view_is_kept():
    from app.services.ai.review_generate import _cut_wrapups

    inp = ReviewInput(rating=5, sentiment="good", topics=("Product range",), topic_alts=("the range", "the selection"))
    assert _cut_wrapups("I think the selection is really good, with a variety of items available.", inp) == "I think the selection is really good."
    assert _cut_wrapups("I liked the shop, with its helpful range of products.", inp) == "I liked the shop, with its helpful range of products."

