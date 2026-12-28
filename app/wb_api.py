from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Iterable

import aiohttp

from .config import CabinetConfig, _seller_id_from_token
from .api_limits import request_pacer, retry_delay
from .models import ProductVariant, Warehouse

MARKETPLACE_BASE = "https://marketplace-api.wildberries.ru"
CONTENT_BASE = "https://content-api.wildberries.ru"


class WBApiError(RuntimeError):
    pass


class WBClient:
    full_stop = False
    def __init__(self, cabinet: CabinetConfig, session: aiohttp.ClientSession):
        self.cabinet = cabinet
        self.session = session
        self.headers = {"Authorization": cabinet.token, "Content-Type": "application/json"}

    async def _request(self, method: str, url: str, **kwargs):
        last_error: Exception | None = None
        identity = self.cabinet.seller_id or _seller_id_from_token(self.cabinet.token) or self.cabinet.key
        pacer, interval = request_pacer(identity, url)
        attempts = 1 if method in {'PUT', 'DELETE'} else 4
        for attempt in range(attempts):
            await pacer.wait(interval)
            try:
                async with self.session.request(method, url, headers=self.headers, timeout=60, **kwargs) as resp:
                    if resp.status in (429, 500, 502, 503, 504):
                        body = await resp.text()
                        if resp.status == 429:
                            pacer.defer(retry_delay(getattr(resp, 'headers', {}), interval))
                        if attempt == attempts - 1:
                            raise WBApiError(f"{self.cabinet.name}: WB API {resp.status}: {body[:500]}")
                        await asyncio.sleep(1.5 * (attempt + 1))
                        continue
                    if resp.status >= 400:
                        body = await resp.text()
                        raise WBApiError(f"{self.cabinet.name}: WB API {resp.status}: {body[:700]}")
                    if resp.status == 204:
                        return None
                    return await resp.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = exc
                if attempt == attempts - 1:
                    raise WBApiError(f"{self.cabinet.name}: ошибка соединения с WB API: {exc}") from exc
                await asyncio.sleep(1.5 * (attempt + 1))
        raise WBApiError(str(last_error))

    async def get_warehouses(self) -> list[Warehouse]:
        data = await self._request("GET", f"{MARKETPLACE_BASE}/api/v3/warehouses")
        result: list[Warehouse] = []
        for wh in data or []:
            # deliveryType=1 — FBS в текущей документации. Если поле отсутствует, склад не отбрасываем.
            delivery_type = wh.get("deliveryType")
            if self.full_stop and delivery_type is None and not wh.get("isDeleting"):
                raise WBApiError("Не удалось определить тип склада. Проверьте FBS в кабинете WB.")
            if delivery_type not in (None, 1, "1", "fbs", "FBS"):
                continue
            if wh.get("isDeleting") is True:
                continue
            result.append(Warehouse(
                cabinet_key=self.cabinet.key,
                cabinet_name=self.cabinet.name,
                warehouse_id=int(wh["id"]),
                name=str(wh.get("name") or f"Склад {wh['id']}"),
            ))
        return result

    async def get_orders(self, days: int) -> list[dict]:
        now = datetime.now(timezone.utc)
        date_from = int((now - timedelta(days=days)).timestamp())
        date_to = int(now.timestamp())
        self.last_orders_query = {'exact_api_window_available': True, 'lookback_days': days,
                                  'dateFrom': date_from, 'dateTo': date_to}
        cursor = 0
        result: list[dict] = []
        seen_cursors: set[int] = set()

        while True:
            params = {
                "limit": 1000,
                "next": cursor,
                "dateFrom": date_from,
                "dateTo": date_to,
            }
            data = await self._request("GET", f"{MARKETPLACE_BASE}/api/v3/orders", params=params)
            batch = (data or {}).get("orders", [])
            result.extend(batch)
            nxt = int((data or {}).get("next") or 0)
            if not batch or nxt == 0 or nxt in seen_cursors:
                break
            seen_cursors.add(nxt)
            cursor = nxt
        return result

    async def get_catalog_variants(self) -> tuple[dict[str, ProductVariant], dict[int, ProductVariant]]:
        """Returns barcode->variant and chrtID->variant for all active cards."""
        by_barcode: dict[str, ProductVariant] = {}
        by_chrt: dict[int, ProductVariant] = {}
        cursor: dict = {"limit": 100}
        seen_pages = set()

        while True:
            payload = {
                "settings": {
                    "sort": {"ascending": True},
                    "filter": {"withPhoto": -1},
                    "cursor": cursor,
                }
            }
            data = await self._request("POST", f"{CONTENT_BASE}/content/v2/get/cards/list", json=payload)
            if self.full_stop and (not isinstance(data, dict) or not isinstance(data.get('cards'), list)
                                   or 'total' not in (data.get('cursor') or {})):
                raise WBApiError("Неполный ответ каталога WB")
            cards = (data or {}).get("cards", [])
            for card in cards:
                nm_id = int(card.get("nmID") or 0)
                for size in card.get("sizes", []) or []:
                    chrt_id = int(size.get("chrtID") or 0)
                    skus = tuple(str(x).strip() for x in (size.get("skus") or []) if str(x).strip())
                    if self.full_stop and not chrt_id:
                        raise WBApiError("WB вернул размер без chrtID")
                    if not chrt_id or (not skus and not self.full_stop):
                        continue
                    variant = ProductVariant(self.cabinet.key, chrt_id, nm_id, skus)
                    by_chrt[chrt_id] = variant
                    for sku in skus:
                        by_barcode[sku] = variant

            cur = (data or {}).get("cursor") or {}
            total = int(cur.get("total") or 0)
            if not cards or total < 100:
                break
            updated_at = cur.get("updatedAt")
            nm_id = cur.get("nmID")
            if not updated_at or not nm_id:
                if self.full_stop:
                    raise WBApiError("Не удалось прочитать весь каталог WB")
                break
            if self.full_stop:
                if (updated_at, nm_id) in seen_pages:
                    raise WBApiError("WB вернул повторную страницу каталога")
                seen_pages.add((updated_at, nm_id))
            cursor = {"limit": 100, "updatedAt": updated_at, "nmID": nm_id}

        return by_barcode, by_chrt


    async def get_fbs_stocks(self, warehouse_id: int, chrt_ids: Iterable[int]) -> dict[int, int]:
        """Read explicitly requested chrtIDs. Missing rows are zero, not an all-stock listing."""
        ids = sorted({int(x) for x in chrt_ids if int(x) > 0})
        amounts: dict[int, int] = {chrt: 0 for chrt in ids}
        for offset in range(0, len(ids), 500):
            chunk = ids[offset:offset + 500]
            data = await self._request(
                "POST", f"{MARKETPLACE_BASE}/api/v3/stocks/{int(warehouse_id)}",
                json={"chrtIds": chunk},
            )
            if not isinstance(data, dict) or not isinstance(data.get("stocks"), list):
                raise WBApiError(f"{self.cabinet.name}: неожиданный ответ чтения остатков склада {warehouse_id}")
            for row in data["stocks"]:
                chrt = int(row["chrtId"])
                amount = int(row["amount"])
                if chrt in amounts:
                    if amount < 0:
                        raise WBApiError("WB вернул отрицательный остаток")
                    amounts[chrt] = amount
        return amounts

    async def put_fbs_stocks(self, warehouse_id: int, amounts: dict[int, int]) -> None:
        """Update up to 1000 size IDs; callers must verify with get_fbs_stocks."""
        if not amounts or len(amounts) > 1000:
            raise ValueError("За один запрос нужно передать от 1 до 1000 позиций")
        if any(int(chrt) <= 0 or int(qty) < 0 for chrt, qty in amounts.items()):
            raise ValueError("Некорректные chrtId или количество")
        await self._request(
            "PUT", f"{MARKETPLACE_BASE}/api/v3/stocks/{int(warehouse_id)}",
            json={"stocks": [{"chrtId": int(chrt), "amount": int(qty)}
                             for chrt, qty in sorted(amounts.items())]},
        )


def count_orders_by_variant_and_warehouse(
    orders: Iterable[dict],
    valid_warehouse_ids: set[int],
) -> dict[tuple[int, int], int]:
    """(chrtID, warehouseID) -> number of assembly orders."""
    counts: dict[tuple[int, int], int] = defaultdict(int)
    for order in orders:
        try:
            warehouse_id = int(order.get("warehouseId") or 0)
            chrt_id = int(order.get("chrtId") or 0)
        except (TypeError, ValueError):
            continue
        if warehouse_id in valid_warehouse_ids and chrt_id:
            counts[(chrt_id, warehouse_id)] += 1
    return dict(counts)
