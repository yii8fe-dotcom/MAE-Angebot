"""The GitHub Copilot SDK as the application's ModelProvider.

Every method imports its module when called. Importing the Copilot adapter reads
store.DATA_DIR, which the desktop executable may set only after preparing its
profile; wiring this provider must not fix the data directory too early. It also
keeps the existing functions the single place tests replace.
"""


def _adapter():
    from app.adapters.outbound.copilot import copilot_adapter

    return copilot_adapter


def _models():
    from app.adapters.outbound.copilot import copilot_models

    return copilot_models


class CopilotModelProvider:
    def new_client(self, *, transport="auto"):
        return _adapter().new_client(transport=transport)

    async def start_client(self, client):
        return await _adapter().start_client(client)

    async def stop_client(self, client):
        return await _adapter().stop_client(client)

    async def available_models(self, client):
        return await _models().available_models(client)

    def model_limits(self, model, context_tier="default"):
        return _models().model_limits(model, context_tier)

    def validate_options(self, model, options):
        return _models().validate_options(model, options)

    def session_transport_options(self, client, model=None):
        return _adapter().session_transport_options(client, model)

    def transport_status(self, client):
        from app.adapters.outbound.copilot.model_transport import current_transport_status

        return current_transport_status(client)

    def friendly_error(self, error):
        return _adapter().friendly_error(error)

    def configured(self):
        return _adapter().configured()

    def credential_stamp(self):
        return _adapter().credential_stamp()
