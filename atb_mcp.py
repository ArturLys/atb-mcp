"""Unofficial FastMCP server for ATB Market search, store pickup, promos, cart, and receipts."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import warnings
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import AliasChoices, BaseModel, Field

warnings.filterwarnings("ignore", message=".*Proactor event loop.*")

from atb_api import AsyncAtbClient, AtbError, AtbProduct  # noqa: E402
from atb_api.match import covers_query, norm  # noqa: E402
from atb_api.render import (  # noqa: E402
    cart_to_markdown,
    categories_to_markdown,
    categories_to_html,
    fmt_stock,
    fmt_unit_price,
    product_line,
    product_to_html,
    products_to_html,
    promos_to_markdown,
    shops_to_html,
    shops_to_markdown,
)


def extract_unit_price(p: AtbProduct) -> str | None:
    """UAH/kg or UAH/L: weighed goods are priced per kg, packs by the size in the title."""
    return fmt_unit_price(p)


def _closest_note(products: list[AtbProduct], query: str) -> str | None:
    if products and not any(covers_query(p, query) for p in products):
        return f"_Nothing here matches every word of '{query}'; these are the closest matches._"
    return None


def _pickup_view(rec: Any) -> Any:
    """The account's receiving method with one shop id (the same shop_id every tool takes)."""
    if not isinstance(rec, dict):
        return rec
    mid = rec.get("receivingMethodId")
    return {
        "method": "pickup" if str(mid) == "1" else f"receivingMethodId={mid}",
        "shop_id": rec.get("oldShopId"),
        "city_id": rec.get("cityId"),
        "city": rec.get("shopCity") or rec.get("cityName"),
        "address": rec.get("shopAddress"),
    }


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

    lines.append("| Title | Price | Unit Price | Discount | Stock | Code |")
    lines.append("|---|---:|---:|---|---|---|")
    for p in products:
        cur = p.current_price
        price = f"{'≈' if p.fromSearchIndex else ''}{cur:.2f} UAH" if cur is not None else "—"
        promo_parts = []
        if p.cardPrice and str(p.cardPrice) not in ("0", "0.0", "None", ""):
            promo_parts.append(f"ATB Card: {p.cardPrice}")
        if p.was_price:
            promo_parts.append(f"{p.discountText or ''} was {p.was_price:.2f}".strip())
        promo = " ".join(promo_parts) or "—"
        safe_title = (p.title or "").strip().replace("|", "/")
        lines.append(
            f"| {safe_title} | {price} | {extract_unit_price(p) or '—'} | {promo} | {fmt_stock(p) or '—'} | `{p.resolved_code}` |"
        )
    if any(p.fromSearchIndex for p in products):
        lines.append("\n≈ = search-index price, not the shop's own (see the Stock column).")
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
        "('Оплата в магазині'). A shop is named by one shop_id everywhere (find_shops gives it; the city "
        "follows from it). Always preview totals, shop, slot, and missing profile fields and get "
        "explicit user confirmation before calling submit_pickup_order(confirm_purchase=True) or cancel_order(confirm_cancel=True)."
    ),
    lifespan=_lifespan,
)


# Shared parameter types: every tool argument carries its own schema description.
Format = Annotated[
    Literal["md", "json", "html"],
    Field(description="Output format: 'md' (compact Markdown table, best for reasoning), 'json' (raw fields), 'html' (standalone page for a human)."),
]
ShopId = Annotated[
    int | None,
    Field(description="ATB shop_id from find_shops (e.g. 1679); the 6-digit shopId (e.g. 101494) works too. Omit to use the pinned shop from set_pickup_shop / ATB_SHOP_ID."),
]
CityId = Annotated[
    int | None,
    Field(description="ATB cityId (e.g. 433 = Lviv). Rarely needed: it is worked out from shop_id."),
]
PromoOnly = Annotated[
    bool,
    Field(description="True = only discounted items (price below its was-price), cheapest per kg / L first."),
]
Day = Annotated[
    Literal["today", "tomorrow"],
    Field(description="Pickup day. ATB only offers slots for today and tomorrow."),
]

_READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)


class CartLine(BaseModel):
    """One cart line for manage_cart."""

    productCode: str = Field(
        validation_alias=AliasChoices("productCode", "code", "id"),
        description="ATB product code from search_products / get_product (the `Code` column).",
    )
    quantity: float = Field(
        1,
        description="Target quantity (pieces, or kg for weighted goods). Sets the line to this value; 0 removes it.",
    )
    comment: str = Field("", description="Optional note for the picker, e.g. 'riper bananas'.")


def _cart_lines(items: list[Any]) -> list[CartLine]:
    """Accept validated lines or plain dicts (direct Python callers skip MCP validation)."""
    return [x if isinstance(x, CartLine) else CartLine.model_validate(x) for x in items]


@mcp.tool(title="Search ATB products", annotations=_READ)
async def search_products(
    query: Annotated[str, Field(description="Product search text in Ukrainian or English, e.g. 'філе куряче' or 'rice'.")],
    shop_id: ShopId = None,
    page: Annotated[int, Field(ge=1, description="1-based results page.")] = 1,
    limit: Annotated[int, Field(ge=1, le=100, description="Items per page.")] = 20,
    promo_only: PromoOnly = False,
    format: Format = "md",
) -> str:
    """Search one ATB store for a single product query; returns the shop's price, UAH/kg or UAH/L unit price, real discount (was-price), stock and product code.

    Use for one item. For a shopping list of several items use search_multi (one call, concurrent);
    for full details on a known code use get_product. Read-only, works without login.
    """
    try:
        client = _get_client()
        _, sid = await client.resolve_target(None, shop_id)
        total, items = await client.search_products(query, shop_id=sid, page=page, limit=limit, promo_only=promo_only)
        pages = max(1, -(-total // limit))
        out = _format_products_ai(
            items,
            header=f"ATB Search: {query}{' (on sale)' if promo_only else ''} ({total} found, page {page}/{pages})",
            store_label=f"shop:{sid}",
            output_format=format,
        )
        note = _closest_note(items, query) if format == "md" else None
        return f"{out}\n\n{note}" if note else out
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool(title="Search a shopping list at ATB", annotations=_READ)
async def search_multi(
    queries: Annotated[
        list[str],
        Field(min_length=1, description="One search text per list item, e.g. ['рис', 'філе куряче', 'яйця']. Items past the first 20 are ignored."),
    ],
    shop_id: ShopId = None,
    limit_per_query: Annotated[int, Field(ge=1, le=20, description="Top matches returned per query.")] = 5,
    promo_only: PromoOnly = False,
) -> str:
    """Search a whole shopping list (up to 20 queries) at one ATB store in a single concurrent call.

    Prefer this over repeated search_products when pricing a list or comparing against another store.
    Returns a short section per query (title, shop price, was-price, unit price, stock, code); a failed
    query shows its error inline without failing the rest. Read-only, works without login.
    """
    try:
        client = _get_client()
        _, sid = await client.resolve_target(None, shop_id)
        batch = queries[:20]
        results = await asyncio.gather(
            *(client.search_products(q, shop_id=sid, limit=limit_per_query, promo_only=promo_only) for q in batch),
            return_exceptions=True,
        )
        sections = [f"## ATB Batch Search{' (on sale)' if promo_only else ''} (shop:{sid})"]
        for q, res in zip(batch, results):
            sections.append(f"\n### {q}")
            if isinstance(res, Exception):
                sections.append(f"_Error: {res}_")
                continue
            total, items = res
            if not items:
                sections.append("_No matches found._")
                continue
            note = _closest_note(items, q)
            if note:
                sections.append(note)
            sections.extend(product_line(p) for p in items)
        return "\n".join(sections)
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool(title="Browse ATB categories", annotations=_READ)
async def browse_categories(
    category_id: Annotated[
        int | None,
        Field(description="Omit to get the category tree with ids. Pass an id from that tree to list the products inside it."),
    ] = None,
    page: Annotated[int, Field(ge=1, description="1-based page of products (only used with category_id).")] = 1,
    limit: Annotated[int, Field(ge=1, le=200, description="Products per page (only used with category_id).")] = 40,
    promo_only: PromoOnly = False,
    city_id: CityId = None,
    shop_id: ShopId = None,
    format: Format = "md",
) -> str:
    """Browse ATB's catalog by aisle instead of by keyword.

    Two modes: without category_id returns the full category tree (ids and names); with category_id
    returns that category's products for the shop, paged, with discounts, unit prices and stock. Use it
    when the user wants to see what an aisle has; use search_products when they name a product. Read-only.
    """
    try:
        client = _get_client()
        if category_id is None:
            cats = await client.get_categories()
            if format == "json":
                return json.dumps([c.model_dump(mode="json") for c in cats], ensure_ascii=False, indent=2)
            if format == "html":
                return categories_to_html(cats)
            return categories_to_markdown(cats)

        _, sid = await client.resolve_target(city_id, shop_id)
        items = await client.get_category_products(category_id, city_id=city_id, shop_id=sid)
        if promo_only:
            items = client.promo_view(items)
        pages = max(1, -(-len(items) // limit))
        return _format_products_ai(
            client.paginate(items, page, limit),
            header=f"ATB Category {category_id}{' (on sale)' if promo_only else ''} (page {page}/{pages}, {len(items)} items)",
            store_label=f"shop:{sid}",
            output_format=format,
        )
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool(title="Get ATB product details", annotations=_READ)
async def get_product(
    product_code: Annotated[str, Field(description="ATB product code from a search or category result (the `Code` column), e.g. '158012'.")],
    city_id: CityId = None,
    shop_id: ShopId = None,
    format: Format = "md",
) -> str:
    """Get full details for one ATB product you already have a code for.

    Returns the shop's price, was-price when discounted, ATB Card price, unit price (UAH/kg or UAH/L),
    exact stock at the shop and sale step (pieces or kg). Stock and price are per shop, so pass the shop
    you will order from. Use search_products first if you only have a name. Read-only.
    """
    try:
        client = _get_client()
        p = await client.get_product(product_code.strip(), city_id=city_id, shop_id=shop_id)
        if format == "json":
            d = p.model_dump(mode="json")
            d["unitPrice"] = extract_unit_price(p)
            return json.dumps(d, ensure_ascii=False, indent=2)
        if format == "html":
            return product_to_html(p)
        cur = p.current_price
        price = f"{cur:.2f} UAH" if cur else "—"
        if p.was_price:
            price += f" (was {p.was_price:.2f}, {p.discountText or 'discounted'})"
        if p.cardPrice and str(p.cardPrice) not in ("0", "0.0"):
            price += f", ATB Card: {p.cardPrice}"
        return "\n".join([
            f"## {p.title.strip()}",
            f"- **Price**: {price}" + (" per kg" if p.is_weighed else ""),
            f"- **Unit price**: {extract_unit_price(p) or '—'}",
            f"- **Stock**: {p.stockStatus or '—'} (qty: {p.inStockQuantity})",
            f"- **Code**: `{p.resolved_code}` | **Step**: {p.step} {p.quantityType or ''}",
        ])
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool(title="List ATB promo campaigns", annotations=_READ)
async def get_promos(
    promo_id: Annotated[int | None, Field(description="Omit to list every campaign; pass a campaign id from that list to get all its items.")] = None,
    items_per_promo: Annotated[int, Field(ge=0, le=20, description="Items shown under each campaign in the list (ignored with promo_id).")] = 5,
    limit: Annotated[int, Field(ge=1, le=500, description="Items returned with promo_id.")] = 60,
    city_id: CityId = None,
    shop_id: ShopId = None,
    format: Annotated[Literal["md", "json"], Field(description="'md' for a readable list, 'json' for raw campaign data.")] = "md",
) -> str:
    """List the promo campaigns running at an ATB shop right now, each with its last day and first items.

    With promo_id: that campaign's items at the shop, its description and last day. Use it to answer
    'what's on sale'; search_products(promo_only=True) finds discounted items by name. Falls back to
    the pinned shop; read-only, works without login.
    """
    try:
        client = _get_client()
        cid, sid = await client.resolve_target(city_id, shop_id)
        if promo_id is not None:
            pr = await client.get_promotion(promo_id, city_id=cid, shop_id=sid, limit=limit)
            if format == "json":
                return json.dumps(pr.model_dump(mode="json"), ensure_ascii=False, indent=2)
            head = f"{pr.label} (through {pr.last_day}, {pr.totalProducts} items)" if pr.last_day else pr.label
            table = _format_products_ai(pr.products, header=head, store_label=f"shop:{sid}")
            return f"{table}\n\n{pr.description_text}" if pr.description_text else table
        promos = await client.get_promotions(city_id=cid, shop_id=sid)
        details = await asyncio.gather(
            *(client.get_promotion(pr.id, city_id=cid, shop_id=sid, limit=max(1, items_per_promo)) for pr in promos),
            return_exceptions=True,
        )
        promos = [d if not isinstance(d, Exception) else pr for pr, d in zip(promos, details)]
        for pr in promos:
            pr.products = pr.products[:items_per_promo]
        if format == "json":
            return json.dumps([pr.model_dump(mode="json", exclude={"description"}) for pr in promos], ensure_ascii=False, indent=2)
        return promos_to_markdown(promos)
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool(title="Find ATB shops", annotations=_READ)
async def find_shops(
    city: Annotated[str | None, Field(description="City name, e.g. 'Старий Самбір'; typos are tolerated. Works in both modes.")] = None,
    street: Annotated[str | None, Field(description="Street fragment to filter by, e.g. 'Городоцька'.")] = None,
    pickup_only: Annotated[bool, Field(description="True = only shops that accept online pickup orders in city_id. Use this before set_pickup_shop.")] = False,
    city_id: CityId = None,
    limit: Annotated[int, Field(ge=1, le=200, description="Maximum shops returned.")] = 20,
    format: Format = "md",
) -> str:
    """Find ATB shops and their shop_id (the id every other tool takes) by city name and street.

    Two modes: any shop by city/street, or pickup_only=True for the shops that take online pickup
    orders. Feed shop_id into set_pickup_shop and the shop_id parameters of other tools; the city is
    worked out from it. Read-only, works without login.
    """
    try:
        client = _get_client()
        if pickup_only:
            city_ids = [city_id] if city_id is not None else (await client.find_city_ids(city))[:3] if city else [None]
            groups = await asyncio.gather(*(client.get_pickup_shops(city_id=c) for c in city_ids))
            shops = [s for g in groups for s in g]
            if street:
                shops = [s for s in shops if norm(street) in norm(s.street)]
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


@mcp.tool(
    title="Set ATB pickup shop",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True),
)
async def set_pickup_shop(
    shop_id: Annotated[int, Field(description="shop_id of a pickup shop from find_shops(pickup_only=True); the 6-digit shopId works too.")],
    city_id: CityId = None,
) -> str:
    """Make a shop the default for every other tool and, when logged in, the account's pickup shop.

    Saves city_id/shop_id to the local session file. With a login it also switches the ATB account to
    'Самовивіз' at that shop (the same as picking a shop in the app), which submit_pickup_order requires.
    Safe to repeat; does not touch the cart. Get the shop_id from find_shops first.
    """
    try:
        client = _get_client()
        cid, sid = await client.resolve_target(city_id, shop_id)
        client.session.city_id = cid
        client.session.shop_id = sid
        client.session_store.save(client.session)
        if client._bearer_token:
            res = await client.set_self_pickup(city_id=cid, shop_id=sid)
            return json.dumps(_pickup_view({"receivingMethodId": 1, "cityId": cid, "oldShopId": sid, **(res if isinstance(res, dict) else {})}), ensure_ascii=False)
        return f"Saved local target city_id={cid}, shop_id={sid} (guest mode; run 'atb login' to sync server pickup)."
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool(
    title="Manage the ATB cart",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True),
)
async def manage_cart(
    action: Annotated[
        Literal["get", "set", "add", "update"],
        Field(description="'get' reads the cart. 'set' (aliases 'add', 'update') writes each line in items to its quantity."),
    ] = "get",
    items: Annotated[
        list[CartLine] | None,
        Field(description="Lines to write when action is 'set'. Quantities are absolute, not added; quantity 0 removes the line."),
    ] = None,
    clear: Annotated[bool, Field(description="True empties the whole cart first (before writing items). Cannot be undone.")] = False,
    city_id: CityId = None,
    shop_id: ShopId = None,
    format: Annotated[Literal["md", "json"], Field(description="'md' for a readable cart, 'json' for raw lines and totals.")] = "md",
) -> str:
    """Read or change the logged-in user's live ATB cart (the same cart the phone app shows). Never places an order.

    Returns the cart after changes: lines, quantities, prices, total. Needs login. clear=True and
    quantity 0 delete lines. After the cart is right, preview_checkout_and_slots shows pickup slots and
    submit_pickup_order places the order.
    """
    try:
        client = _get_client()
        if clear:
            await client.clear_cart(city_id=city_id, shop_id=shop_id)
        if action != "get" and items:
            for item in _cart_lines(items):
                await client.modify_cart(
                    item.productCode, item.quantity, comment=item.comment, city_id=city_id, shop_id=shop_id
                )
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


@mcp.tool(title="Preview ATB checkout and pickup slots", annotations=_READ)
async def preview_checkout_and_slots(
    day: Day = "today",
    city_id: CityId = None,
    shop_id: ShopId = None,
) -> str:
    """Show what checkout would look like for the current ATB cart, without ordering anything.

    Returns the pickup shop, cart total, payment methods ('cash' = Оплата в магазині), missing-item
    options, free 1-hour pickup slots for the chosen day, and which profile fields (name, email) are
    still blank. Needs login and a non-empty cart (fill it with manage_cart). Use it to plan;
    submit_pickup_order(confirm_purchase=False) gives the final staged review.
    """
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
                    "receiving": _pickup_view(rec),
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
                "receiving": _pickup_view(rec),
                "cart_items": len(cart.items),
                "cart_total": cart.total,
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


@mcp.tool(
    title="Place an ATB pickup order",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True),
)
async def submit_pickup_order(
    slot: Annotated[str, Field(description="Pickup window exactly as listed in available_slots, e.g. '13:00 - 14:00'. Required when confirm_purchase=True.")] = "",
    day: Day = "today",
    if_no_product: Annotated[
        Literal[1, 2, 3, "replace", "remove", "call"],
        Field(description="If an item is out of stock: 1/'replace' = swap for similar without calling (Не дзвонити), 2/'remove' = drop it, 3/'call' = phone the user."),
    ] = 1,
    own_bag: Annotated[bool, Field(description="True = user brings their own bag; False = ATB packs in its bag.")] = False,
    paymethod: Annotated[Literal["cash"], Field(description="Only 'cash' (Оплата в магазині): pay at the till on pickup. Online payment is not supported.")] = "cash",
    user_name: Annotated[str, Field(description="Recipient name. Needed only if the ATB profile has none (see missing_profile_fields).")] = "",
    user_email: Annotated[str, Field(description="Recipient email. Needed only if the ATB profile has none (see missing_profile_fields).")] = "",
    note: Annotated[str, Field(description="Optional comment for the store.")] = "",
    other_recipient_name: Annotated[str | None, Field(description="Set only when someone else collects the order.")] = None,
    other_recipient_phone: Annotated[str | None, Field(description="That person's phone, +380XXXXXXXXX.")] = None,
    city_id: CityId = None,
    shop_id: ShopId = None,
    confirm_purchase: Annotated[
        bool,
        Field(description="False (default) = dry run that returns the full order for review. True = really place it; only after the user approved that exact review."),
    ] = False,
) -> str:
    """Place the current ATB cart as a pickup order, paid in cash at the shop. Two steps.

    1) Call with confirm_purchase=False: nothing is sent; returns shop, items, total, available slots,
    payment and missing profile fields for the user to approve. 2) After an explicit yes, call again
    with the same arguments plus a slot and confirm_purchase=True: this creates a real order that the
    shop starts picking (online cancel is not always allowed). Needs login, a non-empty cart and
    an account set to pickup (set_pickup_shop).
    """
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
                    "shop": _pickup_view(rec),
                    "items": [
                        {"code": i.productCode, "title": i.title, "qty": i.quantity, "price": i.newPrice or i.price}
                        for i in cart.items
                    ],
                    "total": cart.total,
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


@mcp.tool(title="Get ATB orders and receipts", annotations=_READ)
async def get_orders_and_receipts(
    include_receipts: Annotated[bool, Field(description="Also fetch digital till receipts (needs a loyalty card linked; otherwise a note explains why none came back).")] = True,
    limit: Annotated[int, Field(ge=1, le=100, description="Maximum receipts to fetch (newest first). Orders are not limited.")] = 10,
) -> str:
    """Show the user's ATB orders: active ones (status in Ukrainian, slot, pickup code to show at the till) and completed ones, plus recent receipts.

    Use after submit_pickup_order to tell the user when and how to collect, or to look at past
    purchases. Needs login. Read-only; to cancel use cancel_order.
    """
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


@mcp.tool(title="Get ATB account profile and receiving info", annotations=_READ)
async def get_account_profile() -> str:
    """Read the logged-in ATB Market profile, active pickup shop/method, and order status legend.

    Checks whether recipient name and email are filled on ATB's UserInfo service (so submit_pickup_order
    knows whether to ask for user_name/user_email), returns the server's active receiving method,
    and lists Ukrainian order status codes. Use before checkout or outside checkout preview. Read-only, needs login.
    """
    try:
        client = _get_client()
        prof = await client.get_profile()
        r_name, r_email, missing = _atb_profile_identity(prof, "", "")
        rec: Any = None
        try:
            rec = await client.get_receiving_method()
        except AtbError:
            pass
        statuses: Any = None
        try:
            statuses = await client.get_order_statuses()
        except AtbError:
            pass
        return json.dumps(
            {
                "profile_ready": not missing,
                "missing_profile_fields": missing,
                "has_user_name": bool(r_name),
                "has_user_email": "@" in r_email,
                "receiving_method": _pickup_view(rec),
                "order_statuses": statuses,
            },
            ensure_ascii=False,
            indent=2,
        )
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool(
    title="Cancel an ATB order",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True),
)
async def cancel_order(
    order_id: Annotated[int | str, Field(description="Active order id from get_orders_and_receipts. Leave empty to just list cancel reasons.")] = "",
    reason: Annotated[int | str | None, Field(description="Reason id from the cancel_reasons list this tool returns.")] = None,
    text: Annotated[str, Field(description="Optional free-text explanation sent with the cancellation.")] = "",
    confirm_cancel: Annotated[bool, Field(description="False (default) = only returns the reasons list and asks for confirmation. True = really cancel.")] = False,
) -> str:
    """Cancel an active ATB order. Two steps, and cancelling cannot be undone.

    1) Call without confirm_cancel: nothing changes; returns ATB's cancel reasons. 2) After the user
    explicitly agrees, call with order_id, a reason id and confirm_cancel=True. ATB has been answering
    online cancellation with HTTP 403; if that happens, the user has to contact the shop.
    """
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


@mcp.resource(
    "atb://guide/pickup-rules",
    name="atb_pickup_rules",
    title="ATB Pickup Checkout Rules",
    description="Reference guide for ATB Market self-pickup slots, packaging codes, missing-item codes, and status flow.",
    mime_type="application/json",
)
def atb_pickup_rules_resource() -> str:
    """Return structured checkout constraints and enum meanings for ATB Market pickup orders."""
    return json.dumps(
        {
            "receivingMethodId_pickup": 1,
            "paymethod_supported_in_mcp": {"cash": "Оплата в магазині (pay at pickup till)"},
            "requires_non_empty_cart_for_slots": True,
            "days": ["today", "tomorrow"],
            "if_no_product": {
                1: "Замінити товар на аналогічний та не телефонувати (replace without calling)",
                2: "Видалити товар (remove missing item)",
                3: "Зателефонувати мені (call recipient)",
            },
            "packaging": {"default_bag": 1, "own_bag": 3},
            "two_step_gate": "Call submit_pickup_order(confirm_purchase=False) first; submit only after explicit user confirmation.",
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.prompt(
    name="shop_atb_list",
    title="Optimize ATB Shopping List",
    description="Search a multi-item grocery list at ATB Market, compare unit prices (UAH/kg or UAH/L), and check promos.",
)
def shop_atb_list_prompt(
    items_query: Annotated[str, Field(description="Comma-separated grocery items to price and compare, e.g. 'молоко, яйця, тунець, гречка'.")],
) -> str:
    """Prompt template guiding batch search, unit-price ranking, and cart staging at ATB."""
    return (
        f"Compare prices at the pinned ATB Market store for these items: {items_query}.\n"
        "1. Call search_multi in one batch call.\n"
        "2. Check ATB Card prices, unit prices (UAH/kg or UAH/L), and stock.\n"
        "3. Call get_product for top candidates that show low/unclear stock.\n"
        "4. Summarize best picks and ask before adding to manage_cart or staging submit_pickup_order(confirm_purchase=False)."
    )


@mcp.prompt(
    name="prepare_atb_pickup",
    title="Prepare ATB Cash Pickup",
    description="Inspect ATB cart, pickup time slots, and profile readiness before confirming cash-in-store checkout.",
)
def prepare_atb_pickup_prompt(
    day: Annotated[str, Field(description="Target pickup day: 'today' or 'tomorrow'.")] = "today",
) -> str:
    """Prompt template for safe two-step ATB Market cash pickup staging."""
    return (
        f"Prepare an ATB Market pickup order for {day} with cash payment in store ('Оплата в магазині').\n"
        "1. Call manage_cart(action='get') and get_account_profile().\n"
        f"2. Call submit_pickup_order(day='{day}', if_no_product=1, paymethod='cash', confirm_purchase=False).\n"
        "3. Present exact items, total UAH, available 1-hour slots, replacement rule, and any missing user_name/user_email.\n"
        "4. Never pass confirm_purchase=True until the user explicitly confirms."
    )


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
