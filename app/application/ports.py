"""What the use cases need from the outside world, independent of any provider.

The composition root (app.bootstrap) connects the adapters; the application never
imports an adapter itself.
"""

from pathlib import Path
from typing import Any, Literal, Protocol

from app.domain.token_usage import RunStart, UsageEntry


class ModelSession(Protocol):
    """One isolated model conversation; the shape of a Copilot SDK session."""

    async def send_and_wait(self, prompt: Any, *, timeout: float | None = None) -> Any: ...

    async def abort(self) -> None: ...

    async def disconnect(self) -> None: ...


class ModelClient(Protocol):
    """A started connection to the model provider that opens sessions."""

    async def create_session(self, **options: Any) -> ModelSession: ...


class ModelProvider(Protocol):
    """The model provider: its connection, its model catalogue and its error texts."""

    def new_client(self, *, transport: Literal["auto", "websocket", "http"] = "auto") -> Any: ...

    async def start_client(self, client: Any) -> None: ...

    async def stop_client(self, client: Any) -> None: ...

    async def available_models(self, client: Any) -> dict[str, Any]: ...

    def model_limits(self, model: Any, context_tier: str = "default") -> dict: ...

    def validate_options(self, model: Any, options: dict) -> None: ...

    def session_transport_options(self, client: Any, model: Any = None) -> dict: ...

    def transport_status(self, client: Any) -> dict | None: ...

    def friendly_error(self, error: Exception) -> str: ...

    def configured(self) -> bool: ...

    def credential_stamp(self) -> str: ...


class DocumentReader(Protocol):
    """Stored originals: re-reading uploaded files, their images and the PDF extractor."""

    def data_root(self) -> Path: ...

    def read_document(self, name: str, data: bytes, kind: str) -> Any: ...

    def original_word_bytes(self, document: Any, root: Path) -> bytes: ...

    def word_image_bytes(self, document: Any, image: Any, root: Path) -> bytes: ...

    def render_page(self, document: Any, page_number: int, root: Path) -> Path: ...

    def stored_extraction_current(self, document: Any, root: Path) -> bool: ...

    async def extract_document(self, document: Any, root: Path) -> tuple: ...


class UsageSink(Protocol):
    """The local ledger for the token usage of model calls and the time of runs."""

    def add(self, entry: UsageEntry) -> None: ...

    def start_run(self, run: RunStart) -> None: ...

    def finish_run(self, run_id: str, ended_at: str, status: str, seconds: float) -> None: ...


_model_provider: ModelProvider | None = None
_document_reader: DocumentReader | None = None
_usage_sink: UsageSink | None = None


def use_model_provider(provider: ModelProvider) -> None:
    """Called by the composition root before any use case runs."""
    global _model_provider
    _model_provider = provider


def model_provider() -> ModelProvider:
    if _model_provider is None:
        raise RuntimeError("Kein Modellanbieter verbunden (app.bootstrap.wire fehlt).")
    return _model_provider


def use_document_reader(reader: DocumentReader) -> None:
    """Called by the composition root before any use case runs."""
    global _document_reader
    _document_reader = reader


def document_reader() -> DocumentReader:
    if _document_reader is None:
        raise RuntimeError("Kein Dokumentleser verbunden (app.bootstrap.wire fehlt).")
    return _document_reader


def use_usage_sink(sink: UsageSink | None) -> None:
    """Called by the running application; scripts record no usage."""
    global _usage_sink
    _usage_sink = sink


def usage_sink() -> UsageSink | None:
    return _usage_sink
