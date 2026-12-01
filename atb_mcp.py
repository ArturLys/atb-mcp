"""Unofficial FastMCP server for ATB Market search, store pickup, promos, cart, and receipts."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import warnings
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.fastmcp import FastMCP

warnings.filterwarnings("ignore", message=".*Proactor event loop.*")

from atb_api import AsyncAtbClient, AtbError, AtbProduct  # noqa: E402
from atb_api.render import (  # noqa: E402
    cart_to_markdown,
    categories_to_markdown,
    categories_to_html,
    product_to_html,
    products_to_html,
    promos_to_markdown,
    shops_to_html,
    shops_to_markdown,
)

_WEIGHT_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(кг|kg|г|гр|g|л|l|мл|ml)\b",
    re.IGNORECASE,
)


def extract_unit_price(p: AtbProduct) -> str | None:
    """Compute normalized UAH/kg or UAH/L from title weight/volume when available."""
    price = p.current_price
    if not price or price <= 0:
        return None
    m = _WEIGHT_RE.search(p.title or "")
    if not m:
        return None
    qty = float(m.group(1).replace(",", "."))
    u = m.group(2).lower()
    if qty <= 0:
        return None
    if u in ("кг", "kg"):
        return f"{price / qty:.2f} UAH/kg"
    if u in ("г", "гр", "g"):
        return f"{price / (qty / 1000.0):.2f} UAH/kg"
    if u in ("л", "l"):
        return f"{price / qty:.2f} UAH/L"
    if u in ("мл", "ml"):
        return f"{price / (qty / 1000.0):.2f} UAH/L"
    return None


def _format_products_ai(
    products: list[AtbProduct],
    *,
    header: str,
    store_label: str = "",
    output_format: str = "md",
) -> str:
    if output_format == "json":
        rows = []
        for p in products:
            d = p.model_dump(mode="json")
            d["currentPrice"] = p.current_price
            d["resolvedCode"] = p.resolved_code
            d["unitPrice"] = extract_unit_price(p)
            rows.append(d)
        return json.dumps({"header": header, "store": store_label, "items": rows}, ensure_ascii=False, indent=2)
    if output_format == "html":
        return products_to_html(products, title=f"{header} {store_label}".strip())

    lines = [f"## {header}" + (f" ({store_label})" if store_label else "")]
    if not products:
        lines.append("_No matching items found._")
        return "\n".join(lines)

    lines.append("| Title | Price | Unit Price | Card / Promo | Stock | Code |")
    lines.append("|---|---:|---:|---|---|---|")
    for p in products:
        cur = p.current_price
        price = f"{cur:.2f} UAH" if cur is not None else "—"
        unit_p = extract_unit_price(p) or (p.pricePerUnitText or "—")
        promo_parts = []
        if p.cardPrice and str(p.cardPrice) not in ("0", "0.0", "None", ""):
            promo_parts.append(f"ATB Card: {p.cardPrice}")
        if p.discountText:
            promo_parts.append(str(p.discountText))
        if p.oldPrice and str(p.oldPrice) not in ("", str(p.newPrice)):
            promo_parts.append(f"was {p.oldPrice}")
        promo = " ".join(promo_parts) or "—"
        stock = str(p.inStockQuantity) if p.inStockQuantity is not None else (p.stockStatus or "—")
        safe_title = (p.title or "").replace("|", "/")
        lines.append(f"| {safe_title} | {price} | {unit_p} | {promo} | {stock} | `{p.resolved_code}` |")
    return "\n".join(lines)


class _State:
    client: AsyncAtbClient | None = None


_state = _State()


def _get_client() -> AsyncAtbClient:
    if _state.client is None:
        cid = os.environ.get("ATB_CITY_ID")
        sid = os.environ.get("ATB_SHOP_ID")
        _state.client = AsyncAtbClient(
            city_id=int(cid) if cid else None,
            shop_id=int(sid) if sid else None,
            token=os.environ.get("ATB_TOKEN"),
        )
    return _state.client


@asynccontextmanager
async def _lifespan(_: FastMCP):
    try:
        yield
    finally:
        if _state.client is not None:
            await _state.client.aclose()
            _state.client = None


mcp = FastMCP(
    "atb-mcp",
    instructions=(
        "Unofficial MCP for ATB Market (Ukraine) inventory search, category browsing, promos, "
        "store pickup, cart management, checkout slots, order tracking, and in-store cash checkout "
        "('Оплата в магазині'). Always preview totals, shop, slot, and missing profile fields and get "
        "explicit user confirmation before calling submit_pickup_order(confirm_purchase=True) or cancel_order(confirm_cancel=True)."
    ),
    lifespan=_lifespan,
)


@mcp.tool()
async def search_products(
    query: str,
    shop_id: int | None = None,
    page: int = 1,
    limit: int = 20,
    format: str = "md",
) -> str:
    """Search ATB store products via multisearch with price, UAH/kg unit cost, promo badge, and stock."""
    try:
        client = _get_client()
        sid = shop_id or client.session.shop_id
        total, items = await client.search_products(query, shop_id=sid, page=page, limit=limit)
        return _format_products_ai(
            items,
            header=f"ATB Search: {query} ({total} total)",
            store_label=f"shop:{sid}",
            output_format=format,
        )
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool()
async def search_multi(
    queries: list[str],
    shop_id: int | None = None,
    limit_per_query: int = 5,
) -> str:
    """Search up to 20 ATB items concurrently in one call for fast price comparison."""
    try:
        client = _get_client()
        sid = shop_id or client.session.shop_id
        batch = queries[:20]
        results = await asyncio.gather(
            *(client.search_products(q, shop_id=sid, limit=limit_per_query) for q in batch),
            return_exceptions=True,
        )
        sections = [f"## ATB Batch Search (shop:{sid})"]
        for q, res in zip(batch, results):
            sections.append(f"\n### {q}")
            if isinstance(res, Exception):
                sections.append(f"_Error: {res}_")
                continue
            total, items = res
            if not items:
                sections.append("_No matches found._")
                continue
            for p in items:
                cur = f"{p.current_price:.2f} UAH" if p.current_price is not None else "—"
                unit_p = extract_unit_price(p)
                unit_s = f" ({unit_p})" if unit_p else ""
                badge = f" [{p.discountText}]" if p.discountText else ""
                sections.append(f"- **{p.title}** — {cur}{unit_s}{badge} ({p.stockStatus or '?'}) `code:{p.resolved_code}`")
        return "\n".join(sections)
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool()
async def browse_categories(
    category_id: int | None = None,
    page: int = 1,
    city_id: int | None = None,
    shop_id: int | None = None,
    format: str = "md",
) -> str:
    """List ATB category tree, or inspect live items with ATB Card prices inside category_id."""
    try:
        client = _get_client()
        if category_id is None:
            cats = await client.get_categories()
            if format == "json":
                return json.dumps([c.model_dump(mode="json") for c in cats], ensure_ascii=False, indent=2)
            if format == "html":
                return categories_to_html(cats)
            return categories_to_markdown(cats)

        items = await client.get_category_products(category_id, city_id=city_id, shop_id=shop_id, page=page)
        return _format_products_ai(
            items,
            header=f"ATB Category {category_id} (page {page})",
            store_label=f"shop:{shop_id or client.session.shop_id}",
            output_format=format,
        )
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool()
async def get_product(
    product_code: str,
    city_id: int | None = None,
    shop_id: int | None = None,
    format: str = "md",
) -> str:
    """Fetch extended details (exact stock, ATB Card price, unit price, origin) by productCode."""
    try:
        client = _get_client()
        p = await client.get_product(product_code.strip(), city_id=city_id, shop_id=shop_id)
        if format == "json":
            d = p.model_dump(mode="json")
            d["unitPrice"] = extract_unit_price(p)
            return json.dumps(d, ensure_ascii=False, indent=2)
        if format == "html":
            return product_to_html(p)
        unit_p = extract_unit_price(p) or p.pricePerUnitText or "—"
        return "\n".join([
            f"## {p.title}",
            f"- **Price**: {p.newPrice or p.oldPrice} UAH (old: {p.oldPrice or '—'}, ATB Card: {p.cardPrice or '—'}, badge: {p.discountText or '—'})",
            f"- **Unit price**: {unit_p}",
            f"- **Stock**: {p.stockStatus or '—'} (qty: {p.inStockQuantity})",
            f"- **Code**: `{p.resolved_code}` | **Step**: {p.step} {p.quantityType or ''}",
        ])
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool()
async def get_promos(
    city_id: int | None = None,
    shop_id: int | None = None,
    format: str = "md",
) -> str:
    """List active ATB promotional campaigns for the selected store."""
    try:
        client = _get_client()
        promos = await client.get_promotions(city_id=city_id, shop_id=shop_id)
        if format == "json":
            return json.dumps([p.model_dump(mode="json") for p in promos], ensure_ascii=False, indent=2)
        return promos_to_markdown(promos)
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool()
async def find_shops(
    city: str | None = None,
    street: str | None = None,
    pickup_only: bool = False,
    city_id: int | None = None,
    limit: int = 20,
    format: str = "md",
) -> str:
    """Find ATB Market stores by city/street (set pickup_only=True with city_id for pickup locations)."""
    try:
        client = _get_client()
        if pickup_only:
            shops = await client.get_pickup_shops(city_id=city_id)
            if street:
                sq = street.strip().lower()
                shops = [s for s in shops if sq in s.street.lower()]
            shops = shops[:limit]
        else:
            shops = await client.find_shops(city=city, street=street, limit=limit)
        if format == "json":
            return json.dumps([s.model_dump(mode="json") for s in shops], ensure_ascii=False, indent=2)
        if format == "html":
            return shops_to_html(shops)
        return shops_to_markdown(shops)
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool()
async def set_pickup_shop(city_id: int, shop_id: int) -> str:
    """Pin city_id and pickup shop_id in local config and update the live ATB receiving store."""
    try:
        client = _get_client()
        client.session.city_id = city_id
        client.session.shop_id = shop_id
        client.session_store.save(client.session)
        if client._bearer_token:
            res = await client.set_self_pickup(city_id=city_id, shop_id=shop_id)
            return json.dumps(
                {
                    "cityId": res.get("cityId", city_id),
                    "catalogShopId": res.get("oldShopId", shop_id),
                    "pickupShopId": res.get("shopId"),
                    "address": res.get("shopAddress"),
                },
                ensure_ascii=False,
            )
        return f"Saved local target city_id={city_id}, shop_id={shop_id} (guest mode; run 'atb login' to sync server pickup)."
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool()
async def manage_cart(
    action: str = "get",
    items: list[dict[str, Any]] | None = None,
    clear: bool = False,
    city_id: int | None = None,
    shop_id: int | None = None,
    format: str = "md",
) -> str:
    """Read, add/update/remove items, or clear the live ATB cart (never places orders)."""
    try:
        client = _get_client()
        if clear:
            await client.clear_cart(city_id=city_id, shop_id=shop_id)
        if action in ("set", "add", "update") and items:
            for item in items:
                code = item.get("productCode") or item.get("code") or item.get("id")
                qty = item.get("quantity", 1)
                comment = str(item.get("comment") or "")
                if code is not None:
                    await client.modify_cart(code, qty, comment=comment, city_id=city_id, shop_id=shop_id)
        cart = await client.get_cart(city_id=city_id, shop_id=shop_id)
        if format == "json":
            return json.dumps(cart.model_dump(mode="json"), ensure_ascii=False, indent=2)
        return cart_to_markdown(cart)
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


def _atb_profile_identity(prof: Any, user_name: str, user_email: str) -> tuple[str, str, list[str]]:
    data = prof.get("data", prof) if isinstance(prof, dict) else {}
    if not isinstance(data, dict):
        data = {}
    first = str(data.get("firstName") or "").strip()
    last = str(data.get("lastName") or "").strip()
    prof_name = f"{first} {last}".strip()
    resolved_name = (user_name or os.environ.get("ATB_USER_NAME") or prof_name).strip()
    resolved_email = (user_email or os.environ.get("ATB_USER_EMAIL") or str(data.get("email") or "")).strip()
    missing: list[str] = []
    if not resolved_name:
        missing.append("user_name")
    if "@" not in resolved_email:
        missing.append("user_email")
    return resolved_name, resolved_email, missing


@mcp.tool()
async def preview_checkout_and_slots(
    day: str = "today",
    city_id: int | None = None,
    shop_id: int | None = None,
) -> str:
    """Preview ATB cart checkout options, payment modes, profile readiness, and pickup slots."""
    try:
        client = _get_client()
        cart = await client.get_cart(city_id=city_id, shop_id=shop_id)
        rec = await client.get_receiving_method()
        prof_missing: list[str] = ["user_name", "user_email"]
        try:
            _, _, prof_missing = _atb_profile_identity(await client.get_profile(), "", "")
        except AtbError:
            pass
        if not cart.items:
            return json.dumps(
                {
                    "status": "cart_empty",
                    "note": "Add at least one item via manage_cart first; ATB /checkout/data and time slots require a non-empty cart.",
                    "receiving": rec,
                    "missing_profile_fields": prof_missing,
                },
                ensure_ascii=False,
                indent=2,
            )
        cd = await client.get_checkout_data(city_id=city_id, shop_id=shop_id)
        dates = cd.get("date") if isinstance(cd, dict) else {}
        ts = (dates or {}).get("tomorrowStart" if day == "tomorrow" else "todayStart")
        deliv = int(rec.get("receivingMethodId", 1)) if isinstance(rec, dict) else 1
        slots = await client.get_time_slots(
            day=day,
            check_data=ts,
            delivery_service=deliv,
            city_id=city_id,
            shop_id=shop_id,
        )
        return json.dumps(
            {
                "receiving": rec,
                "cart_items": len(cart.items),
                "cart_summary": cart.summary,
                "checkout_options": cd,
                "day": day,
                "time_slots": slots,
                "packaging_options": {"default_bag": 1, "own_bag": 3},
                "missing_profile_fields": prof_missing,
            },
            ensure_ascii=False,
            indent=2,
        )
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool()
async def submit_pickup_order(
    slot: str = "",
    day: str = "today",
    if_no_product: int | str = 1,
    own_bag: bool = False,
    paymethod: str = "cash",
    user_name: str = "",
    user_email: str = "",
    note: str = "",
    other_recipient_name: str | None = None,
    other_recipient_phone: str | None = None,
    city_id: int | None = None,
    shop_id: int | None = None,
    confirm_purchase: bool = False,
) -> str:
    """Stage or submit ATB store pickup ('Оплата в магазині'). Preview with confirm_purchase=False first."""
    try:
        client = _get_client()
        cart = await client.get_cart(city_id=city_id, shop_id=shop_id)
        if not cart.items:
            return "ATB error: Cart is empty. Add items with manage_cart before staging checkout."

        rec = await client.get_receiving_method()
        rec_id = int(rec.get("receivingMethodId", 1)) if isinstance(rec, dict) else 1
        if rec_id != 1:
            return (
                f"ATB error: Account receivingMethodId={rec_id} is not pickup (1). "
                "Call set_pickup_shop first."
            )

        cd = await client.get_checkout_data(city_id=city_id, shop_id=shop_id)
        dates = cd.get("date") if isinstance(cd, dict) else {}
        ts = (dates or {}).get("tomorrowStart" if day == "tomorrow" else "todayStart")
        slots = await client.get_time_slots(
            day=day,
            check_data=ts,
            delivery_service=1,
            city_id=city_id,
            shop_id=shop_id,
        )
        slot_list = slots if isinstance(slots, list) else []

        prof: Any = {}
        try:
            prof = await client.get_profile()
        except AtbError:
            pass
        r_name, r_email, missing_fields = _atb_profile_identity(prof, user_name, user_email)
        is_other = bool((other_recipient_name or "").strip() or (other_recipient_phone or "").strip())

        if not confirm_purchase:
            return json.dumps(
                {
                    "status": "staged_review_required",
                    "action_required": (
                        "Ask user to confirm shop, items, total, payment ('Оплата в магазині'), "
                        "pickup slot, replacement rule, and any missing user_name/user_email before calling submit_pickup_order(confirm_purchase=True)."
                    ),
                    "shop": {
                        "cityId": rec.get("cityId") if isinstance(rec, dict) else city_id,
                        "shopId": rec.get("oldShopId") if isinstance(rec, dict) else shop_id,
                        "address": rec.get("shopAddress") if isinstance(rec, dict) else "",
                    },
                    "items": [
                        {"code": i.productCode, "title": i.title, "qty": i.quantity, "price": i.newPrice or i.price}
                        for i in cart.items
                    ],
                    "summary": cart.summary,
                    "day": day,
                    "requested_slot": slot or None,
                    "available_slots": slot_list,
                    "paymethod": paymethod,
                    "paymethod_label": "Оплата в магазині" if paymethod == "cash" else paymethod,
                    "if_no_product": client.normalize_if_no_product(if_no_product),
                    "if_no_product_labels": (cd.get("if_no_product") if isinstance(cd, dict) else {}),
                    "packaging": "own_bag (3)" if own_bag else "default_bag (1)",
                    "missing_profile_fields": [] if is_other else missing_fields,
                },
                ensure_ascii=False,
                indent=2,
            )

        payload = client.build_pickup_order_payload(
            cd,
            slot=slot,
            day=day,
            paymethod=paymethod,
            if_no_product=if_no_product,
            own_bag=own_bag,
            user_name=r_name,
            user_email=r_email,
            note=note,
            other_recipient_name=other_recipient_name,
            other_recipient_phone=other_recipient_phone,
            available_slots=slot_list,
        )
        res = await client.create_order(payload, confirm_purchase=True)
        return json.dumps(
            {
                "status": "submitted",
                "paymethod": paymethod,
                "slot": payload["slot"],
                "response": res,
            },
            ensure_ascii=False,
            indent=2,
        )
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool()
async def get_orders_and_receipts(include_receipts: bool = True, limit: int = 10) -> str:
    """Fetch active/completed ATB orders (with status labels and pickup code) and digital receipts."""
    try:
        client = _get_client()
        act = await client.get_active_orders()
        comp = await client.get_completed_orders()
        status_map: dict[int, dict[str, str]] = {}
        try:
            st_raw = await client.get_order_statuses()
            for row in (st_raw.get("statuses") or []) if isinstance(st_raw, dict) else []:
                if isinstance(row, dict) and row.get("code") is not None:
                    status_map[int(row["code"])] = {
                        "label": str(row.get("label") or ""),
                        "paymentLabel": str(row.get("paymentLabel") or ""),
                    }
        except AtbError:
            pass
        enriched_active = []
        if isinstance(act, list):
            for o in act:
                oid = o.get("id") or o.get("orderId") if isinstance(o, dict) else None
                detail = o
                if oid is not None:
                    try:
                        detail = await client.get_active_order(oid)
                    except AtbError:
                        detail = o
                if isinstance(detail, dict) and str(detail.get("status") or "").isdigit():
                    st_code = int(detail["status"])
                    if st_code in status_map:
                        detail = {**detail, "status_info": status_map[st_code]}
                enriched_active.append(detail)
        out: dict[str, Any] = {
            "active_orders": enriched_active if isinstance(act, list) else act,
            "completed_orders": comp,
            "status_legend": status_map,
        }
        if include_receipts:
            try:
                out["receipts"] = await client.get_receipts(limit=limit)
            except AtbError as exc:
                out["receipts_note"] = str(exc)
        return json.dumps(out, ensure_ascii=False, indent=2)
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool()
async def cancel_order(
    order_id: int | str = "",
    reason: int | str | None = None,
    text: str = "",
    confirm_cancel: bool = False,
) -> str:
    """List ATB cancel reasons or cancel an active order when confirm_cancel=True after approval."""
    try:
        client = _get_client()
        reasons: Any = None
        reasons_error: str | None = None
        try:
            reasons = await client.get_cancel_reasons()
        except AtbError as exc:
            reasons_error = str(exc)

        if not confirm_cancel or not str(order_id).strip():
            return json.dumps(
                {
                    "status": "confirmation_required",
                    "order_id": order_id or None,
                    "cancel_reasons": reasons,
                    "reasons_note": reasons_error,
                    "note": "Call again with confirm_cancel=True only after user explicitly confirms canceling this ATB order.",
                },
                ensure_ascii=False,
                indent=2,
            )

        res = await client.cancel_order(order_id, reason=reason, text=text, confirm_cancel=True)
        return json.dumps({"status": "canceled", "order_id": order_id, "response": res}, ensure_ascii=False, indent=2)
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


def main() -> None:
    """Run atb-mcp stdio MCP server (boots cleanly even without credentials)."""
    parser = argparse.ArgumentParser(prog="atb-mcp")
    parser.add_argument("--city-id", type=int, help="Default ATB cityId")
    parser.add_argument("--shop-id", type=int, help="Default ATB shop.id")
    args, _ = parser.parse_known_args()
    if args.city_id is not None:
        os.environ["ATB_CITY_ID"] = str(args.city_id)
    if args.shop_id is not None:
        os.environ["ATB_SHOP_ID"] = str(args.shop_id)
    mcp.run()


if __name__ == "__main__":
    main()
