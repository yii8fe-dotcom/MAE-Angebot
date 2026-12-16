"""Advisory weights for the sub-criteria, requested by the user and never applied here.

Copilot sees the criteria and the requirements of the reference specification. It never
sees suppliers, offers, results or points: weights chosen with the outcome in view could
favour one supplier. It names an importance and a reason; the application derives the
weight, and only the user puts it into the draft.
"""

import asyncio
import json
import logging
from contextlib import suppress
from dataclasses import dataclass, field

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.application.analysis.prompts.prompt_registry import SYSTEM, WEIGHT_ADVICE
from app.application.analysis.tasks.structured_tasks import isolated_json_call
from app.application.analysis.tasks.task_prompts import prompt_schema
from app.application.ports import model_provider
from app.application.token_meter import usage_scope
from app.domain.matrix_models import GROUPS
from app.domain.model_policy import positive, session_options
from app.domain.models import now
from app.domain.weight_suggestions import IMPORTANCE_FACTORS, Importance, suggested_weights
from app.infrastructure.budgeting import estimate_tokens
from app.infrastructure.fingerprint import fingerprint
from app.infrastructure.response_validation import (
    RequiredText,
    json_content,
    validation_feedback,
)

logger = logging.getLogger(__name__)
CONNECT_SECONDS = 45


class AdviceError(ValueError):
    """A deliberately user-readable error, never a provider exception string."""


class CriterionAdvice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    criterion_id: str
    importance: Importance
    reason: RequiredText
    requirement_ids: list[str] = Field(min_length=1)


class WeightAdviceResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    complete: bool
    criteria: list[CriterionAdvice]


@dataclass
class Plan:
    """What can be judged, and why the other criteria keep their weight."""

    groups: dict[str, list] = field(default_factory=dict)
    requirements: dict[str, list] = field(default_factory=dict)
    skipped: list[dict] = field(default_factory=list)

    @property
    def criteria(self):
        return [criterion for members in self.groups.values() for criterion in members]

    @property
    def basis(self):
        return fingerprint(self.source(None))

    def source(self, weights):
        return {
            "groups": [
                {
                    "group": group,
                    "criteria": [
                        {
                            "criterion_id": c.id,
                            "title": c.title,
                            "explanation": c.explanation,
                            **({"current_weight": round(weights[c.id], 4)} if weights else {}),
                            "requirements": [
                                r.model_dump(
                                    include={"id", "title", "text", "priority", "conditions"}
                                )
                                for r in self.requirements[c.id]
                            ],
                        }
                        for c in members
                    ],
                }
                for group, members in self.groups.items()
            ]
        }


def plan_advice(project, weights) -> Plan:
    """Only criteria with requirements can be judged, and only against one another."""
    plan = Plan()
    for group in GROUPS:
        judged = []
        for criterion in project.matrix.criteria:
            if criterion.group_id != group or criterion.id not in weights:
                continue
            linked = [
                r
                for r in project.requirements
                if criterion.id in r.criterion_ids or r.id in criterion.requirement_ids
            ]
            cause = (
                "no_requirements"
                if not linked
                else "zero_weight"
                if weights[criterion.id] == 0
                else None
            )
            if cause:
                plan.skipped.append({"criterion_id": criterion.id, "cause": cause})
            else:
                judged.append(criterion)
                plan.requirements[criterion.id] = linked
        if len(judged) > 1:
            plan.groups[group] = judged
        else:
            plan.skipped += [{"criterion_id": c.id, "cause": "no_counterpart"} for c in judged]
    # A criterion that only exists in the unsaved draft has no requirements yet.
    known = {c.id for c in project.matrix.criteria}
    plan.skipped += [
        {"criterion_id": i, "cause": "no_requirements"} for i in weights if i not in known
    ]
    return plan


def check_advice(response: WeightAdviceResponse, plan: Plan) -> None:
    if not response.complete:
        raise ValueError("complete must be true: judge every supplied criterion.")
    expected = {c.id for c in plan.criteria}
    answered = [item.criterion_id for item in response.criteria]
    if len(answered) != len(expected) or set(answered) != expected:
        raise ValueError("Return every supplied criterion_id exactly once and no other.")
    for item in response.criteria:
        allowed = {r.id for r in plan.requirements[item.criterion_id]}
        if not set(item.requirement_ids) <= allowed:
            raise ValueError(
                f"requirement_ids of {item.criterion_id} must come from its own requirements."
            )


def advice_items(response, plan, weights) -> list[dict]:
    answers = {item.criterion_id: item for item in response.criteria}
    items = []
    for members in plan.groups.values():
        ids = [c.id for c in members]
        shares = suggested_weights(
            {i: weights[i] for i in ids}, {i: answers[i].importance for i in ids}
        )
        items += [
            {
                **answers[i].model_dump(),
                "weight": weights[i],
                "factor": IMPORTANCE_FACTORS[answers[i].importance],
                "suggested_weight": shares[i],
            }
            for i in ids
        ]
    return items


async def ask_for_advice(project, plan, weights) -> list[dict]:
    """One request; a formally invalid answer is corrected once."""
    provider = model_provider()
    analysed = project.run.mode == "copilot" and project.run.model
    name = project.run.model if analysed else "auto"
    options = (
        session_options(project.run)
        if analysed
        else {"reasoning_effort": None, "context_tier": "default"}
    )
    client = provider.new_client()
    try:
        await asyncio.wait_for(provider.start_client(client), CONNECT_SECONDS)
        model = (await asyncio.wait_for(provider.available_models(client), CONNECT_SECONDS)).get(
            name
        )
        if not model:
            raise AdviceError(
                f"Das Modell „{name}“ der Analyse ist für diesen Copilot-Zugang nicht verfügbar."
            )
        try:
            provider.validate_options(model, options)
        except ValueError as error:
            raise AdviceError(str(error)) from error
        limit = positive(provider.model_limits(model, options["context_tier"])["max_prompt_tokens"])
        payload = plan.source(weights)
        correction = None
        for _attempt in range(2):
            body = {
                "task": "weight_advice",
                "instruction": WEIGHT_ADVICE,
                "output_schema": prompt_schema(WeightAdviceResponse),
                "source_data": payload,
                **({"correct_previous_answer": correction} if correction else {}),
            }
            prompt = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
            if limit and estimate_tokens(SYSTEM + prompt) > limit:
                raise AdviceError(
                    "Die zugeordneten Anforderungen passen nicht vollständig in eine Anfrage an dieses Modell."
                )
            answer = await isolated_json_call(
                client,
                name,
                "weight_advice",
                payload,
                prompt,
                prompt_schema(WeightAdviceResponse),
                **options,
            )
            try:
                response = WeightAdviceResponse.model_validate_json(json_content(answer))
                check_advice(response, plan)
                return advice_items(response, plan, weights)
            except ValidationError as error:
                correction = validation_feedback(error)
            except ValueError as error:
                correction = [{"reason": str(error)}]
        raise AdviceError(
            "Copilot hat keine verwertbare Empfehlung geliefert. Die Gewichte bleiben unverändert."
        )
    finally:
        with suppress(Exception):
            await provider.stop_client(client)


class WeightAdvisor:
    """The latest suggestion per comparison, kept in memory until the application closes."""

    def __init__(self, projects):
        self.projects = projects
        self.tasks: dict[str, asyncio.Task] = {}
        self.states: dict[str, dict] = {}

    def state(self, project) -> dict:
        state = self.states.get(project.id)
        if state is None:
            return {"status": "idle"}
        # Weights are the user's to change; only a changed basis makes the advice outdated.
        current = plan_advice(project, state["weights"]).basis if project.matrix else None
        return {
            **{k: v for k, v in state.items() if k not in ("weights", "basis")},
            "outdated": current != state["basis"],
        }

    def start(self, project, weights: dict[str, float], scenario_id: str | None = None) -> dict:
        if not project.matrix:
            raise ValueError("Es ist keine Matrixvorlage hinterlegt.")
        if project.run.status == "running":
            raise ValueError("Bitte warten, bis die laufende Analyse beendet oder pausiert ist.")
        running = self.tasks.get(project.id)
        if running and not running.done():
            raise ValueError("Copilot erstellt gerade einen Gewichtungsvorschlag.")
        plan = plan_advice(project, weights)
        if not plan.groups:
            raise ValueError(
                "Für einen Vorschlag braucht mindestens eine Gruppe zwei gewichtete Kriterien mit "
                "zugeordneten Anforderungen aus dem Lastenheft."
            )
        if not model_provider().configured():
            raise ValueError(
                "GitHub Copilot ist noch nicht verbunden. Bitte zuerst den Zugang unter "
                "„Copilot verbinden“ einrichten."
            )
        state = {
            "status": "running",
            "created_at": now(),
            "error": None,
            "items": [],
            "skipped": plan.skipped,
            "scenario_id": scenario_id,
            "weights": weights,
            "basis": plan.basis,
        }
        self.states[project.id] = state
        task = asyncio.create_task(self._advise(project.model_copy(deep=True), plan, state))
        self.tasks[project.id] = task
        return self.state(project)

    async def _advise(self, project, plan, state):
        try:
            with usage_scope(project.id):
                state["items"] = await ask_for_advice(project, plan, state["weights"])
            state["status"] = "completed"
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            state.update(status="failed", error="Copilot hat nicht rechtzeitig geantwortet.")
        except AdviceError as error:
            state.update(status="failed", error=str(error))
        except Exception as error:  # noqa: BLE001 — do not expose provider credentials
            logger.warning("Gewichtungsvorschlag fehlgeschlagen (%s).", type(error).__name__)
            state.update(status="failed", error=model_provider().friendly_error(error))

    async def discard(self, project_id: str) -> None:
        """Stops a running request or removes a shown suggestion."""
        self.states.pop(project_id, None)
        task = self.tasks.pop(project_id, None)
        if task and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def shutdown(self) -> None:
        for project_id in tuple(self.tasks):
            await self.discard(project_id)
