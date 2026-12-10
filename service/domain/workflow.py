"""Connect measured operation evidence to incident reports and live decisions."""
from . import diagnostics, dispatches, inventory, observations
from . import shade_rotation as rules


def configure(db):
    inventory.configure(db)
    observations.configure(db)
    diagnostics.configure(db)
    dispatches.configure(db)


def stage(db, data):
    return inventory.stage(db, data, rules.asset)


def record(db, data):
    frame = observations.append(db, data, rules.measurement)
    return diagnostics.report(db, frame, rules.analyze)


def recommend(db, data):
    return dispatches.compose(db, data, rules)


def inspect_recommendation(db, data):
    return dispatches.inspect(db, data, rules)


def release_rotation(db, data):
    return dispatches.release(db, data, rules)


def inspect_release(db, data):
    return dispatches.receipt_detail(db, data, rules)


ACTIONS = {
    "stage-waterfront-guide-roster": stage,
    "publish-shade-rotation-supply": inventory.publish,
    "measure-waterfront-coverage": record,
    "rank-waterfront-shade-rotation": recommend,
    "release-guide-rotation": release_rotation,
    "inventory-history": inventory.history,
    "diagnose-incidents": diagnostics.review,
    "incident-history": diagnostics.events,
    "compare-invariant-residuals": diagnostics.drift,
    "list-inventory-incidents": diagnostics.open_by_inventory,
    "list-measurement-frames": observations.history,
    "list-measurement-streams": observations.streams,
    "inspect-measurements-at": observations.by_time,
    "compare-measurement-frames": observations.difference,
    "inspect-recommendation": inspect_recommendation,
    "inspect-release": inspect_release,
    "list-releases": dispatches.release_history,
    **getattr(rules, "ACTIONS", {}),
}

REPLAY_ACTIONS = set()

# These actions compute rotations or arbitrate openings: they run on a deferred
# (read-snapshot) transaction with a short write phase, so one event's scheduling
# does not block the other event's requests.
DEFERRED_ACTIONS = {
    "rank-waterfront-shade-rotation",
    "release-guide-rotation",
    "inspect-recommendation",
    "inspect-release",
}
