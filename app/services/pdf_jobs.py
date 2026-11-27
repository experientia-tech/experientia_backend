"""Background PDF / ZIP export jobs — they keep running across page navigation.

Job state lives in the ExportJob table and the finished file in storage (S3 under
campaign-reports/<campaign>/<job>/, or local disk without S3), so any instance can
report progress and serve the download. That is required on Lambda, where every
request may hit a different instance.

The work itself runs in a local worker thread on a normal server, or as a separate
async invocation on Lambda (see app/services/lambda_jobs.py).
"""

from __future__ import annotations

import queue
import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path

from sqlalchemy.orm import joinedload

from app.config import get_settings
from app.database import SessionLocal
from app.models import Campaign, ExportJob, Task
from app.services import lambda_jobs, report_data
from app.services.pdf import build_campaign_export
from app.services.storage import storage

# Lambda stops an invocation after 15 minutes at most. A job whose progress has not
# moved for longer than this has died with its instance.
_STALE_AFTER = timedelta(minutes=20)
_PROGRESS_EVERY_S = 2.0


class JobStatus(str, Enum):
    queued = "queued"
    processing = "processing"
    ready = "ready"
    failed = "failed"


def _utc(dt: datetime | None) -> datetime | None:
    """DB datetimes come back aware on Postgres and naive on SQLite; normalise to naive UTC."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


@dataclass
class ExportJobView:
    id: str
    campaign_id: str
    user_id: str
    campaign_name: str
    status: JobStatus
    total: int
    done: int
    error: str | None
    file_key: str | None
    filename: str | None
    content_type: str
    created_at: datetime
    finished_at: datetime | None
    queue_position: int | None = None

    @classmethod
    def from_row(cls, row: ExportJob, queue_position: int | None = None) -> "ExportJobView":
        return cls(
            id=row.id,
            campaign_id=str(row.campaignId),
            user_id=str(row.userId),
            campaign_name=row.campaignName,
            status=JobStatus(row.status),
            total=row.total or 0,
            done=row.done or 0,
            error=row.error,
            file_key=row.fileKey,
            filename=row.filename,
            content_type=row.contentType,
            created_at=_utc(row.createdAt) or datetime.utcnow(),
            finished_at=_utc(row.finishedAt),
            queue_position=queue_position,
        )

    def to_dict(self) -> dict:
        pct = int((self.done / self.total) * 100) if self.total else 0
        return {
            "id": self.id,
            "campaign_id": self.campaign_id,
            "campaign_name": self.campaign_name,
            "status": self.status.value,
            "total": self.total,
            "done": self.done,
            "percent": pct,
            "error": self.error,
            "filename": self.filename,
            "download_ready": self.status == JobStatus.ready and bool(self.file_key),
            "queue_position": self.queue_position,
            "created_at": self.created_at.isoformat() + "Z",
            "finished_at": self.finished_at.isoformat() + "Z" if self.finished_at else None,
        }


def _exports_tmp_dir() -> Path:
    path = Path(get_settings().upload_dir) / "pdf-exports"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _safe_name(name: str, fallback: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in (name or ""))[:40]
    return cleaned or fallback


def _housekeeping(db) -> None:
    """Drop expired jobs (and their files); fail jobs whose worker died."""
    now = datetime.utcnow()
    cutoff = now - timedelta(hours=get_settings().export_ttl_hours)
    expired = db.query(ExportJob).filter(ExportJob.finishedAt < cutoff).all()
    for row in expired:
        if row.fileKey:
            storage.delete(row.fileKey)
        db.delete(row)
    stale = (
        db.query(ExportJob)
        .filter(
            ExportJob.status.in_([JobStatus.queued.value, JobStatus.processing.value]),
            ExportJob.updatedAt < now - _STALE_AFTER,
        )
        .all()
    )
    for row in stale:
        row.status = JobStatus.failed.value
        row.error = "Export stopped unexpectedly. Please start it again."
        row.finishedAt = now
    if expired or stale:
        db.commit()


def _queue_positions(db) -> dict[str, int]:
    """1 = next up, across all users (the local worker runs one export at a time)."""
    ids = (
        db.query(ExportJob.id)
        .filter(ExportJob.status == JobStatus.queued.value)
        .order_by(ExportJob.createdAt.asc())
        .all()
    )
    return {r[0]: i for i, r in enumerate(ids, start=1)}


def _views(db, rows: list[ExportJob]) -> list[ExportJobView]:
    positions = _queue_positions(db) if any(r.status == JobStatus.queued.value for r in rows) else {}
    return [ExportJobView.from_row(r, positions.get(r.id)) for r in rows]


def get_job(job_id: str) -> ExportJobView | None:
    db = SessionLocal()
    try:
        _housekeeping(db)
        row = db.get(ExportJob, job_id)
        return _views(db, [row])[0] if row else None
    finally:
        db.close()


def list_campaign_jobs(campaign_id: str, user_id: str) -> list[ExportJobView]:
    db = SessionLocal()
    try:
        _housekeeping(db)
        rows = (
            db.query(ExportJob)
            .filter(
                ExportJob.campaignId == uuid.UUID(campaign_id),
                ExportJob.userId == uuid.UUID(user_id),
            )
            .order_by(ExportJob.createdAt.desc())
            .limit(50)
            .all()
        )
        return _views(db, rows)
    finally:
        db.close()


def list_user_jobs(user_id: str) -> list[ExportJobView]:
    db = SessionLocal()
    try:
        _housekeeping(db)
        rows = (
            db.query(ExportJob)
            .filter(ExportJob.userId == uuid.UUID(user_id))
            .order_by(ExportJob.createdAt.desc())
            .limit(50)
            .all()
        )
        return _views(db, rows)
    finally:
        db.close()


def start_export_job(campaign_id: uuid.UUID, user_id: uuid.UUID, campaign_name: str) -> ExportJobView:
    """Enqueue an export. Never cancels existing jobs — they keep running."""
    now = datetime.utcnow()
    db = SessionLocal()
    try:
        row = ExportJob(
            id=str(uuid.uuid4()),
            campaignId=campaign_id,
            userId=user_id,
            campaignName=campaign_name,
            status=JobStatus.queued.value,
            createdAt=now,
            updatedAt=now,
        )
        db.add(row)
        db.commit()
        job_id = row.id
        view = _views(db, [row])[0]
    finally:
        db.close()

    if get_settings().on_lambda:
        try:
            lambda_jobs.dispatch("export", {"job_id": job_id})
        except Exception as exc:  # noqa: BLE001
            _mark_failed(job_id, f"Could not start export: {exc}")
            raise
    else:
        _ensure_worker()
        _work_q.put(job_id)
    return view


def _mark_failed(job_id: str, message: str) -> None:
    db = SessionLocal()
    try:
        row = db.get(ExportJob, job_id)
        if row:
            now = datetime.utcnow()
            row.status = JobStatus.failed.value
            row.error = message[:500]
            row.finishedAt = now
            row.updatedAt = now
            db.commit()
    finally:
        db.close()


# --- local worker (normal server) -------------------------------------------------

_work_q: queue.Queue[str] = queue.Queue()
_worker_started = False
_worker_lock = threading.Lock()


def _ensure_worker() -> None:
    global _worker_started
    with _worker_lock:
        if _worker_started:
            return
        threading.Thread(target=_worker_loop, daemon=True, name="pdf-export-worker").start()
        _worker_started = True


def _worker_loop() -> None:
    while True:
        job_id = _work_q.get()
        try:
            run_job(job_id)
        finally:
            _work_q.task_done()


@lambda_jobs.register("export")
def _run_lambda_job(payload: dict, _deadline: float) -> None:
    # Exports are not resumable; one invocation (up to 15 min) builds the whole file.
    run_job(str(payload["job_id"]))


# --- the job itself ---------------------------------------------------------------


def run_job(job_id: str) -> None:
    db = SessionLocal()
    progress_db = SessionLocal()  # separate, so commits don't expire the loaded tasks
    out_dir = _exports_tmp_dir() / job_id
    try:
        row = db.get(ExportJob, job_id)
        if not row or row.status not in (JobStatus.queued.value, JobStatus.processing.value):
            return
        row.status = JobStatus.processing.value
        row.updatedAt = datetime.utcnow()
        db.commit()
        campaign_uuid = row.campaignId

        try:
            campaign = (
                db.query(Campaign)
                .options(joinedload(Campaign.brand))
                .filter(Campaign.id == campaign_uuid)
                .first()
            )
            if not campaign:
                raise RuntimeError("Campaign not found")
            tasks = (
                db.query(Task)
                .filter(Task.campaignId == campaign_uuid)
                .order_by(Task.createdAt.asc())
                .all()
            )
            for t in tasks:
                t.campaign = campaign
            campaign_name = campaign.name
            stem = _safe_name(campaign_name, str(campaign_uuid)[:8])

            last = 0.0

            def on_progress(done: int, total: int) -> None:
                nonlocal last
                now = time.monotonic()
                if now - last < _PROGRESS_EVERY_S and done < total:
                    return
                last = now
                progress_db.query(ExportJob).filter(ExportJob.id == job_id).update(
                    {"done": done, "total": total, "updatedAt": datetime.utcnow()}
                )
                progress_db.commit()

            on_progress(0, len(tasks))
            resolved: dict = {}
            result_path, filename, content_type = build_campaign_export(
                campaign,
                tasks,
                out_dir=out_dir,
                stem=stem,
                on_progress=on_progress,
                resolved_addresses=resolved,
            )
            report_data.save_addresses(resolved)
            key = storage.make_export_key(str(campaign_uuid), job_id, filename)
            storage.upload_file(key, Path(result_path), content_type)
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            _mark_failed(job_id, str(exc) or exc.__class__.__name__)
            return

        db.rollback()  # drop the loaded tasks; nothing pending on this session
        row = db.get(ExportJob, job_id)
        if row:
            now = datetime.utcnow()
            row.campaignName = campaign_name
            row.fileKey = key
            row.filename = filename
            row.contentType = content_type
            row.total = len(tasks)
            row.done = len(tasks)
            row.status = JobStatus.ready.value
            row.finishedAt = now
            row.updatedAt = now
            db.commit()
    finally:
        db.close()
        progress_db.close()
        shutil.rmtree(out_dir, ignore_errors=True)
