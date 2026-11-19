"""The connection check names the real cause, and the runtime gets MAE's proxy."""

import asyncio
import contextlib
import json
import ssl
import urllib.request
from types import SimpleNamespace

import httpx
import pytest

from app import connection_trace, copilot_adapter, system_proxy
from app.copilot_adapter import check_connection, friendly_error, start_client
from tests.test_copilot_models import CatalogueClient, model_fixture

TOKEN = "github_pat_" + "Q" * 22 + "_" + "Z" * 59
# conftest replaces both with offline stand-ins; these tests exercise the real ones.
REAL_DIRECT_REACHABLE = system_proxy.direct_reachable
REAL_PROXY_REACHES = system_proxy.proxy_reaches
REAL_GITHUB_PROBES = connection_trace.github_probes
REAL_ASYNC_CLIENT = httpx.AsyncClient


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


GITHUB_HEAD = b"HTTP/1.1 200 OK\r\nServer: github.com\r\nX-GitHub-Request-Id: 27DD:1\r\n\r\n"
COPILOT_HEAD = b"HTTP/1.1 404 Not Found\r\nx-github-request-id: 2775:1\r\n\r\n"
BLOCK_PAGE = b"HTTP/1.1 403 Forbidden\r\nServer: WebFilter\r\n\r\n<html>Blocked</html>"


class FakeTls:
    def __init__(self, answer):
        self.answer, self.sent = answer, b""

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def sendall(self, data):
        self.sent += data

    def recv(self, size):
        data, self.answer = self.answer[:size], self.answer[size:]
        return data


def direct_route(monkeypatch, outcome, host="api.github.com", port=443):
    """Run the real direct check against a firewall that accepts the TCP connection."""
    wrapped = []

    class Context:
        def wrap_socket(self, raw, server_hostname):
            wrapped.append(server_hostname)
            if isinstance(outcome, Exception):
                raise outcome
            return FakeTls(outcome)

    monkeypatch.setattr(
        system_proxy.socket, "create_connection", lambda *a, **k: contextlib.nullcontext(object())
    )
    monkeypatch.setattr(system_proxy, "_tls_context", Context)
    return REAL_DIRECT_REACHABLE(host, port), wrapped


@pytest.mark.parametrize(
    "host, outcome",
    [("api.github.com", GITHUB_HEAD), ("api.business.githubcopilot.com", COPILOT_HEAD)],
)
def test_direct_route_counts_when_github_itself_answers(monkeypatch, host, outcome):
    (reachable, how), wrapped = direct_route(monkeypatch, outcome, host)
    assert reachable and how.startswith("direkt erreichbar") and wrapped == [host]


@pytest.mark.parametrize(
    "outcome, expected",
    [
        (BLOCK_PAGE, "Filter im Netzwerk (HTTP 403)"),
        (ConnectionResetError(), "beim Verschlüsseln abgebrochen"),
        (ssl.SSLEOFError(), "beim Verschlüsseln abgebrochen"),
        (TimeoutError(), "Verschlüsselung kommt nicht zustande"),
        (ssl.SSLCertVerificationError(), "Zertifikat"),
        (b"", "keine Antwort"),
        (b"<html>not http</html>", "keine Antwort"),
    ],
)
def test_an_accepted_connection_that_is_blocked_afterwards_is_no_direct_route(
    monkeypatch, outcome, expected
):
    (reachable, how), _ = direct_route(monkeypatch, outcome)
    assert not reachable and expected in how


def test_direct_check_expects_the_github_header_only_from_github(monkeypatch):
    (reachable, _), _ = direct_route(monkeypatch, BLOCK_PAGE, host="models.example.org")
    assert reachable
    # A server error without the id may be GitHub's own outage page, not a filter.
    outage = b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: text/html\r\n\r\n"
    (reachable, _), _ = direct_route(monkeypatch, outage, host="api.githubcopilot.com")
    assert reachable
    # Unencrypted ports keep the plain connection check.
    (reachable, _), wrapped = direct_route(monkeypatch, ConnectionResetError(), port=80)
    assert reachable and wrapped == []


def test_blocked_direct_route_makes_mae_use_the_proxy_script(monkeypatch):
    monkeypatch.setattr(
        system_proxy,
        "_settings_or_none",
        lambda: {"pac_url": "http://wpad/proxy.pac", "auto_detect": False},
    )
    monkeypatch.setattr(
        system_proxy, "script_proxy", lambda url, settings: ("http://pac-proxy:80", "Proxy-Skript")
    )
    monkeypatch.setattr(
        system_proxy.socket, "create_connection", lambda *a, **k: contextlib.nullcontext(object())
    )
    monkeypatch.setattr(
        system_proxy, "_tls_context", lambda: SimpleNamespace(wrap_socket=block_page_socket)
    )
    monkeypatch.setattr(system_proxy, "direct_reachable", REAL_DIRECT_REACHABLE)
    assert system_proxy.resolve("https://api.github.com/") == ("http://pac-proxy:80", "pac")
    added, route = system_proxy.runtime_proxy_environment({})
    assert added["HTTPS_PROXY"] == "http://pac-proxy:80" and route["source"] == "pac"


def block_page_socket(raw, server_hostname):
    return FakeTls(BLOCK_PAGE)


# A proxy variable that does not get through ---------------------------------


class FakeProxySocket:
    """The connection to an HTTP proxy that answers CONNECT with ``answer``."""

    def __init__(self, answer):
        self.answer, self.sent = answer, b""

    def settimeout(self, seconds):
        self.timeout = seconds

    def sendall(self, data):
        self.sent += data

    def recv(self, size):
        data, self.answer = self.answer[:size], self.answer[size:]
        return data


def through_proxy(monkeypatch, tunnel, behind=GITHUB_HEAD, proxy="http://old-proxy:8080"):
    """Run the real proxy check: ``tunnel`` is the proxy's answer, ``behind`` what follows."""
    opened, sockets = [], []

    def connect(address, timeout):
        opened.append(address)
        if isinstance(tunnel, Exception):
            raise tunnel
        sockets.append(FakeProxySocket(tunnel))
        return contextlib.nullcontext(sockets[-1])

    monkeypatch.setattr(system_proxy.socket, "create_connection", connect)
    monkeypatch.setattr(
        system_proxy,
        "_tls_context",
        lambda: SimpleNamespace(wrap_socket=lambda raw, server_hostname: FakeTls(behind)),
    )
    return REAL_PROXY_REACHES(proxy, "api.github.com"), opened, sockets


TUNNEL_OPEN = b"HTTP/1.1 200 Connection established\r\n\r\n"


def test_a_proxy_counts_when_github_answers_through_its_tunnel(monkeypatch):
    (works, how), opened, sockets = through_proxy(
        monkeypatch, TUNNEL_OPEN, proxy="http://user:p%40ss@old-proxy:8080"
    )
    assert works is True and how.startswith("kommt durch")
    assert opened == [("old-proxy", 8080)]
    request = sockets[0].sent.decode()
    assert request.startswith("CONNECT api.github.com:443 HTTP/1.1\r\n")
    # The login of the variable is passed on (user:p@ss), and never shown.
    assert "Proxy-Authorization: Basic dXNlcjpwQHNz\r\n" in request and "p@ss" not in how


@pytest.mark.parametrize(
    "tunnel, behind, expected",
    [
        (
            b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n",
            GITHUB_HEAD,
            "Anmeldung (HTTP 407)",
        ),
        (b"HTTP/1.1 403 Forbidden\r\n\r\n", GITHUB_HEAD, "lehnt die Verbindung ab (HTTP 403)"),
        (b"HTTP/1.1 502 Bad Gateway\r\n\r\n", GITHUB_HEAD, "lehnt die Verbindung ab (HTTP 502)"),
        (b"", GITHUB_HEAD, "antwortet nicht wie ein Proxy"),
        (ConnectionRefusedError(), GITHUB_HEAD, "nimmt keine Verbindung an"),
        (TimeoutError(), GITHUB_HEAD, "antwortet nicht rechtzeitig"),
        (system_proxy.socket.gaierror(), GITHUB_HEAD, "nicht auflösbar"),
        (TUNNEL_OPEN, BLOCK_PAGE, "Filter im Netzwerk (HTTP 403)"),
    ],
)
def test_a_proxy_that_does_not_get_through_is_recognised(monkeypatch, tunnel, behind, expected):
    (works, how), _, _ = through_proxy(monkeypatch, tunnel, behind)
    assert works is False and expected in how


@pytest.mark.parametrize("proxy", ["socks5://old-proxy:1080", "https://old-proxy:8443"])
def test_proxy_kinds_that_cannot_be_tested_stay_trusted(monkeypatch, proxy):
    (works, _), opened, _ = through_proxy(monkeypatch, TUNNEL_OPEN, proxy=proxy)
    assert works is None and opened == []


def variable_fails(monkeypatch, windows_route_works=True, direct_works=False):
    """HTTPS_PROXY names a proxy that fails; Windows has a manual proxy of its own."""
    monkeypatch.setenv("HTTPS_PROXY", "http://old-proxy:8080")
    monkeypatch.setenv("HTTP_PROXY", "http://old-proxy:8080")
    manual_windows_proxy(monkeypatch)
    asked = []

    def reaches(proxy, host, port=443, timeout=4):
        asked.append((proxy, host))
        return ("old-proxy" not in proxy and windows_route_works), "Test"

    monkeypatch.setattr(system_proxy, "proxy_reaches", reaches)
    monkeypatch.setattr(
        system_proxy, "direct_reachable", lambda host, port=443, timeout=3: (direct_works, "Test")
    )
    return asked


def test_a_working_proxy_variable_wins_without_looking_further(monkeypatch):
    variable_fails(monkeypatch)
    monkeypatch.setattr(system_proxy, "proxy_reaches", lambda *a, **k: (True, "Test"))
    monkeypatch.setattr(
        urllib.request, "getproxies_registry", lambda: pytest.fail("not consulted"), raising=False
    )
    assert system_proxy.resolve("https://api.github.com/") == ("http://old-proxy:8080", "env")
    assert system_proxy.resolve("wss://api.githubcopilot.com/responses")[1] == "env"
    env = {"HTTPS_PROXY": "http://old-proxy:8080"}
    assert system_proxy.runtime_proxy_environment(env)[0] == {}


def test_a_failing_proxy_variable_gives_way_to_a_windows_route_that_works(monkeypatch):
    asked = variable_fails(monkeypatch)
    assert system_proxy.resolve("https://api.github.com/") == ("http://corp-proxy:8080", "system")
    assert system_proxy.resolve("wss://api.githubcopilot.com/responses") == (
        "http://corp-proxy:8080",
        "system",
    )
    assert ("http://old-proxy:8080", "api.github.com") in asked
    # The Copilot runtime loses the variable and gets the working route instead.
    env = {"https_proxy": "http://old-proxy:8080", "HTTP_PROXY": "http://old-proxy:8080", "X": "1"}
    changes, route = system_proxy.runtime_proxy_environment(env)
    assert system_proxy.apply_environment(env, changes) == {
        "X": "1",
        "HTTPS_PROXY": "http://corp-proxy:8080",
        "HTTP_PROXY": "http://corp-proxy:8080",
    }
    assert route["source"] == "system" and route["replaced"] == "https_proxy=http://old-proxy:8080"


def test_a_failing_proxy_variable_gives_way_to_a_direct_route_that_works(monkeypatch):
    variable_fails(monkeypatch, direct_works=True)
    monkeypatch.setattr(urllib.request, "getproxies_registry", dict, raising=False)
    assert system_proxy.resolve("https://api.github.com/") == (None, "none")
    env = {"HTTPS_PROXY": "http://old-proxy:8080", "ALL_PROXY": "http://old-proxy:8080", "X": "1"}
    changes, route = system_proxy.runtime_proxy_environment(env)
    assert system_proxy.apply_environment(env, changes) == {"X": "1"}
    assert route["proxy"] is None and route["replaced"] == "HTTPS_PROXY=http://old-proxy:8080"


def test_a_failing_proxy_variable_stays_when_no_other_route_works(monkeypatch):
    variable_fails(monkeypatch, windows_route_works=False)
    assert system_proxy.resolve("https://api.github.com/") == ("http://old-proxy:8080", "env")
    env = {"HTTPS_PROXY": "http://old-proxy:8080"}
    assert system_proxy.runtime_proxy_environment(env) == (
        {},
        {"source": "env", "proxy": "http://old-proxy:8080", "variable": "HTTPS_PROXY"},
    )
    # Without any Windows route the direct connection is the alternative; it fails here too.
    monkeypatch.setattr(urllib.request, "getproxies_registry", dict, raising=False)
    assert system_proxy.resolve("https://api.github.com/") == ("http://old-proxy:8080", "env")


def test_proxy_exceptions_and_unencrypted_addresses_keep_the_variable_untested(monkeypatch):
    asked = variable_fails(monkeypatch)
    assert system_proxy.resolve("http://example.org/") == ("http://old-proxy:8080", "env")
    monkeypatch.setenv("NO_PROXY", "api.github.com")
    assert system_proxy.resolve("https://api.github.com/") == (None, "bypass")
    env = {"HTTPS_PROXY": "http://old-proxy:8080", "NO_PROXY": "api.github.com"}
    assert system_proxy.runtime_proxy_environment(env)[0] == {}
    assert asked == []


def test_runtime_start_drops_a_failing_proxy_variable_and_shows_it(monkeypatch):
    variable_fails(monkeypatch)
    seen = {}
    connection = SimpleNamespace(env={"https_proxy": "http://old-proxy:8080", "KEEP": "1"})

    class Client(CatalogueClient):
        _mae_connection = connection

        async def start(self):
            seen.update(connection.env)

    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", TOKEN)
    monkeypatch.setattr(copilot_adapter, "new_client", lambda: Client([model_fixture()]))
    result = asyncio.run(check_connection())
    assert seen == {
        "KEEP": "1",
        "HTTPS_PROXY": "http://corp-proxy:8080",
        "HTTP_PROXY": "http://corp-proxy:8080",
    }
    assert connection.env == {"https_proxy": "http://old-proxy:8080", "KEEP": "1"}
    steps = {step["key"]: step for step in result["trace"]["steps"]}
    assert "kommt nicht durch" in steps["route"]["summary"]
    assert steps["route"]["facts"]["Proxy aus der Umgebungsvariable"].startswith(
        "http://old-proxy:8080: nein"
    )
    started = steps["runtime_start"]["facts"]
    assert (
        started["Von MAE ersetzt, weil er nicht durchkommt"] == "https_proxy=http://old-proxy:8080"
    )
    assert "Windows-Proxy, von MAE übergeben" in started["Proxy der Komponente"]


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


def test_a_filter_answering_for_github_is_not_blamed_on_the_token(monkeypatch):
    probes = {"reach": {**ok(403, headers={"server": "WebFilter"}), "foreign": True}}
    result = run_check(monkeypatch, Failing(RuntimeError("403 Forbidden")), probes)
    trace = result["trace"]
    assert trace["verdict"]["category"] == "network_filter"
    assert "am Token liegt das nicht" in trace["verdict"]["cause"]
    reached = next(s for s in trace["steps"] if s["key"] == "github_reachable")
    assert reached["status"] == "failed" and reached["facts"]["Antwort von"] == "WebFilter"
    assert not [s for s in trace["steps"] if s["key"] == "github_token"]


def probe_github(monkeypatch, handler):
    seen = []

    def record(request):
        seen.append(request)
        return handler(request)

    def client(**options):
        del options["proxy"], options["verify"]
        return REAL_ASYNC_CLIENT(transport=httpx.MockTransport(record), **options)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return asyncio.run(REAL_GITHUB_PROBES(TOKEN, None)), seen


def test_the_token_is_not_sent_to_a_filter_that_answers_for_github(monkeypatch):
    probes, seen = probe_github(
        monkeypatch, lambda request: httpx.Response(403, html="<html>Blocked</html>")
    )
    assert list(probes) == ["reach"] and probes["reach"]["foreign"] is True
    assert len(seen) == 1 and "authorization" not in seen[0].headers
    # A server error without the id may be GitHub's own outage page: not called a filter.
    probes, seen = probe_github(monkeypatch, lambda request: httpx.Response(503, html="down"))
    assert probes["reach"]["foreign"] is False and len(seen) == 3

    def github(request):
        return httpx.Response(
            200, json={"login": "colleague"}, headers={"X-GitHub-Request-Id": "27DD:1"}
        )

    probes, seen = probe_github(monkeypatch, github)
    assert probes["reach"]["foreign"] is False and probes["user"]["status"] == 200
    assert [request.url.path for request in seen] == ["/", "/user", "/copilot_internal/user"]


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
