"""Test simulator against the real routes and decoder; no socket listeners."""
import json
from pathlib import Path
import socket
import unittest
from unittest.mock import patch

from hkjc_simulator import Simulation, MEETING_DATE


class SimulatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sim = Simulation()
        cls.client = cls.sim.server.app.test_client()

    @classmethod
    def tearDownClass(cls):
        cls.sim.close()

    def setUp(self):
        self.sim.reset()

    def info(self):
        return self.client.get("/api/hkjc").get_json()

    def pool(self, name="local"):
        return self.client.get("/api/display/hkjc/" + name).get_json()

    def action(self, action, pool="local", **fields):
        response = self.client.post("/api/simulator/action", json={"action": action, "pool": pool, **fields},
                                    headers={"X-Simulator-Token": self.sim.token})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()

    def test_future_day_actual_card_and_synthetic_card_distinction(self):
        data = self.info()
        self.assertEqual(data["context"]["meeting_date"], MEETING_DATE)
        self.assertEqual(data["context"]["venue_code"], "ST")
        self.assertEqual(data["racing"]["race"]["runners"][0]["name"], "FLYING SNIPER")
        self.assertEqual(len(self.sim.cards), 11)
        self.assertTrue(self.sim.cards[6]["synthetic"])
        for number, card in self.sim.cards.items():
            self.assertEqual([r["number"] for r in card["runners"]], list(range(1, len(card["runners"]) + 1)))
            if number != 6:
                self.assertTrue(all(r["draw"] and r["weight"] and r["trainer"] and r["jockey"] for r in card["runners"]))

    def test_dashboard_and_controls_accessible_and_production_actions_blocked(self):
        for url in ("/", "/display/hkjc", "/display/hkjc/local", "/display/hkjc/esi"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, url)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertIn(b"SIMULATION", response.data, url)
        for url in ("/panel", "/api/replay", "/api/display/tv1", "/api/channels"):
            self.assertEqual(self.client.get(url).status_code, 404, url)

    def test_esi_never_triggers_racing_panel(self):
        self.action("next", "esi")
        self.assertEqual(self.pool("esi")["current_race"], 2)
        self.assertEqual(self.info()["context"]["race_number"], 1)
        self.action("next", "local")
        self.assertEqual(self.info()["context"]["race_number"], 2)
        self.assertEqual(self.info()["racing"]["race"]["runners"][0]["name"], "SUNNY Q")

    def test_refresh_updates_revision_but_not_rotation_key(self):
        before = self.pool()
        self.action("bet")
        after = self.pool()
        self.assertEqual(before["rotation_key"], after["rotation_key"])
        self.assertGreater(after["data_revision"], before["data_revision"])
        self.assertEqual(after["page_duration_ms"], 10000)
        self.assertEqual([p["type"] for p in after["pages"]][:2], ["win", "place"])
        self.assertEqual(after["pages"][-1]["type"], "pools")

    def test_pool_boundaries_and_carry_in(self):
        local, esi = self.pool(), self.pool("esi")
        self.assertEqual(local["pages"][0]["pool_total"], self.sim.meetings["local"].pool_totals["WIN"])
        self.assertEqual(esi["pages"][0]["pool_total"], self.sim.meetings["esi"].pool_totals["WIN"])
        self.assertNotEqual(local["pages"][0]["pool_total"], esi["pages"][0]["pool_total"])
        qat = next(p for p in local["pages"] if p.get("pool_code") == "SPR")
        self.assertEqual(qat["carry_in"], 3034)
        self.assertFalse(any(p.get("carry_in") for p in esi["pages"]))

    def test_betting_close_is_visible_per_pool_and_clears_at_next_race(self):
        self.assertFalse(any(p["betting_closed"] for p in self.pool()["pages"]))
        key = self.pool()["rotation_key"]
        self.action("close", pool="local")
        self.assertTrue(all(p["betting_closed"] for p in self.pool()["pages"]))
        self.assertEqual(self.pool()["rotation_key"], key)
        self.assertFalse(any(p["betting_closed"] for p in self.pool("esi")["pages"]))
        self.action("next", pool="local")
        self.assertEqual(self.pool()["current_race"], 2)
        self.assertFalse(any(p["betting_closed"] for p in self.pool()["pages"]))

    def test_guarantee_brackets_below_and_removed_above(self):
        self.action("guarantee-small")
        trf = next(p for p in self.pool()["pages"] if p.get("pool_code") == "TRI")
        self.assertEqual(trf["pool_total"], 50000)
        self.assertEqual(trf["actual_pool_total"], 1200)
        self.action("guarantee-large")
        trf = next(p for p in self.pool()["pages"] if p.get("pool_code") == "TRI")
        self.assertEqual(trf["pool_total"], 60000)
        self.assertNotIn("actual_pool_total", trf)

    def test_scratches_zeroes_and_favourites_do_not_drop_runners(self):
        win = self.pool()["pages"][0]
        self.assertEqual(len(win["entries"]), 12)
        self.assertTrue(any(e["probable"] == 0 for e in win["entries"]))
        self.assertTrue(any(e["is_favourite"] for e in win["entries"]))
        self.action("scratch", runner=12)
        entry = next(e for e in self.pool()["pages"][0]["entries"] if e["runner"] == "12")
        # A REcom dash is not guessed to be a scratch flag. Metadata carries
        # the explicit simulated status; the tote must preserve the dash.
        self.assertIsNone(entry["probable"])
        self.assertEqual(self.info()["racing"]["race"]["runners"][-1]["status"], "SCRATCHED")

    def test_results_refunds_takeover_and_next_race_recovers(self):
        self.action("scratch", runner=12)
        self.action("results")
        pages = self.pool()["pages"]
        self.assertTrue(pages)
        self.assertTrue(all(p["type"] == "results" for p in pages))
        self.assertIn("12", json.dumps(pages))
        self.assertTrue(any("12" in p.get("refunded_runners", []) for p in pages))
        self.assertEqual(self.info()["context"]["race_number"], 1)
        self.action("next")
        self.assertEqual(self.info()["context"]["race_number"], 2)
        # Production intentionally holds fresh results briefly, even when
        # the next race has money. Exercise that hold without sleeping.
        self.assertEqual(self.pool()["pages"][0]["type"], "results")
        import time
        for page in self.sim.server.recom._display_cache.values():
            if page.get("type") == "results":
                page["first_received_at"] = time.time() - 3600
        self.sim.server._forget_shared_displays()
        self.assertEqual(self.pool()["pages"][0]["type"], "win")

    def test_abandoned_race_then_next(self):
        self.action("abandon", "both")
        for name in ("local", "esi"):
            self.assertIn("no_race", json.dumps(self.pool(name)["pages"]))
            self.assertTrue(all(p["type"] == "results" for p in self.pool(name)["pages"]))
            self.assertTrue(all(p["abandoned"] for p in self.pool(name)["pages"]))
        self.action("next", "both")
        self.assertEqual(self.info()["context"]["race_number"], 2)

    def test_stale_holds_cached_pages_and_resume(self):
        for name in ("local", "esi"):
            before = self.pool(name)
            self.action("pause", name)
            paused = self.pool(name)
            self.assertTrue(paused["stale"], name)
            self.assertEqual(len(paused["pages"]), len(before["pages"]))
            self.assertEqual(paused["pages"][0]["entries"], before["pages"][0]["entries"])
            self.action("pause", name)
            self.assertFalse(self.pool(name)["stale"])

    def test_metadata_outage_keeps_matching_current_card(self):
        self.action("metadata-outage")
        self.assertEqual(self.info()["racing"]["state"], "stale")
        self.action("next")
        self.assertEqual(self.info()["racing"]["race"]["number"], 2)
        self.action("metadata-outage")
        self.assertEqual(self.info()["racing"]["state"], "ready")

    def test_no_sockets_or_remote_requests_during_actions(self):
        with patch.object(socket, "socket", side_effect=AssertionError("Unexpected socket")):
            self.action("next", "both")
            self.action("bet", "both")
            self.action("results", "both")
            self.info()
        self.assertIsNone(self.sim.server.feed._thread if hasattr(self.sim.server.feed, "_thread") else None)
        self.assertIsNone(self.sim.server.recom._socket)
        self.assertIsNone(self.sim.server.upstream.socket)
        self.assertFalse(self.sim.server.hkjc_runners.enabled)
        self.assertFalse(list(Path(self.sim.runtime.name).rglob("*.jsonl")))

    def test_all_eleven_races_and_final_guard(self):
        for number in range(1, 12):
            self.assertEqual(self.info()["racing"]["race"]["number"], number)
            self.assertEqual(len(self.pool()["pages"][0]["entries"]), len(self.sim.cards[number]["runners"]))
            if number < 11:
                self.action("next", "both")
        response = self.client.post("/api/simulator/action", json={"action": "next", "pool": "both"},
                                    headers={"X-Simulator-Token": self.sim.token})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.sim.snapshot()["pools"]["local"]["race"], 11)
        self.action("reset")
        self.assertEqual(self.info()["context"]["race_number"], 1)

    def test_control_mutations_require_token_valid_action_and_loopback_host(self):
        self.assertEqual(self.client.post("/api/simulator/action", json={"action": "next"}).status_code, 403)
        self.assertEqual(self.client.get("/api/simulator", headers={"Host": "evil.invalid"}).status_code, 403)
        response = self.client.post("/api/simulator/action", json={"action": "bad"},
                                    headers={"X-Simulator-Token": self.sim.token})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.info()["context"]["race_number"], 1)

    def test_malformed_refresh_cannot_replace_cached_values(self):
        before = self.pool()["pages"]
        self.sim.server.recom.process_datagram(b"malformed", record_capture=False, invoke_callback=False)
        self.sim.server._forget_shared_displays()
        self.assertEqual(self.pool()["pages"], before)

    def test_invalid_both_pool_bet_does_not_partially_mutate(self):
        self.action("close", "esi")
        before = dict(self.sim.meetings["local"].pool_totals)
        response = self.client.post("/api/simulator/action", json={"action": "bet", "pool": "both"},
                                    headers={"X-Simulator-Token": self.sim.token})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(before, self.sim.meetings["local"].pool_totals)


if __name__ == "__main__":
    unittest.main(verbosity=2)
