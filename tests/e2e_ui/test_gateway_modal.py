"""Choosing the gateway of sub-devices in the browser, against the real API and a
bridge that knows each gateway's key."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page, expect

from rustuya_manager.cloud import load_cloud_file
from rustuya_manager.state import State
from rustuya_manager.web import build_app

from .conftest import _start_server, _stop_server, _StubBridgeClient


class _Bridge(_StubBridgeClient):
    keys: dict[str, Any] = {"g1": "A", "g2": "B"}  # noqa: RUF012

    async def wait_registry(self) -> None:
        return

    async def add_and_check(self, device_id, *, name, extra, timeout):
        await self.publish_command("add", target_id=device_id, target_name=name, extra=extra)
        real = self.keys[device_id]
        return 905 if real is None else 0 if real == extra["key"] else 914


def _gateway(id: str, name: str) -> dict[str, Any]:
    return {"id": id, "name": name, "sub": True, "node_id": "n", "ip": "203.0.113.1"}


def _sub(id: str, name: str, key: str) -> dict[str, Any]:
    return {"id": id, "name": name, "sub": True, "node_id": id, "ip": "", "local_key": key}


@pytest.fixture
def served(tmp_path: Path):
    path = tmp_path / "tuyadevices.json"
    path.write_text(
        json.dumps(
            [
                _gateway("g1", "Lounge gateway"),
                _gateway("g2", "Study gateway"),
                _sub("s1", "Smoke alarm", "A"),
                _sub("s2", "Presence sensor", "A"),
                _sub("s3", "Hall door", "B"),
            ]
        )
    )
    state = State(cloud=load_cloud_file(path), cloud_path=str(path))
    bridge = _Bridge()
    url, server, thread = _start_server(build_app(state, bridge))
    yield url, bridge, lambda: {i: d.parent_id for i, d in load_cloud_file(path).items()}
    _stop_server(server, thread)


def _shot(page: Page, name: str) -> None:
    if folder := os.environ.get("GATEWAY_SHOTS"):
        page.screenshot(path=f"{folder}/{name}.png")


def test_choose_refused_then_right_then_swap(page: Page, served) -> None:
    url, bridge, parents = served
    page.goto(url)
    expect(page.get_by_text("Gateway not known")).to_have_count(2)
    _shot(page, "1-list")

    # "Add" on a sub-device without a gateway asks for it instead of failing
    card = page.locator("#device-list > div", has_text="Smoke alarm")
    card.get_by_role("button", name="Add").click()
    modal, status = page.locator("#gateway-modal"), page.locator("#gateway-modal-status")
    expect(modal).to_be_visible()
    expect(page.locator("#gateway-modal-subs")).to_have_text("Smoke alarm, Presence sensor")
    page.locator("#gateway-modal-select").select_option("g2")
    page.locator("#gateway-modal-submit").click()
    expect(status).to_contain_text("refused this key")
    expect(page.locator("#gateway-modal-force")).to_be_hidden()
    _shot(page, "2-refused")
    assert parents()["s1"] is None

    page.locator("#gateway-modal-select").select_option("g1")
    page.locator("#gateway-modal-submit").click()
    expect(modal).to_be_hidden()
    expect(page.get_by_text("Gateway not known")).to_have_count(1)
    assert parents()["s1"] == parents()["s2"] == "g1"

    # the other one cannot be reached: kept only on request
    bridge.keys = {"g1": "A", "g2": None}
    page.get_by_role("button", name="Choose gateway").click()
    page.locator("#gateway-modal-select").select_option("g2")
    page.locator("#gateway-modal-submit").click()
    expect(status).to_contain_text("did not answer")
    _shot(page, "3-unreachable")
    page.locator("#gateway-modal-force").click()
    expect(modal).to_be_hidden()
    expect(page.get_by_text("Gateway not known")).to_have_count(0)
    _shot(page, "4-linked")

    # choosing again swaps the two groups
    bridge.keys = {"g1": "B", "g2": "A"}
    page.get_by_title("Choose the gateway again").first.click()
    page.locator("#gateway-modal-submit").click()
    expect(modal).to_be_hidden()
    assert {i: p for i, p in parents().items() if p} == {"s1": "g2", "s2": "g2", "s3": "g1"}


def test_a_gateway_with_nothing_to_take_a_key_from_says_so(page: Page, served) -> None:
    url, bridge, _ = served
    page.goto(url)
    expect(page.get_by_text("Gateway not known")).to_have_count(2)
    page.evaluate(
        """async () => {
            const { state } = await import('/static/state.js');
            state.snapshot.gateways.groups = [];
            (await import('/static/render.js')).render();
        }"""
    )
    card = page.locator("#device-list > div", has_text="Lounge gateway")
    card.get_by_role("button", name="Add").click()
    expect(page.locator("#toast-container")).to_contain_text("no key for Lounge gateway")
    assert bridge.published == []
