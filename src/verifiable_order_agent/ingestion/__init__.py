"""Structure-preserving multimodal document ingestion."""
from __future__ import annotations

from verifiable_order_agent.ingestion.document_gather import (
    AttachmentInput,
    DocumentSource,
    GatherResult,
    ImagePayload,
    list_attachments,
    open_attachment,
)

__all__ = [
    "AttachmentInput",
    "DocumentSource",
    "GatherResult",
    "ImagePayload",
    "list_attachments",
    "open_attachment",
]
