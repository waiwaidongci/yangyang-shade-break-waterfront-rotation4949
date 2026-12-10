"""Test measured person-second coverage, heat breaks and roster rotation constraints."""
from service.domain import shade_rotation
from tests.test_domain_workflow import Workbench


class ShadeTests(Workbench):
    def setUp(self):
        super().setUp()
        self.roster = {item["id"]: shade_rotation.asset(item) for item in self.inventory["rows"][:-1]}
        self.rows = [shade_rotation.measurement(row) for row in self.initial["measurements"]]
        data = self.steps[3]["data"]
        self.query = shade_rotation.query({key: data[key] for key in shade_rotation.REQUIRED})

    def test_coverage_gaps_integrate_missing_people_across_segments(self):
        required = {"start_at": 0, "end_at": 20}
        short = {"start_at": 4, "end_at": 12, "volunteer": "lin"}
        group = [short, short | {"start_at": 8, "end_at": 16}, short | {"volunteer": "mara"}]
        self.assertEqual(shade_rotation.window_support(required, group, 2), 20)

    def test_double_booking_counts_measured_overlap_even_between_zones(self):
        same, demand, rest = self.rows
        extra = same | {"event": "second-post", "zone": "arcade"}
        fault = next(item for item in shade_rotation.analyze(self.roster, [*self.rows, extra]) if item["rule"] == "volunteer_exclusive")
        self.assertEqual(fault["residual"], same["end_at"] - same["start_at"])

    def test_short_rest_depletes_person_specific_heat_allowance(self):
        duty, required, rest = self.rows
        chilled = rest | {"end_at": rest["end_at"] - 1}
        extra = duty | {"event": "later-hot", "start_at": self.at, "end_at": self.at + 901}
        faults = shade_rotation.analyze(self.roster, [duty, required, chilled, extra])
        self.assertIn(("heat_rest_window", 1), {(item["rule"], item["residual"]) for item in faults})
        self.assertEqual(shade_rotation.analyze(self.roster, [duty, required, rest, extra]), [])

    def test_draft_pair_reserves_distinct_people_for_concurrent_posts(self):
        pairings = shade_rotation.rank(self.roster, self.rows, self.query, self.at)
        self.assertTrue(pairings)
        self.assertTrue(all(item["volunteers_used"] == 2 for item in pairings))

    def test_overlapping_demands_same_post_rejected(self):
        demand = self.steps[3]["data"]["posts"][0]
        with self.assertRaisesRegex(ValueError, "One coverage request"):
            shade_rotation.query({"posts": [demand, demand], "heat_minutes": 30, "rest_minutes": 15})

    def test_unavailable_roster_cannot_satisfy_two_posts(self):
        self.roster["lin"]["until_at"] = self.at + 1100
        self.assertFalse(shade_rotation.rank(self.roster, self.rows, self.query, self.at))
