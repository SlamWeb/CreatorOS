from __future__ import annotations

import hashlib
import json
from functools import cache
from io import BytesIO
from pathlib import Path
from threading import BoundedSemaphore, Thread
from urllib.parse import urlsplit

from PIL import Image

from creatoros.content import SocialContentPack
from creatoros.content.models import MANIFEST_FILENAME
from creatoros.runs import ContentRunError
from creatoros.delivery import validate_artifact
from creatoros.runs.models import ContentRunInput, RunExecutionResult
from creatoros.storage import ContentAttempt, ContentRevision, ContentRun
from sqlalchemy import select

from .card_previews import CardPreviewCache, PreviewWidth
from .schemas import CardView, PartialCardView, PublishCopyView, SourceView, VideoView


_COVER_WARMUP_SLOT = BoundedSemaphore(1)


class StudioArtifacts:
    """Resolve only a recorded Run's own Revision/Attempt, never a caller's path."""

    def __init__(self, database, output_root: Path):
        self.database = database
        self.output_root = output_root.resolve()
        self.previews = CardPreviewCache(self.output_root)

    def locate(self, run_id: str, revision_id: str):
        with self.database.session() as session:
            run = session.get(ContentRun, run_id)
            revision = session.get(ContentRevision, revision_id)
            if run is None or revision is None or revision.content_run_id != run_id:
                raise ContentRunError("内容版本不存在。", status_code=404, code="not_found")
            if not revision.artifact_directory:
                raise ContentRunError("此版本尚无产物。", status_code=404, code="no_artifact")
            data = ContentRunInput.model_validate(revision.production_input_json)
            root = Path(revision.artifact_directory).resolve()
            expected = self.output_root / data.creator_id / data.series_id / run_id / f"revision-{revision.revision_number:03d}"
            attempts = list(session.scalars(select(ContentAttempt).where(ContentAttempt.revision_id == revision.id)))
            valid_paths = {expected / f"attempt-{attempt.attempt_number:03d}" for attempt in attempts}
            if not root.is_relative_to(self.output_root) or root not in valid_paths:
                raise ContentRunError("产物目录与当前内容版本不匹配。", code="artifact_unavailable")
            return root, revision.artifact_digest, data, revision.validation_json or {}

    @staticmethod
    def pack(root: Path, data: ContentRunInput) -> SocialContentPack:
        manifest = (root / "social_content_pack.json").resolve()
        if not manifest.is_relative_to(root):
            raise ValueError("Manifest 越过产物目录。")
        pack = SocialContentPack.load(root)
        if (pack.creator_id, pack.series_id, pack.topic_id) != (data.creator_id, data.series_id, data.topic_id):
            raise ValueError("产物身份与运行输入不匹配。")
        return pack

    def projection(self, run_id: str, revision_id: str) -> dict:
        try:
            root, digest, data, _saved_validation = self.locate(run_id, revision_id)
            if digest is None:
                return dict(artifact_available=False, artifact_error=None, review_digest=None)
            production_protocol = getattr(data, "production_protocol", "legacy")
            checked = validate_artifact(root, composition=data.composition,
                                        production_protocol=production_protocol, execution_spec=data.execution_spec)
            if checked.artifact_digest != digest:
                raise ValueError("产物已变化。")
            if checked.video is not None:
                from creatoros.delivery.video import VideoArtifact, VIDEO_MANIFEST
                artifact = VideoArtifact.model_validate_json((root / VIDEO_MANIFEST).read_text(encoding="utf-8"))
                if (artifact.creator_id, artifact.series_id, artifact.topic_id) != (data.creator_id, data.series_id, data.topic_id):
                    raise ValueError("视频身份与 Run 不一致。")
                return dict(artifact_available=True, artifact_error=None, review_digest=digest,
                    content_summary=artifact.title, cards=[], sources=[],
                    publish_copy=PublishCopyView(title=artifact.title, body=artifact.text, hashtags=[]),
                    video=VideoView(**checked.video.model_dump(),
                        url=f"/api/runs/{run_id}/revisions/{revision_id}/video?digest={digest}&checksum={checked.video.sha256}"))
            pack = self.pack(root, data)
            native_image = production_protocol in {"native-v1", "task-v1"}
            prefix = f"/api/runs/{run_id}/revisions/{revision_id}/cards"
            pages = {}
            if native_image:
                from creatoros.delivery.image import load_checkpoint, verified_pages

                checkpoint = load_checkpoint(root)
                if checkpoint is None:
                    raise ValueError("Native checkpoint 不存在。")
                native_pages = verified_pages(root, checkpoint)
                if [page.order for page in native_pages] != [card.order for card in pack.cards]:
                    raise ValueError("Native checkpoint 页面与最终图片顺序不一致。")
                pages = {page.order: page for page in native_pages}
            elif data.composition is not None:
                from creatoros.integrations.skill_pair import EVIDENCE_FILE
                evidence = json.loads((root / EVIDENCE_FILE).read_text(encoding="utf-8"))
                pages = {page["order"]: page for page in evidence["pages"]}
            return dict(
                artifact_available=True, artifact_error=None, review_digest=digest,
                content_summary=pack.content_summary,
                cards=[CardView(order=card.order, headline=card.headline, width=info.width, height=info.height,
                                url=f"{prefix}/{card.order}?digest={digest}&checksum={info.sha256}",
                                page_spec=(pages[card.order].content if native_image
                                           else pages.get(card.order, {}).get("page_spec")),
                                image_prompt=(pages[card.order].image_prompt if native_image
                                              else pages.get(card.order, {}).get("image_prompt")))
                       for card, info in zip(pack.cards, checked.images)],
                publish_copy=PublishCopyView(**pack.publish_copy.model_dump()),
                sources=[SourceView(title=source.title, url=_safe_url(source.url)) for source in pack.sources],
            )
        except (OSError, ValueError, Image.DecompressionBombError):
            return dict(artifact_available=False, artifact_error="产物缺失、损坏或已变化，请检查文件或提出返工。", review_digest=None)

    def video(self, run_id: str, revision_id: str, *, digest: str, checksum: str):
        try:
            root, recorded, data, validation = self.locate(run_id, revision_id)
            if not data.execution_spec or data.execution_spec.kind != "video":
                raise ContentRunError("此版本没有视频。", code="not_found", status_code=404)
            if recorded != digest:
                raise ContentRunError("视频版本已变化，请刷新详情。", code="artifact_changed")
            checked = validate_artifact(root, production_protocol="task-v1", execution_spec=data.execution_spec)
            if checked.artifact_digest != recorded or not checked.video or checked.video.sha256 != checksum:
                raise ContentRunError("视频内容已变化，请刷新详情。", code="artifact_changed")
            return root / checked.video.path
        except ContentRunError:
            raise
        except (OSError, ValueError) as error:
            raise ContentRunError("视频不可读取，请检查文件或提出返工。", code="artifact_unavailable") from error

    def cover_projection(self, run: ContentRun, revision: ContentRevision,
                         attempts: list[ContentAttempt]) -> dict:
        """Return a cover only when it belongs to this Run's valid active artifact."""
        try:
            if (revision.content_run_id != run.id
                    or revision.revision_number != run.active_revision_number
                    or not revision.artifact_directory or not revision.artifact_digest):
                return {"cover_url": None, "card_count": None}
            validation = revision.validation_json or {}
            if not isinstance(validation, dict):
                return {"cover_url": None, "card_count": None}
            images = validation.get("images")
            digest = revision.artifact_digest
            if (not isinstance(images, list) or not images
                    or not isinstance(digest, str) or len(digest) != 64
                    or any(char not in "0123456789abcdef" for char in digest)):
                return {"cover_url": None, "card_count": None}
            info = images[0]
            if not isinstance(info, dict):
                return {"cover_url": None, "card_count": None}
            order, checksum = info.get("order"), info.get("sha256")
            count = validation.get("card_count")
            if (not isinstance(order, int) or isinstance(order, bool) or order < 1
                    or not isinstance(checksum, str) or len(checksum) != 64
                    or any(char not in "0123456789abcdef" for char in checksum)
                    or not isinstance(count, int) or isinstance(count, bool) or count < 1):
                return {"cover_url": None, "card_count": None}

            data = ContentRunInput.model_validate(revision.production_input_json)
            root_path = Path(revision.artifact_directory)
            if root_path.is_symlink():
                return {"cover_url": None, "card_count": None}
            root = root_path.resolve()
            expected = (self.output_root / data.creator_id / data.series_id / run.id
                        / f"revision-{revision.revision_number:03d}")
            valid_paths = {expected / f"attempt-{attempt.attempt_number:03d}" for attempt in attempts}
            if (not root.is_relative_to(self.output_root)
                    or root not in {path.resolve() for path in valid_paths}):
                return {"cover_url": None, "card_count": None}
            cursor = root_path.absolute()
            while cursor != self.output_root:
                if cursor.is_symlink():
                    return {"cover_url": None, "card_count": None}
                cursor = cursor.parent

            pack = self.pack(root, data)
            card = next((item for item in pack.cards if item.order == order), None)
            if card is None or len(pack.cards) != count:
                return {"cover_url": None, "card_count": None}
            image_path = (root / card.image_path).resolve()
            if not image_path.is_relative_to(root):
                return {"cover_url": None, "card_count": None}
            raw = image_path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != checksum:
                return {"cover_url": None, "card_count": None}
            with Image.open(BytesIO(raw)) as image:
                if image.format not in {"PNG", "JPEG", "WEBP", "GIF"}:
                    return {"cover_url": None, "card_count": None}
                image.verify()
            cover_url = (f"/api/runs/{run.id}/revisions/{revision.id}/cards/{order}"
                         f"?digest={digest}&checksum={checksum}")
            return {"cover_url": cover_url, "card_count": count}
        except (AttributeError, OSError, TypeError, ValueError, Image.DecompressionBombError):
            return {"cover_url": None, "card_count": None}

    def image(self, run_id: str, revision_id: str, order: int, *, digest: str, checksum: str):
        try:
            root, recorded_digest, data, saved_validation = self.locate(run_id, revision_id)
            if digest != recorded_digest:
                raise ContentRunError("图片版本已变化，请重新检查。", code="artifact_changed")
            pack = self.pack(root, data)
            card = next((card for card in pack.cards if card.order == order), None)
            if card is None:
                raise ContentRunError("图片不存在。", status_code=404, code="not_found")
            saved_image = next((item for item in saved_validation.get("images", []) if item.get("order") == order), {})
            expected_checksum = saved_image.get("sha256")
            if expected_checksum is None:
                # Older validation JSON has no per-image hashes; verify its unchanged whole pack.
                checked = validate_artifact(
                    root,
                    composition=data.composition,
                    production_protocol=getattr(data, "production_protocol", "legacy"),
                    execution_spec=data.execution_spec,
                )
                if checked.artifact_digest != recorded_digest:
                    raise ContentRunError("产物已变化，请重新检查。", code="artifact_changed")
                expected_checksum = checked.images[order - 1].sha256
            if checksum != expected_checksum:
                raise ContentRunError("图片校验和与该版本不匹配。", code="artifact_changed")
            path = (root / card.image_path).resolve()
            if not path.is_relative_to(root):
                raise ValueError("图片越过产物目录。")
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != checksum:
                raise ContentRunError("图片已变化，请重新检查。", code="artifact_changed")
            with Image.open(BytesIO(raw)) as image:
                mime = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp", "GIF": "image/gif"}.get(image.format)
                image.verify()
            if mime is None:
                raise ValueError("不支持的图片格式。")
            return raw, mime
        except ContentRunError:
            raise
        except (OSError, ValueError, Image.DecompressionBombError) as error:
            raise ContentRunError("图片不可读取，请检查文件或提出返工。", code="artifact_unavailable") from error

    def preview_image(self, run_id: str, revision_id: str, order: int, *, digest: str,
                      checksum: str, width: PreviewWidth) -> bytes:
        try:
            root, recorded_digest, data, saved_validation = self.locate(run_id, revision_id)
            if digest != recorded_digest:
                raise ContentRunError("图片版本已变化，请重新检查。", code="artifact_changed")
            if data.execution_spec and data.execution_spec.kind == "video":
                raise ContentRunError("图片不存在。", status_code=404, code="not_found")
            if not isinstance(saved_validation, dict) or saved_validation.get("artifact_digest") not in (None, digest):
                raise ValueError("已保存的验收摘要与当前产物版本不一致。")
            images = saved_validation.get("images") or []
            if not isinstance(images, list) or not all(isinstance(image, dict) for image in images):
                raise ValueError("已保存的图片验收信息有误。")
            saved = next((image for image in images if type(image.get("order")) is int and image["order"] == order), {})
            if images and not saved:
                raise ContentRunError("图片不存在。", status_code=404, code="not_found")
            if saved.get("sha256") is not None and saved["sha256"] != checksum:
                raise ContentRunError("图片校验和与该版本不匹配。", code="artifact_changed")
            path = saved.get("path")
            if not isinstance(path, str) or not path:
                card = next((card for card in self.pack(root, data).cards if card.order == order), None)
                if card is None:
                    raise ContentRunError("图片不存在。", status_code=404, code="not_found")
                path = card.image_path
            manifest = (root / MANIFEST_FILENAME).resolve()
            source = (root / path).resolve()
            if any(not file.is_relative_to(root) or not file.is_file() for file in (manifest, source)):
                raise ValueError("产物文件已丢失或越过产物目录。")
            # A cache entry is scoped to this exact card and its recorded pack digest.
            # The original reader verifies its bytes on miss, including legacy pack digests.
            return self.previews.get(run_id, revision_id, order, digest, checksum, width,
                                     lambda: self.image(run_id, revision_id, order, digest=digest, checksum=checksum)[0])
        except ContentRunError:
            raise
        except (OSError, ValueError, RuntimeError, SyntaxError, Image.DecompressionBombError) as error:
            raise ContentRunError("图片预览不可读取，请检查文件或提出返工。", code="artifact_unavailable") from error

    def schedule_cover_preview(self, result: RunExecutionResult) -> None:
        if not (Path(result.artifact_directory) / MANIFEST_FILENAME).is_file():
            return
        if not _COVER_WARMUP_SLOT.acquire(blocking=False):
            return
        try:
            Thread(target=self._warm_cover_preview, args=(result,), daemon=True, name="creatoros-card-preview").start()
        except BaseException:
            _COVER_WARMUP_SLOT.release()
            raise

    def _warm_cover_preview(self, result: RunExecutionResult) -> None:
        try:
            _root, digest, _data, validation = self.locate(result.run_id, result.revision_id)
            images = validation.get("images") or []
            if digest != result.artifact_digest or not images or not images[0].get("sha256"):
                return
            order, checksum = images[0]["order"], images[0]["sha256"]

            @cache
            def read_original() -> bytes:
                return self.image(result.run_id, result.revision_id, order, digest=digest, checksum=checksum)[0]

            for width in ("96", "480"):
                self.previews.get(result.run_id, result.revision_id, order, digest, checksum, width, read_original)
        except (OSError, ValueError, RuntimeError):
            # The first preview request can retry independently of the production result.
            pass
        finally:
            _COVER_WARMUP_SLOT.release()

    def partial_cards(self, run_id: str) -> list[PartialCardView]:
        """Project only checksummed pages from the active Revision's latest Attempt."""
        try:
            found = self._partial_checkpoint(run_id)
            if found is None:
                return []
            directory, checkpoint, _production_protocol = found
            return [PartialCardView(
                order=page.order,
                image_url=f"/api/runs/{run_id}/partial-cards/{page.order}?checksum={page.sha256}",
                warnings=page.warnings,
            ) for page in checkpoint.pages]
        except (OSError, ValueError, Image.DecompressionBombError):
            # An invalid sidecar never affects access to the Run itself.
            return []

    def partial_image(self, run_id: str, order: int, *, checksum: str):
        try:
            found = self._partial_checkpoint(run_id)
        except (OSError, ValueError, Image.DecompressionBombError) as error:
            raise ContentRunError("逐页预览不存在或已失效。", status_code=404, code="not_found") from error
        if found is None:
            raise ContentRunError("逐页预览不存在。", status_code=404, code="not_found")
        directory, checkpoint, production_protocol = found
        page = next((item for item in checkpoint.pages if item.order == order), None)
        if page is None:
            raise ContentRunError("逐页预览不存在。", status_code=404, code="not_found")
        if checksum != page.sha256:
            raise ContentRunError("预览校验和与当前页面不匹配。", code="artifact_changed")
        try:
            self._verified_partial_pages(directory, checkpoint, production_protocol)
            path = Path(page.image_path)
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != checksum:
                raise ValueError("预览图片已变化。")
            with Image.open(BytesIO(raw)) as image:
                mime = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}.get(image.format)
                image.verify()
            if mime is None:
                raise ValueError("不支持的图片格式。")
            return raw, mime
        except (OSError, ValueError, Image.DecompressionBombError) as error:
            raise ContentRunError("逐页预览缺失、损坏或已变化。", code="artifact_changed") from error

    @staticmethod
    def _verified_partial_pages(directory: Path, checkpoint, production_protocol: str):
        if production_protocol in {"native-v1", "task-v1"}:
            from creatoros.delivery.image import verified_pages
        else:
            from creatoros.integrations.visual_production import verified_pages
        return verified_pages(directory, checkpoint)

    def _partial_checkpoint(self, run_id: str):
        with self.database.session() as session:
            run = session.get(ContentRun, run_id)
            if run is None:
                raise ContentRunError("Run 不存在。", status_code=404, code="not_found")
            revision = session.scalar(select(ContentRevision).where(
                ContentRevision.content_run_id == run.id,
                ContentRevision.revision_number == run.active_revision_number,
            ))
            if revision is None or not revision.production_input_json:
                return None
            data = ContentRunInput.model_validate(revision.production_input_json)
            production_protocol = getattr(data, "production_protocol", "legacy")
            if data.execution_spec and data.execution_spec.kind == "video":
                return None
            if production_protocol == "task-v1":
                production_protocol = "native-v1"
            if production_protocol != "native-v1" and data.composition is None:
                return None
            attempts = list(session.scalars(select(ContentAttempt).where(
                ContentAttempt.revision_id == revision.id,
            ).order_by(ContentAttempt.attempt_number.desc())))
            if not attempts or not attempts[0].output_directory:
                return None
            attempt = attempts[0]
            directory = Path(attempt.output_directory)
            expected = (self.output_root / data.creator_id / data.series_id / run.id
                        / f"revision-{revision.revision_number:03d}" / f"attempt-{attempt.attempt_number:03d}")

        # Do not trust a DB path or follow a symlink while resolving the run-owned attempt.
        if (not expected.resolve().is_relative_to(self.output_root.resolve())
                or directory.is_symlink() or directory.resolve() != expected.resolve() or not directory.is_dir()):
            raise ValueError("Attempt 目录与 Run 投影不匹配。")
        cursor = expected.absolute()
        while cursor != self.output_root.absolute():
            if cursor.is_symlink():
                raise ValueError("Attempt 路径包含符号链接。")
            cursor = cursor.parent
        partial_root = directory / "partial-images"
        if partial_root.is_symlink():
            raise ValueError("逐页图片目录为符号链接。")
        prompt_path = directory / "production_request.txt"
        prompt_limit = 2_000_000 if production_protocol == "native-v1" else 1_000_000
        if prompt_path.is_symlink() or not prompt_path.is_file() or prompt_path.stat().st_size > prompt_limit:
            return None
        if production_protocol == "native-v1":
            from creatoros.delivery.image import load_checkpoint

            checkpoint = load_checkpoint(directory)
        else:
            from creatoros.integrations.skill_pair import SkillPair
            from creatoros.integrations.visual_production import input_digest, load_checkpoint

            pair = SkillPair.model_validate(data.composition)
            skill_refs = [(pair.mind.name, directory / "skills" / "mind" / "SKILL.md"),
                          (pair.production.name, directory / "skills" / "production" / "SKILL.md")]
            if any(path.is_symlink() or not path.is_file() for _, path in skill_refs):
                return None
            digest = input_digest(prompt_path.read_text(encoding="utf-8"), skill_refs)
            checkpoint = load_checkpoint(directory, digest)
        if checkpoint is None:
            return None
        if production_protocol == "native-v1":
            self._verified_partial_pages(directory, checkpoint, production_protocol)
        return directory, checkpoint, production_protocol


def _safe_url(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        return value if parsed.scheme in {"https", "http"} and parsed.hostname and not parsed.username and not parsed.password else None
    except ValueError:
        return None
