"""Unofficial FastMCP server for ATB Market search, store pickup, promos, cart, and receipts."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import warnings
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import AliasChoices, BaseModel, Field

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


# Shared parameter types: every tool argument carries its own schema description.
Format = Annotated[
    Literal["md", "json", "html"],
    Field(description="Output format: 'md' (compact Markdown table, best for reasoning), 'json' (raw fields), 'html' (standalone page for a human)."),
]
ShopId = Annotated[
    int | None,
    Field(description="ATB shop.id (e.g. 1679) to scope prices and stock. Omit to use the pinned shop from set_pickup_shop / ATB_SHOP_ID."),
]
CityId = Annotated[
    int | None,
    Field(description="ATB cityId (e.g. 433 = Lviv). Omit to use the pinned city. Must match the city of shop_id."),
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
    format: Format = "md",
) -> str:
    """Search one ATB store for a single product query; returns price, UAH/kg or UAH/L unit price, ATB Card / promo badge, stock and product code.

    Use for one item. For a shopping list of several items use search_multi (one call, concurrent);
    for full details on a known code use get_product. Read-only, works without login.
    """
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


@mcp.tool(title="Search a shopping list at ATB", annotations=_READ)
async def search_multi(
    queries: Annotated[
        list[str],
        Field(min_length=1, description="One search text per list item, e.g. ['рис', 'філе куряче', 'яйця']. Items past the first 20 are ignored."),
    ],
    shop_id: ShopId = None,
    limit_per_query: Annotated[int, Field(ge=1, le=20, description="Top matches returned per query.")] = 5,
) -> str:
    """Search a whole shopping list (up to 20 queries) at one ATB store in a single concurrent call.

    Prefer this over repeated search_products when pricing a list or comparing against another store.
    Returns a short section per query (title, price, unit price, badge, stock, code); a failed query
    shows its error inline without failing the rest. Read-only, works without login.
    """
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


@mcp.tool(title="Browse ATB categories", annotations=_READ)
async def browse_categories(
    category_id: Annotated[
        int | None,
        Field(description="Omit to get the category tree with ids. Pass an id from that tree to list the products inside it."),
    ] = None,
    page: Annotated[int, Field(ge=1, description="1-based page of products (only used with category_id).")] = 1,
    city_id: CityId = None,
    shop_id: ShopId = None,
    format: Format = "md",
) -> str:
    """Browse ATB's catalog by aisle instead of by keyword.

    Two modes: without category_id returns the full category tree (ids and names); with category_id
    returns that category's products for the shop, paged, with ATB Card prices and stock. Use it when
    the user wants to see what an aisle has; use search_products when they name a product. Read-only.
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

        items = await client.get_category_products(category_id, city_id=city_id, shop_id=shop_id, page=page)
        return _format_products_ai(
            items,
            header=f"ATB Category {category_id} (page {page})",
            store_label=f"shop:{shop_id or client.session.shop_id}",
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

    Returns regular / promo / ATB Card price, unit price, exact stock count at the shop, sale step
    (pieces or kg) and badge. Stock and price are per shop, so pass the shop you will order from.
    Use search_products first if you only have a name. Read-only.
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


@mcp.tool(title="List ATB promo campaigns", annotations=_READ)
async def get_promos(
    city_id: CityId = None,
    shop_id: ShopId = None,
    format: Annotated[Literal["md", "json"], Field(description="'md' for a readable list, 'json' for raw campaign data.")] = "md",
) -> str:
    """List the promo campaigns running at an ATB shop right now (e.g. '-20% on meat', 'Economy').

    Campaign-level overview: use it to answer 'what's on sale'. Discounted items themselves show up
    with badges and old prices in search_products / browse_categories. Falls back to the pinned shop;
    read-only, works without login.
    """
    try:
        client = _get_client()
        promos = await client.get_promotions(city_id=city_id, shop_id=shop_id)
        if format == "json":
            return json.dumps([p.model_dump(mode="json") for p in promos], ensure_ascii=False, indent=2)
        return promos_to_markdown(promos)
    except (AtbError, ValueError) as exc:
        return f"ATB error: {exc}"


@mcp.tool(title="Find ATB shops", annotations=_READ)
async def find_shops(
    city: Annotated[str | None, Field(description="City name to search, e.g. 'Львів'. Ignored when pickup_only=True (that mode uses city_id).")] = None,
    street: Annotated[str | None, Field(description="Street fragment to filter by, e.g. 'Городоцька'.")] = None,
    pickup_only: Annotated[bool, Field(description="True = only shops that accept online pickup orders in city_id. Use this before set_pickup_shop.")] = False,
    city_id: CityId = None,
    limit: Annotated[int, Field(ge=1, le=200, description="Maximum shops returned.")] = 20,
    format: Format = "md",
) -> str:
    """Find ATB shops and their ids (cityId, shop.id) by city and street.

    Two modes: a general shop lookup by city/street name, or pickup_only=True to list the shops in a
    cityId that take pickup orders. Feed the ids it returns into set_pickup_shop and the shop_id
    parameters of other tools. Read-only, works without login.
    """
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


@mcp.tool(
    title="Set ATB pickup shop",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True),
)
async def set_pickup_shop(
    city_id: Annotated[int, Field(description="ATB cityId of the shop, from find_shops.")],
    shop_id: Annotated[int, Field(description="ATB shop.id that accepts pickup, from find_shops(pickup_only=True).")],
) -> str:
    """Make a shop the default for every other tool and, when logged in, the account's pickup shop.

    Saves city_id/shop_id to the local session file. With a login it also switches the ATB account to
    'Самовивіз' at that shop (the same as picking a shop in the app), which submit_pickup_order requires.
    Safe to repeat; does not touch the cart. Get the ids from find_shops first.
    """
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
                "receiving_method": rec,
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
