"""Validated, two-phase shipment and return write tools.

The current PointNXT API exposes the read models used here, but no dedicated
mutation endpoints for these three operations.  Consequently commits fail
closed with an explicit unsupported response after all safety checks pass.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import time
from datetime import date, datetime, timezone
from typing import Any
from uuid import uuid4

from config import DEV_MODE, POINTNXT_ACCESS_TOKEN, POINTNXT_TENANT_ID, PNXT_CONFIRMATION_TTL_SECONDS, confirmation_secret_for_runtime
from services.auth_session import get_session
from services.response_safety import sanitize_public_response
from services.write_tools import ConfirmationTokenManager, InMemoryWriteStateStore, WriteContext, WriteError
from tools.orders import get_api, get_order_by_id, get_orders

_store = InMemoryWriteStateStore()
_tokens = ConfirmationTokenManager(confirmation_secret_for_runtime(), PNXT_CONFIRMATION_TTL_SECONDS)
_OMITTED = "__PNXT_OMITTED__"
_NDR_STATES = {"NDR", "UNDELIVERED", "DELIVERY_FAILED", "FAILED_DELIVERY", "OUT_FOR_DELIVERY_FAILED"}
_ACTIONABLE_NDR_STATUSES = {"OPEN", "REATTEMPT_REQUESTED", "RESCHEDULED"}
_RETURN_FLOW = {
    "REQUESTED": {"APPROVED", "REJECTED", "CANCELLED"},
    "APPROVED": {"RETURN_LABEL_CREATED", "RETURN_SHIPPED", "RETURN_RECEIVED", "CANCELLED"},
    "RETURN_LABEL_CREATED": {"RETURN_SHIPPED", "CANCELLED"},
    "RETURN_SHIPPED": {"RETURN_RECEIVED", "CANCELLED"},
    "RETURN_RECEIVED": {"INSPECTING", "COMPLETED", "REJECTED"},
    "INSPECTING": {"COMPLETED", "REJECTED"},
}
_RETURN_STATUSES = set(_RETURN_FLOW) | {"REJECTED", "CANCELLED", "COMPLETED"}
_logger = logging.getLogger(__name__)

def _auth() -> tuple[str, str]:
    session = get_session()
    dev = DEV_MODE and bool(POINTNXT_ACCESS_TOKEN and POINTNXT_TENANT_ID)
    if not (session and session.is_authenticated()) and not dev:
        raise WriteError("AUTH_REQUIRED", "Sign in to PointNXT before using write tools.")
    tenant = (session.get_tenant_id() if session else None) or POINTNXT_TENANT_ID or "default-tenant"
    user = ((session.user_id or session.email) if session else None) or "dev-user"
    return str(user), str(tenant)

def _text(value: Any, name: str, required: bool = False) -> str | None:
    if value is None or value == _OMITTED:
        if required: raise WriteError("VALIDATION_ERROR", f"{name} is required.")
        return None
    if not isinstance(value, str) or not value.strip():
        raise WriteError("VALIDATION_ERROR", f"{name} must be a non-empty string.")
    if re.search(r"[\x00-\x1f\x7f]", value): raise WriteError("VALIDATION_ERROR", f"{name} contains control characters.")
    return value.strip()

async def _order(ref: str) -> dict[str, Any]:
    key = ref.strip().lstrip("#")
    try:
        result = await get_order_by_id(key)
        order = result.get("data", result) if isinstance(result, dict) else {}
        if order.get("id"): return order
    except Exception:
        pass
    result = await get_orders(limit=1, page=1, order_no=key)
    items = result.get("data", {}).get("items", []) or []
    if not items: raise WriteError("NOT_FOUND", f"Order or shipment {ref!r} was not found.")
    return items[0]

async def _find_ndr(shipment_id: str) -> dict[str, Any]:
    response = await get_api().async_request("GET", "/operations/shipments/ndr", retry=False, timeout=20)
    records = response.get("data", response) if isinstance(response, dict) else response
    if isinstance(records, dict):
        records = records.get("items", records.get("records", []))
    records = records if isinstance(records, list) else []
    for record in records:
        if not isinstance(record, dict):
            continue
        if record.get("source") == "LIVE" and not record.get("shipmentId"):
            continue
        if str(record.get("shipmentId") or "") == str(shipment_id):
            return record
    raise WriteError("INVALID_NDR_STATE", "The shipment has no open NDR.", details={"shipment_id": shipment_id})

def _version(obj: dict[str, Any]) -> str:
    return str(obj.get("version") or obj.get("updatedAt") or obj.get("updated_at") or obj.get("status") or obj.get("shipStatus") or "0")

async def _protocol(tool: str, args: dict[str, Any], target: dict[str, Any], preview: dict[str, Any], capability: str, execute=None) -> dict[str, Any]:
    user, tenant = _auth(); version = _version(target)
    request_args = {key: value for key, value in args.items() if key not in {"confirm", "confirmation_token", "idempotency_key"}}
    args_hash = hashlib.sha256(json.dumps(request_args, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    spec = type("Spec", (), {"name": tool})(); ctx = WriteContext(user, tenant)
    if not args.get("confirm"):
        token, payload = _tokens.issue(spec, request_args, {"id": str(target.get("id")), "version": version}, ctx)
        result = {"status":"preview", "action":tool, **preview, "target_version":version, "confirmation_token":token, "expires_at":datetime.fromtimestamp(payload["expires_at"], timezone.utc).isoformat(), "instructions":f"Call {tool} again with confirm=true and confirmation_token to commit."}
        _logger.info("pointnxt_write_audit", extra={"tool":tool,"phase":"preview","user_id":user,"tenant_id":tenant,"target_id":target.get("id")})
        return sanitize_public_response(result)
    token = args.get("confirmation_token")
    if not isinstance(token, str) or not token: raise WriteError("CONFIRMATION_REQUIRED", "Set confirm=true and provide confirmation_token from preview.")
    key = args.get("idempotency_key")
    if key:
        cached = _store.get_idempotency(user, tool, key)
        if cached:
            if cached["args_hash"] != args_hash: raise WriteError("IDEMPOTENCY_CONFLICT", "The idempotency key was used with different arguments.")
            return copy.deepcopy(cached["result"])
    payload = _tokens.verify(token)
    if payload.get("tool") != tool or payload.get("user_id") != user or payload.get("tenant_id") != tenant: raise WriteError("TOKEN_INVALID", "The confirmation token does not belong to this request.")
    if payload.get("args_hash") != args_hash: raise WriteError("ARGS_CHANGED", "Arguments changed since preview; request a new preview.")
    if payload.get("target_id") != str(target.get("id")) or payload.get("target_version") != version: raise WriteError("RECORD_CHANGED", "The record changed since preview; request a new preview.")
    if not _store.consume_nonce(payload["nonce"], payload["expires_at"]): raise WriteError("TOKEN_USED", "The confirmation token has already been used.")
    if execute is None:
        result = {"status":"unsupported", "action":tool, "supported":False, "capability":capability, "message":f"PointNXT does not expose {capability}; no action was performed.", "audit_id":str(uuid4())}
    else:
        try:
            courier_response = await execute()
        except Exception as error:
            text = str(error)
            if "ndrActionUnsupported" in text:
                raise WriteError("UNSUPPORTED_OPERATION", "NDR reattempt is unsupported for this courier.", details={"backend_code":"shipment.error.ndrActionUnsupported"}) from error
            raise
        result = {"status":"committed", "action":tool, "supported":True, "courier_response":courier_response, "audit_id":str(uuid4())}
    _logger.info("pointnxt_write_audit", extra={"tool":tool,"phase":"commit","user_id":user,"tenant_id":tenant,"target_id":target.get("id"),"outcome":result.get("status")})
    result = sanitize_public_response(result)
    if key: _store.put_idempotency(user, tool, key, args_hash, result, time.time()+86400)
    return result

async def resolve_ndr(shipment_id=None, order_reference=None, action=None, reattempt_date=None, updated_phone=None, updated_address=None, remarks=None, confirm=False, confirmation_token=None, idempotency_key=None):
    user, _ = _auth(); action = _text(action, "action", True).upper()
    sid = _text(shipment_id, "shipment_id")
    if not sid:
        ref = _text(order_reference, "order_reference", True)
        order = await _order(ref)
        shipments = order.get("shipments") or []
        if len(shipments) != 1:
            raise WriteError("AMBIGUOUS_SHIPMENT", "Provide shipment_id when the order has zero or multiple shipments.")
        sid = str(shipments[0].get("id") or shipments[0].get("shipmentId") or "")
    if not sid:
        raise WriteError("SHIPMENT_NOT_FOUND", "A valid shipment ID is required.")
    if action not in {"REATTEMPT","RTO","CONTACT_CUSTOMER"}: raise WriteError("VALIDATION_ERROR", "action must be REATTEMPT, RTO, or CONTACT_CUSTOMER.")
    if reattempt_date is not None and reattempt_date != _OMITTED:
        try: d = date.fromisoformat(_text(reattempt_date, "reattempt_date"));
        except Exception: raise WriteError("VALIDATION_ERROR", "reattempt_date must be an ISO date.")
        if action == "REATTEMPT" and d < date.today(): raise WriteError("VALIDATION_ERROR", "reattempt_date must be today or later.")
    if action != "REATTEMPT" and any(v not in (None, _OMITTED) for v in (reattempt_date, updated_phone, updated_address)): raise WriteError("VALIDATION_ERROR", "reattempt_date and updated fields are only valid for REATTEMPT.")
    record = await _find_ndr(sid)
    ndr_status = record.get("ndrStatus")
    if ndr_status not in _ACTIONABLE_NDR_STATUSES:
        raise WriteError("INVALID_NDR_STATE", f"The shipment NDR is not actionable (ndrStatus={ndr_status!r}).", details={"ndr_status": ndr_status})
    courier = record.get("courierName")
    if not courier:
        try:
            order = await _order(sid)
            shipment = next((s for s in order.get("shipments", []) if str(s.get("id") or s.get("shipmentId")) == sid), {})
            courier = shipment.get("courierName") or shipment.get("courier") or shipment.get("courierId")
        except Exception:
            courier = None
    if courier and "shiprocket" not in str(courier).lower():
        raise WriteError("UNSUPPORTED_OPERATION", f"NDR reattempt is unsupported for courier {courier}.", details={"courier": courier})
    if action == "RTO":
        raise WriteError("UNSUPPORTED_OPERATION", "NDR RTO is unsupported: no courier RTO-initiation endpoint.")
    if action == "CONTACT_CUSTOMER":
        raise WriteError("UNSUPPORTED_OPERATION", "NDR customer contact is unsupported: no customer-contact endpoint.")
    if action != "REATTEMPT":
        raise WriteError("VALIDATION_ERROR", "action must be REATTEMPT, RTO, or CONTACT_CUSTOMER.")
    payload = {}
    if updated_address not in (None, _OMITTED):
        if not isinstance(updated_address, dict):
            raise WriteError("VALIDATION_ERROR", "updated_address must be an object.")
        payload["address"] = updated_address.get("address") or updated_address.get("address_line1")
        payload["address2"] = updated_address.get("address2") or updated_address.get("address_line2")
    if updated_phone not in (None, _OMITTED): payload["phone"] = _text(updated_phone, "updated_phone")
    if reattempt_date not in (None, _OMITTED): payload["deferredDate"] = reattempt_date
    if remarks not in (None, _OMITTED): payload["comment"] = _text(remarks, "remarks")
    args = {"shipment_id":sid,"action":action,"reattempt_date":reattempt_date,"updated_phone":updated_phone,"updated_address":updated_address,"remarks":remarks,"confirm":confirm,"confirmation_token":confirmation_token,"idempotency_key":idempotency_key}
    warnings = []
    if not courier:
        warnings.append("courier could not be determined; the backend may reject the reattempt")
    if updated_address not in (None, _OMITTED) or updated_phone not in (None, _OMITTED): warnings.append("sent to the courier only; the order's saved address is not updated")
    preview = {"shipment_id":sid,"awb":record.get("awb") or record.get("awbNo") or record.get("awb_code"),"courier":courier,"attempts":record.get("attempts") or record.get("attemptNumber"),"ndr_status":ndr_status,"ndr_reason":record.get("reason"),"action":action,"courier_payload":payload,"warnings":warnings}
    async def execute():
        result = await get_api().async_request("POST", f"/operations/shipments/ndr/{sid}/reattempt", json=payload, retry=False)
        return result
    return await _protocol("resolve_ndr", args, {"id":sid,"version":ndr_status}, preview, "an NDR reattempt endpoint", execute=execute)

async def update_return_status(return_id, new_status, reason=None, notes=None, items=None, confirm=False, confirmation_token=None, idempotency_key=None):
    rid = _text(return_id, "return_id", True)
    status = _text(new_status, "new_status", True).upper()
    if status not in _RETURN_STATUSES:
        raise WriteError("VALIDATION_ERROR", f"Invalid new_status. Valid values: {', '.join(sorted(_RETURN_STATUSES))}.")
    api = get_api()
    response = await api.async_request("GET", f"/commerce/returns/{rid}", retry=False)
    target = response.get("data", response) if isinstance(response, dict) else {}
    if not isinstance(target, dict) or not target.get("id"):
        raise WriteError("NOT_FOUND", f"Return {rid!r} was not found.")
    current = str(target.get("status") or "").upper()
    nexts = _RETURN_FLOW.get(current, set())
    if status not in nexts:
        raise WriteError("ILLEGAL_TRANSITION", f"Cannot move return from {current or 'unknown'} to {status}.", details={"allowed_next_statuses": sorted(nexts)})
    backend_items = []
    stock_impact = []
    for index, item in enumerate(items or []):
        if not isinstance(item, dict):
            raise WriteError("VALIDATION_ERROR", f"items[{index}] must be an object.")
        received = item.get("quantity_received")
        accepted = item.get("quantity_accepted")
        rejected = item.get("quantity_rejected")
        if any(not isinstance(value, int) or value < 0 for value in (received, accepted, rejected)):
            raise WriteError("VALIDATION_ERROR", f"items[{index}] quantities must be non-negative integers.")
        if received != accepted + rejected:
            raise WriteError("VALIDATION_ERROR", f"items[{index}] quantity_received must equal quantity_accepted + quantity_rejected.")
        mapping = {"quantity_received":"quantityReceived", "quantity_accepted":"quantityAccepted", "quantity_rejected":"quantityRejected", "quality_check_status":"qualityCheckStatus", "grade_on_receipt":"gradeOnReceipt", "condition_on_receipt":"conditionOnReceipt", "inspection_notes":"inspectionNotes", "restored_to_bin_id":"restoredToBinId", "putaway_completed":"putawayCompleted", "sku":"sku"}
        mapped = {camel: item[key] for key, camel in mapping.items() if key in item and item[key] is not None}
        backend_items.append(mapped)
        if item.get("putaway_completed"):
            stock_impact.append(f"will restock {accepted} of {item.get('sku', 'item')} to bin {item.get('restored_to_bin_id', 'unspecified')}")
    args = {"return_id":rid,"new_status":status,"reason":reason,"notes":notes,"items":items or [],"confirm":confirm,"confirmation_token":confirmation_token,"idempotency_key":idempotency_key}
    warnings = ["will restock all accepted quantities into inventory"] if status == "COMPLETED" else []
    warnings.extend(stock_impact)
    payload = {key:value for key,value in {"status":status,"reason":reason,"notes":notes,"items":backend_items}.items() if value is not None and value != []}
    return await _protocol("update_return_status", args, target, {"return_id":rid,"current_status":current,"new_status":status,"items":items or [],"stock_impact":warnings,"warnings":warnings,"enum_note":"qualityCheckStatus, gradeOnReceipt, and conditionOnReceipt are accepted as strings because no backend schema enum was available in this repository."}, "a return update endpoint", execute=lambda: api.async_request("PUT", f"/commerce/returns/{rid}", json=payload, retry=False))

async def raise_shipment_claim(shipment_id, claim_type, claim_amount, description, evidence_urls=None, confirm=False, confirmation_token=None, idempotency_key=None):
    sid=_text(shipment_id,"shipment_id",True); typ=_text(claim_type,"claim_type",True).upper(); desc=_text(description,"description",True)
    if typ not in {"LOST","DAMAGED","TAMPERED","WRONG_ITEM"}: raise WriteError("VALIDATION_ERROR","Invalid claim_type.")
    if not isinstance(claim_amount,(int,float)) or claim_amount<=0: raise WriteError("VALIDATION_ERROR","claim_amount must be greater than zero.")
    evidence_urls=evidence_urls or []
    if typ in {"DAMAGED","TAMPERED"} and not evidence_urls: raise WriteError("VALIDATION_ERROR","At least one evidence URL is required for this claim type.")
    order=await _order(sid); ships=order.get("shipments") or []; target=next((s for s in ships if str(s.get("id") or s.get("shipmentId"))==sid),None)
    if not target: raise WriteError("SHIPMENT_NOT_FOUND",f"Shipment {sid!r} was not found.")
    courier=target.get("courierId") or target.get("courierName") or target.get("courier")
    if not courier: raise WriteError("INELIGIBLE","A courier must be assigned before raising a claim.")
    value=target.get("declaredValue") or target.get("invoiceValue") or order.get("totalAmount")
    if isinstance(value,(int,float)) and claim_amount>value: raise WriteError("INVALID_AMOUNT","claim_amount cannot exceed the declared or invoice value.")
    args={"shipment_id":sid,"claim_type":typ,"claim_amount":claim_amount,"description":desc,"evidence_urls":evidence_urls}
    return await _protocol("raise_shipment_claim",args,{**target,"id":sid},{"shipment_id":sid,"courier":courier,"declared_value":value,"claim_payload":args,"claim_deadline":target.get("claimDeadline")},"a shipment-claim creation endpoint")
