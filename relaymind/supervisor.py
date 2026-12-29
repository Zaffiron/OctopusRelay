"""The planning request and the strict check of a supervisor's answer. Model output is untrusted."""

import json

from .providers import CREDENTIAL_MARKER

MAX_TASKS = 20
MAX_OBJECTIVE_BYTES = 1024
MAX_PROPOSAL_BYTES = 65536
MAX_NOTE_CHARACTERS = 4000
# Rejected proposals allowed for one plan, across all routes and runs.
MAX_REJECTED_PROPOSALS = 3

PLAN_MESSAGE = f"""\
You plan work for a controller that runs tasks one at a time, in the order you list them.
Split the user's goal into the fewest tasks that complete it, at most {MAX_TASKS}.
Reply with one JSON object only, with exactly these keys:
"plan_version": 1
"tasks": a nonempty list of objects with exactly these keys:
  "objective": one line of plain text that a worker can follow alone, at most {MAX_OBJECTIVE_BYTES} bytes
  "depends_on": numbers of earlier tasks that this one needs, counting from 1, or []
  "acceptance": how to tell that the task is done
"rationale": why the work is split this way
"risks": a list of unresolved risks, or []
Never include passwords, keys or other secrets."""


def object_schema(**properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


PLAN_SCHEMA = object_schema(
    plan_version={"type": "integer"},
    tasks={"type": "array", "items": object_schema(
        objective={"type": "string"},
        depends_on={"type": "array", "items": {"type": "integer"}},
        acceptance={"type": "string"},
    )},
    rationale={"type": "string"},
    risks={"type": "array", "items": {"type": "string"}},
)


class ProposalError(ValueError):
    """The reason is safe to log: it never quotes the proposal."""


def _require(condition, reason):
    if not condition:
        raise ProposalError(reason)


def _note(value):
    return isinstance(value, str) and len(value) <= MAX_NOTE_CHARACTERS


def parse_proposal(output, version):
    """Return the proposal, or raise ProposalError. Nothing is repaired or guessed.

    A task may depend only on tasks listed before it, so a valid list has no cycles
    and is already in an order that can run.
    """
    _require(len(output) <= MAX_PROPOSAL_BYTES, "proposal_too_large")
    try:
        proposal = json.loads(output)
    except (ValueError, RecursionError):
        raise ProposalError("proposal_not_json") from None
    _require(isinstance(proposal, dict) and set(proposal) == set(PLAN_SCHEMA["required"]),
             "proposal_wrong_fields")
    _require(type(proposal["plan_version"]) is int and proposal["plan_version"] == version,
             "proposal_stale_version")
    _require(_note(proposal["rationale"]) and isinstance(proposal["risks"], list)
             and len(proposal["risks"]) <= MAX_TASKS and all(map(_note, proposal["risks"])),
             "proposal_invalid_notes")
    tasks = proposal["tasks"]
    _require(isinstance(tasks, list) and 0 < len(tasks) <= MAX_TASKS, "proposal_invalid_task_count")
    fields = set(PLAN_SCHEMA["properties"]["tasks"]["items"]["required"])
    for number, task in enumerate(tasks, 1):
        _require(isinstance(task, dict) and set(task) == fields and _note(task["acceptance"]),
                 "proposal_wrong_fields")
        objective = task["objective"]
        _require(isinstance(objective, str) and objective and objective == objective.strip()
                 and objective.isprintable() and len(objective.encode()) <= MAX_OBJECTIVE_BYTES,
                 "proposal_invalid_objective")
        _require(not CREDENTIAL_MARKER.search(objective), "proposal_contains_secret")
        needs = task["depends_on"]
        _require(isinstance(needs, list) and all(type(n) is int and 1 <= n < number for n in needs)
                 and len(set(needs)) == len(needs), "proposal_invalid_dependency")
    return proposal
