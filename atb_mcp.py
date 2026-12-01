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
        "store pickup, cart management, time slots, and receipts. Never places final orders."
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


@mcp.tool()
async def preview_checkout_and_slots(
    day: str = "today",
    city_id: int | None = None,
    shop_id: int | None = None,
) -> str:
    """Preview ATB cart checkout metadata and available time slots for 'today' or 'tomorrow'."""
    try:
        client = _get_client()
        rec = await client.get_receiving_method()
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
                "checkout_options": cd,
                "day": day,
                "time_slots": slots,
            },
            ensure_ascii=False,
            indent=2,
        )
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool()
async def get_orders_and_receipts(include_receipts: bool = True, limit: int = 10) -> str:
    """Fetch active/completed ATB orders and recent digital e-receipts."""
    try:
        client = _get_client()
        act = await client.get_active_orders()
        comp = await client.get_completed_orders()
        out: dict[str, Any] = {"active_orders": act, "completed_orders": comp}
        if include_receipts:
            try:
                out["receipts"] = await client.get_receipts(limit=limit)
            except AtbError as exc:
                out["receipts_note"] = str(exc)
        return json.dumps(out, ensure_ascii=False, indent=2)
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
