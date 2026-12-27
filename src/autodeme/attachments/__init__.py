"""需求阶段（Stage 1）多格式附件确定性预解析器（L0 原件/Markdown -> L1 精简切片）。"""

from autodeme.attachments.parser import (
    ParsedAttachment,
    parse_attachment,
    parse_attachments_batch,
)

__all__ = [
    "ParsedAttachment",
    "parse_attachment",
    "parse_attachments_batch",
]
