from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Generic, TypeVar, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from creatoros.operations.models import OperationPlan
from creatoros.integrations.production_progress import ProductionProgress
from creatoros.runs.models import SkillOverrides


class ApiModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class SeriesView(ApiModel):
    id: str
    creator_id: str | None
    name: str
    description: str
    audience: str
    skill_name: str | None
    mind_skill_id: str | None = None
    production_skill_id: str | None = None
    revision: int = Field(ge=1)
    is_active: bool
    topic_count: int = Field(ge=0)
    available_topic_count: int = Field(ge=0)
    latest_run_status: str | None = None


class SeriesPreviewView(SeriesView):
    preview_url: str


class CreatorView(ApiModel):
    id: str
    display_name: str
    platform: str
    account_handle: str | None = None
    timezone: str
    daily_content_limit: int | None = Field(default=None, gt=0)
    is_active: bool
    series: list[SeriesView]


class CreatorDirectoryItem(ApiModel):
    id: str
    display_name: str


class CreatorDirectoryView(ApiModel):
    items: list[CreatorDirectoryItem]


class TopicView(ApiModel):
    id: str
    series_id: str
    title: str
    brief: str | None = None
    source: str
    status: str
    position: int = Field(gt=0)
    existing_run_id: str | None = None
    existing_run_status: str | None = None
    existing_run_version: int | None = None
    production_queue_status: str | None = None
    production_queue_position: int | None = None
    cover_url: str | None = None
    card_count: int | None = Field(default=None, ge=1)
    available_actions: list[str]
    edit_digest: str | None = None
    management_actions: list[str] = Field(default_factory=lambda: ["get"])
    preview_run_id: str | None = None
    preview_run_status: str | None = None
    production_task_count: int = 0
    production_task_active_count: int = 0
    production_collection_id: str | None = None


class PageInfo(ApiModel):
    offset: int = Field(ge=0)
    limit: int = Field(ge=1, le=100)
    total: int = Field(ge=0)


T = TypeVar("T")


class PageResponse(ApiModel, Generic[T]):
    items: list[T]
    page: PageInfo


class AttemptView(ApiModel):
    id: str
    attempt_number: int = Field(gt=0)
    status: str
    producer_thread_id: str | None = None
    has_output: bool
    usage: dict[str, Any] | None = None
    trace_available: bool
    error_type: str | None = None
    error_message: str | None = None
    started_at: datetime
    heartbeat_at: datetime | None = None
    completed_at: datetime | None = None
    duration_ms: int | None = Field(default=None, ge=0)


class CardView(ApiModel):
    order: int
    headline: str
    url: str
    width: int
    height: int
    page_spec: str | None = None
    image_prompt: str | None = None


class PublishCopyView(ApiModel):
    title: str
    body: str
    hashtags: list[str]


class SourceView(ApiModel):
    title: str
    url: str | None = None


class RunEventView(ApiModel):
    id: int
    run_id: str
    revision_id: str | None
    attempt_id: str | None
    event_type: str
    from_status: str | None
    to_status: str | None
    created_at: datetime


class EventBatch(ApiModel):
    items: list[RunEventView]
    next_after_id: int


class VideoView(ApiModel):
    url: str
    path: str
    duration_seconds: float
    width: int
    height: int
    byte_size: int
    sha256: str
    has_audio: bool
    video_codec: str | None = None
    audio_codec: str | None = None


class RevisionView(ApiModel):
    id: str
    revision_number: int = Field(gt=0)
    instruction: str | None = None
    artifact_available: bool
    artifact_digest: str | None = None
    validation: dict[str, Any] | None = None
    validated_at: datetime | None = None
    approved_at: datetime | None = None
    attempts: list[AttemptView]
    artifact_error: str | None = None
    content_summary: str | None = None
    cards: list[CardView] = Field(default_factory=list)
    video: VideoView | None = None
    publish_copy: PublishCopyView | None = None
    sources: list[SourceView] = Field(default_factory=list)
    review_digest: str | None = None


class RunSummary(ApiModel):
    id: str
    task_kind: Literal["image", "video"] = "image"
    task_id: str | None = None
    production_collection_id: str | None = None
    latest_run_id: str | None = None
    creator_id: str
    creator_name: str
    series_id: str
    series_name: str
    topic_id: str
    topic_title: str
    status: str
    version: int = Field(gt=0)
    active_revision_number: int = Field(gt=0)
    updated_at: datetime
    completed_at: datetime | None = None
    heartbeat_at: datetime | None = None
    lease_expires_at: datetime | None = None
    retryable: bool
    error_stage: str | None = None
    error_type: str | None = None
    error_message: str | None = None
    allowed_actions: list[str]
    workspace_archived: bool = False
    cover_url: str | None = None
    card_count: int | None = None


class PublicationMetricView(ApiModel):
    id: str
    views: int | None
    likes: int | None
    favorites: int | None
    comments: int | None
    shares: int | None
    measured_at: datetime


class ManualPublicationView(ApiModel):
    id: str
    platform: str
    post_url: str
    published_at: datetime
    recorded_at: datetime
    metrics: list[PublicationMetricView]


class PartialCardView(ApiModel):
    order: int = Field(ge=1)
    image_url: str
    warnings: list[str]


class RunDetail(RunSummary):
    input_snapshot: dict[str, Any]
    producer_thread_id: str | None = None
    revisions: list[RevisionView]
    events_url: str
    publication: ManualPublicationView | None = None
    production_progress: ProductionProgress | None = None
    partial_cards: list[PartialCardView] = Field(default_factory=list)
    production_queue: dict[str, Any] | None = None
    submission_accepted: bool | None = None


class ManualPublicationRequest(ApiModel):
    expected_version: int = Field(ge=1)
    revision_id: str
    artifact_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    post_url: str = Field(min_length=12, max_length=1000)
    published_at: datetime | None = None


class PublicationMetricRequest(ApiModel):
    request_id: str = Field(min_length=8, max_length=64)
    views: int | None = Field(default=None, ge=0)
    likes: int | None = Field(default=None, ge=0)
    favorites: int | None = Field(default=None, ge=0)
    comments: int | None = Field(default=None, ge=0)
    shares: int | None = Field(default=None, ge=0)


class PreviewTopicView(ApiModel):
    topic_id: str
    title: str
    brief: str | None = None


class PreviewChangeView(ApiModel):
    action: Literal["add_topics", "reorder_topics"]
    series_id: str
    creator_name: str | None = None
    series_name: str | None = None
    before_order: list[str]
    after_order: list[str]
    before_topics: list[PreviewTopicView] = Field(default_factory=list)
    after_topics: list[PreviewTopicView] = Field(default_factory=list)


class OperationPreviewView(ApiModel):
    changes: list[PreviewChangeView]


class PendingOperationView(ApiModel):
    id: str
    status: str
    decision_status: str
    revision: int = Field(gt=0)
    version: int = Field(gt=0)
    request_text: str
    scope_series_id: str | None = None
    research_selection: bool = False
    preview: OperationPreviewView | None = None
    message: str | None = None
    confirmation_token: str | None = None
    usage: dict[str, Any] | None = None
    updated_at: datetime


class OverviewCounts(ApiModel):
    creator_count: int = Field(ge=0)
    active_creator_count: int = Field(ge=0)
    series_count: int = Field(ge=0)
    active_series_count: int = Field(ge=0)
    producing_count: int = Field(ge=0)
    awaiting_approval_count: int = Field(ge=0)


class OverviewView(ApiModel):
    counts: OverviewCounts
    creators: list[CreatorView]
    needs_attention: list[RunSummary]
    producing: list[RunSummary]
    awaiting_approval: list[RunSummary]
    pending_operations: list[PendingOperationView]


class HealthView(ApiModel):
    status: str
    database: str
    codex_available: bool
    writable_routes_enabled: bool
    operation_parser_configured: bool = False


class ErrorView(ApiModel):
    code: str
    message: str
    run_id: str | None = None


class ErrorResponse(ApiModel):
    error: ErrorView


class WriteRequest(ApiModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)


class RunStartRequest(WriteRequest):
    topic_id: str = Field(min_length=1, max_length=80)
    mode: Literal["start", "fresh"] = "start"
    source_run_id: str | None = Field(default=None, min_length=1, max_length=80)
    expected_version: int | None = Field(default=None, gt=0)
    request_id: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$")
    skill_overrides: SkillOverrides | None = None
    skill_ids: list[str] | None = Field(default=None, min_length=1, max_length=12)

    @model_validator(mode="after")
    def valid_mode(self):
        if self.skill_ids is not None and (self.mode != "fresh" or self.skill_overrides is not None):
            raise ValueError("Skill ID 列表只用于从头重做，不能混用其他选择方式。")
        fields = (self.source_run_id, self.expected_version, self.request_id)
        if self.mode == "fresh" and any(value is None for value in fields):
            raise ValueError("从头重做需要原任务、当前版本与请求标识。")
        if self.mode == "start":
            if self.source_run_id is not None or self.expected_version is not None:
                raise ValueError("普通生产不能附带从头重做参数。")
            if (self.skill_overrides is None) != (self.request_id is None):
                raise ValueError("指定版本生产必须提供请求标识，普通生产不接受该标识。")
        return self


class RunBatchStartRequest(WriteRequest):
    topic_ids: list[str] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def valid_ids(self):
        if any(not value.strip() or len(value) > 80 for value in self.topic_ids):
            raise ValueError("请选择有效选题。")
        self.topic_ids = list(dict.fromkeys(value.strip() for value in self.topic_ids))
        return self


class RunBatchItem(ApiModel):
    topic_id: str
    run_id: str | None = None
    iteration_id: str | None = None
    status: str
    accepted: bool
    error: str | None = None
    error_code: str | None = None
    url: str | None = None


class RunBatchResponse(ApiModel):
    items: list[RunBatchItem]
    accepted_count: int = Field(ge=0)


class RunExecuteRequest(WriteRequest):
    expected_version: int = Field(gt=0)
    initial_only: bool = False


class RunCancelRequest(WriteRequest):
    expected_version: int = Field(gt=0)


class RunApproveRequest(RunCancelRequest):
    revision_id: str = Field(min_length=1, max_length=80)
    artifact_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class RunRevisionRequest(RunCancelRequest):
    instruction: str = Field(min_length=1, max_length=10_000)


class CreatorCreateRequest(WriteRequest):
    display_name: str = Field(min_length=1, max_length=120)
    account_handle: str | None = Field(default=None, max_length=160)
    daily_content_limit: int | None = Field(default=None, gt=0)


class SeriesCreateRequest(WriteRequest):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=10_000)
    audience: str = Field(default="", max_length=4_000)


class TopicEditRequest(WriteRequest):
    title: str | None = Field(default=None, min_length=1, max_length=240)
    brief: str | None = Field(default=None, max_length=10_000)
    expected_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    request_id: str | None = Field(default=None, min_length=8, max_length=64)

    @model_validator(mode="after")
    def paired_edit_identity(self):
        if (self.expected_digest is None) != (self.request_id is None):
            raise ValueError("修改摘要和请求标识必须同时提供。")
        return self


class TopicReorderRequest(WriteRequest):
    ordered_topic_ids: list[str] = Field(min_length=1, max_length=500)


class SeriesComposeRequest(WriteRequest):
    """Create an empty series or initialize its account-backed Skill pool."""

    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=10_000)
    audience: str = Field(default="", max_length=4_000)
    creator_id: str | None = Field(default=None, min_length=1, max_length=80)
    skill_name: str | None = Field(default=None, min_length=1, max_length=4096)
    mind_skill_id: str | None = Field(default=None, min_length=1, max_length=4096)
    production_skill_id: str | None = Field(default=None, min_length=1, max_length=4096)
    skill_ids: list[Annotated[str, Field(min_length=1, max_length=120)]] = Field(default_factory=list, max_length=100)
    request_id: str = Field(min_length=8, max_length=64)

    @model_validator(mode="after")
    def exactly_one_binding(self) -> "SeriesComposeRequest":
        legacy = self.skill_name is not None
        pair = self.mind_skill_id is not None or self.production_skill_id is not None
        if self.skill_ids and (not self.creator_id or legacy or pair):
            raise ValueError("请选择归属账号；栏目 Skill 池不能和旧绑定同时提交。")
        if len(set(self.skill_ids)) != len(self.skill_ids):
            raise ValueError("请选择不同的 Skill。")
        if legacy and pair:
            raise ValueError("不能同时提供 legacy 单 Skill 与 mind+production 组合。")
        if pair and not (self.mind_skill_id and self.production_skill_id):
            raise ValueError("组合必须同时包含内容 Skill 与制作 Skill。")
        return self


class CompositionUpdateRequest(WriteRequest):
    mind_skill_id: str = Field(min_length=1, max_length=4096)
    production_skill_id: str = Field(min_length=1, max_length=4096)
    expected_revision: int = Field(ge=1)
    request_id: str = Field(min_length=8, max_length=64)


class AssignmentRequest(WriteRequest):
    creator_id: str | None = Field(default=None, min_length=1, max_length=80)
    expected_revision: int = Field(ge=1)
    request_id: str = Field(min_length=8, max_length=64)


class CreatorRemovalRequest(WriteRequest):
    expected_status: Literal["deleted", "archived"] | None = None


class SeriesDeleteRequest(WriteRequest):
    expected_status: Literal["deleted", "archived"] | None = None
    expected_revision: int = Field(ge=1)
    request_id: str = Field(min_length=8, max_length=64)


class SeriesRenameRequest(SeriesDeleteRequest):
    name: str = Field(min_length=1, max_length=120)

    @model_validator(mode="after")
    def nonempty_name(self):
        self.name = self.name.strip()
        if not self.name:
            raise ValueError("栏目名称不能为空。")
        return self


class TopicRemoveRequest(WriteRequest):
    request_id: str = Field(min_length=8, max_length=64)
    batch_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    candidate_id: str | None = Field(default=None, min_length=1, max_length=80)


class TopicRemoveResponse(ApiModel):
    id: str
    series_id: str | None = None
    title: str | None = None
    status: Literal["deleted", "archived", "dismissed"]
    deduplicated: bool


class SeriesDeleteResponse(ApiModel):
    id: str
    status: Literal["deleted", "archived"]
    deduplicated: bool


class SeriesWriteResponse(ApiModel):
    request_id: str
    deduplicated: bool
    series: SeriesView


class QueueTopicItem(ApiModel):
    title: str = Field(min_length=1, max_length=240)
    brief: str | None = Field(default=None, max_length=4_000)
    source: Literal["research", "manual"] = "manual"
    reference_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class QueueTopicsRequest(WriteRequest):
    """A 策略直接入队：明确的结构化选择，一次事务完成校验/写入/审计。"""

    topics: list[QueueTopicItem] = Field(min_length=1, max_length=50)
    request_id: str = Field(min_length=8, max_length=64)
    summary: str | None = Field(default=None, max_length=500)


class QueueTopicsResponse(ApiModel):
    request_id: str
    deduplicated: bool
    operation_id: str
    topic_ids: list[str]


class OperationPreviewRequest(WriteRequest):
    request_text: str = Field(min_length=1, max_length=5_000)
    plan: OperationPlan
    series_id: str | None = Field(default=None, min_length=1, max_length=80)


class OperationProposeRequest(WriteRequest):
    request_text: str = Field(min_length=1, max_length=5_000)
    series_id: str | None = Field(default=None, min_length=1, max_length=80)


class OperationVersionRequest(WriteRequest):
    expected_version: int = Field(ge=1)
    expected_revision: int = Field(ge=1)


class OperationConfirmRequest(OperationVersionRequest):
    confirmation_token: str = Field(min_length=32, max_length=128)


class OperationEditRequest(OperationVersionRequest):
    instruction: str = Field(min_length=1, max_length=5_000)
