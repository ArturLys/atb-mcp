# ATB MCP: ATB Market prices, promos and cart for Claude

[Українською](https://github.com/ArturLys/atb-mcp/blob/main/README.md)

An MCP server for ATB Market (АТБ), the Ukrainian grocery chain. It gives Claude, Cursor and other AI agents the prices, discounts and exact stock of one particular shop. An agent can price a shopping list against a budget, fill the cart and place a pickup order. The cart is the one in the ATB phone app, so you can start in the chat and finish on your phone.

This is an unofficial project with no connection to ATB.

## What it looks like

Ask Claude for a shopping list and it draws it as a card in the chat. You change amounts with the buttons, take a cheaper swap with one tap, and "У кошик" puts everything in your ATB cart.

![An ATB shopping list card in a Claude chat: prices, discounts, quantity buttons and cheaper swaps](https://raw.githubusercontent.com/ArturLys/atb-mcp/main/docs/card.png)

These are groceries for an Olivier salad with a 420 UAH limit, at real prices from a shop in Lviv on 28 December 2026. The list came out 26.96 over, so the server found cheaper peas and mayonnaise, which bring it down to 407.16.

Claude Desktop draws the card, and so do [other apps that support MCP Apps](https://modelcontextprotocol.io/extensions/client-matrix). In a terminal the same list comes as a table.

## Install

**Claude Desktop:** download `atb-mcp.mcpb` from the [latest release](https://github.com/ArturLys/atb-mcp/releases/latest), open it and press Install. You don't need Python; Claude downloads what it needs on first start.

**Claude Code:** `claude mcp add atb -- uvx atb-mcp`

**Cursor, VS Code and the rest:** install [uv](https://docs.astral.sh/uv/getting-started/installation/) and add this to your MCP config:

```json
{
  "mcpServers": {
    "atb": { "command": "uvx", "args": ["atb-mcp"] }
  }
}
```

`pip install atb-mcp` works too (Python 3.10+). The command is then `atb-mcp`.

Every ATB has its own prices and stock, so start by telling the agent where you shop: "my ATB is on Horodotska in Lviv". It finds the shop and remembers it.

## Signing in

Search, prices, promos, shops and list pricing need no account. For the cart, favourites, orders and receipts, say "sign in to ATB". A page served from your own computer opens in your browser, and you type your phone number and SMS code there. Neither goes through the chat. The login is kept in `~/.config/atb/session.json`; "sign out of ATB" erases it.

## Tools

| Tool | What it does | Sign-in |
|---|---|---|
| `search_products` | Find a product: price, old price, price per kg, litre or piece, stock | no |
| `search_multi` | Up to 20 searches in one call | no |
| `check_shopping_list` | Price a list, flag what is missing, fit it into a budget. Draws the card | no |
| `find_substitutes` | In-stock stand-ins from the same aisle | no |
| `get_product` | One product's card | no |
| `browse_categories` | Every aisle and what is in it | no |
| `get_promos` | The shop's campaigns, their last day and items | no |
| `find_shops` | Shops by city and street, typos allowed | no |
| `set_pickup_shop` | Remember a shop | no |
| `account_login` | Sign in, sign out, check | |
| `manage_cart` | Read and change the cart; `max_total` keeps it under a sum | yes |
| `manage_favorites` | Favourites from the ATB app | yes |
| `preview_checkout_and_slots` | Free pickup hours | yes |
| `submit_pickup_order` | Order pickup, pay in the shop | yes |
| `cancel_order` | Cancel an order | yes |
| `get_orders_and_receipts` | Orders, pickup code, receipts | yes |
| `get_account_profile` | Whether the name and email an order needs are filled in | yes |

## Good to know

The card's cart button changes your real cart but orders nothing. Orders take two steps. The agent shows the shop, items, total and hour first and sends the order only after you agree. Online payment and home delivery are not supported.

When ATB refuses an item, the rest of the list still goes into the cart and the agent tells you what was refused and why.

An automatic swap has to be the same kind of product with about the same fat content and pack size. Lactose-free milk is never swapped for regular milk.

Tool output is in Ukrainian, like the shop. The agent answers in your language.

## Settings

All optional, set as environment variables.

| Variable | Purpose |
|---|---|
| `ATB_SHOP_ID` | Default shop, the number comes from `find_shops` |
| `ATB_OVER_18` | `true` to see price and stock of alcohol and tobacco |
| `ATB_USER_NAME`, `ATB_USER_EMAIL` | Name and email for orders when the ATB profile has none |
| `ATB_SESSION_FILE` | Another place for the session file |

## How it works

The server makes the same plain HTTP requests as ATB's mobile app and runs no browser. On my laptop a 12-item list is searched in under a second. None of these addresses are officially documented, so an app update can break something. If it does, please [open an issue](https://github.com/ArturLys/atb-mcp/issues).

The requests live in a separate library, [atb-api](https://github.com/ArturLys/atb-api), which you can use in your own bot or script. What I learned about the API is in [API.md](https://github.com/ArturLys/atb-mcp/blob/main/API.md). You can look at the tools without installing anything [on Glama](https://glama.ai/mcp/servers/ArturLys/atb-mcp).

License: [MIT](https://github.com/ArturLys/atb-mcp/blob/main/LICENSE).
