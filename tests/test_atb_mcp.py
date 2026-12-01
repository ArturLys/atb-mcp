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
                    "get_orders_and_receipts",
                }.issubset(names)
                for t in tools_resp.tools:
                    assert t.description and len(t.description) < 220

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
        assert "ATB Promotions" in res_promos

        client = atb_mcp._get_client()
        if client._bearer_token:
            cart_md = await atb_mcp.manage_cart(action="get", city_id=433, shop_id=1679)
            assert "ATB Cart" in cart_md

    asyncio.run(_run())
