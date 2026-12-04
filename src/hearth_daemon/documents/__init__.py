"""Local document extraction shared by Telegram attachments (HEA-73).

HEA-52 (open a file already on the Mac) should call this package rather than
growing a second parser. PDF text uses pypdf (BSD-3-Clause, HEA-73). Word text
uses python-docx (MIT). Plain text and Markdown use the stdlib.
"""

from hearth_daemon.documents.extract import classify_document, extract_local_document
from hearth_daemon.documents.types import ExtractResult, InboundDocument

__all__ = [
    "ExtractResult",
    "InboundDocument",
    "classify_document",
    "extract_local_document",
]
