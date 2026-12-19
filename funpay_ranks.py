"""FunPay listing snapshots and cooldowns. No writes to marketplace or order data."""
import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aioFunPayAPI.common.enums import SubCategoryTypes

log = logging.getLogger(__name__)
LOCAL = timezone(timedelta(hours=5))


def stamp(ts):
    return datetime.fromtimestamp(ts, LOCAL).strftime("%d.%m %H:%M")


def index_lots(lots):
    result = {}
    for lot in lots:
        sub = getattr(lot, "subcategory", None)
        cat = getattr(sub, "category", None)
        if cat and getattr(lot, "id", None):
            result.setdefault(int(cat.id), {}).setdefault(int(sub.id), []).append(str(lot.id))
    return result


class RankHistory:
    def __init__(self, account_id, folder=None):
        self.owner = int(account_id)
        self.path = (folder or Path(__file__).resolve().parent / "reports") / f"funpay-ranks-{self.owner}.json"
        self.data = json.loads(self.path.read_text(encoding="utf8")) if self.path.exists() else {}
        self.pause = 0.0
        self.last_read = 0.0

    def restore(self, timers):
        now = time.time()
        for key, item in self.data.items():
            remaining = item["retry"] - now
            if remaining > 0:
                timers[int(key)] = max(timers.get(int(key), 0), time.monotonic() + remaining)

    def save(self):
        self.path.parent.mkdir(exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf8")
        temp.replace(self.path)

    def record(self, result, before, retry, server_wait=None):
        now = time.time()
        item = self.data.setdefault(str(result["category_id"]), {"cycles": []})
        item.update(name=result["category_name"], status=result["status"], checked=now,
                    retry=now + max(0, retry - time.monotonic()),
                    allowed=now + server_wait if server_wait else None)
        if before:
            item["latest"] = before
        if result["status"] == "raised":
            item["cycles"] = item["cycles"][-9:] + [{"at": now, "before": before}]
        self.save()

    def due(self, cat_id, now):
        cycles = self.data.get(str(cat_id), {}).get("cycles", [])
        if not cycles:
            return None
        last = cycles[-1]
        age = now - last["at"]
        for name, delay, limit in (("120", 7200, 8100), ("30", 1800, 2700), ("after", 0, 900)):
            if delay <= age < limit and name not in last:
                return name
        return None

    async def snapshot(self, account, nodes):
        if not nodes or time.monotonic() < self.pause:
            return {}
        found = {}
        try:
            for node, ids in nodes.items():
                if self.last_read:
                    await asyncio.sleep(max(0, self.last_read + 2 - time.monotonic()))
                self.last_read = time.monotonic()
                public = await asyncio.wait_for(
                    account.get_subcategory_public_lots(SubCategoryTypes.COMMON, node), timeout=10)
                positions = {str(lot.id): i for i, lot in enumerate(public, 1)}
                for oid in ids:
                    found[oid] = [positions.get(oid), len(public), time.time()]
        except Exception as exc:
            self.pause = time.monotonic() + (1800 if "429" in str(exc) else 60)
            log.warning("FunPay rank scan paused (%s)", type(exc).__name__)
        return found

    def sample(self, cat_id, slot, data):
        if not data:
            return
        item = self.data[str(cat_id)]
        cycle = item["cycles"][-1]
        if self.due(cat_id, time.time()) != slot:
            return
        cycle[slot] = data
        item["latest"] = data
        self.save()

    def lines(self):
        yield "FunPay · Ташкент · место / размер выдачи"
        yield "До → после → +30 → +120 мин. В скобках фактическая задержка."
        yield "? нет в выдаче, — нет замера. Время попытки ориентировочное."
        for item in sorted(self.data.values(), key=lambda x: x["retry"]):
            reason = {"raised": "поднято", "cooldown": "ожидание", "error": "ошибка"}[item["status"]]
            wait = f" · по FunPay ≈ {stamp(item['allowed'])}" if item.get("allowed") else ""
            yield f"\n{item['name']} · {reason} {stamp(item['checked'])}{wait} · попытка {stamp(item['retry'])}"
            latest = item.get("latest", {})
            if not item["cycles"]:
                for oid, (rank, total, ts) in latest.items():
                    yield f"#{oid} · {rank or '?'}/{total} на {stamp(ts)}"
                continue
            cycle = item["cycles"][-1]
            yield f"Поднятие {stamp(cycle['at'])}"
            ids = dict.fromkeys(oid for key in ("before", "after", "30", "120") for oid in cycle.get(key, {}))
            for oid in ids:
                parts = []
                for key in ("before", "after", "30", "120"):
                    point = cycle.get(key, {}).get(oid)
                    if point:
                        rank, total, ts = point
                        delay = round((ts - cycle["at"]) / 60)
                        parts.append(f"{rank or '?'}/{total}" + (f" ({delay:+} мин)" if delay else ""))
                    else:
                        parts.append("—")
                start = cycle.get("after", {}).get(oid)
                last = cycle.get("120", {}).get(oid) or cycle.get("30", {}).get(oid)
                shift = ""
                if start and last and start[0] and last[0]:
                    change = last[0] - start[0]
                    shift = f" · {'ниже' if change > 0 else 'выше'} на {abs(change)}" if change else " · без изменений"
                yield f"#{oid} · " + " → ".join(parts) + shift
