"""Seen in production 2026-11-29: about half of review writing for some businesses ended in "we couldn't write a draft". Customers had only tapped stars and topics; the model added a wrap-up the rules refuse,
the shortened review was then thrown away for resembling an earlier one even on the last attempt, and a semicolon lost the whole draft. Only deleting and punctuation changes may rescue a draft."""
import pytest

from app.services.ai.review_generate import VERIFY_SYSTEM, ReviewDraftRejected, ReviewInput, _cut_wrapups, _plain_punctuation, generate_review

INP = ReviewInput(rating=5, sentiment="good", topics=("Product range", "Value for money"), topic_alts=("the range", "the pricing", "the price"), topic_ok=("reasonable", "fair"))


class Model:
    name, model = "fake", "fake"

    def __init__(self, *drafts):
        self.drafts, self.prompts = list(drafts), []

    def generate(self, system, user, **kw):
        if system == VERIFY_SYSTEM:
            return "OK"
        self.prompts.append(user)
        return self.drafts[min(len(self.prompts), len(self.drafts)) - 1]


@pytest.fixture(autouse=True)
def terms(monkeypatch):
    monkeypatch.setattr("app.services.ai.review_generate.ensure_review_data_allowed", lambda provider: None)


def write(model, **kw):
    return generate_review(model, INP, language="en", style="natural", business_name="Royal Watch Centre", **kw)


def test_a_wrap_up_clause_is_cut_and_the_rest_is_kept():
    assert _cut_wrapups("I liked the product range. The pricing felt fair, which made my shopping experience even better.", INP) == "I liked the product range. The pricing felt fair."
    assert _cut_wrapups("I liked the product range, making it a nice experience overall.", INP) == "I liked the product range."


def test_a_clause_about_a_topic_or_that_is_no_wrap_up_stays():
    for text in ("I looked around, which made the price seem better.", "The pricing felt fair, which I liked."):
        assert _cut_wrapups(text, INP) == text


def test_punctuation_is_repaired_without_changing_words():
    assert _plain_punctuation("I liked the range; it was good.") == "I liked the range. It was good."
    assert _plain_punctuation("I liked the range — and the pricing.") == "I liked the range, and the pricing."


def test_a_wrap_up_costs_no_rewrite():
    stats = {}
    out = write(Model("I liked the product range that they had on the shelves there. The pricing felt fair to me too, which made the visit better."), stats=stats)
    assert out == "I liked the product range that they had on the shelves there. The pricing felt fair to me too." and stats["attempts"] == 1 and stats["trimmed"] == 1


def test_the_last_attempt_keeps_a_shortened_review_that_only_resembles_another():
    recent = ("As for the product range, I found it good. The pricing felt fair for what I saw.",)
    stats = {}
    out = write(Model("As for the product range, I found it good. The pricing felt fair for what was there. Overall, I liked my visit."), recent=recent, allow_similar=True, stats=stats)
    assert out == "As for the product range, I found it good. The pricing felt fair for what was there." and stats["attempts"] == 2 and stats["similar_accepted"] == 1  # one rewrite, then the faithful draft is kept


def test_a_copy_of_an_existing_review_is_still_refused_after_shortening():
    existing = "I liked the product range. The pricing felt fair."
    with pytest.raises(ReviewDraftRejected):
        write(Model(existing + " Overall, I liked my visit."), avoid=(existing,), allow_similar=True)


def test_a_semicolon_on_every_attempt_still_gives_a_review():
    assert write(Model("I liked the product range; the pricing felt fair.")) == "I liked the product range. The pricing felt fair."


def test_the_rewrite_is_told_which_words_were_refused():
    model = Model("The product range stood out to me and the pricing felt fair.", "I liked the product range and the pricing felt fair.")
    write(model)
    assert "stood out" in model.prompts[1].split("rejected:")[1]


def test_how_much_choice_there_was_is_not_something_a_tapped_topic_says():
    stats = {}
    out = write(Model("I liked the product range and the pricing felt fair to me there. There were plenty of options to choose from."), stats=stats)
    assert out == "I liked the product range and the pricing felt fair to me there." and stats["trimmed"] == 1


def test_the_instructions_quote_no_phrase_a_review_would_copy():
    from app.services.ai.review_generate import STRUCTURE_HINTS, VARIATION_HINTS, VARIATION_NEGATIVE, VARIATION_POSITIVE

    import re

    assert not any(re.search(r"'[A-Za-z]+( [A-Za-z.]+)+'", hint) for hint in (*VARIATION_HINTS, *VARIATION_POSITIVE, *VARIATION_NEGATIVE, *STRUCTURE_HINTS))  # single joining words are fine


def test_a_rewrite_for_sameness_is_told_which_words_matched():
    recent = ("The pricing felt fair and I liked the product range here a lot.",)
    model = Model("The pricing felt fair and I liked the product range there.", "I found the product range good, and the price was fair.")
    write(model, recent=recent)
    assert "Do not use the wording 'the pricing felt fair and'" in model.prompts[1]


def test_a_faithful_draft_is_not_lost_when_the_rewrite_for_sameness_breaks_a_rule():
    recent = ("The pricing felt fair and I liked the product range here a lot.",)
    stats = {}
    out = write(Model("The pricing felt fair and I liked the product range there.", "I liked the product range and the pricing, and I waited 20 minutes."), recent=recent, allow_similar=True, stats=stats)
    assert out == "The pricing felt fair and I liked the product range there." and stats["similar_accepted"] == 1


def test_an_inflating_adjective_is_dropped_without_a_rewrite():
    stats = {}
    out = write(Model("I liked that they had a wide range of products there. The pricing felt fair to me too."), stats=stats)
    assert out == "I liked that they had a range of products there. The pricing felt fair to me too." and stats["attempts"] == 1
