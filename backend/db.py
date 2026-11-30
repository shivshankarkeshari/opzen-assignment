"""SQLAlchemy table models for documents, evidence, workflows, and background jobs.

Mapped[T] declares a persisted ORM attribute with Python type T. SQLAlchemy can infer
its column type and nullability: Mapped[str] is required, while Mapped[str | None]
allows SQL NULL. A bare Mapped annotation still creates an implicit mapped_column().
Use mapped_column(...) to set a primary key, foreign key, default, index, explicit
SQL type, or other column options. For example, default=new_id calls new_id for each
insert that omits the value; it is a SQLAlchemy-side default, not a database default.
"""

from contextlib import contextmanager
from datetime import date, datetime, timezone
from functools import lru_cache
from uuid import uuid4

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    MetaData,
    String,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from backend.config import settings


def now() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return str(uuid4())


class Base(DeclarativeBase):
    """Shared schema and timestamps inherited by every table model."""

    # Keep every model table in the PostgreSQL app schema.
    metadata = MetaData(schema="app")
    # UTC time this row was inserted; supports history and chronological sorting.
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    # UTC time of the last SQLAlchemy-managed update; helps track recent changes.
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class Document(Base):
    """Stable document identity shared by all of its content revisions."""

    __tablename__ = "documents"
    # Unique document ID; links revisions, permissions, and runs to one document.
    document_id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=new_id)
    # Identity of the document owner; used to enforce owner access.
    owner_subject: Mapped[str]
    # User-facing filename; makes documents recognizable in listings.
    display_filename: Mapped[str]
    # Origin of the document, such as upload; distinguishes ingestion sources.
    source_kind: Mapped[str] = mapped_column(default="upload")
    # Unique source identifier; provides a stable key for the document origin.
    source_key: Mapped[str] = mapped_column(default=new_id, unique=True)
    # Document lifecycle state, such as active; controls document availability.
    state: Mapped[str] = mapped_column(default="active")
    # Access-control revision counter; lets access checks detect permission changes.
    acl_revision: Mapped[int] = mapped_column(default=1)


class Version(Base):
    """One document revision with its metadata, stored artifacts, and processing state."""

    __tablename__ = "document_versions"
    __table_args__ = (UniqueConstraint("document_id", "revision_number"),)
    # Unique revision ID; ties chunks, artifacts, and evidence to exact content.
    version_id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=new_id)
    # Parent document ID; groups revisions under a stable document identity.
    document_id: Mapped[str] = mapped_column(ForeignKey("app.documents.document_id"), index=True)
    # Sequence number within the document; orders its revision history.
    revision_number: Mapped[int]
    # Revision reason, such as content or reprocess; explains why it was created.
    revision_kind: Mapped[str] = mapped_column(default="content")
    # Optional prior revision being replaced; records reprocessing lineage.
    replaces_version_id: Mapped[str | None] = mapped_column(
        ForeignKey("app.document_versions.version_id")
    )
    # Digest of the original file bytes; detects identical content and supports reuse.
    checksum: Mapped[str]
    # Media type of the original file; guides validation and conversion.
    mime_type: Mapped[str]
    # Original file size in bytes; supports upload limits and size reporting.
    size_bytes: Mapped[int]
    # Readable revision title; helps users identify and search for the document.
    title: Mapped[str]
    # Document category; lets retrieval filter for relevant kinds of evidence.
    document_type: Mapped[str]
    # Department identifier; scopes searches to the appropriate business area.
    department_code: Mapped[str]
    # Business approval state; helps retrieval select applicable documents.
    approval_status: Mapped[str]
    # Optional start of business validity; supports evidence selection by date.
    effective_from: Mapped[date | None]
    # Optional end of business validity; excludes evidence outside its valid period.
    effective_to: Mapped[date | None]
    # Metadata captured at intake; preserves the inputs for later inspection.
    metadata_snapshot: Mapped[dict] = mapped_column(JSONB, default=dict)
    # Storage reference to the uploaded file; allows the original to be fetched.
    original_object_ref: Mapped[dict] = mapped_column(JSONB, default=dict)
    # References to extracted artifacts; enables previews and processing reuse.
    artifact_manifest: Mapped[dict] = mapped_column(JSONB, default=dict)
    # Conversion, chunking, and embedding settings; makes processing traceable.
    processing_config: Mapped[dict] = mapped_column(JSONB, default=dict)
    # Extraction warnings and quality measurements; helps diagnose review needs.
    quality_report: Mapped[dict] = mapped_column(JSONB, default=dict)
    # Chunk counts and completion flags; helps resume work and verify readiness.
    readiness_manifest: Mapped[dict] = mapped_column(JSONB, default=dict)
    # Revision processing state, such as uploading or ready; tracks ingestion progress.
    status: Mapped[str] = mapped_column(default="uploading")
    # Optional publication time; records when the revision became available.
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Optional replacement time; distinguishes historical from current revisions.
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Identity that submitted the revision; provides attribution for its creation.
    recorded_by: Mapped[str]


class Chunk(Base):
    """A searchable piece of a document revision, with text and section context."""

    __tablename__ = "chunks"
    __table_args__ = (
        UniqueConstraint("version_id", "ordinal"),
        Index("ix_chunks_search", "search_vector", postgresql_using="gin"),
    )
    # Unique chunk ID; connects searchable text to source spans and embeddings.
    chunk_id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=new_id)
    # Owning revision ID; ensures retrieved text belongs to a specific revision.
    version_id: Mapped[str] = mapped_column(
        ForeignKey("app.document_versions.version_id"), index=True
    )
    # Zero-based position within the revision; preserves the original chunk order.
    ordinal: Mapped[int]
    # Content kind, such as text or table; distinguishes how content is structured.
    chunk_kind: Mapped[str] = mapped_column(default="text")
    # Optional section-map reference; helps locate the chunk in the document outline.
    section_ref: Mapped[str | None]
    # Ordered surrounding headings; preserves section context for interpretation.
    heading_path: Mapped[list] = mapped_column(JSONB, default=list)
    # Extracted chunk content; retains the text used as document evidence.
    body_text: Mapped[str]
    # Chunk text enriched with context; improves search and embedding relevance.
    context_text: Mapped[str]
    # Digest of the body text; provides a fingerprint for content comparisons.
    body_hash: Mapped[str]
    # Digest of the contextualized text; identifies changes to the retrieval input.
    context_hash: Mapped[str]
    # Token count of contextualized text; helps enforce processing input budgets.
    token_count: Mapped[int]
    # Chunk verification state; helps retrieval select validated evidence.
    quality_state: Mapped[str] = mapped_column(default="verified")
    # PostgreSQL full-text representation; enables indexed keyword retrieval.
    search_vector: Mapped[str | None] = mapped_column(TSVECTOR)


class SourceSpan(Base):
    """A source location backing a chunk, used to resolve and verify citations."""

    __tablename__ = "chunk_sources"
    # Unique source-span ID; identifies one citation mapping independently.
    source_span_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), primary_key=True, default=new_id
    )
    # Chunk backed by this span; connects retrieved text to its original source.
    chunk_id: Mapped[str] = mapped_column(ForeignKey("app.chunks.chunk_id"), index=True)
    # Zero-based source position within the chunk; preserves citation source order.
    span_order: Mapped[int]
    # Namespaced extracted-item reference; identifies content across file batches.
    source_item_ref: Mapped[str]
    # Optional original document page number; enables page-level citation navigation.
    page_number: Mapped[int | None]
    # Structured item, batch, and provenance details; locates the source precisely.
    source_locator: Mapped[dict] = mapped_column(JSONB)
    # Role of this source span, such as body; describes what part of the chunk it backs.
    span_role: Mapped[str] = mapped_column(default="body")
    # Source-mapping verification state; lets retrieval reject unverified citations.
    mapping_status: Mapped[str] = mapped_column(default="verified")


class Embedding(Base):
    """A chunk vector and the exact model inputs needed to identify its configuration."""

    __tablename__ = "embeddings"
    __table_args__ = (UniqueConstraint("chunk_id", "config_hash"),)
    # Unique embedding ID; identifies a stored vector independently of its chunk.
    embedding_id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=new_id)
    # Embedded chunk ID; links semantic search matches back to document text.
    chunk_id: Mapped[str] = mapped_column(ForeignKey("app.chunks.chunk_id"), index=True)
    # Embedding model identifier; records which model produced the vector.
    model_name: Mapped[str]
    # Embedding configuration fingerprint; avoids reuse across incompatible settings.
    config_hash: Mapped[str]
    # Digest of the embedded input text; helps detect changes to the vector input.
    input_hash: Mapped[str]
    # Exact text sent to the embedding model; makes vector generation inspectable.
    input_text: Mapped[str]
    # Token count of the model input; supports input-budget inspection.
    input_token_count: Mapped[int]
    # Number of vector components; helps validate compatibility with model settings.
    dimensions: Mapped[int]
    # Numeric embedding stored with pgvector; enables semantic similarity retrieval.
    vector: Mapped[list] = mapped_column(Vector())


class Permission(Base):
    """An action granted to an identity for a document, with revocation history."""

    __tablename__ = "document_permissions"
    __table_args__ = (UniqueConstraint("document_id", "subject_id", "action"),)
    # Unique permission ID; identifies an individual access grant.
    permission_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), primary_key=True, default=new_id
    )
    # Document covered by the grant; scopes authorization to that document.
    document_id: Mapped[str] = mapped_column(ForeignKey("app.documents.document_id"), index=True)
    # Identity receiving the grant; allows permissions to be looked up by subject.
    subject_id: Mapped[str] = mapped_column(index=True)
    # Allowed operation, such as read; supports action-specific authorization checks.
    action: Mapped[str]
    # Identity that issued the grant; records responsibility for access changes.
    granted_by: Mapped[str]
    # Optional revocation time; disables a grant while retaining its history.
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Run(Base):
    """A user-visible workflow execution, including its inputs and progress."""

    __tablename__ = "workflow_runs"
    # Unique workflow-run ID; connects jobs, results, and feedback to one execution.
    run_id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=new_id)
    # Optional target document; associates document-specific workflows with their input.
    document_id: Mapped[str | None] = mapped_column(
        ForeignKey("app.documents.document_id"), index=True
    )
    # Identity that owns the run; scopes run access and user-specific listings.
    owner_subject: Mapped[str] = mapped_column(index=True)
    # Workflow category, such as ingestion; identifies the execution purpose.
    workflow_type: Mapped[str] = mapped_column(default="ingestion")
    # Overall execution state; lets clients track progress and completion.
    status: Mapped[str] = mapped_column(default="uploading")
    # Workflow request inputs; preserves what the execution was asked to process.
    input_json: Mapped[dict] = mapped_column(JSONB, default=dict)
    # Unique LangGraph checkpoint thread ID; allows workflow state to be resumed.
    thread_id: Mapped[str] = mapped_column(default=new_id, unique=True)
    # Workflow implementation version; identifies which graph handled the run.
    graph_version: Mapped[str] = mapped_column(default="ingestion-v1")
    # Latest stage, counts, and progress details; supports status reporting to users.
    progress: Mapped[dict] = mapped_column(JSONB, default=dict)
    # Settings captured for this execution; keeps behavior traceable across retries.
    config_snapshot: Mapped[dict] = mapped_column(JSONB, default=dict)
    # Optional cancellation request time; lets workers detect a stop request.
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Optional completion time; supports duration reporting and execution history.
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Result(Base):
    """A workflow output whose source freshness can be checked later."""

    __tablename__ = "results"
    # Unique result ID; lets clients retrieve an output and track its dependencies.
    result_id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=new_id)
    # Producing workflow-run ID; connects the output to its execution history.
    run_id: Mapped[str] = mapped_column(ForeignKey("app.workflow_runs.run_id"), index=True)
    # Output category or intent; identifies how to interpret the result body.
    result_kind: Mapped[str]
    # Structured output, including claims and evidence details; stores the usable answer.
    body: Mapped[dict] = mapped_column(JSONB)
    # Currency or access-recheck state; flags outputs needing source revalidation.
    freshness_state: Mapped[str] = mapped_column(default="current")


class Dependency(Base):
    """A link from a saved result to the document evidence it relied on."""

    __tablename__ = "result_dependencies"
    # Unique dependency ID; identifies one evidence link for a saved result.
    dependency_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), primary_key=True, default=new_id
    )
    # Dependent result ID; lets source changes be traced to affected outputs.
    result_id: Mapped[str] = mapped_column(ForeignKey("app.results.result_id"), index=True)
    # Source document ID; supports result rechecks after document or access changes.
    document_id: Mapped[str] = mapped_column(ForeignKey("app.documents.document_id"), index=True)
    # Exact source revision ID; enables checks against subsequently published revisions.
    version_id: Mapped[str] = mapped_column(
        ForeignKey("app.document_versions.version_id"), index=True
    )
    # Optional source chunk ID; permits evidence tracking at individual-chunk granularity.
    chunk_id: Mapped[str | None] = mapped_column(ForeignKey("app.chunks.chunk_id"))
    # Claim or evidence key within the result; connects this dependency to cited support.
    claim_key: Mapped[str]
    # Evidence role, such as supporting; explains how the source informs the result.
    dependency_role: Mapped[str]


class Feedback(Base):
    """A user-reported issue about a workflow run, retained for review."""

    __tablename__ = "feedback"
    # Unique feedback ID; identifies a report for follow-up and review.
    feedback_id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=new_id)
    # Reported workflow-run ID; provides the execution context needed to investigate.
    run_id: Mapped[str] = mapped_column(ForeignKey("app.workflow_runs.run_id"))
    # Reporting identity; attributes the feedback to its submitter.
    submitted_by: Mapped[str]
    # Reported issue category; helps group and prioritize similar problems.
    issue_type: Mapped[str]
    # Optional free-text explanation; supplies details beyond the issue category.
    comment: Mapped[str | None]
    # Feedback triage state; tracks whether the report still needs review.
    review_state: Mapped[str] = mapped_column(default="new")


class Job(Base):
    """A durable work-queue item with retry scheduling and worker lease protection."""

    __tablename__ = "jobs"
    # Unique job ID; identifies queued work across claims and retries.
    job_id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=new_id)
    # Optional associated workflow run; connects background work to visible progress.
    run_id: Mapped[str | None] = mapped_column(ForeignKey("app.workflow_runs.run_id"), index=True)
    # Work category, such as ingestion or agent; selects the appropriate worker handler.
    job_type: Mapped[str] = mapped_column(default="ingestion")
    # Unique idempotency key; prevents duplicate jobs for the same operation.
    operation_key: Mapped[str] = mapped_column(String(200), unique=True)
    # Request fingerprint; detects reuse of an idempotency key with different inputs.
    request_hash: Mapped[str]
    # Handler inputs, such as a version ID; supplies the data needed to perform the job.
    payload: Mapped[dict] = mapped_column(JSONB, default=dict)
    # Queue state, such as queued or leased; controls which jobs workers may claim.
    status: Mapped[str] = mapped_column(default="uploading", index=True)
    # Number of worker claims; tracks attempts and supports retry limits.
    attempt_count: Mapped[int] = mapped_column(default=0)
    # Earliest eligible claim time; schedules new work and delayed retries.
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    # Optional worker holding the lease; identifies who currently owns execution.
    lease_owner: Mapped[str | None]
    # Optional lease expiry time; lets another worker recover abandoned work.
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Counter incremented per claim; rejects writes from workers holding an old lease.
    fence_token: Mapped[int] = mapped_column(default=0)
    # Optional failure identifier; supports diagnosis and error reporting.
    error_code: Mapped[str | None]


class AuditEvent(Base):
    """A record of an actor action and decision for auditing and investigation."""

    __tablename__ = "audit_events"
    # Unique audit-event ID; identifies a single recorded action.
    audit_id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=new_id)
    # Identity responsible for the action; provides accountability.
    actor_subject: Mapped[str]
    # Operation being audited; explains what the actor attempted or performed.
    action: Mapped[str]
    # Affected resource identifiers; links the event to documents, runs, or results.
    resource_refs: Mapped[dict] = mapped_column(JSONB)
    # Recorded outcome, such as allow or deny; explains the authorization or action result.
    decision: Mapped[str]
    # Shared request or workflow identifier; connects related audit and trace records.
    correlation_id: Mapped[str]
    # Additional event context; preserves diagnostic information beyond the main fields.
    details: Mapped[dict] = mapped_column(JSONB, default=dict)


@lru_cache
def engine():
    return create_engine(settings().database_url, pool_pre_ping=True)


@contextmanager
def transaction():
    with Session(engine(), expire_on_commit=False) as session, session.begin():
        yield session


def row_dict(row) -> dict:
    return {column.name: getattr(row, column.name) for column in row.__table__.columns}
