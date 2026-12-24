"""Gateways Tuya Cloud sends without a `local_key`: the user's choice of which
sub-devices belong to which.

A sub-device has its gateway's key, so choosing the gateway of a group of
sub-devices also gives the gateway its key. tuyawizard does this on the device
list (`gateway_groups`, `assign_gateway`); this module tries a choice on the
bridge before keeping it, because a kept one is found again by every later cloud
fetch. A key the gateway refuses is not kept, and one that could not be tried is
kept only on request.

A connection does not prove the key with every protocol version (3.3 has no
handshake), so a choice can always be made again.
"""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tuyawizard import assign_gateway, gateway_groups

from .cloud import parse_cloud_json, save_cloud_json
from .models import Device
from .mqtt import LINK_OK, LINK_REJECTED

if TYPE_CHECKING:
    from .mqtt import BridgeClient
    from .state import State

CHECK_TIMEOUT = 20.0  # for the bridge to find the gateway on the LAN and connect
CONNECTED, REJECTED, UNREACHABLE = "connected", "rejected", "unreachable"


class CloudChanged(Exception):
    """The device list was replaced while the choice was being tried."""


def choices(state: State) -> dict[str, Any]:
    """`{"gateways": [{id, name, gateway}], "groups": [{parent, subdevices}]}`; no keys."""
    return gateway_groups(state.cloud_records())


def _pinned(device: Device | None) -> dict[str, str]:
    """The address the bridge was given for a gateway, which a new key leaves alone."""
    if device is None:
        return {}
    return {k: v for k in ("ip", "version") if (v := getattr(device, k)) and v != "Auto"}


async def _restore(client: BridgeClient, held: dict[str, Device | None]) -> None:
    """Put the bridge's registration of these gateways back as it was before the try."""
    for gateway_id, device in held.items():
        if device is None:
            await client.publish_command("remove", target_id=gateway_id)
        else:
            extra = {**({"key": device.key} if device.key else {}), **_pinned(device)}
            await client.publish_command(
                "add", target_id=gateway_id, target_name=device.name, extra=extra
            )


async def choose(
    client: BridgeClient, state: State, subdevice_id: str, gateway_id: str, *, force: bool = False
) -> dict[str, Any]:
    """Link the group of `subdevice_id` to `gateway_id`; a group that has that gateway
    already swaps with it.

    Returns `{"result": connected | rejected | unreachable, "saved": bool}`. Unless the
    gateways connect with their new keys, nothing is kept and the bridge is put back;
    `force` keeps the choice without trying it. Raises ValueError for ids that are not
    on offer (`choices`), CloudChanged, OSError when the list cannot be saved, and
    RuntimeError when the bridge cannot be told."""
    # A device added moments ago is not in `state.bridge` yet, and undoing a failed try
    # would remove it: read the bridge's registry first.
    try:
        await client.wait_registry()
    except asyncio.TimeoutError:
        raise RuntimeError("the bridge did not answer") from None
    cloud = state.cloud
    before = {r["id"]: r for r in state.cloud_records()}
    records = copy.deepcopy(list(before.values()))
    assign_gateway(records, subdevice_id, gateway_id)
    by_id = {r["id"]: r for r in records}
    changed = {
        i
        for i, r in by_id.items()
        if any(r.get(k) != before[i].get(k) for k in ("local_key", "parent"))
    }
    now = gateway_groups(records)
    offered = {g["id"] for g in now["gateways"]}
    held = {
        i: state.bridge.get(i)
        for i, r in by_id.items()
        if i in offered and r.get("local_key") and (i in changed or i == gateway_id)
    }

    def registration(i: str) -> dict[str, str]:
        return {"key": by_id[i]["local_key"], **_pinned(held[i])}

    result, saved = CONNECTED, False
    try:
        if force:
            result = UNREACHABLE
            for i in held:
                await client.publish_command(
                    "add", target_id=i, target_name=by_id[i].get("name"), extra=registration(i)
                )
        else:
            codes = await asyncio.gather(
                *(
                    client.add_and_check(
                        i, name=by_id[i].get("name"), extra=registration(i), timeout=CHECK_TIMEOUT
                    )
                    for i in held
                )
            )
            if LINK_REJECTED in codes:
                result = REJECTED
            elif any(code != LINK_OK for code in codes):
                result = UNREACHABLE
        if force or result == CONNECTED:
            if state.cloud is not cloud:
                raise CloudChanged
            raw = json.dumps(records, ensure_ascii=False)
            if state.cloud_path:
                save_cloud_json(raw, Path(state.cloud_path))
            saved = True
            await state.set_cloud(parse_cloud_json(raw))
    finally:
        if not saved:
            await _restore(client, held)
    if saved:
        group = next(g for g in now["groups"] if subdevice_id in {d["id"] for d in g["subdevices"]})
        members = {d["id"] for d in group["subdevices"]}
        for i, record in by_id.items():
            if (i in members or (i in changed and i in state.bridge)) and i not in offered:
                if record.get("parent") and record.get("node_id"):
                    await client.publish_command(
                        "add",
                        target_id=i,
                        target_name=record.get("name"),
                        extra={"cid": record["node_id"], "parent_id": record["parent"]},
                    )
    return {"result": result, "saved": saved}
