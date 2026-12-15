from app.application.ports import usage_sink
from tests.adapters.outbound.persistence.test_usage_store import entry


def test_usage_endpoint_reports_the_comparison_and_today(client):
    empty = client.get("/api/usage", params={"project_id": "a"}).json()
    assert empty["available"] is True and empty["since"]
    assert empty["comparison"]["calls"] == 0
    usage_sink().add(entry())
    usage_sink().add(entry(project=None, area="connection_test"))
    body = client.get("/api/usage", params={"project_id": "a"}).json()
    assert body["comparison"]["total_tokens"] == 1200
    assert body["today"]["total_tokens"] == 2400


def test_an_unreadable_ledger_is_reported_without_an_error(client):
    store = client.app.state.usage
    for path in store.database.parent.glob(store.database.name + "*"):
        path.unlink()
    store.database.write_bytes(b"not a database" * 100)
    response = client.get("/api/usage", params={"project_id": "a"})
    assert response.status_code == 200
    assert response.json() == {
        "available": False,
        "since": None,
        "comparison": None,
        "today": None,
        "month": None,
    }


def test_the_ledger_is_released_with_the_application(client):
    assert usage_sink() is client.app.state.usage
    client.__exit__(None, None, None)
    try:
        assert usage_sink() is None
    finally:
        client.__enter__()
