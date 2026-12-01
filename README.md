# atb-mcp

Unofficial **Model Context Protocol (MCP)** server for **ATB Market** (Ukraine), powered by [`atb-api`](https://github.com/ArturLys/atb-api). Gives Claude and other AI assistants fast search across ATB stores, normalized UAH/kg unit prices, promo campaigns, cart management, pickup slot previews, and order history using pure HTTP (~40 MB RAM).

> **Educational & Community Wrapper**
> Built as an unofficial integration over ATB's mobile APIs (`curl_cffi` TLS impersonation + OIDC PKCE). Upstream API changes or Cloudflare rule updates can break calls at any time; tools surface explicit HTTP/auth errors gracefully. Strictly never submits real checkout orders or payments.

## Tools

| Tool | Purpose | Auth Required |
|---|---|---|
| `search_products` | Search ATB inventory via multisearch with price, UAH/kg or UAH/L unit cost, badges, and stock (`md`, `html`, `json`) | No (`shop_id` needed) |
| `search_multi` | Search up to 20 items concurrently in one call for cross-store price comparison | No (`shop_id` needed) |
| `browse_categories` | Inspect ATB's category tree or list items inside a category with ATB Card prices | No (`city_id` + `shop_id`) |
| `get_product` | Fetch extended item info (`inStockQuantity`, `cardPrice`, old/new price, unit text) | No |
| `get_promos` | List active ATB promotional campaigns for a store | No |
| `find_shops` | Search ATB stores by city/street or list pickup shops in a `city_id` | No |
| `set_pickup_shop` | Pin `city_id` / `shop_id` locally and sync active server self-pickup location | Yes (for server sync) |
| `manage_cart` | View, add, update (`quantity=0` removes), or clear the live ATB shopping cart | Yes |
| `preview_checkout_and_slots` | Read cart checkout options (`if_no_product`, pay methods) and pickup time slots | Yes |
| `get_orders_and_receipts` | Read active/completed orders and digital e-receipts | Yes |

## Quick Setup

### 1. Install

```bash
pip install git+https://github.com/ArturLys/atb-mcp.git
```

### 2. Configure Claude / MCP Client

```json
{
  "mcpServers": {
    "atb": {
      "command": "atb-mcp",
      "env": {
        "ATB_CITY_ID": "433",
        "ATB_SHOP_ID": "1679"
      }
    }
  }
}
```

### 3. Optional Login (for live cart, pickup slots, and orders)

Find your store with `atb shops --city ...`, then log in once via SMS OTP:

```bash
atb set-shop --city-id <CITY_ID> --shop-id <SHOP_ID>
atb login --phone +380XXXXXXXXX
```

Tokens stay locally in `~/.config/atb/session.json`.
