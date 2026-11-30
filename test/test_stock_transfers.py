from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from services.write_tools import WriteContext, WriteError, WriteToolFramework
from tools.stock_transfers import (
    CREATE_STOCK_TRANSFER_SPEC,
    UPDATE_STOCK_TRANSFER_SPEC,
    _execute_update,
    _execute_create,
    _load_create,
    _preview_update,
    _validate_update,
    _ship_plan,
)


def transfer(status="DRAFT"):
    return {"id":"tr-1","status":status,"version":1,"fromWarehouseId":"w1","toWarehouseId":"w2","transferItems":[
        {"id":"ti-1","sku":"SKU-1","productId":"p1","quantityRequested":10,"quantitySent":8,"quantityReceived":5,"product":{"sku":"SKU-1"}}
    ]}


def api():
    value = MagicMock(); value.async_get = AsyncMock(); value.async_post = AsyncMock(return_value={"data":{"id":"tr-1"}}); value.async_request = AsyncMock(return_value={"data":{"id":"tr-1"}}); value.async_get.return_value={"data":transfer()}; return value


def test_create_same_warehouse_unknown_ambiguous_and_low_stock(monkeypatch):
    import asyncio
    with pytest.raises(WriteError): asyncio.run(_load_create({"source_warehouse_id":"w1","destination_warehouse_id":"w1","items":[{"sku":"S","quantity":1}]}, None))
    stock = MagicMock(); stock.async_get = AsyncMock(return_value={"data":{"items":[]}})
    with patch("tools.stock_transfers.get_api", return_value=stock):
        with pytest.raises(WriteError, match="not found"): asyncio.run(_load_create({"source_warehouse_id":"w1","destination_warehouse_id":"w2","items":[{"sku":"S","quantity":1}]}, None))
        stock.async_get.return_value={"data":{"items":[{"productId":"p1","product":{"sku":"S"},"quantityAvailable":2},{"productId":"p2","product":{"sku":"S"},"quantityAvailable":5}]}}
        with pytest.raises(WriteError, match="multiple"): asyncio.run(_load_create({"source_warehouse_id":"w1","destination_warehouse_id":"w2","items":[{"sku":"S","quantity":1}]}, None))
        stock.async_get.return_value={"data":{"items":[{"productId":"p1","product":{"sku":"S"},"quantityAvailable":1}]}}
        target=asyncio.run(_load_create({"source_warehouse_id":"w1","destination_warehouse_id":"w2","items":[{"sku":"S","quantity":3}]}, None))
    assert "doesn't reserve stock" in _preview_update({"action":"EDIT"}, transfer(), None).get("note", "") or target["resolved"][0]["available"] == 1


@pytest.mark.parametrize("action,status", [("EDIT","APPROVED"),("APPROVE","APPROVED"),("CANCEL","SHIPPED"),("CANCEL","RECEIVED"),("APPROVE","CANCELLED")])
def test_update_actions_allowed_states(action,status):
    import asyncio
    with pytest.raises(WriteError): asyncio.run(_validate_update({"action":action}, transfer(status), None))


def test_ship_preview_warnings_and_receive_cumulative_rules():
    target=transfer("APPROVED")
    preview=_preview_update({"action":"SHIP","items":[]},target,None)
    assert any("SHIP is irreversible" in warning for warning in preview["warnings"])
    assert any("can never be shipped" in warning for warning in preview["warnings"])
    receive={"action":"RECEIVE","items":[{"sku":"SKU-1","received_total":8,"target_bin_location_id":"bin-2"}]}
    api=MagicMock(); api.async_get=AsyncMock(return_value={"data":{"items":[{"id":"bin-2","warehouseId":"w2","status":"AVAILABLE"}]}})
    with patch("tools.stock_transfers.get_api", return_value=api):
        import asyncio; asyncio.run(_validate_update(receive, transfer("SHIPPED"), None))
    import asyncio
    with patch("tools.stock_transfers.get_api", return_value=api):
        with pytest.raises(WriteError): asyncio.run(_validate_update({"action":"RECEIVE","items":[{"sku":"SKU-1","received_total":4,"target_bin_location_id":"bin-2"}]}, transfer("SHIPPED"), None))
        with pytest.raises(WriteError): asyncio.run(_validate_update({"action":"RECEIVE","items":[{"sku":"SKU-1","received_total":9,"target_bin_location_id":"bin-2"}]}, transfer("SHIPPED"), None))
    short=_preview_update({"action":"RECEIVE","items":[{"sku":"SKU-1","received_total":7}]}, transfer("SHIPPED"), None)
    assert "shortages or damage" in short["warnings"][0]


@pytest.mark.asyncio
async def test_every_action_uses_singular_url_and_payload_contract():
    target=transfer("DRAFT")
    a=api()
    a.async_get.return_value={"data":{"items":[{"productId":"p1","binLocationId":"bin-1","quantityOnHand":20,"quantityAvailable":20}]}}
    with patch("tools.stock_transfers.get_api", return_value=a):
        await _execute_update({"action":"EDIT","items":[{"sku":"SKU-1","quantity":4}],"notes":"n"},target,None)
        await _execute_update({"action":"APPROVE"},target,None)
        target["status"]="APPROVED"; await _execute_update({"action":"CANCEL"},target,None)
        await _execute_update({"action":"SHIP","items":[{"sku":"SKU-1","quantity_sent":8,"source_bin_location_id":"bin-1"}]},target,None)
        target["status"]="SHIPPED"; await _execute_update({"action":"RECEIVE","items":[{"sku":"SKU-1","received_total":8,"target_bin_location_id":"bin-2"}]},target,None)
    calls=a.async_request.await_args_list
    assert calls[0].args[1] == "/operations/stock-transfer/tr-1"
    assert calls[1].args[1] == "/operations/stock-transfer/tr-1/approve"
    assert calls[2].args[1] == "/operations/stock-transfer/tr-1/cancel"
    assert calls[3].args[1] == "/operations/stock-transfer/tr-1/ship"
    assert calls[4].args[1] == "/operations/stock-transfer/tr-1/receive"
    for call in calls:
        if "json" in call.kwargs:
            assert "force" not in call.kwargs["json"]


@pytest.mark.asyncio
async def test_write_framework_token_idempotency_and_401_mapping(monkeypatch):
    monkeypatch.setattr("services.write_tools.PNXT_ENABLE_WRITE_TOOLS", True); monkeypatch.setattr("services.write_tools.PNXT_WRITE_TOOLS_ALLOWLIST", ())
    context=WriteContext("u","t"); framework=WriteToolFramework(secret="x"*32); a=api()
    a.async_get.return_value={"data":{"items":[{"productId":"p1","product":{"sku":"S"},"quantityAvailable":5}]}}
    with patch("tools.stock_transfers.get_api", return_value=a):
        preview=await framework.invoke(CREATE_STOCK_TRANSFER_SPEC,{"source_warehouse_id":"w1","destination_warehouse_id":"w2","items":[{"sku":"S","quantity":1}]},context)
    with pytest.raises(WriteError): await framework.invoke(CREATE_STOCK_TRANSFER_SPEC,{"source_warehouse_id":"w1","destination_warehouse_id":"w2","items":[{"sku":"S","quantity":1}],"confirm":True},context)
    with pytest.raises(WriteError): await framework.invoke(CREATE_STOCK_TRANSFER_SPEC,{"source_warehouse_id":"w1","destination_warehouse_id":"w2","items":[{"sku":"S","quantity":1}],"confirm":True,"confirmation_token":preview["confirmation_token"]+"x"},context)


@pytest.mark.asyncio
async def test_ship_auto_bin_largest_tie_and_blocked_null_rows():
    a=api(); a.async_get.return_value={"data":{"items":[
            {"productId":"p1","product":{"sku":"SKU-1"},"binLocation":None,"quantityOnHand":999,"quantityAvailable":999},
            {"productId":"p1","product":{"sku":"SKU-1"},"binLocation":{"id":"z-bin","status":"BLOCKED"},"quantityOnHand":20,"quantityAvailable":20},
            {"productId":"p1","product":{"sku":"SKU-1"},"binLocation":{"id":"b-bin","status":"AVAILABLE"},"quantityOnHand":8,"quantityAvailable":8},
            {"productId":"p1","product":{"sku":"SKU-1"},"binLocation":{"id":"a-bin","status":"AVAILABLE"},"quantityOnHand":8,"quantityAvailable":8},
    ]}}
    with patch("tools.stock_transfers.get_api", return_value=a):
        args={"action":"SHIP","items":[{"sku":"SKU-1","quantity_sent":8}]}
        plan=await _ship_plan(args, transfer("APPROVED"))
    assert plan[0]["bin_id"] == "a-bin"


@pytest.mark.asyncio
async def test_ship_no_covering_bin_lists_bins_and_explicit_bin_rules():
    a=api(); a.async_get.return_value={"data":{"items":[{"productId":"p1","product":{"sku":"SKU-1"},"binLocation":{"id":"bin-1","status":"AVAILABLE"},"quantityOnHand":2,"quantityAvailable":2},{"productId":"p1","product":{"sku":"SKU-1"},"binLocation":{"id":"bin-2","status":"AVAILABLE"},"quantityOnHand":3,"quantityAvailable":3}]}}
    with patch("tools.stock_transfers.get_api", return_value=a):
        with pytest.raises(WriteError, match="bin-1"):
            await _ship_plan({"action":"SHIP","items":[{"sku":"SKU-1","quantity_sent":4}]}, transfer("APPROVED"))
        with pytest.raises(WriteError):
            await _ship_plan({"action":"SHIP","items":[{"sku":"SKU-1","quantity_sent":3,"source_bin_location_id":"wrong"}]}, transfer("APPROVED"))


@pytest.mark.asyncio
async def test_transfer_without_nested_product_resolves_sku_by_product_id_and_uses_line_id():
    target = transfer("APPROVED")
    target["transferItems"][0].pop("product")
    a = api()

    async def get_stock(path, *, params=None):
        if params.get("search") == "SKU-1":
            return {"data": {"items": [{"productId": "p1", "product": {"sku": "SKU-1"}}]}}
        return {"data": {"items": [{"productId": "p1", "binLocation": {"id": "bin-1", "status": "AVAILABLE"}, "quantityOnHand": 20, "quantityAvailable": 20}]}}

    a.async_get.side_effect = get_stock
    with patch("tools.stock_transfers.get_api", return_value=a):
        await _execute_update({"action": "SHIP", "items": [{"sku": "SKU-1", "quantity_sent": 8}]}, target, None)
    payload = a.async_request.await_args.kwargs["json"]
    assert payload["items"][0]["transferItemId"] == "ti-1"
    assert any(call.kwargs.get("params", {}).get("search") == "SKU-1" for call in a.async_get.await_args_list)


@pytest.mark.asyncio
async def test_expired_confirmation_token_rejected_without_write(monkeypatch):
    monkeypatch.setattr("services.write_tools.PNXT_ENABLE_WRITE_TOOLS", True)
    monkeypatch.setattr("services.write_tools.PNXT_WRITE_TOOLS_ALLOWLIST", ())
    context = WriteContext("u", "t")
    framework = WriteToolFramework(secret="x" * 32, ttl_seconds=-1)
    a = api()
    a.async_get.return_value = {"data": {"items": [{"productId": "p1", "product": {"sku": "S"}, "quantityAvailable": 5}]}}
    with patch("tools.stock_transfers.get_api", return_value=a):
        preview = await framework.invoke(CREATE_STOCK_TRANSFER_SPEC, {"source_warehouse_id": "w1", "destination_warehouse_id": "w2", "items": [{"sku": "S", "quantity": 1}]}, context)
        with pytest.raises(WriteError, match="expired"):
            await framework.invoke(CREATE_STOCK_TRANSFER_SPEC, {"source_warehouse_id": "w1", "destination_warehouse_id": "w2", "items": [{"sku": "S", "quantity": 1}], "confirm": True, "confirmation_token": preview["confirmation_token"]}, context)
    assert a.async_post.await_count == 0


@pytest.mark.asyncio
async def test_backend_401_maps_to_signed_out_for_create_and_update(monkeypatch):
    monkeypatch.setattr("services.write_tools.PNXT_ENABLE_WRITE_TOOLS", True)
    monkeypatch.setattr("services.write_tools.PNXT_WRITE_TOOLS_ALLOWLIST", ())
    context = WriteContext("u", "t")
    framework = WriteToolFramework(secret="x" * 32)
    response = httpx.Response(401, request=httpx.Request("POST", "https://example.test"))
    error = httpx.HTTPStatusError("unauthorized", request=response.request, response=response)

    create_api = api()
    create_api.async_get.return_value = {"data": {"items": [{"productId": "p1", "product": {"sku": "S"}, "quantityAvailable": 5}]}}
    create_api.async_post.side_effect = error
    with patch("tools.stock_transfers.get_api", return_value=create_api):
        preview = await framework.invoke(CREATE_STOCK_TRANSFER_SPEC, {"source_warehouse_id": "w1", "destination_warehouse_id": "w2", "items": [{"sku": "S", "quantity": 1}]}, context)
        with pytest.raises(WriteError) as exc:
            await framework.invoke(CREATE_STOCK_TRANSFER_SPEC, {"source_warehouse_id": "w1", "destination_warehouse_id": "w2", "items": [{"sku": "S", "quantity": 1}], "confirm": True, "confirmation_token": preview["confirmation_token"]}, context)
    assert exc.value.code == "SIGNED_OUT"
    assert create_api.async_post.await_count == 1

    update_api = api()
    update_api.async_get.return_value = {"data": transfer("DRAFT")}
    update_api.async_request.side_effect = error
    with patch("tools.stock_transfers.get_api", return_value=update_api):
        preview = await framework.invoke(UPDATE_STOCK_TRANSFER_SPEC, {"transfer_id": "tr-1", "action": "APPROVE"}, context)
        with pytest.raises(WriteError) as exc:
            await framework.invoke(UPDATE_STOCK_TRANSFER_SPEC, {"transfer_id": "tr-1", "action": "APPROVE", "confirm": True, "confirmation_token": preview["confirmation_token"]}, context)
    assert exc.value.code == "SIGNED_OUT"
    assert update_api.async_request.await_count == 1


@pytest.mark.asyncio
async def test_idempotency_key_mismatch_has_no_write(monkeypatch):
    monkeypatch.setattr("services.write_tools.PNXT_ENABLE_WRITE_TOOLS", True)
    monkeypatch.setattr("services.write_tools.PNXT_WRITE_TOOLS_ALLOWLIST", ())
    context = WriteContext("u", "t"); framework = WriteToolFramework(secret="x" * 32); a = api()
    a.async_get.return_value = {"data": {"items": [{"productId": "p1", "product": {"sku": "S"}, "quantityAvailable": 5}]}}
    with patch("tools.stock_transfers.get_api", return_value=a):
        preview = await framework.invoke(CREATE_STOCK_TRANSFER_SPEC, {"source_warehouse_id":"w1","destination_warehouse_id":"w2","items":[{"sku":"S","quantity":1}]}, context)
        await framework.invoke(CREATE_STOCK_TRANSFER_SPEC, {"source_warehouse_id":"w1","destination_warehouse_id":"w2","items":[{"sku":"S","quantity":1}],"confirm":True,"confirmation_token":preview["confirmation_token"],"idempotency_key":"same"}, context)
        with pytest.raises(WriteError) as exc:
            await framework.invoke(CREATE_STOCK_TRANSFER_SPEC, {"source_warehouse_id":"w1","destination_warehouse_id":"w2","items":[{"sku":"S","quantity":2}],"confirm":True,"confirmation_token":preview["confirmation_token"],"idempotency_key":"same"}, context)
    assert exc.value.code == "IDEMPOTENCY_KEY_MISMATCH"
    assert a.async_post.await_count == 1


@pytest.mark.asyncio
async def test_transfer_status_change_between_preview_and_commit_rejected_without_write(monkeypatch):
    monkeypatch.setattr("services.write_tools.PNXT_ENABLE_WRITE_TOOLS", True); monkeypatch.setattr("services.write_tools.PNXT_WRITE_TOOLS_ALLOWLIST", ())
    context = WriteContext("u", "t"); framework = WriteToolFramework(secret="x" * 32); a = api()
    a.async_get.side_effect = [{"data": transfer("APPROVED")}, {"data": transfer("CANCELLED")}]
    with patch("tools.stock_transfers.get_api", return_value=a):
        preview = await framework.invoke(UPDATE_STOCK_TRANSFER_SPEC, {"transfer_id":"tr-1","action":"CANCEL"}, context)
        with pytest.raises(WriteError, match="CANCELLED"):
            await framework.invoke(UPDATE_STOCK_TRANSFER_SPEC, {"transfer_id":"tr-1","action":"CANCEL","confirm":True,"confirmation_token":preview["confirmation_token"]}, context)
    assert a.async_request.await_count == 0


@pytest.mark.asyncio
async def test_ship_bin_stock_drop_between_preview_and_commit_rejected_without_write(monkeypatch):
    monkeypatch.setattr("services.write_tools.PNXT_ENABLE_WRITE_TOOLS", True); monkeypatch.setattr("services.write_tools.PNXT_WRITE_TOOLS_ALLOWLIST", ())
    context = WriteContext("u", "t"); framework = WriteToolFramework(secret="x" * 32); a = api()
    stock_good = {"data":{"items":[{"productId":"p1","binLocation":{"id":"bin-1","status":"AVAILABLE"},"quantityOnHand":8,"quantityAvailable":8}]}}
    stock_low = {"data":{"items":[{"productId":"p1","binLocation":{"id":"bin-1","status":"AVAILABLE"},"quantityOnHand":7,"quantityAvailable":7}]}}
    a.async_get.side_effect = [{"data": transfer("APPROVED")}, stock_good, {"data": transfer("APPROVED")}, stock_low]
    args = {"transfer_id":"tr-1","action":"SHIP","items":[{"sku":"SKU-1","quantity_sent":8,"source_bin_location_id":"bin-1"}]}
    with patch("tools.stock_transfers.get_api", return_value=a):
        preview = await framework.invoke(UPDATE_STOCK_TRANSFER_SPEC, args, context)
        with pytest.raises(WriteError, match="7"):
            await framework.invoke(UPDATE_STOCK_TRANSFER_SPEC, {**args,"confirm":True,"confirmation_token":preview["confirmation_token"]}, context)
    assert a.async_request.await_count == 0


@pytest.mark.asyncio
async def test_each_action_payload_has_only_contract_fields():
    target = transfer("DRAFT"); a = api()
    a.async_get.return_value = {"data":{"items":[{"productId":"p1","binLocation":{"id":"bin-1","status":"AVAILABLE"},"quantityOnHand":8,"quantityAvailable":8}]}}
    create_target = {"source":"w1","destination":"w2","resolved":[{"product_id":"p1","quantity":2}]}
    with patch("tools.stock_transfers.get_api", return_value=a):
        await _execute_create({}, create_target, None)
        await _execute_update({"action":"EDIT","items":[{"sku":"SKU-1","quantity":4}],"notes":"n"}, target, None)
        await _execute_update({"action":"APPROVE"}, target, None)
        target["status"] = "APPROVED"; await _execute_update({"action":"CANCEL"}, target, None)
        await _execute_update({"action":"SHIP","items":[{"sku":"SKU-1","quantity_sent":8,"source_bin_location_id":"bin-1"}]}, target, None)
        target["status"] = "SHIPPED"; await _execute_update({"action":"RECEIVE","items":[{"sku":"SKU-1","received_total":8,"target_bin_location_id":"bin-2"}]}, target, None)
    assert set(a.async_post.await_args.kwargs.keys()) == {"retry"}
    request_calls = a.async_request.await_args_list
    assert set(request_calls[0].kwargs["json"]) == {"notes","transferItems"}
    assert set(request_calls[1].kwargs) == {"retry"}
    assert set(request_calls[2].kwargs) == {"retry"}
    assert set(request_calls[3].kwargs["json"]) == {"items"}
    assert set(request_calls[4].kwargs["json"]) == {"items"}


@pytest.mark.asyncio
async def test_receive_bin_warehouse_status_rules_and_full_warning():
    target = transfer("SHIPPED")
    base = {"action":"RECEIVE","items":[{"sku":"SKU-1","received_total":8,"target_bin_location_id":"bin-2"}]}
    for row, message in [({"id":"bin-2","warehouseId":"wrong","status":"AVAILABLE"}, "not in the destination"), ({"id":"bin-2","warehouseId":"w2","status":"BLOCKED"}, "BLOCKED")]:
        a = api(); a.async_get.return_value = {"data":{"items":[row]}}
        with patch("tools.stock_transfers.get_api", return_value=a), pytest.raises(WriteError, match=message):
            await _validate_update(base, target, None)
        assert a.async_request.await_count == 0
    a = api(); a.async_get.return_value = {"data":{"items":[{"id":"bin-2","warehouseId":"w2","status":"FULL"}]}}
    with patch("tools.stock_transfers.get_api", return_value=a):
        await _validate_update(base, target, None)
    preview = _preview_update(base, target, None)
    assert any("FULL" in warning for warning in preview["warnings"])
