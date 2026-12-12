import asyncio
import os
from typing import Any

import aiohttp


class SellerError(RuntimeError):
    pass


def enabled() -> bool:
    return bool(os.getenv("STARVELL_API_KEY", "").strip())


class Seller:
    _routes = {"me": "GET", "balance": "GET", "chats/list": "POST",
               "orders/list": "POST", "messages/list": "POST", "reviews/list": "POST"}

    async def __aenter__(self):
        key = os.getenv("STARVELL_API_KEY", "").strip()
        if not key:
            raise SellerError("missing_key")
        self.session = aiohttp.ClientSession(
            headers={"X-Api-Key": key}, cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=18, connect=8),
        )
        return self

    async def __aexit__(self, *exc):
        await self.session.close()

    async def request(self, route: str, payload: dict | None = None) -> dict[str, Any]:
        method = self._routes.get(route)
        if not method:
            raise ValueError("Unsupported seller operation")
        try:
            async with self.session.request(
                method, "https://api-seller.starvell.com/v1/" + route,
                json=payload, allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise SellerError(f"HTTP {response.status}")
                result = await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            raise SellerError(type(exc).__name__) from None
        if not isinstance(result, dict) or result.get("error"):
            raise SellerError("invalid_response")
        return result

    async def profile(self) -> dict:
        profile = await self.request("me")
        if not profile.get("publicId") or not profile.get("username"):
            raise SellerError("invalid_profile")
        return profile

    async def page(self, kind: str, offset: int = 0, limit: int = 10, **filters) -> tuple[list[dict], bool]:
        constraints = {"orders": (10000, 200), "chats": (1200, 50), "reviews": (600, 30)}
        max_offset, max_size = constraints[kind]
        if not (0 <= offset <= max_offset and 1 <= limit <= max_size):
            raise ValueError("Page out of bounds")
        obj = await self.request(kind + "/list", dict(filters, offset=offset, limit=limit))
        rows = obj.get("data")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise SellerError("invalid_list")
        if not isinstance(obj.get("hasMore"), bool):
            raise SellerError("missing_pagination")
        if obj["hasMore"] and not rows:
            raise SellerError("empty_page")
        return rows, obj["hasMore"]

    async def sales(self) -> tuple[list[dict], bool]:
        orders = {}
        offset = 0
        while offset <= 10000:
            rows, more = await self.page("orders", offset, 200)
            previous = len(orders)
            for item in rows:
                if not item.get("id"):
                    raise SellerError("missing_order_id")
                orders[item["id"]] = {k: item.get(k) for k in ("createdAt", "status", "basePrice", "totalPrice")}
            if not more:
                return list(orders.values()), False
            if len(orders) == previous:
                raise SellerError("repeated_page")
            offset += len(rows)
            await asyncio.sleep(1.1)
        return list(orders.values()), True

    async def history(self, chat: str, before: str | None = None) -> tuple[list[dict], str | None]:
        params = {"chatId": chat, "limit": 50}
        if before:
            params["beforeId"] = before
        obj = await self.request("messages/list", params)
        rows = obj.get("data")
        if not isinstance(rows, list) or any(not isinstance(row, dict) or not row.get("id") for row in rows):
            raise SellerError("invalid_history")
        if not isinstance(obj.get("hasMoreBefore"), bool):
            raise SellerError("missing_pagination")
        if obj["hasMoreBefore"] and (not rows or rows[-1]["id"] == before):
            raise SellerError("invalid_cursor")
        return rows, rows[-1]["id"] if obj["hasMoreBefore"] else None
