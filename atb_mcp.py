"""Unofficial MCP server for ATB Market: prices and stock, promos, shopping lists, cart, pickup orders, receipts."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import warnings
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError, version
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import AliasChoices, BaseModel, Field

warnings.filterwarnings("ignore", message=".*Proactor event loop.*")

from atb_api import (  # noqa: E402
    ApiResponseError,
    AsyncAtbClient,
    AtbClient,
    AtbError,
    AtbProduct,
    AuthRequiredError,
    ListLine,
    ShopRequiredError,
    Swap,
    cheaper_swaps,
    list_total,
)
from atb_api.login_page import LoginPage, open_in_browser  # noqa: E402
from atb_api.match import covers_query, norm  # noqa: E402
from atb_api.session import env_int  # noqa: E402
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
from atb_card import CARD_HTML, CARD_META, CARD_MIME, CARD_URI  # noqa: E402


def extract_unit_price(p: AtbProduct) -> str | None:
    """грн/кг, грн/л or грн/шт: weighed goods are priced per kg, packs by the size in the title."""
    return fmt_unit_price(p)


def _error(exc: Exception) -> str:
    """What went wrong and which tool fixes it."""
    if isinstance(exc, AuthRequiredError) or (isinstance(exc, ApiResponseError) and exc.status_code == 401):
        return "Помилка АТБ: потрібен вхід в акаунт. Виклич account_login(action='login'), користувач увійде на сторінці у своєму браузері."
    if isinstance(exc, ShopRequiredError):
        return "Помилка АТБ: не обрано магазин. Знайди його через find_shops(city=...) і запам'ятай через set_pickup_shop(shop_id=...)."
    return f"Помилка АТБ: {exc}"


def _closest_note(products: list[AtbProduct], query: str) -> str | None:
    if products and not any(covers_query(p, query) for p in products):
        return f"_Точного збігу з «{query}» немає, це найближче._"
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
        lines.append("_Нічого не знайдено._")
        return "\n".join(lines)

    lines.append("| Назва | Ціна | За кг / л / шт | Знижка | Залишок | Код |")
    lines.append("|---|---:|---:|---|---|---|")
    for p in products:
        cur = p.current_price
        price = f"{'≈' if p.fromSearchIndex else ''}{cur:.2f} грн" if cur is not None else "—"
        promo_parts = []
        if p.cardPrice and str(p.cardPrice) not in ("0", "0.0", "None", ""):
            promo_parts.append(f"з карткою АТБ {p.cardPrice}")
        if p.was_price:
            promo_parts.append(f"{p.discountText or ''} було {p.was_price:.2f}".strip())
        promo = " ".join(promo_parts) or "—"
        safe_title = (p.title or "").strip().replace("|", "/")
        lines.append(
            f"| {safe_title} | {price} | {extract_unit_price(p) or '—'} | {promo} | {fmt_stock(p) or '—'} | `{p.resolved_code}` |"
        )
    if any(p.fromSearchIndex for p in products):
        lines.append("\n≈ приблизна ціна з пошуку, цей магазин своєї не дав (причина в колонці «Залишок»).")
    return "\n".join(lines)


class _State:
    client: AsyncAtbClient | None = None
    login: LoginPage | None = None


_state = _State()


def _get_client() -> AsyncAtbClient:
    if _state.client is None:
        _state.client = AsyncAtbClient(
            city_id=env_int("ATB_CITY_ID"),
            shop_id=env_int("ATB_SHOP_ID"),
            token=os.environ.get("ATB_TOKEN"),
        )
    return _state.client


@asynccontextmanager
async def _lifespan(_: FastMCP):
    try:
        yield
    finally:
        if _state.login is not None:
            _state.login.close()
            _state.login = None
        if _state.client is not None:
            await _state.client.aclose()
            _state.client = None


mcp = FastMCP(
    "atb-mcp",
    instructions=(
        "Unofficial tools for ATB Market (АТБ), Ukraine's largest grocery chain. Prices and stock belong to one shop: "
        "if none is pinned, ask which city and street, then find_shops and set_pickup_shop. "
        "A shopping list goes search_multi -> check_shopping_list (real total, sold-out lines, budget) -> manage_cart. "
        "Compare by the unit price column (грн/кг, грн/л, грн/шт), not by pack price. Cart, favourites and orders need "
        "account_login; never ask for the phone number or SMS code in chat. Change the cart only when the user asked to. "
        "Before submit_pickup_order(confirm_purchase=True) or cancel_order(confirm_cancel=True) show the user the shop, "
        "items, total and slot, and get an explicit yes. Answer in the user's language."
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


_PARALLEL = 8
_TOKEN_FIELDS = {"access_token", "refresh_token", "id_token", "expires_at", "phone"}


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


@mcp.tool(title="Пошук товарів АТБ", annotations=_READ)
async def search_products(
    query: Annotated[str, Field(description="Product search text in Ukrainian or English, e.g. 'філе куряче' or 'rice'.")],
    shop_id: ShopId = None,
    page: Annotated[int, Field(ge=1, description="1-based results page.")] = 1,
    limit: Annotated[int, Field(ge=1, le=100, description="Items per page.")] = 20,
    promo_only: PromoOnly = False,
    format: Format = "md",
) -> str:
    """Search one ATB store for a single product query; returns the shop's price, грн/кг, грн/л or грн/шт unit price, real discount (was-price), stock and product code.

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
            header=f"АТБ: {query}{', лише зі знижкою' if promo_only else ''} (знайдено {total}, сторінка {page}/{pages})",
            store_label=f"shop_id {sid}",
            output_format=format,
        )
        note = _closest_note(items, query) if format == "md" else None
        return f"{out}\n\n{note}" if note else out
    except (AtbError, ValueError) as exc:
        return _error(exc)


@mcp.tool(title="Пошук за списком", annotations=_READ)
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
            # Twice as many as shown, so sold-out hits make room for ones on the shelf.
            *(client.search_products(q, shop_id=sid, limit=limit_per_query * 2, promo_only=promo_only) for q in batch),
            return_exceptions=True,
        )
        sections = [f"## АТБ: пошук за списком{', лише зі знижкою' if promo_only else ''} (shop_id {sid})"]
        for q, res in zip(batch, results):
            sections.append(f"\n### {q}")
            if isinstance(res, Exception):
                sections.append(f"_{_error(res)}_")
                continue
            items = res[1][:limit_per_query]
            if not items:
                sections.append("_Нічого не знайдено._")
                continue
            note = _closest_note(items, q)
            if note:
                sections.append(note)
            sections.extend(product_line(p) for p in items)
        return "\n".join(sections)
    except (AtbError, ValueError) as exc:
        return _error(exc)


@mcp.tool(title="Категорії АТБ", annotations=_READ)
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
            header=f"АТБ, категорія {category_id}{', лише зі знижкою' if promo_only else ''} (товарів {len(items)}, сторінка {page}/{pages})",
            store_label=f"shop_id {sid}",
            output_format=format,
        )
    except (AtbError, ValueError) as exc:
        return _error(exc)


@mcp.tool(title="Картка товару", annotations=_READ)
async def get_product(
    product_code: Annotated[str, Field(description="ATB product code from a search or category result (the `Code` column), e.g. '158012'.")],
    city_id: CityId = None,
    shop_id: ShopId = None,
    format: Format = "md",
) -> str:
    """Get full details for one ATB product you already have a code for.

    Returns the shop's price, was-price when discounted, ATB Card price, unit price (грн/кг, грн/л or грн/шт),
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
        price = f"{cur:.2f} грн" if cur else "—"
        if p.is_weighed:
            price += " за кг"
        if p.was_price:
            price += f" (було {p.was_price:.2f}{', ' + p.discountText if p.discountText else ''})"
        if p.cardPrice and str(p.cardPrice) not in ("0", "0.0"):
            price += f", з карткою АТБ {p.cardPrice}"
        return "\n".join([
            f"## {p.title.strip()}",
            f"- **Ціна**: {price}",
            f"- **За кг / л / шт**: {extract_unit_price(p) or '—'}",
            f"- **Залишок**: {fmt_stock(p) or '—'}",
            f"- **Бренд**: {p.brand_name or '—'}",
            f"- **Код**: `{p.resolved_code}`, крок продажу {p.step:g} {p.quantityType or 'шт'}",
        ])
    except (AtbError, ValueError) as exc:
        return _error(exc)


@mcp.tool(title="Акції АТБ", annotations=_READ)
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
            head = f"{pr.label} (до {pr.last_day} включно, товарів {pr.totalProducts})" if pr.last_day else pr.label
            table = _format_products_ai(pr.products, header=head, store_label=f"shop_id {sid}")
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
        return _error(exc)


@mcp.tool(title="Магазини АТБ", annotations=_READ)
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
        return _error(exc)


@mcp.tool(
    title="Обрати магазин",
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
        return f"Магазин shop_id={sid} (city_id={cid}) запам'ятовано на цьому комп'ютері. Після account_login його можна обрати і в акаунті."
    except (AtbError, ValueError) as exc:
        return _error(exc)


@mcp.tool(title="Чим замінити товар", annotations=_READ)
async def find_substitutes(
    product_code: Annotated[str, Field(description="ATB product code to replace (the `Код` column of any result).")],
    limit: Annotated[int, Field(ge=1, le=20, description="How many stand-ins to return.")] = 5,
    shop_id: ShopId = None,
) -> str:
    """Find what can replace one ATB product: items on the shelf in the same aisle, closest first.

    Closeness is the words of the title, fat percentage and pack size; ties go to the lower unit price. Use when an
    item is sold out or the user wants another brand. For a whole list use check_shopping_list, which does this for
    every missing line. The last results can be only loosely similar, so read the titles. Read-only, no login.
    """
    try:
        client = _get_client()
        _, sid = await client.resolve_target(None, shop_id)
        product = await client.get_product(product_code.strip(), shop_id=sid)
        items = await client.get_substitutes(product, shop_id=sid, limit=limit)
        head = f"## Заміни для «{product.title.strip()}» (shop_id {sid})\nЗараз: {product_line(product)[2:]}\n"
        return head + ("\n".join(product_line(p) for p in items) or "_Схожого в наявності немає._")
    except (AtbError, ValueError) as exc:
        return _error(exc)


async def _price_lines(client: AsyncAtbClient, wanted: list[CartLine], sid: int) -> list[ListLine]:
    """Shop cards for the wanted codes; the same code listed twice becomes one line."""
    merged: dict[str, float] = {}
    for w in wanted:
        merged[w.productCode.strip()] = merged.get(w.productCode.strip(), 0) + w.quantity
    gate = asyncio.Semaphore(_PARALLEL)

    async def one(code: str, quantity: float) -> ListLine:
        async with gate:
            try:
                return ListLine(code, quantity, product=await client.get_product(code, shop_id=sid))
            except (AtbError, ValueError) as exc:
                return ListLine(code, quantity, error=str(exc))

    return list(await asyncio.gather(*(one(c, q) for c, q in merged.items() if q > 0)))


async def _aisles(client: AsyncAtbClient, lines: list[ListLine], sid: int) -> dict[str, list[AtbProduct]]:
    ids = {str(line.product.categoryId) for line in lines if line.product and line.product.categoryId is not None}
    found = await asyncio.gather(*(client.get_category_products(int(c), shop_id=sid) for c in ids), return_exceptions=True)
    return {c: rows for c, rows in zip(ids, found) if isinstance(rows, list)}


def _unit(p: AtbProduct) -> str:
    return "кг" if p.is_weighed else "шт"


def _list_row(line: ListLine) -> str:
    p = line.product
    if p is None:
        return f"| код {line.code} | {line.quantity:g} | — | — | не знайдено: {line.error} | `{line.code}` |"
    state = "немає" if not line.available else f"є лише {line.stock:g} {_unit(p)}" if line.short else "є"
    if line.available and p.step and line.quantity < float(p.step):
        state += f", мінімум {p.step:g} {_unit(p)}"
    price = f"{p.current_price:.2f}" if p.current_price is not None else "—"
    if p.was_price:
        price += f" (було {p.was_price:.2f})"
    title = p.title.strip().replace("|", "/")
    return f"| {title} | {line.quantity:g} {_unit(p)} | {price} | {line.total:.2f} | {state} | `{line.code}` |"


def _card_product(p: AtbProduct) -> dict[str, Any]:
    pictures = (p.model_extra or {}).get("imageUrls") or [None]
    return {
        "code": p.resolved_code,
        "title": p.title.strip(),
        "price": p.current_price,
        "was_price": p.was_price,
        "unit": _unit(p),
        "step": float(p.step or 1),
        "stock": float(p.inStockQuantity or 0),
        "image": p.imageUrl or pictures[0],
    }


def _list_json(shop: str, budget: float | None, lines: list[ListLine], swaps: list[Swap]) -> str:
    """The list as data: what the card draws, and what a script can read."""
    cheaper = {s.line.code: _card_product(s.product) for s in swaps}
    return json.dumps(
        {
            "shop": shop,
            "budget": budget,
            "total": list_total(lines),
            "lines": [
                {
                    "code": x.code,
                    "quantity": x.quantity,
                    "total": x.total,
                    "error": x.error,
                    "product": _card_product(x.product) if x.product else None,
                    "cheaper": cheaper.get(x.code),
                    "substitutes": [_card_product(p) for p in x.substitutes],
                }
                for x in lines
            ],
        },
        ensure_ascii=False,
    )


@mcp.resource(CARD_URI, name="shopping_list_card", title="Картка списку АТБ", description="Interactive shopping list drawn by check_shopping_list.", mime_type=CARD_MIME, meta=CARD_META)
def shopping_list_card() -> str:
    return CARD_HTML


@mcp.tool(title="Порахувати список", annotations=_READ, meta={"ui": {"resourceUri": CARD_URI}, "ui/resourceUri": CARD_URI})
async def check_shopping_list(
    items: Annotated[
        list[CartLine],
        Field(min_length=1, max_length=60, description="Product codes with quantities (pieces, or kg for weighed goods), picked from search results."),
    ],
    budget: Annotated[float | None, Field(gt=0, description="Spending limit in UAH. When the list costs more, cheaper swaps of the same kind are proposed.")] = None,
    shop_id: ShopId = None,
    format: Annotated[Literal["md", "json"], Field(description="'md' for a readable list, 'json' for raw lines with stand-ins and a cheaper product per line.")] = "md",
) -> str:
    """Price a whole shopping list at one shop before touching the cart: line totals, exact stock, grand total.

    Sold-out and short lines come with stand-ins from the same aisle. With budget, says whether the list fits and,
    if not, the fewest swaps to a cheaper product of the same kind, fat percentage and pack size. Sold-out lines are
    not in the total, and this ignores what is already in the cart. Read-only, no login. Next step: manage_cart.
    Some apps also draw the list as a card where the user edits it and fills the cart themselves.
    """
    try:
        client = _get_client()
        _, sid = await client.resolve_target(None, shop_id)
        lines = await _price_lines(client, _cart_lines(items), sid)
        missing = [x for x in lines if x.product is not None and (not x.available or x.short)]
        total = list_total(lines)
        over = round(total - budget, 2) if budget else 0.0
        stand_ins = await asyncio.gather(
            *(client.get_substitutes(x.product, shop_id=sid, limit=3) for x in missing), return_exceptions=True
        )
        for line, subs in zip(missing, stand_ins):
            line.substitutes = subs if isinstance(subs, list) else []
        if format == "json":
            # Every possible swap: the user can still raise quantities and go over the budget.
            swaps = cheaper_swaps(lines, await _aisles(client, lines, sid), math.inf) if budget else []
            shop = await client.resolve_shop(sid)
            return _list_json(f"{shop.city_name}, {shop.street}" if shop else f"shop_id {sid}", budget, lines, swaps)
        out = [
            f"## Список АТБ (shop_id {sid})",
            "| Назва | Кількість | Ціна | Сума | Наявність | Код |",
            "|---|---:|---:|---:|---|---|",
            *(_list_row(x) for x in lines),
            f"\n**Разом: {total:.2f} грн**",
        ]
        if saved := round(sum(x.saved for x in lines), 2):
            out[-1] += f" (на знижках {saved:.2f} грн)"
        gone = [x for x in lines if not x.available]
        if gone:
            out.append(f"Не враховано позицій, яких немає: {len(gone)}.")
        if any(x.short for x in lines):
            out.append("Де на полиці менше, ніж треба, сума все одно за всю кількість. Кошик стільки не прийме.")
        if missing:
            out.append("\n### Чим замінити")
            for line in missing:
                out.append(f"{line.product.title.strip()}:")
                out.extend("  " + product_line(p) for p in line.substitutes)
                if not line.substitutes:
                    out.append("  _схожого в наявності немає_")
        if budget and over <= 0:
            out.append(f"\nУ бюджет {budget:g} грн вкладається, лишається {budget - total:.2f} грн.")
        elif budget:
            swaps = cheaper_swaps(lines, await _aisles(client, lines, sid), over)
            left = round(over - sum(s.saving for s in swaps), 2)
            out.append(f"\n### Понад бюджет {budget:g} грн на {over:.2f} грн")
            out.extend(f"- {s.line.product.title.strip()} → {product_line(s.product)[2:]}, дешевше на {s.saving:.2f} грн" for s in swaps)
            if left > 0:
                out.append(f"{'Навіть із цими замінами' if swaps else 'Дешевших товарів того самого виду немає,'} бракує {left:.2f} грн. Доведеться щось прибрати або взяти менше.")
            else:
                out.append(f"Із цими замінами вийде {total - sum(s.saving for s in swaps):.2f} грн.")
        return "\n".join(out)
    except (AtbError, ValueError) as exc:
        return _error(exc)


@mcp.tool(
    title="Обране",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True),
)
async def manage_favorites(
    action: Annotated[Literal["get", "add", "remove"], Field(description="'get' lists favourites; 'add' and 'remove' change them for product_codes.")] = "get",
    product_codes: Annotated[list[str] | None, Field(description="ATB product codes to add or remove. Ignored for 'get'.")] = None,
    shop_id: ShopId = None,
) -> str:
    """Read or change the account's favourites, the same 'Обране' list the ATB phone app shows.

    Good for things the user buys every week: 'get' returns them with today's price, discount and stock at the shop,
    ready for check_shopping_list or manage_cart. ATB keeps no quantities there. Needs account_login; never touches the cart.
    """
    try:
        client = _get_client()
        failed = []
        if action != "get":
            if not product_codes:
                return "Помилка АТБ: передай product_codes, коди товарів."
            for code in product_codes:
                try:
                    await client.set_favorite(code.strip(), action == "add")
                except AuthRequiredError:
                    raise
                except (AtbError, ValueError) as exc:
                    failed.append(f"- код {code}: {exc}")
        items = await client.get_favorites(shop_id=shop_id)
        _, sid = await client.resolve_target(None, shop_id)
        out = _format_products_ai(items, header="Обране в АТБ", store_label=f"shop_id {sid}") if items else "## Обране в АТБ\n_Поки порожньо._"
        return out + ("\n\nНе вийшло:\n" + "\n".join(failed) if failed else "")
    except (AtbError, ValueError) as exc:
        return _error(exc)


@mcp.tool(
    title="Вхід в акаунт АТБ",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True),
)
async def account_login(
    action: Annotated[
        Literal["status", "login", "logout"],
        Field(description="'status' says whether an account is signed in, 'login' opens the sign-in page, 'logout' forgets the account on this computer."),
    ] = "status",
) -> str:
    """Sign in to the user's ATB account, needed for the cart, favourites, pickup slots, orders and receipts.

    'login' opens a page on the user's own computer where they type their phone number and the SMS code. Those never
    pass through this chat: do not ask for them. Tell the user to finish there and say when done, then check 'status'.
    Search, prices, promos and shops work without signing in.
    """
    client = _get_client()
    if action == "logout":
        client.session_store.clear_tokens()
        client.session = client.session_store.load()
        return "Вихід виконано: дані входу стерто з цього комп'ютера. Обраний магазин лишився."
    if action == "status" or client.session.is_authenticated:
        if client.session.is_authenticated:
            return "Вхід в АТБ виконано."
        waiting = _state.login is not None and _state.login.is_open
        return f"Ще не ввійшли. Сторінка входу чекає: {_state.login.url}" if waiting and _state.login else "Вхід в АТБ не виконано."
    if _state.login is None or not _state.login.is_open:
        # The page has its own blocking client; both share the session file.
        page_client = AtbClient(session_store=client.session_store)

        def signed_in() -> None:
            client.session = client.session.model_copy(update=page_client.session.model_dump(include=_TOKEN_FIELDS))

        _state.login = LoginPage(page_client, signed_in)
        _state.login.start()
    opened = open_in_browser(_state.login.url)
    lead = "Сторінку входу відкрито в браузері" if opened else "Відкрий сторінку входу на цьому комп'ютері"
    return f"{lead}: {_state.login.url}\nТам треба ввести номер телефону й код з SMS. Сторінка діє 10 хвилин."


@mcp.tool(
    title="Кошик АТБ",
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
    max_total: Annotated[
        float | None,
        Field(gt=0, description="Spending limit in UAH for the whole cart. If the result would cost more, nothing is changed."),
    ] = None,
    city_id: CityId = None,
    shop_id: ShopId = None,
    format: Annotated[Literal["md", "json"], Field(description="'md' for a readable cart, 'json' for raw lines and totals.")] = "md",
) -> str:
    """Read or change the logged-in user's live ATB cart (the same cart the phone app shows). Never places an order.

    Returns the cart after changes: lines, prices, total, total with the ATB card, and every line ATB refused (sold out,
    not enough stock) with the reason; the other lines still go in. Needs login. clear=True and quantity 0 delete
    lines. Next: preview_checkout_and_slots shows pickup slots, submit_pickup_order places the order.
    """
    try:
        client = _get_client()
        lines = _cart_lines(items or []) if action != "get" else []
        if max_total is not None and lines:
            refusal = await _over_limit(client, lines, clear, max_total, city_id, shop_id)
            if refusal:
                return refusal
        if clear:
            await client.clear_cart(city_id=city_id, shop_id=shop_id)
        failed = []
        for item in lines:
            try:
                await client.modify_cart(
                    item.productCode, item.quantity, comment=item.comment, city_id=city_id, shop_id=shop_id
                )
            except ApiResponseError as exc:
                if exc.status_code not in (400, 404, 422):  # these are about the line; anything else is about the account or ATB
                    raise
                failed.append({"code": item.productCode, "quantity": item.quantity, "reason": str(exc).split(": ", 1)[-1]})
        cart = await client.get_cart(city_id=city_id, shop_id=shop_id)
        if format == "json":
            return json.dumps({**cart.model_dump(mode="json"), "not_added": failed}, ensure_ascii=False, indent=2)
        out = cart_to_markdown(cart)
        if failed:
            out += "\n\nАТБ не прийняв:\n" + "\n".join(f"- код {f['code']}, кількість {f['quantity']:g}: {f['reason']}" for f in failed)
        return out
    except (AtbError, ValueError) as exc:
        return _error(exc)


async def _over_limit(
    client: AsyncAtbClient, lines: list[CartLine], clear: bool, max_total: float, city_id: int | None, shop_id: int | None
) -> str | None:
    """Reason to leave the cart alone, or None when it would stay within max_total."""
    _, sid = await client.resolve_target(city_id, shop_id)
    kept = [] if clear else (await client.get_cart(city_id=city_id, shop_id=shop_id)).items
    changed = {x.productCode.strip() for x in lines}
    already = sum(float(i.newPrice or i.price or 0) * float(i.quantity) for i in kept if str(i.productCode) not in changed)
    last = {x.productCode.strip(): x for x in lines}  # the cart keeps the last quantity written for a code
    priced = await _price_lines(client, list(last.values()), sid)
    total = round(already + list_total(priced), 2)
    if total <= max_total:
        return None
    return (
        f"Кошик не змінено: вийшло б {total:.2f} грн, а ліміт {max_total:g} грн (понад на {total - max_total:.2f}). "
        "check_shopping_list з budget підкаже дешевші заміни."
    )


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


@mcp.tool(title="Години самовивозу", annotations=_READ)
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
                    "note": "АТБ показує години самовивозу лише для непорожнього кошика. Спершу додай щось через manage_cart.",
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
        return _error(exc)


@mcp.tool(
    title="Замовити самовивіз",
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
            return "Помилка АТБ: кошик порожній. Спершу додай товари через manage_cart."

        rec = await client.get_receiving_method()
        rec_id = int(rec.get("receivingMethodId", 1)) if isinstance(rec, dict) else 1
        if rec_id != 1:
            return (
                "Помилка АТБ: в акаунті обрано доставку, а не самовивіз. "
                "Спершу виклич set_pickup_shop."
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
        return _error(exc)


@mcp.tool(title="Замовлення і чеки", annotations=_READ)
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
        return _error(exc)


@mcp.tool(title="Профіль АТБ", annotations=_READ)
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
        return _error(exc)


@mcp.tool(
    title="Скасувати замовлення",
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
        return _error(exc)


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
    title="Зібрати список в АТБ",
    description="Знайти товари зі списку, порівняти за ціною за кілограм чи літр і порахувати суму.",
)
def shop_atb_list_prompt(
    items_query: Annotated[str, Field(description="Що купити, через кому: 'молоко, яйця, тунець, гречка'.")],
    budget: Annotated[str, Field(description="Ліміт у гривнях, якщо він є.")] = "",
) -> str:
    """Prompt template: batch search, unit-price choice, real total, then ask before the cart."""
    limit = f" Ліміт {budget} грн, передай його в budget." if budget.strip() else ""
    return (
        f"Збери в моєму АТБ такий список: {items_query}.\n"
        "1. Знайди все одним викликом search_multi.\n"
        "2. Вибирай за ціною за кг, л або шт серед того, що є в наявності.\n"
        f"3. Порахуй вибране через check_shopping_list.{limit}\n"
        "4. Покажи список із сумою і спитай, чи класти в кошик. Без моєї згоди manage_cart не змінюй."
    )


@mcp.prompt(
    name="prepare_atb_pickup",
    title="Підготувати самовивіз з АТБ",
    description="Перевірити кошик, вільні години й профіль перед замовленням з оплатою в магазині.",
)
def prepare_atb_pickup_prompt(
    day: Annotated[str, Field(description="'today' або 'tomorrow'.")] = "today",
) -> str:
    """Prompt template for the two-step pickup order: staged review first, real order only after a yes."""
    return (
        f"Підготуй самовивіз з АТБ на {'завтра' if day == 'tomorrow' else 'сьогодні'}, оплата в магазині.\n"
        "1. Виклич manage_cart(action='get') і get_account_profile().\n"
        f"2. Виклич submit_pickup_order(day='{day}', if_no_product=1, paymethod='cash', confirm_purchase=False).\n"
        "3. Покажи магазин, товари, суму, вільні години, що робити з відсутніми товарами і чого бракує в профілі.\n"
        "4. confirm_purchase=True передавай лише після мого чіткого «так»."
    )


def _version() -> str:
    try:
        return version("atb-mcp")
    except PackageNotFoundError:
        return "dev"


def main() -> None:
    """Run atb-mcp stdio MCP server (boots cleanly even without credentials)."""
    parser = argparse.ArgumentParser(prog="atb-mcp")
    parser.add_argument("--city-id", type=int, help="Default ATB cityId")
    parser.add_argument("--shop-id", type=int, help="Default ATB shop.id")
    parser.add_argument("--version", action="version", version=f"atb-mcp {_version()}")
    args, _ = parser.parse_known_args()
    mcp._mcp_server.version = _version()  # FastMCP reports its own version otherwise
    if args.city_id is not None:
        os.environ["ATB_CITY_ID"] = str(args.city_id)
    if args.shop_id is not None:
        os.environ["ATB_SHOP_ID"] = str(args.shop_id)
    mcp.run()


if __name__ == "__main__":
    main()
