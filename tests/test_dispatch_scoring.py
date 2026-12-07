"""Tests for per-trip dispatch scoring, OOD triage, history/outage availability
factors, and single<->batch audit idempotency."""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from urllib.request import Request, urlopen

from tram_depot_feats import TramFeatureHub
from tram_depot_feats.cli import main as cli_main
from tram_depot_feats.dispatch_scoring import (
    DispatchScorePolicyConfig,
    DispatchScorer,
    DispatchStatus,
    score_dispatch_frame,
)
from tram_depot_feats.http_server import create_http_server


PROJECT_ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = PROJECT_ROOT / "configs" / "tram_feature_policy.json"
BASELINE_PATH = PROJECT_ROOT / "configs" / "depot_baseline_stats.json"
BASELINE_DATA = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
DEPOT_BASELINES = BASELINE_DATA.get("depot_baselines")

DECISION_TS = "2026-12-06T07:30:00Z"


def clean_request(request_id: str = "TEST-CLEAN", track: str = "T-01") -> dict:
    """A fully live, causal, nominal trip request."""
    return {
        "request_id": request_id,
        "tram_id": "0001",
        "depot_track": track,
        "decision_ts": DECISION_TS,
        "events": [
            {
                "event_ts": "2026-12-06T07:20:00Z",
                "headway_sec": 310.0,
                "dwell_sec": 45.0,
                "turnaround_sec": 240.0,
            }
        ],
        "interlocking": {
            "schema_version": "v3",
            "track_id": track,
            "turnout_position": "NORMAL",
            "occupancy_code": 0,
            "aspect_signal": "PROCEED",
            "route_locked": True,
            "speed_limit_kph": 35.0,
        },
        "telemetry": {
            "track_id": track,
            "observed_ts": "2026-12-06T07:29:45Z",
            "stream_alive": True,
            "headway_sec": 315.0,
            "dwell_sec": 46.0,
            "turnout_temp_c": 22.5,
            "axle_voltage_v": 24.0,
            "track_circuit_ma": 315.0,
        },
    }


def ood_request(request_id: str = "TEST-OOD", track: str = "T-03") -> dict:
    """A live sensor spike that the mux judges out-of-distribution and rejects."""
    return {
        "request_id": request_id,
        "tram_id": "0003",
        "depot_track": track,
        "decision_ts": DECISION_TS,
        "events": [
            {
                "event_ts": "2026-12-06T07:20:00Z",
                "headway_sec": 320.0,
                "dwell_sec": 43.0,
                "turnaround_sec": 230.0,
            }
        ],
        "interlocking": {
            "schema_version": "v3",
            "track_id": track,
            "turnout_position": "NORMAL",
            "occupancy_code": 0,
            "aspect_signal": "PROCEED",
            "route_locked": True,
            "speed_limit_kph": 25.0,
        },
        "telemetry": {
            "track_id": track,
            "observed_ts": "2026-12-06T07:29:55Z",
            "stream_alive": True,
            "headway_sec": 9800.0,
            "dwell_sec": 48.0,
            "turnout_temp_c": 165.0,
            "axle_voltage_v": 95.0,
            "track_circuit_ma": 1200.0,
        },
    }


def history_outage_request(
    request_id: str = "TEST-HIST",
    track: str = "T-02",
    position: str = "NORMAL",
) -> dict:
    """History-bearing tram whose live stream is offline with garbage raw readings."""
    return {
        "request_id": request_id,
        "tram_id": "0042",
        "depot_track": track,
        "decision_ts": DECISION_TS,
        "events": [
            {"event_ts": "2026-12-06T07:10:00Z", "headway_sec": 330.0, "dwell_sec": 48.0, "turnaround_sec": 260.0},
            {"event_ts": "2026-12-06T07:20:00Z", "headway_sec": 340.0, "dwell_sec": 50.0, "turnaround_sec": 265.0},
            {"event_ts": "2026-12-06T07:28:00Z", "headway_sec": 335.0, "dwell_sec": 47.0, "turnaround_sec": 258.0},
        ],
        "interlocking": {
            "schema_version": "v3",
            "track_id": track,
            "turnout_position": position,
            "occupancy_code": 0,
            "aspect_signal": "PROCEED",
            "route_locked": True,
            "speed_limit_kph": 40.0,
        },
        "telemetry": {
            "track_id": track,
            "observed_ts": "2026-12-06T07:10:00Z",
            "stream_alive": False,
            "headway_sec": -999.0,
            "dwell_sec": 0.0,
            "turnout_temp_c": 22.0,
            "axle_voltage_v": 24.0,
            "track_circuit_ma": 0.0,
        },
    }


class TestDispatchScorerUnit(unittest.TestCase):
    """Pure scorer contract tests without the full hub."""

    def test_status_enum_has_three_verdicts_and_chinese_labels(self) -> None:
        self.assertEqual(
            {s.value for s in DispatchStatus if s.name in {"NORMAL", "DEGRADED", "MANUAL_REVIEW"}},
            {"NORMAL", "DEGRADED", "MANUAL_REVIEW"},
        )
        scorer = DispatchScorer(policy=DispatchScorePolicyConfig())
        frame = {
            "tram_id": "0001",
            "signal_mux": {"tier": "L1_LIVE", "fallback_used": False, "ood_rejected": False,
                           "ood_score": 0.0, "ood_reasons": [], "track_id": "T-01",
                           "resolved_features": {
                               "headway_sec": 320.0, "dwell_sec": 47.0, "turnout_temp_c": 22.0,
                               "axle_voltage_v": 24.0, "track_circuit_ma": 310.0}},
            "interlocking": {"position_code": 0.0, "aspect_severity": 0.0, "lock_integrity": 1.0,
                             "compatibility_warnings": []},
            "stream_guard": {"kept_event_count": 1, "sanitized_null_count": 0},
            "welford": {"normalized_values": {"headway_sec": 0.1, "dwell_sec": -0.1,
                                              "turnaround_sec": 0.0, "speed_limit_kph": 0.0},
                        "missing_channels": []},
            "projection": {"dispatch_logit": -0.2},
        }
        result = scorer.score_frame(frame, {"tram_id": "0001"})
        self.assertEqual(result.status, "NORMAL")
        self.assertEqual(result.status_zh, "正常")
        self.assertTrue(result.dispatchable)
        self.assertFalse(result.requires_manual)
        self.assertGreater(result.score, 0.0)
        self.assertLessEqual(result.score, 100.0)
        self.assertAlmostEqual(result.score_01, result.score / 100.0, places=3)

    def test_ood_rejected_frame_is_manual_and_never_normal(self) -> None:
        frame = {
            "tram_id": "0003",
            "signal_mux": {"tier": "OOD_REJECTED", "fallback_used": True, "ood_rejected": True,
                           "ood_score": 42.0, "ood_reasons": ["headway_sec:out_of_bounds"],
                           "track_id": "T-03",
                           "resolved_features": {
                               "headway_sec": 320.0, "dwell_sec": 43.0, "turnout_temp_c": 21.8,
                               "axle_voltage_v": 23.8, "track_circuit_ma": 305.0}},
            "interlocking": {"position_code": 0.0, "aspect_severity": 0.0, "lock_integrity": 1.0,
                             "compatibility_warnings": []},
            "stream_guard": {"kept_event_count": 1, "sanitized_null_count": 0},
            "welford": {"normalized_values": {"headway_sec": 0.0}, "missing_channels": []},
            "projection": {"dispatch_logit": 0.0},
        }
        result = score_dispatch_frame(frame)
        self.assertEqual(result.status, DispatchStatus.MANUAL_REVIEW.value)
        self.assertEqual(result.status_zh, "待人工确认")
        self.assertTrue(result.requires_manual)
        self.assertIn("OOD_SENSOR_OUT_OF_DISTRIBUTION", result.manual_reasons)

    def test_position_and_fallback_values_are_explicit_factors(self) -> None:
        base_frame = {
            "tram_id": "0042",
            "signal_mux": {"tier": "L2_NEIGHBOR", "fallback_used": True, "ood_rejected": True,
                           "ood_score": 32.5, "ood_reasons": ["raw_garbage"],
                           "track_id": "T-02", "source_track_id": "T-01",
                           "resolved_features": {
                               "headway_sec": 314.0, "dwell_sec": 46.0, "turnout_temp_c": 22.1,
                               "axle_voltage_v": 24.0, "track_circuit_ma": 319.0}},
            "interlocking": {"position_code": 0.0, "aspect_severity": 0.0, "lock_integrity": 1.0,
                             "compatibility_warnings": []},
            "stream_guard": {"kept_event_count": 3, "sanitized_null_count": 0},
            "welford": {"normalized_values": {"headway_sec": 0.2, "dwell_sec": 0.1,
                                              "turnaround_sec": -0.2, "speed_limit_kph": 0.0},
                        "missing_channels": []},
            "projection": {"dispatch_logit": 0.1},
        }
        req_normal_pos = {"tram_id": "0042", "events": [{"event_ts": "t"}],
                          "interlocking": {"turnout_position": "NORMAL"}}
        req_reverse_pos = {"tram_id": "0042", "events": [{"event_ts": "t"}],
                           "interlocking": {"turnout_position": "REVERSE"}}
        normal = DispatchScorer(depot_baselines=DEPOT_BASELINES).score_frame(
            base_frame, req_normal_pos
        )
        reverse = DispatchScorer(depot_baselines=DEPOT_BASELINES).score_frame(
            base_frame, req_reverse_pos
        )
        self.assertEqual(normal.status, "DEGRADED")
        self.assertEqual(normal.factors["fallback_signals"]["headway_sec"], 314.0)
        self.assertEqual(normal.factors["fallback_source_track"], "T-01")
        self.assertEqual(normal.factors["turnout_position_code"], 0.0)
        self.assertGreater(normal.position_score, reverse.position_score)
        self.assertGreater(normal.score, reverse.score)
        # The participant manifest names both required evidence sources.
        joined = " ".join(normal.participants)
        self.assertIn("signal_mux.resolved_features", joined)
        self.assertIn("interlocking.position_code", joined)


class TestDispatchScoringHub(unittest.TestCase):
    """Hub-level integration covering single/batch parity of the policy."""

    def _make_hub(self, tmpdir: str) -> TramFeatureHub:
        return TramFeatureHub(
            db_path=Path(tmpdir) / "dispatch.sqlite3",
            policy_path=POLICY_PATH,
            baseline_path=BASELINE_PATH,
        )

    def test_clean_trip_returns_normal_score(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hub = self._make_hub(tmpdir)
            result = hub.score_dispatch(clean_request())
            self.assertEqual(result["status"], "NORMAL")
            self.assertEqual(result["status_zh"], "正常")
            self.assertTrue(result["dispatchable"])
            self.assertEqual(result["manual_reasons"], [])
            self.assertGreater(result["score"], 80.0)
            frame = hub.assemble_frame(clean_request("TEST-CLEAN-2"))
            self.assertEqual(frame["dispatch_status"], "NORMAL")
            self.assertIsInstance(frame["dispatch_score"], dict)
            self.assertEqual(frame["dispatch_score"]["status"], "NORMAL")

    def test_ood_single_request_never_returns_normal(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hub = self._make_hub(tmpdir)
            result = hub.score_dispatch(ood_request())
            self.assertNotEqual(result["status"], "NORMAL")
            self.assertEqual(result["status"], "MANUAL_REVIEW")
            self.assertTrue(result["requires_manual"])
            self.assertIn("OOD_SENSOR_OUT_OF_DISTRIBUTION", result["manual_reasons"])

    def test_ood_batch_items_never_return_normal(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hub = self._make_hub(tmpdir)
            batch = hub.score_dispatch_batch([clean_request("B-CLEAN"), ood_request("B-OOD")])
            statuses = [r["status"] for r in batch["results"]]
            self.assertEqual(statuses, ["NORMAL", "MANUAL_REVIEW"])
            self.assertNotIn("NORMAL", [r["status"] for r in batch["results"] if r["tram_id"] == "0003"])

            raw_batch = hub.assemble_batch([ood_request("B-OOD-2"), ood_request("B-OOD-3", track="T-01")])
            for frame in raw_batch["frames"]:
                self.assertNotEqual(frame["dispatch_score"]["status"], "NORMAL")
                self.assertEqual(frame["dispatch_score"]["status"], "MANUAL_REVIEW")

    def test_history_outage_l2_includes_fallback_signals_and_position(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hub = self._make_hub(tmpdir)
            # T-02's topology neighbors are T-01/T-03; seed a fresh T-01 cache.
            hub.outage_mux.seed_neighbor_cache(
                "T-01",
                "2026-12-06T07:27:00Z",
                {
                    "headway_sec": 314.0,
                    "dwell_sec": 46.0,
                    "turnout_temp_c": 22.1,
                    "axle_voltage_v": 24.0,
                    "track_circuit_ma": 319.0,
                },
            )
            result = hub.score_dispatch(history_outage_request())
            self.assertEqual(result["fallback_tier"], "L2_NEIGHBOR")
            self.assertTrue(result["has_history_events"])
            self.assertEqual(result["history_event_count"], 3)
            self.assertEqual(result["status"], "DEGRADED")
            self.assertIn("SIGNAL_FALLBACK_L2_NEIGHBOR", result["degraded_reasons"])
            # Fallback signals and turnout position both feed the availability score.
            self.assertEqual(result["factors"]["fallback_signals"]["headway_sec"], 314.0)
            self.assertEqual(result["factors"]["fallback_source_track"], "T-01")
            self.assertEqual(result["factors"]["turnout_position_code"], 0.0)
            self.assertGreater(result["availability_score"], 0.5)

            reverse = hub.score_dispatch(history_outage_request(position="REVERSE", request_id="HIST-REV"))
            self.assertEqual(reverse["status"], "DEGRADED")
            self.assertLess(reverse["position_score"], result["position_score"])
            self.assertLess(reverse["score"], result["score"])

            mid = hub.score_dispatch(history_outage_request(position="MID", request_id="HIST-MID"))
            self.assertEqual(mid["status"], "MANUAL_REVIEW")
            self.assertIn("HISTORY_OUTAGE_TURNOUT_POSITION_UNVERIFIED", mid["manual_reasons"])

    def test_history_outage_l3_baseline_also_uses_position_and_baseline_signals(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hub = self._make_hub(tmpdir)
            # T-03 has a track-specific baseline and no seeded neighbor cache -> L3.
            result = hub.score_dispatch(history_outage_request(track="T-03", request_id="HIST-L3"))
            self.assertEqual(result["fallback_tier"], "L3_BASELINE")
            self.assertEqual(result["status"], "DEGRADED")
            self.assertEqual(result["factors"]["fallback_signals"]["headway_sec"], 320.0)
            self.assertEqual(result["factors"]["fallback_source_track"], "BASELINE:T-03")
            self.assertEqual(result["factors"]["turnout_position_code"], 0.0)
            self.assertTrue(result["fallback_used"])

    def test_dedup_same_request_single_then_batch_audited_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hub = self._make_hub(tmpdir)
            req = clean_request("DEDUP-1")

            first = hub.score_dispatch(req)
            self.assertFalse(first["deduped"])
            self.assertEqual(len(hub.audit_ledger.list_entries()), 1)

            # Same logical request retried inside a batch call.
            batch = hub.score_dispatch_batch([dict(req)])
            self.assertTrue(batch["results"][0]["deduped"])
            self.assertEqual(batch["results"][0]["audit_seq"], 1)

            # And retried again through the single frame assembly path.
            again = hub.assemble_frame(dict(req))
            self.assertTrue(again["dispatch_score"]["deduped"])
            self.assertFalse(again["audit"]["recorded"])

            entries = hub.audit_ledger.list_entries()
            request_entries = [
                e for e in entries if e.payload_summary.get("request_id") == "DEDUP-1"
            ]
            self.assertEqual(len(entries), 1)
            self.assertEqual(len(request_entries), 1)
            self.assertTrue(hub.audit_ledger.verify_hash_chain().valid)

    def test_dedup_survives_hub_restart_via_wal(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "persist-dedup.sqlite3"
            req = clean_request("DEDUP-RESTART")
            hub1 = TramFeatureHub(db_path=db_path, policy_path=POLICY_PATH, baseline_path=BASELINE_PATH)
            hub1.score_dispatch(req)
            self.assertEqual(len(hub1.audit_ledger.list_entries()), 1)
            del hub1

            hub2 = TramFeatureHub(db_path=db_path, policy_path=POLICY_PATH, baseline_path=BASELINE_PATH)
            retry = hub2.score_dispatch(dict(req))
            self.assertTrue(retry["deduped"])
            self.assertEqual(len(hub2.audit_ledger.list_entries()), 1)
            batch = hub2.score_dispatch_batch([dict(req)])
            self.assertTrue(batch["results"][0]["deduped"])
            self.assertEqual(len(hub2.audit_ledger.list_entries()), 1)
            self.assertTrue(hub2.audit_ledger.verify_hash_chain().valid)

    def test_keyless_identical_request_is_content_deduped_but_distinct_audited(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hub = self._make_hub(tmpdir)
            req = {k: v for k, v in clean_request().items() if k != "request_id"}
            hub.score_dispatch(req)
            retry = hub.score_dispatch(dict(req))
            self.assertTrue(retry["deduped"])
            self.assertEqual(len(hub.audit_ledger.list_entries()), 1)

            other = {
                **req,
                "tram_id": "0002",
                "depot_track": "T-02",
                "telemetry": {**req["telemetry"], "track_id": "T-02", "headway_sec": 330.0},
            }
            hub.score_dispatch(other)
            self.assertEqual(len(hub.audit_ledger.list_entries()), 2)

    def test_cli_score_command_emits_verdict_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "cli-score.sqlite3")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "--db-path", db_path,
                        "--policy-path", str(POLICY_PATH),
                        "--baseline-path", str(BASELINE_PATH),
                        "score",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], "NORMAL")
            self.assertIn("score", payload)


class TestDispatchScoringHttp(unittest.TestCase):
    """HTTP-level verification of scoring routes and cross-endpoint audit dedup."""

    def test_http_score_batch_and_cross_path_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = PROJECT_ROOT
            hub = TramFeatureHub(
                db_path=Path(tmpdir) / "http-dispatch.sqlite3",
                policy_path=root / "configs" / "tram_feature_policy.json",
                baseline_path=root / "configs" / "depot_baseline_stats.json",
            )
            server = create_http_server(hub, host="127.0.0.1", port=0)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def post(path: str, payload: dict) -> dict:
                req = Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            try:
                req = clean_request("HTTP-DEDUP")
                single = post("/api/dispatch/score", req)
                self.assertEqual(single["status"], "NORMAL")
                self.assertFalse(single["deduped"])

                # Retry the same request through the legacy batch feature route.
                batch = post("/api/features/batch", {"requests": [req]})
                self.assertTrue(batch["frames"][0]["dispatch_score"]["deduped"])
                self.assertFalse(batch["frames"][0]["audit"]["recorded"])

                # And through the dedicated dispatch batch route.
                dispatch_batch = post("/api/dispatch/batch", {"requests": [dict(req)]})
                self.assertEqual(dispatch_batch["status_counts"], {"NORMAL": 1})
                self.assertTrue(dispatch_batch["results"][0]["deduped"])

                ledger = json.loads(
                    urlopen(f"http://127.0.0.1:{port}/api/audit/ledger", timeout=5).read().decode("utf-8")
                )
                request_ids = [
                    e["payload_summary"].get("request_id") for e in ledger["entries"]
                ]
                self.assertEqual(request_ids.count("HTTP-DEDUP"), 1)
                self.assertEqual(ledger["summary"]["total_entries"], 1)
                self.assertTrue(ledger["verification"]["valid"])

                # OOD through the dedicated batch HTTP route must not be normal.
                mixed = post("/api/dispatch/batch", {"requests": [ood_request("HTTP-OOD")]})
                self.assertEqual(mixed["results"][0]["status"], "MANUAL_REVIEW")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
