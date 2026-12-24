"""Choosing the gateway of sub-devices whose gateways the cloud sent without a key:
tried on the bridge first, kept only when it connects."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from rustuya_manager import gateways
from rustuya_manager.cloud import load_cloud_file, parse_cloud_json
from rustuya_manager.models import Device
from rustuya_manager.mqtt import BridgeClient
from rustuya_manager.state import BridgeTemplates, State
from rustuya_manager.web import build_app, serialize_state

OK, REJECTED, OFFLINE = 0, 914, 905


def gateway(id: str) -> dict[str, Any]:
    return {
        "id": id,
        "name": id.upper(),
        "category": "wg2",
        "sub": True,
        "node_id": "n",
        "ip": "203.0.113.1",
        "local_key": "",
    }


def sub(id: str, key: str) -> dict[str, Any]:
    return {
        "id": id,
        "name": id.upper(),
        "category": "mcs",
        "sub": True,
        "node_id": f"c-{id}",
        "ip": "",
        "local_key": key,
    }


CLOUD = [gateway("g1"), gateway("g2"), sub("s1", "A"), sub("s2", "A"), sub("s3", "B")]


class Bridge:
    """Each gateway's real key (or a fixed code) decides what the bridge answers."""

    def __init__(self, state: State) -> None:
        self.state, self.real, self.log = state, {"g1": "A", "g2": "B"}, []
        self.unread: dict[str, Device] = {}  # on the bridge, not in the state yet

    async def publish_command(self, action, *, target_id=None, target_name=None, extra=None):
        self.log.append((action, target_id))
        if action == "remove":
            self.state.bridge.pop(target_id, None)
        else:
            self.state.bridge[target_id] = Device.from_dict(
                {"id": target_id, "name": target_name, **(extra or {})}
            )

    async def wait_registry(self) -> None:
        self.state.bridge.update(self.unread)

    async def add_and_check(self, device_id, *, name, extra, timeout):
        await self.publish_command("add", target_id=device_id, target_name=name, extra=extra)
        real = self.real[device_id]
        return real if isinstance(real, int) else OK if real == extra["key"] else REJECTED


@pytest.fixture
def state(tmp_path) -> State:
    path = tmp_path / "tuyadevices.json"
    path.write_text(json.dumps(CLOUD))
    s = State()
    s.cloud, s.cloud_path = load_cloud_file(path), str(path)
    return s


@pytest.fixture
def bridge(state) -> Bridge:
    return Bridge(state)


def parents(state: State) -> dict[str, str | None]:
    """The saved file's links, which must be what the state holds."""
    saved = load_cloud_file(Path(state.cloud_path))
    assert saved == state.cloud
    return {i: d.parent_id for i, d in saved.items() if i.startswith("s")}


async def test_a_right_choice_is_saved_and_registered_gateway_first(state, bridge):
    assert await gateways.choose(bridge, state, "s1", "g1") == {
        "result": "connected",
        "saved": True,
    }
    assert parents(state) == {"s1": "g1", "s2": "g1", "s3": None}
    assert state.cloud["g1"].key == "A"
    assert bridge.log == [("add", "g1"), ("add", "s1"), ("add", "s2")]
    assert (state.bridge["s1"].cid, state.bridge["s1"].parent_id) == ("c-s1", "g1")


async def test_a_refused_key_changes_nothing(state, bridge):
    typed = Device(id="g2", name="Mine", key="typed", ip="10.0.0.2", version="3.4")
    state.bridge["g2"] = typed
    before = state.cloud
    assert (await gateways.choose(bridge, state, "s1", "g2"))["result"] == "rejected"
    assert state.cloud is before and set(parents(state).values()) == {None}
    back = state.bridge["g2"]
    assert (back.name, back.key, back.ip, back.version) == ("Mine", "typed", "10.0.0.2", "3.4")


async def test_a_gateway_registered_moments_ago_is_not_removed(state, bridge):
    bridge.unread["g2"] = Device(id="g2", name="Mine", key="typed")
    assert (await gateways.choose(bridge, state, "s1", "g2"))["result"] == "rejected"
    assert state.bridge["g2"].key == "typed" and ("remove", "g2") not in bridge.log


async def test_an_unreachable_gateway_is_saved_only_on_request(state, bridge):
    bridge.real["g1"] = OFFLINE
    r = await gateways.choose(bridge, state, "s1", "g1")
    assert r == {"result": "unreachable", "saved": False} and state.bridge == {}
    assert (await gateways.choose(bridge, state, "s1", "g1", force=True))["saved"]
    assert parents(state)["s1"] == "g1" and set(state.bridge) == {"g1", "s1", "s2"}


async def test_choosing_again_swaps_and_a_refused_swap_is_undone(state, bridge):
    await gateways.choose(bridge, state, "s1", "g2", force=True)
    await gateways.choose(bridge, state, "s3", "g1", force=True)
    assert (await gateways.choose(bridge, state, "s1", "g1"))["result"] == "connected"
    right = {"s1": "g1", "s2": "g1", "s3": "g2"}
    assert parents(state) == right
    assert {i: state.bridge[i].parent_id for i in right} == right
    assert (state.bridge["g1"].key, state.bridge["g2"].key) == ("A", "B")

    assert (await gateways.choose(bridge, state, "s1", "g2"))["result"] == "rejected"
    assert parents(state) == right
    assert (state.bridge["g1"].key, state.bridge["g2"].key) == ("A", "B")


async def test_a_list_replaced_meanwhile_is_not_overwritten(state, bridge):
    newer = parse_cloud_json(json.dumps([*CLOUD, sub("s4", "B")]))
    check = bridge.add_and_check

    async def fetch_meanwhile(*args, **kw):
        await state.set_cloud(newer)
        return await check(*args, **kw)

    bridge.add_and_check = fetch_meanwhile
    with pytest.raises(gateways.CloudChanged):
        await gateways.choose(bridge, state, "s1", "g1")
    assert state.cloud is newer and state.bridge == {}


async def test_a_failed_save_keeps_nothing(state, bridge, monkeypatch):
    def full(*_):
        raise OSError("disk full")

    monkeypatch.setattr(gateways, "save_cloud_json", full)
    before = state.cloud
    with pytest.raises(OSError):
        await gateways.choose(bridge, state, "s1", "g1")
    assert state.cloud is before and state.bridge == {}


def test_the_snapshot_lists_the_choices_without_keys(state):
    listed = serialize_state(state)["gateways"]
    assert [g["id"] for g in listed["gateways"]] == ["g1", "g2"]
    assert [g["parent"] for g in listed["groups"]] == [None, None]
    assert "local_key" not in json.dumps(listed)
    assert serialize_state(State())["gateways"] == {"gateways": [], "groups": []}


def test_the_api(state, bridge):
    with TestClient(build_app(state, bridge)) as tc:
        for body in (
            {},
            {"subdevice": "s1"},
            {"subdevice": "s1", "gateway": "g1", "force": "yes"},
            {"subdevice": "s1", "gateway": "s3"},
            {"subdevice": "nope", "gateway": "g1"},
        ):
            assert tc.post("/api/gateway", json=body).status_code == 400, body
        assert bridge.log == []
        r = tc.post("/api/gateway", json={"subdevice": "s1", "gateway": "g1"})
        assert r.json() == {"result": "connected", "saved": True}

        async def down(*_, **__):
            raise RuntimeError("MQTT broker not connected")

        bridge.add_and_check = down
        r = tc.post("/api/gateway", json={"subdevice": "s3", "gateway": "g2"})
        assert r.status_code == 503 and "not connected" in r.json()["detail"]


# ── BridgeClient.add_and_check ──────────────────────────────────────────────


@pytest.fixture
def client(monkeypatch) -> BridgeClient:
    s = State()
    s.templates = BridgeTemplates(
        root="r",
        command="r/command",
        event="r/event/{type}/{id}",
        message="r/{level}/{id}",
        scanner="r/scanner",
    )
    c = BridgeClient(broker="mqtt://localhost", root="r", state=s)

    async def sent(*_, **__):
        return None

    monkeypatch.setattr(c, "publish_command", sent)
    monkeypatch.setattr(c, "_schedule_registry_refresh", lambda: None)
    return c


async def _say(client: BridgeClient, level: str, payload: dict, retain: bool = False) -> None:
    await client._dispatch(f"r/{level}/gw", json.dumps(payload), retain=retain)


@pytest.mark.parametrize(
    ("codes", "expected"), [([0], 0), ([914], 914), ([905, 0], 0), ([905], 905), ([], None)]
)
async def test_the_connection_after_the_add_counts(client, codes, expected):
    task = asyncio.create_task(
        client.add_and_check("gw", name="Hub", extra={"key": "k"}, timeout=0.05)
    )
    await asyncio.sleep(0)
    await _say(client, "error", {"errorCode": 914})  # the registration being replaced
    await _say(client, "response", {"action": "add", "status": "ok", "id": "gw"})
    for code in codes:
        await _say(client, "error", {"errorCode": code})
    assert await task == expected
    assert not client._link_probes


async def test_an_unchanged_add_takes_the_known_connection(client):
    client.state.bridge["gw"] = Device(id="gw", key="k")
    await client.state.set_live_status("gw", "online", code=0, message="")
    for key, expected in (("k", 0), ("other", None)):
        task = asyncio.create_task(
            client.add_and_check("gw", name=None, extra={"key": key}, timeout=0.05)
        )
        await asyncio.sleep(0)
        await _say(client, "response", {"action": "add", "status": "ok", "id": "gw"})
        assert await task == expected


async def test_a_refused_or_unanswered_add_raises(client, monkeypatch):
    task = asyncio.create_task(client.add_and_check("gw", name=None, extra={}, timeout=1))
    await asyncio.sleep(0)
    await _say(client, "response", {"action": "add", "status": "error", "error": "bad key"})
    with pytest.raises(RuntimeError, match="bad key"):
        await task
    monkeypatch.setattr("rustuya_manager.mqtt.ADD_ANSWER_TIMEOUT", 0.01)
    with pytest.raises(RuntimeError, match="did not answer"):
        await client.add_and_check("gw", name=None, extra={}, timeout=1)
