"""Stock-transfer write tools backed by the PointNXT operations API."""
from __future__ import annotations

from typing import Any

from services.write_tools import WriteError, WriteToolSpec
from tools.orders import get_api

_BASE = "/operations/stock-transfer"
_STATUSES = {"DRAFT", "APPROVED", "SHIPPED", "PARTIALLY_RECEIVED", "RECEIVED", "CANCELLED"}

async def _stock_rows(warehouse: str, sku: str) -> list[dict[str, Any]]:
    response = await get_api().async_get("/operations/stock", params={"warehouseId": warehouse, "search": sku})
    data = response.get("data", response) if isinstance(response, dict) else {}
    rows = data.get("items", data.get("stocks", [])) if isinstance(data, dict) else []
    exact_sku = [row for row in rows if str(row.get("product", {}).get("sku") or "").casefold() == sku.casefold()]
    if exact_sku: return exact_sku
    return [row for row in rows if str(row.get("product", {}).get("code") or "").casefold() == sku.casefold()]

async def _product_stock(warehouse: str, product_id: str) -> list[dict[str, Any]]:
    response = await get_api().async_get("/operations/stock", params={"warehouseId": warehouse, "productId": product_id})
    data = response.get("data", response) if isinstance(response, dict) else {}
    return data.get("items", data.get("stocks", [])) if isinstance(data, dict) else []

async def _destination_bins(warehouse: str) -> list[dict[str, Any]]:
    response = await get_api().async_get("/operations/bin-location", params={"warehouseId": warehouse, "page": 1, "limit": 100})
    data = response.get("data", response) if isinstance(response, dict) else {}
    return data.get("items", data.get("binLocations", [])) if isinstance(data, dict) else []

def _blocked(row: dict[str, Any]) -> bool:
    # The repository exposes no canonical blocked field. Support the backend's
    # possible status spellings without treating absent fields as blocked.
    location = row.get("binLocation") or {}
    return str(location.get("status") or "").upper() == "BLOCKED"

async def _ship_plan(args, target):
    source = target.get("fromWarehouseId") or target.get("sourceWarehouseId")
    plans = []
    for requested in args.get("items") or []:
        line = await _find_line(target, requested["sku"]); product_id = str(line.get("productId") or line.get("product", {}).get("id")); quantity = requested.get("quantity_sent") or line.get("quantityRequested")
        rows = await _product_stock(source, product_id)
        warehouse_available = sum(float(row.get("quantityAvailable") or 0) for row in rows)
        if warehouse_available < quantity: raise WriteError("INSUFFICIENT_STOCK", f"Warehouse available quantity {warehouse_available} cannot cover {quantity} for {requested['sku']}.")
        candidates = [row for row in rows if (row.get("binLocationId") or (row.get("binLocation") or {}).get("id")) and not _blocked(row)]
        bin_id = requested.get("source_bin_location_id")
        if bin_id:
            chosen = next((row for row in candidates if str(row.get("binLocationId") or (row.get("binLocation") or {}).get("id")) == str(bin_id)), None)
            if chosen is None: raise WriteError("INVALID_BIN", f"Bin {bin_id} is not a usable bin in the source warehouse.")
            if float(chosen.get("quantityOnHand") or 0) < quantity: raise WriteError("INSUFFICIENT_STOCK", f"Bin {bin_id} has only {chosen.get('quantityOnHand', 0)} on hand; requested {quantity}.")
        else:
            covering = [row for row in candidates if float(row.get("quantityOnHand") or 0) >= quantity]
            if not covering:
                listing = [{"binLocationId":row.get("binLocationId") or (row.get("binLocation") or {}).get("id"),"quantityOnHand":row.get("quantityOnHand",0)} for row in candidates]
                raise WriteError("INSUFFICIENT_STOCK", f"No single bin covers {quantity} for {requested['sku']}; bins: {listing}")
            chosen = sorted(covering, key=lambda row: (-float(row.get("quantityOnHand") or 0), str(row.get("binLocationId") or (row.get("binLocation") or {}).get("id"))))[0]
        plans.append({"sku":requested["sku"],"transfer_item_id":line["id"],"product_id":product_id,"quantity_sent":quantity,"bin_id":chosen.get("binLocationId") or (chosen.get("binLocation") or {}).get("id"),"before":chosen.get("quantityOnHand",0),"after":float(chosen.get("quantityOnHand") or 0)-quantity})
    args["_ship_plan"] = plans
    return plans

async def _load_create(args, context):
    source = args["source_warehouse_id"]; destination = args["destination_warehouse_id"]
    if source == destination: raise WriteError("VALIDATION_ERROR", "Source and destination warehouses must be different.")
    resolved = []
    for item in args["items"]:
        rows = await _stock_rows(source, item["sku"])
        products = {str(row.get("productId") or row.get("product", {}).get("id")) for row in rows}
        if not products: raise WriteError("NOT_FOUND", f"SKU {item['sku']!r} was not found in the source warehouse.")
        if len(products) > 1: raise WriteError("AMBIGUOUS_ITEM", f"SKU {item['sku']!r} maps to multiple products.")
        available = sum(float(row.get("quantityAvailable") or 0) for row in rows)
        resolved.append({"sku": item["sku"], "product_id": next(iter(products)), "quantity": item["quantity"], "available": available})
    return {"id": "create", "version": "new", "source": source, "destination": destination, "resolved": resolved, "notes": args.get("notes")}

def _validate_create(args, target, context):
    for item in args["items"]:
        if not isinstance(item.get("quantity"), int) or item["quantity"] < 1: raise WriteError("VALIDATION_ERROR", "Transfer quantities must be integers >= 1.")

def _preview_create(args, target, context):
    warnings = [f"Requested quantity for {item['sku']} exceeds available stock; creation doesn't reserve stock; SHIP will fail unless stock is available then" for item in target["resolved"] if item["quantity"] > item["available"]]
    return {"summary":"Create stock transfer","source_warehouse_id":target["source"],"destination_warehouse_id":target["destination"],"resolved_items":target["resolved"],"warnings":warnings,"side_effects":["no stock changes on creation"]}

async def _execute_create(args, target, context):
    payload = {"fromWarehouseId":target["source"],"toWarehouseId":target["destination"],"transferItems":[{"productId":item["product_id"],"quantityRequested":item["quantity"]} for item in target["resolved"]]}
    if args.get("notes") is not None: payload["notes"] = args["notes"]
    return await get_api().async_post(_BASE, payload, retry=False)

CREATE_STOCK_TRANSFER_SPEC = WriteToolSpec("create_stock_transfer", "Preview and confirm creation of a stock transfer. Creation does not reserve stock.", {"type":"object","properties":{"source_warehouse_id":{"type":"string","description":"Source warehouse UUID."},"destination_warehouse_id":{"type":"string","description":"Destination warehouse UUID."},"items":{"type":"array","description":"SKU and quantity lines.","items":{"type":"object","properties":{"sku":{"type":"string","description":"Exact SKU."},"quantity":{"type":"integer","description":"Quantity at least one."}},"required":["sku","quantity"]}},"notes":{"type":"string","description":"Optional transfer notes."}},"required":["source_warehouse_id","destination_warehouse_id","items"]}, True, False, _load_create, _validate_create, _preview_create, _execute_create)

async def _load_update(args, context):
    response = await get_api().async_get(f"{_BASE}/{args['transfer_id']}")
    target = response.get("data", response) if isinstance(response, dict) else {}
    if not target.get("id"): raise WriteError("NOT_FOUND", "Stock transfer was not found.")
    if target.get("version") is not None and target.get("status") is not None and "|status:" not in str(target["version"]):
        target["version"] = f"{target['version']}|status:{target['status']}"
    return target

def _lines(target): return target.get("transferItems") or target.get("items") or []

async def _find_line(target, sku):
    lines = _lines(target)
    matches = [line for line in lines if isinstance(line.get("product"), dict) and str(line["product"].get("sku") or "").casefold() == sku.casefold()]
    if not matches: matches = [line for line in lines if isinstance(line.get("product"), dict) and str(line["product"].get("code") or "").casefold() == sku.casefold()]
    if not matches and any(not isinstance(line.get("product"), dict) for line in lines):
        response = await get_api().async_get("/operations/stock", params={"search": sku})
        data = response.get("data", response) if isinstance(response, dict) else {}
        rows = data.get("items", data.get("stocks", [])) if isinstance(data, dict) else []
        product_ids = {str(row.get("productId")) for row in rows if str((row.get("product") or {}).get("sku") or "").casefold() == sku.casefold() and row.get("productId") is not None}
        if len(product_ids) == 1:
            matches = [line for line in lines if str(line.get("productId") or "") in product_ids]
    if len(matches) != 1: raise WriteError("AMBIGUOUS_ITEM" if matches else "NOT_FOUND", f"SKU {sku!r} could not be resolved uniquely on the transfer.")
    return matches[0]

def _find_line_preview(target, sku):
    lines = _lines(target)
    matches = [line for line in lines if isinstance(line.get("product"), dict) and str(line["product"].get("sku") or "").casefold() == sku.casefold()]
    if not matches: matches = [line for line in lines if isinstance(line.get("product"), dict) and str(line["product"].get("code") or "").casefold() == sku.casefold()]
    return matches[0] if len(matches) == 1 else {}

async def _validate_update(args, target, context):
    action = args["action"].upper(); status = str(target.get("status") or "").upper()
    allowed = {"EDIT":{"DRAFT"},"APPROVE":{"DRAFT"},"CANCEL":{"DRAFT","APPROVED"},"SHIP":{"APPROVED"},"RECEIVE":{"SHIPPED","PARTIALLY_RECEIVED"}}
    if action not in allowed: raise WriteError("VALIDATION_ERROR", "Invalid transfer action.")
    if status not in allowed[action]: raise WriteError("INVALID_STATE", f"Cannot {action} transfer in status {status}.")
    if action == "SHIP": await _ship_plan(args, target)
    if action == "RECEIVE":
        bins = await _destination_bins(target.get("toWarehouseId") or target.get("destinationWarehouseId"))
        by_id = {str(item.get("id")): item for item in bins}
        for item in args.get("items") or []:
            bin_row = by_id.get(str(item.get("target_bin_location_id")))
            if not bin_row or str(bin_row.get("warehouseId")) != str(target.get("toWarehouseId") or target.get("destinationWarehouseId")):
                raise WriteError("INVALID_BIN", f"Target bin {item.get('target_bin_location_id')} is not in the destination warehouse.")
            if str(bin_row.get("status") or "").upper() == "BLOCKED": raise WriteError("INVALID_BIN", f"Target bin {item.get('target_bin_location_id')} is BLOCKED.")
            if str(bin_row.get("status") or "").upper() in {"FULL", "RESERVED"}: args.setdefault("_warnings", []).append(f"Target bin {item.get('target_bin_location_id')} is {str(bin_row.get('status')).upper()}.")
            line = await _find_line(target, item["sku"]); sent = int(line.get("quantitySent") or 0); received = int(line.get("quantityReceived") or 0); total = item["received_total"]
            if total < received or total > sent: raise WriteError("INVALID_QUANTITY", f"Received total for {item['sku']} must be between {received} and {sent}.")
        # Destination-bin ownership/status is checked by the async loader below.

def _preview_update(args, target, context):
    action = args["action"].upper(); warnings = []
    if action == "SHIP":
        warnings.append("SHIP is irreversible: the transfer can't be cancelled after this")
        sent = {item["sku"].casefold() for item in args.get("items") or []}
        if any(str(line.get("sku") or line.get("product", {}).get("sku") or "").casefold() not in sent for line in _lines(target)): warnings.append("the unshipped quantity can never be shipped on this transfer")
    if action == "RECEIVE" and any(item["received_total"] < int(_find_line_preview(target,item["sku"]).get("quantitySent") or 0) for item in args.get("items") or []): warnings.append("the transfer stays PARTIALLY_RECEIVED; shortages or damage can't be recorded or closed in PointNXT")
    warnings.extend(args.get("_warnings", []))
    result = {"summary":f"{action} stock transfer {target['id']}","current_status":target.get("status"),"warnings":warnings,"items":args.get("items",[]),"note":"transfer item lists are replaced on EDIT" if action == "EDIT" else "no stock changes" if action in {"APPROVE","CANCEL"} else None}
    if action == "SHIP": result["source_stock_before_after"] = args.get("_ship_plan", [])
    return result

async def _execute_update(args, target, context):
    action = args["action"].upper(); tid = target["id"]
    if action == "EDIT":
        lines = [await _find_line(target, item["sku"]) for item in args.get("items") or []]
        payload = {"notes":args.get("notes"),"transferItems":[{"productId":line.get("productId") or line.get("product",{}).get("id"),"quantityRequested":item["quantity"]} for item, line in zip(args.get("items") or [], lines)]}
        payload = {key:value for key,value in payload.items() if value is not None}
        return await get_api().async_request("PUT", f"{_BASE}/{tid}", json=payload, retry=False)
    endpoint = {"APPROVE":"approve","CANCEL":"cancel","SHIP":"ship","RECEIVE":"receive"}[action]
    if action == "SHIP":
        plans = await _ship_plan(args, target)
        payload = {"items":[{"transferItemId":item["transfer_item_id"],"sourceBinLocationId":item["bin_id"],"quantitySent":item["quantity_sent"]} for item in plans]}
    elif action == "RECEIVE":
        lines = [await _find_line(target, item["sku"]) for item in args.get("items") or []]
        payload = {"items":[{"transferItemId":line["id"],"targetBinLocationId":item["target_bin_location_id"],"quantityReceived":item["received_total"]} for item, line in zip(args.get("items") or [], lines)]}
    else: payload = None
    return await get_api().async_request("POST", f"{_BASE}/{tid}/{endpoint}", **({"json":payload} if payload is not None else {}), retry=False)

UPDATE_STOCK_TRANSFER_SPEC = WriteToolSpec("update_stock_transfer", "Preview and confirm an edit, approval, cancellation, shipment, or receipt of a stock transfer.", {"type":"object","properties":{"transfer_id":{"type":"string","description":"Stock transfer UUID."},"action":{"type":"string","enum":["EDIT","APPROVE","CANCEL","SHIP","RECEIVE"],"description":"Transfer action."},"notes":{"type":"string","description":"Replacement notes for EDIT."},"items":{"type":"array","description":"Action-specific SKU lines.","items":{"type":"object","properties":{"sku":{"type":"string","description":"Transfer line SKU."},"quantity":{"type":"integer","description":"Replacement requested quantity for EDIT."},"quantity_sent":{"type":"integer","description":"Quantity to ship."},"source_bin_location_id":{"type":"string","description":"Source bin UUID."},"received_total":{"type":"integer","description":"Cumulative quantity received so far."},"target_bin_location_id":{"type":"string","description":"Destination bin UUID."}}}},"confirm":{"type":"boolean","description":"Commit the previewed transfer action."},"confirmation_token":{"type":"string","description":"Signed preview token."},"idempotency_key":{"type":"string","description":"Idempotency key."}},"required":["transfer_id","action"]}, True, True, _load_update, _validate_update, _preview_update, _execute_update)
