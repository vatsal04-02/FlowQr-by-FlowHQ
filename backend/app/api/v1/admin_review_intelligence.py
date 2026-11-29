"""Platform administrators only: the review writer's pattern records and worn-wording dictionary. Counts only: no customer text and no business is ever returned.
Changes reach each server process within review_knowledge.CACHE_SECONDS."""
from collections import Counter

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.core.deps import AuthContext, require_platform_admin
from app.core.rate_limit import client_ip
from app.models import ReviewDraft, ReviewEvent
from app.models.base import utcnow
from app.services.ai import review_knowledge as kb
from app.services.ai import review_style
from app.services.audit import audit

router = APIRouter(prefix="/admin/review-intelligence", tags=["platform-admin"])
SCAN = 2000  # the latest visits whose suggestions are counted for phrase frequency


class DictionaryChange(BaseModel):
    action: str = Field(pattern="^(add|retire|restore|severity)$")
    phrase: str = Field(min_length=3, max_length=120)
    language: str = Field(default="en", pattern="^(en|hi|hinglish)$")
    category: str | None = None
    severity: str | None = None
    status: str | None = None
    reason: str | None = Field(default=None, max_length=200)


class Rollback(BaseModel):
    version: int


class Approval(BaseModel):
    approval: str


class NewPattern(BaseModel):
    category: str = Field(default="universal", max_length=40)
    style: str
    shape: str
    length: str = Field(default="medium", pattern="^(short|medium|detailed)$")
    tone: str = Field(default="neutral", max_length=20)
    keyword_position: str = Field(default="middle", pattern="^(start|middle|end)$")
    requires: list[str] = []
    note: str = Field(min_length=3, max_length=300)


def _done(ctx: AuthContext, request: Request, action: str, entity: str, meta: dict) -> None:
    audit(ctx.db, action=f"admin.review_intelligence.{action}", user_id=ctx.user.id, entity_type="review_knowledge", entity_id=None, meta={"item": entity, **meta}, ip=client_ip(request))
    ctx.db.commit()
    kb.refresh(force=True)


def _bad(exc: ValueError):
    raise HTTPException(status_code=422, detail=str(exc))


@router.get("/dictionary")
def dictionary(ctx: AuthContext = Depends(require_platform_admin)):
    doc = kb.dictionary_document(ctx.db)
    entries = doc["versions"][str(doc["active"])]["entries"]
    seen: Counter = Counter()
    rows = ctx.db.scalars(select(ReviewDraft.suggestions).where(ReviewDraft.suggestions.is_not(None)).order_by(ReviewDraft.updated_at.desc()).limit(SCAN)).all()
    texts = [" " + " ".join((s.get("text") if isinstance(s, dict) else s) or "" for s in row) for row in rows if row]
    for e in entries:
        needle = review_style.normalise(e["phrase"])
        seen[e["phrase"]] = sum(needle in review_style.normalise(t) for t in texts)
    return {"active_version": doc["active"], "entries": [{**e, "seen_in_recent_visits": seen[e["phrase"]]} for e in entries], "visits_scanned": len(texts),
            "versions": [{"version": int(v), "note": d.get("note"), "at": d.get("at")} for v, d in sorted(doc["versions"].items(), key=lambda x: int(x[0]), reverse=True)]}


@router.post("/dictionary")
def change(body: DictionaryChange, request: Request, ctx: AuthContext = Depends(require_platform_admin)):
    try:
        version = kb.change_dictionary(ctx.db, user_id=ctx.user.id, at=utcnow().isoformat(), **body.model_dump(exclude_none=True))
    except ValueError as exc:
        _bad(exc)
    _done(ctx, request, body.action, body.phrase, {"version": version})
    return {"active_version": version}


@router.post("/dictionary/rollback")
def rollback(body: Rollback, request: Request, ctx: AuthContext = Depends(require_platform_admin)):
    try:
        kb.rollback_dictionary(ctx.db, user_id=ctx.user.id, version=body.version)
    except ValueError as exc:
        _bad(exc)
    _done(ctx, request, "rollback", str(body.version), {})
    return {"active_version": body.version}


@router.get("/patterns")
def patterns(ctx: AuthContext = Depends(require_platform_admin)):
    stats: dict[str, Counter] = {}
    rows = ctx.db.execute(select(ReviewEvent.event_type, ReviewEvent.suggestion_id, func.count()).where(
        ReviewEvent.event_type.in_(("suggestion_accepted", "suggestion_edited", "suggestion_replaced", "draft_regenerated")), ReviewEvent.is_bot.is_(False))
        .group_by(ReviewEvent.event_type, ReviewEvent.suggestion_id)).all()
    totals: Counter = Counter()
    for kind, pattern_id, n in rows:
        totals[kind] += n
        if pattern_id:
            stats.setdefault(pattern_id, Counter())[kind] += n
    records = kb.records(kb.read_document(ctx.db, kb.PATTERNS_KEY))
    return {"feedback_totals": dict(totals), "patterns": [{**r, "feedback": dict(stats.get(r["id"], {}))} for r in records]}


@router.get("/detail-usage")
def detail_usage(ctx: AuthContext = Depends(require_platform_admin)):
    """How often the optional "one thing you noticed" field is used and what customers then do. Counts and lengths only."""
    kinds = ("draft_generated", "draft_regenerated", "detail_used", "draft_with_detail", "suggestion_accepted", "suggestion_edited", "suggestion_replaced")
    rows = ctx.db.execute(select(ReviewEvent.session_id, ReviewEvent.event_type, ReviewEvent.suggestion_id).where(ReviewEvent.event_type.in_(kinds), ReviewEvent.is_bot.is_(False))
                          .order_by(ReviewEvent.created_at.desc()).limit(20000)).all()
    with_detail = {s for s, kind, _ in rows if kind == "detail_used"}
    generated = {s for s, kind, _ in rows if kind in ("draft_generated", "draft_regenerated", "draft_with_detail")}
    lengths = [int(n) for _, kind, n in rows if kind == "detail_used" and n and n.isdigit()]
    outcome: dict[str, Counter] = {"with_detail": Counter(), "without_detail": Counter()}
    for s, kind, _ in rows:
        if kind.startswith("suggestion_"):
            outcome["with_detail" if s in with_detail else "without_detail"][kind] += 1
    return {"visits_with_suggestions": len(generated), "visits_using_detail": len(generated & with_detail),
            "usage_rate": round(len(generated & with_detail) / len(generated), 3) if generated else 0.0,
            "average_characters": round(sum(lengths) / len(lengths)) if lengths else 0, "outcome": {k: dict(v) for k, v in outcome.items()}}


@router.post("/patterns")
def add(body: NewPattern, request: Request, ctx: AuthContext = Depends(require_platform_admin)):
    try:
        pattern_id = kb.add_pattern(ctx.db, user_id=ctx.user.id, at=utcnow().isoformat(), **body.model_dump())
    except ValueError as exc:
        _bad(exc)
    _done(ctx, request, "pattern_add", pattern_id, {})
    return {"id": pattern_id, "approval": "pending"}


@router.post("/patterns/{pattern_id}/approval")
def approval(pattern_id: str, body: Approval, request: Request, ctx: AuthContext = Depends(require_platform_admin)):
    try:
        kb.set_pattern_approval(ctx.db, user_id=ctx.user.id, pattern_id=pattern_id, approval=body.approval)
    except ValueError as exc:
        _bad(exc)
    _done(ctx, request, "pattern_approval", pattern_id, {"approval": body.approval})
    return {"id": pattern_id, "approval": body.approval}
