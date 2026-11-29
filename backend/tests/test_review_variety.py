"""Variety in the one-call round: worn-wording dictionary, writing shapes, compact prompt. No model is called."""
import json
import random
import shutil

import pytest

from app.core.config import settings
from app.services.ai import review_style as st
from app.services.ai.review_generate import ReviewInput, fast_round

INP = ReviewInput(rating=5, sentiment="good", topics=("Product range",), topic_alts=("the range",))


class Model:
    def __init__(self, text):
        self.text, self.seen = text, []

    def stream(self, system, user, **kw):
        self.seen.append((system, user, kw))
        yield self.text


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setattr(settings, "review_variety", True)
    monkeypatch.setattr("app.services.ai.review_generate.ensure_review_data_allowed", lambda p: None)
    st._RECENT.clear()


def run(model, **kw):
    stats = {}
    out = [t for t, _ in fast_round(model, INP, languages=["en", "en"], styles=["natural", "short"], business_name="Royal Watch Centre", category_label="Retail store",
                                    variety_key="t1", stats=stats, **kw)]
    return out, stats


def test_every_entry_is_complete():
    for e in st.dictionary()["entries"]:
        assert e["category"] in st.CATEGORIES and e["status"] in st.STATUSES and e["severity"] in st.SEVERITIES and e["language"] in st.LANGUAGES and e["reason"] and e["added"]


def test_the_two_shapes_open_differently_and_change_between_requests():
    rng = random.Random(1)
    rounds = [st.choose_shapes("t", 2, 1, rng) for _ in range(4)]
    assert all(a.start != b.start for a, b in rounds)
    assert len({s.id for pair in rounds[:3] for s in pair}) >= 5 and all(s.min_topics <= 1 for pair in rounds for s in pair)


def test_one_business_does_not_affect_another():
    st.choose_shapes("a", 2, 1)
    assert "b" not in st._RECENT


def test_the_prompt_is_compact_and_carries_openings_and_worn_wording_but_no_past_review():
    model = Model("The product range is good.\n###\nGood range of products here.")
    past = "I was really happy with the product range at this shop yesterday evening."
    run(model, recent=(past,))
    system, user, kw = model.seen[0]
    assert len(system) < 1800 and "begin differently: I was really" in user and past not in user and "Highly recommended" in user and kw["max_tokens"] <= 300


def test_a_sentence_with_prohibited_wording_never_reaches_the_customer():
    out, stats = run(Model("The product range is good. Good from start to finish.\n###\nGood range of products here."))
    assert out == ["The product range is good.", "Good range of products here."] and "From start to finish" in stats["worn"]


def test_a_customers_own_words_are_not_treated_as_slop():
    assert st.find("A wonderful experience", "en") and not st.find("A wonderful experience", "en", given="it was a wonderful experience")


def test_switching_it_off_restores_the_earlier_prompt(monkeypatch):
    monkeypatch.setattr(settings, "review_variety", False)
    model = Model("The product range is good.")
    run(model)
    assert "EXAMPLES" in model.seen[0][0]


def test_dictionary_edits_are_validated_and_versioned(tmp_path):
    path = tmp_path / "d.json"
    shutil.copy(st.DICTIONARY, path)
    good = dict(phrase="second to none service", category="generic_praise", status="discouraged", severity="low", reason="test", language="en")
    assert st.edit_dictionary("add", path, **good) == json.loads(path.read_text(encoding="utf-8"))["version"] == st.dictionary()["version"] + 1
    for bad in (good, {**good, "phrase": "ok"}, {**good, "phrase": "another phrase", "category": "nonsense"}):
        with pytest.raises(ValueError):
            st.edit_dictionary("add", path, **bad)
    st.edit_dictionary("retire", path, phrase=good["phrase"])


@pytest.mark.parametrize("text", ["I was pleasantly surprised by the product range.", "There are many different products there.", "I enjoyed browsing the product range."])
def test_wording_seen_to_add_something_is_refused(text):
    assert run(Model(text))[0] == []


def test_a_natural_word_for_the_topic_counts_and_the_writer_is_told_which(monkeypatch):
    inp = ReviewInput(rating=5, sentiment="good", topics=("Product range",), topic_alts=("the range", "the selection", "the collection"))
    model = Model("The selection is good.\n###\nGood collection here, I think.")
    out = [t for t, _ in fast_round(model, inp, languages=["en", "en"], styles=["natural", "short"], business_name="Shop", variety_key="t2", stats={})]
    assert len(out) == 2 and "product, range, selection, collection" in model.seen[0][1]


@pytest.mark.parametrize("draft,kept", [("The product range is modern and appealing.", "The product range is good."),
                                        ("An impressive product range here.", "A good product range here."),
                                        ("A great selection of products here.", "A good selection of products here."),
                                        ("The product range was good, offering a nice variety of options.", "The product range was good.")])
def test_an_unchosen_describing_word_is_made_plain_instead_of_losing_the_suggestion(draft, kept):
    assert run(Model(draft))[0] == [kept]


def test_a_negative_review_is_never_turned_positive():
    from app.services.ai.review_generate import _plain_words

    bad = ReviewInput(rating=2, sentiment="not_good", topics=("Product range",))
    assert _plain_words("The product range was not modern.", bad) == "The product range was not modern."


def test_the_writer_is_told_which_describing_words_are_accepted():
    model = Model("The product range is good.")
    run(model)
    assert "only describing words allowed in English: good, nice, really good" in model.seen[0][1]


@pytest.mark.parametrize("text", ["I enjoyed looking at the selection of the product range.", "The product range was nice to see."])
def test_activity_nobody_mentioned_is_refused(text):
    assert run(Model(text))[0] == []


def test_an_english_round_is_shown_no_hindi_and_the_short_reviews_already_written():
    inp = ReviewInput(rating=5, sentiment="good", topics=("Product range",), topic_hi=("प्रोडक्ट की रेंज",))
    model = Model("The product range is good.")
    list(fast_round(model, inp, languages=["en", "en"], styles=["natural", "short"], business_name="Shop", variety_key="t3", stats={},
                    recent=("Mujhe yeh product range achi lagi.", "The range here is good.")))
    prompt = model.seen[0][1]
    assert "प्रोडक्ट" not in prompt and "Mujhe" not in prompt and "do not write them again: The range here is good." in prompt


def test_one_tapped_topic_is_never_asked_for_a_few_word_note():
    assert all(s.id != "short" for _ in range(30) for s in st.choose_shapes("t4", 2, 1))

