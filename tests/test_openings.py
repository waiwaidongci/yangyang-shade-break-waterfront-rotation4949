"""Two concurrent openings share one volunteer pool: scheduling, arbitration,
release exclusivity, retries and latency."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from service.application import Application
from service.domain import shade_rotation
from service.domain.workflow import ACTIONS, DEFERRED_ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError

AT = 1796760000
WINDOW = (AT + 3600, AT + 7200)


class OpeningWorkbench(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "openings.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS, DEFERRED_ACTIONS)
        rows = [
            {"id": "pier", "kind": "zone", "shade": False, "demand": 1},
            {"id": "arcade", "kind": "zone", "shade": True, "demand": 3},
            {"id": "gallery", "kind": "zone", "shade": True, "demand": 3},
            {"id": "deck", "kind": "zone", "shade": True, "demand": 3},
            {"id": "lawn", "kind": "zone", "shade": True, "demand": 3},
        ]
        for i in range(4):
            rows.append({"id": f"pro{i:02d}", "kind": "volunteer",
                         "zones": ["pier", "arcade", "gallery", "deck", "lawn"],
                         "experience": 5, "from_at": AT - 86400, "until_at": AT + 86400,
                         "max_heat_seconds": 10800})
        for i in range(16):
            rows.append({"id": f"new{i:02d}", "kind": "volunteer",
                         "zones": ["arcade", "gallery", "deck", "lawn"],
                         "experience": 1, "from_at": AT - 86400, "until_at": AT + 86400,
                         "max_heat_seconds": 10800})
        self.call("stage-waterfront-guide-roster", {"feed": "shared-pool", "rows": rows})
        self.call("publish-shade-rotation-supply",
                  {"feed": "shared-pool", "expected_version": 0, "reason": "核定交班清单"})
        for stream in ("walk-in", "group-tour"):
            self.call("measure-waterfront-coverage", {
                "stream": stream, "inventory_version": 1, "revision": 1, "observed_at": AT,
                "measurements": [{"event": "early-duty", "kind": "duty", "volunteer": "pro00",
                                  "zone": "pier", "start_at": AT - 3600, "end_at": AT - 3500}]})

    def call(self, action, data, request_id=None):
        return self.app.dispatch(action, data, request_id)[0]

    def posts(self, *zones, window=WINDOW):
        return [{"zone": zone, "start_at": window[0], "end_at": window[1]} for zone in zones]

    def rank(self, stream, request_id, *zones, sale=None, limit=None):
        data = {"request_id": request_id, "stream": stream, "posts": self.posts(*zones),
                "heat_minutes": 180, "rest_minutes": 15}
        if sale is not None:
            data["sale"] = sale
        if limit is not None:
            data["limit"] = limit
        return self.call("rank-waterfront-shade-rotation", data)

    def release(self, request_id, receipt, option_id, operator="gate-1", at=AT + 60):
        return self.call("release-guide-rotation", {
            "request_id": request_id, "receipt": receipt, "operator": operator,
            "option_id": option_id, "released_at": at})

    def inspect(self, request_id):
        return self.call("inspect-recommendation", {"request_id": request_id})

    def people_on(self, selection, window=WINDOW):
        return {slot["volunteer"] for slot in selection["rotation"]
                if slot["start_at"] < window[1] and window[0] < slot["end_at"]}


class RankCompletenessTests(OpeningWorkbench):
    def test_corridor_skilled_hands_no_longer_block_combined_request(self):
        # 连廊多报了熟手：栈台加两段连廊一起申请也必须排得出班。
        report = self.rank("walk-in", "combined-1", "pier", "arcade", "gallery")
        self.assertEqual(report["status"], "ready")
        self.assertTrue(report["options"])
        rotation = report["options"][0]["rotation"]
        self.assertEqual(len({slot["volunteer"] for slot in rotation}), 7)

    def test_rank_result_is_deterministic_across_retries(self):
        first = self.rank("walk-in", "combined-2", "pier", "arcade", "gallery")
        again = self.rank("walk-in", "combined-2", "pier", "arcade", "gallery")
        self.assertEqual(first, again)


class SimultaneousOpeningTests(OpeningWorkbench):
    def test_both_openings_sign_and_sell_when_staff_covers_them(self):
        walk = self.rank("walk-in", "walk-small", "pier")
        first = self.release("walk-small", "receipt-walk", walk["options"][0]["id"])
        group = self.rank("group-tour", "group-small", "gallery", "deck")
        self.assertEqual(group["status"], "ready")
        second = self.release("group-small", "receipt-group", group["options"][0]["id"])
        self.assertEqual((first["status"], second["status"]), ("released", "released"))
        shared = self.people_on(first["selection"]) & self.people_on(second["selection"])
        self.assertFalse(shared)

    def test_second_ranking_after_release_avoids_committed_people(self):
        walk = self.rank("walk-in", "walk-first", "pier", "arcade")
        signed = self.release("walk-first", "receipt-walk", walk["options"][0]["id"])
        committed = self.people_on(signed["selection"])
        self.assertTrue(committed)
        later = self.rank("group-tour", "group-second", "gallery", "deck")
        self.assertEqual(later["status"], "ready")
        for option in later["options"]:
            self.assertFalse(self.people_on(option) & committed)

    def test_options_committed_when_receipts_cover_all_candidates(self):
        zones = ("pier", "arcade", "gallery", "deck", "lawn")
        group = self.rank("group-tour", "group-pier", "pier")
        self.assertEqual(group["status"], "ready")
        walk = self.rank("walk-in", "walk-big", *zones)
        self.release("walk-big", "receipt-walk", walk["options"][0]["id"])
        # walk 的签发单占用了全部熟手，group-pier 的候选全部撞期
        checked = self.inspect("group-pier")
        self.assertEqual(checked["validity"], "options_committed")
        self.assertIn("detail", checked)
        rerank = self.rank("group-tour", "group-pier-2", "pier")
        self.assertEqual(rerank["status"], "no_match")


class ArbitrationTests(OpeningWorkbench):
    def big_sale(self, kind, paid, stop_offset):
        return {"kind": kind, "stop_at": WINDOW[0] + stop_offset, "paid": paid}

    def test_paid_group_event_opens_and_individual_sees_reason(self):
        zones = ("pier", "arcade", "gallery", "deck", "lawn")
        walk = self.rank("walk-in", "walk-big", *zones, sale=self.big_sale("individual", False, 600))
        group = self.rank("group-tour", "group-big", *zones, sale=self.big_sale("group", True, 3600))
        self.assertEqual((walk["status"], group["status"]), ("ready", "ready"))

        walk_view = self.inspect("walk-big")
        self.assertEqual(walk_view["validity"], "staff_reserved")
        self.assertEqual(walk_view["detail"]["code"], "staff_reserved")
        self.assertEqual(walk_view["detail"]["reserved_by"][0]["request_id"], "group-big")
        self.assertIn("已收款", walk_view["detail"]["message"])
        group_view = self.inspect("group-big")
        self.assertEqual(group_view["validity"], "ready")

        with self.assertRaises(ServiceError) as blocked:
            self.release("walk-big", "receipt-walk", walk["options"][0]["id"])
        self.assertEqual(blocked.exception.code, "staff_reserved")
        self.assertIn("团客场", str(blocked.exception))

        signed = self.release("group-big", "receipt-group", group["options"][0]["id"])
        self.assertEqual(signed["status"], "released")

        after = self.inspect("walk-big")
        self.assertIn(after["validity"], ("options_committed", "staff_reserved"))
        self.assertIn("detail", after)
        # 重新申请也只能看到人手不足
        retry = self.rank("walk-in", "walk-big-2", *zones, sale=self.big_sale("individual", False, 600))
        self.assertEqual(retry["status"], "no_match")

    def test_individual_opens_when_it_is_the_only_pending_one(self):
        zones = ("pier", "arcade", "gallery", "deck", "lawn")
        walk = self.rank("walk-in", "walk-solo", *zones, sale=self.big_sale("individual", False, 600))
        self.assertEqual(self.inspect("walk-solo")["validity"], "ready")
        signed = self.release("walk-solo", "receipt-walk", walk["options"][0]["id"])
        self.assertEqual(signed["status"], "released")


class ReleaseExclusivityTests(OpeningWorkbench):
    def test_same_person_cannot_overlap_on_two_valid_receipts(self):
        walk = self.rank("walk-in", "walk-x", "pier")
        group = self.rank("group-tour", "group-x", "pier")
        signed = self.release("walk-x", "receipt-walk", walk["options"][0]["id"])
        committed = self.people_on(signed["selection"])
        self.assertEqual(len(committed), 1)

        def pier_person(option):
            return next(slot["volunteer"] for slot in option["rotation"] if slot["zone"] == "pier")

        conflicting = next(option for option in group["options"] if pier_person(option) in committed)
        with self.assertRaises(ServiceError) as conflict:
            self.release("group-x", "receipt-group", conflicting["id"])
        self.assertEqual(conflict.exception.code, "rotation_conflict")

        clean = next(option for option in group["options"] if pier_person(option) not in committed)
        signed2 = self.release("group-x", "receipt-group", clean["id"])
        self.assertEqual(signed2["status"], "released")

    def test_retry_returns_original_people_posts_and_window(self):
        walk = self.rank("walk-in", "walk-r", "pier", "arcade")
        option = walk["options"][0]
        first = self.release("walk-r", "receipt-walk", option["id"])
        # 另一场推进状态后，原单重试仍交付原样
        self.rank("group-tour", "group-r", "pier", "gallery")
        again = self.release("walk-r", "receipt-walk", option["id"])
        self.assertEqual(first, again)
        self.assertEqual(again["selection"]["rotation"], option["rotation"])
        with self.assertRaises(ServiceError) as changed:
            self.release("walk-r", "receipt-walk", walk["options"][1]["id"])
        self.assertEqual(changed.exception.code, "receipt_conflict")
        detail = self.call("inspect-release", {"receipt": "receipt-walk"})
        self.assertEqual(detail["selection"]["rotation"], option["rotation"])


class DeferredConcurrencyTests(OpeningWorkbench):
    def test_parallel_identical_rank_applies_once(self):
        data = {"request_id": "same-plan", "stream": "walk-in",
                "posts": self.posts("pier", "arcade", "gallery"),
                "heat_minutes": 180, "rest_minutes": 15}
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.app.dispatch(
                "rank-waterfront-shade-rotation", data), range(10)))
        self.assertEqual({result["status"] for result, _ in results}, {"ready"})
        with self.app.storage.connection() as db:
            count = db.execute("SELECT count(*) FROM dispatch_proposals").fetchone()[0]
        self.assertEqual(count, 1)

    def test_other_event_accepted_while_one_computes(self):
        entered = threading.Event()
        proceed = threading.Event()
        original = shade_rotation.rank

        def slow_rank(catalog, rows, request, at):
            if any(post["zone"] == "lawn" for post in request["posts"]):
                entered.set()
                proceed.wait(5)
            return original(catalog, rows, request, at)

        shade_rotation.rank = slow_rank
        self.addCleanup(setattr, shade_rotation, "rank", original)
        finished = {}

        def compute_group():
            self.rank("group-tour", "group-slow", "lawn", "deck")
            finished["group"] = time.perf_counter()

        worker = threading.Thread(target=compute_group)
        worker.start()
        self.assertTrue(entered.wait(5))
        self.rank("walk-in", "walk-fast", "pier", "arcade")
        finished["walk"] = time.perf_counter()
        proceed.set()
        worker.join(5)
        self.assertLess(finished["walk"], finished["group"])

    def test_concurrent_conflicting_releases_never_double_book(self):
        walk = self.rank("walk-in", "walk-cc", "pier")
        group = self.rank("group-tour", "group-cc", "pier")
        # 两场都挑中同一个人同一时段：并发签发只能成交一张
        target = walk["options"][0]["id"]
        self.assertEqual(target, group["options"][0]["id"])
        barrier = threading.Barrier(2)
        outcomes = {}

        def release(tag, request_id, receipt):
            barrier.wait()
            try:
                outcomes[tag] = self.release(request_id, receipt, target)
            except ServiceError as exc:
                outcomes[tag] = exc

        threads = [threading.Thread(target=release, args=("walk", "walk-cc", "receipt-walk")),
                   threading.Thread(target=release, args=("group", "group-cc", "receipt-group"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        errors = [outcome for outcome in outcomes.values() if isinstance(outcome, ServiceError)]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].code, "rotation_conflict")
        receipts = self.call("list-releases", {"stream": "walk-in"})["receipts"] + \
            self.call("list-releases", {"stream": "group-tour"})["receipts"]
        self.assertEqual(len(receipts), 1)

    def test_p95_latency_with_twenty_volunteers_and_two_paths(self):
        latencies = []
        lock = threading.Lock()

        def worker(stream, tag):
            for i in range(15):
                start = time.perf_counter()
                self.rank(stream, f"{tag}-{i}", "pier", "arcade", "gallery")
                with lock:
                    latencies.append(time.perf_counter() - start)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(worker, ("walk-in", "group-tour"), ("walk", "group")))
        latencies.sort()
        p95 = latencies[int(0.95 * (len(latencies) - 1))]
        self.assertLess(p95, 0.150, f"p95 {p95 * 1000:.0f}ms exceeded 150ms: {latencies}")


class SaleValidationTests(OpeningWorkbench):
    def test_sale_kind_must_be_group_or_individual(self):
        with self.assertRaises(ServiceError) as failed:
            self.rank("walk-in", "bad-sale", "pier",
                      sale={"kind": "vip", "stop_at": WINDOW[0], "paid": False})
        self.assertEqual(failed.exception.status, 422)

    def test_sale_fields_are_required_as_a_set(self):
        with self.assertRaises(ServiceError) as failed:
            self.rank("walk-in", "bad-sale-2", "pier", sale={"kind": "group"})
        self.assertEqual(failed.exception.status, 422)
