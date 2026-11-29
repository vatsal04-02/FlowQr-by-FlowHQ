"""The review knowledge base: writing patterns (review_patterns.json), which ones fit THIS customer's input, runtime changes to patterns and to the worn-wording dictionary, and what customers did
with the suggestions. No model is called here.

Patterns are synthetic style references, not testimonials. Their training text is never sent to a model: a pattern only picks one short, claim-free writing instruction.
Runtime changes live in the existing platform_controls table (platform-wide, no business data) as versioned documents, and are read at most once every CACHE_SECONDS per process."""
import copy
import difflib
import hashlib
import json
import logging
import re
import time
from collections import deque
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from app.services.ai import review_style

log = logging.getLogger("flowqr.review_knowledge")
PATTERNS_FILE = Path(__file__).with_name("review_patterns.json")
DICTIONARY_KEY, PATTERNS_KEY = "review_dictionary", "review_patterns"
CACHE_SECONDS, KEEP_VERSIONS, RETRIEVE = 300, 20, 4
APPROVALS = ("pending", "approved", "retired")
STYLES = ("conversational", "short_direct", "experience_led", "detail_oriented", "professional", "informal", "neutral", "constructive", "product_focused", "service_focused", "value_focused")


@dataclass(frozen=True)
class Shape:
    id: str
    start: str  # how it opens: the two suggestions of one round do not share this
    instruction: str  # all that reaches the model
    min_topics: int = 1


SHAPES = {s.id: s for s in (
    Shape("thing_first", "thing", "One plain sentence starting with the thing itself, not with 'I'."),
    Shape("opinion_first", "opinion", "One sentence starting with the opinion word."),
    Shape("first_person", "me", "One sentence starting with 'I' or 'My', with a plain everyday verb."),
    Shape("two_short", "thing", "Two short sentences, the second only a few words."),
    Shape("measured", "me", "One calm complete sentence, without 'really' or 'very'."),
    Shape("aspect_then_view", "thing", "One sentence naming the thing early, then the view of it. No colon."),
    Shape("view_then_thing", "opinion", "Say the view first, then what it is about."),
    Shape("short", "thing", "4 to 8 words, a fragment is fine, no 'I'.", min_topics=2),
    Shape("linked", "other", "Two or three sentences, each leading to the next point.", min_topics=3),
    Shape("balanced", "other", "Say what was fine, then plainly what was not."),
    Shape("flat", "thing", "One flat factual sentence, neither praise nor complaint."),
    Shape("purpose_first", "me", "Open with why they came, in their words, then their view."),
    Shape("question_first", "me", "Open with what they asked or checked, in their words."),
    Shape("compare_then_view", "other", "Mention the comparison they described, then their view."),
    Shape("detail_first", "thing", "Open with the specific detail they typed."),
    Shape("view_then_reason", "opinion", "Give their view, then the reason they typed."),
)}

_CUES = {
    "reason": r"\b(for|because|wanted|needed|looking|came|went|buy|bought)\b", "question": r"\b(ask(?:ed)?|question|know|enquir\w*|explain\w*|understand|check\w*)\b",
    "compare": r"\b(compar\w*|options?|other (?:shops?|places?)|than)\b", "first_time": r"\bfirst (?:time|visit)\b", "returning": r"\b(again|before|last time|regular|usually)\b",
    "expectation": r"\bexpect\w*", "recommend": r"\brecommend\w*", "concern": r"\b(but|however|could|improve|only|except)\b",
    "convenience": r"\b(location|book\w*|deliver\w*|parking|near|timing|available)\b", "value": r"\b(price\w*|value|cost\w*|fees?)\b", "product": r"\bproducts?\b",
    "service": r"\bservice\b", "people": r"\b(staff|team|doctor|trainer)\b",
}


def given_flags(inp) -> set[str]:
    """What the customer actually gave: a pattern may only be used when everything it requires is here."""
    typed = inp.free_text().lower()
    tapped = " ".join(inp.topics).lower()
    flags = {name for name, pattern in _CUES.items() if re.search(pattern, typed)}
    flags |= {name for name in ("value", "product", "service", "people") if re.search(_CUES[name], tapped)}
    if inp.typed_words() >= 4:
        flags.add("words")
    else:  # a cue in two or three words is not an account of anything
        flags -= {"reason", "question", "compare", "first_time", "returning", "expectation", "recommend", "convenience"}
    if inp.sentiment == "okay":
        flags |= {"neutral", "concern"}
    if inp.sentiment == "not_good":
        flags.add("concern")
    return flags


# ------------------------------------------------------------------------------------------------ cached runtime documents
_state: dict = {"at": 0.0, "patterns": {}}


@lru_cache(maxsize=1)
def seed() -> tuple[dict, ...]:
    return tuple(json.loads(PATTERNS_FILE.read_text(encoding="utf-8"))["records"])


def records(changes: dict | None = None) -> list[dict]:
    """The 50 seeded records plus an administrator's additions, with their approval changes applied."""
    changes = _state["patterns"] if changes is None else changes
    status = changes.get("status", {})
    return [{**r, "approval": status.get(r["id"], r["approval"])} for r in (*seed(), *changes.get("added", []))]


def read_document(db, key: str) -> dict:
    from app.models import PlatformControl

    row = db.get(PlatformControl, key)
    return copy.deepcopy(row.value) if row and row.value else {}


def write_document(db, key: str, value: dict, user_id=None) -> None:
    from app.models import PlatformControl
    from app.models.base import utcnow

    row = db.get(PlatformControl, key) or PlatformControl(key=key)
    row.value, row.updated_by, row.updated_at = value, user_id, utcnow()
    db.add(row)


def refresh(force: bool = False) -> None:
    """Load runtime changes when the cache is old. Never raises: on any failure the bundled files (or the last good load) are used."""
    now = time.monotonic()
    if not force and now - _state["at"] < CACHE_SECONDS and _state["at"]:
        return
    _state["at"] = now
    try:
        from app.core.db import SessionLocal, set_rls_context

        db = SessionLocal()
        try:
            set_rls_context(db, bypass=True)
            dictionary, patterns = read_document(db, DICTIONARY_KEY), read_document(db, PATTERNS_KEY)
        finally:
            db.close()
        _state["patterns"] = patterns
        active = dictionary.get("versions", {}).get(str(dictionary.get("active")))
        review_style.set_active({"version": dictionary["active"], "entries": active["entries"]} if active else None)
    except Exception:  # noqa: BLE001 - writing a review must not depend on the knowledge base being reachable
        log.warning("review knowledge could not be loaded; using the bundled files", exc_info=True)


# ------------------------------------------------------------------------------------------------ retrieval
_RECENT: dict[str, tuple[float, deque]] = {}  # business id -> (expires, shape ids used lately). Ids only.
_TTL, _KEEP, _MAX_KEYS = 6 * 3600, 6, 500


def opening_kind(text: str) -> str:
    words = re.findall(r"[a-z']+", text.lower())[:2]
    if not words:
        return "other"
    if words[0] in ("i", "my", "i've", "i'm"):
        return "me"
    if words[0] in ("good", "great", "nice", "happy", "really", "very", "a", "an"):
        return "opinion"
    return "thing"


def retrieve(inp, *, key: str, category: str = "", style: str = "", history: tuple[str, ...] = (), seed_text: str = "", pool: list[dict] | None = None) -> list[dict]:
    """Up to RETRIEVE approved patterns that fit what the customer gave, no two with the same shape, best first. Deterministic for the same arguments and history of use."""
    flags, topics = given_flags(inp), len(inp.topics)
    expires, used = _RECENT.get(key, (0.0, ()))
    used = tuple(used) if expires > time.monotonic() else ()
    recent_kinds = [opening_kind(t) for t in history[-8:]]
    usable = []
    for r in (pool if pool is not None else records()):
        shape = SHAPES.get(r["shape"])
        if (r["approval"] != "approved" or r["language"] != "en" or shape is None or r["category"] not in ("universal", category) or not set(r["requires"]) <= flags
                or topics < shape.min_topics or (inp.sentiment != "good" and r["shape"] == "opinion_first" and inp.sentiment == "okay")):
            continue
        usable.append((
            used.count(shape.id),                                   # shapes this business has had lately come last
            r["category"] != category,                              # its own category first, universal as the fallback
            -len([f for f in r["requires"] if f in flags]),         # then patterns that make use of what this customer gave
            recent_kinds.count(shape.start),                        # then openings its recent reviews have not worn out
            (style == "short") != (r["length"] == "short"),
            hashlib.sha1(f"{seed_text}:{r['id']}".encode()).hexdigest(),
            r,
        ))
    chosen: list[dict] = []
    for *_, r in sorted(usable, key=lambda item: item[:-1]):
        if r["shape"] not in {c["shape"] for c in chosen}:
            chosen.append(r)
        if len(chosen) == RETRIEVE:
            break
    return chosen


def pick(key: str, retrieved: list[dict], n: int) -> list[dict]:
    """`n` of the retrieved patterns that open differently, remembered so the next request moves on."""
    out: list[dict] = []
    for r in retrieved:
        if len(out) < n and SHAPES[r["shape"]].start not in {SHAPES[o["shape"]].start for o in out}:
            out.append(r)
    out += [r for r in retrieved if r not in out][: n - len(out)]
    expires, used = _RECENT.get(key, (0.0, deque(maxlen=_KEEP)))
    if expires < time.monotonic():
        used = deque(maxlen=_KEEP)
    used.extend(r["shape"] for r in out)
    if len(_RECENT) >= _MAX_KEYS and key not in _RECENT:
        _RECENT.pop(next(iter(_RECENT)))
    _RECENT[key] = (time.monotonic() + _TTL, used)
    return out


# ------------------------------------------------------------------------------------------------ what the customer did with the suggestions
def classify_feedback(final: str, suggestions: list) -> tuple[str, str | None] | None:
    """(event type, pattern id) for a confirmed review, compared with what was offered. None when nothing was offered. The text itself is not stored here."""
    offered = [s if isinstance(s, dict) else {"text": s} for s in suggestions or []]
    if not offered:
        return None

    def norm(t: str) -> str:
        return " ".join(re.findall(r"\w+", (t or "").lower()))

    ratio, best = max(((difflib.SequenceMatcher(None, norm(final), norm(o.get("text", ""))).ratio(), o) for o in offered), key=lambda x: x[0])
    if ratio == 1.0:
        return "suggestion_accepted", best.get("pattern")
    if ratio >= 0.6:
        return "suggestion_edited", best.get("pattern")
    return "suggestion_replaced", None


# ------------------------------------------------------------------------------------------------ administrator changes (versioned, reversible)
def dictionary_document(db) -> dict:
    """The stored versions, or the bundled dictionary as the first one."""
    doc = read_document(db, DICTIONARY_KEY)
    if doc.get("versions"):
        return doc
    base = review_style.bundled()
    return {"active": base["version"], "versions": {str(base["version"]): {"entries": base["entries"], "note": "bundled with the release"}}}


def change_dictionary(db, *, user_id, at: str, action: str, **entry) -> int:
    doc = dictionary_document(db)
    entries = review_style.apply_edit(doc["versions"][str(doc["active"])]["entries"], action, **entry)
    version = max(int(v) for v in doc["versions"]) + 1
    doc["versions"][str(version)] = {"entries": entries, "note": f"{action}: {entry.get('phrase', '')}"[:200], "at": at, "by": str(user_id)}
    for old in sorted(doc["versions"], key=int)[:-KEEP_VERSIONS]:
        del doc["versions"][old]
    doc["active"] = version
    write_document(db, DICTIONARY_KEY, doc, user_id)
    return version


def rollback_dictionary(db, *, user_id, version: int) -> int:
    doc = dictionary_document(db)
    if str(version) not in doc["versions"]:
        raise ValueError("no such version")
    doc["active"] = version
    write_document(db, DICTIONARY_KEY, doc, user_id)
    return version


def set_pattern_approval(db, *, user_id, pattern_id: str, approval: str) -> None:
    doc = read_document(db, PATTERNS_KEY)
    if approval not in APPROVALS or pattern_id not in {r["id"] for r in records(doc)}:
        raise ValueError("unknown pattern or approval state")
    doc.setdefault("status", {})[pattern_id] = approval
    doc["version"] = doc.get("version", 1) + 1
    write_document(db, PATTERNS_KEY, doc, user_id)


def add_pattern(db, *, user_id, at: str, category: str, style: str, shape: str, length: str, tone: str, keyword_position: str, requires: list[str], note: str) -> str:
    """A pattern written by a person after review. It names a shape, never carries customer text into prompts, and starts as pending."""
    if style not in STYLES or shape not in SHAPES or not set(requires) <= {*_CUES, "words", "neutral"}:
        raise ValueError("unknown style, shape or requirement")
    doc = read_document(db, PATTERNS_KEY)
    added = doc.setdefault("added", [])
    pattern_id = f"HR-{len(added) + 1:03d}"
    added.append({"id": pattern_id, "category": category, "section": "added", "style": style, "shape": shape, "sentence_structure": "one_sentence", "opening_pattern": "",
                  "length": length, "language": "en", "tone": tone, "keyword_position": keyword_position, "requires": requires, "training_text": note[:300],
                  "source": "human_reviewed", "approval": "pending", "created": at[:10], "version": 1})
    doc["version"] = doc.get("version", 1) + 1
    write_document(db, PATTERNS_KEY, doc, user_id)
    return pattern_id
