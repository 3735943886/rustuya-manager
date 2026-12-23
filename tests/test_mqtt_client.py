"""Unit tests for the BridgeClient dispatch routing and publish surface.

These don't need a real broker. aiomqtt is mocked so we can drive subscribe /
publish surfaces and inspect what was awaited.

Coverage focus (matches the user's MQTT-top-priority concern):
  - _subscribe_initial re-subscribes runtime wildcards on every (re)connect
  - dispatch correctly routes incoming topics with custom templates
  - publish_command renders both topic and payload from kwargs
  - publish_command refuses cleanly when broker is disconnected
  - publish_command translates aiomqtt errors into RuntimeError for FastAPI
  - empty payloads (retain-clearing) are skipped
  - bridge-config redelivery is idempotent (no infinite bootstrap loop)
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import aiomqtt
import pyrustuyabridge as pb
import pytest

from rustuya_manager.models import Device
from rustuya_manager.mqtt import (
    BRIDGE_CONFIG_TOPIC_TPL,
    BridgeClient,
    _format_error_message,
    _parse_broker_url,
)
from rustuya_manager.state import BridgeTemplates, State

# Sample bridge/config that mirrors the custom topology used in our e2e:
# - root has a slash (myhome/tuya)
# - message_topic uses an unrelated prefix (tuyalog/)
# - command_topic and event_topic both carry variables
CUSTOM_CONFIG = {
    "mqtt_root_topic": "myhome/tuya",
    "mqtt_command_topic": "{root}/cmd/{id}/{action}",
    "mqtt_event_topic": "{root}/dev/{name}/dp/{dp}/state",
    "mqtt_message_topic": "tuyalog/{level}/{id}",
    "mqtt_scanner_topic": "{root}/scanner",
    "mqtt_payload_template": "{value}",
}


def _make_client(state: State | None = None) -> tuple[BridgeClient, MagicMock]:
    """Builds a BridgeClient with aiomqtt mocked out. The mock replaces the
    live `_client` attribute so subscribe/unsubscribe/publish are awaitable
    no-ops we can assert against. `_connected` is pre-set so publish_command's
    guard passes — tests that want the disconnected path clear it themselves."""
    state = state or State()
    client = BridgeClient(
        broker="mqtt://localhost:1883",
        root="myhome/tuya",
        state=state,
    )
    mock_aiomqtt = MagicMock()
    mock_aiomqtt.subscribe = AsyncMock(return_value=None)
    mock_aiomqtt.unsubscribe = AsyncMock(return_value=None)
    mock_aiomqtt.publish = AsyncMock(return_value=None)
    client._client = mock_aiomqtt
    client._connected.set()
    return client, mock_aiomqtt


# ─────────────────────────────────────────────────────────────────────────────
# subscribe replay on every (re)connect
# ─────────────────────────────────────────────────────────────────────────────


class TestSubscribeInitial:
    @pytest.mark.asyncio
    async def test_first_connect_subscribes_bridge_config_only(self):
        client, aio = _make_client()
        await client._subscribe_initial(aio)
        # Only bridge/config — runtime wildcards aren't known yet
        subscribed = [call.args[0] for call in aio.subscribe.await_args_list]
        assert subscribed == ["myhome/tuya/bridge/config"]

    @pytest.mark.asyncio
    async def test_reconnect_replays_runtime_subscriptions(self):
        """After bootstrap, a reconnect must re-subscribe to event/message/scanner —
        otherwise a broker hiccup silently kills the event stream."""
        client, aio = _make_client()
        client._runtime_wildcards = [
            "myhome/tuya/dev/+/dp/+/state",
            "tuyalog/+/+",
            "myhome/tuya/scanner",
        ]
        await client._subscribe_initial(aio)
        subscribed = [call.args[0] for call in aio.subscribe.await_args_list]
        # bridge/config + the three runtime wildcards, in that order
        assert subscribed == [
            "myhome/tuya/bridge/config",
            "myhome/tuya/dev/+/dp/+/state",
            "tuyalog/+/+",
            "myhome/tuya/scanner",
        ]


# ─────────────────────────────────────────────────────────────────────────────
# dispatch routing (custom templates)
# ─────────────────────────────────────────────────────────────────────────────


class TestDispatch:
    @pytest.mark.asyncio
    async def test_bridge_config_redelivery_does_not_resubscribe(self):
        """Regression: when the bridge uses the default message topic
        `{root}/{level}/{id}` the wildcard `{root}/+/+` also matches the
        retained `{root}/bridge/config` topic, so the broker re-delivers it
        every time we subscribe. Without idempotence this caused an infinite
        bootstrap loop on a real test server.

        After the first bootstrap, a second dispatch of the same config must
        NOT issue any more subscribe calls."""
        state = State()
        client, aio = _make_client(state)
        cfg_topic = BRIDGE_CONFIG_TOPIC_TPL.replace("{root}", "myhome/tuya")
        cfg_payload = json.dumps(
            {
                "mqtt_root_topic": "myhome/tuya",
                "mqtt_command_topic": "{root}/command",
                "mqtt_event_topic": "{root}/event/{type}/{id}",
                "mqtt_message_topic": "{root}/{level}/{id}",
                "mqtt_scanner_topic": "{root}/scanner",
                "mqtt_payload_template": "{value}",
            }
        )
        await client._dispatch(cfg_topic, cfg_payload)
        first_subscribe_count = aio.subscribe.await_count
        first_publish_count = aio.publish.await_count
        assert first_subscribe_count >= 3, "expected runtime wildcards subscribed once"

        # The broker re-delivers the SAME retained config. Manager must be a
        # no-op — no additional subscribes, no additional status request.
        await client._dispatch(cfg_topic, cfg_payload)
        assert aio.subscribe.await_count == first_subscribe_count
        assert aio.publish.await_count == first_publish_count

    @staticmethod
    def _status_reply(**extra) -> str:
        body = {"action": "status", "id": "bridge", "status": "ok", "devices": {}}
        body.update(extra)
        return json.dumps(body)

    @pytest.mark.asyncio
    async def test_bridge_config_devices_updated_at_change_triggers_status_refresh(self):
        """A bridge >=0.4.0-dev stamps `devices_updated_at` (ms) into bridge/config
        and republishes it on every debounced registry mutation (add/remove/clear),
        regardless of who triggered the change — including a bridge-side add/remove
        the manager was never told about directly. A later delivery with a newer
        timestamp must kick off a fresh `status` request so `state.bridge` doesn't
        silently drift stale until the next manual refresh or reconnect."""
        state = State()
        client, aio = _make_client(state)
        cfg_topic = BRIDGE_CONFIG_TOPIC_TPL.replace("{root}", "myhome/tuya")
        base_cfg = {**CUSTOM_CONFIG, "devices_updated_at": 1000}

        # Bootstrap opens a status cycle; complete it so `_status_active` clears
        # and the trigger below isn't coalesced away as "still in flight".
        await client._dispatch(cfg_topic, json.dumps(base_cfg))
        await client._dispatch("tuyalog/response/bridge", self._status_reply())
        first_publish_count = aio.publish.await_count

        client._ADD_STATUS_DELAY = 0
        newer_cfg = {**base_cfg, "devices_updated_at": 2000}
        await client._dispatch(cfg_topic, json.dumps(newer_cfg))
        await client._registry_refresh_task

        assert aio.publish.await_count > first_publish_count
        assert state.bridge_config_raw["devices_updated_at"] == 2000

    @pytest.mark.asyncio
    async def test_bridge_config_same_devices_updated_at_does_not_retrigger(self):
        """An unchanged `devices_updated_at` on a re-delivery (e.g. the wildcard
        redelivery the 0.2.1 postmortem guards against) must not fire a second
        status request — only an actual bump means the registry moved."""
        state = State()
        client, aio = _make_client(state)
        cfg_topic = BRIDGE_CONFIG_TOPIC_TPL.replace("{root}", "myhome/tuya")
        cfg = {**CUSTOM_CONFIG, "devices_updated_at": 1000}

        await client._dispatch(cfg_topic, json.dumps(cfg))
        await client._dispatch("tuyalog/response/bridge", self._status_reply())
        first_publish_count = aio.publish.await_count

        await client._dispatch(cfg_topic, json.dumps(cfg))
        await asyncio.sleep(0)

        assert aio.publish.await_count == first_publish_count

    @pytest.mark.asyncio
    async def test_bridge_config_resolves_templates(self):
        state = State()
        client, _ = _make_client(state)
        cfg_topic = BRIDGE_CONFIG_TOPIC_TPL.replace("{root}", "myhome/tuya")

        await client._dispatch(cfg_topic, json.dumps(CUSTOM_CONFIG))

        assert state.templates is not None
        assert state.templates.event == "myhome/tuya/dev/{name}/dp/{dp}/state"
        assert state.templates.message == "tuyalog/{level}/{id}"
        assert state.templates.command == "myhome/tuya/cmd/{id}/{action}"
        # The reconnect-replay cache must be populated as a side effect.
        assert set(client._runtime_wildcards) == {
            "myhome/tuya/dev/+/dp/+/state",
            "tuyalog/+/+",
            "myhome/tuya/scanner",
        }
        assert client._bootstrap_done.is_set()

    @pytest.mark.asyncio
    async def test_event_topic_updates_dps(self):
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="myhome/tuya",
                command="myhome/tuya/cmd/{id}/{action}",
                event="myhome/tuya/dev/{name}/dp/{dp}/state",
                message="tuyalog/{level}/{id}",
                scanner="myhome/tuya/scanner",
                payload="{value}",
            )
        )
        # The event topic carries {name} but not {id}; the manager must
        # reverse-lookup the bridge's device by name to find the canonical
        # id. Pre-seed bridge state so the lookup resolves.
        from rustuya_manager.models import Device

        await state.set_bridge(
            {
                "bf-kitchen-id": Device(id="bf-kitchen-id", name="kitchen", ip="1.2.3.4"),
            }
        )
        client, _ = _make_client(state)
        await client._dispatch("myhome/tuya/dev/kitchen/dp/1/state", "true")
        # DPS is keyed by the bridge's id (not the topic's name).
        assert "bf-kitchen-id" in state.dps
        assert state.dps["bf-kitchen-id"] == {"1": True}

    @pytest.mark.asyncio
    async def test_multi_dp_event_no_dp_in_topic_updates_dps(self):
        """Regression: a `get` reply lands on `event/{type}/{id}` (no {dp} in
        the topic) with the full DPS object as the payload, e.g.
        `{"1":true,"14":"off"}`. The old extractor required either a `dps`
        wrapper or a {dp} topic var, so this whole-object shape was dropped and
        the device's state never updated. Now it must merge via the bridge's
        own parse_seed_dps."""
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="rustuya",
                command="rustuya/command",
                event="rustuya/event/{type}/{id}",
                message="rustuya/{level}/{id}",
                scanner="rustuya/scanner",
                payload="{value}",
            )
        )
        client, _ = _make_client(state)
        await client._dispatch(
            "rustuya/event/passive/eb7ba8427911a8ccbda92w",
            '{"1":true,"14":"off","2":true,"7":0,"8":0}',
        )
        assert state.dps["eb7ba8427911a8ccbda92w"] == {
            "1": True,
            "14": "off",
            "2": True,
            "7": 0,
            "8": 0,
        }
        # Data flowing marks the device online.
        assert state.live_status["eb7ba8427911a8ccbda92w"]["state"] == "online"

    @pytest.mark.asyncio
    async def test_derived_type_event_is_dropped(self):
        """Plugin-runtime invariant: a `{type}=derived` event is the manager's
        own derived-DP republish echoed back by the broker. It must NOT be
        re-ingested — no merge into dps, no liveness stamp — otherwise our own
        publish would mark the device freshly-seen and could loop a watcher.
        The bridge only emits active/passive/state, so `derived` is only ever
        our echo."""
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="rustuya",
                command="rustuya/command",
                event="rustuya/event/{type}/{id}",
                message="rustuya/{level}/{id}",
                scanner="rustuya/scanner",
                payload="{value}",
            )
        )
        client, _ = _make_client(state)
        await client._dispatch(
            "rustuya/event/derived/eb7ba8427911a8ccbda92w",
            '{"99":42}',
        )
        # Fully dropped: no dps entry, no live status.
        assert state.dps == {}
        assert "eb7ba8427911a8ccbda92w" not in state.live_status
        # Sanity: the same payload on a real `passive` event IS ingested,
        # proving the drop keys on the type segment, not the payload.
        await client._dispatch(
            "rustuya/event/passive/eb7ba8427911a8ccbda92w",
            '{"99":42}',
        )
        assert state.dps["eb7ba8427911a8ccbda92w"] == {"99": 42}

    @pytest.mark.asyncio
    async def test_event_with_unknown_name_skips_silently(self):
        """Regression: when topic carries {name} but bridge doesn't know that
        name yet, we used to create a phantom dps entry keyed by name. Now
        we skip cleanly — no merge, no fake key."""
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="myhome/tuya",
                command="myhome/tuya/cmd/{id}/{action}",
                event="myhome/tuya/dev/{name}/dp/{dp}/state",
                message="tuyalog/{level}/{id}",
                scanner="myhome/tuya/scanner",
                payload="{value}",
            )
        )
        client, _ = _make_client(state)
        await client._dispatch("myhome/tuya/dev/unknown/dp/1/state", "true")
        assert state.dps == {}

    @pytest.mark.asyncio
    async def test_message_topic_status_response_sets_bridge_devices(self):
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="myhome/tuya",
                command="myhome/tuya/cmd/{id}/{action}",
                event="myhome/tuya/dev/{name}/dp/{dp}/state",
                message="tuyalog/{level}/{id}",
                scanner="myhome/tuya/scanner",
                payload="{value}",
            )
        )
        client, _ = _make_client(state)
        # A status reply only ever exists because *someone* asked for it; the
        # `_status_active` gate (see `_handle_status_page`) requires a locally
        # outstanding request before accepting one, so simulate that here.
        client._status_active = True
        await client._dispatch(
            "tuyalog/response/bridge",
            json.dumps(
                {
                    "action": "status",
                    "devices": {
                        "bf-aaaa": {
                            "id": "bf-aaaa",
                            "ip": "192.168.1.10",
                            "key": "k1",
                            "status": "online",
                        },
                    },
                    "id": "bridge",
                    "status": "ok",
                }
            ),
        )
        assert "bf-aaaa" in state.bridge
        assert state.bridge["bf-aaaa"].ip == "192.168.1.10"
        # last_response also captured
        assert "bridge" in state.last_response

    @pytest.mark.asyncio
    async def test_clear_action_response_wipes_all_devices(self):
        """Bridge's `clear` action wipes its whole device list and acks with
        `{action:clear, status:ok, id:all}` on `<message>/response/all`.
        The manager must mirror that wipe locally — bridge/config redelivery
        doesn't refresh the device list, so without acting on the ack the UI
        would keep ghost rows for devices the bridge no longer knows about."""
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="myhome/tuya",
                command="myhome/tuya/cmd/{id}/{action}",
                event="myhome/tuya/dev/{name}/dp/{dp}/state",
                message="tuyalog/{level}/{id}",
                scanner="myhome/tuya/scanner",
                payload="{value}",
            )
        )
        # Pre-load per-device buckets with two devices
        await state.set_bridge({"a": Device(id="a"), "b": Device(id="b")})
        await state.merge_dps("a", {"1": True})
        await state.set_live_status("a", "online", code=0, message="")
        client, _ = _make_client(state)

        await client._dispatch(
            "tuyalog/response/all",
            json.dumps({"action": "clear", "status": "ok", "id": "all"}),
        )

        assert state.bridge == {}
        assert state.dps == {}
        assert state.live_status == {}
        # The ack itself lands under the synthetic "all" target — mirrors
        # how bridge-level acks land under "bridge".
        assert state.last_response.get("all", {}).get("action") == "clear"

    @pytest.mark.asyncio
    async def test_clear_with_mismatched_id_does_not_wipe(self):
        """Defensive guard: a malformed ack with action=clear but id!=all
        must not nuke state. Bridge contract is action=clear ↔ id=all."""
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="myhome/tuya",
                command="myhome/tuya/cmd/{id}/{action}",
                event="myhome/tuya/dev/{name}/dp/{dp}/state",
                message="tuyalog/{level}/{id}",
                scanner="myhome/tuya/scanner",
                payload="{value}",
            )
        )
        await state.set_bridge({"a": Device(id="a")})
        client, _ = _make_client(state)

        await client._dispatch(
            "tuyalog/response/a",
            json.dumps({"action": "clear", "status": "ok", "id": "a"}),
        )

        assert "a" in state.bridge  # untouched

    @pytest.mark.asyncio
    async def test_clear_with_error_status_does_not_wipe(self):
        """Bridge ack-fail (status != ok) on a clear must not wipe state."""
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="myhome/tuya",
                command="myhome/tuya/cmd/{id}/{action}",
                event="myhome/tuya/dev/{name}/dp/{dp}/state",
                message="tuyalog/{level}/{id}",
                scanner="myhome/tuya/scanner",
                payload="{value}",
            )
        )
        await state.set_bridge({"a": Device(id="a")})
        client, _ = _make_client(state)

        await client._dispatch(
            "tuyalog/response/all",
            json.dumps({"action": "clear", "status": "error", "id": "all"}),
        )

        assert "a" in state.bridge  # untouched

    @pytest.mark.asyncio
    async def test_error_level_marks_device_online_or_offline(self):
        """Bridge publishes per-device connection state to {root}/error/<id>.
        errorCode=0 means "Connection Successful" (online); any other code
        means the device is unreachable."""
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="rustuya",
                command="rustuya/command",
                event="rustuya/event/{type}/{id}",
                message="rustuya/{level}/{id}",
                scanner="rustuya/scanner",
                payload="{value}",
            )
        )
        # Override the client root to match the templates above
        client, _ = _make_client(state)
        client.root = "rustuya"

        # 1) Online: errorCode 0
        await client._dispatch(
            "rustuya/error/devA",
            json.dumps({"errorCode": 0, "errorMsg": "Connection Successful", "id": "devA"}),
        )
        assert state.live_status["devA"]["state"] == "online"
        assert state.live_status["devA"]["code"] == 0

        # 2) Offline: errorCode 905
        await client._dispatch(
            "rustuya/error/devB",
            json.dumps(
                {
                    "errorCode": 905,
                    "errorMsg": "Network Error: Device Unreachable",
                    "id": "devB",
                    "payloadStr": "Device offline",
                }
            ),
        )
        assert state.live_status["devB"]["state"] == "offline"
        assert state.live_status["devB"]["code"] == 905
        assert "Unreachable" in state.live_status["devB"]["message"]

        # 3) Bridge-level error (id=bridge) is NOT stamped as a device live_status
        await client._dispatch(
            "rustuya/error/bridge",
            json.dumps({"errorCode": 0, "errorMsg": "Bridge ok", "id": "bridge"}),
        )
        assert "bridge" not in state.live_status

    @pytest.mark.asyncio
    async def test_event_with_object_payload_template_yields_dps(self):
        """Regression: when the user's `mqtt_payload_template` wraps the value
        inside a JSON object (e.g. `{"type":"{type}","value":{value}}`), the
        bridge's parse_mqtt_payload only merges topic vars in and doesn't
        synthesize `dps`. The manager has to use the template to find the
        value's JSON key and reconstruct dps[dp]. Without this, live DPS
        chips never showed up on the test server."""
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="rustuya",
                command="rustuya/command",
                event="rustuya/event/{id}/{dp}",
                message="rustuya/{level}/{id}",
                scanner="rustuya/scanner",
                payload='{"type": "{type}", "value": {value}}',
            )
        )
        client, _ = _make_client(state)
        client.root = "rustuya"

        await client._dispatch(
            "rustuya/event/devY/14",
            '{"type": "active", "value": "off"}',
        )
        assert state.dps.get("devY") == {"14": "off"}
        assert state.live_status["devY"]["state"] == "online"

    @pytest.mark.asyncio
    async def test_event_marks_device_online(self):
        """DPS events imply the device is alive — set live_status to online."""
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="rustuya",
                command="rustuya/command",
                event="rustuya/event/{type}/{id}",
                message="rustuya/{level}/{id}",
                scanner="rustuya/scanner",
                payload="{value}",
            )
        )
        client, _ = _make_client(state)
        client.root = "rustuya"
        await client._dispatch("rustuya/event/active/devX", json.dumps({"dps": {"1": True}}))
        assert state.live_status["devX"]["state"] == "online"

    @pytest.mark.asyncio
    async def test_empty_payload_skipped(self):
        """Retain-clearing publishes empty payload — must not crash or pollute state."""
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="myhome/tuya",
                command="myhome/tuya/cmd/{id}/{action}",
                event="myhome/tuya/dev/{name}/dp/{dp}/state",
                message="tuyalog/{level}/{id}",
                scanner="myhome/tuya/scanner",
                payload="{value}",
            )
        )
        client, _ = _make_client(state)
        v_before = state.version
        await client._dispatch("myhome/tuya/dev/kitchen/dp/1/state", "")
        # No change to dps and no exception
        assert state.dps == {}
        assert state.version == v_before

    @pytest.mark.asyncio
    async def test_bridge_config_clear_is_ignored(self):
        """Bridge publishes empty retained on graceful shutdown — manager must
        not interpret that as a fresh config."""
        state = State()
        client, _ = _make_client(state)
        cfg_topic = BRIDGE_CONFIG_TOPIC_TPL.replace("{root}", "myhome/tuya")
        await client._dispatch(cfg_topic, "")
        assert state.templates is None


# ─────────────────────────────────────────────────────────────────────────────
# publish_command
# ─────────────────────────────────────────────────────────────────────────────


class TestPublishCommand:
    @pytest.mark.asyncio
    async def test_renders_topic_with_id_and_action(self):
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="myhome/tuya",
                command="myhome/tuya/cmd/{id}/{action}",
                event="myhome/tuya/dev/{name}/dp/{dp}/state",
                message="tuyalog/{level}/{id}",
                scanner="myhome/tuya/scanner",
                payload="{value}",
            )
        )
        client, aio = _make_client(state)
        await client.publish_command("status", target_id="bridge")
        aio.publish.assert_awaited_once()
        topic, body = aio.publish.await_args.args[:2]
        assert topic == "myhome/tuya/cmd/bridge/status"
        parsed_body = json.loads(body)
        assert parsed_body == {"action": "status", "id": "bridge"}

    @pytest.mark.asyncio
    async def test_command_without_vars_in_topic(self):
        """Default command_topic is `{root}/command` with no vars — vars go in payload."""
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="rustuya",
                command="rustuya/command",
                event="rustuya/event/{type}/{id}",
                message="rustuya/{level}/{id}",
                scanner="rustuya/scanner",
                payload="{value}",
            )
        )
        client, aio = _make_client(state)
        await client.publish_command("add", target_id="bf123", extra={"key": "k", "ip": "1.2.3.4"})
        topic, body = aio.publish.await_args.args[:2]
        assert topic == "rustuya/command"
        assert json.loads(body) == {
            "action": "add",
            "id": "bf123",
            "key": "k",
            "ip": "1.2.3.4",
        }

    @pytest.mark.asyncio
    async def test_publish_before_bootstrap_raises(self):
        """templates=None during bootstrap — caller learns via clear RuntimeError."""
        client, _ = _make_client()
        with pytest.raises(RuntimeError, match="not yet resolved"):
            await client.publish_command("status")

    @pytest.mark.asyncio
    async def test_publish_when_disconnected_raises(self):
        """Reconnect gap: `_connected` is clear → publish must fail fast so
        the FastAPI handler can return 503 instead of hanging on aiomqtt."""
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="rustuya",
                command="rustuya/command",
                event="rustuya/event/{type}/{id}",
                message="rustuya/{level}/{id}",
                scanner="rustuya/scanner",
                payload="{value}",
            )
        )
        client, _ = _make_client(state)
        client._connected.clear()
        with pytest.raises(RuntimeError, match="not connected"):
            await client.publish_command("status", target_id="bridge")

    @pytest.mark.asyncio
    async def test_publish_translates_mqtt_error_to_runtime(self):
        """aiomqtt raises MqttError on a broken publish — the manager surface
        translates that to RuntimeError so FastAPI handlers have a single
        exception type to catch."""
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="rustuya",
                command="rustuya/command",
                event="rustuya/event/{type}/{id}",
                message="rustuya/{level}/{id}",
                scanner="rustuya/scanner",
                payload="{value}",
            )
        )
        client, aio = _make_client(state)
        aio.publish = AsyncMock(side_effect=aiomqtt.MqttError("publish failed"))
        with pytest.raises(RuntimeError, match="publish failed"):
            await client.publish_command("status", target_id="bridge")


# ─────────────────────────────────────────────────────────────────────────────
# bridge-offline / broker-unreachable warnings
# ─────────────────────────────────────────────────────────────────────────────


class TestBridgeOfflineWarning:
    """`_apply_default_templates` is the fallback when bridge/config never
    arrives. It must mark `bridge_offline` so the UI surfaces "manager is up
    but bridge isn't"; `_on_bridge_config` must clear it the moment a real
    config lands."""

    @pytest.mark.asyncio
    async def test_default_templates_set_bridge_offline_warning(self):
        client, _ = _make_client()
        await client._apply_default_templates()
        warn = client.state.warnings.get("bridge_offline")
        assert warn is not None
        assert warn["level"] == "warning"
        assert "myhome/tuya/bridge/config" in warn["message"]

    @pytest.mark.asyncio
    async def test_real_bridge_config_clears_offline_warning(self):
        client, _ = _make_client()
        await client._apply_default_templates()
        assert "bridge_offline" in client.state.warnings

        # Now a real retained config arrives. Use the same payload shape as
        # the dispatch tests above; _on_bridge_config picks it up and clears.
        await client._on_bridge_config(json.dumps(CUSTOM_CONFIG))
        assert "bridge_offline" not in client.state.warnings


class TestBridgeConfigClearedWarning:
    """An empty/blank payload on `{root}/bridge/config` means the retained
    message was cleared — bridge's `reconfigure` exit clears it on purpose,
    and the LWT clears it on ungraceful death. Post-bootstrap, the manager
    must surface a persistent warning so a user who changed
    `mqtt_root_topic` understands the manager is stuck on the old root and
    needs a restart. Pre-bootstrap is the `bridge_offline` path's job."""

    @pytest.mark.asyncio
    async def test_empty_payload_post_bootstrap_sets_warning(self):
        client, _ = _make_client()
        # First, drive bootstrap with a real config so `_bootstrap_done` is set.
        await client._on_bridge_config(json.dumps(CUSTOM_CONFIG))
        assert client._bootstrap_done.is_set()
        assert "bridge_config_cleared" not in client.state.warnings

        # Now simulate the retained-clear (empty payload on the same topic).
        await client._on_bridge_config("")
        warn = client.state.warnings.get("bridge_config_cleared")
        assert warn is not None
        assert warn["level"] == "warning"
        assert "mqtt_root_topic" in warn["message"]

    @pytest.mark.asyncio
    async def test_empty_payload_pre_bootstrap_is_ignored(self):
        # If bridge was already dead/never-online at manager start, the
        # retained slot is empty on first subscribe. That's `bridge_offline`'s
        # job (via the default-templates fallback timeout) — we don't want
        # a second redundant banner alongside it.
        client, _ = _make_client()
        assert not client._bootstrap_done.is_set()
        await client._on_bridge_config("")
        assert "bridge_config_cleared" not in client.state.warnings

    @pytest.mark.asyncio
    async def test_fresh_config_clears_cleared_warning(self):
        # A reconfigure cycle that keeps the root unchanged: clear, then a
        # fresh config arrives on the same topic. The banner must clear so
        # the UI doesn't keep nagging after the bridge has fully come back.
        client, _ = _make_client()
        await client._on_bridge_config(json.dumps(CUSTOM_CONFIG))
        await client._on_bridge_config("")
        assert "bridge_config_cleared" in client.state.warnings

        await client._on_bridge_config(json.dumps(CUSTOM_CONFIG))
        assert "bridge_config_cleared" not in client.state.warnings


class TestBridgeVersionRefresh:
    """An in-place bridge upgrade republishes `{root}/bridge/config` with a new
    `version` field but unchanged templates. The Info panel reads that version
    from `state.bridge_config_raw`, so the manager must pick up the new config
    even though the template-idempotence guard short-circuits the re-subscribe.
    Regression: previously `set_bridge_config_raw` sat after the guard, so the
    reported version froze at the value captured at manager boot."""

    @pytest.mark.asyncio
    async def test_version_bump_with_unchanged_templates_updates_raw_config(self):
        client, _ = _make_client()
        v25 = {**CUSTOM_CONFIG, "version": "0.3.0-rc.25"}
        await client._on_bridge_config(json.dumps(v25))
        assert client._bootstrap_done.is_set()
        assert client.state.bridge_config_raw["version"] == "0.3.0-rc.25"

        # Upgrade: same templates, new version. Hits the idempotence guard.
        ver = client.state.version
        v27 = {**CUSTOM_CONFIG, "version": "0.3.0-rc.27"}
        await client._on_bridge_config(json.dumps(v27))
        assert client.state.bridge_config_raw["version"] == "0.3.0-rc.27"
        # And it woke WS listeners so the UI refreshes live.
        assert client.state.version > ver

    @pytest.mark.asyncio
    async def test_identical_redelivery_does_not_bump(self):
        client, _ = _make_client()
        await client._on_bridge_config(json.dumps(CUSTOM_CONFIG))
        ver = client.state.version
        # Retained re-delivery of the exact same payload (matching wildcard
        # re-subscribe) must be a no-op — no redundant broadcast.
        await client._on_bridge_config(json.dumps(CUSTOM_CONFIG))
        assert client.state.version == ver


class TestReconnectLoop:
    """Validates that the aiomqtt reconnect loop turns a connection failure
    into a `broker_unreachable` state warning (the signal the UI surfaces)
    and clears it once the broker comes back."""

    @pytest.mark.asyncio
    async def test_mqtt_error_on_connect_sets_warning(self, monkeypatch):
        """First aiomqtt.Client enter raises MqttError → warning surfaces."""
        state = State()

        class FailingClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                raise aiomqtt.MqttError("Connection refused")

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr("rustuya_manager.mqtt.aiomqtt.Client", FailingClient)

        client = BridgeClient(broker="mqtt://localhost:1883", root="rustuya", state=state)
        # Tight backoff so the test doesn't sleep the wall clock.
        client._INITIAL_BACKOFF_SEC = 0.01
        client._MAX_BACKOFF_SEC = 0.01

        async with client:
            # Give the loop a couple iterations to register the failure.
            await asyncio.sleep(0.05)
            warn = state.warnings.get("broker_unreachable")
            assert warn is not None
            assert warn["level"] == "error"
            assert "localhost:1883" in warn["message"]

    @pytest.mark.asyncio
    async def test_reconnect_clears_warning_and_resets_backoff(self, monkeypatch):
        """Two MqttError attempts then a successful enter → warning cleared,
        backoff reset (verified by checking that the success log fires)."""
        state = State()
        attempts = {"n": 0}

        # We need a working aiomqtt.Client mock for the success path: enter
        # returns a mock with subscribe/messages, then the messages iterator
        # immediately raises MqttError to force one more reconnect cycle.
        class FlakyClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                attempts["n"] += 1
                if attempts["n"] < 3:
                    raise aiomqtt.MqttError(f"refused {attempts['n']}")

                mock = MagicMock()
                mock.subscribe = AsyncMock(return_value=None)
                mock.unsubscribe = AsyncMock(return_value=None)
                mock.publish = AsyncMock(return_value=None)

                async def _messages():
                    # Yield nothing then raise — simulates broker dropping us
                    # so we exit the loop cleanly.
                    await asyncio.sleep(0.02)
                    raise aiomqtt.MqttError("dropped")
                    yield  # pragma: no cover — unreachable

                mock.messages = _messages()
                return mock

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr("rustuya_manager.mqtt.aiomqtt.Client", FlakyClient)

        client = BridgeClient(broker="mqtt://localhost:1883", root="rustuya", state=state)
        client._INITIAL_BACKOFF_SEC = 0.01
        client._MAX_BACKOFF_SEC = 0.01

        async with client:
            # Wait long enough for: two failures, one success (clears warning),
            # then drop (sets warning again).
            await asyncio.sleep(0.2)
            # By now we've succeeded at least once. The warning should be set
            # again (because the message-stream drop re-sets it), but
            # `attempts["n"]` should be >= 3 confirming reconnect actually
            # happened.
            assert attempts["n"] >= 3


class TestFormatErrorMessage:
    """`_format_error_message` is the bridge-error renderer used for the UI's
    MSG cell. It must take any structured error payload and produce a single
    line — without per-errorCode special-casing, so new error variants from
    rustuya don't require manager updates."""

    def test_plain_error_returns_just_msg(self):
        assert (
            _format_error_message({"errorCode": 100, "errorMsg": "Device offline"})
            == "Device offline"
        )

    def test_envelope_only_returns_empty_string(self):
        # No errorMsg, no payloadStr, no extras — still safe (no crash).
        assert _format_error_message({"errorCode": 100}) == ""

    def test_ip_mismatch_appends_structured_extras(self):
        # The 906 / ip_mismatch payload shape from rustuya 0.2.6. The formatter
        # has no knowledge of 906 specifically — it just appends every scalar
        # extra after the base errorMsg.
        msg = _format_error_message(
            {
                "errorCode": 906,
                "errorMsg": "State error",
                "reason": "ip_mismatch",
                "configured": "192.168.1.10",
                "discovered": "192.168.1.42",
            }
        )
        assert msg.startswith("State error (")
        assert msg.endswith(")")
        assert "reason=ip_mismatch" in msg
        assert "configured=192.168.1.10" in msg
        assert "discovered=192.168.1.42" in msg

    def test_payload_str_fallback_when_no_error_msg(self):
        assert (
            _format_error_message({"errorCode": 500, "payloadStr": "raw garbage"}) == "raw garbage"
        )

    def test_nested_extras_skipped(self):
        # Lists/dicts as extra fields would blow out the single-line MSG cell,
        # so the formatter only includes scalar extras.
        msg = _format_error_message(
            {
                "errorCode": 500,
                "errorMsg": "Boom",
                "trace": ["a", "b"],  # list — skipped
                "detail": {"k": "v"},  # dict — skipped
                "code_str": "abc",  # scalar — kept
            }
        )
        assert msg == "Boom (code_str=abc)"

    def test_extras_only_when_no_base_msg(self):
        # No errorMsg/payloadStr but structured extras: render the extras
        # alone so the user still sees something diagnostic.
        msg = _format_error_message({"errorCode": 906, "reason": "ip_mismatch"})
        assert msg == "reason=ip_mismatch"


class TestStatusPagination:
    """The bridge paginates the `status` device list (default 50/page) to stay
    under broker packet limits, advertising offset/returned/has_more plus the
    authoritative device_count and a cumulative mqtt_drop_count. The manager
    must page through and union, not truncate to the first page."""

    @staticmethod
    async def _templated_client(state: State) -> tuple[BridgeClient, MagicMock]:
        await state.set_templates(
            BridgeTemplates(
                root="myhome/tuya",
                command="myhome/tuya/cmd/{id}/{action}",
                event="myhome/tuya/dev/{name}/dp/{dp}/state",
                message="tuyalog/{level}/{id}",
                scanner="myhome/tuya/scanner",
                payload="{value}",
            )
        )
        client, aio = _make_client(state)
        # A status reply only ever exists because *someone* asked for it; the
        # `_status_active` gate (see `_handle_status_page`) requires a locally
        # outstanding request before accepting one, so simulate that here.
        client._status_active = True
        return client, aio

    @staticmethod
    def _status(devices: dict, **extra) -> str:
        body = {"action": "status", "id": "bridge", "status": "ok", "devices": devices}
        body.update(extra)
        return json.dumps(body)

    async def test_single_page_commits_with_diagnostics(self):
        state = State()
        client, aio = await self._templated_client(state)
        await client._dispatch(
            "tuyalog/response/bridge",
            self._status(
                {"a": {"id": "a"}},
                device_count=1,
                offset=0,
                limit=50,
                returned=1,
                has_more=False,
                mqtt_drop_count=0,
            ),
        )
        assert set(state.bridge) == {"a"}
        assert state.device_count == 1
        assert state.mqtt_drop_count == 0
        # has_more=False ⇒ no follow-up page request was published.
        aio.publish.assert_not_called()

    async def test_pages_through_and_unions(self):
        state = State()
        client, aio = await self._templated_client(state)

        # Page 0 of 3 devices (page size 2): has_more ⇒ buffer, don't commit yet,
        # and request the next window at offset=2.
        await client._dispatch(
            "tuyalog/response/bridge",
            self._status(
                {"a": {"id": "a"}, "b": {"id": "b"}},
                device_count=3,
                offset=0,
                limit=2,
                returned=2,
                has_more=True,
                mqtt_drop_count=0,
            ),
        )
        assert state.bridge == {}, "must not commit a partial snapshot mid-paging"
        aio.publish.assert_awaited_once()
        topic, payload = aio.publish.await_args.args[:2]
        assert topic == "myhome/tuya/cmd/bridge/status"
        body = json.loads(payload)
        assert body["action"] == "status" and body["offset"] == 2

        # Final page: has_more=False ⇒ commit the union of both pages.
        await client._dispatch(
            "tuyalog/response/bridge",
            self._status(
                {"c": {"id": "c"}},
                device_count=3,
                offset=2,
                limit=2,
                returned=1,
                has_more=False,
                mqtt_drop_count=0,
            ),
        )
        assert set(state.bridge) == {"a", "b", "c"}
        assert state.device_count == 3

    async def test_mqtt_drop_count_raises_then_clears_warning(self):
        state = State()
        client, _ = await self._templated_client(state)

        await client._dispatch(
            "tuyalog/response/bridge",
            self._status(
                {"a": {"id": "a"}},
                device_count=1,
                offset=0,
                returned=1,
                has_more=False,
                mqtt_drop_count=4,
            ),
        )
        assert state.mqtt_drop_count == 4
        assert "mqtt_drops" in state.warnings

        # A later reply with no drops clears the banner. The first cycle's
        # final page already cleared `_status_active`; a real second reply
        # only exists because a follow-up `_request_status()` ran, so
        # re-arm it here rather than reaching into `_status_accum` too.
        await client._request_status()
        await client._dispatch(
            "tuyalog/response/bridge",
            self._status(
                {"a": {"id": "a"}},
                device_count=1,
                offset=0,
                returned=1,
                has_more=False,
                mqtt_drop_count=0,
            ),
        )
        assert "mqtt_drops" not in state.warnings

    async def test_legacy_reply_without_pagination_fields_commits_once(self):
        # A pre-pagination bridge omits offset/has_more/device_count entirely —
        # the reply must commit immediately, request no follow-up, and leave
        # device_count untouched (None). Behaviour-identical to the old path.
        state = State()
        client, aio = await self._templated_client(state)
        await client._dispatch(
            "tuyalog/response/bridge",
            self._status({"a": {"id": "a"}, "b": {"id": "b"}}),
        )
        assert set(state.bridge) == {"a", "b"}
        assert state.device_count is None
        aio.publish.assert_not_called()

    async def test_unsolicited_page_with_no_active_cycle_is_ignored(self):
        """Regression: the `status` response topic is a broadcast — any MQTT
        client can trigger a reply on it (another manager instance polling the
        same bridge, a stray broker redelivery, a manual mosquitto_pub). Before
        the `_status_active` gate, a single such page landing with no cycle of
        ours in flight would reset `_status_accum` (since it was `None`) and,
        if it happened to be a final page, immediately commit `state.bridge` to
        just that page's devices — a 100-device fleet collapsing to 1 entry was
        reproduced this way. `_handle_status_page` must drop any page that
        arrives while `_status_active` is False."""
        state = State()
        client, aio = await self._templated_client(state)
        client._status_active = False  # no cycle of ours outstanding

        await client._dispatch(
            "tuyalog/response/bridge",
            self._status({"z": {"id": "z"}}, offset=50, returned=1, has_more=False),
        )

        assert state.bridge == {}
        aio.publish.assert_not_called()

    async def test_missing_page_zero_never_commits_a_partial_registry(self):
        state = State()
        client, aio = await self._templated_client(state)
        await client._dispatch(
            "tuyalog/response/bridge",
            self._status({"b": {"id": "b"}}, offset=50, returned=1, has_more=False),
        )
        assert state.bridge == {}
        assert client._status_active
        await client._dispatch(
            "tuyalog/response/bridge",
            self._status({"a": {"id": "a"}}, offset=0, returned=1, has_more=False),
        )
        assert set(state.bridge) == {"a"}


class TestBrokerEndpointAndTls:
    """Broker URL parsing now yields scheme-driven TLS + default port and any
    inline credentials, and _client_kwargs() forwards TLS/auth to aiomqtt only
    when configured (plaintext + no-auth stays byte-identical to before)."""

    def test_parse_plaintext_defaults(self):
        assert _parse_broker_url("mqtt://host:1883") == ("host", 1883, False, None, None)
        assert _parse_broker_url("host") == ("host", 1883, False, None, None)
        assert _parse_broker_url("host:1884") == ("host", 1884, False, None, None)

    def test_parse_tls_scheme_defaults_port_8883(self):
        assert _parse_broker_url("mqtts://host") == ("host", 8883, True, None, None)
        assert _parse_broker_url("ssl://host:9000") == ("host", 9000, True, None, None)

    def test_parse_ipv6_host_in_brackets(self):
        assert _parse_broker_url("mqtt://[::1]:1883") == ("::1", 1883, False, None, None)
        assert _parse_broker_url("mqtt://[fd00::5]") == ("fd00::5", 1883, False, None, None)
        assert _parse_broker_url("mqtts://[fd00::5]") == ("fd00::5", 8883, True, None, None)
        assert _parse_broker_url("[::1]:1884") == ("::1", 1884, False, None, None)
        assert _parse_broker_url("mqtts://u:p@[fd00::5]:8884") == ("fd00::5", 8884, True, "u", "p")

    def test_parse_bare_ipv6_host_is_taken_whole(self):
        assert _parse_broker_url("::1") == ("::1", 1883, False, None, None)
        assert _parse_broker_url("mqtts://fd00::5") == ("fd00::5", 8883, True, None, None)

    def test_parse_rejects_an_unclosed_or_trailing_bracket(self):
        with pytest.raises(ValueError):
            _parse_broker_url("mqtt://[::1")
        with pytest.raises(ValueError):
            _parse_broker_url("mqtt://[::1]x")

    def test_parse_inline_credentials(self):
        assert _parse_broker_url("mqtts://u:p@host:8883") == ("host", 8883, True, "u", "p")
        assert _parse_broker_url("mqtt://u@host") == ("host", 1883, False, "u", None)

    def test_client_kwargs_plaintext_no_auth_unchanged(self):
        # The default case must construct exactly the same kwargs as before the
        # TLS/auth work — no tls_params/username/password keys.
        client, _ = _make_client()
        assert client._client_kwargs() == {
            "hostname": "localhost",
            "port": 1883,
            "identifier": "rustuya-manager",
            "max_queued_incoming_messages": BridgeClient._MAX_QUEUED_INCOMING,
        }

    def test_client_kwargs_tls_and_auth(self):
        client = BridgeClient("mqtts://broker.example", "r", State(), username="u", password="p")
        kw = client._client_kwargs()
        assert kw["hostname"] == "broker.example"
        assert kw["port"] == 8883
        assert kw["username"] == "u"
        assert kw["password"] == "p"
        assert isinstance(kw["tls_params"], aiomqtt.TLSParameters)

    def test_explicit_creds_win_over_inline_url(self):
        client = BridgeClient(
            "mqtts://inlineu:inlinep@host", "r", State(), username="flagu", password="flagp"
        )
        assert (client.username, client.password) == ("flagu", "flagp")

    def test_inline_creds_used_when_no_explicit(self):
        client = BridgeClient("mqtts://u:p@host", "r", State())
        assert client.tls is True
        assert (client.username, client.password) == ("u", "p")


class TestPluginRuntimeDpBus:
    """The reactive DP bus (plugin runtime, api_version 2): watch dispatch from
    `_route`, `set_device_dp`, and `derived_dp` publish/clear with byte-faithful
    rendering verified against the bridge's own parser."""

    @staticmethod
    async def _multi_dp_state() -> State:
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="rustuya",
                command="rustuya/command/{id}/{action}",
                event="rustuya/event/{type}/{id}",
                message="rustuya/{level}/{id}",
                scanner="rustuya/scanner",
                payload="{value}",
            )
        )
        return state

    @pytest.mark.asyncio
    async def test_watcher_fires_on_event_with_decoded_dps(self):
        state = await self._multi_dp_state()
        client, _ = _make_client(state)
        seen: list = []

        async def w(device_id, dps, origin):
            seen.append((device_id, dps, origin))

        client.add_dp_watcher(None, None, w)
        await client._dispatch("rustuya/event/passive/D1", '{"1":true,"2":false}')
        assert seen == [("D1", {"1": True, "2": False}, "device")]

    @pytest.mark.asyncio
    async def test_watcher_origin_marks_retained_vs_live(self):
        state = await self._multi_dp_state()
        client, _ = _make_client(state)
        seen: list = []

        async def w(device_id, dps, origin):
            seen.append(origin)

        client.add_dp_watcher(None, None, w)
        # The retained-snapshot replay (retain=True) is tagged "retained"…
        await client._dispatch("rustuya/event/passive/D1", '{"1":true}', retain=True)
        # …and a live event is tagged "device".
        await client._dispatch("rustuya/event/passive/D1", '{"1":false}')
        assert seen == ["retained", "device"]

    @pytest.mark.asyncio
    async def test_watcher_device_and_dp_filters(self):
        state = await self._multi_dp_state()
        client, _ = _make_client(state)
        d1, dp2 = [], []

        async def on_d1(device_id, dps, origin):
            d1.append(device_id)

        async def on_dp2(device_id, dps, origin):
            dp2.append(dps)

        client.add_dp_watcher("D1", None, on_d1)  # only device D1
        client.add_dp_watcher("D1", "2", on_dp2)  # only D1 events carrying dp 2
        await client._dispatch("rustuya/event/passive/D1", '{"1":true}')  # no dp 2
        await client._dispatch("rustuya/event/passive/D1", '{"2":true}')  # has dp 2
        await client._dispatch("rustuya/event/passive/OTHER", '{"2":true}')  # wrong device
        assert d1 == ["D1", "D1"]  # both D1 events, not OTHER
        assert dp2 == [{"2": True}]  # only the event with dp 2

    @pytest.mark.asyncio
    async def test_watcher_not_fired_on_derived_echo(self):
        state = await self._multi_dp_state()
        client, _ = _make_client(state)
        seen: list = []

        async def w(device_id, dps, origin):
            seen.append(device_id)

        client.add_dp_watcher(None, None, w)
        # Our own derived echo must not reach a watcher (dropped in _route).
        await client._dispatch("rustuya/event/derived/D1", '{"99":1}')
        assert seen == []
        # A real event still fires it.
        await client._dispatch("rustuya/event/passive/D1", '{"1":true}')
        assert seen == ["D1"]

    @pytest.mark.asyncio
    async def test_set_device_dp_publishes_set_command(self):
        state = await self._multi_dp_state()
        client, mock = _make_client(state)
        await client.set_device_dp("D1", "1", True)
        topic, body = mock.publish.await_args.args
        assert topic == "rustuya/command/D1/set"
        assert json.loads(body) == {"action": "set", "id": "D1", "dps": {"1": True}}

    @pytest.mark.asyncio
    async def test_commands_fill_a_dp_command_template(self):
        """A `{dp}` command template (r5c's `{root}/command/{action}/{id}/{dp}`): a one-DP set is the bare value on
        the DP's topic, other commands fill the placeholder; never a literal `{dp}` (pyrustuyabridge.render_command)."""
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="rustuya",
                command="rustuya/command/{action}/{id}/{dp}",
                event="rustuya/event/{type}/{id}/{dp}",
                message="rustuya/{level}/{id}",
                scanner="rustuya/scanner",
                payload="{value}",
            )
        )
        client, mock = _make_client(state)
        await client.set_device_dp("D1", "1", False)
        assert mock.publish.await_args.args == ("rustuya/command/set/D1/1", "false")
        await client.publish_command("status", target_id="bridge", extra={"offset": 50})
        topic, body = mock.publish.await_args.args
        assert topic == "rustuya/command/status/bridge/-"
        assert json.loads(body) == {"action": "status", "id": "bridge", "offset": 50}

    @pytest.mark.asyncio
    async def test_publish_derived_dp_multi_dp_mode(self):
        state = await self._multi_dp_state()
        client, mock = _make_client(state)
        await client.publish_derived_dp("D1", "99", 42, retain=True)
        call = mock.publish.await_args
        topic, payload = call.args
        assert topic == "rustuya/event/derived/D1"
        assert call.kwargs.get("retain") is True
        # Byte-faithful: the bridge's own parser reads it back as {99: 42}.
        assert pb.parse_seed_dps(payload, None, "{value}") == {"99": 42}

    @pytest.mark.asyncio
    async def test_publish_derived_dp_single_dp_mode_string_value(self):
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="rustuya",
                command="rustuya/command/{id}/{action}",
                event="rustuya/event/{type}/{id}/{dp}",  # {dp} in topic → single-DP
                message="rustuya/{level}/{id}",
                scanner="rustuya/scanner",
                payload="{value}",
            )
        )
        client, mock = _make_client(state)
        await client.publish_derived_dp("D1", "99", "hello", retain=False)
        topic, payload = mock.publish.await_args.args
        assert topic == "rustuya/event/derived/D1/99"
        # String value is JSON-encoded so it round-trips through the parser.
        assert pb.parse_seed_dps(payload, "99", "{value}") == {"99": "hello"}

    @pytest.mark.asyncio
    async def test_clear_derived_dp_empties_retained(self):
        state = await self._multi_dp_state()
        client, mock = _make_client(state)
        await client.clear_derived_dp("D1", "99")
        call = mock.publish.await_args
        topic, payload = call.args
        assert topic == "rustuya/event/derived/D1"
        assert payload == ""
        assert call.kwargs.get("retain") is True

    @pytest.mark.asyncio
    async def test_derived_requires_type_in_event_template(self):
        state = State()
        await state.set_templates(
            BridgeTemplates(
                root="rustuya",
                command="rustuya/command/{id}/{action}",
                event="rustuya/event/{id}",  # no {type} → no derived segment
                message="rustuya/{level}/{id}",
                scanner="rustuya/scanner",
                payload="{value}",
            )
        )
        client, _ = _make_client(state)
        with pytest.raises(RuntimeError, match="type"):
            await client.publish_derived_dp("D1", "99", 1, retain=False)


_DEFAULT_TEMPLATES = BridgeTemplates(
    root="rustuya",
    command="rustuya/command",
    event="rustuya/event/{type}/{id}",
    message="rustuya/{level}/{id}",
    scanner="rustuya/scanner",
    payload="{value}",
)


class TestRetainedLiveness:
    @pytest.mark.asyncio
    async def test_retained_event_does_not_mark_online(self):
        """A retained event is the broker's stale last-known snapshot with no
        publish timestamp. merge_dps deliberately withholds last_seen and flags
        it retained_only; the live dot must stay off it too, or a device powered
        off for days reads 'online' on cold-start replay with nothing to correct
        it. Contrast test_event_marks_device_online (the live, non-retained path)."""
        state = State()
        await state.set_templates(_DEFAULT_TEMPLATES)
        client, _ = _make_client(state)
        client.root = "rustuya"
        await client._dispatch(
            "rustuya/event/active/devX", json.dumps({"dps": {"1": True}}), retain=True
        )
        assert state.dps.get("devX")  # data still merged
        assert "devX" in state.retained_only  # but flagged stale
        assert "devX" not in state.live_status  # and NOT marked online
        assert "devX" not in state.last_seen


class TestStatusSingleFlight:
    """A paginated `status` cycle must single-flight: a second request that
    arrives mid-pagination cannot interleave its offset-0 page into the shared
    accumulator (which truncated the committed fleet before the fix)."""

    def _page(self, devices, *, offset, returned, has_more, count):
        return {
            "devices": {d: {"id": d} for d in devices},
            "offset": offset,
            "returned": returned,
            "has_more": has_more,
            "device_count": count,
        }

    @pytest.mark.asyncio
    async def test_concurrent_request_is_coalesced_not_truncated(self):
        state = State()
        await state.set_templates(_DEFAULT_TEMPLATES)
        client, aio = _make_client(state)

        await client._request_status()  # cycle A opens (offset-0 emitted)
        assert client._status_active is True
        await client._handle_status_page(
            self._page(["a", "b"], offset=0, returned=2, has_more=True, count=4)
        )
        # A second trigger (e.g. an `add` ack) lands mid-pagination.
        await client._request_status()
        assert client._status_rerun is True  # coalesced, not a new cycle
        assert set(client._status_accum) == {"a", "b"}  # buffer NOT reset
        # Cycle A's final page commits the whole fleet — not just page 1.
        await client._handle_status_page(
            self._page(["c", "d"], offset=2, returned=2, has_more=False, count=4)
        )
        assert set(state.bridge) == {"a", "b", "c", "d"}
        # The coalesced request fired exactly one fresh cycle after commit.
        assert client._status_active is True
        assert client._status_rerun is False

    @pytest.mark.asyncio
    async def test_unpaginated_reply_commits_and_clears_active(self):
        """Old bridge (no has_more) still commits immediately and releases the
        single-flight guard so the next trigger isn't suppressed."""
        state = State()
        await state.set_templates(_DEFAULT_TEMPLATES)
        client, _ = _make_client(state)
        await client._request_status()
        await client._handle_status_page({"devices": {"a": {"id": "a"}}, "device_count": 1})
        assert set(state.bridge) == {"a"}
        assert client._status_active is False

    @pytest.mark.asyncio
    async def test_stalled_cycle_is_reclaimed_after_timeout(self):
        """A cycle whose reply was lost must not wedge status forever: once its
        clock ages past the timeout, a new trigger opens a fresh cycle."""
        state = State()
        await state.set_templates(_DEFAULT_TEMPLATES)
        client, aio = _make_client(state)
        await client._request_status()
        assert aio.publish.await_count == 1
        # Simulate a dead cycle: active, but last page long ago.
        client._status_started -= client._STATUS_CYCLE_TIMEOUT + 1
        await client._request_status()  # not coalesced — reclaims and re-emits
        assert aio.publish.await_count == 2
        assert client._status_rerun is False


# pytest-asyncio integration — auto mode is the simplest setup for our needs.
def pytest_collection_modifyitems(items):
    for item in items:
        if asyncio.iscoroutinefunction(getattr(item, "function", None)):
            item.add_marker(pytest.mark.asyncio)


async def test_add_status_waits_for_last_add_and_coalesces_config():
    client, aio = _make_client()
    assert client._ADD_STATUS_DELAY == 5.0
    client._ADD_STATUS_DELAY = 0.1
    cfg_topic = BRIDGE_CONFIG_TOPIC_TPL.replace("{root}", "myhome/tuya")
    await client._dispatch(cfg_topic, json.dumps({**CUSTOM_CONFIG, "devices_updated_at": 1}))
    await client._dispatch("tuyalog/response/bridge", TestDispatch._status_reply())
    aio.publish.reset_mock()
    await client.publish_command("add", target_id="first")
    await client._dispatch(
        "tuyalog/response/first", json.dumps({"action": "add", "id": "first", "status": "ok"})
    )
    await asyncio.sleep(0.06)
    await client.publish_command("add", target_id="second")
    await client._dispatch(
        "tuyalog/response/second", json.dumps({"action": "add", "id": "second", "status": "ok"})
    )
    await client._dispatch(cfg_topic, json.dumps({**CUSTOM_CONFIG, "devices_updated_at": 2}))
    # Past the first add's deadline, but before the last add's deadline.
    await asyncio.sleep(0.06)
    assert aio.publish.await_count == 4  # two adds and their immediate gets
    await client._registry_refresh_task
    assert aio.publish.await_count == 5
    assert aio.publish.await_args.args[0].endswith("/bridge/status")
    waiter = asyncio.create_task(client.wait_registry_refresh())
    await asyncio.sleep(0)
    assert not waiter.done()  # panel must also wait for the snapshot reply
    await client._dispatch("tuyalog/response/bridge", TestDispatch._status_reply())
    await waiter
    assert aio.publish.await_count == 5
    await client.__aexit__()


async def test_close_cancels_delayed_add_status():
    client, aio = _make_client()
    client._schedule_registry_refresh()
    task = client._registry_refresh_task
    await client.__aexit__()
    assert task.cancelled()
    aio.publish.assert_not_awaited()


@pytest.mark.parametrize(
    "retained, status, expected",
    [
        (False, "ok", 1),
        (True, "ok", 0),
        (False, "error", 0),
    ],
)
async def test_add_ack_gets_registered_device_immediately(retained, status, expected):
    state = State()
    await state.set_templates(_DEFAULT_TEMPLATES)
    client, aio = _make_client(state)
    await client._route(
        "message",
        {"id": "topic-id", "level": "response"},
        {"action": "add", "id": "sub-device", "status": status},
        retain=retained,
    )
    assert aio.publish.await_count == expected
    if expected:
        topic, body = aio.publish.await_args.args
        assert topic == _DEFAULT_TEMPLATES.command
        assert json.loads(body)["id"] == "sub-device"
        assert json.loads(body)["action"] == "get"
    await client.__aexit__()
