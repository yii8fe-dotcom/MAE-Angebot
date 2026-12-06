"""What the use cases need from the outside world, independent of any provider.

The composition root (app.bootstrap) connects the adapters; the application never
imports an adapter itself.
"""

from typing import Any, Literal, Protocol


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


_model_provider: ModelProvider | None = None


def use_model_provider(provider: ModelProvider) -> None:
    """Called by the composition root before any use case runs."""
    global _model_provider
    _model_provider = provider


def model_provider() -> ModelProvider:
    if _model_provider is None:
        raise RuntimeError("Kein Modellanbieter verbunden (app.bootstrap.wire fehlt).")
    return _model_provider
