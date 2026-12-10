"""Create recommendations against a precise evidence revision and release only current clean plans."""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import diagnostics, inventory as inputs, observations


REQUEST = ("stream", "request_id")
# Pending opening applications competing for the same staff pool are arbitrated
# against at most this many rival requests per check.
COMPETITOR_CAP = 8


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS dispatch_proposals (
            request_id TEXT PRIMARY KEY, stream TEXT NOT NULL, revision INTEGER NOT NULL, digest TEXT NOT NULL,
            inventory_version INTEGER NOT NULL REFERENCES feed_publications(version), criteria TEXT NOT NULL,
            recommendation TEXT NOT NULL, FOREIGN KEY(stream, revision) REFERENCES measurement_frames(stream, revision)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS release_register (
            receipt TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE REFERENCES dispatch_proposals(request_id),
            operator TEXT NOT NULL, released_at INTEGER NOT NULL, selection TEXT NOT NULL
        )
    """)


def load(db, request_id):
    row = db.execute("SELECT * FROM dispatch_proposals WHERE request_id=?", (request_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "recommendation_unknown", "No recommendation with this request identity")
    return row


def overlaps(left, right):
    return max(0, min(left["end_at"], right["end_at"]) - max(left["start_at"], right["start_at"])) > 0


def compose(db, data, rule):
    inputs.fields(data, (*REQUEST, *rule.REQUIRED), rule.OPTIONAL)
    identity = inputs.token(data["request_id"], "request_id")
    stream = inputs.token(data["stream"], "stream")
    request = rule.query({key: value for key, value in data.items() if key not in REQUEST})
    checksum = payload_hash(data)
    existing = db.execute("SELECT digest, recommendation FROM dispatch_proposals WHERE request_id=?",
                          (identity,)).fetchone()
    if existing:
        if existing["digest"] != checksum:
            raise ServiceError(409, "request_conflict", "Request identifier already names different criteria")
        return json.loads(existing["recommendation"])
    frame = observations.load(db, stream)
    if frame is None:
        raise ServiceError(409, "measurement_missing", "Supply a measured frame before requesting recommendations")
    active = inputs.active(db)
    if frame.inventory_version != active["version"]:
        raise ServiceError(409, "inventory_moved", "Record a frame against the active inventory version")
    inventory = observations.known_inventory(db, frame)
    health = diagnostics.get(db, stream, frame.revision)
    if health["incident_count"]:
        options = []
        reason = "invariant_hold"
    else:
        # Staff already committed on valid receipts stays occupied, so applications
        # that can be scheduled at the same time all receive signable rotations.
        options = rule.rank(inventory, [*frame.rows, *committed_rows(db)], request, frame.at)
        reason = "ready" if options else "no_match"
    seen = set()
    for item in options:
        if not isinstance(item["id"], str) or not 1 <= len(item["id"]) <= 260 or item["id"] in seen:
            raise RuntimeError("Ranking emitted invalid option identifiers")
        seen.add(item["id"])
    report = {"request_id": identity, "stream": stream, "revision": frame.revision, "inventory_version": active["version"],
              "status": reason, "options": options, "incident_count": health["incident_count"],
              "open_rules": sorted(health["counts_by_rule"]), "frame_digest": frame.digest}
    db.execute("INSERT INTO dispatch_proposals VALUES (?, ?, ?, ?, ?, ?, ?)",
               (identity, stream, frame.revision, checksum, active["version"], encode(request), encode(report)))
    return report


def base_validity(db, row):
    latest = observations.load(db, row["stream"])
    active = inputs.active(db)
    if row["inventory_version"] != active["version"]:
        return "inventory_moved"
    if row["revision"] != latest.revision:
        return "measurements_moved"
    return json.loads(row["recommendation"])["status"]


def is_released(db, request_id):
    return db.execute("SELECT 1 FROM release_register WHERE request_id=?", (request_id,)).fetchone() is not None


def committed_rows(db):
    """Duty slots still owed to valid receipts: their people stay busy for those windows."""
    committed = []
    for row in db.execute("""
        SELECT p.stream, p.revision, p.inventory_version, p.recommendation, r.selection
        FROM release_register r JOIN dispatch_proposals p USING(request_id)
    """):
        if base_validity(db, row) != "ready":
            continue
        committed.extend(json.loads(row["selection"])["rotation"])
    return committed


def pending_competitors(db, row):
    mine = json.loads(row["criteria"])["posts"]
    rivals = []
    for other in db.execute("SELECT * FROM dispatch_proposals WHERE request_id!=?", (row["request_id"],)):
        if len(rivals) >= COMPETITOR_CAP:
            break
        if is_released(db, other["request_id"]):
            continue
        if json.loads(other["recommendation"])["status"] != "ready":
            continue
        if base_validity(db, other) != "ready":
            continue
        posts = json.loads(other["criteria"])["posts"]
        if any(overlaps(a, b) for a in mine for b in posts):
            rivals.append(other)
    return rivals


def priority(row):
    """The service decides which opening sells first: paid events (money already
    collected) outrank earlier sale deadlines, which outrank request order."""
    sale = json.loads(row["criteria"]).get("sale") or {}
    return (not sale.get("paid", False), sale.get("stop_at", inputs.MAX_AT), row["request_id"])


def allocate(db, proposals, committed, rule):
    """Joint opening check in priority order: each proposal stays signable while the
    union of every accepted request so far still fits the remaining staff pool."""
    ordered = sorted(proposals, key=priority)
    active = inputs.active(db)
    inventory = {item["id"]: item for item in inputs.rows(db, active["feed"])}
    frames = {}
    for proposal in ordered:
        key = (proposal["stream"], proposal["revision"])
        if key not in frames:
            frames[key] = observations.load(db, *key)
    rows = list(committed)
    for frame in frames.values():
        rows.extend(frame.rows)
    at = min(frame.at for frame in frames.values())
    kept_posts, kept_heat, kept_rest = [], None, None
    outcome = {}
    for proposal in ordered:
        criteria = json.loads(proposal["criteria"])
        trial = [*kept_posts, *criteria["posts"]]
        heat = criteria["heat"] if kept_heat is None else min(kept_heat, criteria["heat"])
        rest = criteria["rest"] if kept_rest is None else max(kept_rest, criteria["rest"])
        request = {"posts": trial, "heat": heat, "rest": rest, "limit": 1}
        options = rule.rank(inventory, rows, request, at)
        if options:
            outcome[proposal["request_id"]] = options[0]
            kept_posts, kept_heat, kept_rest = trial, heat, rest
        else:
            outcome[proposal["request_id"]] = None
    return outcome


def describe_sale(sale):
    kind = {"group": "团客场", "individual": "散客场"}.get((sale or {}).get("kind"), "开场")
    parts = [kind]
    if (sale or {}).get("paid"):
        parts.append("已收款")
    if (sale or {}).get("stop_at") is not None:
        parts.append(f"停售{sale['stop_at']}")
    return "·".join(parts)


def arbitrate(db, row, rule):
    """Live opening decision: ready only when the request still has a candidate that
    avoids valid receipts, and the staff pool covers it after higher-priority rivals."""
    base = base_validity(db, row)
    if base != "ready":
        return {"validity": base, "reason": None, "conflicted": []}
    if is_released(db, row["request_id"]):
        return {"validity": "ready", "reason": None, "conflicted": []}
    committed = committed_rows(db)
    rivals = pending_competitors(db, row)
    if not committed and not rivals:
        return {"validity": "ready", "reason": None, "conflicted": []}
    options = json.loads(row["recommendation"])["options"]
    conflicted = sorted(option["id"] for option in options
                        if any(other["volunteer"] == slot["volunteer"] and overlaps(slot, other)
                               for slot in option["rotation"] for other in committed))
    if len(conflicted) == len(options):
        return {"validity": "options_committed",
                "reason": {"code": "options_committed", "conflicted_options": conflicted,
                           "message": "全部候选班次与有效签发单撞期，请用新的 request_id 重新申请"},
                "conflicted": conflicted}
    if not rivals:
        return {"validity": "ready", "reason": None, "conflicted": conflicted}
    outcome = allocate(db, [row, *rivals], committed, rule)
    if outcome[row["request_id"]] is not None:
        return {"validity": "ready", "reason": None, "conflicted": conflicted}
    winners = [other for other in sorted(rivals, key=priority) if outcome[other["request_id"]] is not None]
    reserved_by = [{"request_id": other["request_id"], "sale": json.loads(other["criteria"]).get("sale")}
                   for other in winners]
    if winners:
        why = "、".join(f"{describe_sale(entry['sale'])}「{entry['request_id']}」" for entry in reserved_by)
        message = f"人手不足以同时开售撞期场次，{why}优先"
    else:
        message = "可用人手已被有效签发单占用，本场暂不可开售"
    return {"validity": "staff_reserved",
            "reason": {"code": "staff_reserved", "message": message, "reserved_by": reserved_by},
            "conflicted": conflicted}


def verify(db, row, rule):
    return arbitrate(db, row, rule)["validity"]


def inspect(db, data, rule):
    inputs.fields(data, ("request_id",))
    row = load(db, inputs.token(data["request_id"], "request_id"))
    outcome = arbitrate(db, row, rule)
    report = json.loads(row["recommendation"]) | {"criteria": json.loads(row["criteria"]),
                                                  "validity": outcome["validity"]}
    if outcome["conflicted"]:
        report["conflicted_options"] = outcome["conflicted"]
    if outcome["reason"] is not None:
        report["detail"] = outcome["reason"]
    return report


def release(db, data, rule):
    inputs.fields(data, ("receipt", "request_id", "operator", "option_id", "released_at"))
    receipt = inputs.token(data["receipt"], "receipt")
    identity = inputs.token(data["request_id"], "request_id")
    operator = inputs.token(data["operator"], "operator")
    at = inputs.timestamp(data["released_at"], "released_at")
    target = data["option_id"]
    if not isinstance(target, str) or not 1 <= len(target) <= 260:
        raise ValueError("option_id must identify a listed recommendation")
    row = load(db, identity)
    previous = db.execute("SELECT * FROM release_register WHERE receipt=?", (receipt,)).fetchone()
    if previous:
        if (previous["request_id"], previous["operator"], previous["released_at"], json.loads(previous["selection"])["id"]) == (identity, operator, at, target):
            return public_receipt(previous, row)
        raise ServiceError(409, "receipt_conflict", "Receipt identifier already names another dispatch")
    outcome = arbitrate(db, row, rule)
    if outcome["validity"] != "ready":
        reason = outcome["reason"]
        raise ServiceError(409, outcome["validity"],
                           reason["message"] if reason else "Dispatch requires a current, eligible recommendation")
    frame = observations.load(db, row["stream"], row["revision"])
    if at < frame.at:
        raise ValueError("Release time cannot predate the measured frame")
    candidate = next((item for item in json.loads(row["recommendation"])["options"] if item["id"] == target), None)
    if candidate is None:
        raise ServiceError(404, "option_unknown", "No such option in the recommendation")
    if "release_until" in candidate and at > candidate["release_until"]:
        raise ServiceError(409, "option_window_elapsed", "The selected option has already reached its start window")
    # One person cannot hold overlapping shifts on two valid receipts.
    for slot in candidate["rotation"]:
        for other in committed_rows(db):
            if other["volunteer"] == slot["volunteer"] and overlaps(slot, other):
                raise ServiceError(409, "rotation_conflict",
                                   f"{slot['volunteer']} 在同时段已有另一张有效签发单")
    db.execute("INSERT INTO release_register VALUES (?, ?, ?, ?, ?)", (receipt, identity, operator, at, encode(candidate)))
    written = db.execute("SELECT * FROM release_register WHERE receipt=?", (receipt,)).fetchone()
    return public_receipt(written, row)


def public_receipt(receipt, proposal):
    return dict(receipt) | {"selection": json.loads(receipt["selection"]), "status": "released",
                            "stream": proposal["stream"], "revision": proposal["revision"],
                            "inventory_version": proposal["inventory_version"]}


def receipt_detail(db, data, rule):
    inputs.fields(data, ("receipt",))
    token = inputs.token(data["receipt"], "receipt")
    row = db.execute("SELECT * FROM release_register WHERE receipt=?", (token,)).fetchone()
    if row is None:
        raise ServiceError(404, "receipt_unknown", "No dispatch receipt with this identifier")
    proposal = load(db, row["request_id"])
    return public_receipt(row, proposal) | {"current_validity": verify(db, proposal, rule)}


def release_history(db, data):
    inputs.fields(data, ("stream",), ("limit",))
    stream = inputs.token(data["stream"], "stream")
    limit = inputs.number(data.get("limit", 15), "limit", 1, 100)
    rows = db.execute("""
        SELECT r.*, p.stream, p.revision, p.inventory_version FROM release_register r
        JOIN dispatch_proposals p USING(request_id) WHERE p.stream=?
        ORDER BY released_at DESC, receipt LIMIT ?
    """, (stream, limit))
    return {"stream": stream, "receipts": [public_receipt(row, row) for row in rows]}
