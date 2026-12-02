# The ORIGINAL allocate_rent_months / rent_state / all_rent_states, exactly as they were before this change.
# exec'd into a second copy of the app module to compare "automatic" behaviour (test f).

def allocate_rent_months(student, pays, cleared, closed_month, today):
    out = {}
    if not pays:
        return out
    ordered = sorted(pays, key=lambda p: (p['eff'], p['id']))
    joined = parse_iso_date(student.get('date_of_join'))
    if not joined:
        for p in ordered:
            amt = round(float(p.get('amount') or 0), 2)
            out[p['id']] = [[_mkey(p['date']), amt, 'date']] if amt > 0 else []
        return out
    rent_total = float(student.get('total_rent') or 0)
    carry = float(student.get('last_carry') or 0) if cleared else 0.0
    carry = min(max(carry, 0.0), rent_total)
    base = max(round(rent_total - carry, 2), 0.0)
    jday = joined.day
    if cleared:
        d0 = _due_on(cleared.year, cleared.month, jday)
        if d0 <= cleared:
            d0 = _shift_month(cleared.replace(day=1), 1, jday)
    else:
        d0 = joined
    buckets = []
    if cleared and carry > 0.005:
        buckets.append({'month': closed_month or _mkey(cleared), 'open': date.min, 'cap': carry, 'kind': 'carry', 'paid': 0.0})
    buckets.append({'month': _mkey(d0), 'open': cleared or date.min, 'cap': (base if cleared else rent_total),
                    'kind': 'cycle', 'due': d0, 'paid': 0.0})
    d = d0
    while len(buckets) < 120:
        nd = _shift_month(d.replace(day=1), 1, jday)
        if nd > today:
            break
        buckets.append({'month': _mkey(nd), 'open': nd, 'cap': base, 'kind': 'cycle', 'due': nd, 'paid': 0.0})
        d = nd
    cyc = [b for b in buckets if b['kind'] == 'cycle']
    started = [b for b in cyc if b['due'] <= today]
    current = started[-1] if started else cyc[0]
    for b in cyc:
        if b['due'] < current['due']:
            b['kind'] = 'prior'
    for p in ordered:
        amt = round(float(p.get('amount') or 0), 2)
        if amt <= 0:
            out[p['id']] = []
            continue
        opened = [b for b in buckets if b['open'] <= p['eff']] or [buckets[0]]
        remaining, parts = amt, []
        for b in opened:
            room = round(b['cap'] - b['paid'], 2)
            if room > 0.005 and remaining > 0.005:
                take_ = min(room, remaining)
                b['paid'] += take_
                remaining = round(remaining - take_, 2)
                parts.append([b['month'], round(take_, 2), b['kind']])
        if remaining > 0.005:
            b = opened[-1]
            b['paid'] += remaining
            parts.append([b['month'], round(remaining, 2), b['kind']])
        merged = []
        for m, a, k in parts:
            for x in merged:
                if x[0] == m and x[2] == k:
                    x[1] = round(x[1] + a, 2)
                    break
            else:
                merged.append([m, a, k])
        out[p['id']] = merged
    return out


def rent_state(student, pays, today, cleared, alloc=None):
    rent = float(student.get('total_rent') or 0)
    joined = parse_iso_date(student.get('date_of_join'))
    tomorrow = today + timedelta(days=1)
    s = {'status': None, 'no_due_date': False, 'next_due': None, 'cycle_closed': False, 'old_paid': 0.0}
    alloc = alloc or {}

    def adjust(counted, paid):
        prior_total = carry_total = 0.0
        kept = []
        for p in counted:
            parts = alloc.get(p['id'])
            if not parts:
                kept.append(p)
                continue
            pr = sum(a for _m, a, k in parts if k == 'prior')
            carry_total += sum(a for _m, a, k in parts if k == 'carry')
            if pr > 0.005:
                prior_total += pr
                left_ = round(float(p['amount'] or 0) - pr, 2)
                if left_ <= 0.005:
                    continue
                q = dict(p)
                q['amount'] = left_
                kept.append(q)
            else:
                kept.append(p)
        return kept, round(paid - prior_total, 2), round(carry_total, 2)

    def take(start):
        counted = [p for p in pays if p['eff'] >= start and p['eff'] <= today] if start else \
                  [p for p in pays if p['eff'] <= today]
        return counted, round(sum(float(p['amount'] or 0) for p in counted), 2)

    if not joined:
        start = cleared or LAUNCH_DATE
        counted, paid = take(start)
        owed = max(round(rent - paid, 2), 0)
        settled = parse_iso_date(student.get('settled_on'))
        if settled and (today - settled).days < 30:
            owed = 0.0
            s['settled'] = True
        s.update(no_due_date=True, window_start=start, counted=counted, paid=paid, balance=owed)
        if owed > 0.005:
            s.update(status='due', due_on=today, due_amount=owed, days_overdue=0)
        return s

    if joined > today:
        counted, paid = take(None)
        s.update(window_start=joined, counted=counted, paid=paid, balance=max(round(rent - paid, 2), 0),
                 next_due=joined)
        return s

    prv, cur, nxt = rent_cycle_dates(joined, today)
    s['next_due'] = nxt
    s['current_due'] = cur
    if cleared and cleared >= cur:
        counted, paid = take(cleared)
        counted, paid, s['old_paid'] = adjust(counted, paid)
        carry = float(student.get('last_carry') or 0)
        owed_old = max(round(carry - paid, 2), 0)
        s.update(cycle_closed=True, window_start=cleared, counted=counted, paid=paid,
                 balance=max(round(rent - paid, 2), 0), owed_now=owed_old)
        if owed_old > 0.005:
            s.update(status='old', due_on=cur, due_amount=owed_old, days_overdue=(today - cur).days)
        elif nxt == tomorrow and rent - paid > 0.005:
            s.update(status='tomorrow', due_on=nxt, due_amount=round(rent - paid, 2), days_until=1)
        return s

    start = cur
    if cleared and cleared < cur and (prv is None or cleared >= prv):
        start = cleared
    if prv is None:
        start = None
    elif _in_handover(cur):
        start = max(HANDOVER_START, cleared) if cleared else HANDOVER_START
    if parse_iso_date(student.get('settled_on')) == cur:
        counted, paid = take(min(start, prv) if prv else start)
        counted, paid, s['old_paid'] = adjust(counted, paid)
        s.update(window_start=(min(start, prv) if prv else start) or joined, counted=counted, paid=paid, balance=0.0,
                 owed_now=0.0, settled=True)
        if nxt == tomorrow:
            s.update(status='tomorrow', due_on=nxt, due_amount=rent, days_until=1)
        return s
    counted, paid = take(start)
    counted, paid, s['old_paid'] = adjust(counted, paid)
    owed = max(round(rent - paid, 2), 0)
    s.update(window_start=start or joined, counted=counted, paid=paid, balance=owed, owed_now=owed)
    if owed > 0.005:
        s.update(status='due', due_on=cur, due_amount=owed, days_overdue=(today - cur).days)
    elif nxt == tomorrow:
        if _in_handover(nxt):
            nxt_start = max(HANDOVER_START, cleared) if cleared else HANDOVER_START
            left = round(rent - sum(float(p['amount'] or 0) for p in pays if p['eff'] >= nxt_start and p['eff'] <= today), 2)
            if left > 0.005:
                s.update(status='tomorrow', due_on=nxt, due_amount=left, days_until=1)
        else:
            s.update(status='tomorrow', due_on=nxt, due_amount=rent, days_until=1)
    return s


def all_rent_states(db, student_ids=None, today=None):
    today = today or today_ist()
    cleared = get_cleared_on(db)
    closed_month = get_closed_month(db, cleared)
    pays = confirmed_payments(db, student_ids)
    q = 'SELECT * FROM students'
    params = []
    if student_ids:
        q += ' WHERE id IN (' + ','.join(['%s'] * len(student_ids)) + ')'
        params = list(student_ids)
    out = []
    for r in db.execute(q, params).fetchall():
        st = dict(r)
        plist = pays.get(st['id'], [])
        alloc = allocate_rent_months(st, plist, cleared, closed_month, today)
        s_ = rent_state(st, plist, today, cleared, alloc)
        s_['alloc'] = alloc
        ups = []
        for p in plist:
            parts = alloc.get(p['id'], [])
            js = json.dumps(parts, separators=(',', ':'))
            main = max(parts, key=lambda x: x[1])[0] if parts else None
            if (p.get('rent_parts') or '') != js or (p.get('rent_month') or None) != main:
                ups.append((main, js, p['id']))
        s_['tag_updates'] = ups
        out.append((st, s_))
    return out
