"""Tests for the WizardManager async wrapper + /api/wizard/* endpoints.

`tuyawizard.TuyaWizard` is the upstream sync class — we mock it out so the
test never touches the real Tuya cloud. The point of these tests is to verify
our state machine and HTTP surface, not the upstream SDK.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock, patch

import paho.mqtt.client as mqtt
from fastapi.testclient import TestClient

from rustuya_manager.mqtt import BridgeClient
from rustuya_manager.state import BridgeTemplates, State
from rustuya_manager.web import build_app
from rustuya_manager.wizard import WizardManager, WizardState

SAMPLE_DEVICES = [
    {"id": "bf-aaaa", "name": "lamp", "local_key": "k1", "ip": "192.168.1.10"},
    {"id": "bf-bbbb", "name": "switch", "local_key": "k2", "ip": "192.168.1.11"},
]


def _make_mock_wizard(
    *,
    login_returns=True,
    fetch_returns=None,
    qr_url="tuyaSmart--qrLogin?token=abc",
    fire_qr=True,
    login_delay=0.0,
):
    """Returns a mock TuyaWizard whose `login_auto(user_code, creds, qr_cb)`
    matches the upstream contract: optionally fires qr_cb (when the saved-creds
    path falls back to QR), then returns True/False. `fire_qr=False` simulates
    the "saved credentials still valid" path where no QR is needed.
    """
    fetch_returns = fetch_returns if fetch_returns is not None else SAMPLE_DEVICES
    mock = MagicMock()
    mock.info = {}

    def login_auto(user_code, creds, qr_callback):
        if login_delay:
            import time

            time.sleep(login_delay)
        if fire_qr and qr_callback is not None:
            qr_callback(qr_url)
        return login_returns

    mock.login_auto.side_effect = login_auto
    mock.fetch_devices.return_value = fetch_returns
    return mock


# ─────────────────────────────────────────────────────────────────────────────
# WizardManager — direct tests with TuyaWizard mocked
# ─────────────────────────────────────────────────────────────────────────────


class TestWizardManager:
    async def test_happy_path_calls_callback(self, tmp_path: Path):
        received: list[list[dict]] = []

        async def on_devices(devices):
            received.append(devices)

        creds = str(tmp_path / "tuyacreds.json")
        wm = WizardManager(creds_path=creds, on_devices=on_devices)
        mock_wizard = _make_mock_wizard()

        # Patch postprocess_devices so the parent-link pass is a no-op in
        # tests — `SAMPLE_DEVICES` carries no parent/child fields anyway,
        # but the patch keeps the test independent of upstream behavior.
        with (
            patch("rustuya_manager.wizard.TuyaWizard", return_value=mock_wizard),
            patch("rustuya_manager.wizard.postprocess_devices"),
        ):
            session = await wm.start()
            assert session.state == WizardState.REQUESTING_QR
            # Drain the background task
            await wm._task

        assert wm.session.state == WizardState.DONE
        assert wm.session.devices_count == 2
        assert received == [SAMPLE_DEVICES]
        # QR image was generated for awaiting_scan
        assert wm.session.qr_image_data_url is not None
        assert wm.session.qr_image_data_url.startswith("data:image/svg+xml;base64,")

    async def test_timeout_yields_error_state(self, tmp_path: Path):
        # QR was shown (fire_qr=True) but login eventually returned False —
        # this represents the user not scanning in time.
        wm = WizardManager(creds_path=str(tmp_path / "creds.json"))
        mock_wizard = _make_mock_wizard(login_returns=False, fire_qr=True)
        with patch("rustuya_manager.wizard.TuyaWizard", return_value=mock_wizard):
            await wm.start()
            await wm._task
        assert wm.session.state == WizardState.ERROR
        assert "not completed" in (wm.session.error or "").lower()

    async def test_login_fail_without_qr_yields_user_code_hint(self, tmp_path: Path):
        # login_auto returns False and never fires qr_callback — this
        # represents "no saved creds AND no user_code provided" on the fresh
        # login path. The error should hint the user to paste a user_code.
        wm = WizardManager(creds_path=str(tmp_path / "creds.json"))
        mock_wizard = _make_mock_wizard(login_returns=False, fire_qr=False)
        with patch("rustuya_manager.wizard.TuyaWizard", return_value=mock_wizard):
            await wm.start()
            await wm._task
        assert wm.session.state == WizardState.ERROR
        assert "user code" in (wm.session.error or "").lower()

    async def test_saved_creds_skip_qr(self, tmp_path: Path):
        # The "valid tuyacreds.json" path: login_auto returns True without
        # ever firing qr_callback. Session must reach DONE with no QR image.
        wm = WizardManager(creds_path=str(tmp_path / "creds.json"))
        mock_wizard = _make_mock_wizard(fire_qr=False, login_returns=True)
        with (
            patch("rustuya_manager.wizard.TuyaWizard", return_value=mock_wizard),
            patch("rustuya_manager.wizard.postprocess_devices"),
        ):
            await wm.start()
            await wm._task
        assert wm.session.state == WizardState.DONE
        assert wm.session.qr_image_data_url is None

    async def test_expiry_reauth_clears_qr_on_scan_done(self, tmp_path: Path):
        """Token-expiry path: tuyawizard runs its QR re-login *inside*
        fetch_devices (session already FETCHING), firing qr_callback(url) then
        qr_callback(None) on scan success. The None call must clear the QR and
        move to LOGGED_IN — otherwise the session stays stuck at AWAITING_SCAN
        with the QR still on screen until the second device-cache fetch returns.
        """
        wm = WizardManager(creds_path=str(tmp_path / "creds.json"))

        captured: dict[str, tuple] = {}
        loop = asyncio.get_running_loop()

        async def capture(name):
            captured[name] = (wm.session.state, wm.session.qr_image_data_url)

        qr_holder: dict[str, object] = {}

        def login_auto(user_code, creds, qr_callback):
            # Saved-creds path: init_manager() succeeds (an expired token
            # passes — it's not validated here), so no QR is shown yet.
            qr_holder["cb"] = qr_callback
            return True

        def fetch_devices():
            # First update_device_cache() fails on the stale token, so the
            # library falls back to an internal qr_login(): show QR, wait for
            # scan, then signal completion with qr_callback(None).
            cb = qr_holder["cb"]
            cb("tuyaSmart--qrLogin?token=expiry")
            asyncio.run_coroutine_threadsafe(capture("after_show"), loop).result(timeout=2)
            cb(None)
            asyncio.run_coroutine_threadsafe(capture("after_done"), loop).result(timeout=2)
            return SAMPLE_DEVICES

        mock_wizard = MagicMock()
        mock_wizard.info = {}
        mock_wizard.login_auto.side_effect = login_auto
        mock_wizard.fetch_devices.side_effect = fetch_devices

        with (
            patch("rustuya_manager.wizard.TuyaWizard", return_value=mock_wizard),
            patch("rustuya_manager.wizard.postprocess_devices"),
        ):
            await wm.start()
            await wm._task

        # While the QR was up, the session showed AWAITING_SCAN with an image.
        assert captured["after_show"][0] == WizardState.AWAITING_SCAN
        assert captured["after_show"][1] is not None
        # The scan-done callback cleared the QR and advanced to LOGGED_IN —
        # so the frontend stops rendering the QR pane immediately.
        assert captured["after_done"][0] == WizardState.LOGGED_IN
        assert captured["after_done"][1] is None
        # And the flow still runs to completion.
        assert wm.session.state == WizardState.DONE
        assert wm.session.devices_count == 2

    async def test_exception_in_fetch_yields_error(self, tmp_path: Path):
        wm = WizardManager(creds_path=str(tmp_path / "creds.json"))
        mock_wizard = _make_mock_wizard()
        mock_wizard.fetch_devices.side_effect = RuntimeError("API down")
        with patch("rustuya_manager.wizard.TuyaWizard", return_value=mock_wizard):
            await wm.start()
            await wm._task
        assert wm.session.state == WizardState.ERROR
        assert "API down" in (wm.session.error or "")

    async def test_double_start_returns_running_session(self, tmp_path: Path):
        """A second start() while one is still running must not spawn a 2nd
        task. Otherwise we'd race on tuyacreds.json."""
        wm = WizardManager(creds_path=str(tmp_path / "creds.json"))
        # login_auto sleeps 0.3s so the first task is still in-flight when
        # we hit start() again.
        mock_wizard = _make_mock_wizard(login_delay=0.3)
        with patch("rustuya_manager.wizard.TuyaWizard", return_value=mock_wizard):
            await wm.start()
            first_task = wm._task
            await asyncio.sleep(0.05)
            await wm.start()  # should be a no-op
            assert wm._task is first_task
            await wm._task

    async def test_scan_off_uses_parent_mode(self, tmp_path: Path):
        """Default start() (scan=False) must postprocess with `parent` only —
        no UDP scan, so DHCP IP changes stay observable by the bridge."""
        wm = WizardManager(creds_path=str(tmp_path / "creds.json"))
        mock_wizard = _make_mock_wizard()
        with (
            patch("rustuya_manager.wizard.TuyaWizard", return_value=mock_wizard),
            patch("rustuya_manager.wizard.postprocess_devices") as pp,
        ):
            await wm.start()
            await wm._task
        pp.assert_called_once()
        assert pp.call_args.args[1] == "parent"

    async def test_previous_links_settle_gateways_without_a_key(self, tmp_path: Path):
        """Two gateways the cloud sent without a key: the links of the list being
        replaced decide which is which (real postprocess, not mocked)."""

        def fetched() -> list[dict]:
            gateways = [
                {"id": g, "sub": True, "node_id": g, "ip": "203.0.113.1", "local_key": ""}
                for g in ("g1", "g2")
            ]
            subs = [
                {"id": s, "sub": True, "node_id": s, "ip": "", "local_key": k}
                for s, k in (("s1", "A"), ("s2", "B"))
            ]
            return gateways + subs

        previous = [{"id": "s1", "parent": "g2"}, {"id": "s2", "parent": "g1"}]
        for held, expected in (([], [None, None]), (previous, ["g2", "g1"])):
            seen: list[dict] = []

            async def on_devices(devices: list[dict], seen: list[dict] = seen) -> None:
                seen.extend(devices)

            wm = WizardManager(
                creds_path=str(tmp_path / "creds.json"),
                on_devices=on_devices,
                previous_devices=lambda held=held: held,
            )
            mock_wizard = _make_mock_wizard()
            mock_wizard.fetch_devices.side_effect = None
            mock_wizard.fetch_devices.return_value = fetched()
            with patch("rustuya_manager.wizard.TuyaWizard", return_value=mock_wizard):
                await wm.start()
                await wm._task
            assert wm.session.state == WizardState.DONE, wm.session.error
            assert [d.get("parent") for d in seen if d["id"].startswith("s")] == expected

    async def test_scan_on_with_coordinator_uses_all_mode(self, tmp_path: Path):
        """start(scan=True) with a LanScanCoordinator wired in must
        postprocess with `all` and inject the coordinator's sightings
        into tuyawizard so it skips its own (rustuya-based) UDP scan."""

        class _MockCoordinator:
            run_called = False

            async def run(self):
                _MockCoordinator.run_called = True
                return [{"id": "bf-aaaa", "ip": "192.168.1.99"}]

        coord = _MockCoordinator()
        wm = WizardManager(creds_path=str(tmp_path / "creds.json"), scan_coordinator=coord)
        mock_wizard = _make_mock_wizard()
        with (
            patch("rustuya_manager.wizard.TuyaWizard", return_value=mock_wizard),
            patch("rustuya_manager.wizard.postprocess_devices") as pp,
        ):
            await wm.start(scan=True)
            await wm._task
        pp.assert_called_once()
        assert pp.call_args.args[1] == "all"
        # The scan_results kwarg lets tuyawizard skip its rustuya-Scanner
        # fallback — so the manager can drop the rustuya direct dep.
        assert pp.call_args.args[2] == [{"id": "bf-aaaa", "ip": "192.168.1.99"}]
        assert _MockCoordinator.run_called is True
        assert wm.session.warning is None

    async def test_scan_on_without_coordinator_warns_and_falls_back(self, tmp_path: Path):
        """If scan=True but no LanScanCoordinator is wired (cold boot,
        bridge offline, embed-bridge crashed, etc.), the wizard must
        still finish — degrade to parent-only and surface a
        session.warning so the UI can toast "Bridge not connected —
        scan skipped"."""
        wm = WizardManager(creds_path=str(tmp_path / "creds.json"))  # no coordinator
        mock_wizard = _make_mock_wizard()
        with (
            patch("rustuya_manager.wizard.TuyaWizard", return_value=mock_wizard),
            patch("rustuya_manager.wizard.postprocess_devices") as pp,
        ):
            await wm.start(scan=True)
            await wm._task
        pp.assert_called_once()
        assert pp.call_args.args[1] == "parent"
        assert pp.call_args.args[2] is None
        assert wm.session.state == WizardState.DONE
        assert wm.session.warning is not None
        assert "bridge" in wm.session.warning.lower()

    async def test_scan_on_with_coordinator_failure_falls_back(self, tmp_path: Path):
        """If coordinator.run() raises (broker disconnect mid-scan,
        unexpected MQTT error), the wizard must still finish on parent
        mode with a warning, not crash the whole session."""

        class _BrokenCoordinator:
            async def run(self):
                raise RuntimeError("MQTT broker not connected")

        wm = WizardManager(
            creds_path=str(tmp_path / "creds.json"),
            scan_coordinator=_BrokenCoordinator(),
        )
        mock_wizard = _make_mock_wizard()
        with (
            patch("rustuya_manager.wizard.TuyaWizard", return_value=mock_wizard),
            patch("rustuya_manager.wizard.postprocess_devices") as pp,
        ):
            await wm.start(scan=True)
            await wm._task
        assert wm.session.state == WizardState.DONE
        assert pp.call_args.args[1] == "parent"
        assert wm.session.warning is not None
        assert "scan failed" in wm.session.warning.lower()


# ─────────────────────────────────────────────────────────────────────────────
# /api/wizard/* endpoints (full app, sync TestClient)
# ─────────────────────────────────────────────────────────────────────────────


def _build_app_fixture(tmp_path: Path):
    state = State()
    state.templates = BridgeTemplates(
        root="rustuya",
        command="rustuya/command",
        event="rustuya/event/{type}/{id}",
        message="rustuya/{level}/{id}",
        scanner="rustuya/scanner",
        payload="{value}",
    )
    state.cloud_path = str(tmp_path / "tuyadevices.json")
    client = BridgeClient(broker="mqtt://localhost:1883", root="rustuya", state=state)
    paho_mock = MagicMock(spec=mqtt.Client)
    paho_mock.publish.return_value = MagicMock(rc=mqtt.MQTT_ERR_SUCCESS)
    client._client = paho_mock
    return state, client, str(tmp_path / "tuyacreds.json")


class TestWizardEndpoints:
    def test_status_idle_when_never_started(self, tmp_path: Path):
        state, client, creds = _build_app_fixture(tmp_path)
        with TestClient(build_app(state, client, creds_path=creds)) as tc:
            r = tc.get("/api/wizard/status")
            assert r.status_code == 200
            body = r.json()
            assert body["state"] == "idle"

    def test_start_then_status_reaches_done(self, tmp_path: Path):
        """End-to-end: POST /start → poll /status → verify devices loaded."""
        state, client, creds = _build_app_fixture(tmp_path)
        mock_wizard = _make_mock_wizard()
        with (
            patch("rustuya_manager.wizard.TuyaWizard", return_value=mock_wizard),
            # Stub postprocess so the parent-link pass doesn't try to walk
            # SAMPLE_DEVICES looking for non-existent gateway fields.
            patch("rustuya_manager.wizard.postprocess_devices"),
            TestClient(build_app(state, client, creds_path=creds)) as tc,
        ):
            r = tc.post("/api/wizard/start", json={"user_code": "TEST123"})
            assert r.status_code == 200
            # Poll until we converge to done or error
            import time

            for _ in range(40):
                body = tc.get("/api/wizard/status").json()
                if body["state"] in ("done", "error"):
                    break
                time.sleep(0.1)
            assert body["state"] == "done", body
            assert body["devices_count"] == 2

        # Devices populated into state.cloud + persisted to disk
        assert set(state.cloud) == {"bf-aaaa", "bf-bbbb"}
        assert Path(state.cloud_path).exists()

    def test_start_propagates_scan_flag(self, tmp_path: Path):
        """The `scan` field in POST /api/wizard/start must reach the
        WizardManager, trigger a bridge scan, and feed those results into
        postprocess_devices as the third positional arg."""
        state, client, creds = _build_app_fixture(tmp_path)
        mock_wizard = _make_mock_wizard()

        class _MockCoordinator:
            async def run(self):
                return [{"id": "scanner-saw-me", "ip": "192.168.1.42"}]

        with (
            patch("rustuya_manager.wizard.TuyaWizard", return_value=mock_wizard),
            patch("rustuya_manager.wizard.postprocess_devices") as pp,
            TestClient(build_app(state, client, creds_path=creds)) as tc,
        ):
            # Replace the wizard's scan coordinator with a controllable
            # mock so we don't actually publish over an unconnected
            # aiomqtt client — we just want to verify the POST body's
            # scan=true reaches postprocess_devices with scan_results.
            tc.app.state.wizard._scan_coordinator = _MockCoordinator()

            r = tc.post("/api/wizard/start", json={"user_code": "T", "scan": True})
            assert r.status_code == 200
            import time

            for _ in range(40):
                if tc.get("/api/wizard/status").json()["state"] in ("done", "error"):
                    break
                time.sleep(0.1)
        pp.assert_called_once()
        assert pp.call_args.args[1] == "all"
        assert pp.call_args.args[2] == [{"id": "scanner-saw-me", "ip": "192.168.1.42"}]
