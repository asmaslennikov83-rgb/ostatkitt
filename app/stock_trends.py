"""Only verified distributions establish a baseline. Dates are Moscow dates."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json

MSK = timezone(timedelta(hours=3))


def stamp(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('Missing timezone')
    return dt.astimezone(MSK)


def history(base_dir, cabinets, now):
    # Keep only recent records plus the most recent prior baseline per cabinet.
    folder = base_dir / 'data/stock_operations/records'
    recent, previous = [], {}
    for path in folder.glob('*.json'):
        try:
            row = json.loads(path.read_text(encoding='utf-8'))
            if row.get('status') == 'aborted':
                continue
            end = stamp(row.get('finished_at') or row['started_at'])
            age = (now.date() - end.date()).days
            if end > now:
                continue
            valid = (row['kind'] == 'distribution' and row['status'] == 'verified'
                     and not row.get('rolled_back_at') and not any(row.get('restored', {}).values()))
            row = {k: row[k] for k in ('cabinets','created_at','targets','before','skus')}
            if age <= 3:
                recent.append((end, row, valid))
            if valid and age > 0:
                for cab in cabinets:
                    if cab in row['cabinets'] and (cab not in previous or end > previous[cab][0]):
                        previous[cab] = end, row
        except (OSError, KeyError, TypeError, ValueError):
            # A missing interval makes sell-through attribution unsafe.
            return {}, [], 'Не удалось прочитать журнал. Сравнение и прибавки отключены.'
    recent.sort(key=lambda item: item[0])
    return previous, recent, ''


def bonus(n):
    return 1 if n <= 2 else 2 if n <= 5 else 3 if n <= 10 else (3*n+9)//10


async def sellouts(recent, clients, results, now):
    orders = defaultdict(dict)
    for client, (warehouses, tasks, _) in zip(clients, results):
        cab = client.cabinet.key
        valid = {w.warehouse_id for w in warehouses}
        for task in tasks:
            try:
                wh = int(task['warehouseId'])
                if wh in valid and not task.get('isCancel') and task.get('id') is not None:
                    orders[cab, wh, int(task['chrtId'])][task['id']] = stamp(task['createdAt'])
            except (KeyError, ValueError, TypeError, AttributeError):
                continue
    found, warnings = {}, []
    for client in clients:
        cab = client.cabinet.key
        rows = [(end, row, ok) for end, row, ok in recent if cab in row['cabinets']]
        for idx, (end, row, ok) in enumerate(rows):
            if not ok or end.date() == now.date():
                continue
            following = rows[idx+1][1] if idx+1 < len(rows) else None
            until = stamp(following['created_at']) if following else now
            for key, amounts in row['targets'].items():
                if not key.startswith(cab + ':'):
                    continue
                wh = int(key.split(':')[1])
                candidates = {}
                for code, n in amounts.items():
                    if n <= 0:
                        continue
                    times = orders.get((cab, wh, int(code)), {})
                    if sum(end < t <= until for t in times.values()) >= n:
                        candidates[int(code)] = n
                if not candidates:
                    continue
                if following:
                    observed = {int(i): v for i, v in following['before'].get(key, {}).items()}
                else:
                    try:
                        observed = await client.get_fbs_stocks(wh, candidates)
                    except Exception:
                        warnings.append(f'Нет данных WB для проверки обнуления {key}.')
                        continue
                for code, n in candidates.items():
                    pos = cab, wh, code
                    if observed.get(code) == 0 and n >= found.get(pos, {}).get('sold', 0):
                        found[pos] = dict(sold=n, extra=bonus(n), date=end.date().isoformat())
    return found, warnings


def comparison(previous, current, labels):
    lines, declines, totals = [], Counter(), []
    for cab, label in labels.items():
        new = current[cab]
        if cab not in previous:
            lines.append(f'{label} — {sum(new.values())} шт., нет прошлой загрузки')
            continue
        end, row = previous[cab]
        old = Counter()
        for key, values in row['targets'].items():
            if key.startswith(cab + ':'):
                old.update(values)
        a, b = sum(old.values()), sum(new.values())
        totals.append((a, b))
        lines.append(delta(f'{label} ({end:%d.%m.%Y})', a, b))
        for code, n in old.items():
            sku = row['skus'].get(cab, {}).get(code, code)
            declines[sku] += n - new[code]
        for code in new.keys() - old.keys():
            declines[row['skus'].get(cab, {}).get(code, code)] -= new[code]
    if len(totals) == len(labels):
        lines.append(delta('Всего', sum(a for a,b in totals), sum(b for a,b in totals)))
    if any('🔴' in line or '🟡' in line for line in lines):
        lines.insert(0, '⚠️ Снижение количества. Загрузка не блокируется.')
        lines.extend(f'{sku} −{n} шт.' for sku,n in declines.most_common(10) if n > 0)
    return '\n'.join(lines)


def delta(label, a, b):
    drop = 100 * (a-b)
    mark = '🔴 ' if a and drop >= 20*a else '🟡 ' if a and drop >= 10*a else ''
    pct = f' ({-drop/a:+.1f}%)' if a else ''
    return f'{mark}{label} — {a} → {b} шт.{pct}'


def verified_comparison(settings, record):
    labels = {c.key: c.name for c in settings.cabinets if c.key in record['cabinets']}
    previous, _, warning = history(settings.base_dir, labels, stamp(record['finished_at']))
    current = {c: Counter() for c in labels}
    for key, amounts in record['targets'].items():
        current[key.split(':')[0]].update(amounts)
    return warning or comparison(previous, current, labels)


def augment(singles, kits, reports, consumed, events):
    # Only use surplus above max(orders, floor). Never borrow from another recipient.
    free, requests, changes, gaps = {}, {}, [], {}
    for line in singles + kits:
        details = line.distribution_details
        floors = details.get('warehouse_floors', {})
        donors, wants = {}, {}
        missing = gaps[id(line)] = {}
        for c in details['candidates']:
            key = c['cabinet_key'], c['warehouse_id']
            n = line.allocations.get(key, 0)
            base = max(c['orders'], floors.get(f'{key[0]}:{key[1]}', 0))
            if n < base:
                missing[key] = base - n
            event = events.get((*key, c['chrt_id']))
            if event:
                wants[key] = event
            elif n > base:
                donors[key] = n-base
        free[id(line)] = donors if not missing else {}
        requests[id(line)] = wants if not missing or line.is_kit else {}

    def available(line):
        return line.reserve_qty + sum(free[id(line)].values())

    def take(line, n):
        used = min(n, line.reserve_qty)
        line.reserve_qty -= used
        n -= used
        donors = free[id(line)]
        for key in sorted(donors, key=donors.get, reverse=True):
            if not n:
                break
            qty = min(n, donors[key])
            donors[key] -= qty
            line.allocations[key] -= qty
            n -= qty
        assert n == 0

    sources = {line.barcode: line for line in singles}
    recipes = {r['barcode']: r for r in reports if 'components' in r and 'built' in r}
    for line in singles + kits:
        wants = requests[id(line)]
        if not wants:
            continue
        recipe = recipes.get(line.barcode) if line.is_kit else None
        if recipe:
            missing = gaps[id(line)]
            shortfall = sum(missing.values())
            need = shortfall + sum(x['extra'] for x in wants.values()) - available(line)
            size = recipe['output_per_batch']
            parts = recipe['components']
            if need > 0 and parts and all(x in sources for x in parts):
                batches = min((need+size-1)//size, min(available(sources[x])//n for x,n in parts.items()))
                if batches*size + available(line) <= shortfall:
                    continue
                for x,n in parts.items():
                    take(sources[x], batches*n)
                    consumed[x] += batches*n
                    recipe['component_units_consumed'][x] += batches*n
                recipe['batches'] += batches
                recipe['built'] += size*batches
                line.reserve_qty += size*batches
            if available(line) <= shortfall:
                continue
            for key, qty in missing.items():
                take(line, qty)
                line.allocations[key] += qty
            recipe['demand_top_up'] = shortfall
        for level in range(max(x['extra'] for x in wants.values())):
            if not available(line):
                break
            for key,event in sorted(wants.items(), key=lambda pair: -pair[1]['sold']):
                if level >= event['extra'] or not available(line):
                    continue
                take(line, 1)
                line.allocations[key] += 1
                name = f'{key[0]}:{key[1]}'
                applied = line.distribution_details.setdefault('sellout_extra', {})
                applied[name] = applied.get(name, 0)+1
        for name,n in line.distribution_details.get('sellout_extra', {}).items():
            changes.append(dict(sku=line.barcode, warehouse=name, added=n))
        if recipe:
            recipe['allocations'] = {f'{c}:{w}': n for (c,w),n in line.allocations.items() if n}
    for line in singles + kits:
        line.distribution_details['quantity_to_distribute'] = sum(line.allocations.values()) + line.reserve_qty
    return changes
