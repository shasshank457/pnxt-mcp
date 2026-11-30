from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.auth_session import AuthSession
from services.write_tools import WriteError
from tools.operations import retry_delivery
from tools.shipment_return_writes import resolve_ndr


def _api(record, post_result=None, post_error=None):
    api = MagicMock()
    async def request(method, endpoint, **kwargs):
        if method == "GET": return {"data": [dict(record)]}
        if post_error: raise post_error
        return post_result if post_result is not None else {"carrier": "ok"}
    api.async_request = AsyncMock(side_effect=request)
    return api


@pytest.fixture
def session():
    return AuthSession("token", "refresh", "tenant-1", user_id="user-1")


@pytest.mark.asyncio
async def test_reattempt_happy_path_and_payload(session):
    record = {"source":"STORED","shipmentId":"ship-1","awb":"AWB-1","courierName":"Shiprocket","attempts":2,"ndrStatus":"OPEN","reason":"CUSTOMER_UNAVAILABLE"}
    api = _api(record, {"provider":"accepted"})
    with patch("tools.shipment_return_writes.get_api", return_value=api), patch("tools.shipment_return_writes.get_session", return_value=session):
        preview = await resolve_ndr(shipment_id="ship-1", action="REATTEMPT", reattempt_date="2099-01-01", updated_phone="999", updated_address={"address_line1":"New"}, remarks="retry")
        result = await resolve_ndr(shipment_id="ship-1", action="REATTEMPT", reattempt_date="2099-01-01", updated_phone="999", updated_address={"address_line1":"New"}, remarks="retry", confirm=True, confirmation_token=preview["confirmation_token"])
    assert api.async_request.await_args_list[-1].kwargs["json"] == {"address":"New", "address2":None, "phone":"999", "deferredDate":"2099-01-01", "comment":"retry"}
    assert preview["warnings"] == ["sent to the courier only; the order's saved address is not updated"]
    assert result["courier_response"] == {"provider":"accepted"}
    assert api.async_request.await_args_list[-1].args[1] == "/api/v1/operations/shipments/ndr/ship-1/reattempt"


@pytest.mark.asyncio
async def test_reattempt_without_date_omits_deferred_date(session):
    api = _api({"shipmentId":"ship-1","courierName":"Shiprocket","ndrStatus":"OPEN"}, {"ok": True})
    with patch("tools.shipment_return_writes.get_api", return_value=api), patch("tools.shipment_return_writes.get_session", return_value=session):
        preview = await resolve_ndr(shipment_id="ship-1", action="REATTEMPT")
        await resolve_ndr(shipment_id="ship-1", action="REATTEMPT", confirm=True, confirmation_token=preview["confirmation_token"])
    assert "deferredDate" not in api.async_request.await_args_list[-1].kwargs["json"]


@pytest.mark.asyncio
async def test_ndr_missing_null_live_and_non_actionable_rejected(session):
    for record, code in [({"source":"LIVE","shipmentId":None,"ndrStatus":"OPEN"}, "INVALID_NDR_STATE"), ({"source":"STORED","shipmentId":"other","ndrStatus":"OPEN"}, "INVALID_NDR_STATE"), ({"source":"STORED","shipmentId":"ship-1","ndrStatus":"CLOSED"}, "INVALID_NDR_STATE")]:
        with patch("tools.shipment_return_writes.get_api", return_value=_api(record)), patch("tools.shipment_return_writes.get_session", return_value=session):
            with pytest.raises(WriteError) as error:
                await resolve_ndr(shipment_id="ship-1", action="REATTEMPT", reattempt_date="2099-01-01")
            assert error.value.code == code


@pytest.mark.asyncio
async def test_courier_preview_checks_and_unknown_warns(session):
    with patch("tools.shipment_return_writes.get_api", return_value=_api({"shipmentId":"ship-1","courierName":"Delhivery","ndrStatus":"OPEN"})), patch("tools.shipment_return_writes.get_session", return_value=session):
        with pytest.raises(WriteError, match="Delhivery"):
            await resolve_ndr(shipment_id="ship-1", action="REATTEMPT", reattempt_date="2099-01-01")
    api = _api({"shipmentId":"ship-1","ndrStatus":"OPEN"})
    with patch("tools.shipment_return_writes.get_api", return_value=api), patch("tools.shipment_return_writes.get_session", return_value=session):
        preview = await resolve_ndr(shipment_id="ship-1", action="REATTEMPT", reattempt_date="2099-01-01")
    assert any("may reject" in warning for warning in preview["warnings"])


@pytest.mark.asyncio
async def test_backend_unsupported_status_change_and_token_reuse(session):
    error = RuntimeError("shipment.error.ndrActionUnsupported")
    record = {"shipmentId":"ship-1","courierName":"Shiprocket","ndrStatus":"OPEN"}
    api = _api(record, post_error=error)
    with patch("tools.shipment_return_writes.get_api", return_value=api), patch("tools.shipment_return_writes.get_session", return_value=session):
        preview = await resolve_ndr(shipment_id="ship-1", action="REATTEMPT", reattempt_date="2099-01-01")
        with pytest.raises(WriteError, match="unsupported"):
            await resolve_ndr(shipment_id="ship-1", action="REATTEMPT", reattempt_date="2099-01-01", confirm=True, confirmation_token=preview["confirmation_token"])
    api = _api(record, {"ok": True})
    with patch("tools.shipment_return_writes.get_api", return_value=api), patch("tools.shipment_return_writes.get_session", return_value=session):
        preview = await resolve_ndr(shipment_id="ship-1", action="REATTEMPT", reattempt_date="2099-01-01")
        await resolve_ndr(shipment_id="ship-1", action="REATTEMPT", reattempt_date="2099-01-01", confirm=True, confirmation_token=preview["confirmation_token"])
        with pytest.raises(WriteError, match="used"):
            await resolve_ndr(shipment_id="ship-1", action="REATTEMPT", reattempt_date="2099-01-01", confirm=True, confirmation_token=preview["confirmation_token"])
    assert sum(call.args[0] == "POST" for call in api.async_request.await_args_list) == 1


@pytest.mark.asyncio
async def test_ndr_status_changed_between_preview_and_commit_rejected(session):
    record = {"shipmentId":"ship-1","courierName":"Shiprocket","ndrStatus":"OPEN"}
    api = _api(record, {"ok": True})
    with patch("tools.shipment_return_writes.get_api", return_value=api), patch("tools.shipment_return_writes.get_session", return_value=session):
        preview = await resolve_ndr(shipment_id="ship-1", action="REATTEMPT", reattempt_date="2099-01-01")
        record["ndrStatus"] = "COMPLETED"
        with pytest.raises(WriteError, match="not actionable"):
            await resolve_ndr(shipment_id="ship-1", action="REATTEMPT", reattempt_date="2099-01-01", confirm=True, confirmation_token=preview["confirmation_token"])
    assert not any(call.args[0] == "POST" for call in api.async_request.await_args_list)


@pytest.mark.asyncio
async def test_rto_contact_and_retry_delegation(session):
    api = _api({"shipmentId":"ship-1","courierName":"Shiprocket","ndrStatus":"OPEN"})
    with patch("tools.shipment_return_writes.get_api", return_value=api), patch("tools.shipment_return_writes.get_session", return_value=session):
        for action, message in [("RTO", "RTO-initiation"), ("CONTACT_CUSTOMER", "customer-contact")]:
            with pytest.raises(WriteError, match=message):
                await resolve_ndr(shipment_id="ship-1", action=action)
    with patch("tools.shipment_return_writes.resolve_ndr", new=AsyncMock(return_value={"status":"preview"})) as delegated:
        result = await retry_delivery("100", shipment_id="ship-1")
    assert result["status"] == "preview"
    delegated.assert_awaited_once()
    assert delegated.await_args.kwargs.get("reattempt_date") is None
