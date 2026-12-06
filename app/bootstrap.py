"""Composition root: connects the adapters to the application's ports.

Every entry point calls wire() first: the HTTP app (app.main), the Windows
executable (desktop.main) and scripts that run use cases. Wiring imports no
adapter module eagerly, so it is safe before the desktop profile is prepared.
"""

from app.adapters.outbound.copilot.provider import CopilotModelProvider
from app.adapters.outbound.documents.reader import FileDocumentReader
from app.application.ports import use_document_reader, use_model_provider


def wire() -> None:
    use_model_provider(CopilotModelProvider())
    use_document_reader(FileDocumentReader())
