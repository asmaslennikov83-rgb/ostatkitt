"""Manual FBS shutdown. The caller owns the stock manager lock."""
import asyncio
from datetime import datetime, timezone

CHECKS = (30, 60)


def now():
    return datetime.now(timezone.utc).isoformat()


async def shutdown(record, clients, save):
    keys = list(record['labels'])
    record['preview_before'] = record['before']
    record['before'] = {k: {} for k in keys}
    record['targets'] = {k: {} for k in keys}
    record['passes'] = []
    record['final_stocks'] = {}
    record['scope_errors'] = {}
    for key in keys:
        record['after'][key] = {}
        record['applied'][key] = []
    save()

    async def refresh():
        for cab, client in clients.items():
            try:
                client.full_stop = True
                whs = await client.get_warehouses()
                current = {f'{cab}:{w.warehouse_id}' for w in whs}
                expected = {k for k in keys if k.startswith(cab + ':')}
                if current != expected:
                    raise ValueError('Изменился список складов FBS. Повторите сравнение.')
                _, variants = await client.get_catalog_variants()
                if not variants:
                    raise ValueError('Пустой каталог WB')
                record['skus'][cab].update({str(i): next(iter(v.skus), '') for i,v in variants.items()})
                record['scope_errors'].pop(cab, None)
            except Exception as exc:
                record['scope_errors'][cab] = str(exc)

    async def sweep(offset, write):
        run = {'offset': offset, 'started_at': now(), 'write': write, 'warehouses': {}}
        record['passes'].append(run)
        for key in keys:
            cab, wh = key.split(':')
            client = clients[cab]
            ids = sorted(map(int, record['skus'][cab]))
            info = run['warehouses'][key] = {'attempts': [], 'errors': []}
            if cab in record['scope_errors']:
                info['errors'].append(record['scope_errors'][cab])
                continue
            remaining = {}
            ok = True
            for index in range(0, len(ids), 500):
                batch = ids[index:index+500]
                try:
                    values = await client.get_fbs_stocks(int(wh), batch)
                    if set(values) != set(batch) or any(type(n) is not int or n < 0 for n in values.values()):
                        raise ValueError('Некорректный ответ WB')
                except Exception as exc:
                    info['errors'].append(str(exc))
                    ok = False
                    continue
                positive = {str(i): n for i,n in values.items() if n}
                remaining.update(positive)
                if not write or not positive:
                    continue
                # Preserve the first pre-write quantity, including intervening sales.
                for code, n in positive.items():
                    record['before'][key].setdefault(code, n)
                    record['targets'][key][code] = 0
                attempt = {'at': now(), 'before': positive, 'accepted': False}
                info['attempts'].append(attempt)
                save()
                try:
                    await client.put_fbs_stocks(int(wh), {int(i): 0 for i in positive})
                    attempt['accepted'] = True
                except Exception as exc:
                    info['errors'].append(str(exc))
                save()
            info.update(read_ok=ok, positive=len(remaining), units=sum(remaining.values()))
            if not write:
                record['final_stocks'][key] = {'complete': ok, 'positive': remaining,
                                                'checked_at': now(), 'positions': len(ids)}
                if not ok or remaining:
                    record['errors'][key] = info['errors'] + ([f'Осталось позиций: {len(remaining)}'] if remaining else [])
                accepted = {i for step in record['passes'] for a in step['warehouses'][key]['attempts']
                            if a['accepted'] for i in a['before']}
                states = record['verification_status'][key] = {}
                for code in record['targets'][key]:
                    if not ok:
                        states[code] = 'unavailable'
                        continue
                    record['after'][key][code] = remaining.get(code, 0)
                    if code in remaining:
                        states[code] = 'different'
                    elif code in accepted:
                        states[code] = 'confirmed'
                        record['applied'][key].append(code)
                    else:
                        states[code] = 'uncertain'
                        record['errors'].setdefault(key, []).append(f'{code}: ноль без подтверждения записи')
        save()

    await refresh()
    if record['scope_errors']:
        record['errors'].update(record['scope_errors'])
        record.update(status='aborted', finished_at=now(), verified_count=0, expected_count=0)
        save()
        return record
    await sweep(0, True)
    loop = asyncio.get_running_loop()
    start = loop.time()
    for delay in CHECKS:
        await asyncio.sleep(max(0, start + delay - loop.time()))
        if delay == CHECKS[-1]:
            await refresh()
        await sweep(delay, True)
    # Independent read including positions that had zero stock at preview.
    await sweep(None, False)
    record['errors'].update(record['scope_errors'])
    record['verified_count'] = sum(map(len, record['applied'].values()))
    record['expected_count'] = sum(map(len, record['targets'].values()))
    record['status'] = 'partial' if record['errors'] else 'verified'
    record['finished_at'] = now()
    save()
    return record


def report(record):
    lines = ['🛑 Итог полной остановки FBS']
    for key, label in record['labels'].items():
        row = record['final_stocks'].get(key)
        result = '⚠️ не проверен'
        if row and row['complete']:
            n = sum(row['positive'].values())
            result = f'⚠️ осталось {n} шт.' if n else '0 шт.'
        lines.append(f'{label[:70]} — {result}')
    if record['status'] == 'verified':
        lines.append('Все проверенные остатки активного каталога равны нулю.')
    else:
        lines.append('⚠️ Полная остановка не подтверждена. Проверьте склады и журнал WB.')
    return '\n'.join(lines)
