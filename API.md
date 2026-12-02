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
Each shop object has two IDs:
- `shop.id` (e.g. `1679`): catalog, cart, checkout, and `multisearch.io` `location=`
- `shop.shopId` (e.g. `101494`): expected by `POST /receiving/set-self-pickup`
`atb-api` handles mapping `shop.id -> shop.shopId` transparently in `set_self_pickup`.

## 5-Step OIDC PKCE Login Flow
1. `POST /register/login` (`Authorization: Basic cmVnX3VzZXI6YmFzaWMqODhwYXNzd29yZCFwcm9kOTk=`, `{"phoneNumber": "+380..."}`) -> `{token}` (`smsToken`)
2. `GET /auth/auth` with PKCE `code_challenge` (`client_id=third_mobile`, `scope=openid phone`) -> follows 303 redirect to `/auth/third_mobile/interaction/{uid}` returning `{uid}`
3. `POST /auth/third_mobile/interaction/{uid}/login` form `token=<smsToken>&otp=<otp>` -> `{returnTo}`
4. `GET <returnTo>` -> `{code}` (or query parameter `?code=`)
5. `POST /auth/token` (`grant_type=authorization_code`, `code_verifier`) -> `{access_token, id_token}`

## Endpoints Covered
- Discovery: `GET /shopsaddresses`, `POST /receiving/get-pickup-shops`, `GET /catalog/list`, `GET /catalog/{id}`, `GET /promo/actions`, `GET /product/{productCode}/extended`
- Cart & Checkout: `GET /cart`, `POST /cart`, `GET /cart/clear`, `POST /receiving/set-self-pickup`, `GET /receiving/user-receiving-method`, `GET /checkout/data`, `GET /checkout/time-slots?checkData=<ts>&deliveryService=1`, `POST /checkout`
- Profile, Orders & Receipts: `GET https://clientstorage.atbmarket.com/UserInfo`, `GET /orders/statuses`, `GET /orders/active`, `GET /orders/active/{id}`, `GET /orders/completed`, `GET /cabinet/get-cancel-payd-reasons`, `POST /cabinet/cancel-order`, `POST {CHECKS}/getReceipts`
