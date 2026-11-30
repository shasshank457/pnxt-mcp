from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.auth_session import AuthSession
from services.pointnxt_api import PointNXTAPI
from services.write_tools import WriteContext
from tools.shipment_return_writes import _protocol


def test_pointnxt_final_url_uses_single_v1_prefix(monkeypatch):
    import services.pointnxt_api as module
    monkeypatch.setattr(module, "POINTNXT_BASE_URL", "https://api.pointnxt.com/v1")
    api = PointNXTAPI()
    assert f"{api.base_url}/commerce/orders/order-1" == "https://api.pointnxt.com/v1/commerce/orders/order-1"
    assert f"{api.base_url}/operations/shipments/ndr/ship-1/reattempt" == "https://api.pointnxt.com/v1/operations/shipments/ndr/ship-1/reattempt"


@pytest.mark.asyncio
async def test_new_write_commit_masks_nested_courier_response():
    import tools.shipment_return_writes as module
    session = AuthSession("token", "refresh", "tenant-1", user_id="user-1")
    with patch.object(module, "get_session", return_value=session):
        preview = await _protocol("mask_test", {"confirm":False}, {"id":"x","version":"v1"}, {"summary":"x"}, "capability")
        result = await _protocol("mask_test", {"confirm":True,"confirmation_token":preview["confirmation_token"]}, {"id":"x","version":"v1"}, {"summary":"x"}, "capability", execute=AsyncMock(return_value={"customer":{"name":"Alice","phone":"9999999999","email":"a@example.com","address":"Secret"},"tenantId":"tenant-secret"}))
    response = result["courier_response"]
    assert response["customer"]["name"] != "Alice"
    assert response["customer"]["phone"] != "9999999999"
    assert response["customer"]["email"] != "a@example.com"
    assert "tenantId" not in response
