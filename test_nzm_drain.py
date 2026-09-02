#!/usr/bin/env python3
"""Tests for the NZM plugin fleet drain gate and Waiting handling."""

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent / "plugins" / "nzm.py"


def load_plugin():
    spec = importlib.util.spec_from_file_location(f"nzm_plugin_{id(object())}", PLUGIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def robot_doc(sessions):
    """sessions: list of (name, status, [(label, agent_status)])."""
    out = []
    for name, status, agents in sessions:
        agent_out = []
        for i, (label, agent_status) in enumerate(agents):
            agent_out.append(
                {
                    "id": f"{i:08x}-0000-0000-0000-000000000000",
                    "label": label,
                    "agent_type": "claude",
                    "status": agent_status,
                    "zellij_pane_id": 100 + i,
                    "session_name": name,
                    "created_at": "2026-09-01T10:00:00Z",
                }
            )
        out.append({"name": name, "status": status, "layout_path": None, "created_at": "2026-09-01T10:00:00Z", "agents": agent_out})
    return {"snapshot": {"generated_at": "2026-09-02T10:00:00Z", "sessions": out}}


def activity_doc(sessions):
    """Mirrors robot_doc sessions with frozen-V9-legal evidence combinations."""
    agents = []
    for name, status, session_agents in sessions:
        if status != "running":
            continue
        for label, agent_status in session_agents:
            if agent_status == "Stopped":
                probe, signal, lifecycle, screen_hash = "unknown", "lifecycle", "stopped", None
            elif agent_status == "Error":
                probe, signal, lifecycle, screen_hash = "unknown", "lifecycle", "error", None
            else:
                probe, signal, lifecycle, screen_hash = "observed", "screen_observed", "running", "0123456789abcdef"
            agents.append(
                {
                    "subject": f"{name}:{label}",
                    "session": name,
                    "agent_label": label,
                    "agent_type": "claude",
                    "probe": probe,
                    "signal": signal,
                    "observed_at": "2026-09-02T10:00:00Z",
                    "screen_hash": screen_hash,
                    "zellij_pane_id": 0,
                    "lifecycle": lifecycle,
                    "detail": None,
                }
            )
    return {"version": 1, "generated_at": "2026-09-02T10:00:00Z", "agents": agents}


class FleetTallyTests(unittest.TestCase):
    def setUp(self):
        self.p = load_plugin()

    def test_mixed_fleet_counts(self):
        sessions = [{"name": "s", "status": "running", "agents": [{"label": "a", "status": "Idle"}, {"label": "b", "status": "Busy"}, {"label": "c", "status": "Waiting"}, {"label": "d", "status": "Busy"}]}]
        tally = self.p.fleet_tally(sessions)
        self.assertEqual(tally["idle"], 2)
        self.assertEqual(tally["busy"], 2)
        self.assertEqual(tally["waiting"], 1)
        self.assertEqual(tally["total"], 4)
        self.assertAlmostEqual(tally["ratio"], 0.5)

    def test_waiting_counts_as_idle(self):
        sessions = [{"name": "s", "status": "running", "agents": [{"label": "a", "status": "Waiting"}, {"label": "b", "status": "Busy"}]}]
        tally = self.p.fleet_tally(sessions)
        self.assertEqual(tally["idle"], 1)
        self.assertEqual(tally["waiting"], 1)
        self.assertAlmostEqual(tally["ratio"], 0.5)

    def test_error_and_stopped_excluded(self):
        sessions = [{"name": "s", "status": "running", "agents": [{"label": "a", "status": "Idle"}, {"label": "b", "status": "Error"}, {"label": "c", "status": "Stopped"}]}]
        tally = self.p.fleet_tally(sessions)
        self.assertEqual(tally["total"], 1)
        self.assertEqual(tally["ratio"], 1.0)

    def test_stopped_session_excluded(self):
        sessions = [{"name": "s", "status": "stopped", "agents": [{"label": "a", "status": "Idle"}]}]
        self.assertIsNone(self.p.fleet_tally(sessions))

    def test_empty_fleet_returns_none(self):
        self.assertIsNone(self.p.fleet_tally([]))
        self.assertIsNone(self.p.fleet_tally([{"name": "s", "status": "running", "agents": []}]))


class FleetDrainRecordTests(unittest.TestCase):
    def setUp(self):
        self.p = load_plugin()

    def test_record_shape(self):
        tally = {"idle": 3, "busy": 1, "waiting": 2, "total": 4, "ratio": 0.75, "idle_labels": ["a", "b", "c"]}
        rec = self.p.fleet_drain_record(tally, "2026-09-02T10:00:00Z", 0.7)
        self.assertEqual(rec["subject"], "fleet:drain")
        self.assertEqual(rec["state"], "idle")
        self.assertEqual(rec["mode"], "snapshot")
        self.assertEqual(rec["title"], "Fleet drained")
        self.assertIn("3/4", rec["message"])
        self.assertEqual(rec["metadata"]["ratio"], 0.75)
        self.assertEqual(rec["metadata"]["threshold"], 0.7)
        self.assertEqual(rec["metadata"]["idle_labels"], "a, b, c")

    def test_label_truncation(self):
        tally = {"idle": 12, "busy": 0, "waiting": 0, "total": 12, "ratio": 1.0, "idle_labels": [f"a{i}" for i in range(12)]}
        rec = self.p.fleet_drain_record(tally, "2026-09-02T10:00:00Z", 0.7)
        self.assertIn("+2 more", rec["metadata"]["idle_labels"])

    def test_record_is_deterministic(self):
        tally = {"idle": 2, "busy": 0, "waiting": 0, "total": 2, "ratio": 1.0, "idle_labels": ["a", "b"]}
        one = self.p.fleet_drain_record(tally, "T1", 0.7)
        two = self.p.fleet_drain_record(tally, "T1", 0.7)
        self.assertEqual(json.dumps(one, sort_keys=True), json.dumps(two, sort_keys=True))


class DrainConfigEnvTests(unittest.TestCase):
    def setUp(self):
        self.p = load_plugin()
        self._saved = {}
        for key in ("NZM_DRAIN_RATIO", "NZM_DRAIN_MIN_AGENTS"):
            self._saved[key] = os.environ.pop(key, None)

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_defaults(self):
        self.assertEqual(self.p.drain_config_from_env(), (0.7, 2))

    def test_valid_overrides(self):
        os.environ["NZM_DRAIN_RATIO"] = "0.5"
        os.environ["NZM_DRAIN_MIN_AGENTS"] = "3"
        self.assertEqual(self.p.drain_config_from_env(), (0.5, 3))

    def test_garbage_ratio_dies(self):
        os.environ["NZM_DRAIN_RATIO"] = "seventy"
        with self.assertRaises(self.p.NzmError):
            self.p.drain_config_from_env()

    def test_out_of_range_ratio_dies(self):
        os.environ["NZM_DRAIN_RATIO"] = "1.5"
        with self.assertRaises(self.p.NzmError):
            self.p.drain_config_from_env()

    def test_zero_min_agents_dies(self):
        os.environ["NZM_DRAIN_MIN_AGENTS"] = "0"
        with self.assertRaises(self.p.NzmError):
            self.p.drain_config_from_env()


class EndToEndDrainTests(unittest.TestCase):
    """Drives the plugin's main() with monkeypatched nzm snapshots."""

    def setUp(self):
        self.p = load_plugin()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["XDG_STATE_HOME"] = self.tmp.name
        self.saved_env = {}
        for key in ("NZM_DRAIN_RATIO", "NZM_DRAIN_MIN_AGENTS", "NZM_QUIET_SECONDS"):
            self.saved_env[key] = os.environ.pop(key, None)
        self.addCleanup(self._restore_env)
        self._robot = {"snapshot": {"generated_at": "2026-09-02T10:00:00Z", "sessions": []}}
        self._activity = {"version": 1, "generated_at": "2026-09-02T10:00:00Z", "agents": []}

    def _restore_env(self):
        for key, value in self.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def set_fleet(self, sessions):
        self._robot = robot_doc(sessions)
        self._activity = activity_doc(sessions)

    def run_plugin(self):
        import io
        from unittest import mock

        with mock.patch.object(self.p, "run_nzm_json", side_effect=[self._robot, self._activity]), \
             mock.patch.object(self.p, "shutil") as mock_shutil, \
             mock.patch("sys.stdout", new_callable=io.StringIO) as fake_out:
            mock_shutil.which.return_value = "/usr/bin/nzm"
            self.p.main()
        return [json.loads(line) for line in fake_out.getvalue().splitlines() if line.strip()]

    def state(self):
        path = Path(self.tmp.name) / "notifier-ng" / "nzm-activity.json"
        return json.loads(path.read_text())

    def test_first_crossing_fires_once(self):
        self.set_fleet([("s", "running", [("a", "Idle"), ("b", "Idle"), ("c", "Idle"), ("d", "Busy")])])
        recs = self.run_plugin()
        fleet = [r for r in recs if r["subject"] == "fleet:drain"]
        self.assertEqual(len(fleet), 1)
        self.assertEqual(fleet[0]["state"], "idle")
        self.assertTrue(self.state()["fleet"]["fired"])
        # second run while fired: re-emitted identically, no new fired flip
        recs2 = self.run_plugin()
        fleet2 = [r for r in recs2 if r["subject"] == "fleet:drain"]
        self.assertEqual(len(fleet2), 1)
        self.assertEqual(json.dumps(fleet2[0]["metadata"], sort_keys=True), json.dumps(fleet[0]["metadata"], sort_keys=True))

    def test_below_threshold_no_fire(self):
        self.set_fleet([("s", "running", [("a", "Idle"), ("b", "Idle"), ("c", "Busy"), ("d", "Busy")])])
        recs = self.run_plugin()
        self.assertEqual([r for r in recs if r["subject"] == "fleet:drain"], [])
        self.assertFalse(self.state()["fleet"]["fired"])

    def test_single_tasked_agent_never_fires(self):
        self.set_fleet([("s", "running", [("a", "Idle"), ("b", "Stopped")])])
        recs = self.run_plugin()
        self.assertEqual([r for r in recs if r["subject"] == "fleet:drain"], [])
        self.assertFalse(self.state()["fleet"]["fired"])

    def test_rearm_below_then_refire(self):
        self.set_fleet([("s", "running", [("a", "Idle"), ("b", "Idle"), ("c", "Busy"), ("d", "Busy")])])
        self.run_plugin()  # armed baseline (ratio 0.5)
        self.set_fleet([("s", "running", [("a", "Idle"), ("b", "Idle"), ("c", "Idle"), ("d", "Busy")])])
        recs = self.run_plugin()  # crossing: fire
        self.assertEqual(len([r for r in recs if r["subject"] == "fleet:drain"]), 1)
        # drain back below: silent active re-arm, then refire delivers again
        self.set_fleet([("s", "running", [("a", "Idle"), ("b", "Busy"), ("c", "Busy"), ("d", "Busy")])])
        recs = self.run_plugin()
        arms = [r for r in recs if r["subject"] == "fleet:drain"]
        self.assertEqual(len(arms), 1)
        self.assertEqual(arms[0]["state"], "active")
        self.assertFalse(self.state()["fleet"]["fired"])
        self.set_fleet([("s", "running", [("a", "Idle"), ("b", "Idle"), ("c", "Idle"), ("d", "Idle")])])
        recs = self.run_plugin()
        fires = [r for r in recs if r["subject"] == "fleet:drain" and r["state"] == "idle"]
        self.assertEqual(len(fires), 1)

    def test_waiting_agent_pings_individually(self):
        self.set_fleet([("s", "running", [("a", "Waiting"), ("b", "Busy")])])
        recs = self.run_plugin()
        waiting = [r for r in recs if r["subject"] == "s:a"]
        self.assertEqual(len(waiting), 1)
        self.assertEqual(waiting[0]["state"], "idle")
        self.assertEqual(waiting[0]["metadata"]["robot_status"], "Waiting")
        self.assertEqual(self.state()["agents"]["s:a"]["emitted"], "waiting")
        # persists while waiting
        recs = self.run_plugin()
        self.assertEqual(len([r for r in recs if r["subject"] == "s:a"]), 1)

    def test_waiting_counts_toward_drain(self):
        # 1 Waiting + 1 Busy + 2 Busy = ratio 0.25 < 0.7: no fire...
        self.set_fleet([("s", "running", [("a", "Waiting"), ("b", "Busy"), ("c", "Busy"), ("d", "Busy")])])
        recs = self.run_plugin()
        self.assertEqual([r for r in recs if r["subject"] == "fleet:drain"], [])
        # ...but Waiting + 3 Idle + 1 Busy = 4/5 = 0.8 >= 0.7: fires
        self.set_fleet([("s", "running", [("a", "Waiting"), ("b", "Idle"), ("c", "Idle"), ("d", "Idle"), ("e", "Busy")])])
        recs = self.run_plugin()
        fleet = [r for r in recs if r["subject"] == "fleet:drain" and r["state"] == "idle"]
        self.assertEqual(len(fleet), 1)
        self.assertEqual(fleet[0]["metadata"]["waiting"], 1)

    def test_legacy_state_without_fleet_key_loads(self):
        path = Path(self.tmp.name) / "notifier-ng"
        path.mkdir(parents=True)
        (path / "nzm-activity.json").write_text(json.dumps({"version": 1, "agents": {}}))
        self.set_fleet([("s", "running", [("a", "Idle"), ("b", "Idle")])])
        recs = self.run_plugin()
        self.assertTrue(self.state()["fleet"]["fired"])
        self.assertEqual(len([r for r in recs if r["subject"] == "fleet:drain"]), 1)

    def test_ratio_env_override(self):
        os.environ["NZM_DRAIN_RATIO"] = "0.9"
        self.set_fleet([("s", "running", [("a", "Idle"), ("b", "Idle"), ("c", "Busy"), ("d", "Busy")])])
        recs = self.run_plugin()
        # 0.5 < 0.9: no fire even though >= 2 tasked
        self.assertEqual([r for r in recs if r["subject"] == "fleet:drain"], [])


if __name__ == "__main__":
    unittest.main()
