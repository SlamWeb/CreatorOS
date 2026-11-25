from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import load_only
from creatoros.integrations.production_progress import ProductionProgress

from creatoros.storage import (
    ContentAttempt,
    ContentRevision,
    ContentRun,
    ContentRunStatus,
    Creator,
    Database,
    ManualPublication,
    PublicationMetric,
    PendingOperation,
    PendingOperationStatus,
    ProductionTask,
    Series,
    Topic,
    TopicRemoval,
)

from .schemas import (
    AttemptView,
    CreatorDirectoryItem,
    CreatorDirectoryView,
    CreatorView,
    OverviewCounts,
    OverviewView,
    PageInfo,
    PageResponse,
    PendingOperationView,
    RevisionView,
    RunDetail,
    RunSummary,
    ManualPublicationView,
    PublicationMetricView,
    SeriesView,
    SeriesPreviewView,
    TopicView,
)
from .topic_mutations import block_reasons, topic_run_actions, topic_runs, topic_view


_ACTIONABLE_OPERATION_STATUSES = {
    PendingOperationStatus.AWAITING_APPROVAL,
    PendingOperationStatus.NEEDS_CLARIFICATION,
    PendingOperationStatus.UNSUPPORTED,
    PendingOperationStatus.STALE,
}
_ATTENTION_RUN_STATUSES = {
    ContentRunStatus.INTERRUPTED,
    ContentRunStatus.FAILED,
}
_ACTIVE_RUN_STATUSES = {ContentRunStatus.PRODUCING, ContentRunStatus.VALIDATING}


def _visible_topic():
    return Topic.id.not_in(select(TopicRemoval.topic_id))


def _runs_by_topic(runs):
    grouped = defaultdict(list)
    for run in runs:
        grouped[run.topic_id].append(run)
    return grouped


def _visible_tasks_by_topic(session, topic_ids):
    grouped = defaultdict(list)
    for task in session.scalars(select(ProductionTask).options(load_only(
        ProductionTask.id, ProductionTask.topic_id, ProductionTask.collection_id
    )).where(ProductionTask.topic_id.in_(topic_ids), ProductionTask.archived_at.is_(None))):
        grouped[task.topic_id].append(task)
    return grouped


def _library_runs():
    return select(ContentRun).options(load_only(
        ContentRun.id, ContentRun.topic_id, ContentRun.task_id, ContentRun.status,
        ContentRun.version, ContentRun.retryable, ContentRun.created_at, ContentRun.updated_at,
    ))


_CARD_DIGEST = re.compile(r"[a-f0-9]{64}")


def _recorded_cover(run_id, revision_id, digest, first_card, count, width):
    if not isinstance(first_card, dict) or type(count) is not int or count < 1:
        return {}
    order, checksum = first_card.get("order"), first_card.get("sha256")
    if (type(order) is not int or order < 1 or not isinstance(digest, str) or not _CARD_DIGEST.fullmatch(digest)
            or not isinstance(checksum, str) or not _CARD_DIGEST.fullmatch(checksum)):
        return {}
    card = f"/api/runs/{run_id}/revisions/{revision_id}/cards/{order}"
    query = f"digest={digest}&checksum={checksum}"
    result = {"cover_url": f"{card}?{query}", "preview_url": f"{card}/preview?{query}&width={width}",
              "card_count": count}
    for dimension in ("width", "height"):
        value = first_card.get(dimension)
        if type(value) is int and value > 0:
            result[f"preview_{dimension}"] = value
    return result


def _recorded_cover_query():
    return select(
        ContentRun.id, ContentRevision.id.label("revision_id"), ContentRevision.artifact_digest,
        ContentRevision.validation_json["images"][0].as_json().label("first_card"),
        ContentRevision.validation_json["card_count"].as_json().label("card_count"),
    ).select_from(ContentRun).join(
        ContentRevision, (ContentRevision.content_run_id == ContentRun.id)
        & (ContentRevision.revision_number == ContentRun.active_revision_number),
    ).where(ContentRevision.artifact_directory != "", ContentRevision.artifact_digest.is_not(None))


def _error_message(value: str | None) -> str | None:
    if not value:
        return None
    # Error text is useful in the inspector, but an API response must not reveal
    # the workstation's absolute paths or an unbounded subprocess dump.
    sanitized = re.sub(r"(?i)(?:[A-Z]:\\|/)[^\s'\"]+", "<local-path>", value)
    return sanitized[:500]


def _timestamp(value):
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


class StudioQueryService:
    """Builds explicit read models; no query can start or recover a run."""

    def __init__(self, database: Database, *, artifacts=None, discussions=None):
        self.database = database
        self.artifacts = artifacts
        self.discussions = discussions

    def health_database(self) -> None:
        with self.database.session() as session:
            session.scalar(select(1))

    def creator_directory(self) -> CreatorDirectoryView:
        """Read only account identities in one statement for the local switcher."""
        with self.database.session() as session:
            rows = session.execute(
                select(Creator.id, Creator.display_name).where(Creator.is_active.is_(True)).order_by(Creator.created_at, Creator.id)
            ).all()
            return CreatorDirectoryView(items=[CreatorDirectoryItem(id=row.id, display_name=row.display_name) for row in rows])

    def list_creators(self, *, offset: int, limit: int, archived: bool = False) -> PageResponse[CreatorView]:
        with self.database.session() as session:
            total = int(session.scalar(select(func.count()).select_from(Creator).where(Creator.is_active.is_(not archived))) or 0)
            creators = list(
                session.scalars(
                    select(Creator)
                    .where(Creator.is_active.is_(not archived))
                    .order_by(Creator.created_at, Creator.id)
                    .offset(offset)
                    .limit(limit)
                )
            )
            series = list(session.scalars(select(Series).order_by(Series.created_at, Series.id)))
            topics = list(session.scalars(select(Topic).where(_visible_topic()).order_by(Topic.position, Topic.id)))
            runs = list(session.scalars(select(ContentRun).order_by(ContentRun.updated_at.desc())))
            return PageResponse(
                items=self._creator_views(session, creators, series, topics, runs),
                page=PageInfo(offset=offset, limit=limit, total=total),
            )

    def get_creator(self, creator_id: str) -> CreatorView | None:
        with self.database.session() as session:
            creator = session.get(Creator, creator_id)
            if creator is None:
                return None
            series = list(
                session.scalars(
                    select(Series)
                    .where(Series.creator_id == creator_id, Series.is_active.is_(True))
                    .order_by(Series.created_at, Series.id)
                )
            )
            topics = list(
                session.scalars(
                    select(Topic)
                    .where(Topic.series_id.in_([item.id for item in series]), _visible_topic())
                    .order_by(Topic.position, Topic.id)
                )
            ) if series else []
            runs = list(session.scalars(select(ContentRun).order_by(ContentRun.updated_at.desc())))
            return self._creator_views(session, [creator], series, topics, runs)[0]

    def list_series(self, *, archived: bool = False, preview: bool = False) -> list[SeriesView]:
        """全部栏目（含未分配账号的），供创作空间三栏使用。"""
        with self.database.session() as session:
            statement = select(Series).outerjoin(Creator).where(Series.is_active.is_(not archived))
            if not archived:
                statement = statement.where(Series.creator_id.is_(None) | Creator.is_active.is_(True))
            series = list(session.scalars(statement.order_by(Series.created_at, Series.id)))
            return self._series_views(session, series, preview=preview)

    def archived_series(self, creator_id: str) -> list[SeriesView]:
        with self.database.session() as session:
            if session.get(Creator, creator_id) is None:
                raise ValueError("账号不存在。")
            rows = list(session.scalars(select(Series).where(
                Series.creator_id == creator_id, Series.is_active.is_(False)).order_by(Series.created_at, Series.id)))
            return self._series_views(session, rows)

    def get_series(self, series_id: str) -> SeriesView | None:
        with self.database.session() as session:
            series = session.get(Series, series_id)
            if series is None:
                return None
            return self._series_views(session, [series])[0]

    def _series_views(self, session, series, *, preview=False, topics=None, runs=None) -> list[SeriesView]:
        if not series:
            return []
        series_ids = [item.id for item in series]
        topic_scope = (Topic.series_id.in_(series_ids), _visible_topic())
        if topics is None:
            topics = list(session.scalars(select(Topic).options(load_only(
                Topic.id, Topic.series_id, Topic.status)).where(*topic_scope)))
        if runs is None:
            runs = session.scalars(_library_runs().join(Topic).where(*topic_scope)) if topics else []
        by_series = defaultdict(list)
        for topic in topics:
            by_series[topic.series_id].append(topic)
        tasks = _visible_tasks_by_topic(session, select(Topic.id).where(*topic_scope)) if topics else {}
        runs = _runs_by_topic(runs)
        covers = self._series_preview_projection(session, series_ids) if preview and self.artifacts is not None else {}
        return [self._series_view(item, by_series[item.id], runs, tasks, covers.get(item.id)) for item in series]

    @staticmethod
    def _series_preview_projection(session, series_ids):
        rows = session.execute(
            _recorded_cover_query().add_columns(Topic.series_id).join(Topic, ContentRun.topic_id == Topic.id)
            .join(Series, Series.id == Topic.series_id)
            .outerjoin(ProductionTask, ContentRun.task_id == ProductionTask.id)
            .where(Series.id.in_(series_ids), _visible_topic(),
                   ContentRun.input_snapshot_json["creator_id"].as_string() == Series.creator_id,
                   ContentRun.input_snapshot_json["series_id"].as_string() == Series.id,
                   ContentRun.input_snapshot_json["topic_id"].as_string() == Topic.id,
                   ContentRevision.production_input_json["creator_id"].as_string() == Series.creator_id,
                   ContentRevision.production_input_json["series_id"].as_string() == Series.id,
                   ContentRevision.production_input_json["topic_id"].as_string() == Topic.id,
                   (ContentRun.task_id.is_(None) | (ProductionTask.archived_at.is_(None)
                                                 & (ProductionTask.topic_id == Topic.id))))
            .order_by(Topic.series_id, ContentRun.created_at.desc(), ContentRun.id.desc())
        )
        covers = {}
        for run_id, revision_id, digest, first_card, count, series_id in rows:
            if series_id not in covers:
                cover = _recorded_cover(run_id, revision_id, digest, first_card, count, 96)
                if cover:
                    covers[series_id] = cover["preview_url"]
        return covers

    def list_topics(
        self, series_id: str, *, offset: int, limit: int
    ) -> PageResponse[TopicView] | None:
        with self.database.session() as session:
            if session.get(Series, series_id) is None:
                return None
            total = int(
                session.scalar(
                    select(func.count()).select_from(Topic).where(Topic.series_id == series_id, _visible_topic())
                )
                or 0
            )
            topics = list(
                session.scalars(
                    select(Topic)
                    .where(Topic.series_id == series_id, _visible_topic())
                    .order_by(Topic.position, Topic.created_at, Topic.id)
                    .offset(offset)
                    .limit(limit)
                )
            )
            topic_ids = [item.id for item in topics]
            runs = list(
                session.scalars(
                    _library_runs()
                    .where(ContentRun.topic_id.in_(topic_ids))
                    .order_by(ContentRun.updated_at.desc())
                )
            ) if topic_ids else []
            return PageResponse(
                items=self._topic_views(session, topics, runs),
                page=PageInfo(offset=offset, limit=limit, total=total),
            )

    def get_topic(self, topic_id: str) -> TopicView | None:
        with self.database.session() as session:
            topic = session.get(Topic, topic_id)
            if topic is None or session.get(TopicRemoval, topic_id) is not None:
                return None
            runs = list(session.scalars(_library_runs().where(ContentRun.topic_id == topic_id)))
            return self._topic_views(session, [topic], runs)[0]

    def _topic_views(self, session, topics, runs):
        from creatoros.storage.models import ProductionQueueItem
        queue_rows = session.scalars(select(ProductionQueueItem).join(
            ContentRevision, ProductionQueueItem.revision_id == ContentRevision.id).join(
            ContentRun, ProductionQueueItem.run_id == ContentRun.id).where(
            ContentRun.id.in_([run.id for run in runs]),
            ContentRevision.revision_number == ContentRun.active_revision_number)) if runs else []
        queue_by_run = {item.run_id: item for item in queue_rows}
        pending_ids = session.scalars(select(ProductionQueueItem.id).where(
            ProductionQueueItem.status == "pending").order_by(
            ProductionQueueItem.submitted_at, ProductionQueueItem.id)) if queue_by_run else []
        pending_positions = {queue_id: position for position, queue_id in enumerate(pending_ids, 1)}
        reasons = block_reasons(session, topics, runs, self.discussions)
        tasks_by_topic = _visible_tasks_by_topic(session, [topic.id for topic in topics]) if topics else {}
        runs_by_topic = _runs_by_topic(runs)
        items = []
        for topic in topics:
            view = topic_view(topic, runs_by_topic[topic.id], visible_tasks=tasks_by_topic[topic.id],
                              management_actions=["get"] if topic.id in reasons else ["get", "update", "remove"])
            queue = queue_by_run.get(view.existing_run_id)
            if queue is not None:
                view.production_queue_status = queue.status
                view.production_queue_position = pending_positions.get(queue.id)
                if queue.status in {"pending", "running"}:
                    view.available_actions = [action for action in view.available_actions if action != "start"]
                elif queue.status == "needs_attention" and view.existing_run_status == "queued":
                    view.available_actions = ["resume", "view"]
            items.append(view)
        return items

    def topic_creation_times(self, series_id: str) -> dict[str, datetime]:
        with self.database.session() as session:
            return dict(session.execute(select(Topic.id, Topic.created_at).where(
                Topic.series_id == series_id, _visible_topic())).all())

    def topic_library_index(self, series_id, *, order, filter_production):
        """Read only the ordering and filter keys, before hydrating any topic views."""
        with self.database.session() as session:
            series = session.get(Series, series_id)
            if series is None:
                return None
            scope = (Topic.series_id == series_id, _visible_topic())
            topics = session.execute(select(Topic.id, Topic.created_at, Topic.updated_at).where(
                *scope).order_by(Topic.position, Topic.created_at, Topic.id)).all()
            if not topics:
                return series, [], {}, {}
            by_topic = {}
            if order == "recent" or filter_production:
                by_topic = _runs_by_topic(session.scalars(_library_runs().join(Topic).where(*scope)))
            activity = {}
            if order == "created":
                activity = {topic.id: topic.created_at for topic in topics}
            elif order == "recent":
                for topic in topics:
                    latest = max(by_topic[topic.id], key=lambda run: (run.created_at, run.id), default=None)
                    activity[topic.id] = max(topic.created_at, topic.updated_at, latest.updated_at if latest else topic.updated_at)
            display_runs = {}
            if filter_production:
                tasks_by_topic = _visible_tasks_by_topic(session, select(Topic.id).where(*scope))
                for topic in topics:
                    run, preview, _, _ = topic_runs(by_topic[topic.id], tasks_by_topic[topic.id])
                    chosen = preview or run
                    if chosen:
                        display_runs[topic.id] = chosen.id
            return series, [topic.id for topic in topics], activity, display_runs

    def topic_library_page(self, series_id, topic_ids):
        if not topic_ids:
            return {}
        with self.database.session() as session:
            topics = list(session.scalars(select(Topic).where(
                Topic.series_id == series_id, Topic.id.in_(topic_ids), _visible_topic())))
            runs = list(session.scalars(_library_runs().where(
                ContentRun.topic_id.in_([topic.id for topic in topics])))) if topics else []
            return {topic.id: topic.model_dump(mode="json") for topic in self._topic_views(session, topics, runs)}

    def topic_activity_times(self, series_id: str) -> dict[str, datetime]:
        """Read-only sort keys; latest Run matches the card's Run selection."""
        with self.database.session() as session:
            topics = session.execute(select(Topic.id, Topic.created_at, Topic.updated_at).where(
                Topic.series_id == series_id, _visible_topic())).all()
            activity = {topic_id: max(created, updated) for topic_id, created, updated in topics}
            runs = session.execute(select(ContentRun.topic_id, ContentRun.updated_at).join(Topic).where(
                Topic.series_id == series_id, _visible_topic()).order_by(
                    ContentRun.created_at.desc(), ContentRun.id.desc())).all()
            seen = set()
            for topic_id, updated in runs:
                if topic_id not in seen:
                    activity[topic_id] = max(activity[topic_id], updated)
                    seen.add(topic_id)
            return activity

    def list_runs(
        self,
        *,
        offset: int,
        limit: int,
        status: ContentRunStatus | None = None,
        creator_id: str | None = None,
        series_id: str | None = None,
    ) -> PageResponse[RunSummary]:
        with self.database.session() as session:
            statement = select(ContentRun).join(Topic).join(Series).join(Creator)
            count_statement = select(func.count(ContentRun.id)).select_from(ContentRun).join(Topic).join(Series).join(Creator)
            if status is not None:
                statement = statement.where(ContentRun.status == status)
                count_statement = count_statement.where(ContentRun.status == status)
            if creator_id is not None:
                statement = statement.where(Series.creator_id == creator_id)
                count_statement = count_statement.where(Series.creator_id == creator_id)
            if series_id is not None:
                statement = statement.where(Series.id == series_id)
                count_statement = count_statement.where(Series.id == series_id)
            total = int(session.scalar(count_statement) or 0)
            rows = list(
                session.execute(
                    statement.order_by(ContentRun.updated_at.desc(), ContentRun.id).offset(offset).limit(limit)
                ).scalars()
            )
            creator_by_id = {item.id: item for item in session.scalars(select(Creator))}
            series_by_id = {item.id: item for item in session.scalars(select(Series))}
            topics_by_id = {item.id: item for item in session.scalars(select(Topic))}
            removed = set(session.scalars(select(TopicRemoval.topic_id)))
            latest = self._latest_run_ids(session)
            return PageResponse(
                items=[self._run_summary(run, creator_by_id, series_by_id, topics_by_id,
                                         removed=run.topic_id in removed, latest_run_id=latest.get((run.topic_id, run.task_id))) for run in rows],
                page=PageInfo(offset=offset, limit=limit, total=total),
            )

    def topic_production_projection(self, run_ids: list[str], *, include_input=True) -> dict[str, dict[str, Any]]:
        """Current task input and recorded final delivery, one bulk read, no file I/O."""
        if not run_ids:
            return {}
        statement = select(ContentRun.id, ContentRevision.artifact_directory, ContentRevision.artifact_digest,
                           ContentRevision.validation_json).outerjoin(ContentRevision,
                (ContentRevision.content_run_id == ContentRun.id)
                & (ContentRevision.revision_number == ContentRun.active_revision_number))
        if include_input:
            statement = statement.add_columns(ContentRevision.production_input_json, ContentRun.input_snapshot_json)
        with self.database.session() as session:
            result = {}
            for run_id, directory, digest, validation, *inputs in session.execute(
                    statement.where(ContentRun.id.in_(set(run_ids)))):
                delivered = bool(directory and digest and isinstance(validation, dict) and validation.get("images")
                                 and validation.get("card_count", 0) > 0)
                row = {"production_state": "produced" if delivered else "unproduced"}
                if include_input:
                    row["input"] = inputs[0] or inputs[1]
                result[run_id] = row
            return result

    def topic_preview_projection(self, run_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Advertise recorded covers without opening the artifact or its images."""
        if self.artifacts is None or not run_ids:
            return {}
        with self.database.session() as session:
            return {run_id: _recorded_cover(run_id, revision_id, digest, first_card, count, 480)
                    for run_id, revision_id, digest, first_card, count in session.execute(
                        _recorded_cover_query().where(ContentRun.id.in_(set(run_ids))))}

    def topic_cover_projection(self, run_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Project validated covers for a library page with one bulk DB read."""
        if self.artifacts is None or not run_ids:
            return {}
        wanted = set(run_ids)
        with self.database.session() as session:
            rows = session.execute(
                select(ContentRun, ContentRevision, ContentAttempt)
                .join(
                    ContentRevision,
                    (ContentRevision.content_run_id == ContentRun.id)
                    & (ContentRevision.revision_number == ContentRun.active_revision_number),
                )
                .outerjoin(ContentAttempt, ContentAttempt.revision_id == ContentRevision.id)
                .where(ContentRun.id.in_(wanted))
            ).all()

        grouped: dict[str, tuple[ContentRun, ContentRevision, list[ContentAttempt]]] = {}
        for run, revision, attempt in rows:
            current = grouped.setdefault(run.id, (run, revision, []))
            if attempt is not None:
                current[2].append(attempt)
        result = {}
        for run_id, (run, revision, attempts) in grouped.items():
            result[run_id] = self.artifacts.cover_projection(run, revision, attempts)
        return result

    def get_run(self, run_id: str) -> RunDetail | None:
        with self.database.session() as session:
            run = session.get(ContentRun, run_id)
            if run is None:
                return None
            creator = session.get(Creator, run.input_snapshot_json.get("creator_id", ""))
            series = session.get(Series, run.input_snapshot_json.get("series_id", ""))
            topic = session.get(Topic, run.topic_id)
            summary = self._run_summary(
                run,
                {creator.id: creator} if creator else {},
                {series.id: series} if series else {},
                {topic.id: topic} if topic else {},
                removed=session.get(TopicRemoval, run.topic_id) is not None,
                latest_run_id=self._latest_run_ids(session, run.topic_id).get((run.topic_id, run.task_id)),
            )
            revisions = list(
                session.scalars(
                    select(ContentRevision)
                    .where(ContentRevision.content_run_id == run_id)
                    .order_by(ContentRevision.revision_number)
                )
            )
            attempts = list(
                session.scalars(
                    select(ContentAttempt).where(
                        ContentAttempt.revision_id.in_([item.id for item in revisions])
                    )
                )
            ) if revisions else []
            attempts_by_revision: dict[str, list[ContentAttempt]] = {}
            for attempt in attempts:
                attempts_by_revision.setdefault(attempt.revision_id, []).append(attempt)
            snapshot = dict(run.input_snapshot_json)
            if snapshot.get("execution_spec"):
                from creatoros.runs.task_contracts import TaskExecutionSpec
                snapshot["execution_spec"] = TaskExecutionSpec.model_validate(snapshot["execution_spec"]).public_dict()
            if snapshot.get("task_references"):
                ref = snapshot["task_references"]
                snapshot["task_references"] = {**ref, "images": [
                    {key: value for key, value in image.items() if key != "path"}
                    for image in ref["images"]]}
            detail = RunDetail(
                **summary.model_dump(),
                input_snapshot=snapshot,
                producer_thread_id=run.producer_thread_id,
                revisions=[
                    self._revision_view(revision, attempts_by_revision.get(revision.id, []))
                    for revision in revisions
                ],
                events_url=f"/api/runs/{run_id}/events",
                production_progress=self._production_progress(run, revisions, attempts),
            )
            publication = session.scalar(select(ManualPublication).where(ManualPublication.content_run_id == run_id))
            if publication is not None:
                metrics = list(session.scalars(select(PublicationMetric).where(
                    PublicationMetric.publication_id == publication.id
                ).order_by(PublicationMetric.measured_at, PublicationMetric.id)))
                detail.publication = ManualPublicationView(
                    id=publication.id, platform=publication.platform, post_url=publication.post_url,
                    published_at=_timestamp(publication.published_at), recorded_at=_timestamp(publication.recorded_at),
                    metrics=[PublicationMetricView(
                        id=item.id, views=item.views, likes=item.likes, favorites=item.favorites,
                        comments=item.comments, shares=item.shares, measured_at=_timestamp(item.measured_at),
                    ) for item in metrics],
                )
        if self.artifacts is not None:
            for revision in detail.revisions:
                if revision.artifact_available or revision.artifact_digest:
                    for key, value in self.artifacts.projection(run_id, revision.id).items():
                        setattr(revision, key, value)
            detail.partial_cards = self.artifacts.partial_cards(run_id)
        return detail

    def _production_progress(self, run, revisions, attempts) -> ProductionProgress | None:
        if self.artifacts is None:
            return None
        revision = next((r for r in revisions if r.revision_number == run.active_revision_number), None)
        current = [a for a in attempts if revision and a.revision_id == revision.id]
        if not current:
            return None
        attempt = max(current, key=lambda a: a.attempt_number)
        if not attempt.output_directory:
            return None
        base = self.artifacts.output_root
        data = run.input_snapshot_json
        expected = (base / data.get("creator_id", "") / data.get("series_id", "") / run.id
                    / f"revision-{revision.revision_number:03d}" / f"attempt-{attempt.attempt_number:03d}")
        root = Path(attempt.output_directory)
        path = root / "production_progress.json"
        try:
            if (root.is_symlink() or root.resolve() != expected.resolve()
                    or not path.resolve().is_relative_to(base)
                    or path.is_symlink() or path.stat().st_size > 16_384):
                return None
            progress = ProductionProgress.model_validate_json(path.read_text(encoding="utf-8"))
            # Files describe worker activity; the persisted Run owns business state.
            # A stale heartbeat/progress file must not resurrect stopped work.
            terminal = {
                ContentRunStatus.AWAITING_APPROVAL: "completed", ContentRunStatus.APPROVED: "completed",
                ContentRunStatus.FAILED: "failed", ContentRunStatus.INTERRUPTED: "interrupted",
                ContentRunStatus.CANCELLED: "interrupted",
            }.get(run.status)
            if terminal is not None:
                progress.status = terminal
                progress.activity = "completed" if terminal == "completed" else "failed"
            return progress
        except (OSError, ValueError):
            # Legacy/malformed telemetry must never prevent access to the actual Run.
            return None

    def list_operations(self, *, offset: int, limit: int) -> PageResponse[PendingOperationView]:
        with self.database.session() as session:
            statement = (
                select(PendingOperation)
                .where(PendingOperation.status.in_(_ACTIONABLE_OPERATION_STATUSES))
                .order_by(PendingOperation.updated_at.desc(), PendingOperation.id)
            )
            total = int(
                session.scalar(
                    select(func.count()).select_from(PendingOperation).where(
                        PendingOperation.status.in_(_ACTIONABLE_OPERATION_STATUSES)
                    )
                )
                or 0
            )
            items = list(session.scalars(statement.offset(offset).limit(limit)))
            return PageResponse(
                items=[self._operation_view(item, include_token=False) for item in items],
                page=PageInfo(offset=offset, limit=limit, total=total),
            )

    def get_operation(self, operation_id: str) -> PendingOperationView | None:
        with self.database.session() as session:
            operation = session.get(PendingOperation, operation_id)
            if operation is None:
                return None
            return self._operation_view(operation, include_token=True)

    def overview(self) -> OverviewView:
        with self.database.session() as session:
            creators = list(session.scalars(select(Creator).order_by(Creator.created_at, Creator.id)))
            series = list(session.scalars(select(Series).order_by(Series.created_at, Series.id)))
            topics = list(session.scalars(select(Topic).order_by(Topic.position, Topic.id)))
            runs = list(session.scalars(select(ContentRun).order_by(ContentRun.updated_at.desc(), ContentRun.id)))
            operations = list(
                session.scalars(
                    select(PendingOperation)
                    .where(PendingOperation.status.in_(_ACTIONABLE_OPERATION_STATUSES))
                    .order_by(PendingOperation.updated_at.desc(), PendingOperation.id)
                )
            )
            removed = set(session.scalars(select(TopicRemoval.topic_id)))
            creator_views = self._creator_views(session, creators, series, [t for t in topics if t.id not in removed], runs)
            creator_by_id = {item.id: item for item in creators}
            series_by_id = {item.id: item for item in series}
            topics_by_id = {item.id: item for item in topics}
            runs = [run for run in runs if run.topic_id not in removed]
            latest = self._latest_run_ids(session)
            run_views = [self._run_summary(run, creator_by_id, series_by_id, topics_by_id,
                latest_run_id=latest.get((run.topic_id, run.task_id))) for run in runs]
            counts = OverviewCounts(
                creator_count=len(creators),
                active_creator_count=sum(item.is_active for item in creators),
                series_count=len(series),
                active_series_count=sum(item.is_active for item in series),
                producing_count=sum(run.status in _ACTIVE_RUN_STATUSES for run in runs),
                awaiting_approval_count=sum(run.status is ContentRunStatus.AWAITING_APPROVAL for run in runs),
            )
            return OverviewView(
                counts=counts,
                creators=creator_views,
                needs_attention=[item for item in run_views if item.status in {status.value for status in _ATTENTION_RUN_STATUSES}],
                producing=[item for item in run_views if item.status in {status.value for status in _ACTIVE_RUN_STATUSES}],
                awaiting_approval=[item for item in run_views if item.status == ContentRunStatus.AWAITING_APPROVAL.value],
                pending_operations=[self._operation_view(item, include_token=False) for item in operations],
            )

    def _creator_views(self, session, creators, series, topics, runs) -> list[CreatorView]:
        creator_ids = {creator.id for creator in creators}
        active = [item for item in series if item.is_active and item.creator_id in creator_ids]
        series_by_creator = defaultdict(list)
        for item in self._series_views(session, active, topics=topics, runs=runs):
            series_by_creator[item.creator_id].append(item)
        return [
            CreatorView(
                id=creator.id,
                display_name=creator.display_name,
                platform=creator.platform.value,
                account_handle=creator.account_handle,
                timezone=creator.timezone,
                daily_content_limit=creator.daily_content_limit,
                is_active=creator.is_active,
                series=series_by_creator[creator.id],
            )
            for creator in creators
        ]

    @staticmethod
    def _series_view(series: Series, topics, runs_by_topic, tasks_by_topic, preview_url) -> SeriesView:
        runs = [run for topic in topics for run in runs_by_topic[topic.id]]
        latest_status = max(runs, key=lambda run: (run.created_at, run.id)).status.value if runs else None
        available = 0
        for topic in topics:
            run, _, task_count, _ = topic_runs(runs_by_topic[topic.id], tasks_by_topic[topic.id])
            available += "start" in topic_run_actions(topic, run, task_count)
        view = SeriesView(
            id=series.id,
            creator_id=series.creator_id,
            name=series.name,
            description=series.description,
            audience=series.audience,
            skill_name=series.skill_name,
            mind_skill_id=series.mind_skill_id,
            production_skill_id=series.production_skill_id,
            revision=series.revision,
            is_active=series.is_active,
            topic_count=len(topics),
            available_topic_count=available,
            latest_run_status=latest_status,
        )
        return SeriesPreviewView(**view.model_dump(), preview_url=preview_url) if preview_url else view

    @staticmethod
    def _latest_run_ids(session, topic_id=None):
        statement = select(ContentRun.topic_id, ContentRun.task_id, ContentRun.id).order_by(ContentRun.created_at.desc(), ContentRun.id.desc())
        if topic_id is not None:
            statement = statement.where(ContentRun.topic_id == topic_id)
        latest = {}
        for topic, task_id, run_id in session.execute(statement):
            latest.setdefault((topic, task_id), run_id)
        return latest

    def _run_summary(self, run, creators, series_by_id, topics_by_id, *, removed: bool = False, latest_run_id=None) -> RunSummary:
        snapshot = run.input_snapshot_json or {}
        collection_id = None
        if run.task_id:
            from sqlalchemy.orm import object_session
            from creatoros.storage import ProductionTask
            session = object_session(run)
            task = session.get(ProductionTask, run.task_id) if session else None
            collection_id = task.collection_id if task else None
        creator = creators.get(snapshot.get("creator_id"))
        series = series_by_id.get(snapshot.get("series_id"))
        topic = topics_by_id.get(run.topic_id)
        workspace_archived = bool((creator and not creator.is_active)
                                  or (series and (not series.is_active or (series.creator and not series.creator.is_active))))
        read_only = workspace_archived or removed or (latest_run_id and latest_run_id != run.id)
        cover_url, card_count = None, None
        if self.artifacts is not None:
            revision = next((item for item in run.revisions if item.revision_number == run.active_revision_number), None)
            validation = revision.validation_json if revision else None
            if validation and validation.get("images"):
                info = validation["images"][0]
                card_count = validation.get("card_count")
                if info.get("sha256") and revision.artifact_digest:
                    cover_url = f"/api/runs/{run.id}/revisions/{revision.id}/cards/{info['order']}?digest={revision.artifact_digest}&checksum={info['sha256']}"
        return RunSummary(
            id=run.id,
            task_kind=(snapshot.get("execution_spec") or {}).get("kind", "image"),
            task_id=run.task_id,
            production_collection_id=collection_id,
            latest_run_id=latest_run_id or run.id,
            creator_id=snapshot.get("creator_id", series.creator_id if series else ""),
            creator_name=creator.display_name if creator else snapshot.get("creator_id", "unknown"),
            series_id=snapshot.get("series_id", series.id if series else ""),
            series_name=series.name if series else snapshot.get("series_name", "unknown"),
            topic_id=run.topic_id,
            topic_title=snapshot.get("topic_title", topic.title if topic else run.topic_id),
            status=run.status.value,
            version=run.version,
            active_revision_number=run.active_revision_number,
            updated_at=_timestamp(run.updated_at),
            completed_at=_timestamp(run.completed_at),
            heartbeat_at=_timestamp(run.heartbeat_at),
            lease_expires_at=_timestamp(run.lease_expires_at),
            retryable=run.retryable,
            error_stage=run.failure_stage,
            error_type=run.error_type,
            error_message=_error_message(run.error_message),
            allowed_actions=["view"] if read_only else StudioQueryService._run_actions(run),
            workspace_archived=workspace_archived,
            cover_url=cover_url,
            card_count=card_count,
        )

    @staticmethod
    def _run_actions(run: ContentRun) -> list[str]:
        if run.input_snapshot_json.get("production_protocol") == "external-import":
            return ["approve", "cancel"] if run.status is ContentRunStatus.AWAITING_APPROVAL else ["view"]
        if run.status is ContentRunStatus.QUEUED:
            return ["execute", "cancel"]
        if run.status is ContentRunStatus.PRODUCING:
            return ["view", "cancel"]
        if run.status is ContentRunStatus.INTERRUPTED or (run.status is ContentRunStatus.FAILED and run.retryable):
            return ["resume", "revise", "cancel", "fresh"]
        if run.status is ContentRunStatus.AWAITING_APPROVAL:
            return ["approve", "revise", "cancel", "fresh"]
        if run.status is ContentRunStatus.FAILED:
            return ["revise", "cancel", "fresh"]
        if run.status in {ContentRunStatus.APPROVED, ContentRunStatus.CANCELLED}:
            return ["view", "fresh"]
        return ["view"]

    @staticmethod
    def _revision_view(revision, attempts: list[ContentAttempt]) -> RevisionView:
        artifact_dir = revision.artifact_directory
        spec = (revision.production_input_json or {}).get("execution_spec") or {}
        manifest = Path(artifact_dir) / ("video_artifact.json" if spec.get("kind") == "video" else "social_content_pack.json") if artifact_dir else None
        return RevisionView(
            id=revision.id,
            revision_number=revision.revision_number,
            instruction=revision.instruction,
            artifact_available=bool(manifest and manifest.is_file()),
            artifact_digest=revision.artifact_digest,
            validation=revision.validation_json,
            validated_at=_timestamp(revision.validated_at),
            approved_at=_timestamp(revision.approved_at),
            attempts=[StudioQueryService._attempt_view(item) for item in sorted(attempts, key=lambda item: item.attempt_number)],
        )

    @staticmethod
    def _attempt_view(attempt: ContentAttempt) -> AttemptView:
        return AttemptView(
            id=attempt.id,
            attempt_number=attempt.attempt_number,
            status=attempt.status.value,
            producer_thread_id=attempt.producer_thread_id,
            has_output=bool(attempt.output_directory),
            usage=attempt.usage_json,
            trace_available=bool(attempt.trace_ref),
            error_type=attempt.error_type,
            error_message=_error_message(attempt.error_message),
            started_at=_timestamp(attempt.started_at),
            heartbeat_at=_timestamp(attempt.heartbeat_at),
            completed_at=_timestamp(attempt.completed_at),
            duration_ms=attempt.duration_ms,
        )

    def _operation_view(self, operation: PendingOperation, *, include_token: bool) -> PendingOperationView:
        preview = None
        if operation.preview_json:
            # Historical previews have only IDs. Enrich display without renewing approval.
            draft_topics = {topic["topic_id"]: topic for op in (operation.plan_json or {}).get("operations", [])
                            for topic in op.get("topics", [])}
            changes = []
            with self.database.session() as session:
                for raw in operation.preview_json.get("changes", []):
                    change = {key: raw.get(key) for key in ("action", "series_id", "before_order", "after_order")}
                    series = session.get(Series, raw["series_id"])
                    creator = session.get(Creator, series.creator_id) if series else None
                    change["series_name"] = raw.get("series_name") or (series.name if series else "历史栏目")
                    change["creator_name"] = raw.get("creator_name") or (creator.display_name if creator else None)
                    for side in ("before", "after"):
                        snapshots = {item["topic_id"]: item for item in raw.get(f"{side}_topics", [])}
                        result = []
                        for topic_id in raw[f"{side}_order"]:
                            topic = session.get(Topic, topic_id)
                            data = snapshots.get(topic_id) or draft_topics.get(topic_id) or {}
                            result.append({"topic_id": topic_id, "title": data.get("title") or (topic.title if topic else f"历史选题 {topic_id}"),
                                           "brief": data.get("brief", topic.brief if topic else None)})
                        change[f"{side}_topics"] = result
                    changes.append(change)
            preview = {"changes": changes}
        return PendingOperationView(
            id=operation.id,
            status=operation.status.value,
            decision_status=operation.decision_status,
            revision=operation.revision,
            version=operation.version,
            request_text=operation.request_text,
            scope_series_id=operation.scope_series_id,
            research_selection=any(op.get("expected_series") for op in (operation.plan_json or {}).get("operations", [])),
            preview=preview,
            message=_error_message(operation.error or operation.message),
            confirmation_token=operation.confirmation_token if include_token else None,
            usage={key: operation.usage_json[key] for key in (
                "input_tokens", "output_tokens", "total_tokens", "cache_hit_tokens"
            ) if key in operation.usage_json} if operation.usage_json else None,
            updated_at=operation.updated_at,
        )
