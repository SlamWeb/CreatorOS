from typing import Annotated
import hashlib
from io import BytesIO
from pathlib import Path as FilePath
from zipfile import ZipFile, ZIP_DEFLATED

from fastapi import APIRouter, Header, Path, Query, Request, Response
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse, FileResponse
from PIL import Image

from creatoros.runs import ContentRunError
from creatoros.runs.artifacts import validate_artifact
from creatoros.storage import ContentRun, ContentRunStatus
from .card_previews import PreviewWidth
from .events import StudioEvents
from .schemas import (
    EventBatch, ManualPublicationRequest, PublicationMetricRequest,
    RunApproveRequest, RunDetail, RunRevisionRequest,
)


def review_routes(runs, queries, artifacts, publications) -> APIRouter:
    router = APIRouter(prefix="/api/runs")
    events = StudioEvents(runs.database)

    @router.get("/{run_id}/revisions/{revision_id}/video")
    def video(run_id: str, revision_id: str,
              digest: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")],
              checksum: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")]):
        path = artifacts.video(run_id, revision_id, digest=digest, checksum=checksum)
        return FileResponse(path, media_type="video/mp4", headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @router.get("/{run_id}/revisions/{revision_id}/cards/{order}")
    def image(run_id: str, revision_id: str, order: Annotated[int, Path(ge=1)],
              digest: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")],
              checksum: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")]):
        raw, mime = artifacts.image(run_id, revision_id, order, digest=digest, checksum=checksum)
        return Response(raw, media_type=mime, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @router.get("/{run_id}/revisions/{revision_id}/cards/{order}/preview")
    def image_preview(run_id: str, revision_id: str, order: Annotated[int, Path(ge=1)],
                      digest: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")],
                      checksum: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")],
                      width: PreviewWidth,
                      if_none_match: Annotated[str | None, Header()] = None):
        raw = artifacts.preview_image(run_id, revision_id, order, digest=digest, checksum=checksum, width=width)
        etag = f'"{hashlib.sha256(raw).hexdigest()}"'
        headers = {"Cache-Control": "private, no-cache", "ETag": etag, "X-Content-Type-Options": "nosniff",
                   "Vary": "X-CreatorOS-Agent-Session"}
        if if_none_match and any(tag.strip().removeprefix("W/") in {etag, "*"} for tag in if_none_match.split(",")):
            return Response(status_code=304, headers=headers)
        return Response(raw, media_type="image/webp", headers=headers)

    @router.get("/{run_id}/partial-cards/{order}")
    def partial_image(run_id: str, order: Annotated[int, Path(ge=1)],
                      checksum: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")]):
        raw, mime = artifacts.partial_image(run_id, order, checksum=checksum)
        return Response(raw, media_type=mime, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @router.get("/{run_id}/revisions/{revision_id}/download")
    def download_revision(run_id: str, revision_id: str,
                          digest: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")]):
        """Export exactly the viewed revision; downloading never implies approval."""
        try:
            root, recorded, data, _ = artifacts.locate(run_id, revision_id)
            if recorded != digest:
                raise ValueError("产物版本已变化。")
            checked = validate_artifact(root, composition=data.composition,
                                        production_protocol=data.production_protocol, execution_spec=data.execution_spec)
            if checked.artifact_digest != digest:
                raise ValueError("产物已变化。")
            if checked.video is not None:
                path = artifacts.video(run_id, revision_id, digest=digest, checksum=checked.video.sha256)
                return FileResponse(path, media_type="video/mp4", filename="creatoros-video.mp4", headers={
                    "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
            # Read the verified bytes before constructing any response. One bad
            # page fails the whole export rather than silently shipping a partial ZIP.
            images = []
            extensions = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}
            for image in checked.images:
                raw, mime = artifacts.image(run_id, revision_id, image.order,
                                            digest=digest, checksum=image.sha256)
                images.append((f"{image.order:02d}{extensions[mime]}", raw, mime))
            if len(images) == 1:
                name, raw, mime = images[0]
                filename = f"creatoros-{name}"
            else:
                buffer = BytesIO()
                with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
                    for name, content, _mime in images:
                        archive.writestr(name, content)
                raw, mime, filename = buffer.getvalue(), "application/zip", "creatoros-images.zip"
            return Response(raw, media_type=mime, headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            })
        except ContentRunError:
            raise
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as error:
            raise ContentRunError("产物缺失或已变化，请刷新详情后重试下载。", code="artifact_changed") from error

    @router.post("/{run_id}/approve", response_model=RunDetail)
    def approve(run_id: str, payload: RunApproveRequest):
        try:
            artifacts.locate(run_id, payload.revision_id)
            runs.approve(run_id, **payload.model_dump())
        except ContentRunError:
            raise
        except (OSError, ValueError) as error:
            raise ContentRunError("产物缺失、损坏或已变化，请重新检查或返工。", code="artifact_changed") from error
        return queries.get_run(run_id)

    @router.post("/{run_id}/revisions", response_model=RunDetail, status_code=201)
    def revise(run_id: str, payload: RunRevisionRequest):
        runs.request_revision(run_id, payload.instruction, expected_version=payload.expected_version)
        return queries.get_run(run_id)

    @router.post("/{run_id}/publication", response_model=RunDetail)
    def record_publication(run_id: str, payload: ManualPublicationRequest):
        publications.record(run_id, **payload.model_dump())
        return queries.get_run(run_id)

    @router.post("/{run_id}/publication/metrics", response_model=RunDetail, status_code=201)
    def add_publication_metrics(run_id: str, payload: PublicationMetricRequest):
        publications.add_metrics(run_id, **payload.model_dump())
        return queries.get_run(run_id)

    @router.get("/{run_id}/download")
    def download_approved(run_id: str):
        with runs.database.session() as session:
            run = session.get(ContentRun, run_id)
            if run is None:
                raise ContentRunError("Run 不存在。", code="not_found", status_code=404)
            if run.status is not ContentRunStatus.APPROVED or not run.approved_revision_id:
                raise ContentRunError("只有已批准的产物可以下载。")
            revision_id, digest = run.approved_revision_id, run.approved_artifact_digest
        try:
            root, recorded, data, _ = artifacts.locate(run_id, revision_id)
            if recorded != digest:
                raise ValueError("批准摘要与产物版本不一致。")
            checked = validate_artifact(root, composition=data.composition,
                                        production_protocol=data.production_protocol, execution_spec=data.execution_spec)
            if checked.artifact_digest != digest:
                raise ValueError("产物已变化。")
            if checked.video is not None:
                path = artifacts.video(run_id, revision_id, digest=digest, checksum=checked.video.sha256)
                return FileResponse(path, media_type="video/mp4", filename="creatoros-video.mp4", headers={
                    "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
            pack = artifacts.pack(root, data)
            buffer = BytesIO()
            with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
                for card in pack.cards:
                    source = (root / card.image_path).resolve()
                    if not source.is_relative_to(root):
                        raise ValueError("图片路径越过产物目录。")
                    archive.writestr(f"images/{card.order:02d}{FilePath(card.image_path).suffix}", source.read_bytes())
                copy = pack.publish_copy
                archive.writestr("publish_copy.txt", f"{copy.title}\n\n{copy.body}\n\n{' '.join(copy.hashtags)}\n")
            return Response(buffer.getvalue(), media_type="application/zip", headers={
                "Content-Disposition": f'attachment; filename="creatoros-{run_id}.zip"',
                "Cache-Control": "no-store",
            })
        except (OSError, ValueError) as error:
            raise ContentRunError("批准产物缺失或已变化，请先核对产物。", code="artifact_changed") from error

    @router.get("/{run_id}/events", response_model=EventBatch)
    def list_events(run_id: str, after_id: Annotated[int, Query(ge=0)] = 0,
                    limit: Annotated[int, Query(ge=1, le=100)] = 100):
        snapshot = events.snapshot(run_id)
        _check_cursor(after_id, snapshot)
        return events.batch(run_id, after_id, limit)

    @router.get("/{run_id}/events/stream")
    async def stream(request: Request, run_id: str, after_id: Annotated[int, Query(ge=0)] = 0,
                     last_event_id: Annotated[int | None, Header(ge=0, alias="Last-Event-ID")] = None):
        snapshot = await run_in_threadpool(events.snapshot, run_id)
        cursor = last_event_id if last_event_id is not None else after_id
        _check_cursor(cursor, snapshot)
        return StreamingResponse(events.stream(request, run_id, cursor, snapshot), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return router


def _check_cursor(cursor: int, snapshot: dict):
    if cursor > snapshot["latest_event_id"]:
        raise ContentRunError("事件游标超出当前记录，请重新打开运行详情。", code="invalid_cursor")
