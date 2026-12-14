from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    status,
    BackgroundTasks,
    UploadFile,
    File,
    Query,
    Request,
    Response,
)
from typing import List, Optional, Dict, Any
import asyncio
import logging
import os
import re
import shutil
import tempfile
from datetime import datetime
from urllib.parse import urlparse

from app.core.database import get_mongodb, get_db
from app.config import settings
from app.core.ratelimit import rate_limit
from app.repositories.boq_repository import BOQRepository
from app.services.boq_generator import BOQGenerator
from app.services.boq_cart_service import BOQCartService
from app.services.mitm_engine import MITMEngine
from app.services.price_service import PriceService
from app.services import service_charge_service as service_charges
from app.services.ai_service import AIService
from app.services.upload_guard import inspect_upload
from app.api.deps import get_current_user, get_optional_user

from app.schemas.boq import (
    BOQUpdate,
    BOQResponse,
    BOQListResponse,
    BOQGenerationRequest,
    DrawingAnalysisResponse,
    DrawingQuality,
    BOQOrderRequest,
    BOQOrderResponse,
    BOQCartRequest,
)

from sqlalchemy.ext.asyncio import AsyncSession
from app.models.user import User

logger = logging.getLogger(__name__)

### Bill of Quantities (BOQ) Endpoints

router = APIRouter()

# Accepted MIME types for drawing upload
_ACCEPTED_MIMES = {
    "application/pdf",
    "image/jpeg", "image/jpg", "image/png",
    "image/webp", "image/tiff",
}

DRAWING_UPLOAD_GUIDANCE = (
    "For best BOQ accuracy, upload a complete PDF drawing set "
    "(architectural + structural). "
    "CAD files (.dwg/.dxf) are NOT accepted - export to PDF first. "
    "Images (JPG/PNG) are accepted but produce lower accuracy for structural items."
)

# Anonymous BOQ uploads cost Gemini Vision / analysis time, so throttle them per
# client IP. Signed-in callers are unaffected (their plans govern usage).
_GUEST_BOQ_RATE_LIMIT = 5
_GUEST_BOQ_RATE_WINDOW = 60

# Uploads both verify endpoints accept. Kept in one place so the synchronous and
# background paths cannot drift apart.
_BOQ_UPLOAD_EXTENSIONS = ['.xlsx', '.xls', '.xlsm', '.docx', '.pdf']

# Background verify jobs (see app/tasks/boq_generation_tasks.py, which owns the
# same collection name) and the path clients poll for their status.
_BOQ_JOB_COLLECTION = "boq_jobs"
_BOQ_JOB_STATUS_URL = "/api/v1/boqs/jobs/{job_id}"


async def _enforce_guest_rate_limit(http_request: Request, bucket: str) -> None:
    """Throttle anonymous BOQ uploads by client IP.

    Fails open when Redis is unavailable (matches the shared rate-limit helper),
    so a Redis outage never blocks legitimate guest uploads.
    """
    client_ip = http_request.client.host if http_request.client else "unknown"
    if not await rate_limit(_GUEST_BOQ_RATE_LIMIT, _GUEST_BOQ_RATE_WINDOW, bucket, client_ip):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many BOQ requests. Please wait a minute and try again.",
        )


# BOQ bills can be large (full QS workbooks); enforce the platform cap while
# streaming the body to a spooled temp file instead of reading it all at once.
_UPLOAD_CHUNK_SIZE = 1024 * 1024


async def _stream_upload_to_spool(
    file: UploadFile, max_bytes: int
) -> tempfile.SpooledTemporaryFile:
    """Copy an upload into a spooled temp file, enforcing `max_bytes` as we go.

    Streaming keeps a big bill off the event-loop heap for the size check; the
    spool rolls over to disk once it outgrows its in-memory threshold.
    """
    spool = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    total = 0
    while True:
        chunk = await file.read(_UPLOAD_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            spool.close()
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"File size exceeds the {max_bytes // (1024 * 1024)}MB limit.",
            )
        spool.write(chunk)
    spool.seek(0)
    return spool


async def _read_upload_checked(file: UploadFile, max_bytes: int) -> bytes:
    """Stream an upload to a spool, verify its content, and return its bytes.

    Shared by the two drawing endpoints, which need the whole file in memory for
    the AI call anyway: the spool enforces `max_bytes` *while* the body arrives
    (a raw `await file.read()` buffers whatever the client sends before the size
    check runs - an unauthenticated caller could exhaust the heap), and
    `inspect_upload` re-reads the same bytes to catch a mislabelled file.

    Raises HTTPException for both a rejected content check and an oversize file.
    """
    spool = await _stream_upload_to_spool(file, max_bytes)
    try:
        spool.filename = file.filename
        reason = inspect_upload(spool, file.filename)
        if reason:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=reason,
            )
        return spool.read()
    finally:
        # The bytes are in hand; release the temp file immediately instead of
        # waiting for the request to finish.
        spool.close()


### Analyze uploaded drawing (no token cost, anonymous allowed)
@router.post("/analyze-drawing", response_model=DrawingAnalysisResponse)
async def analyze_drawing(
    file: UploadFile = File(...),
    current_user: Optional[dict] = Depends(get_optional_user),
):

    """
    Upload a drawing file (PDF or image) for AI analysis.
    Returns extracted geometry, drawing quality assessment, and confidence score.
    No token cost - free to use.
    """
    # Validate MIME type
    if file.content_type not in _ACCEPTED_MIMES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Unsupported file type: {file.content_type}. "
                f"Accepted: PDF, JPEG, PNG, WebP, TIFF. "
                f"CAD files (.dwg/.dxf) are NOT accepted."
            )
        )

    # Read file content
    content = await _read_upload_checked(file, settings.MAX_UPLOAD_SIZE)

    # Run Gemini Vision analysis
    ai_service = AIService()
    metadata = {
        "file_name": file.filename or "uploaded_drawing",
        "file_type": file.content_type or "image/png",
        "file_size_bytes": len(content),
    }
    analysis = await ai_service.analyze_document(
        file_content=content,
        file_type=file.filename or "drawing.png",
        extracted_metadata=metadata,
    )

    if not analysis.get("processed"):
        errors = analysis.get("processingErrors", ["AI analysis failed"])
        return DrawingAnalysisResponse(
            success=False,
            error="; ".join(errors),
            notes=["AI analysis could not extract building data from this drawing. Please enter dimensions manually."],
            upload_guidance=DRAWING_UPLOAD_GUIDANCE,
        )

    # Map AI response to DrawingAnalysisResponse
    rooms = analysis.get("rooms", [])
    elements = analysis.get("detectedElements", [])
    materials = analysis.get("detectedMaterials", [])

    # Determine drawing type from detected elements
    has_structural = any(
        e.get("elementType") in ("column", "beam", "foundation", "slab")
        for e in elements
    )
    has_sections = any(
        e.get("elementType") in ("external_wall", "internal_wall")
        for e in elements
    )
    if has_structural and has_sections:
        drawing_type = "complete_set"
    elif has_sections:
        drawing_type = "floor_and_sections"
    else:
        drawing_type = "floor_plan_only"

    # Compute confidence from AI response
    room_confidences = [r.get("confidence", 0.5) for r in rooms if "confidence" in r]
    element_confidences = [e.get("confidence", 0.5) for e in elements if "confidence" in e]
    all_confidences = room_confidences + element_confidences
    avg_confidence = sum(all_confidences) / len(all_confidences) if all_confidences else 0.5

    drawing_quality = DrawingQuality(
        drawing_format="pdf" if file.content_type == "application/pdf" else "image",
        drawing_type=drawing_type,
        image_quality_score=avg_confidence,
        has_dimensions=any("dimension" in str(e).lower() for e in elements),
        has_scale_bar=False,
        has_room_labels=len(rooms) > 0,
        has_structural_elements=has_structural,
        ocr_dimension_count=0,
        extracted_dimensions=[],
        notes=[
            f"AI extracted {len(rooms)} rooms, {len(elements)} elements, {len(materials)} materials.",
            f"Drawing classified as: {drawing_type}.",
        ],
        accuracy_caps={
            "geometry": min(0.95, avg_confidence + 0.1),
            "specification": min(0.85, avg_confidence),
            "pricing": min(0.75, avg_confidence - 0.1),
            "completeness": min(0.90, avg_confidence + 0.05),
        },
    )

    # Build extracted geometry
    extracted_rooms = [
        {
            "name": r.get("roomName", f"Room {i+1}"),
            "area_m2": r.get("area") or 0,
            "perimeter_m": r.get("perimeter") or 0,
            "is_wet_area": r.get("roomType", "").lower() in ("bathroom", "toilet", "kitchen", "shower", "laundry"),
        }
        for i, r in enumerate(rooms)
    ]

    extracted_geometry = {
        "source": "gemini_vision",
        "format": "pdf" if file.content_type == "application/pdf" else "image",
        "file_name": file.filename,
        "file_size_bytes": len(content),
        "rooms": extracted_rooms,
        "floor_area_m2": sum(r.get("area") or 0 for r in rooms),
        "elements": elements,
        "materials": materials,
    }

    return DrawingAnalysisResponse(
        success=True,
        drawing_quality=drawing_quality,
        extracted_geometry=extracted_geometry,
        confidence=avg_confidence,
        notes=drawing_quality.notes,
        upload_guidance=DRAWING_UPLOAD_GUIDANCE,
        upgrade_prompt=(
            None if file.content_type == "application/pdf" else
            "For better accuracy, upload a PDF drawing set instead of an image. "
            "PDFs preserve vector dimensions and allow structural element detection."
        ),
    )


### Generate BOQ from drawing (automatic pipeline: analyze → map → generate)
@router.post("/generate-from-drawing", status_code=status.HTTP_201_CREATED)
async def generate_boq_from_drawing(
    http_request: Request,
    file: UploadFile = File(...),
    current_user: Optional[User] = Depends(get_optional_user),
    db = Depends(get_mongodb),
    pg_db: AsyncSession = Depends(get_db),
):
    """
    Upload a drawing → Gemini Vision extraction → DrawingToBOQMapper →
    full BOQ generation in one call.
    When drawing confidence is low, returns a targeted-manual-input fallback
    with the extracted geometry pre-filled so the user only confirms dimensions.

    Signed-in users: full BOQ, priced per drawing page and saved to DB.
    Anonymous users: free truncated preview (no persistence) that requires signup.
    """
    if current_user is None:
        await _enforce_guest_rate_limit(http_request, "boq-drawing")

    # Validate MIME type + size (mirror analyze_drawing)
    if file.content_type not in _ACCEPTED_MIMES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Unsupported file type: {file.content_type}. "
                f"Accepted: PDF, JPEG, PNG, WebP, TIFF. "
                f"CAD files (.dwg/.dxf) are NOT accepted."
            )
        )
    content = await _read_upload_checked(file, settings.MAX_UPLOAD_SIZE)

    # ── 1. Analyze drawing (free, matches /analyze-drawing behavior) ──
    ai_service = AIService()
    metadata = {
        "file_name": file.filename or "uploaded_drawing",
        "file_type": file.content_type or "image/png",
        "file_size_bytes": len(content),
    }
    analysis = await ai_service.analyze_document(
        file_content=content,
        file_type=file.filename or "drawing.png",
        extracted_metadata=metadata,
    )

    if not analysis.get("processed"):
        errors = analysis.get("processingErrors", ["AI analysis failed"])
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": "AI analysis could not extract building data from this drawing.",
                "fallback": "manual",
                "notes": ["Please enter dimensions manually."],
                "errors": errors,
            },
        )

    # Build extracted geometry (same shape as /analyze-drawing)
    rooms = analysis.get("rooms", [])
    elements = analysis.get("detectedElements", [])
    materials = analysis.get("detectedMaterials", [])
    extracted_geometry = {
        "source": "gemini_vision",
        "format": "pdf" if file.content_type == "application/pdf" else "image",
        "file_name": file.filename,
        "file_size_bytes": len(content),
        "rooms": [
            {
                "name": r.get("roomName", f"Room {i+1}"),
                "area_m2": r.get("area") or 0,
                "perimeter_m": r.get("perimeter") or 0,
            }
            for i, r in enumerate(rooms)
        ],
        "floor_area_m2": sum(r.get("area") or 0 for r in rooms),
        "elements": elements,
        "materials": materials,
    }
    has_structural = any(
        e.get("elementType") in ("column", "beam", "foundation", "slab")
        for e in elements
    )
    has_sections = any(
        e.get("elementType") in ("external_wall", "internal_wall")
        for e in elements
    )
    drawing_type = (
        "complete_set" if (has_structural and has_sections)
        else "floor_and_sections" if has_sections
        else "floor_plan_only"
    )

    room_confidences = [r.get("confidence", 0.5) for r in rooms if "confidence" in r]
    element_confidences = [e.get("confidence", 0.5) for e in elements if "confidence" in e]
    all_confidences = room_confidences + element_confidences
    avg_confidence = sum(all_confidences) / len(all_confidences) if all_confidences else 0.5

    from app.services.drawing_to_boq_mapper import DrawingToBOQMapper
    mapper = DrawingToBOQMapper()
    mapped = mapper.map(
        extracted_geometry=extracted_geometry,
        drawing_quality=None,
        project_meta={"city": "Abuja", "project_title": file.filename or "Drawing BOQ"},
    )

    # ── 2. Targeted manual fallback when confidence too low / no geometry ──
    if mapped["needs_manual_fallback"] or avg_confidence < 0.4:
        return {
            "success": True,
            "path": "targeted_manual",
            "drawing_type": drawing_type,
            "confidence": round(min(avg_confidence, mapped.get("confidence", avg_confidence)), 2),
            "extracted_geometry": extracted_geometry,
            "geometry_warnings": mapped.get("geometry_warnings") or [],
            "fallback_reason": mapped.get("fallback_reason") or (
                "Drawing confidence is low. Review extracted dimensions, "
                "then call /generate-from-params with pre-filled data."
            ),
        }

    # ── 3. Generate (registered: priced charge + persistence; guest: free teaser) ──
    if current_user is not None:
        pages = service_charges.count_document_pages(content, file.filename or "drawing.pdf")
        has_tokens, charge = await service_charges.charge(
            pg_db,
            str(current_user.id),
            "boq_generate_drawing",
            pages=pages,
            description=f"BOQ from drawing: {file.filename} ({pages} page(s))",
        )
        if not has_tokens:
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail=service_charges.insufficient_detail(charge),
            )

    boq_generator = BOQGenerator(db, pg_db=pg_db)
    boq = await boq_generator.generate_from_parameters(
        request=mapped["request"],
        user_id=str(current_user.id) if current_user else "anonymous",
    )
    boq["drawing_analysis"] = {
        "drawing_type": drawing_type,
        # The vision model's self-reported confidence is capped by the geometry
        # check: an implausible area can no longer be reported as "90% sure".
        "confidence": round(min(avg_confidence, mapped.get("confidence", avg_confidence)), 2),
        "extracted_geometry": extracted_geometry,
        "geometry_warnings": mapped.get("geometry_warnings") or [],
        "raw_area_m2": mapped.get("raw_area_m2"),
        "gross_area_m2": mapped.get("gross_area_m2"),
        "area_uplift_pct": mapped.get("area_uplift_pct"),
    }

    # Anonymous callers stop here - truncated preview, nothing persisted.
    if current_user is None:
        return _truncate_boq_for_guest(boq)

    # Save to MongoDB (mirror generate-from-params)
    # `is not None`, not truthiness: a pymongo Database raises NotImplementedError
    # when coerced to bool, which killed the request after vision work finished.
    if db is not None:
        from datetime import datetime as _dt
        now = _dt.utcnow()
        boq_doc = {
            "projectId": request_title(boq, file.filename),
            "boqNumber": f"BOQ-{now.strftime('%Y%m%d%H%M%S')}",
            "title": request_title(boq, file.filename),
            "status": "generated",
            "version": 1,
            "generationMethod": "drawing",
            "createdBy": str(current_user.id),
            "boqData": boq,
            "createdAt": now,
            "updatedAt": now,
        }
        result = await db["boqs"].insert_one(boq_doc)
        boq["_id"] = str(result.inserted_id)

    return boq


def request_title(boq: Dict[str, Any], fallback: str) -> str:
    """Resolve the BOQ project title for persistence."""
    pi = boq.get("project_info") or {}
    return pi.get("project_title") or fallback or "Drawing BOQ"


### Generate BOQ from building parameters

@router.post("/generate-from-params", status_code=status.HTTP_201_CREATED)
async def generate_boq_from_params(
    request: BOQGenerationRequest,
    current_user: User = Depends(get_current_user),
    db = Depends(get_mongodb),
    pg_db: AsyncSession = Depends(get_db),
):
    """
    Generate a complete BOQ from building parameters.
    Uses MITM enrichment + AI/template generation + price enrichment.
    Deducts tokens from user balance.
    """
    # Charge the admin-set price before the (expensive) generation runs.
    # A parameter BOQ is one billable page; drawing-derived parameters count as
    # one drawing page because the upload was already analysed.
    action_type = "boq_generate_drawing" if request.drawing_extracted_data else "boq_generate_manual"
    has_tokens, charge = await service_charges.charge(
        pg_db,
        str(current_user.id),
        action_type,
        pages=1,
        description=f"BOQ generation: {request.project_info.project_title}",
    )
    if not has_tokens:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail=service_charges.insufficient_detail(charge),
        )

    boq_generator = BOQGenerator(db)
    boq = await boq_generator.generate_from_parameters(
        request=request,
        user_id=str(current_user.id)
    )
    
    # Save to MongoDB if available (`is not None`: a pymongo Database is never
    # safely truthiness-tested - it raises NotImplementedError.)
    if db is not None:
        now = datetime.utcnow()
        boq_doc = {
            "projectId": request.project_info.project_title,
            "boqNumber": f"BOQ-{now.strftime('%Y%m%d%H%M%S')}",
            "title": request.project_info.project_title,
            "status": "generated",
            "version": 1,
            "generationMethod": "parameters",
            "createdBy": str(current_user.id),
            "boqData": boq,
            "createdAt": now,
            "updatedAt": now,
        }
        result = await db["boqs"].insert_one(boq_doc)
        boq["_id"] = str(result.inserted_id)
    
    return boq


### Public Preview (no auth required - truncated response)
@router.post("/public-preview")
async def public_preview(
    request: BOQGenerationRequest,
    db = Depends(get_mongodb),
):
    """
    Anonymous preview - generates a truncated BOQ with masked totals.
    No auth required, no token cost, no save to DB.
    Returns enough data to convince users to sign up.
    """
    boq_generator = BOQGenerator(db)
    full = await boq_generator.generate_from_parameters(
        request=request,
        user_id="anonymous"
    )
    return _truncate_boq_for_guest(full)


def _mask_amount(amount: float) -> float:
    """Return a masked version - e.g. 5,234,000 → 5,000,000"""
    if amount < 1000:
        return amount
    s = str(int(round(amount)))
    # Keep first digit, replace rest with zeros
    masked = s[0] + "0" * (len(s) - 1)
    return float(masked)


# Money mentioned inside a message (e.g. a warning that two summaries disagree).
_AMOUNT_IN_TEXT_RE = re.compile(r"\d[\d,]{4,}(?:\.\d+)?")


def _redact_amounts(text: str) -> str:
    """Replace money figures inside prose so a warning cannot leak a total."""
    return _AMOUNT_IN_TEXT_RE.sub("•••", text or "")


def _mask_stated(stated: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Mask the document's stated money figures while keeping its structure."""
    masked = dict(stated or {})
    for key in ("sub_total", "vat", "total_contract_sum", "contingency"):
        if masked.get(key) is not None:
            masked[key] = _mask_amount(float(masked[key] or 0))
    if masked.get("element_totals"):
        masked["element_totals"] = {
            name: _mask_amount(float(value or 0))
            for name, value in masked["element_totals"].items()
        }
    if masked.get("bills"):
        masked["bills"] = {
            name: _mask_amount(float(value or 0)) for name, value in masked["bills"].items()
        }
    if masked.get("summaries"):
        # Each entry nests its own bill totals, so rebuild it rather than only
        # nulling the headline figures.
        masked["summaries"] = [
            {
                "sheet": summary.get("sheet"),
                "vat_rate": summary.get("vat_rate"),
                "sub_total": None,
                "vat": None,
                "contingency": None,
                "total_contract_sum": None,
                "bills": {
                    name: _mask_amount(float(value or 0))
                    for name, value in (summary.get("bills") or {}).items()
                },
            }
            for summary in masked["summaries"]
        ]
    return masked


# ── Guest (anonymous) preview limits ─────────────────────────────────────────
# Anonymous callers get a genuine teaser only: a few rows plus masked money
# totals. The full BOQ/analysis is never serialised to an unauthenticated
# request, so the sign-up wall cannot be bypassed by reading the response (or
# anything the client mirrors into localStorage).
_GUEST_ITEM_LIMIT = 3
_GUEST_DISCREPANCY_LIMIT = 2


def _locked_item_stub(hidden_count: int) -> Dict[str, Any]:
    """Placeholder row telling a guest how many items are hidden."""
    suffix = f" ({hidden_count} more)" if hidden_count else ""
    return {
        "item_code": "...",
        "description": f"Sign up to see all items{suffix}",
        "unit": "",
        "quantity": 0,
        "rate": 0,
        "amount": 0,
        "confidence": 0,
        "estimated": True,
    }


def _truncate_boq_for_guest(full: Dict[str, Any]) -> Dict[str, Any]:
    """Truncate a generated BOQ for anonymous callers (see _GUEST_ITEM_LIMIT)."""
    guest_elements = full.get("elements") or []
    elements_total = len(guest_elements)
    items_total = sum(len(el.get("items") or []) for el in guest_elements)
    items_shown = 0
    unpriced_items = 0
    teaser_item = None
    visible_priced = False

    if "elements" in full:
        for el in guest_elements:
            items = el.get("items") or []
            unpriced_items += sum(
                1
                for i in items
                if i.get("price_status") == "unavailable"
                or (not i.get("adjusted_rate") and not i.get("rate"))
            )
            # Note the first priced line (and whether any visible line is
            # priced) before truncation drops the rest of the element.
            for idx, candidate in enumerate(items):
                if not (candidate.get("adjusted_rate") or candidate.get("rate")):
                    continue
                if teaser_item is None:
                    teaser_item = candidate
                if idx < _GUEST_ITEM_LIMIT:
                    visible_priced = True
            if len(items) > _GUEST_ITEM_LIMIT:
                hidden = len(items) - _GUEST_ITEM_LIMIT
                el["items"] = items[:_GUEST_ITEM_LIMIT] + [_locked_item_stub(hidden)]
            items_shown += min(len(items), _GUEST_ITEM_LIMIT)
            # An element total is a real money figure too - mask it, otherwise
            # the exact bill is readable straight from the response body.
            if el.get("element_total") is not None:
                el["element_total"] = _mask_amount(float(el["element_total"] or 0))
            el.pop("cost_percentage_of_total", None)

    # Mask summary totals. Everything derived from the bill is masked, not just
    # the headline figures: contingency, VAT and cost/m² recover the same sum.
    if "summary" in full:
        summary = full["summary"]
        for key in (
            "sub_total",
            "contingency",
            "contingency_amount",
            "vat",
            "vat_amount",
            "overheads_profit",
            "total_contract_sum",
            "total_low",
            "total_expected",
            "total_high",
            "cost_per_m2",
        ):
            if summary.get(key) is not None:
                summary[key] = _mask_amount(float(summary[key] or 0))
        scenarios = summary.get("cost_scenarios")
        if isinstance(scenarios, dict):
            summary["cost_scenarios"] = {
                key: _mask_amount(float(value or 0)) for key, value in scenarios.items()
            }

    # Teaser: when every visible line is unpriced, the guest sees only "price on
    # request" rows, which reads as a broken bill. Surface the first priced line.
    visible_items = [
        it for el in guest_elements for it in (el.get("items") or [])[:_GUEST_ITEM_LIMIT]
    ]
    if visible_items and not visible_priced and teaser_item is not None:
        head = guest_elements[0].get("items") or []
        stubs = [it for it in head if it.get("item_code") == "..."]
        body = [it for it in head if it.get("item_code") != "..."]
        guest_elements[0]["items"] = ([teaser_item] + body[:-1] if body else [teaser_item]) + stubs
        items_shown = min(items_total, _GUEST_ITEM_LIMIT * elements_total)

    full["guest_preview"] = {
        "masked": True,
        "elements_total": elements_total,
        "items_total": items_total,
        "items_shown": items_shown,
        "unpriced_items": unpriced_items,
    }
    full["requires_signup"] = True
    full["_id"] = None
    return full


async def _resolve_rate_city(pg_db, current_user) -> str:
    """City whose market rates a BOQ should be checked against.

    Nigerian material prices vary by state, so a signed-in caller's default
    delivery address is the best available signal. Falls back to Abuja, which is
    the rate default used across the app.
    """
    if current_user is None or pg_db is None:
        return "Abuja"
    try:
        from sqlalchemy import select

        from app.models.address import CustomerAddress

        result = await pg_db.execute(
            select(CustomerAddress.city)
            .where(CustomerAddress.user_id == current_user.id)
            .order_by(CustomerAddress.is_default.desc())
            .limit(1)
        )
        city = result.scalar_one_or_none()
        return city or "Abuja"
    except Exception as exc:  # non-fatal: verification still runs at Abuja rates
        logger.warning("Could not resolve rate city for BOQ verification: %s", exc)
        return "Abuja"


def _mask_verification_for_guest(result: Dict[str, Any]) -> Dict[str, Any]:
    """Mask an uploaded-BOQ verification result for anonymous callers.

    Keeps a couple of verified lines and discrepancies as a teaser, masks the
    quoted total and never returns a stored BOQ id. Every list that can carry
    the full bill must be trimmed here - including the per-element breakdown,
    which would otherwise hand a guest the whole verified BOQ.
    """
    parsed = result.get("parsed_boq") or {}
    items = parsed.get("items") or []
    if len(items) > _GUEST_ITEM_LIMIT:
        hidden = len(items) - _GUEST_ITEM_LIMIT
        parsed["items"] = items[:_GUEST_ITEM_LIMIT] + [_locked_item_stub(hidden)]
    if parsed.get("total_quoted") is not None:
        parsed["total_quoted"] = _mask_amount(float(parsed["total_quoted"] or 0))
    parsed["stated"] = _mask_stated(parsed.get("stated"))
    parsed["warnings"] = [_redact_amounts(w) for w in (parsed.get("warnings") or [])]
    elements = parsed.get("elements") or []
    if elements:
        parsed["elements"] = [
            {
                "element_name": element.get("element_name"),
                "item_count": element.get("item_count"),
                "element_total": _mask_amount(float(element.get("element_total") or 0)),
                "items": [],
            }
            for element in elements
        ]
    result["parsed_boq"] = parsed

    analysis = result.get("analysis") or {}
    verified = analysis.get("verified_items") or []
    discrepancies = analysis.get("discrepancies") or []
    analysis["verified_items"] = verified[:_GUEST_ITEM_LIMIT]
    analysis["discrepancies"] = discrepancies[:_GUEST_DISCREPANCY_LIMIT]
    analysis["hidden_items"] = max(len(verified) - _GUEST_ITEM_LIMIT, 0)
    analysis["stated"] = _mask_stated(analysis.get("stated"))
    analysis["warnings"] = [_redact_amounts(w) for w in (analysis.get("warnings") or [])]
    # The element breakdown repeats the whole bill; mask its figures too.
    analysis["elements"] = [
        {
            "element_name": element.get("element_name"),
            "item_count": element.get("item_count"),
            "computed_total": _mask_amount(float(element.get("computed_total") or 0)),
            "stated_total": _mask_amount(float(element.get("stated_total") or 0)),
            "difference": None,
        }
        for element in (analysis.get("elements") or [])
    ]
    for key in ("original_total", "adjusted_total", "net_variance"):
        if analysis.get(key) is not None:
            analysis[key] = _mask_amount(float(analysis[key] or 0))
    analysis["flagged_items"] = (analysis.get("flagged_items") or [])[:_GUEST_DISCREPANCY_LIMIT]
    # The audit trail repeats the whole bill (every description, quantity and
    # rate) and its source URLs. It is a paid-detail artefact, so it is removed
    # entirely for anonymous callers.
    analysis.pop("audit", None)
    result.pop("audit", None)
    result["analysis"] = analysis

    # The arithmetic report restates every element total and the contract sum.
    arithmetic = result.get("arithmetic") or analysis.get("arithmetic")
    if arithmetic:
        masked_arithmetic = {
            **arithmetic,
            "elements": [
                {
                    **element,
                    "computed_total": _mask_amount(float(element.get("computed_total") or 0)),
                    "stated_total": _mask_amount(float(element.get("stated_total") or 0)),
                    "difference": None,
                }
                for element in (arithmetic.get("elements") or [])
            ],
            "items_total": _mask_amount(float(arithmetic.get("items_total") or 0)),
            "stated_elements_total": _mask_amount(float(arithmetic.get("stated_elements_total") or 0)),
            "items_total_difference": None,
            "vat": {
                **(arithmetic.get("vat") or {}),
                "stated": _mask_amount(float((arithmetic.get("vat") or {}).get("stated") or 0)),
                "expected": _mask_amount(float((arithmetic.get("vat") or {}).get("expected") or 0)),
            },
            "contract_sum": {
                **(arithmetic.get("contract_sum") or {}),
                "stated": _mask_amount(float((arithmetic.get("contract_sum") or {}).get("stated") or 0)),
                "expected": _mask_amount(float((arithmetic.get("contract_sum") or {}).get("expected") or 0)),
            },
            # Finding messages spell out the real element totals, and each summary
            # entry carries the stated contract figures - neither may reach a guest.
            "findings": [
                {
                    "scope": finding.get("scope"),
                    "difference": None,
                    "message": (
                        f"{finding.get('scope')}: this element's line items do not add up "
                        "to its stated total."
                    ),
                }
                for finding in (arithmetic.get("findings") or [])
            ],
            "summaries": [
                {"sheet": summary.get("sheet")}
                for summary in (arithmetic.get("summaries") or [])
            ],
        }
        result["arithmetic"] = masked_arithmetic
        analysis["arithmetic"] = masked_arithmetic

    result["boq_id"] = ""
    result["requires_signup"] = True
    return result



### MITM Preview (no token cost, anonymous allowed)
@router.post("/mitm-preview")

async def mitm_preview(
    request: BOQGenerationRequest,
    current_user: Optional[dict] = Depends(get_optional_user),
):
    """
    Preview MITM analysis without generating a full BOQ.
    Shows flags, assumptions, and estimated confidence.
    No token cost.
    """
    engine = MITMEngine()
    preview = engine.preview(request)
    return preview


### Upload a BOQ Excel/CSV file for verification
@router.post("/upload", status_code=status.HTTP_201_CREATED)
async def upload_boq(
    http_request: Request,
    file: UploadFile = File(...),
    current_user: Optional[User] = Depends(get_optional_user),
    db = Depends(get_mongodb),
    pg_db: AsyncSession = Depends(get_db),
):
    """Upload an existing BOQ file (Excel/Word/PDF/CSV) for verification and analysis.

    Signed-in users get the full itemised analysis, stored under their account.
    Anonymous users get a masked teaser (a few lines, masked total, no storage).
    """
    if current_user is None:
        await _enforce_guest_rate_limit(http_request, "boq-verify")

    allowed_extensions = _BOQ_UPLOAD_EXTENSIONS
    file_ext = '.' + file.filename.split('.')[-1].lower() if file.filename else ''
    
    if file_ext not in allowed_extensions:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File type not supported. Allowed: {', '.join(allowed_extensions)}"
        )
    
    # Stream straight to a spooled temp file (never hold the whole bill in memory
    # just to size it) and hand that to the generator.
    spool = await _stream_upload_to_spool(file, settings.MAX_UPLOAD_SIZE)
    spool.filename = file.filename

    # The extension and the declared MIME type are client-supplied; check the
    # bytes themselves before a parser inflates them (zip bomb / mislabelled file).
    rejection = inspect_upload(spool, file.filename)
    if rejection:
        spool.close()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=rejection,
        )

    # Rates vary by state (Nigerian material prices move by market and LGA), so
    # compare against the caller's own city when we know it.
    rate_city = await _resolve_rate_city(pg_db, current_user)

    # Guests: verify against DB market rates but persist nothing, then mask the
    # response so the full analysis stays behind the sign-up wall.
    if current_user is None:
        guest_generator = BOQGenerator(db=None, pg_db=pg_db)
        guest_result = await guest_generator.upload_and_verify(
            file=spool,
            uploaded_by="anonymous",
            city=rate_city,
        )
        return _mask_verification_for_guest(guest_result)

    # Bill the verification before the bill is parsed and re-priced. Page
    # counting reads the upload itself and restores its position for the parser.
    pages = service_charges.count_document_pages(spool, file.filename)
    has_tokens, charge = await service_charges.charge(
        pg_db,
        str(current_user.id),
        "boq_verify",
        pages=pages,
        description=f"BOQ verification: {file.filename} ({pages} page(s))",
    )
    if not has_tokens:
        spool.close()
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail=service_charges.insufficient_detail(charge),
        )

    boq_generator = BOQGenerator(db)
    result = await boq_generator.upload_and_verify(
        file=spool,
        uploaded_by=str(current_user.id),
        city=rate_city,
    )
    
    return result


# ── Background (queued) verification ─────────────────────────────────────────

async def _broker_reachable() -> bool:
    """Cheap, bounded check that the Celery broker is accepting connections.

    Without it a dead broker does not fail fast: `apply_async` blocks the request
    while the transport retries the connection. A one-second TCP probe keeps the
    inline fallback - and therefore the caller's latency - predictable.
    """
    broker = settings.CELERY_BROKER_URL or settings.REDIS_URL
    host = urlparse(broker).hostname
    port = urlparse(broker).port or 6379
    if not host:
        return False
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=1.0)
        writer.close()
        return True
    except Exception:  # refused, timeout, bad host -> no queue available
        return False


async def _dispatch_verify_job(
    job_id: str,
    path: str,
    filename: str,
    city: str,
    user_id: str,
    charged_tokens: float = 0.0,
) -> bool:
    """Hand a verify job to the Celery `boq` queue; False when none is reachable.

    `retry=False` keeps a rejected publish a fast, catchable error instead of a
    long publish retry - the caller then runs the job inline, so a
    single-process environment still works. `charged_tokens` travels with the
    job so a failure can refund exactly what queueing debited.
    """
    if not await _broker_reachable():
        logger.info(f"No reachable Celery broker for BOQ job {job_id}; running inline")
        return False
    try:
        from app.tasks.boq_generation_tasks import verify_boq_task

        verify_boq_task.apply_async(
            args=[job_id, path, filename, city, user_id, charged_tokens],
            queue="boq",
            retry=False,
        )
        return True
    except Exception as exc:  # broker/worker down -> caller runs it here
        logger.warning(f"Could not queue BOQ job {job_id}, running inline: {exc}")
        return False


def _boq_job_payload(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Public shape of a background job (never leaks the uploaded temp path)."""
    job_id = str(doc["_id"])
    return {
        "job_id": job_id,
        "status": doc.get("status"),
        "filename": doc.get("filename"),
        "city": doc.get("city"),
        "createdAt": doc.get("createdAt"),
        "updatedAt": doc.get("updatedAt"),
        "error": doc.get("error"),
        "result": doc.get("result"),
        "status_url": _BOQ_JOB_STATUS_URL.format(job_id=job_id),
    }


### Upload a bill for background verification (large files)
@router.post("/verify/async")
async def upload_boq_async(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db = Depends(get_mongodb),
    pg_db: AsyncSession = Depends(get_db),
):
    """Queue a bill for verification and return a pollable job.

    `POST /boqs/upload` stays the default (one round trip for a normal bill);
    this path exists so a very large workbook does not hold a request - and its
    client connection - open for minutes while it is parsed and re-priced. Poll
    `GET /boqs/jobs/{job_id}` until `status` is `succeeded` or `failed`.
    """
    from bson import ObjectId

    file_ext = '.' + file.filename.split('.')[-1].lower() if file.filename else ''
    if file_ext not in _BOQ_UPLOAD_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File type not supported. Allowed: {', '.join(_BOQ_UPLOAD_EXTENSIONS)}"
        )

    # Same 100 MB cap and streaming size check as the synchronous path, then the
    # spool is copied into a named temp file because the worker runs in a
    # separate process and cannot inherit the request's handle.
    spool = await _stream_upload_to_spool(file, settings.MAX_UPLOAD_SIZE)
    # Same content check as the synchronous path, before the (untrusted) bytes
    # are written somewhere the worker will read them from.
    rejection = inspect_upload(spool, file.filename)
    if rejection:
        spool.close()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=rejection,
        )
    # Price the bill from its own page count before the upload is copied, then
    # charge before the job is queued. A failed job refunds this exact amount
    # (see `run_verify_job`), so a broker/parser failure never costs the caller.
    pages = service_charges.count_document_pages(spool, file.filename)

    handle, path = tempfile.mkstemp(prefix="boq-job-", suffix=file_ext)
    try:
        with os.fdopen(handle, "wb") as target:
            shutil.copyfileobj(spool, target)
    except Exception:
        try:
            os.remove(path)
        except OSError:
            pass
        raise
    finally:
        spool.close()

    city = await _resolve_rate_city(pg_db, current_user)

    has_tokens, charge = await service_charges.charge(
        pg_db,
        str(current_user.id),
        "boq_verify",
        pages=pages,
        description=f"BOQ verification job: {file.filename} ({pages} page(s))",
    )
    if not has_tokens:
        try:
            os.remove(path)
        except OSError:
            pass
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail=service_charges.insufficient_detail(charge),
        )
    charged_tokens = charge["tokens"]

    jobs = db[_BOQ_JOB_COLLECTION]
    now = datetime.utcnow()
    job_id = str((await jobs.insert_one({
        "userId": str(current_user.id),
        "filename": file.filename,
        "city": city,
        "status": "queued",
        "createdAt": now,
        "updatedAt": now,
        "error": None,
        "result": None,
    })).inserted_id)

    if not await _dispatch_verify_job(
        job_id, path, file.filename, city, str(current_user.id), charged_tokens
    ):
        # No worker/broker (single-process dev): run it here so the endpoint is
        # never a dead end. Status still flows through the job document, so the
        # client's polling code is identical either way.
        from app.tasks.boq_generation_tasks import run_verify_job

        await run_verify_job(
            db, job_id, path, file.filename, city, str(current_user.id), charged_tokens
        )

    return _boq_job_payload(await jobs.find_one({"_id": ObjectId(job_id)}))


### Poll a background verification job
@router.get("/jobs/{job_id}")
async def get_boq_job(
    job_id: str,
    current_user: User = Depends(get_current_user),
    db = Depends(get_mongodb),
):
    """Status (and result) of a job queued by `POST /boqs/verify/async`."""
    from bson import ObjectId

    if not ObjectId.is_valid(job_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")

    doc = await db[_BOQ_JOB_COLLECTION].find_one({"_id": ObjectId(job_id)})
    if not doc or str(doc.get("userId")) != str(current_user.id):
        # Somebody else's job is reported as missing, never as forbidden.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")

    return _boq_job_payload(doc)


### Get BOQ by ID (falls back to an uploaded-for-verification bill)
@router.get("/{boq_id}")
async def get_boq(
    boq_id: str,
    current_user: User = Depends(get_current_user),
    db = Depends(get_mongodb)
):
    from bson import ObjectId

    boq_repo = BOQRepository(db)
    boq = await boq_repo.get_by_id(boq_id)

    if not boq and ObjectId.is_valid(boq_id):
        # Bills uploaded for verification live in their own collection; return
        # them raw so the preview/report can render the parsed items.
        doc = await db["boq_verifications"].find_one({"_id": ObjectId(boq_id)})
        if doc:
            # An upload is private to the account that uploaded it. Legacy rows
            # saved before ownership was recorded stay readable (no owner).
            owner = doc.get("uploadedBy")
            if owner and str(owner) != str(current_user.id):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Not your BOQ",
                )
            doc["_id"] = str(doc["_id"])
            doc["title"] = doc.get("filename") or "Uploaded BOQ"
            doc["source"] = "verification"
            return doc

    if not boq:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="BOQ not found"
        )

    return boq


### List all BOQs for the current user (root list)
@router.get("/", response_model=List[Dict[str, Any]])
async def list_boqs(
    status: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db = Depends(get_mongodb)
):
    """List all BOQs for the current user, with optional status filter."""
    boq_repo = BOQRepository(db)
    boqs = await boq_repo.list_by_user(
        user_id=str(current_user.id),
        status=status,
        skip=(page - 1) * page_size,
        limit=page_size
    )
    return boqs


### List all BOQs for a project
@router.get("/project/{project_id}", response_model=BOQListResponse)
async def list_project_boqs(
    project_id: str,
    page: int = 1,
    page_size: int = 20,
    current_user: User = Depends(get_current_user),
    db = Depends(get_mongodb)
):
    boq_repo = BOQRepository(db)
    boqs = await boq_repo.list_by_project(
        project_id=project_id,
        skip=(page - 1) * page_size,
        limit=page_size
    )
    
    total = await boq_repo.count_by_project(project_id)
    
    return {
        "boqs": boqs,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size
    }


### Update BOQ
@router.put("/{boq_id}", response_model=BOQResponse)
async def update_boq(
    boq_id: str,
    boq_update: BOQUpdate,
    current_user: User = Depends(get_current_user),
    db = Depends(get_mongodb)
):
    boq_repo = BOQRepository(db)
    boq = await boq_repo.get_by_id(boq_id)
    
    if not boq:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="BOQ not found"
        )
    
    updated_boq = await boq_repo.update(
        boq_id=boq_id,
        update_data=boq_update.dict(exclude_unset=True)
    )
    
    return updated_boq


### Submit MITM decision (regenerate or save original)
@router.post("/{boq_id}/decision")
async def submit_decision(
    boq_id: str,
    decision: dict,
    current_user: User = Depends(get_current_user),
    db = Depends(get_mongodb)
):
    """Submit a user decision on a BOQ: 'regenerate' or 'save_original'.

    A generated bill only records the decision. An uploaded-for-verification
    bill (see `/upload`) is regenerated for real: 'regenerate' rebuilds a priced
    BOQ as a new version from the verified items and returns it as
    `regenerated_boq`.
    """
    decision_value = decision.get("decision")
    if decision_value not in ["regenerate", "save_original"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Decision must be 'regenerate' or 'save_original'"
        )
    
    boq_generator = BOQGenerator(db)
    result = await boq_generator.handle_decision(
        boq_id=boq_id,
        decision=decision_value,
        user_id=str(current_user.id)
    )
    
    if not result:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="BOQ not found"
        )
    
    return result


### Approve BOQ
@router.post("/{boq_id}/approve")
async def approve_boq(
    boq_id: str,
    current_user: User = Depends(get_current_user),
    db = Depends(get_mongodb)
):
    boq_generator = BOQGenerator(db)
    approved_boq = await boq_generator.approve_boq(
        boq_id=boq_id,
        approved_by=str(current_user.id)
    )
    
    if not approved_boq:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="BOQ not found"
        )
    
    return approved_boq


### Verify quote text against market prices
@router.post("/verify-quote")
async def verify_quote(
    quote_data: dict,
    current_user: User = Depends(get_current_user),
    db = Depends(get_mongodb)
):
    """Verify a quote text against market prices."""
    quote_text = quote_data.get("quote_text", "")
    if not quote_text:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="quote_text is required"
        )
    
    boq_generator = BOQGenerator(db)
    result = await boq_generator.verify_quote_text(
        quote_text=quote_text,
        user_id=str(current_user.id)
    )
    
    return result


### Export BOQ to Word, Excel, PDF, or CSV (streamed file download)
@router.post("/{boq_id}/export/{format}")
async def export_boq(
    boq_id: str,
    format: str,
    current_user: User = Depends(get_current_user),
    db = Depends(get_mongodb),
    pg_db: AsyncSession = Depends(get_db),
):
    """Export a BOQ as a downloadable Word / Excel / PDF / CSV file.

    The file bytes are streamed straight back to the browser, so the download
    works in every environment (no static ``/exports`` mount required).
    """
    # `word` is the user-facing name for the .docx format.
    fmt = "docx" if format == "word" else format
    if fmt not in ("pdf", "excel", "csv", "docx"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Format must be one of: pdf, excel, csv, docx (word)."
        )

    # Render the file FIRST so a missing BOQ / unsupported data never burns the
    # user's token. Tokens are only deducted once we know there is a file to
    # send back.
    boq_generator = BOQGenerator(db)
    export = await boq_generator.export_boq(boq_id=boq_id, format=fmt)
    if export is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="BOQ not found.",
        )

    # Charge the admin-set export price (export_pdf / export_excel / export_docx /
    # export_csv). Exports are flat-priced per format, so the page count is 1.
    has_tokens, charge = await service_charges.charge(
        pg_db,
        str(current_user.id),
        f"export_{fmt}",
        pages=1,
        description=f"Export BOQ {boq_id} to {fmt}",
    )
    if not has_tokens:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail=service_charges.insufficient_detail(charge),
        )

    filename, media_type, content = export
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


### Place order from BOQ items
@router.post("/{boq_id}/place-order", response_model=BOQOrderResponse)
async def place_boq_order(
    boq_id: str,
    order_request: BOQOrderRequest,
    current_user: User = Depends(get_current_user),
    db = Depends(get_mongodb),
    pg_db: AsyncSession = Depends(get_db),
):
    """
    Place an order from selected BOQ items.
    Creates orders + order_items records in PostgreSQL.
    """
    # Verify BOQ exists
    boq_repo = BOQRepository(db)
    boq = await boq_repo.get_by_id(boq_id)
    if not boq:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="BOQ not found"
        )

    if not order_request.items:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one item is required to place an order"
        )

    from sqlalchemy import text

    # Phase 10: idempotency - order_number is derived from the BOQ + user so a
    # retry returns the existing order instead of duplicating it.
    order_number = f"ORD-{boq_id[:8].upper()}-{str(current_user.id)[:8]}"
    existing = await pg_db.execute(
        text("SELECT id, order_number FROM orders WHERE order_number = :on"),
        {"on": order_number},
    )
    existing_row = existing.fetchone()
    if existing_row:
        existing_order = await pg_db.execute(
            text("""
                SELECT id, order_number, status, total_amount, payment_status
                FROM orders WHERE id = :oid
            """),
            {"oid": existing_row[0]},
        )
        row = existing_order.fetchone()
        return BOQOrderResponse(
            success=True,
            order_id=str(row[0]),
            order_number=str(row[1]),
            message="This BOQ has already been ordered - returning the existing order.",
            items_ordered=len(order_request.items),
            total_amount=float(row[3] or 0),
        )

    try:
        # Calculate total
        total_amount = sum(item.quantity * item.rate for item in order_request.items)

        # Create order in PostgreSQL
        order_result = await pg_db.execute(
            text("""
                INSERT INTO orders (
                    order_number, user_id, status, subtotal, total_amount,
                    payment_status, shipping_address, notes
                ) VALUES (
                    :order_number, :user_id, 'pending', :subtotal, :total_amount,
                    'unpaid', :shipping_address, :notes
                )
                RETURNING id, order_number
            """),
            {
                "order_number": order_number,
                "user_id": str(current_user.id),
                "subtotal": total_amount,
                "total_amount": total_amount,
                "shipping_address": order_request.shipping_address or "",
                "notes": order_request.notes or "",
            }
        )
        order_row = order_result.fetchone()
        order_id = str(order_row[0])
        order_number = str(order_row[1])

        # Insert order items
        for item in order_request.items:
            await pg_db.execute(
                text("""
                    INSERT INTO order_items (
                        order_id, product_name, quantity, unit_price, total_price
                    ) VALUES (
                        :order_id, :product_name, :quantity, :unit_price, :total_price
                    )
                """),
                {
                    "order_id": order_id,
                    "product_name": item.description,
                    "quantity": item.quantity,
                    "unit_price": item.rate,
                    "total_price": item.quantity * item.rate,
                }
            )

        await pg_db.commit()

        return BOQOrderResponse(
            success=True,
            order_id=order_id,
            order_number=order_number,
            message=f"Order {order_number} placed successfully",
            items_ordered=len(order_request.items),
            total_amount=total_amount,
        )

    except Exception as e:
        await pg_db.rollback()
        logger.error(f"Failed to place order for BOQ {boq_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to place order: {str(e)}"
        )


### Check order status for a BOQ
@router.get("/{boq_id}/order-status")
async def get_boq_order_status(
    boq_id: str,
    current_user: User = Depends(get_current_user),
    db = Depends(get_mongodb),
    pg_db: AsyncSession = Depends(get_db),
):
    """
    Check if items from a BOQ have been ordered.
    Returns order details if found.
    """
    # Verify BOQ exists
    boq_repo = BOQRepository(db)
    boq = await boq_repo.get_by_id(boq_id)
    if not boq:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="BOQ not found"
        )

    try:
        from sqlalchemy import text
        # Look for orders associated with this BOQ via notes or user
        result = await pg_db.execute(
            text("""
                SELECT id, order_number, status, total_amount, payment_status,
                       created_at, shipping_address
                FROM orders
                WHERE user_id = :user_id
                  AND notes LIKE :boq_ref
                ORDER BY created_at DESC
                LIMIT 10
            """),
            {
                "user_id": str(current_user.id),
                "boq_ref": f"%{boq_id}%",
            }
        )
        orders = result.fetchall()

        return {
            "has_orders": len(orders) > 0,
            "orders": [
                {
                    "order_id": str(o[0]),
                    "order_number": str(o[1]),
                    "status": str(o[2]),
                    "total_amount": float(o[3]),
                    "payment_status": str(o[4]),
                    "created_at": str(o[5]),
                    "shipping_address": str(o[6]),
                }
                for o in orders
            ],
        }

    except Exception as e:
        logger.error(f"Failed to check order status for BOQ {boq_id}: {e}")
        return {"has_orders": False, "orders": [], "error": str(e)}


### Delete BOQ
@router.delete("/{boq_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_boq(
    boq_id: str,
    current_user: User = Depends(get_current_user),
    db = Depends(get_mongodb)
):
    from bson import ObjectId

    boq_repo = BOQRepository(db)
    boq = await boq_repo.get_by_id(boq_id)

    if not boq:
        # Bills uploaded for verification live in their own collection but are
        # listed alongside generated BOQs (see BOQRepository.list_by_user), so a
        # delete must fall back to that collection the same way GET does - and
        # only for the row's owner.
        if ObjectId.is_valid(boq_id):
            result = await db["boq_verifications"].delete_one({
                "_id": ObjectId(boq_id),
                "uploadedBy": str(current_user.id),
            })
            if result.deleted_count > 0:
                return None

        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="BOQ not found"
        )

    await boq_repo.delete(boq_id)
    return None


### Resolve a BOQ's material lines to verified vendor offers (cart preview)
@router.post("/cart-preview")
async def preview_boq_cart(
    request: BOQCartRequest,
    current_user: Optional[User] = Depends(get_optional_user),
    db = Depends(get_mongodb),
    pg_db: AsyncSession = Depends(get_db),
):
    """Rank a bill's purchasable lines by verified vendor, availability and price.

    Read-only: nothing is written here. The client adds the lines it keeps through
    the existing `/cart/add` endpoint (see the frontend `cartStore`), so guests
    fill their on-device cart and signed-in shoppers their account cart - the same
    path the marketplace and chat already use.

    `boq_id` may point at a generated bill or at a bill uploaded for verification
    (`boq_verifications`); verification documents already carry `elements[].items`
    with `item_code/description/unit/quantity`, so they resolve without reshaping.
    A verification upload is only orderable by its uploader - guest uploads are
    never stored, so those rows always have an owner and require a signed-in user.

    Vendors are gated on being active/verified with enough stock for the required
    quantity; among those, a supplier rated 3.5+ is preferred and the cheapest
    landed cost wins, with the next best offers returned as alternates.
    """
    boq = request.boq
    if boq is None:
        if not request.boq_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Provide either boq_id or the boq payload.",
            )
        doc = await BOQRepository(db).get_by_id(request.boq_id)
        if doc:
            # A stored bill is only resolvable by the account that owns it.
            owner = doc.get("createdBy")
            if current_user is not None and owner and str(owner) != str(current_user.id):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Not your BOQ",
                )
            boq = doc.get("boqData") or doc
        else:
            # Bills uploaded for verification live in their own collection.
            from bson import ObjectId

            verification = None
            if ObjectId.is_valid(request.boq_id):
                verification = await db["boq_verifications"].find_one(
                    {"_id": ObjectId(request.boq_id)}
                )
            if not verification:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="BOQ not found",
                )
            if current_user is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Sign in to order from an uploaded bill.",
                )
            owner = verification.get("uploadedBy")
            if owner and str(owner) != str(current_user.id):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Not your BOQ",
                )
            boq = verification

    service = BOQCartService(pg_db)
    try:
        return await service.resolve(
            boq,
            city=request.city or "",
            limit_offers=max(0, min(request.limit_offers, 10)),
        )
    except Exception as exc:
        logger.error("BOQ cart resolution failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not match vendors for this bill right now. Please try again.",
        )
