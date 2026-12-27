"""Tests for atb-mcp: keyless stdio boot, unit pricing, and live tool calls."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import atb_mcp
from atb_api import ApiResponseError, AtbProduct, AuthRequiredError, SessionStore
from atb_api.models import CartItem, CartState
from atb_mcp import extract_unit_price


def test_extract_unit_price() -> None:
    p1 = AtbProduct(productCode=1, title="Молоко 0,9 кг Своя Лінія 1%", newPrice="52.60")
    assert extract_unit_price(p1) == "58.44 грн/кг"
    p2 = AtbProduct(productCode=2, title="Сік Sandora 950мл", newPrice="95.00")
    assert extract_unit_price(p2) == "100.00 грн/л"
    weighed = AtbProduct(productCode=152371, title="Філе Своя лінія куряче", newPrice="339.89", quantityType="кг")
    assert extract_unit_price(weighed) == "339.89 грн/кг"


def test_pickup_view_shows_one_shop_id() -> None:
    rec = {"receivingMethodId": 1, "shopId": 101494, "oldShopId": 1679, "cityId": 433,
           "shopCity": "Львів", "shopAddress": "вул. Городоцька, 64"}
    assert atb_mcp._pickup_view(rec) == {
        "method": "pickup", "shop_id": 1679, "city_id": 433, "city": "Львів", "address": "вул. Городоцька, 64",
    }


def test_keyless_stdio_boot_and_list_tools(tmp_path: Path) -> None:
    async def _run() -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("ATB_")}
        env["ATB_SESSION_FILE"] = str(tmp_path / "nonexistent.json")
        env["ATB_CITY_ID"] = "433"
        env["ATB_SHOP_ID"] = "1679"
        server = StdioServerParameters(
            command=sys.executable,
            args=["-m", "atb_mcp"],
            cwd=str(Path(atb_mcp.__file__).resolve().parent),
            env=env,
        )
        async with stdio_client(server) as (read, write):
            async with ClientSession(read, write) as session:
                hello = await session.initialize()
                assert hello.serverInfo.version == atb_mcp._version()
                tools_resp = await session.list_tools()
                names = {t.name for t in tools_resp.tools}
                assert {
                    "search_products",
                    "search_multi",
                    "find_substitutes",
                    "check_shopping_list",
                    "manage_favorites",
                    "account_login",
                    "browse_categories",
                    "get_product",
                    "get_promos",
                    "find_shops",
                    "set_pickup_shop",
                    "manage_cart",
                    "preview_checkout_and_slots",
                    "get_account_profile",
                    "submit_pickup_order",
                    "get_orders_and_receipts",
                    "cancel_order",
                }.issubset(names)
                for t in tools_resp.tools:
                    # Glama TDQS: say when to use it, describe every parameter, declare side effects.
                    assert t.description and 120 < len(t.description) < 700, t.name
                    assert t.annotations is not None and t.annotations.readOnlyHint is not None, t.name
                    for pname, prop in t.inputSchema.get("properties", {}).items():
                        assert prop.get("description"), f"{t.name}.{pname} has no description"

                # The list card: the tool names a page the server really has, as an MCP Apps page.
                card = next(t for t in tools_resp.tools if t.name == "check_shopping_list").meta["ui"]["resourceUri"]
                page = (await session.read_resource(card)).contents[0]
                assert page.mimeType == "text/html;profile=mcp-app" and page.meta["ui"]["csp"]["resourceDomains"]

                prompts_resp = await session.list_prompts()
                assert {"shop_atb_list", "prepare_atb_pickup"}.issubset({p.name for p in prompts_resp.prompts})
                resources_resp = await session.list_resources()
                assert any(str(r.uri) == "atb://guide/pickup-rules" for r in resources_resp.resources)

                # Auth-required tool fails politely instead of crashing server
                res_auth = await session.call_tool("manage_cart", {"action": "get"})
                assert "account_login" in res_auth.content[0].text
                status = await session.call_tool("account_login", {})
                assert "не виконано" in status.content[0].text

    asyncio.run(_run())


@pytest.mark.live
def test_live_atb_mcp_tools() -> None:
    async def _run() -> None:
        res_batch = await atb_mcp.search_multi(["молоко", "гречка"], shop_id=1679, limit_per_query=2)
        assert "пошук за списком" in res_batch
        assert "### молоко" in res_batch

        res_html = await atb_mcp.search_products("сир", shop_id=1679, limit=3, format="html")
        assert "<!DOCTYPE html>" in res_html

        res_promos = await atb_mcp.get_promos(city_id=433, shop_id=1679)
        assert "Акції АТБ" in res_promos and "включно" in res_promos

        # Старий Самбір by name; then its 6-digit shopId alone, no city_id.
        shops = await atb_mcp.find_shops(city="Старий Самбір")
        assert "`shop_id:1439` `city_id:1553`" in shops
        sale = await atb_mcp.search_products("чипси", shop_id=200677, promo_only=True, limit=5)
        assert "лише зі знижкою" in sale and " було " in sale and "Хіт" not in sale
        p1 = await atb_mcp.browse_categories(category_id=575, shop_id=1439, page=1, limit=10)
        p2 = await atb_mcp.browse_categories(category_id=575, shop_id=1439, page=2, limit=10)
        codes = lambda md: {line.rsplit("`", 2)[-2] for line in md.splitlines() if line.startswith("| ") and "`" in line}  # noqa: E731
        assert codes(p1) and not codes(p1) & codes(p2)

        tree = await atb_mcp.browse_categories()
        assert "  - " in tree and tree.count("`id:") > 150

        listed = await atb_mcp.search_products("молоко", shop_id=1679, limit=2)
        code = listed.rsplit("`", 2)[-2]
        subs = await atb_mcp.find_substitutes(code, shop_id=1679)
        assert subs.count("`code:") >= 3
        checked = await atb_mcp.check_shopping_list([{"code": code, "quantity": 2}, {"code": "999999999"}], budget=5, shop_id=1679)
        assert "Разом:" in checked and "не знайдено" in checked and "Понад бюджет 5 грн" in checked

    asyncio.run(_run())


def test_submit_pickup_order_and_cancel_safeguards(monkeypatch) -> None:
    async def _run() -> None:
        calls: list[str] = []

        class FakeClient:
            session = type("S", (), {"city_id": 433, "shop_id": 1679})()

            async def get_cart(self, **kwargs):  # type: ignore[no-untyped-def]
                return CartState(
                    items=[CartItem(productCode=101, title="Молоко", quantity=1, newPrice="42.50")],
                    summary={"total": 42.5},
                )

            async def get_receiving_method(self):  # type: ignore[no-untyped-def]
                return {"receivingMethodId": 1, "cityId": 433, "oldShopId": 1679, "shopAddress": "вул. Городоцька, 64"}

            async def get_checkout_data(self, **kwargs):  # type: ignore[no-untyped-def]
                return {"date": {"todayStart": 1796076000}, "paymethod": {"online": "abank", "cash": "cash"}}

            async def get_time_slots(self, **kwargs):  # type: ignore[no-untyped-def]
                return [{"value": "68400-72000", "text": "19:00 - 20:00"}]

            async def get_profile(self):  # type: ignore[no-untyped-def]
                return {"firstName": "", "email": ""}

            async def get_order_statuses(self):  # type: ignore[no-untyped-def]
                return {"statuses": [{"code": 1, "label": "Новий"}]}

            def normalize_if_no_product(self, val):  # type: ignore[no-untyped-def]
                return 1

            def build_pickup_order_payload(self, cd, **kwargs):  # type: ignore[no-untyped-def]
                from atb_api import AtbClient

                return AtbClient.build_pickup_order_payload(cd, **kwargs)

            async def create_order(self, payload, *, confirm_purchase: bool = False):  # type: ignore[no-untyped-def]
                calls.append(f"create:{confirm_purchase}")
                return {"orderId": 999, "payload": payload}

            async def get_cancel_reasons(self):  # type: ignore[no-untyped-def]
                return [{"id": 1, "name": "Передумав"}]

            async def cancel_order(self, oid, **kwargs):  # type: ignore[no-untyped-def]
                calls.append(f"cancel:{oid}:{kwargs.get('confirm_cancel')}")
                return {"ok": True}

        monkeypatch.setattr(atb_mcp, "_get_client", lambda: FakeClient())

        staged = await atb_mcp.submit_pickup_order(confirm_purchase=False)
        assert '"status": "staged_review_required"' in staged
        assert "Оплата в магазині" in staged
        assert '"user_name"' in staged and '"user_email"' in staged
        assert calls == []

        submitted = await atb_mcp.submit_pickup_order(
            slot="19:00 - 20:00",
            user_name="Test Buyer",
            user_email="buyer@example.com",
            confirm_purchase=True,
        )
        assert '"status": "submitted"' in submitted
        assert calls == ["create:True"]

        cancel_guard = await atb_mcp.cancel_order(order_id=999, confirm_cancel=False)
        assert '"status": "confirmation_required"' in cancel_guard
        assert calls == ["create:True"]

        prof = await atb_mcp.get_account_profile()
        assert '"profile_ready": false' in prof
        assert '"user_name"' in prof and '"statuses"' in prof

    asyncio.run(_run())


class FakeShop:
    """A shop with four products and a cart that refuses what ATB refuses."""

    def __init__(self) -> None:
        def p(code: int, title: str, price: float, stock: float) -> AtbProduct:
            return AtbProduct(productCode=code, title=title, newPrice=price, inStockQuantity=stock, categoryId=1)

        self.goods = {
            "1": p(1, "Молоко 0,9 кг Молокія 2,5%", 60.0, 10),
            "2": p(2, "Молоко 0,9 кг Своя Лінія 2,5%", 45.0, 10),
            "3": p(3, "Молоко 0,9 кг Ферма 2,5%", 50.0, 0),
            "4": p(4, "Хліб 0,5 кг Кулиничі", 30.0, 2),
        }
        self.cart: dict[str, float] = {}
        self.favorites: list[str] = []
        self.signed_in = True

    async def resolve_target(self, city_id=None, shop_id=None):  # type: ignore[no-untyped-def]
        return 433, 1679

    async def get_product(self, code, **_):  # type: ignore[no-untyped-def]
        if str(code) not in self.goods:
            raise ApiResponseError(404, "Товар не знайдено")
        return self.goods[str(code)]

    async def get_category_products(self, category_id, **_):  # type: ignore[no-untyped-def]
        return list(self.goods.values())

    async def get_substitutes(self, product, *, limit=5, **_):  # type: ignore[no-untyped-def]
        from atb_api import find_similar

        return find_similar(product, list(self.goods.values()), limit=limit)

    async def resolve_shop(self, _):  # type: ignore[no-untyped-def]
        return None

    async def modify_cart(self, code, quantity, **_):  # type: ignore[no-untyped-def]
        if not self.signed_in:
            raise ApiResponseError(401, "Unauthorized")
        good = await self.get_product(code)
        if quantity > good.inStockQuantity:
            raise ApiResponseError(422, "Товару немає в наявності")
        self.cart[str(code)] = quantity

    async def clear_cart(self, **_):  # type: ignore[no-untyped-def]
        self.cart = {}

    async def get_cart(self, **_):  # type: ignore[no-untyped-def]
        items = [CartItem(productCode=c, title=self.goods[c].title, quantity=q, newPrice=self.goods[c].newPrice) for c, q in self.cart.items() if q]
        total = sum(float(i.newPrice) * i.quantity for i in items)
        return CartState(items=items, summary={"totalSum": total, "totalAtbCard": total * 0.95})

    async def set_favorite(self, code, favorite=True):  # type: ignore[no-untyped-def]
        await self.get_product(code)
        self.favorites = [c for c in self.favorites if c != code] + ([code] if favorite else [])

    async def get_favorites(self, **_):  # type: ignore[no-untyped-def]
        return [self.goods[c] for c in self.favorites]


@pytest.fixture
def shop(monkeypatch: pytest.MonkeyPatch) -> FakeShop:
    fake = FakeShop()
    monkeypatch.setattr(atb_mcp, "_get_client", lambda: fake)
    return fake


def _line(code: str, quantity: float = 1) -> dict[str, object]:
    return {"productCode": code, "quantity": quantity}


def test_cart_keeps_going_past_a_refused_line(shop: FakeShop) -> None:
    out = asyncio.run(atb_mcp.manage_cart("set", [_line("3"), _line("999"), _line("1", 2)]))
    assert shop.cart == {"1": 2}
    assert "**Разом: 120.00 грн**" in out and "з карткою АТБ 114.00 грн" in out
    assert "код 3, кількість 1: Товару немає в наявності" in out and "код 999" in out

    shop.signed_in = False  # not about one line: stop and say what to do
    assert "account_login" in asyncio.run(atb_mcp.manage_cart("set", [_line("1")]))


def test_cart_limit_counts_what_is_already_there(shop: FakeShop) -> None:
    shop.cart = {"1": 2}
    out = asyncio.run(atb_mcp.manage_cart("set", [_line("4")], max_total=140))
    assert "Кошик не змінено" in out and "150.00" in out and shop.cart == {"1": 2}
    asyncio.run(atb_mcp.manage_cart("set", [_line("4")], max_total=150))
    assert shop.cart == {"1": 2, "4": 1}
    # Lowering a line replaces its old cost, and clear=True forgets the rest.
    asyncio.run(atb_mcp.manage_cart("set", [_line("1", 1)], max_total=90))
    assert shop.cart["1"] == 1
    asyncio.run(atb_mcp.manage_cart("set", [_line("2")], clear=True, max_total=45))
    assert shop.cart == {"2": 1}


def test_shopping_list_total_substitutes_and_budget(shop: FakeShop) -> None:
    items = [_line("1", 2), _line("3"), _line("4", 5), _line("999")]
    out = asyncio.run(atb_mcp.check_shopping_list(items))
    assert "**Разом: 270.00 грн**" in out  # 2 milks and 5 loaves; the sold-out milk is not in it
    assert "є лише 2 шт" in out and "не знайдено" in out and "Не враховано позицій, яких немає: 2." in out
    assert "Чим замінити" in out and "Своя Лінія" in out
    assert not shop.cart

    fits = asyncio.run(atb_mcp.check_shopping_list([_line("1")], budget=60))
    assert "вкладається, лишається 0.00" in fits
    swap = asyncio.run(atb_mcp.check_shopping_list([_line("1", 2)], budget=100))
    assert "Понад бюджет 100 грн на 20.00" in swap and "дешевше на 30.00 грн" in swap and "вийде 90.00 грн" in swap
    stuck = asyncio.run(atb_mcp.check_shopping_list([_line("4")], budget=10))
    assert "бракує 20.00 грн" in stuck


def _tap(items: list[dict[str, object]], budget: float | None, *taps: str) -> dict[str, Any]:
    """Open the card on this list, press buttons by the start of their label ('GO' is the cart button)."""
    listed = json.loads(asyncio.run(atb_mcp.check_shopping_list(items, budget=budget, format="json")))
    job = json.dumps({"html": atb_mcp.CARD_HTML, "list": listed, "taps": taps})
    run = subprocess.run(["node", str(Path(__file__).with_name("tap_card.mjs"))], input=job, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


@pytest.mark.skipif(not shutil.which("node"), reason="needs Node")
def test_card_counts_swaps_and_fills_the_cart(shop: FakeShop) -> None:
    out = _tap([_line("1", 2), _line("4")], 130, "Молоко 0,9 кг Своя Лінія", "Більше: Хліб", "GO")
    assert out["totals"] == ["150,00 грн", "120,00 грн", "150,00 грн", "150,00 грн"]
    assert out["cart"][0]["items"] == [{"productCode": "2", "quantity": 2}, {"productCode": "4", "quantity": 2}]
    assert "код 2, 2 шт" in out["told"] and "поклав" in out["told"]

    # A stand-in that is already on the list adds up; undoing it after the cart was filled takes it back out.
    out = _tap([_line("2"), _line("3")], None, "Взяти Молоко 0,9 кг Своя Лінія", "GO", "Повернути", "Менше: Молоко", "GO")
    assert out["totals"] == ["45,00 грн", "90,00 грн", "90,00 грн", "45,00 грн", "0,00 грн", "0,00 грн"]
    assert [c["items"] for c in out["cart"]] == [[{"productCode": "2", "quantity": 2}], [{"productCode": "2", "quantity": 0}]]


def test_card_is_self_contained() -> None:
    assert not re.findall(r"""(?:src|href)=["'](?!#)|@import|url\(""", atb_mcp.CARD_HTML)
    assert "innerHTML" not in atb_mcp.CARD_HTML  # titles come from ATB's catalogue, so they are only ever text


def test_favorites_and_missing_codes(shop: FakeShop) -> None:
    out = asyncio.run(atb_mcp.manage_favorites("add", ["1", "999"]))
    assert shop.favorites == ["1"] and "Молокія" in out and "код 999" in out
    asyncio.run(atb_mcp.manage_favorites("remove", ["1"]))
    assert shop.favorites == []


def test_sign_in_page_updates_the_running_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from atb_api import AsyncAtbClient

    for name in ("ATB_TOKEN", "ATB_SHOP_ID", "ATB_CITY_ID"):
        monkeypatch.delenv(name, raising=False)
    client = AsyncAtbClient(session_store=SessionStore(tmp_path / "s.json"), city_id=433, shop_id=1679)
    monkeypatch.setattr(atb_mcp, "_get_client", lambda: client)
    monkeypatch.setattr(atb_mcp, "open_in_browser", lambda url: False)
    monkeypatch.setattr(atb_mcp._state, "login", None)

    first = asyncio.run(atb_mcp.account_login("login"))
    page = atb_mcp._state.login
    assert page is not None and page.url in first
    try:
        assert page.url in asyncio.run(atb_mcp.account_login("login"))  # asking twice keeps one page
        page.client.verify_otp = lambda code: setattr(page.client.session, "id_token", "jwt")  # type: ignore[method-assign]
        assert "Готово" in page._submit({"code": ["1234"]})
        assert client.session.id_token == "jwt" and client.session.shop_id == 1679
        assert asyncio.run(atb_mcp.account_login()) == "Вхід в АТБ виконано."
        asyncio.run(atb_mcp.account_login("logout"))
        assert not client.session.is_authenticated
    finally:
        page.close()


def test_errors_name_the_tool_that_fixes_them() -> None:
    from atb_api import ShopRequiredError

    assert "account_login" in atb_mcp._error(AuthRequiredError("x"))
    assert "account_login" in atb_mcp._error(ApiResponseError(401, "x"))
    assert "find_shops" in atb_mcp._error(ShopRequiredError("x"))
