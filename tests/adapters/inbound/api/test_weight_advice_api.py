"""The advice endpoint with a simulated Copilot: what it sees, and what it may change."""

import asyncio
import json
import math
import time
from types import SimpleNamespace

import pytest

from app.adapters.inbound.api.desktop_bridge import active_work
from app.adapters.outbound.documents.matrix_import import create_configuration
from app.adapters.outbound.persistence.matrix_standard import bundled_template
from app.application.ports import model_provider
from app.application.workflow.demo import create_demo
from app.domain.matrix_models import ScoreReview
from app.domain.models import Requirement

SECRET = "GEHEIM-Lieferantendaten"


class FakeCopilot:
    """Answers with `reply(source_data)`; records prompts and reports usage like the SDK."""

    def __init__(self, reply):
        self.reply, self.prompts, self.stopped, self.aborted = reply, [], False, False

    async def create_session(self, **options):
        owner = self

        class Session:
            async def send_and_wait(self, prompt, **_):
                owner.prompts.append(json.loads(prompt))
                answer = owner.reply(owner.prompts[-1])
                if asyncio.iscoroutine(answer):
                    answer = await answer
                options["on_event"](
                    SimpleNamespace(
                        type="assistant.usage",
                        data=SimpleNamespace(input_tokens=100, output_tokens=20),
                    )
                )
                text = answer if isinstance(answer, str) else json.dumps(answer)
                return SimpleNamespace(data=SimpleNamespace(content=text))

            async def abort(self):
                owner.aborted = True

            async def disconnect(self):
                pass

        return Session()


def judged(prompt):
    return [c for g in prompt["source_data"]["groups"] for c in g["criteria"]]


def good_reply(prompt):
    return {
        "complete": True,
        "criteria": [
            {
                "criterion_id": c["criterion_id"],
                "importance": "higher" if index == 0 else "same",
                "reason": "Die Taktzeit ist verbindlich und bestimmt die Auslegung.",
                "requirement_ids": [c["requirements"][0]["id"]],
            }
            for index, c in enumerate(judged(prompt))
        ],
    }


@pytest.fixture
def project(client):
    project = create_demo()
    project.is_demo = False
    project.matrix = create_configuration(bundled_template(), "cgp-01")
    project.run.status, project.run.mode, project.run.model = "completed", "copilot", "fixture"
    quality = [c for c in project.matrix.criteria if c.active and c.group_id == "quality"]
    project.requirements = [
        Requirement(id=f"r{i}", title=f"Anforderung {i}", text="Muss gelten.", source="ref/1",
                    criterion_ids=[c.id])
        for i, c in enumerate(quality[:3])
    ]  # fmt: skip
    project.suppliers[0].name = project.suppliers[0].internal_notes = SECRET
    project.matrix.scores = [
        ScoreReview(
            supplier_id=project.suppliers[0].id,
            criterion_id=quality[0].id,
            points=10,
            rationale=SECRET,
        )
    ]
    client.app.state.store.save(project)
    return project


@pytest.fixture
def copilot(monkeypatch):
    def connect(reply):
        fake, provider = FakeCopilot(reply), model_provider()

        async def nothing(_client):
            pass

        async def stop(_client):
            fake.stopped = True

        async def models(_client):
            return {"fixture": SimpleNamespace(id="fixture")}

        # Auto reports no limits; the small request must work without them.
        unknown = {"context_tokens": None, "max_prompt_tokens": None, "max_output_tokens": None}
        monkeypatch.setattr(provider, "configured", lambda: True)
        monkeypatch.setattr(provider, "new_client", lambda **_: fake)
        monkeypatch.setattr(provider, "start_client", nothing)
        monkeypatch.setattr(provider, "stop_client", stop)
        monkeypatch.setattr(provider, "available_models", models)
        monkeypatch.setattr(provider, "validate_options", lambda *_: None)
        monkeypatch.setattr(provider, "model_limits", lambda *_: unknown)
        monkeypatch.setattr(provider, "session_transport_options", lambda *_: {})
        return fake

    return connect


def url(project):
    return f"/api/projects/{project.id}/matrix/weights/advice"


def sub_weights(project):
    scenario = project.matrix.scenarios[0]
    return {c.id: scenario.sub[c.id] for c in project.matrix.criteria if c.active}


def request_advice(client, project):
    response = client.post(url(project), json={"weights": sub_weights(project)})
    assert response.status_code == 202, response.text
    return response.json()


def finished(client, project):
    for _ in range(200):
        state = client.get(url(project)).json()
        if state["status"] != "running":
            return state
        time.sleep(0.02)
    raise AssertionError("The advice never finished")


def test_advice_sees_only_the_specification_and_changes_nothing(client, project, copilot):
    fake = copilot(good_reply)
    before = client.app.state.store.get(project.id).model_dump_json()
    assert client.get(url(project)).json() == {"status": "idle"}
    request_advice(client, project)
    state = finished(client, project)
    assert state["status"] == "completed", state
    assert state["outdated"] is False and fake.stopped

    sent = json.dumps(fake.prompts, ensure_ascii=False)
    assert SECRET not in sent
    assert all(s.id not in sent and s.name not in sent for s in project.suppliers)
    assert len(judged(fake.prompts[0])) == 3

    weights = sub_weights(project)
    ids = [item["criterion_id"] for item in state["items"]]
    assert len(ids) == 3
    assert math.isclose(
        sum(item["suggested_weight"] for item in state["items"]),
        sum(weights[i] for i in ids),
        abs_tol=1e-12,
    )
    first = state["items"][0]
    assert first["suggested_weight"] > first["weight"] == weights[ids[0]]
    assert first["factor"] == 1.5 and state["items"][1]["factor"] == 1
    causes = {s["criterion_id"]: s["cause"] for s in state["skipped"]}
    assert set(causes) == set(weights) - set(ids)
    assert set(causes.values()) == {"no_requirements"}
    assert client.app.state.store.get(project.id).model_dump_json() == before
    usage = client.get("/api/usage", params={"project_id": project.id}).json()
    assert usage["comparison"]["calls"] == 1


def test_a_changed_requirement_marks_the_advice_as_outdated(client, project, copilot):
    copilot(good_reply)
    request_advice(client, project)
    finished(client, project)
    client.app.state.store.get(project.id).requirements[0].text = "Gilt jetzt anders."
    assert client.get(url(project)).json()["outdated"] is True
    assert client.delete(url(project)).json() == {"status": "idle"}
    assert client.get(url(project)).json() == {"status": "idle"}


@pytest.mark.parametrize("fault", ["json", "missing", "foreign", "incomplete"])
def test_an_invalid_answer_is_corrected_once(client, project, copilot, fault):
    def reply(prompt):
        answer = good_reply(prompt)
        if "correct_previous_answer" in prompt:
            return answer
        if fault == "json":
            return "Leider nein"
        if fault == "missing":
            answer["criteria"].pop()
        elif fault == "foreign":
            answer["criteria"][0]["requirement_ids"] = ["r2"]
        else:
            answer["complete"] = False
        return answer

    fake = copilot(reply)
    request_advice(client, project)
    assert finished(client, project)["status"] == "completed"
    assert len(fake.prompts) == 2


def test_a_useless_answer_fails_without_a_suggestion(client, project, copilot):
    fake = copilot(lambda _: "{}")
    request_advice(client, project)
    state = finished(client, project)
    assert state["status"] == "failed" and state["items"] == []
    assert "Gewichte bleiben unverändert" in state["error"]
    assert len(fake.prompts) == 2


def test_a_running_request_can_be_stopped(client, project, copilot):
    async def forever(_prompt=None):
        await asyncio.sleep(60)

    fake = copilot(lambda _: forever())
    assert request_advice(client, project)["status"] == "running"
    response = client.post(url(project), json={"weights": sub_weights(project)})
    assert response.status_code == 400 and "gerade" in response.json()["detail"]
    for _ in range(100):
        if fake.prompts:
            break
        time.sleep(0.02)
    assert client.delete(url(project)).json() == {"status": "idle"}
    assert fake.aborted and fake.stopped
    assert client.get(url(project)).json() == {"status": "idle"}


def test_advice_needs_a_connection_a_basis_and_an_idle_comparison(client, project, copilot):
    body = {"weights": sub_weights(project)}
    assert "nicht verbunden" in client.post(url(project), json=body).json()["detail"]
    fake = copilot(good_reply)
    stored = client.app.state.store.get(project.id)
    stored.run.status = "running"
    assert "laufende Analyse" in client.post(url(project), json=body).json()["detail"]
    stored.run.status = "completed"
    stored.requirements = stored.requirements[:1]
    assert "zwei gewichtete Kriterien" in client.post(url(project), json=body).json()["detail"]
    assert not fake.prompts


def test_an_unsaved_criterion_is_named_and_the_scenario_is_kept(client, project, copilot):
    copilot(good_reply)
    body = {"weights": sub_weights(project) | {"draft-only": 0.0}, "scenario_id": "copy"}
    assert client.post(url(project), json=body).status_code == 202
    state = finished(client, project)
    assert {"criterion_id": "draft-only", "cause": "no_requirements"} in state["skipped"]
    assert state["scenario_id"] == "copy"


def test_a_running_request_counts_as_active_work(client, project, copilot):
    async def forever(_prompt=None):
        await asyncio.sleep(60)

    copilot(lambda _: forever())
    assert not active_work(client.app)
    request_advice(client, project)
    assert active_work(client.app)
    client.delete(url(project))
    assert not active_work(client.app)


@pytest.mark.parametrize(
    ("fault", "expected"),
    [("model", "nicht verfügbar"), ("size", "passen nicht"), ("crash", None), ("slow", "recht")],
)
def test_a_failure_is_explained_without_provider_details(
    client, project, copilot, monkeypatch, fault, expected
):
    async def no_models(_client):
        return {}

    def reply(_prompt):
        raise TimeoutError if fault == "slow" else RuntimeError("token=ghp_secret")

    fake = copilot(reply if fault in ("crash", "slow") else good_reply)
    if fault == "model":
        monkeypatch.setattr(model_provider(), "available_models", no_models)
    if fault == "size":
        limits = {"context_tokens": 10, "max_prompt_tokens": 10, "max_output_tokens": 10}
        monkeypatch.setattr(model_provider(), "model_limits", lambda *_: limits)
    request_advice(client, project)
    state = finished(client, project)
    assert state["status"] == "failed" and state["items"] == [] and fake.stopped
    assert state["error"] and "ghp_secret" not in state["error"]
    assert expected is None or expected in state["error"]
