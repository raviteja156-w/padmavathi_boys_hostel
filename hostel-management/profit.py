"""
Profit / Loss for the Hostel Management app (read-only: it never changes any existing data or rule).

How the numbers are worked out (the same definitions are used by the page AND by the AI agent):

  HOSTEL income   = rent collected (every CONFIRMED student payment dated in the month, Old + New Hostel)
                    + guest money (what guests paid, counted in the month they checked in)
                    + Hostel income typed in on the Expenditure page
  HOSTEL expense  = Expenditure entries with category "Hostel"
  HOSTEL profit   = HOSTEL income - HOSTEL expense

  CANTEEN profit  = canteen income (entered on the Expenditure page) - expenses with category "Canteen"
                    (exactly what the Expenditure page already shows)

  OVERALL profit  = HOSTEL profit + CANTEEN profit
  HOME net        = Home income typed in on the Expenditure page - expenses with category "Home"
  After Home      = OVERALL profit + HOME net                        (home / personal money, shown separately)

RENT IS COUNTED IN THE MONTH IT WAS PAID FOR (not the month it was paid): a November due paid on 3 December is
November income. Every payment carries `rent_parts` = [[month, amount, kind], ...] (set by the app, see
allocate_rent_months in app.py). Old payments without it count in the month of their payment date.

Where the rent figures come from: CONFIRMED rows of payment_submissions. "Delete All Data" removes those rows
from the live table but keeps a backup copy, so the backups that are still available (not permanently deleted)
are read too; every payment is counted once (by its id).
"""
import json
import time
from datetime import datetime, timedelta

from flask import flash, redirect, render_template, request, session, url_for

HOSTELS = ('Old Hostel', 'New Hostel')
_CACHE = {'t': 0.0, 'pays': None}
CACHE_SECONDS = 20


def _month_key(d):
    return d.strftime('%Y-%m')


def collect_payments(db, ctx, fresh=False):
    """Every confirmed student payment: live rows + rows kept in Delete-All backups (deduplicated by id)."""
    # SYNC: no cache between requests any more (it could show a payment confirmed a moment ago as missing).
    # Repeat reads inside one page are answered from memory by the database wrapper instead.
    now = time.time()
    seen = {}
    for r in db.execute("SELECT * FROM payment_submissions WHERE status='CONFIRMED'").fetchall():
        p = dict(r)
        seen[p['id']] = p
    try:
        for c in db.execute("SELECT snapshot FROM data_cleanups WHERE status='DELETED'").fetchall():
            snap = json.loads(c['snapshot'] or '{}')
            for p in snap.get('payments', []):
                pid = p.get('id')
                if pid is not None and pid not in seen:
                    seen[pid] = p
    except Exception:
        try:
            db.conn.rollback()
        except Exception:
            pass
    pays = list(seen.values())
    _CACHE['t'], _CACHE['pays'] = now, pays
    return pays


def payment_parts(p, pay_date):
    """[(month, amount), ...] = which month(s) a payment is FOR: the month chosen for it (for_month_key), else the
    month(s) saved by the app (rent_parts), else the payment-date month."""
    amt = float(p.get('amount') or 0)
    fk = (p.get('for_month_key') or '').strip() if isinstance(p.get('for_month_key'), str) else ''
    if len(fk) == 7 and fk[4] == '-' and fk[:4].isdigit() and fk[5:].isdigit() and '01' <= fk[5:] <= '12':
        return [(fk, amt)] if amt > 0 else []
    raw = p.get('rent_parts')
    if raw:
        try:
            parts = [(str(m), float(a)) for m, a, *_ in json.loads(raw) if float(a) > 0]
            if parts:
                return parts
        except Exception:
            pass
    try:
        return [(_month_key(pay_date(p)), amt)]
    except Exception:
        return []


def _rent_by_month(db, ctx):
    pay_date = ctx['pay_date']
    out = {}
    for p in collect_payments(db, ctx):
        amt_total = float(p.get('amount') or 0)
        mode = p.get('payment_mode') or 'Online'
        if mode == 'Cash':
            cash_total = amt_total
        elif mode == 'Online + Cash':
            cash_total = float(p.get('cash_amount') or 0)
        else:
            cash_total = 0.0
        h = p.get('hostel') if p.get('hostel') in HOSTELS else 'Old Hostel'
        for key, amt in payment_parts(p, pay_date):
            share = (amt / amt_total) if amt_total else 0.0
            m = out.setdefault(key, {'Old Hostel': 0.0, 'New Hostel': 0.0, 'cash': 0.0, 'count': 0})
            m[h] += amt
            m['cash'] += cash_total * share
            m['count'] += 1
    return out


def _guest_by_month(db):
    out = {}
    for r in db.execute('SELECT check_in, amount_paid FROM guests').fetchall():
        ci = (r['check_in'] or '')[:7]
        if len(ci) == 7:
            out[ci] = out.get(ci, 0.0) + float(r['amount_paid'] or 0)
    return out


def _expense_by_month(db):
    out = {}
    for r in db.execute("SELECT substr(expense_date,1,7) AS m, category, COALESCE(SUM(total),0) AS t "
                        "FROM expenses GROUP BY 1, 2").fetchall():
        out.setdefault(r['m'], {})[r['category']] = float(r['t'] or 0)
    return out


def _canteen_income_by_month(db):
    out = {}
    for r in db.execute("SELECT substr(income_date,1,7) AS m, COALESCE(SUM(amount),0) AS t "
                        "FROM canteen_income GROUP BY 1").fetchall():
        out[r['m']] = float(r['t'] or 0)
    return out


def _other_income_by_month(db):
    """Hostel / Home income typed in on the Expenditure page."""
    out = {}
    try:
        for r in db.execute("SELECT substr(income_date,1,7) AS m, category, COALESCE(SUM(amount),0) AS t "
                            "FROM other_income GROUP BY 1, 2").fetchall():
            out.setdefault(r['m'], {})[r['category']] = float(r['t'] or 0)
    except Exception:
        try:
            db.conn.rollback()
        except Exception:
            pass
    return out


def _build(key, label, rent, guest, exp, canteen_in, other=None):
    other = other or {}
    old, new = rent.get('Old Hostel', 0.0), rent.get('New Hostel', 0.0)
    rent_total = old + new
    hostel_other = other.get('Hostel', 0.0)
    home_income = other.get('Home', 0.0)
    hostel_income = rent_total + guest + hostel_other
    hostel_exp = exp.get('Hostel', 0.0)
    canteen_exp = exp.get('Canteen', 0.0)
    home_exp = exp.get('Home', 0.0)
    hostel_net = hostel_income - hostel_exp
    canteen_net = canteen_in - canteen_exp
    overall = hostel_net + canteen_net
    home_net = home_income - home_exp
    r2 = lambda v: round(v, 2)
    return {
        'key': key, 'label': label,
        'rent_old': r2(old), 'rent_new': r2(new), 'rent_total': r2(rent_total),
        'rent_cash': r2(rent.get('cash', 0.0)), 'rent_online': r2(rent_total - rent.get('cash', 0.0)),
        'payments_count': rent.get('count', 0),
        'guest_income': r2(guest), 'hostel_other_income': r2(hostel_other),
        'hostel_income': r2(hostel_income), 'hostel_expense': r2(hostel_exp), 'hostel_net': r2(hostel_net),
        'canteen_income': r2(canteen_in), 'canteen_expense': r2(canteen_exp), 'canteen_net': r2(canteen_net),
        'home_income': r2(home_income), 'home_expense': r2(home_exp), 'home_net': r2(home_net),
        'overall_net': r2(overall), 'overall_after_home': r2(overall + home_net),
        'total_income': r2(hostel_income + canteen_in + home_income),
        'total_expense': r2(hostel_exp + canteen_exp + home_exp),
    }


def _all_data(db, ctx):
    return (_rent_by_month(db, ctx), _guest_by_month(db), _expense_by_month(db), _canteen_income_by_month(db),
            _other_income_by_month(db))


def month_report(db, ctx, key, data=None):
    rent, guest, exp, cin, oth = data or _all_data(db, ctx)
    return _build(key, ctx['cycle_label'](key),
                  rent.get(key, {}), guest.get(key, 0.0), exp.get(key, {}), cin.get(key, 0.0), oth.get(key, {}))


def all_time_report(db, ctx, data=None):
    rent, guest, exp, cin, oth = data or _all_data(db, ctx)
    keys = sorted(set(rent) | set(guest) | set(exp) | set(cin) | set(oth))
    tot_rent = {'Old Hostel': 0.0, 'New Hostel': 0.0, 'cash': 0.0, 'count': 0}
    for k in keys:
        for f in tot_rent:
            tot_rent[f] += rent.get(k, {}).get(f, 0)
    tot_exp = {}
    for k in keys:
        for c, v in exp.get(k, {}).items():
            tot_exp[c] = tot_exp.get(c, 0.0) + v
    tot_oth = {}
    for k in keys:
        for c, v in oth.get(k, {}).items():
            tot_oth[c] = tot_oth.get(c, 0.0) + v
    rep = _build('all', 'All time' + (f' ({ctx["cycle_label"](keys[0])} - {ctx["cycle_label"](keys[-1])})' if keys else ''),
                 tot_rent, sum(guest.values()), tot_exp, sum(cin.values()), tot_oth)
    rep['months'] = len(keys)
    return rep


def trend(db, ctx, months=6, data=None):
    """The last `months` calendar months, oldest first (ending with the current month)."""
    data = data or _all_data(db, ctx)
    today = ctx['today_ist']()
    y, m = today.year, today.month
    keys = []
    for _ in range(months):
        keys.append(f'{y:04d}-{m:02d}')
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    keys.reverse()
    return [month_report(db, ctx, k, data) for k in keys]


def resolve_month(raw, ctx):
    """'this' / 'last' / 'YYYY-MM' -> 'YYYY-MM' (None if it cannot be understood)."""
    today = ctx['today_ist']()
    raw = (raw or 'this').strip().lower()
    if raw in ('this', 'current', 'now', ''):
        return _month_key(today)
    if raw in ('last', 'previous', 'prev'):
        first = today.replace(day=1)
        return _month_key(first.replace(day=1) - timedelta(days=1))
    try:
        return datetime.strptime(raw, '%Y-%m').strftime('%Y-%m')
    except ValueError:
        return None


def report_for(db, ctx, which):
    """Used by the AI agent: which = 'this' | 'last' | 'YYYY-MM' | 'all' | 'trend'."""
    which = (which or 'this').strip().lower()
    data = _all_data(db, ctx)
    if which == 'all':
        return all_time_report(db, ctx, data)
    if which == 'trend':
        return {'months': trend(db, ctx, 6, data)}
    key = resolve_month(which, ctx)
    if not key:
        return {'error': 'Month must be this, last, all, trend or YYYY-MM'}
    return month_report(db, ctx, key, data)


def month_detail(db, ctx, key):
    """The actual rows behind a month's figures, so the admin can tick them against the physical register:
    every rent payment counted (with the date it was paid, and a flag when it was paid AFTER the month ended or by a
    student who LEFT), the money received in this month that belongs to another month, the guests and typed income."""
    pay_date = ctx['pay_date']
    live = set()
    try:
        live = {r['id'] for r in db.execute('SELECT id FROM students').fetchall()}
    except Exception:
        pass
    pays, elsewhere = [], []
    for p in collect_payments(db, ctx, fresh=True):
        try:
            d = pay_date(p)
        except Exception:
            continue
        sid = p.get('student_id')
        mode = p.get('payment_mode') or 'Online'
        room = ctx['room_label'](p.get('room_number')) if p.get('room_number') is not None else '-'
        base = {'date': d.isoformat(), 'name': p.get('name') or '-', 'hostel': p.get('hostel') or '-', 'room': room,
                'mode': mode, 'left': (sid is None or sid not in live),
                'marked': bool((p.get('for_month_key') or '').strip())}   # month chosen by the admin
        for m, amt in payment_parts(p, pay_date):
            if m == key:
                pays.append(dict(base, amount=round(amt, 2), late=(_month_key(d) > key), early=(_month_key(d) < key)))
            elif _month_key(d) == key:
                elsewhere.append(dict(base, amount=round(amt, 2), for_month=ctx['cycle_label'](m)))
    pays.sort(key=lambda x: (x['hostel'], x['date'], x['name'].lower()))
    elsewhere.sort(key=lambda x: (x['hostel'], x['date'], x['name'].lower()))
    guests = []
    try:
        for r in db.execute("SELECT name, check_in, amount_paid FROM guests WHERE substr(check_in,1,7)=%s ORDER BY check_in", (key,)).fetchall():
            if float(r['amount_paid'] or 0) > 0:
                guests.append({'name': r['name'], 'date': r['check_in'], 'amount': round(float(r['amount_paid']), 2)})
    except Exception:
        try:
            db.conn.rollback()
        except Exception:
            pass
    typed = []
    try:
        for r in db.execute("SELECT category, amount, income_date, note FROM other_income WHERE substr(income_date,1,7)=%s ORDER BY income_date", (key,)).fetchall():
            typed.append({'section': r['category'], 'date': r['income_date'], 'note': r['note'] or '', 'amount': round(float(r['amount'] or 0), 2)})
        for r in db.execute("SELECT amount, income_date, note FROM canteen_income WHERE substr(income_date,1,7)=%s ORDER BY income_date", (key,)).fetchall():
            typed.append({'section': 'Canteen', 'date': r['income_date'], 'note': r['note'] or '', 'amount': round(float(r['amount'] or 0), 2)})
    except Exception:
        try:
            db.conn.rollback()
        except Exception:
            pass
    return {'payments': pays, 'elsewhere': elsewhere, 'guests': guests, 'typed': typed,
            'left_total': round(sum(x['amount'] for x in pays if x['left']), 2),
            'left_count': sum(1 for x in pays if x['left']),
            'late_total': round(sum(x['amount'] for x in pays if x['late']), 2),
            'late_count': sum(1 for x in pays if x['late']),
            'elsewhere_total': round(sum(x['amount'] for x in elsewhere), 2)}


REPORT_VIEWERS = ('Narayana', 'Teja', 'Gopi')    # who can open the month report (asked every time it is opened)


def month_report_data(db, ctx, key):
    """Everything the Month Report page shows for one month: the Profit / Loss figures, every expense item,
    every typed income entry and every rent payment counted in the month."""
    rep = month_report(db, ctx, key)
    detail = month_detail(db, ctx, key)
    items = []
    try:
        for r in db.execute('SELECT category, item, qty, price, total, expense_date FROM expenses '
                            'WHERE substr(expense_date,1,7)=%s ORDER BY expense_date, id', (key,)).fetchall():
            items.append({'category': r['category'], 'item': r['item'], 'qty': float(r['qty'] or 0),
                          'price': float(r['price'] or 0), 'total': round(float(r['total'] or 0), 2), 'date': r['expense_date']})
    except Exception:
        try:
            db.conn.rollback()
        except Exception:
            pass
    by_cat = {}
    for it in items:
        by_cat.setdefault(it['category'], []).append(it)
    return {'r': rep, 'detail': detail, 'items': items, 'by_cat': by_cat}


def _report_views(db, key, limit=8):
    try:
        return [dict(r) for r in db.execute('SELECT viewer, viewed_at FROM month_report_views WHERE month_key=%s '
                                            'ORDER BY id DESC LIMIT %s', (key, limit)).fetchall()]
    except Exception:
        try:
            db.conn.rollback()
        except Exception:
            pass
        return []


def register(app, ctx):
    login_required = ctx['login_required']

    @app.route('/admin/month-report', methods=['GET', 'POST'], endpoint='month_report_page')
    @login_required
    def month_report_page():
        """A month's report (default: LAST month). Every time the link is opened it first asks who is reading it
        (Narayana, Teja or Gopi); the choice is saved with the time, and the report then shows the name."""
        db = ctx['get_db']()
        key = resolve_month(request.values.get('month') or 'last', ctx) or resolve_month('last', ctx)
        if request.method == 'POST':
            if not ctx['validate_csrf'](request.form.get('csrf_token')):
                flash('Security check failed. Please try again.', 'error')
                return redirect(url_for('month_report_page', month=key))
            who = request.form.get('who')
            if who not in REPORT_VIEWERS:
                flash('Please choose Narayana, Teja or Gopi.', 'error')
                return redirect(url_for('month_report_page', month=key))
            try:
                db.execute('INSERT INTO month_report_views (month_key, viewer, viewed_at) VALUES (%s, %s, %s)',
                           (key, who, ctx['now_ist']().isoformat()))
                db.commit()
            except Exception:
                try:
                    db.conn.rollback()
                except Exception:
                    pass
            return redirect(url_for('month_report_page', month=key, who=who))
        who = request.args.get('who')
        person = session.get('person')
        if who not in REPORT_VIEWERS and person in REPORT_VIEWERS:
            # The app already asked who is using it: open the report for that person (the view is still saved).
            try:
                db.execute('INSERT INTO month_report_views (month_key, viewer, viewed_at) VALUES (%s, %s, %s)',
                           (key, person, ctx['now_ist']().isoformat()))
                db.commit()
            except Exception:
                try:
                    db.conn.rollback()
                except Exception:
                    pass
            return redirect(url_for('month_report_page', month=key, who=person))
        today = ctx['today_ist']()
        common = dict(key=key, label=ctx['cycle_label'](key), viewers=REPORT_VIEWERS,
                      this_key=_month_key(today), last_key=resolve_month('last', ctx), views=_report_views(db, key))
        if who not in REPORT_VIEWERS:
            return render_template('month_report.html', who=None, **common)
        return render_template('month_report.html', who=who, **common, **month_report_data(db, ctx, key))

    @app.route('/admin/profit-loss', endpoint='profit_loss')
    @login_required
    def profit_loss_page():
        db = ctx['get_db']()
        today = ctx['today_ist']()
        this_key = _month_key(today)
        last_key = resolve_month('last', ctx)
        key = resolve_month(request.args.get('month') or ('last' if request.args.get('m') == 'last' else 'this'), ctx) or this_key
        data = _all_data(db, ctx)
        purged = 0
        try:
            purged = db.execute("SELECT COUNT(*) AS n FROM data_cleanups WHERE status='PURGED'").fetchone()['n'] or 0
        except Exception:
            try:
                db.conn.rollback()
            except Exception:
                pass
        return render_template('profit_loss.html',
                               r=month_report(db, ctx, key, data), allt=all_time_report(db, ctx, data),
                               rows=trend(db, ctx, 6, data), detail=month_detail(db, ctx, key), key=key, this_key=this_key, last_key=last_key,
                               purged=purged)
