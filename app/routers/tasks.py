from datetime import datetime
from uuid import UUID
import io
import copy

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import case, func
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.auth import CurrentUser, ManagerUser, DbSession, user_is_manager, user_is_supervisor, can_view_campaign
from app.models import Task, Campaign, User, TaskStatus
from app.schemas import TaskOut, TaskDetailsSubmit, TaskLocationSet, ProofImageCreate, ProofImageOut, ExecutorCampaignSummary, ExecutorTasksPage
from app.serializers import task_out, resolve_sequence_number
from app.media_rules import normalize_service_type
from app.services import report_data
from app.services.pdf import build_task_pdf
from app.services.geo import within_radius, haversine_km
from app.media_rules import slots_for, detail_form_for, slot_label, photos_for, campaign_radius_km, is_creative
from app.models import CreativeVerificationStatus
from app.config import get_settings
from app.services.creative import RESUBMITTABLE, EXECUTOR_OPEN, record_proof, clear_proof
from app.services.creative_jobs import enqueue_task_verification
from app.services.storage import storage
from app.services.photo_gps import read_photo_meta

router = APIRouter(prefix="/api", tags=["tasks"])


def _load_task(db, task_id: UUID) -> Task | None:
    return (
        db.query(Task)
        .options(
            joinedload(Task.executor),
            joinedload(Task.campaign).joinedload(Campaign.brand),
        )
        .filter(Task.id == task_id)
        .first()
    )


def _sequence_for_task(db, task: Task) -> int:
    """Resolve Task #N — metadata first, else 1-based order in the campaign."""
    seq = resolve_sequence_number(task)
    if seq > 0:
        return seq
    siblings = (
        db.query(Task.id)
        .filter(Task.campaignId == task.campaignId)
        .order_by(Task.createdAt.asc(), Task.id.asc())
        .all()
    )
    for i, (tid,) in enumerate(siblings, start=1):
        if tid == task.id:
            return i
    return 0


def _can_access(db, user: User, task: Task) -> bool:
    if task.campaign and task.campaign.organizationId != user.organizationId:
        return False
    if user_is_manager(db, user):
        return True
    if task.campaign and can_view_campaign(db, user, task.campaign):
        return True
    return task.executorUserId == user.id


def _can_edit_task(db, user: User, task: Task) -> bool:
    """Supervisors are view-only; managers + assigned executors can edit."""
    if user_is_supervisor(db, user):
        return False
    if user_is_manager(db, user):
        return True
    return task.executorUserId == user.id


def _meta(task: Task) -> dict:
    return copy.deepcopy(task.metadata_) if task.metadata_ else {}


def _sync_task_location(meta: dict) -> None:
    """Task location = where its latest located photo was taken; none without one."""
    located = [
        img
        for img in meta.get("images") or []
        if isinstance(img, dict) and img.get("latitude") is not None and img.get("longitude") is not None
    ]
    if not located:
        # A location an admin set by hand stays until a located photo replaces it.
        if (meta.get("location") or {}).get("source") != "manual":
            meta.pop("location", None)
        return
    latest = located[-1]
    prev = meta.get("location") or {}
    loc = {
        "latitude": latest["latitude"],
        "longitude": latest["longitude"],
        "source": latest.get("locationSource"),
    }
    # While the point is unchanged keep its looked-up address and who set it.
    if (prev.get("latitude"), prev.get("longitude")) == (loc["latitude"], loc["longitude"]):
        for key in ("address", "setBy", "setAt"):
            if prev.get(key):
                loc[key] = prev[key]
    meta["location"] = loc


def _set_meta(task: Task, meta: dict) -> None:
    task.metadata_ = meta
    flag_modified(task, "metadata_")
    task.updatedAt = datetime.utcnow()


def _photos_done(meta: dict, service_type: str | None) -> bool:
    slots = slots_for(service_type)
    have = {img.get("slot") for img in (meta.get("images") or []) if isinstance(img, dict)}
    # legacy images without slot count toward required total
    legacy = [img for img in (meta.get("images") or []) if isinstance(img, str) or (isinstance(img, dict) and not img.get("slot"))]
    if all(s in have for s in slots):
        return True
    return len(meta.get("images") or []) >= photos_for(service_type) and not slots


def _details_done(meta: dict, form: str | None) -> bool:
    if form == "driver":
        d = meta.get("driver") or {}
        return bool(d.get("name") and d.get("phone") and d.get("vehicleNumber"))
    if form == "gym":
        g = meta.get("gym") or {}
        return bool(g.get("name") and g.get("location"))
    return True


def _maybe_complete(task: Task) -> None:
    service = task.campaign.serviceType if task.campaign else None
    form = detail_form_for(service)
    meta = _meta(task)
    if _photos_done(meta, service) and _details_done(meta, form):
        task.status = TaskStatus.ACCEPTED
        task.completedAt = datetime.utcnow()
    elif meta.get("images"):
        if not task.startedAt:
            task.startedAt = datetime.utcnow()


@router.get("/tasks/{task_id}", response_model=TaskOut)
def get_task(task_id: UUID, db: DbSession, user: CurrentUser):
    task = _load_task(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if not _can_access(db, user, task):
        raise HTTPException(status_code=403, detail="Not allowed")

    seq = _sequence_for_task(db, task)
    meta = _meta(task)
    dirty = False
    if seq > 0 and not meta.get("sequenceNumber"):
        meta["sequenceNumber"] = seq
        _set_meta(task, meta)
        dirty = True
    if dirty:
        db.commit()
        task = _load_task(db, task_id)

    return task_out(task, sequence_number=seq, image_limit=None)


@router.post("/tasks/{task_id}/details", response_model=TaskOut)
def submit_task_details(
    task_id: UUID, payload: TaskDetailsSubmit, db: DbSession, user: CurrentUser
):
    task = _load_task(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if not _can_edit_task(db, user, task):
        raise HTTPException(status_code=403, detail="View-only access — edits not allowed")

    form = detail_form_for(task.campaign.serviceType)
    meta = _meta(task)
    if form == "driver":
        if not (payload.driver_name and payload.driver_phone and payload.vehicle_number):
            raise HTTPException(status_code=400, detail="Driver name, phone, and vehicle number are required")
        meta["driver"] = {
            "name": payload.driver_name.strip(),
            "phone": payload.driver_phone.strip(),
            "vehicleNumber": payload.vehicle_number.strip(),
        }
    elif form == "gym":
        if not (payload.gym_name and payload.gym_location):
            raise HTTPException(status_code=400, detail="Gym name and location are required")
        meta["gym"] = {
            "name": payload.gym_name.strip(),
            "location": payload.gym_location.strip(),
        }
    else:
        raise HTTPException(status_code=400, detail="This service type has no details form")

    _set_meta(task, meta)
    _maybe_complete(task)
    db.commit()
    refreshed = _load_task(db, task_id)
    return task_out(refreshed, sequence_number=_sequence_for_task(db, refreshed), image_limit=None)


@router.post("/tasks/{task_id}/proofs", response_model=ProofImageOut)
def add_proof(task_id: UUID, payload: ProofImageCreate, db: DbSession, user: CurrentUser):
    task = _load_task(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if not _can_edit_task(db, user, task):
        raise HTTPException(status_code=403, detail="View-only access — edits not allowed")

    campaign = task.campaign
    service = campaign.serviceType
    slots = slots_for(service)
    if payload.slot not in slots:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid slot '{payload.slot}'. Expected: {', '.join(slots)}",
        )

    is_manager = user_is_manager(db, user)
    meta = _meta(task)
    images = [img for img in (meta.get("images") or []) if isinstance(img, dict)]
    have = {img.get("slot") for img in images}
    idx = slots.index(payload.slot)
    creative = task.creative if is_creative(service) else None

    # Executors must capture in order; managers may fill/replace any slot.
    if not is_manager:
        for prior in slots[:idx]:
            if prior not in have:
                raise HTTPException(
                    status_code=400,
                    detail=f"Capture {slot_label(prior)} before {slot_label(payload.slot)}",
                )
        if creative is not None:
            # Creative proofs may be re-uploaded after a failed / unclear verification.
            if creative.verificationStatus not in RESUBMITTABLE:
                detail = (
                    "Proof already verified"
                    if creative.verificationStatus == CreativeVerificationStatus.VERIFIED
                    else "Proof is awaiting verification"
                )
                raise HTTPException(status_code=400, detail=detail)
        elif payload.slot in have:
            raise HTTPException(
                status_code=400, detail=f"{slot_label(payload.slot)} already uploaded"
            )
    if payload.slot in have:
        images = [img for img in images if img.get("slot") != payload.slot]

    # Where the photo was taken: the photo's own GPS first, then the phone's live GPS.
    photo = read_photo_meta(storage.get_bytes(payload.storage_key, payload.url, cache=False))
    if photo.has_location:
        lat, lng, source = photo.latitude, photo.longitude, "photo"
    elif payload.latitude is not None and payload.longitude is not None:
        lat, lng, source = payload.latitude, payload.longitude, "device"
    else:
        lat, lng, source = None, None, None

    # Managers may upload from the office, and creative proofs are judged by their code,
    # so only executors' regular proofs must carry a location inside the campaign area.
    if not is_manager and creative is None:
        if lat is None or lng is None:
            raise HTTPException(
                status_code=400,
                detail="This photo has no location. Turn on location for the camera and the "
                "browser, then capture the photo again.",
            )
        if campaign.latitude is not None and campaign.longitude is not None:
            radius = campaign_radius_km(campaign)
            if not within_radius(campaign.latitude, campaign.longitude, lat, lng, radius):
                dist = haversine_km(campaign.latitude, campaign.longitude, lat, lng)
                raise HTTPException(
                    status_code=400,
                    detail=f"Photo is {dist:.2f} km from campaign center — must be within {radius} km",
                )

    captured = (photo.captured_at or payload.captured_at or datetime.utcnow()).isoformat()
    entry = {
        "url": payload.url,
        "key": payload.storage_key,
        "slot": payload.slot,
        "latitude": lat,
        "longitude": lng,
        "locationSource": source,
        "capturedAt": captured,
    }
    images.append(entry)
    meta["images"] = images
    _sync_task_location(meta)
    _set_meta(task, meta)
    if not task.startedAt:
        task.startedAt = datetime.utcnow()
    if creative is not None:
        # Completion waits for the code check (scheduled job, or immediately if enabled).
        record_proof(task, creative, payload.storage_key, payload.url)
    else:
        _maybe_complete(task)
    db.commit()
    if creative is not None and get_settings().creative_verify_on_upload:
        enqueue_task_verification(task.id)
    return ProofImageOut(
        url=storage.viewable_url(entry["url"], entry.get("key")),
        slot=entry["slot"],
        latitude=entry["latitude"],
        longitude=entry["longitude"],
        captured_at=captured,
    )


@router.put("/tasks/{task_id}/location", response_model=TaskOut)
def set_task_location(task_id: UUID, payload: TaskLocationSet, db: DbSession, user: CurrentUser):
    """Admins may set a task's location by hand, e.g. to correct a wrong or missing one.

    Photos with GPS stored in the image itself keep their own location; every other photo
    of the task takes the new point, marked as set by an admin.
    """
    task = _load_task(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if not _can_access(db, user, task) or not user_is_manager(db, user):
        raise HTTPException(status_code=403, detail="Manager access required")

    meta = _meta(task)
    images = []
    for img in meta.get("images") or []:
        if isinstance(img, dict) and img.get("locationSource") != "photo":
            img = {
                **img,
                "latitude": payload.latitude,
                "longitude": payload.longitude,
                "locationSource": "manual",
            }
        images.append(img)
    meta["images"] = images
    meta["location"] = {
        "latitude": payload.latitude,
        "longitude": payload.longitude,
        "source": "manual",
        "setBy": str(user.id),
        "setAt": datetime.utcnow().isoformat(),
    }
    _set_meta(task, meta)
    db.commit()
    task = _load_task(db, task_id)
    return task_out(task, sequence_number=_sequence_for_task(db, task), image_limit=None)


@router.delete("/tasks/{task_id}/proofs/{slot}")
def delete_proof(task_id: UUID, slot: str, db: DbSession, user: CurrentUser):
    task = _load_task(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if not _can_edit_task(db, user, task):
        raise HTTPException(status_code=403, detail="View-only access — edits not allowed")

    meta = _meta(task)
    images = [img for img in (meta.get("images") or []) if isinstance(img, dict)]
    before = len(images)
    images = [img for img in images if img.get("slot") != slot]
    if len(images) == before:
        raise HTTPException(status_code=404, detail="Proof not found")

    meta["images"] = images
    _sync_task_location(meta)
    _set_meta(task, meta)
    service = task.campaign.serviceType if task.campaign else None
    if is_creative(service) and task.creative:
        clear_proof(task, task.creative)
    elif not _photos_done(meta, service) or not _details_done(meta, detail_form_for(service)):
        task.status = TaskStatus.PENDING
        task.completedAt = None
    db.commit()
    return {"ok": True}


@router.get("/tasks/{task_id}/export.pdf")
def export_task_pdf(task_id: UUID, db: DbSession, user: CurrentUser):
    task = _load_task(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if not user_is_manager(db, user):
        raise HTTPException(status_code=403, detail="Manager access required")
    resolved: dict = {}
    pdf_bytes = build_task_pdf(task, task.campaign, resolved_addresses=resolved)
    report_data.save_addresses(resolved)
    filename = f"experientia-task-{task_id}.pdf"
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/my/campaigns", response_model=list[ExecutorCampaignSummary])
def my_campaigns(db: DbSession, user: CurrentUser):
    rows = (
        db.query(
            Campaign,
            func.count(Task.id).label("task_count"),
            func.sum(case((Task.status != TaskStatus.ACCEPTED, 1), else_=0)).label(
                "pending_count"
            ),
        )
        .join(Task, Task.campaignId == Campaign.id)
        .filter(Task.executorUserId == user.id, Campaign.isActive.is_(True))
        .group_by(Campaign.id)
        .order_by(Campaign.createdAt.desc())
        .all()
    )
    out: list[ExecutorCampaignSummary] = []
    for campaign, task_count, pending_count in rows:
        location_label = None
        if campaign.address:
            parts = campaign.address.split(",")
            location_label = parts[-1].strip() if parts else campaign.address
        elif campaign.name and " - " in campaign.name:
            location_label = campaign.name.split(" - ", 1)[1].strip()
        out.append(
            ExecutorCampaignSummary(
                id=campaign.id,
                name=campaign.name,
                service_type=normalize_service_type(campaign.serviceType),
                status=campaign.status,
                address=campaign.address,
                location_label=location_label,
                start_date=campaign.startDate,
                end_date=campaign.endDate,
                task_count=int(task_count or 0),
                pending_count=int(pending_count or 0),
            )
        )
    return out


def _executor_task_open(meta: dict, service_type: str | None) -> bool:
    form = detail_form_for(service_type)
    if not _photos_done(meta, service_type):
        return True
    if form and not _details_done(meta, form):
        return True
    return False


def _find_next_open_task_id(tasks: list[Task]) -> UUID | None:
    for task in tasks:
        service = task.campaign.serviceType if task.campaign else None
        if is_creative(service) and task.creative:
            if task.creative.verificationStatus in EXECUTOR_OPEN:
                return task.id
            continue
        if _executor_task_open(_meta(task), service):
            return task.id
    return None


@router.get("/my/tasks", response_model=ExecutorTasksPage)
def my_tasks(
    db: DbSession,
    user: CurrentUser,
    campaign_id: UUID | None = None,
    page: int = Query(1, ge=1),
    limit: int = Query(15, ge=1, le=100),
):
    base_q = (
        db.query(Task)
        .options(
            joinedload(Task.executor),
            joinedload(Task.campaign),
            selectinload(Task.creative),
        )
        .filter(Task.executorUserId == user.id)
    )
    if campaign_id:
        base_q = base_q.filter(Task.campaignId == campaign_id)

    total = base_q.count()
    tasks = (
        base_q.order_by(Task.createdAt.asc())
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )

    all_for_next = (
        base_q.order_by(Task.createdAt.asc()).all()
        if campaign_id
        else []
    )

    return ExecutorTasksPage(
        items=[
            task_out(t, sequence_number=_sequence_for_task(db, t))
            for t in tasks
        ],
        page=page,
        page_size=limit,
        total=total,
        next_open_task_id=_find_next_open_task_id(all_for_next),
    )
