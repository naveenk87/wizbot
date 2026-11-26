"""Knowledge page routes (WIZ-6): add, list, delete and test the business's knowledge.

Purpose:
    The Knowledge page, where an admin adds the knowledge the chatbot answers from (pasted text,
    an uploaded PDF, DOCX or TXT file, or a URL), sees each item's status and chunk count, deletes
    items and tries a test question. The same actions are offered as JSON under /api/knowledge.
    Everything is scoped to the signed-in admin's business; another business's item is a 404.

How it is used:
    main.create_app includes `router`. Handlers read limits from app.state.settings and the
    ingestion pipeline from app.state.knowledge (wizbot_admin.knowledge.KnowledgePipeline).
    Every limit is checked here on the server, whatever the browser's form allowed.

Contents:
    router: GET /knowledge (page; ?question= runs a test question), POST /knowledge (add from
    the form), GET /knowledge/_rows (list fragment the page polls), POST /knowledge/{id}/delete,
    GET/POST /api/knowledge, POST /api/knowledge/search, GET/DELETE /api/knowledge/{id}.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException

from .. import knowledge as kb
from ..deps import current_user, get_db
from ..models import AdminUser
from ..templating import render

log = logging.getLogger("wizbot_admin")

router = APIRouter()

SEARCH_UNAVAILABLE = (
    "Test questions work once knowledge processing is connected. Items you add are kept and "
    "will be processed then."
)


def _limits(request: Request) -> dict:
    s = request.app.state.settings
    return {"max_chars": s.knowledge_max_text_chars, "max_file_bytes": s.knowledge_max_file_bytes}


async def _read_form(request: Request):
    """The submitted form, or KnowledgeError if it is far too large to parse.

    A text field may hold the whole limit in 4-byte UTF-8 characters, percent-encoded (12 bytes
    each) when the form is url-encoded; Starlette's default part limit (1 MB) would refuse that
    before our own check could count the characters and give a clear message.
    """
    max_chars = _limits(request)["max_chars"]
    try:
        return await request.form(max_part_size=max_chars * 12 + 64 * 1024, max_files=1)
    except HTTPException as e:
        raise kb.KnowledgeError(
            f"The text is longer than the {max_chars:,} character limit; split it into more "
            "than one item.",
            "text",
            413,
        ) from e


async def _add_from_fields(
    request: Request, db: Session, user: AdminUser, fields
) -> kb.KnowledgeItem:
    """Validate a submission (form or JSON fields) and create the item, or raise KnowledgeError."""
    limits = _limits(request)
    kind = (fields.get("type") or "").strip()
    raw_title = fields.get("title")
    if kind == "text":
        title = kb.validate_title(raw_title)
        text = kb.validate_text(fields.get("text"), limits["max_chars"])
        content = {"text": text}
    elif kind == "url":
        url = kb.validate_url(fields.get("url"))
        title = kb.validate_title(raw_title, fallback=url)
        content = {"url": url}
    elif kind == "file":
        upload = fields.get("file")
        if upload is None or isinstance(upload, str) or not getattr(upload, "filename", ""):
            raise kb.KnowledgeError("Choose a file to upload.", "file")
        data = await upload.read(limits["max_file_bytes"] + 1)
        filename, content_type = kb.validate_file(upload.filename, data, limits["max_file_bytes"])
        title = kb.validate_title(raw_title, fallback=filename)
        content = {"file_data": data, "filename": filename, "content_type": content_type}
    else:
        raise kb.KnowledgeError("Choose text, file or URL.", "type")
    return kb.create_item(db, request.app.state.knowledge, user.business_id, kind, title, **content)


def _page(request: Request, db: Session, user: AdminUser, status_code: int = 200, **context):
    question = context.pop("question", None)
    if question is None:
        question = (request.query_params.get("question") or "").strip()[: kb.QUESTION_MAX]
    results, search_error = None, None
    if question:
        try:
            results = kb.search(db, request.app.state.knowledge, user.business_id, question)
        except kb.PipelineUnavailable:
            search_error = SEARCH_UNAVAILABLE
    base = {
        "items": kb.list_items(db, user.business_id),
        "limits": _limits(request),
        "form": {"type": "text"},
        "errors": {},
        "question": question,
        "results": results,
        "search_error": search_error,
        "added": request.query_params.get("added") == "1",
        "deleted": request.query_params.get("deleted") == "1",
    }
    return render(request, "knowledge/page.html", status_code, **{**base, **context})


@router.get("/knowledge", response_class=HTMLResponse)
def knowledge_page(
    request: Request, db: Session = Depends(get_db), user: AdminUser = Depends(current_user)
):
    """The Knowledge page: Add knowledge (#add), Knowledge list (#list), Try a question (#test)."""
    return _page(request, db, user)


@router.post("/knowledge", response_class=HTMLResponse)
async def knowledge_add(
    request: Request, db: Session = Depends(get_db), user: AdminUser = Depends(current_user)
):
    """Add knowledge from the page's form; on a mistake, show the form again with the message."""
    try:
        form = await _read_form(request)
    except kb.KnowledgeError as e:
        return _page(request, db, user, e.status_code, errors={e.field: e.message}, question="")
    try:
        await _add_from_fields(request, db, user, form)
    except kb.KnowledgeError as e:
        kept = {k: form.get(k) or "" for k in ("type", "title", "text", "url")}
        kept["type"] = kept["type"] if kept["type"] in kb.KINDS else "text"
        return _page(
            request, db, user, e.status_code, form=kept, errors={e.field: e.message}, question=""
        )
    return RedirectResponse("/knowledge?added=1#add", status_code=303)


@router.get("/knowledge/_rows", response_class=HTMLResponse)
def knowledge_rows(
    request: Request, db: Session = Depends(get_db), user: AdminUser = Depends(current_user)
):
    """The list's rows as HTML, which the page re-fetches while items are still processing."""
    resp = render(request, "knowledge/_rows.html", items=kb.list_items(db, user.business_id))
    resp.headers["X-Knowledge-Fragment"] = "rows"
    return resp


@router.post("/knowledge/{item_id}/delete", response_class=HTMLResponse)
def knowledge_delete(
    request: Request,
    item_id: str,
    db: Session = Depends(get_db),
    user: AdminUser = Depends(current_user),
):
    """Delete an item from the page (and its chunks from the vector database)."""
    item = kb.get_item(db, user.business_id, item_id)
    if item is None:
        return _page(
            request, db, user, 404, delete_error="That item no longer exists.", question=""
        )
    try:
        kb.delete_item(db, request.app.state.knowledge, item)
    except kb.PipelineUnavailable:
        log.exception("could not remove knowledge item %s from the vector database", item_id)
        return _page(
            request,
            db,
            user,
            503,
            delete_error=f"Couldn't delete “{item.title}” right now. Try again in a minute.",
            question="",
        )
    return RedirectResponse("/knowledge?deleted=1#list", status_code=303)


@router.get("/api/knowledge")
def api_knowledge_list(db: Session = Depends(get_db), user: AdminUser = Depends(current_user)):
    """This business's knowledge items, newest first."""
    return {"items": [kb.item_json(i) for i in kb.list_items(db, user.business_id)]}


@router.post("/api/knowledge")
async def api_knowledge_create(
    request: Request, db: Session = Depends(get_db), user: AdminUser = Depends(current_user)
):
    """Add an item. JSON {"type": "text"|"url", ...} or a multipart form (also for "file")."""
    fields = None
    if request.headers.get("content-type", "").startswith("application/json"):
        try:
            fields = await request.json()
        except ValueError:
            return JSONResponse({"detail": "Send a JSON object."}, status_code=422)
        if not isinstance(fields, dict) or fields.get("type") == "file":
            return JSONResponse(
                {"detail": "Send JSON for text or url; upload files as multipart/form-data."},
                status_code=422,
            )
        fields = {k: v if isinstance(v, str) else None for k, v in fields.items()}
    try:
        if not isinstance(fields, dict):
            fields = await _read_form(request)
        item = await _add_from_fields(request, db, user, fields)
    except kb.KnowledgeError as e:
        return JSONResponse({"detail": e.message, "field": e.field}, status_code=e.status_code)
    return JSONResponse(kb.item_json(item), status_code=201)


@router.post("/api/knowledge/search")
async def api_knowledge_search(
    request: Request, db: Session = Depends(get_db), user: AdminUser = Depends(current_user)
):
    """A test question: {"question": "..."} -> the top matching chunks and their source items."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    question = body.get("question") if isinstance(body, dict) else None
    if not isinstance(question, str) or not question.strip():
        return JSONResponse({"detail": "Ask a question."}, status_code=422)
    if len(question) > kb.QUESTION_MAX:
        return JSONResponse(
            {"detail": f"Keep the question to {kb.QUESTION_MAX} characters or fewer."},
            status_code=422,
        )
    try:
        results = kb.search(db, request.app.state.knowledge, user.business_id, question.strip())
    except kb.PipelineUnavailable:
        return JSONResponse({"detail": SEARCH_UNAVAILABLE}, status_code=503)
    return {"results": results}


@router.get("/api/knowledge/{item_id}")
def api_knowledge_get(
    item_id: str, db: Session = Depends(get_db), user: AdminUser = Depends(current_user)
):
    """One item, including the pasted text for text items."""
    item = kb.get_item(db, user.business_id, item_id)
    if item is None:
        return JSONResponse({"detail": "No such knowledge item."}, status_code=404)
    return kb.item_json(item, include_text=True)


@router.delete("/api/knowledge/{item_id}")
def api_knowledge_delete(
    request: Request,
    item_id: str,
    db: Session = Depends(get_db),
    user: AdminUser = Depends(current_user),
):
    """Delete an item and its chunks; 503 (item kept) if the vector database can't be reached."""
    item = kb.get_item(db, user.business_id, item_id)
    if item is None:
        return JSONResponse({"detail": "No such knowledge item."}, status_code=404)
    try:
        kb.delete_item(db, request.app.state.knowledge, item)
    except kb.PipelineUnavailable:
        log.exception("could not remove knowledge item %s from the vector database", item_id)
        return JSONResponse(
            {"detail": "Couldn't remove the item from the vector database. Try again."},
            status_code=503,
        )
    return Response(status_code=204)
