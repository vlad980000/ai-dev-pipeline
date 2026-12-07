from .models import State, TERMINAL

TRANSITIONS = {
    State.CREATED: {State.PLANNING},
    State.PLANNING: {State.DEVELOPING},
    State.DEVELOPING: {State.TESTING},
    State.TESTING: {State.REVIEWING, State.DEVELOPING},
    State.REVIEWING: {State.QUALITY_GATE, State.DEVELOPING},
    State.QUALITY_GATE: {State.AWAITING_APPROVAL, State.DEVELOPING},
    State.AWAITING_APPROVAL: {State.COMPLETED, State.DEVELOPING},
}


class InvalidTransition(ValueError):
    pass


def validate_transition(source: State, target: State) -> None:
    if source in TERMINAL or (
        target not in {State.BLOCKED, State.FAILED, State.CANCELLED}
        and target not in TRANSITIONS[source]
    ):
        raise InvalidTransition(f"{source} → {target}")
