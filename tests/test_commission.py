"""核验现场调试与重新投用分析：归属、重号、意向分类、交付与接入服务。"""

import json
import threading
import unittest
from pathlib import Path
from urllib.request import urlopen

from bench import load_scene
from commission import World, load_json, report_data, render_report
from service import make_service

ROOT = Path(__file__).resolve().parent.parent


def make_world(rows=None):
    return World(rows if rows is not None else load_scene(),
                 load_json(ROOT / "devices.json"),
                 load_json(ROOT / "policy.json"))


class OwnershipTest(unittest.TestCase):
    def setUp(self):
        self.world = make_world()

    def test_intervals_follow_patch_not_arrival(self):
        world = self.world
        self.assertEqual(world.install_at("A0", 6), "A-0")
        self.assertEqual(world.install_at("A0", 13), "A-1")
        self.assertEqual(world.install_at("A0", world.now), "A-1")
        self.assertEqual(world.install_at("B1", world.now), "B-2")
        # 迟到补录（seq12，t=6 记录 t=24 抵达）不改变现役归属
        self.assertEqual(world.current["A0"], "A-1")

    def test_late_pulse_keeps_old_ownership(self):
        late = next(r for r in self.world.readings() if r["seq"] == 12)
        self.assertEqual(late["install"], "A-0")
        self.assertEqual(late["ownership"], "historical")
        self.assertEqual(late["value"], 8.0)
        self.assertEqual(late["scale_source"], "回读#5")
        self.assertTrue(late["point_open"])
        self.assertTrue(any("不恢复现役" in n for n in late["notes"]))
        self.assertTrue(any("离线补录" in n for n in late["notes"]))

    def test_new_board_pulse_before_handover(self):
        early = next(r for r in self.world.readings() if r["seq"] == 11)
        self.assertEqual(early["install"], "A-1")
        self.assertEqual(early["ownership"], "current")
        self.assertEqual(early["value"], 8.0)
        self.assertEqual(early["confirmation"], "retroactive")
        self.assertFalse(early["point_open"])


class TopologyTest(unittest.TestCase):
    def setUp(self):
        self.world = make_world()

    def test_same_address_on_separate_segments_is_fine(self):
        for t in (2, 5, 8):
            self.assertFalse(self.world._conflicts_involving("SN-11", t))
            self.assertFalse(self.world._conflicts_involving("SN-22", t))

    def test_bridge_opens_conflict_windows(self):
        windows = [(w["start"], w["end"], w["address"], tuple(w["units"]))
                   for w in self.world.conflicts]
        self.assertIn((9, 13, 12, ("SN-11", "SN-22")), windows)
        self.assertIn((13, 28, 12, ("SN-22", "SN-33")), windows)
        # 桥接关闭且新板改址后无重号
        self.assertFalse(self.world._conflicts_involving("SN-33", 33))

    def test_ack_during_bridge_is_ambiguous(self):
        ack = next(a for a in self.world.by_kind["ack"] if a["id"] == "tool-58")
        scope = self.world.ack_scope(ack)
        self.assertTrue(scope["ambiguous"])
        self.assertEqual({m["unit"] for m in scope["candidates"]},
                         {"SN-11", "SN-22"})
        self.assertEqual(scope["group"], ["segment-A", "segment-B"])

    def test_preflight_current_topology(self):
        pre = self.world.preflight("A0")
        self.assertEqual(pre["reachable_group"], ["segment-A"])
        self.assertEqual(pre["unit"], "SN-33")
        self.assertEqual(pre["address"], 13)
        self.assertEqual(pre["address_collisions"], [])
        self.assertTrue(pre["safe_to_write"])
        self.assertTrue(pre["channel_readback_ok"])
        west = self.world.preflight("B1")
        self.assertTrue(west["safe_to_write"])
        self.assertFalse(west["channel_readback_ok"])


class IntentTest(unittest.TestCase):
    def setUp(self):
        self.intents = {i["id"]: i for i in make_world().classify_intents()}

    def test_physical_swap_is_deliverable(self):
        tool57 = self.intents["tool-57"]
        self.assertEqual(tool57["category"], "physical-swap")
        self.assertEqual(tool57["install"], "A-1")
        self.assertTrue(tool57["deliverable"])
        self.assertEqual(tool57["deliverable_since"], 33)

    def test_unconfirmed_write_is_not_resent(self):
        tool58 = self.intents["tool-58"]
        self.assertEqual(tool58["category"], "unconfirmed-write")
        self.assertTrue(tool58["ambiguous"])
        self.assertFalse(tool58["write_confirmed"])
        self.assertFalse(tool58["target_present"])
        self.assertTrue(tool58["base_superseded"])
        self.assertTrue(tool58["channel_issues"])
        self.assertFalse(tool58["resend_safe"])
        self.assertEqual({m["unit"] for m in tool58["partial_scope"]},
                         {"SN-11", "SN-22"})
        self.assertTrue(any("SN-22" in m for m in tool58["confirmation_means"]))

    def test_unrelated_intent(self):
        rows = load_scene() + [{
            "seq": 17, "device": "pad-one", "kind": "intent", "at": 40,
            "base": "B-2", "port": "B1", "unit": "SN-99", "address": 7,
            "id": "tool-60"}]
        intents = {i["id"]: i for i in make_world(rows).classify_intents()}
        self.assertEqual(intents["tool-60"]["category"], "unrelated")


class PointTest(unittest.TestCase):
    def setUp(self):
        self.world = make_world()

    def test_points_now(self):
        points = {(p["line"], p["channel"]): p for p in self.world.points()}
        self.assertEqual(points[("east-feed", "current")]["state"], "open")
        self.assertEqual(points[("east-feed", "current")]["since"], 33)
        self.assertEqual(points[("east-feed", "pulse")]["state"], "open")
        self.assertEqual(points[("west-feed", "current")]["state"], "pending")
        self.assertIn("缺少该板的配置回读",
                      points[("west-feed", "current")]["reasons"])

    def test_points_during_bridge_conflict(self):
        points = {(p["line"], p["channel"]): p for p in self.world.points(11)}
        self.assertEqual(points[("east-feed", "current")]["state"], "pending")
        self.assertTrue(any("重号" in r
                            for r in points[("east-feed", "current")]["reasons"]))

    def test_history_marks_retrofit(self):
        history = {h["install"]: h for h in self.world.line_history("east-feed")}
        self.assertEqual(history["A-0"]["open"], [{"start": 4, "end": 9}])
        self.assertEqual(history["A-1"]["open"], [{"start": 33, "end": 33}])
        west = self.world.line_history("west-feed")
        self.assertEqual(west[0]["open"], [])


class ServiceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = make_service(make_world(), 0)
        cls.worker = threading.Thread(target=cls.server.serve_forever)
        cls.worker.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.worker.join()

    def get(self, path):
        with urlopen(self.url + path, timeout=4) as reply:
            self.assertEqual(reply.status, 200)
            return json.load(reply)

    def test_ownership(self):
        own = self.get("/ownership")
        a0 = own["ports"]["A0"]
        self.assertEqual(a0["unit"], "SN-33")
        self.assertEqual(a0["address"], 13)
        self.assertTrue(a0["verified"])
        self.assertEqual(a0["late_historical_readings"][0]["seq"], 12)
        self.assertFalse(own["ports"]["B1"]["verified"])

    def test_points_and_readings(self):
        points = self.get("/points")["points"]
        east = next(p for p in points if p["line"] == "east-feed"
                    and p["channel"] == "current")
        self.assertEqual(east["state"], "open")
        readings = self.get("/readings?line=east-feed")["readings"]
        self.assertEqual([r["seq"] for r in readings], [12, 11])
        self.assertEqual(readings[0]["ownership"], "historical")
        self.assertEqual(readings[0]["value"], 8.0)

    def test_intents_conflicts_swaps(self):
        intents = {i["id"]: i for i in self.get("/intents")["intents"]}
        self.assertEqual(intents["tool-57"]["category"], "physical-swap")
        self.assertEqual(intents["tool-58"]["category"], "unconfirmed-write")
        conflicts = self.get("/conflicts")
        self.assertEqual(len(conflicts["windows"]), 2)
        self.assertTrue(conflicts["acks"][0]["ambiguous"])
        swaps = self.get("/swaps")["swaps"]
        self.assertEqual(swaps[0]["intents"], ["tool-57"])
        self.assertTrue(swaps[0]["deliverable"])

    def test_topology_and_unknown_path(self):
        topo = self.get("/topology")
        self.assertEqual(len(topo["groups"]), 2)
        self.assertTrue(topo["preflight"]["A0"]["safe_to_write"])
        try:
            self.get("/nowhere")
        except Exception as exc:
            self.assertIn("404", str(exc))


class SyntheticTest(unittest.TestCase):
    def test_pulse_with_unknown_install_is_flagged(self):
        rows = [
            {"seq": 1, "device": "segment-A", "kind": "probe", "at": 0,
             "direction": "down", "port": "A0", "unit": "SN-1", "address": 5,
             "connection": "wired", "install": "A-0"},
            {"seq": 2, "device": "segment-A", "kind": "pulse", "at": 3,
             "unit": "SN-1", "port": "A0", "address": 5, "install": "A-9",
             "channel": "current", "raw": 10},
        ]
        world = make_world(rows)
        reading = world.readings()[0]
        self.assertTrue(any("归属不符" in n for n in reading["notes"]))
        self.assertEqual(reading["ownership"], "historical")
        self.assertTrue(any("A-9" in w for w in world.warnings))
        # 来历不明的脉冲不政变现役归属
        self.assertEqual(world.current["A0"], "A-0")

    def test_report_renders(self):
        text = render_report(report_data(make_world()))
        for needle in ("可交付", "tool-57", "tool-58", "尚未确认的写入",
                       "作用对象不明", "旧归属", "地址 12"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
