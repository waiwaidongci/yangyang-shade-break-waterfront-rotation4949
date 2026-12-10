"""Rotate waterfront volunteers across shaded and exposed guide posts with rest coverage."""
from collections import defaultdict

from ..codec import payload_hash
from . import diagnostics as diag, inventory as fields


REQUIRED = ("posts", "heat_minutes", "rest_minutes")
OPTIONAL = ("limit",)
PERSON = ("id", "kind", "zones", "experience", "from_at", "until_at", "max_heat_seconds")
ZONE = ("id", "kind", "shade", "demand")


def asset(data):
    if not isinstance(data, dict):
        raise ValueError("Expected an assignment source row")
    if data.get("kind") == "zone":
        fields.fields(data, ZONE)
        return {"id": fields.token(data["id"], "id"), "kind": "zone", "shade": fields.boolean(data["shade"], "shade"),
                "demand": fields.number(data["demand"], "demand", 1, 3)}
    fields.fields(data, PERSON)
    if data["kind"] != "volunteer":
        raise ValueError("Catalog record must be a zone or volunteer")
    first, last = fields.interval(data, "from_at", "until_at")
    return {"id": fields.token(data["id"], "id"), "kind": "volunteer", "zones": fields.tags(data["zones"], "zones", 12),
            "experience": fields.number(data["experience"], "experience", 0, 5), "from_at": first, "until_at": last,
            "max_heat_seconds": fields.number(data["max_heat_seconds"], "max_heat_seconds", 60, 18000)}


def measurement(data):
    fields.fields(data, ("event", "kind", "volunteer", "zone", "start_at", "end_at"))
    left, right = fields.interval(data)
    event = fields.token(data["event"], "event")
    if data["kind"] not in ("duty", "rest", "required"):
        raise ValueError("Measurement kind must be duty, rest or required")
    volunteer = fields.token(data["volunteer"], "volunteer")
    zone = fields.token(data["zone"], "zone")
    if (data["kind"] == "required") != (volunteer == "none"):
        raise ValueError("Coverage window is not an individual volunteer record")
    return {"event": event, "kind": data["kind"], "volunteer": volunteer, "zone": zone, "start_at": left, "end_at": right}


def intersects(a, b):
    return max(0, min(a["end_at"], b["end_at"]) - max(a["start_at"], b["start_at"]))


def window_support(required, assigned, headcount):
    left, right = required["start_at"], required["end_at"]
    timeline = sorted({left, right, *(max(left, min(right, row[key])) for row in assigned for key in ("start_at", "end_at"))})
    gaps = 0
    for a, b in zip(timeline, timeline[1:]):
        here = {row["volunteer"] for row in assigned if row["start_at"] <= a < row["end_at"]}
        gaps += max(0, headcount - len(here)) * (b - a)
    return gaps


def analyze(catalog, rows):
    faults, volunteers, posts, missing = [], defaultdict(list), defaultdict(list), []
    for row in rows:
        zone = catalog.get(row["zone"], {})
        person = catalog.get(row["volunteer"], {})
        if zone.get("kind") != "zone" or row["kind"] != "required" and person.get("kind") != "volunteer":
            faults.append(diag.finding("unknown_roster_reference", row["event"], 1, {"zone": row["zone"], "volunteer": row["volunteer"]}))
            continue
        if row["kind"] == "required":
            missing.append(row)
            continue
        if row["kind"] == "duty" and (zone["id"].lower() not in person["zones"] or row["start_at"] < person["from_at"] or row["end_at"] > person["until_at"]):
            faults.append(diag.finding("duty_not_eligible", row["event"], 1, {"zone": zone["id"], "volunteer": person["id"]}))
            continue
        volunteers[person["id"]].append(row | {"shade": zone["shade"]})
        if row["kind"] == "duty":
            posts[zone["id"]].append(row)
    for person_id, trace in volunteers.items():
        ordered = sorted(trace, key=lambda row: (row["start_at"], row["event"]))
        hot = 0
        for index, entry in enumerate(ordered):
            for earlier in ordered[:index]:
                shared = intersects(entry, earlier)
                if shared:
                    pair = "+".join(sorted((entry["event"], earlier["event"])))
                    faults.append(diag.finding("volunteer_exclusive", pair, shared, {"volunteer": person_id, "zones": sorted((entry["zone"], earlier["zone"]))}))
            duration = entry["end_at"] - entry["start_at"]
            if entry["kind"] == "rest" and entry["shade"] and duration >= 900:
                hot = 0
            elif entry["kind"] == "duty" and not entry["shade"]:
                hot += duration
                bound = catalog[person_id]["max_heat_seconds"]
                if hot > bound:
                    faults.append(diag.finding("heat_rest_window", entry["event"], hot - bound, {"volunteer": person_id, "heat_seconds": hot, "maximum": bound}))
    for demand in missing:
        zone = demand["zone"]
        incomplete = window_support(demand, posts[zone], catalog[zone]["demand"])
        if incomplete:
            faults.append(diag.finding("coverage_person_seconds", demand["event"], incomplete, {"zone": zone, "required": catalog[zone]["demand"]}))
    return faults


def query(data):
    raw = data["posts"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 6:
        raise ValueError("Schedule 1–6 period-and-zone combinations")
    rests, heat = fields.number(data["rest_minutes"], "rest_minutes", 15, 90), fields.number(data["heat_minutes"], "heat_minutes", 1, 180)
    checked = []
    for row in raw:
        fields.fields(row, ("zone", "start_at", "end_at"))
        a, b = fields.interval(row)
        slot = {"zone": fields.token(row["zone"], "zone"), "start_at": a, "end_at": b}
        if any(slot["zone"] == other["zone"] and intersects(slot, other) for other in checked):
            raise ValueError("One coverage request per zone at any given time")
        checked.append(slot)
    checked.sort(key=lambda item: (item["start_at"], item["zone"], item["end_at"]))
    return {"posts": checked, "heat": heat * 60, "rest": rests * 60, "limit": fields.number(data.get("limit", 4), "limit", 1, 6)}


def examine(schedule, latest, available, own_rows, request, shade):
    timeline = sorted([*own_rows, *(slot for slot in schedule if slot["volunteer"] == available["id"]), latest],
                      key=lambda item: (item["start_at"], item["end_at"]))
    warm, end, peak = 0, None, 0
    for row in timeline:
        if end is not None and row["start_at"] < end:
            return None
        if row["kind"] == "rest" and shade.get(row["zone"], False) and row["end_at"] - row["start_at"] >= request["rest"]:
            warm = 0
        elif row["kind"] == "duty" and not shade.get(row["zone"], False):
            warm += row["end_at"] - row["start_at"]
            peak = max(peak, warm)
        end = row["end_at"]
    return peak if peak <= min(request["heat"], available["max_heat_seconds"]) else None


def rank(catalog, rows, request, at):
    shade = {name: asset["shade"] for name, asset in catalog.items() if asset["kind"] == "zone"}
    roster = [asset for asset in catalog.values() if asset["kind"] == "volunteer"]
    slots, assigned = [], defaultdict(list)
    for row in rows:
        if row["kind"] != "required":
            assigned[row["volunteer"]].append(row)
    for requested in request["posts"]:
        if requested["zone"] not in shade or requested["start_at"] < at:
            return []
        slots.extend([requested | {"kind": "duty"}] * catalog[requested["zone"]]["demand"])
    frontier = [(0, [], [])]
    for slot in slots:
        next_best = []
        for score, names, schedule in frontier:
            for person in roster:
                name = person["id"]
                if slot["zone"].lower() not in person["zones"] or not person["from_at"] <= slot["start_at"] < slot["end_at"] <= person["until_at"]:
                    continue
                if schedule and schedule[-1]["zone"] == slot["zone"] and schedule[-1]["start_at"] == slot["start_at"] and name <= names[-1]:
                    continue
                latest = slot | {"volunteer": name}
                peak = examine(schedule, latest, person, assigned[name], request, shade)
                if peak is not None:
                    added = 18 * (name not in names) + person["experience"] - peak // 60
                    next_best.append((score + added, [*names, name], [*schedule, latest]))
        frontier = sorted(next_best, key=lambda item: (-item[0], item[1]))[:64]
    return [{"id": identity(names), "score": score, "rotation": schedule, "volunteers_used": len(set(names)),
             "release_until": schedule[0]["start_at"]}
            for score, names, schedule in frontier[:request["limit"]]]


def identity(names):
    joined = "+".join(names)
    return payload_hash(names) if len(joined) > 260 else joined
