from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.write_tools import WriteContext, WriteError, WriteToolFramework
from tools.write_tools_v2 import CREATE_RETURN_REQUEST_SPEC, _execute_create_return, _validate_create_return


def order():
    return {"id":"order-1","orderNo":"1001","orderItems":[
        {"id":"line-1","orderItemId":"different-1","code":"SKU-1","channelSku":"CHANNEL-1","name":"One","quantityShipped":4,"quantityReturned":1,"isReturn":False},
        {"id":"line-2","code":"SKU-2","channelSku":"CHANNEL-2","name":"Two","quantityShipped":0,"quantityReturned":0,"isReturn":False},
        {"id":"line-3","code":"SKU-1","channelSku":"OTHER","name":"Duplicate","quantityShipped":2,"quantityReturned":0,"isReturn":False},
    ]}


def valid(items, **extra):
    return {"items":items,"reason_category":"DEFECTIVE","return_type":"RETURN",**extra}


@pytest.mark.asyncio
async def test_create_payload_uses_order_item_id_field_not_nested_order_item_id():
    api = MagicMock()
    api.async_post = AsyncMock(return_value={"id":"ret-1","returnNo":"R-1","status":"REQUESTED","returnLineItems":[]})
    target = order(); _validate_create_return(valid([{"sku":"SKU-1","quantity":2,"order_item_id":"line-1"}]), target, None)
    with patch("tools.write_tools_v2.get_api", return_value=api):
        await _execute_create_return(valid([{ "sku":"SKU-1","quantity":2,"order_item_id":"line-1"}]), target, None)
    payload = api.async_post.call_args.args[1]
    assert payload["items"] == [{"orderItemId":"line-1","quantityRequested":2}]
    assert "different-1" not in str(payload)


@pytest.mark.parametrize("sku", ["CHANNEL-1"])
def test_sku_matched_via_channel_sku(sku):
    target = order(); args = valid([{"sku":sku,"quantity":1}]); _validate_create_return(args, target, None)
    assert target["_resolved_return_items"][0]["order_item_id"] == "line-1"


def test_sku_missing_and_ambiguous_rejected():
    with pytest.raises(WriteError, match="not found"): _validate_create_return(valid([{"sku":"MISSING","quantity":1}]), order(), None)
    with pytest.raises(WriteError, match="multiple"): _validate_create_return(valid([{"sku":"SKU-1","quantity":1}]), order(), None)


def test_quantity_above_returnable_and_unshipped_rejected():
    with pytest.raises(WriteError, match="only 3"): _validate_create_return(valid([{"sku":"SKU-1","quantity":4,"order_item_id":"line-1"}]), order(), None)
    with pytest.raises(WriteError, match="only 0"): _validate_create_return(valid([{"sku":"SKU-2","quantity":1}]), order(), None)


def test_rto_and_invalid_reason_category_rejected():
    with pytest.raises(WriteError): _validate_create_return(valid([{"sku":"SKU-1","quantity":1,"order_item_id":"line-1"}], return_type="RTO"), order(), None)
    with pytest.raises(WriteError): _validate_create_return({"items":[{"sku":"SKU-1","quantity":1}],"reason_category":"BAD"}, order(), None)


def _framework_api(order_record):
    api = MagicMock()
    api.async_get = AsyncMock(return_value={"data": order_record})
    api.async_post = AsyncMock(return_value={"id":"ret-1","returnNo":"R-1","status":"REQUESTED","returnLineItems":[]})
    return api


@pytest.mark.asyncio
async def test_create_return_same_token_and_idempotency_replay_posts_once(monkeypatch):
    monkeypatch.setattr("services.write_tools.PNXT_ENABLE_WRITE_TOOLS", True)
    monkeypatch.setattr("services.write_tools.PNXT_WRITE_TOOLS_ALLOWLIST", ())
    api = _framework_api(order())
    args = {"order_id":"order-1","items":[{"sku":"SKU-1","quantity":1,"order_item_id":"line-1"}],"reason_category":"DEFECTIVE"}
    context = WriteContext("user-1", "tenant-1")
    framework = WriteToolFramework(secret="x" * 32)
    with patch("tools.write_tools_v2.get_api", return_value=api):
        preview = await framework.invoke(CREATE_RETURN_REQUEST_SPEC, args, context)
        commit_args = {**args,"confirm":True,"confirmation_token":preview["confirmation_token"],"idempotency_key":"return-key"}
        first = await framework.invoke(CREATE_RETURN_REQUEST_SPEC, commit_args, context)
        second = await framework.invoke(CREATE_RETURN_REQUEST_SPEC, commit_args, context)
        fresh = await framework.invoke(CREATE_RETURN_REQUEST_SPEC, args, context)
        replay = await framework.invoke(CREATE_RETURN_REQUEST_SPEC, {**args,"confirm":True,"confirmation_token":fresh["confirmation_token"],"idempotency_key":"return-key"}, context)
    assert {key:value for key,value in second.items() if key != "replayed"} == first
    assert second.get("replayed") is True
    assert {key:value for key,value in replay.items() if key != "replayed"} == first
    assert replay.get("replayed") is True
    assert api.async_post.await_count == 1


@pytest.mark.asyncio
async def test_create_return_quantity_drop_between_preview_and_commit_rejected_without_post(monkeypatch):
    monkeypatch.setattr("services.write_tools.PNXT_ENABLE_WRITE_TOOLS", True)
    monkeypatch.setattr("services.write_tools.PNXT_WRITE_TOOLS_ALLOWLIST", ())
    current = order()
    api = _framework_api(current)
    args = {"order_id":"order-1","items":[{"sku":"SKU-1","quantity":2,"order_item_id":"line-1"}],"reason_category":"DEFECTIVE"}
    context = WriteContext("user-1", "tenant-1")
    framework = WriteToolFramework(secret="x" * 32)
    with patch("tools.write_tools_v2.get_api", return_value=api):
        preview = await framework.invoke(CREATE_RETURN_REQUEST_SPEC, args, context)
        current["orderItems"][0]["quantityReturned"] = 3
        with pytest.raises(WriteError, match="only 1"):
            await framework.invoke(CREATE_RETURN_REQUEST_SPEC, {**args,"confirm":True,"confirmation_token":preview["confirmation_token"]}, context)
    assert api.async_post.await_count == 0
