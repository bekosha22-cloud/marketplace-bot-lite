"""Read marketplace order states and reconcile local records without dispatching goods."""
import asyncio
import html
import finance_review
import logging
import re
from datetime import datetime, timezone

log = logging.getLogger(__name__)


def candidates(db):
    with db._connect() as conn:
        return [tuple(r) for r in conn.execute("""
            SELECT marketplace,external_ref FROM pending_orders
            WHERE state IN ('awaiting_id','awaiting_confirm','ready','error') OR (state='completed' AND last_error LIKE 'Отправлено на Playerok%')
            UNION SELECT marketplace,external_ref FROM afk_deliveries
            WHERE status='send_failed' OR (status IN ('sent','ignored')
              AND created_at >= datetime('now','-30 days'))
            UNION SELECT marketplace,external_ref FROM orders
            WHERE status NOT IN ('failed','refunded') AND status NOT LIKE 'error:%'
              AND created_at >= datetime('now','-30 days')
            UNION SELECT marketplace,external_ref FROM confirm_reminders WHERE status='active'
        """)]


def reconcile(db, market, ref, status):
    refund = status in ('REFUNDED', 'ROLLED_BACK')
    closed = status in ('CLOSED', 'CONFIRMED')
    if not (refund or closed or status == 'SENT'):
        return []
    args = market, ref
    now = datetime.now(timezone.utc).isoformat()
    changes = []
    with db.afk_transaction(), db._connect() as conn:
        pending = conn.execute("SELECT state FROM pending_orders WHERE marketplace=? AND external_ref=?", args).fetchone()
        if pending and pending[0] == 'processing':
            return []
        if refund:
            count = conn.execute("""UPDATE orders SET status='refunded',updated_at=?
                WHERE marketplace=? AND external_ref=? AND status NOT IN ('failed','refunded')
                AND status NOT LIKE 'error:%'""", (now, *args)).rowcount
            if count:
                changes.append("возврат исключён из прибыли")
            if conn.execute("""UPDATE afk_deliveries SET status='refunded',updated_at=?
                    WHERE marketplace=? AND external_ref=? AND status!='refunded'""", (now, *args)).rowcount:
                changes.append("возврат выдачи")
        else:
            if conn.execute("""UPDATE afk_deliveries SET status='ignored',error_text=?,updated_at=?
                    WHERE marketplace=? AND external_ref=? AND status='send_failed'""",
                    (f"{market} {status} — повторная выдача заблокирована", now, *args)).rowcount:
                changes.append("отправлено по данным площадки, проверьте чат")
        if status == 'SENT' and pending and pending[0] in ('awaiting_id','awaiting_confirm','ready','error'):
            conn.execute("""UPDATE pending_orders SET state='completed',last_error=?,updated_at=?
                WHERE marketplace=? AND external_ref=?""",
                ('Отправлено на Playerok, подтверждение покупателя ожидается', now, *args))
            changes.append("отправлено, повторная выдача заблокирована")
        if closed or refund:
            if closed and pending and pending[0] == 'completed':
                conn.execute("UPDATE pending_orders SET last_error=NULL,updated_at=? WHERE marketplace=? AND external_ref=? AND last_error LIKE 'Отправлено на Playerok%'", (now,*args))
            if pending and (pending[0] in ('awaiting_id','awaiting_confirm','ready','error')
                            or (refund and pending[0] == 'completed')):
                target = 'cancelled' if refund else 'completed'
                db.close_manual_budget(ref, restore=refund and pending[0] != 'completed')
                conn.execute("""UPDATE pending_orders SET state=?,last_error=?,updated_at=?
                    WHERE marketplace=? AND external_ref=?""",
                    (target, 'Возврат на площадке' if refund else None, now, *args))
                changes.append("отменён" if refund else "закрыт")
            conn.execute("""UPDATE confirm_reminders SET status='stopped',updated_at=?
                WHERE marketplace=? AND external_ref=? AND status='active'""", (now, *args))
    return changes


async def remote_status(bridge, market, ref):
    acc = bridge._account
    prefix = 'PLK' if market == 'playerok' else bridge.ref_prefix
    if not ref.startswith(prefix + '-'):
        return None
    key = ref[len(prefix)+1:]
    if market == 'playerok':
        if not re.fullmatch(r'[a-fA-F0-9-]{36}', key):
            return None
        deal = await acc.deals.get(key)
        if str(deal.id) != key or deal.is_purchase or str(deal.direction) != 'OUT':
            return None
        return getattr(deal.status, 'name', str(deal.status))
    if not re.fullmatch(r'[A-Za-z0-9]+', key):
        return None
    order = await acc.get_order(key)
    if str(order.id).lstrip('#') != key or str(order.seller_id) != str(acc.id):
        return None
    return order.status.name

async def sync_once(db, bridges, delay=2):
    changes, errors, blocked = [], set(), set()
    checked = 0
    missing = 0
    pages = {}
    for market, ref in await asyncio.to_thread(candidates, db):
        bridge = bridges.get(market)
        if not ref or not bridge or market in blocked or not bridge.is_connected:
            continue
        try:
            if market != 'playerok':
                if market not in pages:
                    pages[market] = {}
                    cursor = None
                    history = []
                    for _ in range(5):
                        cursor, rows = await asyncio.wait_for(bridge._account.get_sells(start_from=cursor), 25)
                        rows = list(rows)
                        history.extend(rows)
                        for row in rows:
                            key = bridge.ref_prefix + '-' + str(row.id).lstrip('#')
                            pages[market][key] = row.status.name
                        if not cursor:
                            break
                        await asyncio.sleep(delay)
                    try:
                        await asyncio.to_thread(finance_review.capture, db, market, bridge.ref_prefix, history)
                    except Exception as exc:
                        log.warning("Sales snapshot unavailable (%s)", type(exc).__name__)
                status = pages[market].get(ref)
                if not status:
                    # Only ask for individual orders for still-open operations.
                    with db._connect() as conn:
                        pending = conn.execute("""SELECT 1 FROM pending_orders WHERE external_ref=? AND state NOT IN ('completed','cancelled')
                            UNION SELECT 1 FROM afk_deliveries WHERE external_ref=? AND status='send_failed'""", (ref, ref)).fetchone()
                    if not pending:
                        missing += 1
                        continue
                    status = await asyncio.wait_for(remote_status(bridge, market, ref), 20)
            else:
                status = await asyncio.wait_for(remote_status(bridge, market, ref), 20)
            if status:
                checked += 1
                updates = await asyncio.to_thread(reconcile, db, market, ref, status)
                if updates:
                    changes.append(html.escape(ref + ' — ' + ', '.join(updates)))
            else:
                errors.add(market + ' — не удалось проверить принадлежность заказа')
        except Exception as exc:
            errors.add(market + ' — ' + type(exc).__name__)
            if any(code in str(exc) for code in ('429', '403', '401')) or 'RateLimit' in type(exc).__name__:
                blocked.add(market)
        if market == "playerok" or ref not in pages.get(market, {}):
            await asyncio.sleep(delay)
    log.info("Order sync checked=%d changed=%d errors=%d not_in_history=%d", checked, len(changes), len(errors), missing)
    return changes, sorted(errors)


async def sync_loop(db, bridges, notify):
    for _ in range(30):
        if all(b.is_connected for b in bridges.values() if b.is_configured):
            break
        await asyncio.sleep(1)
    previous = []
    while True:
        started = asyncio.get_running_loop().time()
        try:
            changes, errors = await sync_once(db, bridges)
            lines = changes + (errors if errors != previous else [])
            for n in range(0, len(lines), 15):
                await notify("Сверка заказов" + chr(10) + chr(10).join(lines[n:n+15]))
            previous = errors
        except Exception as exc:
            log.warning("Order sync failed (%s)", type(exc).__name__)
        await asyncio.sleep(max(1, 600 - (asyncio.get_running_loop().time() - started)))
