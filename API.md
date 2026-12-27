# ATB Market Unofficial HTTP API Notes

ATB's mobile backend spans several origins and requires `curl_cffi` TLS impersonation plus `Accept: application/json` to avoid Cloudflare 403 challenges and XML fallback responses.

## Origins
- Online Store: `https://api.zakaz.atbmarket.com/api/v3`
- Registration SMS: `https://mobapp.atbmarket.com/register`
- OIDC Auth: `https://mobapp.atbmarket.com/auth`
- Fast Search: `https://api.multisearch.io/?id=11280&key=63a6d0a760fd2d0562c4061b78e64754&lang=uk`
- E-Receipts: `https://ereceipt.atbmarket.com/EReceipt_MP/eReceipts/1.0`

## Store Headers & Query Params
- Required headers on Online Store: `Accept: application/json`, `testzonetoken: VF63PZSVqnKypU`, `Shop-ID: <shop.id>`
- Authenticated requests send `Authorization: Bearer <id_token>` (note: ATB uses the OIDC `id_token` ES256 JWT as its Bearer token)
- Target query parameters on catalog/cart/checkout endpoints: `cityId`, `shopId` (using `shop.id`, e.g., `1679`), `isOver18`

## Store ID Distinction (`id` vs `shopId`)
Each shop object has three numbers:
- `shop.id` (e.g. `1679`): catalog, cart, checkout, and `multisearch.io` `location=`
- `shop.shopId` (e.g. `101494`, = 100000/200000 + `shop_num`): expected by `POST /receiving/set-self-pickup`; `/receiving/user-receiving-method` returns it as `shopId` and `shop.id` as `oldShopId`
- `shop.shop_num` (e.g. `1494`): the number on the shop sign
`atb-api` accepts `id` or `shopId` anywhere and takes the city from `GET /shopsaddresses` (`{"items": [...]}`, every shop with its city), so `cityId` never has to be passed alongside a shop.

## Quirks
- `GET /catalog/{id}` returns the whole category in one response and ignores `page`, `sort` and filters (the app filters and sorts on the phone); paging is local.
- `api.multisearch.io` ignores `page`/`limit`/`offset`; `categories=N` caps hits per category group (default about 10 in total). Its prices lag the shop's own by about 2%, its `label` ("Хіт") is a badge, not a discount, and the pre-discount price is `oldprice`. Each hit's group `category.id` is a `/catalog/{id}`, which is where the real price and stock come from.
- `GET /promo/actions` lists campaigns with 5 sample products; `GET /promo/actions/{id}?limit=N` adds `endDate` (midnight after the last day), `description` and up to N products.
- `GET /catalog/list` nests children under `subcategories` (lowercase c). Alcohol and tobacco sections appear only with `isOver18=true`, and their products are missing from `/catalog/{id}` without it, while the search index still returns them.
- `POST /cart` answers 422 for a sold-out product or a quantity above the stock, 404 for an unknown code. The rest of the cart is not affected.
- `GET /product/{productCode}/extended` has the aisle in `categoryId` and the brand in `attibutes` (their spelling, `label_slug: torgova-marka`).
- `GET /cart` carries totals as top-level keys (`totalSum`, `dicsountSimple`, `minSumOrder`, and `totalAtbCard`, the total with the ATB card), and line quantity as `inCartQuantity`.

## 5-Step OIDC PKCE Login Flow
1. `POST /register/login` (`Authorization: Basic cmVnX3VzZXI6YmFzaWMqODhwYXNzd29yZCFwcm9kOTk=`, `{"phoneNumber": "+380..."}`) -> `{token}` (`smsToken`)
2. `GET /auth/auth` with PKCE `code_challenge` (`client_id=third_mobile`, `scope=openid phone`) -> follows 303 redirect to `/auth/third_mobile/interaction/{uid}` returning `{uid}`
3. `POST /auth/third_mobile/interaction/{uid}/login` form `token=<smsToken>&otp=<otp>` -> `{returnTo}`
4. `GET <returnTo>` -> `{code}` (or query parameter `?code=`)
5. `POST /auth/token` (`grant_type=authorization_code`, `code_verifier`) -> `{access_token, id_token}`

## Endpoints Covered
- Discovery: `GET /shopsaddresses`, `POST /receiving/get-pickup-shops`, `GET /catalog/list`, `GET /catalog/{id}`, `GET /promo/actions`, `GET /promo/actions/{id}`, `GET /product/{productCode}/extended`
- Favourites ("Обране"): `GET /wishlist/list`, `POST /wishlist/add` and `POST /wishlist/remove` with `{"productCode": ...}`
- Cart & Checkout: `GET /cart`, `POST /cart`, `GET /cart/clear`, `POST /receiving/set-self-pickup`, `GET /receiving/user-receiving-method`, `GET /checkout/data`, `GET /checkout/time-slots?checkData=<ts>&deliveryService=1`, `POST /checkout`
- Profile, Orders & Receipts: `GET https://clientstorage.atbmarket.com/UserInfo`, `GET /orders/statuses`, `GET /orders/active`, `GET /orders/active/{id}`, `GET /orders/completed`, `GET /cabinet/get-cancel-payd-reasons`, `POST /cabinet/cancel-order`, `POST {CHECKS}/getReceipts`
