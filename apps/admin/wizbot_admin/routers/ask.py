"""Ask page routes (WIZ-34): ask a question and get a written answer from the knowledge.

Purpose:
    The Ask page, where an admin types a question and sees the whole answer WizBot would give,
    with the knowledge chunks it used, the model, the time taken, a thumbs up or down, and the
    business's recent questions. The answer comes from answering.answer_question, the same
    service WhatsApp replies will use, so it is never streamed. JSON POST /api/ask does the same
    for the page script and later tools. Everything is scoped to the signed-in admin's business.
    "Answer as" (WIZ-39) previews the answer for a customer stage (enquirer, booked guest,
    current occupant, past guest); the default, None, asks with no stage section, as before.

How it is used:
    main.create_app includes `router` (via ROUTERS). Handlers read app.state.settings (ANSWER_*
    defaults), app.state.knowledge (the retriever) and app.state.models (the model registry).
    POST /ask answers, logs the question to knowledge_questions and redirects to /ask?q=<id>,
    so reloading the page shows the logged answer instead of asking the model again.

Contents:
    router: GET /ask (page; ?q=<id> reopens a logged question), POST /ask (ask from the form),
    POST /ask/{question_id}/rating (thumbs up or down), POST /api/ask (JSON).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from .. import answering as ans
from .. import knowledge as kb
from ..ai.call_log import llm_call_context
from ..stages import STAGE_LABELS, STAGES
from ..deps import current_user, get_db
from ..models import AdminUser
from ..templating import render

router = APIRouter()

HISTORY_LIMIT = 20


class AskError(ValueError):
    """A question or setting the admin needs to fix; `field` is the form field it is about."""

    def __init__(self, message: str, field: str):
        """Keep the message for the admin and the field it belongs to."""
        super().__init__(message)
        self.message = message
        self.field = field


def _config(request: Request) -> ans.AnswerConfig:
    return ans.AnswerConfig.from_settings(request.app.state.settings)


def _tasks(request: Request) -> list[str]:
    tasks = request.app.state.models.tasks("llm")
    return tasks if "answer" in tasks else ["answer", *tasks]


def _parse(request: Request, fields) -> dict:
    """Question and settings from a form or JSON body, checked; AskError on a mistake."""
    question = fields.get("question")
    question = " ".join(question.split()) if isinstance(question, str) else ""
    if not question:
        raise AskError("Type a question to ask.", "question")
    if len(question) > kb.QUESTION_MAX:
        raise AskError(f"Keep the question to {kb.QUESTION_MAX} characters or fewer.", "question")
    config = _config(request)
    out: dict = {"question": question, "top_k": config.top_k, "min_score": config.min_score}
    low, high = ans.TOP_K_RANGE
    raw = fields.get("top_k")
    if raw not in (None, ""):
        try:
            top_k = int(str(raw).strip())
        except ValueError:
            top_k = 0
        if not low <= top_k <= high:
            raise AskError(
                f"Number of chunks must be a whole number from {low} to {high}.", "top_k"
            )
        out["top_k"] = top_k
    raw = fields.get("min_score")
    if raw not in (None, ""):
        try:
            min_score = float(str(raw).strip())
        except ValueError:
            min_score = -1.0
        if not 0.0 <= min_score <= 1.0:
            raise AskError("Minimum score must be a number from 0 to 1, like 0.5.", "min_score")
        out["min_score"] = min_score
    task = fields.get("model_task")
    task = task.strip() if isinstance(task, str) and task.strip() else "answer"
    if task not in _tasks(request):
        raise AskError("Choose one of the listed model tasks.", "model_task")
    out["model_task"] = task
    raw = fields.get("stage")
    stage = raw.strip() if isinstance(raw, str) else ""
    if stage and stage not in STAGES:
        raise AskError("Choose one of the listed customer stages, or None.", "stage")
    out["stage"] = (stage or None) if _stages_on(request) else None
    return out


def _stages_on(request: Request) -> bool:
    return bool(request.app.state.settings.customer_stages_enabled)


def _ask(request: Request, db: Session, user: AdminUser, parsed: dict):
    """Answer and log one question; returns (Answer, KnowledgeQuestion row)."""
    with llm_call_context(
        business_id=user.business_id,
        source="ask",
        admin_user_id=user.id,
        stage=parsed.get("stage") or None,
    ):
        answer = ans.answer_question(
            db,
            user.business_id,
            parsed["question"],
            retriever=request.app.state.knowledge,
            config=_config(request),
            top_k=parsed["top_k"],
            min_score=parsed["min_score"],
            model_task=parsed["model_task"],
            registry=request.app.state.models,
            stage=parsed.get("stage"),
        )
    row = ans.save_question(
        db, answer, business_id=user.business_id, source="admin", admin_user_id=user.id
    )
    return answer, row


def _page(
    request: Request,
    db: Session,
    user: AdminUser,
    status_code: int = 200,
    *,
    current=None,
    form: dict | None = None,
    errors: dict | None = None,
):
    config = _config(request)
    answer = ans.answer_from_row(current) if current is not None else None
    defaults = {
        "question": "",
        "top_k": config.top_k,
        "min_score": config.min_score,
        "model_task": "answer",
        "stage": "",
    }
    if answer is not None:
        defaults.update(
            question=answer.question,
            top_k=answer.top_k,
            min_score=answer.min_score,
            model_task=answer.model_task,
            stage=answer.stage or "",
        )
    form = {**defaults, **(form or {})}
    customised = (
        form["top_k"] != config.top_k
        or form["min_score"] != config.min_score
        or form["model_task"] != "answer"
    )
    return render(
        request,
        "ask/page.html",
        status_code,
        current=current,
        answer=answer,
        history=ans.recent_questions(db, user.business_id, HISTORY_LIMIT),
        form=form,
        errors=errors or {},
        defaults=config,
        tasks=_tasks(request),
        stages_enabled=_stages_on(request),
        stage_labels=STAGE_LABELS,
        top_k_range=ans.TOP_K_RANGE,
        question_max=kb.QUESTION_MAX,
        settings_open=customised or bool(errors and set(errors) - {"question"}),
        missing=request.query_params.get("missing") == "1",
    )


@router.get("/ask", response_class=HTMLResponse)
def ask_page(
    request: Request, db: Session = Depends(get_db), user: AdminUser = Depends(current_user)
):
    """The Ask page; ?q=<question id> shows a logged question again without calling the model."""
    question_id = request.query_params.get("q")
    current = ans.get_question(db, user.business_id, question_id) if question_id else None
    if question_id and current is None:
        return _page(
            request, db, user, 404, errors={"history": "That question isn't in your history."}
        )
    return _page(request, db, user, current=current)


@router.post("/ask", response_class=HTMLResponse)
async def ask_submit(
    request: Request, db: Session = Depends(get_db), user: AdminUser = Depends(current_user)
):
    """Ask from the page's form (works without JavaScript), then show the logged answer."""
    form = await request.form()
    try:
        parsed = _parse(request, form)
    except AskError as e:
        fields = ("question", "top_k", "min_score", "model_task", "stage")
        kept = {k: (form.get(k) or "") for k in fields}
        kept["model_task"] = kept["model_task"] or "answer"
        return _page(request, db, user, 422, form=kept, errors={e.field: e.message})
    _, row = _ask(request, db, user, parsed)
    return RedirectResponse(f"/ask?q={row.id}", status_code=303)


@router.post("/ask/{question_id}/rating")
async def ask_rating(
    request: Request,
    question_id: str,
    db: Session = Depends(get_db),
    user: AdminUser = Depends(current_user),
):
    """Save a rating ("up", "down", or "" to clear). JSON for the script, else a redirect."""
    wants_json = "application/json" in request.headers.get("accept", "")
    form = await request.form()
    rating = (form.get("rating") or "").strip() or None
    if rating is not None and rating not in ans.RATINGS:
        return JSONResponse({"detail": "Rate up or down."}, status_code=422)
    row = ans.rate_question(db, user.business_id, question_id, rating)
    if row is None:
        if wants_json:
            return JSONResponse({"detail": "No such question."}, status_code=404)
        return RedirectResponse("/ask?missing=1", status_code=303)
    if wants_json:
        return {"id": row.id, "rating": row.rating}
    return RedirectResponse(f"/ask?q={row.id}", status_code=303)


@router.post("/api/ask")
async def api_ask(
    request: Request, db: Session = Depends(get_db), user: AdminUser = Depends(current_user)
):
    """{"question": "...", "top_k"?, "min_score"?, "model_task"?, "stage"?} -> the whole
    answer, logged. `stage` is a customer stage key (WIZ-39); missing or null means none."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"detail": "Send a JSON object with a question."}, status_code=422)
    try:
        parsed = _parse(request, body)
    except AskError as e:
        return JSONResponse({"detail": e.message, "field": e.field}, status_code=422)
    answer, row = _ask(request, db, user, parsed)
    return {"id": row.id, **answer.to_json()}
