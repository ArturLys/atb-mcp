"""Tests for atb-mcp: keyless stdio boot, unit pricing, and live tool calls."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import atb_mcp
from atb_api import AtbProduct
from atb_mcp import extract_unit_price


def test_extract_unit_price() -> None:
    p1 = AtbProduct(productCode=1, title="Молоко 0,9 кг Своя Лінія 1%", newPrice="52.60")
    assert extract_unit_price(p1) == "58.44 UAH/kg"
    p2 = AtbProduct(productCode=2, title="Сік Sandora 950мл", newPrice="95.00")
    assert extract_unit_price(p2) == "100.00 UAH/L"
    weighed = AtbProduct(productCode=152371, title="Філе Своя лінія куряче", newPrice="339.89", quantityType="кг")
    assert extract_unit_price(weighed) == "339.89 UAH/kg"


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
                await session.initialize()
                tools_resp = await session.list_tools()
                names = {t.name for t in tools_resp.tools}
                assert {
                    "search_products",
                    "search_multi",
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

                prompts_resp = await session.list_prompts()
                assert {"shop_atb_list", "prepare_atb_pickup"}.issubset({p.name for p in prompts_resp.prompts})
                resources_resp = await session.list_resources()
                assert any(str(r.uri) == "atb://guide/pickup-rules" for r in resources_resp.resources)

                # Keyless search works cleanly
                res = await session.call_tool("search_products", {"query": "молоко", "limit": 3})
                text = res.content[0].text
                assert "| Title | Price |" in text
                assert "UAH" in text

                # Auth-required tool fails politely instead of crashing server
                res_auth = await session.call_tool("manage_cart", {"action": "get"})
                assert "Authentication required" in res_auth.content[0].text

    asyncio.run(_run())


def test_live_atb_mcp_tools() -> None:
    async def _run() -> None:
        res_batch = await atb_mcp.search_multi(["молоко", "гречка"], shop_id=1679, limit_per_query=2)
        assert "ATB Batch Search" in res_batch
        assert "### молоко" in res_batch

        res_html = await atb_mcp.search_products("сир", shop_id=1679, limit=3, format="html")
        assert "<!DOCTYPE html>" in res_html

        res_promos = await atb_mcp.get_promos(city_id=433, shop_id=1679)
        assert "ATB Promotions" in res_promos and "through " in res_promos

        # Старий Самбір by name; then its 6-digit shopId alone, no city_id.
        shops = await atb_mcp.find_shops(city="Старий Самбір")
        assert "`shop_id:1439` `city_id:1553`" in shops
        sale = await atb_mcp.search_products("чипси", shop_id=200677, promo_only=True, limit=5)
        assert "(on sale)" in sale and " was " in sale and "Хіт" not in sale
        p1 = await atb_mcp.browse_categories(category_id=575, shop_id=1439, page=1, limit=10)
        p2 = await atb_mcp.browse_categories(category_id=575, shop_id=1439, page=2, limit=10)
        codes = lambda md: {line.rsplit("`", 2)[-2] for line in md.splitlines() if line.startswith("| ") and "`" in line}  # noqa: E731
        assert codes(p1) and not codes(p1) & codes(p2)

        client = atb_mcp._get_client()
        if client._bearer_token:
            cart_md = await atb_mcp.manage_cart(action="get", city_id=433, shop_id=1679)
            assert "ATB Cart" in cart_md

    asyncio.run(_run())


def test_submit_pickup_order_and_cancel_safeguards(monkeypatch) -> None:
    from atb_api.models import CartItem, CartState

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
