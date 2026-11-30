from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.auth_session import AuthSession
from services.write_tools import WriteError
from tools.shipment_return_writes import update_return_status


def _api(current="REQUESTED", version=1):
    api = MagicMock()
    record = {"id": "return-1", "status": current, "version": version, "items": []}
    async def request(method, endpoint, **kwargs):
        if method == "GET":
            return {"data": dict(record)}
        assert method == "PUT"
        return {"id": "return-1", "status": kwargs["json"]["status"]}
    api.async_request = AsyncMock(side_effect=request)
    api.record = record
    return api


@pytest.fixture
def authenticated():
    return AuthSession("token", "refresh", "tenant-1", user_id="user-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("current,next_status", [
    ("REQUESTED", "APPROVED"), ("REQUESTED", "REJECTED"), ("REQUESTED", "CANCELLED"),
    ("APPROVED", "RETURN_LABEL_CREATED"), ("APPROVED", "RETURN_SHIPPED"),
    ("APPROVED", "RETURN_RECEIVED"), ("APPROVED", "CANCELLED"),
    ("RETURN_LABEL_CREATED", "RETURN_SHIPPED"), ("RETURN_LABEL_CREATED", "CANCELLED"),
    ("RETURN_SHIPPED", "RETURN_RECEIVED"), ("RETURN_SHIPPED", "CANCELLED"),
    ("RETURN_RECEIVED", "INSPECTING"), ("RETURN_RECEIVED", "COMPLETED"),
    ("RETURN_RECEIVED", "REJECTED"), ("INSPECTING", "COMPLETED"), ("INSPECTING", "REJECTED"),
])
async def test_every_legal_transition_previews_and_commits(current, next_status, authenticated):
    api = _api(current)
    with patch("tools.shipment_return_writes.get_api", return_value=api), patch("tools.shipment_return_writes.get_session", return_value=authenticated):
        preview = await update_return_status("return-1", next_status)
        result = await update_return_status("return-1", next_status, confirm=True, confirmation_token=preview["confirmation_token"])
    assert preview["status"] == "preview"
    assert result["status"] == "committed"
    assert api.async_request.await_args_list[-1].kwargs["json"] == {"status": next_status}


@pytest.mark.asyncio
async def test_illegal_and_terminal_transitions_rejected(authenticated):
    for current, requested in [("REQUESTED", "COMPLETED"), ("COMPLETED", "APPROVED"), ("REJECTED", "APPROVED"), ("CANCELLED", "APPROVED")]:
        with patch("tools.shipment_return_writes.get_api", return_value=_api(current)), patch("tools.shipment_return_writes.get_session", return_value=authenticated):
            with pytest.raises(WriteError) as error:
                await update_return_status("return-1", requested)
            assert error.value.code == "ILLEGAL_TRANSITION"


@pytest.mark.asyncio
async def test_received_quantity_mismatch_rejected(authenticated):
    with patch("tools.shipment_return_writes.get_api", return_value=_api("RETURN_RECEIVED")), patch("tools.shipment_return_writes.get_session", return_value=authenticated):
        with pytest.raises(WriteError, match="quantity_received"):
            await update_return_status("return-1", "INSPECTING", items=[{"sku":"SKU-1", "quantity_received":3, "quantity_accepted":1, "quantity_rejected":1}])


@pytest.mark.asyncio
async def test_force_never_sent_and_restock_warnings(authenticated):
    api = _api("RETURN_RECEIVED")
    item = {"sku":"SKU-1", "quantity_received":2, "quantity_accepted":2, "quantity_rejected":0, "putaway_completed":True, "restored_to_bin_id":"BIN-7"}
    with patch("tools.shipment_return_writes.get_api", return_value=api), patch("tools.shipment_return_writes.get_session", return_value=authenticated):
        preview = await update_return_status("return-1", "COMPLETED", items=[item])
        await update_return_status("return-1", "COMPLETED", items=[item], confirm=True, confirmation_token=preview["confirmation_token"])
    assert "will restock all accepted quantities into inventory" in preview["warnings"]
    assert "will restock 2 of SKU-1 to bin BIN-7" in preview["warnings"]
    assert "force" not in api.async_request.await_args_list[-1].kwargs["json"]


@pytest.mark.asyncio
async def test_version_mismatch_and_token_reuse(authenticated):
    api = _api("REQUESTED", version=1)
    with patch("tools.shipment_return_writes.get_api", return_value=api), patch("tools.shipment_return_writes.get_session", return_value=authenticated):
        preview = await update_return_status("return-1", "APPROVED")
        api.record["version"] = 2
        with pytest.raises(WriteError) as error:
            await update_return_status("return-1", "APPROVED", confirm=True, confirmation_token=preview["confirmation_token"])
        assert error.value.code == "RECORD_CHANGED"
        api.record["version"] = 1
        preview = await update_return_status("return-1", "APPROVED")
        token = preview["confirmation_token"]
        await update_return_status("return-1", "APPROVED", confirm=True, confirmation_token=token)
        with pytest.raises(WriteError) as error:
            await update_return_status("return-1", "APPROVED", confirm=True, confirmation_token=token)
        assert error.value.code == "TOKEN_USED"
    assert sum(call.args[0] == "PUT" for call in api.async_request.await_args_list) == 1
