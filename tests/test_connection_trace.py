"""The connection check names the real cause, and the runtime gets MAE's proxy."""

import asyncio
import json
import urllib.request
from types import SimpleNamespace

import pytest

from app import connection_trace, copilot_adapter, system_proxy
from app.copilot_adapter import check_connection, friendly_error, start_client
from tests.test_copilot_models import CatalogueClient, model_fixture

TOKEN = "github_pat_" + "Q" * 22 + "_" + "Z" * 59


@pytest.fixture(autouse=True)
def no_proxy_environment(monkeypatch):
    for name in list(__import__("os").environ):
        if name.lower() in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(urllib.request, "getproxies_registry", dict, raising=False)


def manual_windows_proxy(monkeypatch, value="corp-proxy:8080"):
    monkeypatch.setattr(
        urllib.request, "getproxies_registry", lambda: {"https": value}, raising=False
    )
    monkeypatch.setattr(urllib.request, "proxy_bypass_registry", lambda host: False, raising=False)


# Proxy decision ------------------------------------------------------------


def test_runtime_gets_the_windows_proxy_it_cannot_read_itself(monkeypatch):
    manual_windows_proxy(monkeypatch)
    added, route = system_proxy.runtime_proxy_environment({})
    assert added["HTTPS_PROXY"] == added["HTTP_PROXY"] == "http://corp-proxy:8080"
    assert added["NO_PROXY"] == "localhost,127.0.0.1,::1"
    assert route == {
        "source": "system",
        "proxy": "http://corp-proxy:8080",
        "variable": "HTTPS_PROXY (von MAE gesetzt)",
    }


def test_an_existing_proxy_variable_of_the_account_is_kept(monkeypatch):
    manual_windows_proxy(monkeypatch)
    added, route = system_proxy.runtime_proxy_environment(
        {"https_proxy": "http://user:secret@own-proxy:3128"}
    )
    assert added == {}
    assert route["source"] == "env" and route["proxy"] == "http://[Anmeldedaten]@own-proxy:3128"


def test_no_proxy_anywhere_keeps_the_direct_connection():
    assert system_proxy.runtime_proxy_environment({}) == ({}, {"source": "none", "proxy": None})


def test_proxy_script_is_used_only_where_github_is_not_directly_reachable(monkeypatch):
    monkeypatch.setattr(
        system_proxy,
        "_settings_or_none",
        lambda: {"pac_url": "http://wpad/proxy.pac", "auto_detect": False},
    )
    monkeypatch.setattr(
        system_proxy, "script_proxy", lambda url, settings: ("http://pac-proxy:80", "Proxy-Skript")
    )
    monkeypatch.setattr(system_proxy, "direct_reachable", lambda host, port=443: (True, "ok"))
    assert system_proxy.resolve("https://api.github.com/") == (None, "none")
    monkeypatch.setattr(system_proxy, "direct_reachable", lambda host, port=443: (False, "DNS"))
    assert system_proxy.resolve("https://api.github.com/") == ("http://pac-proxy:80", "pac")
    assert system_proxy.resolve("wss://api.githubcopilot.com/responses") == (
        "http://pac-proxy:80",
        "pac",
    )


@pytest.mark.parametrize(
    "listed, expected",
    [
        ("proxy:8080", "http://proxy:8080"),
        ("http=web:80;https=secure:8443", "http://secure:8443"),
        ("first:3128; second:3128", "http://first:3128"),
        ("", None),
    ],
)
def test_proxy_script_lists_are_read_like_windows(listed, expected):
    assert system_proxy._first_proxy(listed, "https") == expected


def test_runtime_start_receives_the_proxy_and_the_connection_is_restored(monkeypatch):
    manual_windows_proxy(monkeypatch)
    seen = {}
    connection = SimpleNamespace(env={"KEEP": "1"})

    class Client:
        _mae_connection = connection

        async def start(self):
            seen.update(connection.env)

    client = Client()
    asyncio.run(start_client(client))
    assert seen["HTTPS_PROXY"] == "http://corp-proxy:8080" and seen["KEEP"] == "1"
    assert connection.env == {"KEEP": "1"}
    assert client._mae_proxy_route["source"] == "system"


# Verdicts ------------------------------------------------------------------


def run_check(monkeypatch, client, probes):
    async def fake_probes(token, proxy):
        return probes

    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", TOKEN)
    monkeypatch.setattr(copilot_adapter, "new_client", lambda: client)
    monkeypatch.setattr(connection_trace, "github_probes", fake_probes)
    return asyncio.run(check_connection())


def ok(status=200, body=None, headers=None):
    return {"status": status, "seconds": 0.1, "body": body or {}, "headers": headers or {}}


GOOD = {
    "reach": ok(),
    "user": ok(
        body={"login": "colleague"},
        headers={"github-authentication-token-expiration": "2026-12-19"},
    ),
    "copilot": ok(body={"copilot_plan": "business", "organization_login_list": ["firma"]}),
}


class Failing(CatalogueClient):
    def __init__(self, error, status=None):
        super().__init__([])
        self.error, self.status = error, status

    async def get_auth_status(self):
        return self.status or SimpleNamespace(
            isAuthenticated=False, statusMessage="Not authenticated"
        )

    async def list(self, params):
        raise self.error


def test_a_working_connection_is_recorded_in_reading_order_without_the_token(monkeypatch):
    result = run_check(monkeypatch, CatalogueClient([model_fixture()]), GOOD)
    trace = result["trace"]
    assert result["connected"] and trace["verdict"]["category"] == "ok"
    keys = [step["key"] for step in trace["steps"]]
    assert (
        keys.index("route")
        < keys.index("github_token")
        < keys.index("runtime_start")
        < keys.index("models")
    )
    assert TOKEN not in json.dumps(result) and TOKEN not in trace["text"]
    token = next(s for s in trace["steps"] if s["key"] == "token")
    assert token["facts"]["Länge"] == f"{len(TOKEN)} Zeichen"
    assert len(token["facts"]["Kennung zum Vergleichen"]) == 12
    models = next(s for s in trace["steps"] if s["key"] == "models")
    assert models["facts"]["Gemeldet von Copilot (nach Freigabestatus)"] == "enabled: 1"


def test_runtime_network_failure_behind_the_proxy_names_the_route(monkeypatch):
    error = RuntimeError(
        "JSON-RPC Error -32603: Request models.list failed with message: Failed to fetch Copilot "
        "user info: error sending request for url (https://api.github.com/copilot_internal/user)"
    )
    result = run_check(monkeypatch, Failing(error), GOOD)
    assert "Netzwerkweg" in result["message"]
    verdict = result["trace"]["verdict"]
    # The situation on the failing computer: MAE reaches GitHub, the runtime does not.
    assert verdict["category"] == "runtime_network"
    assert (
        "Proxy der Komponente: keiner" in verdict["cause"]
        and "copilot-runtime.exe" in verdict["fix"]
    )
    # Precedence over an unreliable entitlement probe.
    unclear = {**GOOD, "copilot": ok(404)}
    assert run_check(monkeypatch, Failing(error), unclear)["trace"]["verdict"]["category"] == (
        "runtime_network"
    )


def test_other_runtime_failures_with_a_good_token_point_at_the_runtime(monkeypatch):
    result = run_check(monkeypatch, Failing(RuntimeError("unexpected catalogue response")), GOOD)
    verdict = result["trace"]["verdict"]
    assert verdict["category"] == "runtime_refused" and "unexpected catalogue response" in str(
        result["trace"]["steps"]
    )


def test_unreachable_github_is_a_network_cause_not_a_token_problem(monkeypatch):
    probes = {"reach": {"status": None, "seconds": 8, "reason": "proxy_auth", "error": "407"}}
    result = run_check(monkeypatch, Failing(RuntimeError("error sending request")), probes)
    assert result["trace"]["verdict"]["category"] == "proxy_auth"
    probes["reach"]["reason"] = "timeout"
    result = run_check(monkeypatch, Failing(RuntimeError("error sending request")), probes)
    verdict = result["trace"]["verdict"]
    assert verdict["category"] == "network" and "api.github.com" in verdict["fix"]


def test_rejected_token_and_missing_copilot_access_are_told_apart(monkeypatch):
    bad = {**GOOD, "user": ok(401, {"message": "Bad credentials"}), "copilot": ok(401)}
    result = run_check(monkeypatch, Failing(RuntimeError("401 Unauthorized")), bad)
    assert result["trace"]["verdict"]["category"] == "token_rejected"
    failed = next(s for s in result["trace"]["steps"] if s["key"] == "models")
    assert failed["facts"]["HTTP-Status"] == [401]
    no_copilot = {
        **GOOD,
        "copilot": ok(403, {"message": "Resource not accessible by personal access token"}),
    }
    result = run_check(monkeypatch, Failing(RuntimeError("403 Forbidden")), no_copilot)
    verdict = result["trace"]["verdict"]
    assert verdict["category"] == "copilot_not_enabled"
    assert "colleague" in verdict["cause"] and "Copilot Requests" in verdict["fix"]


def test_sso_requirement_is_named(monkeypatch):
    sso = {
        **GOOD,
        "user": ok(403, headers={"x-github-sso": "required; url=https://github.com/orgs/x/sso"}),
    }
    result = run_check(monkeypatch, Failing(RuntimeError("403")), sso)
    assert result["trace"]["verdict"]["category"] == "sso"


def test_company_device_policy_names_the_variable_to_remove(monkeypatch):
    status = SimpleNamespace(
        isAuthenticated=False,
        statusMessage="Your organization's Copilot policy requires signing in with a GitHub account "
        "that belongs to `firma`. `NODE_EXTRA_CA_CERTS` is set in this environment, which can redirect "
        "or intercept the GitHub API request that reports organization memberships.",
    )
    result = run_check(monkeypatch, Failing(RuntimeError("Copilot will not start"), status), GOOD)
    verdict = result["trace"]["verdict"]
    assert verdict["category"] == "policy_environment"
    assert "NODE_EXTRA_CA_CERTS" in verdict["cause"] and "Umgebungsvariable" in verdict["fix"]


def test_unreadable_membership_is_not_mistaken_for_a_broken_policy():
    text = (
        "Your organization's Copilot policy requires signing in with a GitHub account that belongs to "
        "`firma`, but the signed-in account could not be read, so that membership cannot be verified."
    )
    assert connection_trace._policy_verdict(text)[0] == "policy_membership_unknown"
    broken = "This device is managed by your organization, but its Copilot policy could not be read"
    assert connection_trace._policy_verdict(broken)[0] == "policy_broken"


def test_runtime_timeout_is_reported_with_its_phase(monkeypatch):
    class Slow(CatalogueClient):
        async def list(self, params):
            raise TimeoutError

    result = run_check(monkeypatch, Slow([]), GOOD)
    assert result["trace"]["verdict"]["category"] == "runtime_timeout"


# Privacy, storage and export ----------------------------------------------


def test_clean_removes_credentials_but_keeps_the_explanation():
    text = connection_trace.clean(
        f"Bearer {'x' * 40} failed for {TOKEN} via http://user:pw@proxy:8080 password=hunter2 because bad",
        token=TOKEN,
    )
    assert (
        TOKEN not in text and "hunter2" not in text and "pw@" not in text and "x" * 40 not in text
    )
    assert text.endswith("because bad")


def test_environment_and_policy_facts(monkeypatch, tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("x")
    facts = connection_trace.environment_facts(
        {"NODE_EXTRA_CA_CERTS": str(ca), "HTTPS_PROXY": "http://u:p@proxy:1", "GH_HOST": "x"}
    )
    assert facts["Zertifikat-Variablen"] == {
        "NODE_EXTRA_CA_CERTS": "gesetzt, Datei/Ordner vorhanden"
    }
    assert facts["Proxy-Variablen"] == {"HTTPS_PROXY": "http://[Anmeldedaten]@proxy:1"}
    policy = tmp_path / "GitHubCopilot"
    policy.mkdir()
    (policy / "managed-settings.json").write_text(json.dumps({"forceLoginOrgs": ["firma"]}))
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    found = connection_trace.policy_facts()
    assert found[str(policy / "managed-settings.json")]["forceLoginOrgs"] == '["firma"]'


def test_checks_are_kept_for_the_export_and_the_page(client, monkeypatch, tmp_path):
    path = tmp_path / "checks.json"
    monkeypatch.setattr(connection_trace, "_store_path", lambda: path)
    for number in range(connection_trace.MAX_TRACES + 2):
        connection_trace.save({"id": str(number), "connected": False, "steps": [], "verdict": None})
    kept = connection_trace.recent()
    assert len(kept) == connection_trace.MAX_TRACES and kept[0]["id"] == str(
        connection_trace.MAX_TRACES + 1
    )
    log = client.get("/api/copilot/check-log").json()["traces"]
    assert len(log) == 3 and "NICHT VERBUNDEN" in log[0]["text"]
    project = client.app.state.store.latest()
    exported = client.get(f"/api/projects/{project.id}/diagnostics").json()
    assert exported["connection_checks"][0]["id"] == kept[0]["id"]


@pytest.mark.parametrize(
    "message",
    [
        "Failed to fetch Copilot user info: error sending request for url (https://api.github.com/user)",
        "client error (Connect): tcp connect error: Ein Verbindungsversuch ist fehlgeschlagen (os error 10060)",
        "dns error: failed to lookup address information",
    ],
)
def test_runtime_network_errors_get_a_network_message(message):
    text = friendly_error(RuntimeError(message))
    assert "Netzwerkweg" in text and "lehnt den Zugriff ab" not in text
