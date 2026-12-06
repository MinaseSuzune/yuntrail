import configparser
import contextlib
import io
import json
import math
import os
from pathlib import Path
import random
import requests
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import checkpoint, run_events
import core.engine as engine
from core.engine import RunSettings, WorkoutSession, _settings_from_stdin
from core.protocol import BusinessException, FakeTransport, SM2Box, SportsApiClient, TransportOutcomeUnknown


def config_text():
    conf = configparser.ConfigParser(interpolation=None)
    conf.read(ROOT / "core/config.example.ini", encoding="utf-8-sig")
    conf["User"].update(token="synthetic-token", device_id="test-device", device_name="Test Phone")
    conf["Run"]["split_count"] = "2"
    conf["Run"]["task_id"] = "42"
    output = io.StringIO()
    conf.write(output)
    return output.getvalue()


def route_data():
    total_m = 6_371_000 * math.radians(0.005)
    total_km = total_m / 1000
    return {"data": {
        "duration": 2,
        "recordMileage": total_km,
        "recodeCadence": 150,
        "recodePace": 2 / 60 / total_km,
        "recodeDislikes": 0,
        "manageList": [],
        "pointsList": [
            {"point": "0,0", "runTime": 0, "runMileage": 0, "runStep": 0, "speed": 1},
            {"point": "0.0025,0", "runTime": 1, "runMileage": total_m / 2, "runStep": 50, "speed": 1},
            {"point": "0.005,0", "runTime": 2, "runMileage": total_m, "runStep": 100, "speed": 1},
        ],
    }}


def task_row():
    return {
        "id": 42,
        "schoolId": "synthetic-school",
        "raType": "T1",
        "raRunArea": "synthetic-area",
        "raDislikes": 2,
        "raSingleMileageMin": 0.5,
        "raSingleMileageMax": 0.6,
        "runFaceStatus": "N",
        "cardRange": 10,
        "points": "0,0|0.005,0",
        "raIsStartPoint": "Y",
        "raIsEndPoint": "Y",
    }


class EngineRunEventsTest(unittest.TestCase):
    def setUp(self):
        self.settings = RunSettings.from_text(config_text())

    def session(
        self, responder, *, expected_fingerprint=None, checkpoint_source=checkpoint.HOME_ENDPOINT
    ):
        attempts = []

        def record(router, envelope):
            attempts.append(router)
            return responder(router, envelope)

        profile = self.settings.profile
        transport = FakeTransport(
            record,
            sm2box=SM2Box(profile.public_key, profile.private_key),
            fixed_pair=((profile.cipherkey_encrypted, profile.cipherkey)
                        if profile.cipherkey_encrypted else None),
            fallback_key_b64=profile.cipherkey or None,
        )
        client = SportsApiClient(
            profile,
            base_url=self.settings.school_host,
            transport=transport,
            rng=random.Random(1),
            now=lambda: 1234,
            sleep=lambda _seconds: None,
        )
        events = []
        logs = []
        session = WorkoutSession(
            self.settings,
            client,
            task_id="42",
            checkpoint_source=checkpoint_source,
            expected_fingerprint=expected_fingerprint,
            emit=logs.append,
            emit_event=events.append,
        )
        return session, transport, attempts, events, logs

    def responder(self, router, _envelope):
        if router.endswith("/run/getHomeRunInfo"):
            return {"code": 200, "data": {"cralist": [task_row()]}}
        if router.endswith("/run/start"):
            return {"code": 200, "data": {
                "id": "synthetic-record", "studentId": "synthetic-user",
                "recordStartTime": "2000-01-01 00:00:00", "canSport": "Y",
            }}
        if router.endswith("/run/isStandard"):
            return {"code": 200, "data": {"isStandard": "Y", "isCheat": "N"}}
        return {"code": 200, "data": None}

    def test_live_gate_uses_one_fresh_task_read_before_start(self):
        expected = checkpoint.normalize_task(task_row())["fingerprint"]
        session, _transport, attempts, events, logs = self.session(
            self.responder, expected_fingerprint=expected
        )

        session.execute_route(route_data())
        session.finish()

        self.assertEqual(attempts.count("/m-api/run/getHomeRunInfo"), 1)
        self.assertLess(attempts.index("/m-api/run/getHomeRunInfo"), attempts.index("/m-api/run/start"))
        self.assertEqual(events[-1], {"type": "result", "result": "accepted"})
        progress = [event for event in events if event["type"] == "progress"]
        self.assertEqual(progress[0]["confirmed_uploaded_points"], 2)
        self.assertEqual(progress[0]["point_count"], 3)
        self.assertEqual(set(progress[0]), {
            "type", "phase", "confirmed_uploaded_points", "point_count", "distance_km", "route_time_s"
        })
        self.assertEqual(progress[-1]["confirmed_uploaded_points"], 3)
        self.assertEqual(progress[-1]["phase"], "trajectory_uploaded")
        self.assertEqual(progress[-1]["route_time_s"], 2)
        self.assertIn("等待", "\n".join(logs))
        self.assertNotIn("wait_s", json.dumps(progress))

    def test_expected_fingerprint_mismatch_stops_before_start(self):
        session, _transport, attempts, _events, _logs = self.session(
            self.responder, expected_fingerprint="0" * 64
        )

        with self.assertRaises(checkpoint.CheckpointValidationError):
            session.execute_route(route_data())

        self.assertEqual(attempts, ["/m-api/run/getHomeRunInfo"])

    def test_offline_fixture_reuses_its_local_task_response(self):
        offline_task = checkpoint.normalize_task(task_row(), source="offline_fixture")
        session, transport, attempts, _events, _logs = self.session(
            self.responder, checkpoint_source="offline_fixture"
        )

        session.execute_route(route_data(), offline_checkpoint_task=offline_task)
        session.finish()

        self.assertIsInstance(transport, FakeTransport)
        self.assertEqual(attempts.count("/m-api/run/getHomeRunInfo"), 1)

    def test_uncertain_finish_result_is_emitted_without_retry(self):
        def responder(router, envelope):
            if router.endswith("/run/finish"):
                raise requests.Timeout("synthetic transport timeout")
            return self.responder(router, envelope)

        session, _transport, attempts, events, _logs = self.session(responder)
        session.execute_route(route_data())

        with self.assertRaises(TransportOutcomeUnknown):
            session.finish()

        self.assertEqual(attempts.count("/m-api/run/finish"), 1)
        self.assertEqual(events[-1], {"type": "result", "result": "unknown"})
        self.assertEqual(
            [event["confirmed_uploaded_points"] for event in events if event["type"] == "progress"],
            [2, 3],
        )

    def test_explicit_finish_rejection_is_not_reported_as_unknown(self):
        def responder(router, envelope):
            if router.endswith("/run/finish"):
                return {"code": 500, "msg": "synthetic rejection"}
            return self.responder(router, envelope)

        session, _transport, attempts, events, _logs = self.session(responder)
        session.execute_route(route_data())

        with self.assertRaises(BusinessException):
            session.finish()

        self.assertEqual(attempts.count("/m-api/run/finish"), 1)
        self.assertEqual(events[-1], {"type": "result", "result": "rejected"})

    def test_unconfirmed_tail_stays_pending_after_explicit_rejection(self):
        def responder(router, envelope):
            if router.endswith("/run/splitPointCheating") and attempts.count(router) == 2:
                return {"code": 500, "msg": "synthetic tail rejection"}
            return self.responder(router, envelope)

        session, _transport, attempts, events, _logs = self.session(responder)
        session.execute_route(route_data())

        with self.assertRaises(BusinessException):
            session.finish()

        self.assertEqual(len(session._pending_tail_points), 1)
        self.assertEqual(attempts.count("/m-api/run/finish"), 0)
        self.assertEqual(events[-1], {"type": "result", "result": "rejected"})
        self.assertEqual(
            [event["confirmed_uploaded_points"] for event in events if event["type"] == "progress"],
            [2],
        )

    def test_config_stdin_reads_one_json_line_and_leaves_stdin_open(self):
        stream = io.StringIO(json.dumps(config_text(), ensure_ascii=False) + "\ninteractive input")

        settings = _settings_from_stdin(stream)

        self.assertEqual(settings.task_id, "42")
        self.assertEqual(stream.read(), "interactive input")

    def test_cli_config_stdin_runs_only_through_the_offline_fake_transport(self):
        fixture_task = task_row()
        fixture_task["id"] = 900001
        with tempfile.TemporaryDirectory(prefix="yuntrail-engine-stdin-") as folder:
            route_path = Path(folder) / "route.json"
            home_path = Path(folder) / "home.json"
            route_path.write_text(json.dumps(route_data()), encoding="utf-8")
            home_path.write_text(json.dumps({"code": 200, "data": {"cralist": [fixture_task]}}), encoding="utf-8")
            input_stream = io.StringIO(json.dumps(config_text(), ensure_ascii=False) + "\ninteractive input")
            output = io.StringIO()

            with patch("core.engine.sys.stdin", input_stream), \
                 patch.object(run_events.os, "environ", {**os.environ, run_events.MARKER_ENV: ""}), \
                 contextlib.redirect_stdout(output):
                result = engine.run_cli([
                    "--config-stdin", "--dry-run", "--dry-home", str(home_path),
                    "--dry-task-id", "900001", "--route-file", str(route_path),
                ])

        self.assertEqual(result, 0)
        self.assertIn("未发生任何网络通信", output.getvalue())
        self.assertEqual(input_stream.read(), "interactive input")

    def test_config_text_parser_and_marker_scoped_event_output(self):
        settings = RunSettings.from_text(config_text())
        self.assertEqual(settings.profile.token, "synthetic-token")
        self.assertEqual(RunSettings.from_file(ROOT / "core/config.example.ini").split_count, 10)
        with self.assertRaisesRegex(ValueError, "无法解析"):
            RunSettings.from_text("synthetic-token-that-must-not-be-shown")

        output = io.StringIO()
        with patch.object(run_events.os, "environ", {**os.environ, run_events.MARKER_ENV: ""}):
            run_events.emit_event(run_events.phase_event("starting"), output)
        self.assertEqual(output.getvalue(), "")

        marker = "@@YUNTRAIL_EVENT_ab12cd34@@"
        with patch.object(run_events.os, "environ", {**os.environ, run_events.MARKER_ENV: marker}):
            run_events.emit_event(run_events.phase_event("starting"), output)
        self.assertTrue(output.getvalue().startswith(marker))
        self.assertEqual(json.loads(output.getvalue()[len(marker):]), {
            "type": "phase", "phase": "starting"
        })


if __name__ == "__main__":
    unittest.main()
