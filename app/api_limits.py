import asyncio
import math
from urllib.parse import urlsplit


class RequestPacer:
    def __init__(self, clock, sleep):
        self.clock = clock
        self.sleep = sleep
        self.next_at = 0
        self.lock = asyncio.Lock()

    async def wait(self, interval):
        async with self.lock:
            delay = self.next_at - self.clock()
            while delay > 0:
                await self.sleep(delay)
                delay = self.next_at - self.clock()
            self.next_at = self.clock() + interval

    def defer(self, seconds):
        self.next_at = max(self.next_at, self.clock() + seconds)


def request_pacer(identity, url):
    host = urlsplit(url).hostname
    policies = {
        'content-api.wildberries.ru': ('content', 0.75),
        'discounts-prices-api.wildberries.ru': ('prices', 0.6),
        'statistics-api.wildberries.ru': ('statistics', 60),
        'seller-analytics-api.wildberries.ru': ('analytics', 20),
        'marketplace-api.wildberries.ru': ('marketplace', 0.4),
    }
    scope, interval = policies.get(host, (host, 1))
    loop = asyncio.get_running_loop()
    buckets = getattr(loop, '_wb_api_pacers', None)
    if buckets is None:
        buckets = {}
        setattr(loop, '_wb_api_pacers', buckets)
    pacer = buckets.setdefault((identity, scope), RequestPacer(loop.time, asyncio.sleep))
    return pacer, interval


def retry_delay(headers, fallback):
    delay = fallback
    for name in ('X-Ratelimit-Retry', 'X-Ratelimit-Reset', 'Retry-After'):
        try:
            value = float(headers.get(name, ''))
        except (ValueError, TypeError):
            continue
        if math.isfinite(value) and value >= 0:
            delay = max(delay, value)
    return delay
