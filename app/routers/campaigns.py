from datetime import datetime
from uuid import uuid4, UUID
import io
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse, FileResponse
from PIL import Image
from sqlalchemy import func, case
from sqlalchemy.orm import joinedload

from app.auth import (
    CurrentUser,
    ManagerUser,
    ExportUser,
    DbSession,
    user_is_manager,
    user_is_supervisor,
    supervisor_brand_ids,
    can_view_campaign,
    resolve_user_role,
)
from app.models import (
    Campaign,
    Task,
    Brand,
    BrandMember,
    User,
    CampaignMember,
    CampaignRole,
    TaskStatus,
    CreativeCampaign,
)
from app.schemas import (
    CampaignCreate,
    CampaignUpdate,
    CampaignAddTasks,
    CampaignAddTasksResponse,
    CampaignOut,
    CampaignListItem,
    CampaignAssignExecutors,
    CampaignAssignSupervisors,
)
from app.serializers import campaign_list_item_from_counts, campaign_out, resolve_sequence_number
from app.config import get_settings
from app.media_rules import normalize_service_type, campaign_radius_km, is_creative
from app.services.creative import ensure_task_codes
from app.services.creative_jobs import enqueue_generation
from app.services.geo import random_points_in_radius
from app.services.storage import storage
from app.services import report_data
from app.services.pdf import build_campaign_pdf
from app.services.pdf_jobs import start_export_job, get_job, list_campaign_jobs

router = APIRouter(prefix="/api/campaigns", tags=["campaigns"])

_UNSET = object()


def _load_campaign_base(db, campaign_id: UUID) -> Campaign | None:
    return (
        db.query(Campaign)
        .options(
            joinedload(Campaign.brand),
            joinedload(Campaign.members).joinedload(CampaignMember.user),
        )
        .filter(Campaign.id == campaign_id)
        .first()
    )


def _task_counts(db, campaign_ids: list[UUID]) -> dict[UUID, tuple[int, int, int]]:
    if not campaign_ids:
        return {}
    rows = (
        db.query(
            Task.campaignId,
            func.count(Task.id),
            func.sum(case((Task.status == TaskStatus.ACCEPTED, 1), else_=0)),
        )
        .filter(Task.campaignId.in_(campaign_ids))
        .group_by(Task.campaignId)
        .all()
    )
    out: dict[UUID, tuple[int, int, int]] = {}
    for cid, total, completed in rows:
        total_i = int(total or 0)
        done_i = int(completed or 0)
        out[cid] = (total_i, done_i, max(total_i - done_i, 0))
    return out


def _can_see_membership(db, user: User, campaign_id: UUID) -> bool:
    campaign = db.query(Campaign).filter(Campaign.id == campaign_id).first()
    if not campaign:
        return False
    return can_view_campaign(db, user, campaign)


def _attach_brand_supervisors(db, campaign: Campaign, assigned_by: UUID) -> None:
    if not campaign.brandId:
        return
    links = (
        db.query(BrandMember)
        .filter(BrandMember.brandId == campaign.brandId, BrandMember.active.is_(True))
        .all()
    )
    for link in links:
        existing = (
            db.query(CampaignMember)
            .filter(
                CampaignMember.campaignId == campaign.id,
                CampaignMember.userId == link.userId,
                CampaignMember.role == CampaignRole.SUPERVISOR,
            )
            .first()
        )
        if existing:
            existing.active = True
        else:
            db.add(
                CampaignMember(
                    id=uuid4(),
                    campaignId=campaign.id,
                    userId=link.userId,
                    assignedBy=assigned_by,
                    role=CampaignRole.SUPERVISOR,
                    active=True,
                )
            )


def _sync_campaign_members(
    db,
    campaign: Campaign,
    role: CampaignRole,
    user_ids: list[UUID],
    assigned_by: UUID,
    *,
    location: str | None = None,
) -> None:
    wanted = set(user_ids)
    existing = {
        m.userId: m
        for m in db.query(CampaignMember)
        .filter(CampaignMember.campaignId == campaign.id, CampaignMember.role == role)
        .all()
    }
    for uid, member in existing.items():
        member.active = uid in wanted
    for uid in wanted:
        if uid in existing:
            if location:
                existing[uid].location = location
            continue
        db.add(
            CampaignMember(
                id=uuid4(),
                campaignId=campaign.id,
                userId=uid,
                assignedBy=assigned_by,
                role=role,
                location=location,
                active=True,
            )
        )


@router.get("", response_model=list[CampaignListItem])
def list_campaigns(db: DbSession, user: CurrentUser):
    # Fast path: campaigns + brand only (no task rows)
    q = (
        db.query(Campaign)
        .options(joinedload(Campaign.brand))
        .filter(Campaign.organizationId == user.organizationId, Campaign.isActive.is_(True))
        .order_by(Campaign.createdAt.desc())
    )
    campaigns = q.all()

    if not user_is_manager(db, user):
        allowed = set()
        member_ids = {
            r[0]
            for r in db.query(CampaignMember.campaignId)
            .filter(CampaignMember.userId == user.id, CampaignMember.active.is_(True))
            .all()
        }
        task_ids = {
            r[0]
            for r in db.query(Task.campaignId).filter(Task.executorUserId == user.id).distinct().all()
        }
        brand_ids = supervisor_brand_ids(db, user)
        brand_campaign_ids = set()
        if brand_ids:
            brand_campaign_ids = {
                r[0]
                for r in db.query(Campaign.id)
                .filter(Campaign.brandId.in_(brand_ids), Campaign.isActive.is_(True))
                .all()
            }
        allowed = member_ids | task_ids | brand_campaign_ids
        campaigns = [c for c in campaigns if c.id in allowed]

    counts = _task_counts(db, [c.id for c in campaigns])
    result = []
    for c in campaigns:
        total, done, pending = counts.get(c.id, (0, 0, c.totalTasks or 0))
        if total == 0 and c.totalTasks:
            pending = c.totalTasks
        result.append(campaign_list_item_from_counts(c, total, done, pending))
    return result


_CREATIVE_SOURCE_MAX_BYTES = 25 * 1024 * 1024


def _creative_source(payload: CampaignCreate) -> tuple[str, str]:
    """Validate the uploaded source image for a Creative campaign → (key, url)."""
    max_tasks = get_settings().creative_max_tasks
    if payload.total_tasks > max_tasks:
        raise HTTPException(
            status_code=400, detail=f"Creative campaigns allow at most {max_tasks} tasks"
        )
    key = (payload.source_image_key or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="Creative campaigns need a source image")
    if ".." in key or not key.startswith(storage.CREATIVE_SOURCE_PREFIX):
        raise HTTPException(status_code=400, detail="Invalid source image key")
    data = storage.get_bytes(key, "", cache=False)
    if not data:
        raise HTTPException(status_code=400, detail="Source image not found — upload it first")
    if len(data) > _CREATIVE_SOURCE_MAX_BYTES:
        raise HTTPException(status_code=400, detail="Source image too large (max 25MB)")
    try:
        img = Image.open(io.BytesIO(data))
        fmt = img.format
        img.verify()
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="Source image is not a valid image")
    if fmt not in ("JPEG", "PNG", "WEBP"):
        raise HTTPException(status_code=400, detail="Source image must be JPG, PNG or WebP")
    return key, storage.public_url(key)


@router.post("", response_model=CampaignOut)
def create_campaign(payload: CampaignCreate, db: DbSession, user: ManagerUser):
    service = normalize_service_type(payload.service_type)
    if payload.start_date and payload.end_date and payload.end_date < payload.start_date:
        raise HTTPException(status_code=400, detail="End date must be on or after start date")
    creative = is_creative(service)
    source = _creative_source(payload) if creative else None
    if payload.brand_id:
        brand = (
            db.query(Brand)
            .filter(Brand.id == payload.brand_id, Brand.organizationId == user.organizationId)
            .first()
        )
        if not brand:
            raise HTTPException(status_code=404, detail="Brand not found")
    else:
        brand = None

    campaign = Campaign(
        id=uuid4(),
        organizationId=user.organizationId,
        name=payload.name,
        description=payload.description or "",
        status="ACTIVE",
        latitude=payload.center_latitude,
        longitude=payload.center_longitude,
        address=payload.address,
        serviceType=service,
        isActive=True,
        totalTasks=payload.total_tasks,
        radiusKm=payload.radius_km,
        brandId=payload.brand_id,
        logo=brand.image if brand and brand.image else None,
        startDate=payload.start_date,
        endDate=payload.end_date,
    )
    db.add(campaign)
    db.flush()

    db.add(
        CampaignMember(
            id=uuid4(),
            campaignId=campaign.id,
            userId=user.id,
            assignedBy=user.id,
            role=CampaignRole.CAMPAIGN_MANAGER,
            active=True,
        )
    )

    executors: list[User] = []
    if payload.executor_ids:
        executors = (
            db.query(User)
            .filter(
                User.id.in_(payload.executor_ids),
                User.organizationId == user.organizationId,
            )
            .all()
        )
        for ex in executors:
            db.add(
                CampaignMember(
                    id=uuid4(),
                    campaignId=campaign.id,
                    userId=ex.id,
                    assignedBy=user.id,
                    role=CampaignRole.EXECUTOR,
                    active=True,
                )
            )

    if executors:
        _generate_tasks(db, campaign, executors)
    elif creative:
        # Codes need task rows up front; the manager owns them until executors are assigned.
        campaign.totalTasks = 0
        _add_campaign_tasks(db, campaign, payload.total_tasks, None, user.id, manager_owned=True)

    if creative:
        db.add(
            CreativeCampaign(
                campaignId=campaign.id,
                sourceImageKey=source[0],
                sourceImageUrl=source[1],
            )
        )
        db.flush()
        ensure_task_codes(db, campaign.id)

    _attach_brand_supervisors(db, campaign, user.id)

    db.commit()
    if creative:
        enqueue_generation(campaign.id)
    return _get_campaign_detail(campaign.id, db, user)


def _generate_tasks(db, campaign: Campaign, executors: list[User]) -> None:
    if not executors:
        return
    existing = db.query(Task).filter(Task.campaignId == campaign.id).count()
    if existing > 0:
        return
    if campaign.latitude is None or campaign.longitude is None:
        raise HTTPException(status_code=400, detail="Campaign needs center coordinates")

    radius = campaign_radius_km(campaign)
    points = random_points_in_radius(
        campaign.latitude,
        campaign.longitude,
        radius,
        campaign.totalTasks,
        seed=int(campaign.id.int % (2**31)),
    )
    now = datetime.utcnow()
    for i, (lat, lng) in enumerate(points, start=1):
        ex = executors[(i - 1) % len(executors)]
        db.add(
            Task(
                id=uuid4(),
                campaignId=campaign.id,
                executorUserId=ex.id,
                status=TaskStatus.PENDING,
                assignedAt=now,
                metadata_={
                    "sequenceNumber": i,
                    "target": {"latitude": lat, "longitude": lng},
                    "images": [],
                },
                flagged=False,
            )
        )


def _campaign_executor_users(db, campaign_id: UUID) -> list[User]:
    return (
        db.query(User)
        .join(CampaignMember, CampaignMember.userId == User.id)
        .filter(
            CampaignMember.campaignId == campaign_id,
            CampaignMember.role == CampaignRole.EXECUTOR,
            CampaignMember.active.is_(True),
        )
        .all()
    )


def _max_task_sequence(db, campaign_id: UUID) -> int:
    tasks = db.query(Task).filter(Task.campaignId == campaign_id).all()
    max_seq = 0
    for t in tasks:
        seq = resolve_sequence_number(t)
        if seq > max_seq:
            max_seq = seq
    return max_seq


def _campaign_task_assignees(db, campaign_id: UUID) -> list[User]:
    return (
        db.query(User)
        .join(Task, Task.executorUserId == User.id)
        .filter(Task.campaignId == campaign_id)
        .distinct()
        .order_by(User.firstName, User.lastName)
        .all()
    )


def _add_campaign_tasks(
    db,
    campaign: Campaign,
    count: int,
    executor_user_id: UUID | None,
    assigned_by: UUID,
    manager_owned: bool = False,
) -> list[UUID]:
    if manager_owned:
        manager = db.get(User, assigned_by)
        if not manager:
            raise HTTPException(status_code=400, detail="Manager account not found")
        assign_pool = [manager]
    else:
        executors = _campaign_executor_users(db, campaign.id)
        if not executors:
            raise HTTPException(
                status_code=400,
                detail="Assign at least one executor to this campaign before adding tasks",
            )

        if executor_user_id:
            executor = next((e for e in executors if e.id == executor_user_id), None)
            if not executor:
                raise HTTPException(status_code=400, detail="Executor is not assigned to this campaign")
            assign_pool = [executor]
        else:
            assign_pool = executors

    if campaign.latitude is None or campaign.longitude is None:
        raise HTTPException(status_code=400, detail="Campaign needs center coordinates")

    radius = campaign_radius_km(campaign)
    start_seq = _max_task_sequence(db, campaign.id)
    existing_count = db.query(Task).filter(Task.campaignId == campaign.id).count()
    seed = int((campaign.id.int + existing_count + count) % (2**31))
    points = random_points_in_radius(
        campaign.latitude,
        campaign.longitude,
        radius,
        count,
        seed=seed,
    )
    now = datetime.utcnow()
    created_ids: list[UUID] = []
    for i, (lat, lng) in enumerate(points, start=1):
        seq = start_seq + i
        ex = assign_pool[(seq - 1) % len(assign_pool)]
        task_id = uuid4()
        created_ids.append(task_id)
        meta: dict = {
            "sequenceNumber": seq,
            "target": {"latitude": lat, "longitude": lng},
            "images": [],
        }
        if manager_owned:
            meta["managerOwned"] = True

        db.add(
            Task(
                id=task_id,
                campaignId=campaign.id,
                executorUserId=ex.id,
                status=TaskStatus.PENDING,
                assignedAt=now,
                metadata_=meta,
                flagged=False,
            )
        )

    campaign.totalTasks = int(campaign.totalTasks or 0) + count
    campaign.updatedAt = datetime.utcnow()
    return created_ids


@router.get("/{campaign_id}", response_model=CampaignOut)
def get_campaign(
    campaign_id: UUID,
    db: DbSession,
    user: CurrentUser,
    page: int = Query(1, ge=1),
    limit: int = Query(24, ge=1, le=10000),
    status: str | None = None,
    q: str | None = None,
    executor_id: UUID | None = None,
):
    return _get_campaign_detail(
        campaign_id,
        db,
        user,
        page=page,
        limit=limit,
        status=status,
        q=q,
        executor_id=executor_id,
    )


def _get_campaign_detail(
    campaign_id: UUID,
    db: DbSession,
    user: CurrentUser,
    *,
    page: int = 1,
    limit: int = 24,
    status: str | None = None,
    q: str | None = None,
    executor_id: UUID | None = None,
):
    campaign = _load_campaign_base(db, campaign_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if campaign.organizationId != user.organizationId or not _can_see_membership(
        db, user, campaign_id
    ):
        raise HTTPException(status_code=403, detail="Not allowed")

    counts = _task_counts(db, [campaign_id]).get(campaign_id, (0, 0, 0))
    total, done, pending = counts

    tasks_q = (
        db.query(Task)
        .options(joinedload(Task.executor))
        .filter(Task.campaignId == campaign_id)
    )
    if not user_is_manager(db, user):
        # Supervisors see all tasks (view-only); executors see only theirs
        if not user_is_supervisor(db, user):
            tasks_q = tasks_q.filter(Task.executorUserId == user.id)
    if status:
        try:
            tasks_q = tasks_q.filter(Task.status == TaskStatus(status.upper()))
        except ValueError:
            tasks_q = tasks_q.filter(Task.status == status.upper())
    if executor_id:
        tasks_q = tasks_q.filter(Task.executorUserId == executor_id)

    start = (page - 1) * limit
    ordered = tasks_q.order_by(Task.createdAt.asc())

    # Task ID / sequence search needs metadata JSON — filter in memory only when needed.
    if q and q.strip():
        ql = q.strip().lower()
        all_matching = ordered.all()
        filtered = []
        for t in all_matching:
            seq = str((t.metadata_ or {}).get("sequenceNumber") or "")
            if ql in str(t.id).lower() or ql in seq:
                filtered.append(t)
        tasks_total = len(filtered)
        page_tasks = filtered[start : start + limit]
    else:
        tasks_total = ordered.count()
        page_tasks = ordered.offset(start).limit(limit).all()

    for t in page_tasks:
        t.campaign = campaign

    assignees = _campaign_task_assignees(db, campaign_id)

    return campaign_out(
        campaign,
        tasks=page_tasks,
        task_count=total if (user_is_manager(db, user) or user_is_supervisor(db, user)) else tasks_total,
        completed=done,
        pending=pending,
        page=page,
        page_size=limit,
        tasks_total=tasks_total,
        image_limit=1,
        task_assignees=assignees,
    )


@router.patch("/{campaign_id}", response_model=CampaignOut)
def update_campaign(
    campaign_id: UUID, payload: CampaignUpdate, db: DbSession, user: ManagerUser
):
    campaign = _load_campaign_base(db, campaign_id)
    if not campaign or campaign.organizationId != user.organizationId:
        raise HTTPException(status_code=404, detail="Campaign not found")
    data = payload.model_dump(exclude_unset=True)
    brand_id = data.pop("brand_id", _UNSET)

    if "start_date" in data or "end_date" in data:
        start = data.get("start_date", campaign.startDate)
        end = data.get("end_date", campaign.endDate)
        if start and end and end < start:
            raise HTTPException(status_code=400, detail="End date must be on or after start date")

    if brand_id is not _UNSET:
        if brand_id:
            brand = (
                db.query(Brand)
                .filter(Brand.id == brand_id, Brand.organizationId == user.organizationId)
                .first()
            )
            if not brand:
                raise HTTPException(status_code=404, detail="Brand not found")
            campaign.brandId = brand.id
            campaign.logo = brand.image
        else:
            campaign.brandId = None

    field_map = {
        "name": "name",
        "description": "description",
        "status": "status",
        "address": "address",
        "center_latitude": "latitude",
        "center_longitude": "longitude",
        "radius_km": "radiusKm",
        "start_date": "startDate",
        "end_date": "endDate",
    }
    for key, attr in field_map.items():
        if key in data:
            setattr(campaign, attr, data[key])

    if "status" in data:
        campaign.isActive = str(data["status"]).upper() == "ACTIVE"

    campaign.updatedAt = datetime.utcnow()
    db.flush()
    if brand_id is not _UNSET and campaign.brandId:
        _attach_brand_supervisors(db, campaign, user.id)
    db.commit()
    return _get_campaign_detail(campaign_id, db, user)


@router.delete("/{campaign_id}")
def delete_campaign(campaign_id: UUID, db: DbSession, user: ManagerUser):
    campaign = _load_campaign_base(db, campaign_id)
    if not campaign or campaign.organizationId != user.organizationId:
        raise HTTPException(status_code=404, detail="Campaign not found")
    db.delete(campaign)
    db.commit()
    return {"ok": True, "id": str(campaign_id)}


@router.post("/{campaign_id}/tasks", response_model=CampaignAddTasksResponse)
def add_campaign_tasks(
    campaign_id: UUID,
    payload: CampaignAddTasks,
    db: DbSession,
    user: ManagerUser,
):
    campaign = _load_campaign_base(db, campaign_id)
    if not campaign or campaign.organizationId != user.organizationId:
        raise HTTPException(status_code=404, detail="Campaign not found")
    creative = is_creative(campaign.serviceType)
    if creative:
        max_tasks = get_settings().creative_max_tasks
        if int(campaign.totalTasks or 0) + payload.count > max_tasks:
            raise HTTPException(
                status_code=400, detail=f"Creative campaigns allow at most {max_tasks} tasks"
            )
    task_ids = _add_campaign_tasks(
        db,
        campaign,
        payload.count,
        payload.executor_user_id,
        user.id,
        manager_owned=payload.manager_owned,
    )
    if creative:
        ensure_task_codes(db, campaign.id)
    db.commit()
    if creative:
        enqueue_generation(campaign.id)
    return CampaignAddTasksResponse(
        campaign=_get_campaign_detail(campaign_id, db, user),
        task_ids=task_ids,
    )


@router.post("/{campaign_id}/executors", response_model=CampaignOut)
def assign_campaign_executors(
    campaign_id: UUID, payload: CampaignAssignExecutors, db: DbSession, user: ManagerUser
):
    campaign = _load_campaign_base(db, campaign_id)
    if not campaign or campaign.organizationId != user.organizationId:
        raise HTTPException(status_code=404, detail="Campaign not found")

    executors = (
        db.query(User)
        .filter(
            User.id.in_(payload.executor_ids),
            User.organizationId == user.organizationId,
        )
        .all()
    )
    if not executors:
        raise HTTPException(status_code=400, detail="Select at least one executor")

    _sync_campaign_members(
        db, campaign, CampaignRole.EXECUTOR, payload.executor_ids, user.id
    )

    task_count = db.query(Task).filter(Task.campaignId == campaign.id).count()
    if task_count == 0:
        _generate_tasks(db, campaign, executors)
    else:
        tasks = (
            db.query(Task)
            .filter(Task.campaignId == campaign.id)
            .order_by(Task.createdAt)
            .all()
        )
        for i, t in enumerate(tasks):
            t.executorUserId = executors[i % len(executors)].id

    new_codes = ensure_task_codes(db, campaign.id) if is_creative(campaign.serviceType) else 0

    campaign.updatedAt = datetime.utcnow()
    db.commit()
    if new_codes:
        enqueue_generation(campaign.id)
    return _get_campaign_detail(campaign_id, db, user)


@router.post("/{campaign_id}/supervisors", response_model=CampaignOut)
def assign_campaign_supervisors(
    campaign_id: UUID, payload: CampaignAssignSupervisors, db: DbSession, user: ManagerUser
):
    campaign = _load_campaign_base(db, campaign_id)
    if not campaign or campaign.organizationId != user.organizationId:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if not campaign.brandId:
        raise HTTPException(
            status_code=400,
            detail="Assign a brand to this campaign before adding supervisors",
        )

    brand = (
        db.query(Brand)
        .filter(Brand.id == campaign.brandId, Brand.organizationId == user.organizationId)
        .first()
    )
    if not brand:
        raise HTTPException(status_code=404, detail="Brand not found")

    if payload.supervisor_ids:
        allowed = {
            row.userId
            for row in db.query(BrandMember)
            .filter(
                BrandMember.brandId == campaign.brandId,
                BrandMember.active.is_(True),
            )
            .all()
        }
        invalid = set(payload.supervisor_ids) - allowed
        if invalid:
            raise HTTPException(
                status_code=400,
                detail="Supervisors must be registered for this brand (add them on Team page)",
            )

    _sync_campaign_members(
        db,
        campaign,
        CampaignRole.SUPERVISOR,
        payload.supervisor_ids,
        user.id,
        location=brand.name,
    )
    campaign.updatedAt = datetime.utcnow()
    db.commit()
    return _get_campaign_detail(campaign_id, db, user)


def _require_exportable_campaign(db, user: User, campaign_id: UUID) -> Campaign:
    campaign = _load_campaign_base(db, campaign_id)
    if not campaign or campaign.organizationId != user.organizationId:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if not can_view_campaign(db, user, campaign):
        raise HTTPException(status_code=403, detail="Not allowed")
    if not (user_is_manager(db, user) or user_is_supervisor(db, user)):
        raise HTTPException(status_code=403, detail="Export access required")
    return campaign


@router.post("/{campaign_id}/export")
def start_campaign_export(campaign_id: UUID, db: DbSession, user: ExportUser):
    """Queue a background PDF/ZIP export — returns immediately with job id."""
    campaign = _require_exportable_campaign(db, user, campaign_id)
    total = db.query(Task).filter(Task.campaignId == campaign_id).count()
    if total == 0:
        raise HTTPException(status_code=400, detail="No tasks to export")
    job = start_export_job(campaign_id, user.id, campaign.name)
    return {
        **job.to_dict(),
        "message": (
            "Export started in the background. You can keep using the app — "
            "download when status is ready. Large campaigns export as a ZIP of PDFs."
        ),
    }


@router.get("/{campaign_id}/export/jobs")
def list_export_jobs(campaign_id: UUID, db: DbSession, user: ExportUser):
    _require_exportable_campaign(db, user, campaign_id)
    jobs = sorted(
        list_campaign_jobs(str(campaign_id), str(user.id)),
        key=lambda j: j.created_at,
        reverse=True,
    )
    return [j.to_dict() for j in jobs[:10]]


@router.get("/{campaign_id}/export/jobs/{job_id}")
def get_export_job(campaign_id: UUID, job_id: str, db: DbSession, user: ExportUser):
    _require_exportable_campaign(db, user, campaign_id)
    job = get_job(job_id)
    if not job or job.campaign_id != str(campaign_id) or job.user_id != str(user.id):
        raise HTTPException(status_code=404, detail="Export job not found")
    return job.to_dict()


@router.get("/{campaign_id}/export/jobs/{job_id}/download")
def download_export_job(
    campaign_id: UUID,
    job_id: str,
    db: DbSession,
    user: ExportUser,
    link: bool = Query(False, description="Return a short-lived S3 link instead of the file"),
):
    _require_exportable_campaign(db, user, campaign_id)
    job = get_job(job_id)
    if not job or job.campaign_id != str(campaign_id) or job.user_id != str(user.id):
        raise HTTPException(status_code=404, detail="Export job not found")
    if job.status.value != "ready" or not job.file_key:
        raise HTTPException(status_code=409, detail="Export not ready yet")
    filename = job.filename or Path(job.file_key).name
    if link:
        # Lambda caps response size, so large exports go straight from S3 to the browser.
        url = storage.presign_download(job.file_key, filename)
        if url:
            return {"url": url, "filename": filename}
    local = storage.resolve_local_path(job.file_key)
    if local:
        return FileResponse(local, media_type=job.content_type, filename=filename)
    chunks = storage.iter_bytes(job.file_key)
    if chunks is None:
        raise HTTPException(status_code=410, detail="Export file expired")
    return StreamingResponse(
        chunks,
        media_type=job.content_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/{campaign_id}/export.pdf")
def export_campaign_pdf(campaign_id: UUID, db: DbSession, user: ExportUser):
    """Legacy sync export — only sensible for small campaigns (<100 tasks)."""
    campaign = _require_exportable_campaign(db, user, campaign_id)
    count = db.query(Task).filter(Task.campaignId == campaign_id).count()
    if count >= 100:
        raise HTTPException(
            status_code=400,
            detail="Campaign too large for instant download. Use POST /export (background job).",
        )
    tasks = (
        db.query(Task)
        .options(joinedload(Task.executor))
        .filter(Task.campaignId == campaign_id)
        .order_by(Task.createdAt.asc())
        .all()
    )
    for t in tasks:
        t.campaign = campaign
    resolved: dict = {}
    pdf_bytes = build_campaign_pdf(campaign, tasks, resolved_addresses=resolved)
    report_data.save_addresses(resolved)
    safe_name = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in campaign.name)[:40]
    filename = f"experientia-{safe_name or campaign_id}.pdf"
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
