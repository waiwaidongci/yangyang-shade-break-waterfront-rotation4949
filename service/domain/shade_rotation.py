"""Rotate waterfront volunteers across shaded and exposed guide posts with rest coverage."""
from collections import defaultdict
import random

from ..codec import payload_hash
from . import diagnostics as diag, inventory as fields


REQUIRED = ("posts", "heat_minutes", "rest_minutes")
OPTIONAL = ("limit", "sale")
SALE = ("kind", "stop_at", "paid")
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
    sale = data.get("sale")
    if sale is not None:
        fields.fields(sale, SALE)
        kind = fields.token(sale["kind"], "sale.kind")
        if kind not in ("group", "individual"):
            raise ValueError("sale.kind must be group or individual")
        sale = {"kind": kind, "stop_at": fields.timestamp(sale["stop_at"], "sale.stop_at"),
                "paid": fields.boolean(sale["paid"], "sale.paid")}
    return {"posts": checked, "heat": heat * 60, "rest": rests * 60,
            "limit": fields.number(data.get("limit", 4), "limit", 1, 6), "sale": sale}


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


NEG = -10 ** 7
# Depth-first node budget: the search is exact below this many nodes, and otherwise
# returns the strongest rotations found so far (greedy seeds included), never fewer
# than the beam search it replaces. Keeps a 20-volunteer request well under 150 ms.
SEARCH_BUDGET = 12000


def max_assignment(matrix):
    """Rectangular Hungarian assignment (rows <= columns), maximum weight.

    Returns None when no complete matching exists. Cells may be NEG (ineligible).
    """
    n, m = len(matrix), len(matrix[0])
    if n > m:
        return None
    u, v, p, way = [0] * (n + 1), [0] * (m + 1), [0] * (m + 1), [0] * (m + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [float("inf")] * (m + 1)
        seen = [False] * (m + 1)
        while True:
            seen[j0] = True
            i0, delta, j1 = p[j0], float("inf"), 0
            row = matrix[i0 - 1]
            for j in range(1, m + 1):
                if not seen[j]:
                    cur = -(row[j - 1]) - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j], way[j] = cur, j0
                    if minv[j] < delta:
                        delta, j1 = minv[j], j
            for j in range(m + 1):
                if seen[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while j0:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
    total = sum(matrix[p[j] - 1][j - 1] for j in range(1, m + 1) if p[j])
    return None if total <= NEG // 2 else total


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
    total = len(slots)
    if not total:
        return []
    limit, rest_need, heat_cap = request["limit"], request["rest"], request["heat"]

    # Measured history gives every volunteer an initial heat state. Volunteers whose
    # own measured timeline overlaps itself, or is already over the heat cap, can
    # never be scheduled again.
    warm0, peak0, heat_cap_of, banned = {}, {}, {}, set()
    for person in roster:
        name = person["id"]
        heat_cap_of[name] = min(heat_cap, person["max_heat_seconds"])
        warm = peak = 0
        end = None
        consistent = True
        for row in sorted(assigned.get(name, ()), key=lambda item: (item["start_at"], item["end_at"])):
            if end is not None and row["start_at"] < end:
                consistent = False
                break
            duration = row["end_at"] - row["start_at"]
            if row["kind"] == "rest" and shade.get(row["zone"], False) and duration >= rest_need:
                warm = 0
            elif row["kind"] == "duty" and not shade.get(row["zone"], False):
                warm += duration
                peak = max(peak, warm)
            end = row["end_at"]
        if not consistent or peak > heat_cap_of[name]:
            banned.add(name)
        warm0[name], peak0[name] = warm, peak

    eligible = []
    for slot in slots:
        pool = [index for index, person in enumerate(roster)
                if person["id"] not in banned and slot["zone"].lower() in person["zones"]
                and person["from_at"] <= slot["start_at"] < slot["end_at"] <= person["until_at"]]
        if not pool:
            return []
        eligible.append(pool)

    # Identical (zone, window) copies must be staffed by distinct people in
    # increasing identifier order, which removes symmetric permutations.
    need = [1] * total
    for i in range(total - 2, -1, -1):
        if (slots[i]["zone"], slots[i]["start_at"], slots[i]["end_at"]) == \
                (slots[i + 1]["zone"], slots[i + 1]["start_at"], slots[i + 1]["end_at"]):
            need[i] = need[i + 1] + 1
    # Slots sharing the exact window form cliques: no person can hold two of them.
    groups = []
    for i, slot in enumerate(slots):
        for group in groups:
            first = slots[group[0]]
            if first["start_at"] == slot["start_at"] and first["end_at"] == slot["end_at"]:
                group.append(i)
                break
        else:
            groups.append([i])
    slot_heat_lb = [(slot["end_at"] - slot["start_at"]) if not shade[slot["zone"]] else 0
                    for slot in slots]
    eligible_set = [set(pool) for pool in eligible]
    # Volunteers whose measured rows all end at or before the frame time carry their
    # warmth into any future slot with no intervening rest; the others need full
    # timeline scans (and a looser bound) because a rest may still reset them.
    fast_path = {person["id"]: all(row["end_at"] <= at for row in assigned.get(person["id"], ()))
                 for person in roster}

    def static_penalty(name, slot_index):
        # Lower bound on the heat penalty a volunteer pays for this slot. When the
        # measured warmth is guaranteed to carry into the slot, it accumulates;
        # otherwise only the slot itself (and the historical peak) is guaranteed.
        duration = slot_heat_lb[slot_index]
        if duration == 0:
            return peak0[name] // 60
        if fast_path[name]:
            return (warm0[name] + duration) // 60
        return max(peak0[name], duration) // 60

    group_people, group_matrix = [], []
    for group in groups:
        people = sorted({index for i in group for index in eligible[i]})
        group_people.append(people)
        group_matrix.append([[roster[index]["experience"] - static_penalty(roster[index]["id"], i)
                              if index in eligible_set[i] else NEG for index in people] for i in group])
    suffix_cache = defaultdict(dict)

    def suffix_bound(group_index, start, exclude=frozenset()):
        """Exact static (experience minus measured-heat penalty) bound for a clique
        suffix, optionally excluding people already committed inside this clique."""
        cached = suffix_cache[group_index].get((start, exclude), "missing")
        if cached == "missing":
            people = group_people[group_index]
            if exclude:
                keep = [j for j, index in enumerate(people) if roster[index]["id"] not in exclude]
            else:
                keep = list(range(len(people)))
            matrix = [[group_matrix[group_index][i][j] for j in keep]
                      for i in range(start, len(group_matrix[group_index]))]
            cached = max_assignment(matrix) if matrix else 0
            suffix_cache[group_index][(start, exclude)] = cached
        return cached

    names = [None] * total
    schedule = [None] * total
    chosen = defaultdict(list)   # volunteer -> chronological stack of assigned slot dicts
    states = defaultdict(list)   # volunteer -> stack of (warm, peak, end) after each slot
    used = defaultdict(int)
    best = []
    nodes = [0]
    exhausted = [False]

    def free_count(ahead):
        slot = slots[ahead]
        count = 0
        for index in eligible[ahead]:
            taken = chosen[roster[index]["id"]]
            if not taken or taken[-1]["end_at"] <= slot["start_at"]:
                count += 1
        return count

    for i in range(total):
        if free_count(i) < need[i]:
            return []

    def remaining_ok(depth):
        # Every remaining clique suffix must stay statically feasible, and keep
        # enough overlap-free people to fill its remaining slots.
        for group_index, group in enumerate(groups):
            start = 0
            while start < len(group) and group[start] < depth:
                start += 1
            remaining = len(group) - start
            if not remaining:
                continue
            if suffix_bound(group_index, start, frozenset(names[group[0]:depth])) is None:
                return False
            first = slots[group[start]]
            free = 0
            for index in group_people[group_index]:
                taken = chosen[roster[index]["id"]]
                if all(slot["end_at"] <= first["start_at"] or slot["start_at"] >= first["end_at"] for slot in taken):
                    free += 1
                    if free >= remaining:
                        break
            if free < remaining:
                return False
        return True

    def ceiling(depth, score):
        # Upper bound: exact static suffix bounds (people already committed inside a
        # clique are excluded from its remaining suffix) plus one new-person bonus
        # per remaining slot, capped by the volunteers still unused.
        bound = score
        for group_index, group in enumerate(groups):
            start = 0
            while start < len(group) and group[start] < depth:
                start += 1
            if start == len(group):
                continue
            value = suffix_bound(group_index, start, frozenset(names[group[0]:depth]))
            if value is None:
                return None
            bound += value
        fresh = len(roster) - len(banned) - len(used)
        return bound + 18 * min(total - depth, max(fresh, 0))

    def record(score, picked, rotation):
        key = tuple(picked)
        if any(existing[1] == key for existing in best):
            return
        best.append((score, key, list(rotation)))
        best.sort(key=lambda item: (-item[0], item[1]))
        del best[limit:]

    def greedy_seed(jitter=None):
        # Most-constrained slot first, best-scoring feasible volunteer. Deterministic.
        # jitter (a seeded Random) only breaks score ties, so repeated runs fill
        # `best` with distinct strong rotations as a safety net for loose-bound cases.
        local_state = {person["id"]: [warm0[person["id"]], peak0[person["id"]]] for person in roster}
        local_chosen = defaultdict(list)
        local_used = set()
        picked = [None] * total
        remaining = list(range(total))
        score = 0
        while remaining:
            best_slot, best_cands = None, None
            for i in remaining:
                slot = slots[i]
                cands = []
                for index in eligible[i]:
                    person = roster[index]
                    name = person["id"]
                    if any(c["end_at"] > slot["start_at"] and c["start_at"] < slot["end_at"] for c in local_chosen[name]):
                        continue
                    if any(row["end_at"] > slot["start_at"] and row["start_at"] < slot["end_at"] for row in assigned[name]):
                        continue
                    warm, peak = local_state[name]
                    if not shade[slot["zone"]]:
                        warm += slot["end_at"] - slot["start_at"]
                        peak = max(peak, warm)
                    if peak > heat_cap_of[name]:
                        continue
                    cands.append((18 * (name not in local_used) + person["experience"] - peak // 60, index, warm, peak))
                if best_cands is None or len(cands) < len(best_cands):
                    best_slot, best_cands = i, cands
                    if len(cands) <= 1:
                        break
            if not best_cands:
                return False
            best_cands.sort(key=lambda item: (-item[0], roster[item[1]]["id"]))
            if jitter is not None and len(best_cands) > 1:
                pool = [cand for cand in best_cands if cand[0] == best_cands[0][0]]
                added, index, warm, peak = jitter.choice(pool)
            else:
                added, index, warm, peak = best_cands[0]
            person = roster[index]
            name = person["id"]
            slot = slots[best_slot]
            picked[best_slot] = name
            local_chosen[name].append(slot)
            local_state[name] = [warm, peak]
            local_used.add(name)
            score += added
            remaining.remove(best_slot)
        record(score, picked, [slots[i] | {"volunteer": picked[i]} for i in range(total)])
        return True

    def dfs(depth, score):
        nodes[0] += 1
        if nodes[0] > SEARCH_BUDGET:
            exhausted[0] = True
            return
        if not remaining_ok(depth):
            return
        if depth == total:
            record(score, names, schedule)
            return
        threshold = floor[0]
        if len(best) == limit:
            threshold = best[-1][0] if threshold is None else max(threshold, best[-1][0])
        if threshold is not None:
            cap = ceiling(depth, score)
            if cap is None or cap < threshold:
                return
            if len(best) == limit and cap == best[-1][0] and tuple(names[:depth]) > best[-1][1][:depth]:
                return
        slot = slots[depth]
        twin = depth > 0 and need[depth - 1] > need[depth]
        for index in eligible[depth]:
            person = roster[index]
            name = person["id"]
            if twin and name <= names[depth - 1]:
                continue
            taken = chosen[name]
            if taken and taken[-1]["end_at"] > slot["start_at"]:
                continue
            if fast_path[name]:
                warm, peak = states[name][-1][:2] if states[name] else (warm0[name], peak0[name])
                if not shade[slot["zone"]]:
                    warm += slot["end_at"] - slot["start_at"]
                    peak = max(peak, warm)
                if peak > heat_cap_of[name]:
                    continue
            else:
                peak = examine(taken, slot | {"volunteer": name}, person, assigned[name], request, shade)
                if peak is None:
                    continue
                warm = peak  # slow path: heat state is recomputed by examine each time
            latest = slot | {"volunteer": name}
            names[depth] = name
            schedule[depth] = latest
            taken.append(latest)
            states[name].append((warm, peak, slot["end_at"]))
            used[name] += 1
            feasible = True
            for ahead in range(depth + 1, total):
                if intersects(slots[ahead], slot) and free_count(ahead) < need[ahead]:
                    feasible = False
                    break
            if feasible:
                dfs(depth + 1, score + 18 * (used[name] == 1) + person["experience"] - peak // 60)
            used[name] -= 1
            if not used[name]:
                del used[name]
            states[name].pop()
            taken.pop()
            if exhausted[0]:
                names[depth] = None
                schedule[depth] = None
                return
        names[depth] = None
        schedule[depth] = None

    if not remaining_ok(0):
        return []
    # Greedy passes seed `best` with strong rotations; the best-seeded score becomes
    # the lower bound that confines the systematic search from the first node.
    if greedy_seed():
        for attempt in range(1, limit * 3):
            if len(best) >= limit or not greedy_seed(random.Random(1000003 + attempt)):
                break
    floor = [best[-1][0] if len(best) == limit else best[0][0]] if best else [None]
    dfs(0, 0)
    if not exhausted[0] and len(best) < limit:
        # Fewer than `limit` rotations reach the seeded scores: complete the
        # top-`limit` set with an unconfined pass.
        floor[0] = None
        dfs(0, 0)
    return [{"id": identity(list(option_names)), "score": option_score, "rotation": rotation,
             "volunteers_used": len(set(option_names)), "release_until": rotation[0]["start_at"]}
            for option_score, option_names, rotation in best]


def identity(names):
    joined = "+".join(names)
    return payload_hash(names) if len(joined) > 260 else joined
