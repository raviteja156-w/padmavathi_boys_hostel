"""Test harness for the "which month is a payment for" feature.

The repo has no test database, so the REAL app.py / profit.py are executed against SQLite through a tiny
psycopg2-like shim (%s -> ?, SERIAL -> AUTOINCREMENT, ALTER ... IF NOT EXISTS tolerated). The real init_db()
builds the schema, so the new ALTER TABLE lines are exercised too.

Usage (from the hostel-management folder):  python tests/test_payment_month.py
(needs only the packages in requirements.txt; no database or network is used)
"""
import os
import re
import sys
import json
import types
import sqlite3
import tempfile
import traceback
from datetime import date, datetime, time as dtime

APP_DIR = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.update(DATABASE_URL='postgresql://test-only', SUPABASE_URL='http://storage.invalid',
                  SUPABASE_SERVICE_ROLE_KEY='test', SECRET_KEY='test-secret')
sys.path.insert(0, APP_DIR)

import psycopg2.extras  # noqa: E402


# ---------------------------------------------------------------- SQLite shim
class Row(dict):
    def __init__(self, cols, vals):
        super().__init__(zip(cols, vals))
        self._v = vals

    def __getitem__(self, k):
        return self._v[k] if isinstance(k, int) else dict.__getitem__(self, k)


def _tr(sql):
    s = sql.replace('%s', '?')
    s = s.replace('SERIAL PRIMARY KEY', 'INTEGER PRIMARY KEY AUTOINCREMENT')
    s = s.replace('ADD COLUMN IF NOT EXISTS', 'ADD COLUMN')
    return s


class Cur:
    def __init__(self, conn):
        self.c = conn.raw.cursor()

    def execute(self, sql, params=None):
        u = ' '.join(sql.split()).upper()
        if (u.startswith('ALTER') and 'CONSTRAINT' in u) or 'SETVAL(' in u:
            return self                                   # Postgres-only statements: nothing to do in SQLite
        try:
            self.c.execute(_tr(sql), list(params or []))
        except sqlite3.OperationalError as e:
            if 'duplicate column' in str(e):
                return self
            raise
        return self

    def _cols(self):
        return [d[0] for d in self.c.description]

    def fetchone(self):
        r = self.c.fetchone()
        return None if r is None else Row(self._cols(), r)

    def fetchall(self):
        rows = self.c.fetchall()
        return [Row(self._cols(), r) for r in rows] if rows else []

    def close(self):
        pass

    @property
    def rowcount(self):
        return self.c.rowcount


class Conn:
    def __init__(self, path):
        self.raw = sqlite3.connect(path, check_same_thread=False)
        self.closed = False
        self.autocommit = False

    def cursor(self, cursor_factory=None):
        return Cur(self)

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        pass


psycopg2.extras.execute_batch = lambda cur, sql, rows, page_size=100: [cur.execute(sql, r) for r in rows]

STATE = {'conn': None, 'today': date(2026, 12, 2)}


def load_app(name, overrides=None):
    src = open(os.path.join(APP_DIR, 'app.py'), encoding='utf-8').read()
    for fn in ('init_db', 'seed_october_deleted_students', 'migrate_record_payments', 'settle_confirmed_students',
               'startup_rent_sync'):
        src = re.sub(r'(?m)^%s\(\)\s*$' % fn, 'pass', src)
    mod = types.ModuleType(name)
    mod.__file__ = os.path.join(APP_DIR, 'app.py')
    sys.modules[name] = mod
    exec(compile(src, mod.__file__, 'exec'), mod.__dict__)
    if overrides:
        exec(compile(open(overrides, encoding='utf-8').read(), overrides, 'exec'), mod.__dict__)
    mod.get_conn = lambda: STATE['conn']
    mod.put_conn = lambda c: None
    mod.today_ist = lambda: STATE['today']
    mod.now_ist = lambda: datetime.combine(STATE['today'], dtime(12, 0))
    mod._ai_ctx['today_ist'] = mod.today_ist
    mod.app.config['TESTING'] = True
    return mod


def new_db(mod):
    fd, path = tempfile.mkstemp(suffix='.db')
    os.close(fd)
    STATE['conn'] = Conn(path)
    mod.init_db()
    return mod.DBWrapper(STATE['conn'])


# ---------------------------------------------------------------- tiny test framework
RESULTS = []


def check(name, cond, detail=''):
    RESULTS.append((bool(cond), name, detail))
    print(('  PASS  ' if cond else '  FAIL  ') + name + (('   -> ' + str(detail)) if (detail and not cond) else ''))


def section(t):
    print('\n== ' + t)


# ---------------------------------------------------------------- data helpers
def add_student(db, name, join, rent=5000, hostel='Old Hostel', room=1):
    now = datetime.utcnow().isoformat()
    db.execute('''INSERT INTO students (hostel, room_number, sharing, name, contact, total_rent, amount_paid, balance,
                  note, date_of_join, created_at, updated_at) VALUES (%s,%s,4,%s,'9876543210',%s,0,%s,'',%s,%s,%s)''',
               (hostel, room, name, rent, rent, join, now, now))
    db.commit()
    return db.execute('SELECT MAX(id) AS m FROM students').fetchone()['m']


def add_pay(db, sid, amount, d, status='CONFIRMED', fk=None, mode='Cash'):
    st = db.execute('SELECT * FROM students WHERE id=%s', (sid,)).fetchone()
    db.execute('''INSERT INTO payment_submissions (student_id, hostel, room_number, name, contact, amount, for_month,
                  note, status, submitted_at, confirmed_at, payment_date, payment_mode, cash_amount, for_month_key)
                  VALUES (%s,%s,%s,%s,%s,%s,'','',%s,%s,%s,%s,%s,%s,%s)''',
               (sid, st['hostel'], st['room_number'], st['name'], st['contact'], amount, status, d + 'T10:00:00',
                (d + 'T10:00:00') if status == 'CONFIRMED' else None, d, mode, amount if mode == 'Cash' else None, fk))
    db.commit()
    return db.execute('SELECT MAX(id) AS m FROM payment_submissions').fetchone()['m']


def student(db, sid):
    return dict(db.execute('SELECT * FROM students WHERE id=%s', (sid,)).fetchone())


def pay(db, pid):
    r = db.execute('SELECT * FROM payment_submissions WHERE id=%s', (pid,)).fetchone()
    return dict(r) if r else None


def flashes(client):
    with client.session_transaction() as s:
        return [m for _c, m in s.pop('_flashes', [])]


def login(client, student_id=None):
    with client.session_transaction() as s:
        s['admin_logged_in'] = True
        s['admin_username'] = 'admin'
        s['_csrf_token'] = 'tok'
        s['person'] = 'Teja'
        s['person_seen'] = __import__('time').time()
        if student_id:
            s['payment_student_id'] = student_id


def profit_month(mod, db, key):
    import profit
    profit._CACHE['pays'] = None
    return profit.month_report(db, mod._ai_ctx, key)


def profit_detail(mod, db, key):
    import profit
    profit._CACHE['pays'] = None
    return profit.month_detail(db, mod._ai_ctx, key)


def student_lines(detail, name):
    return [x for x in detail['payments'] if x['name'] == name]


def all_confirmed_total(db):
    return round(sum(float(r['amount'] or 0) for r in db.execute(
        "SELECT amount FROM payment_submissions WHERE status='CONFIRMED'").fetchall()), 2)


def profit_total_all_months(mod, db):
    import profit
    profit._CACHE['pays'] = None
    rent = profit._rent_by_month(db, mod._ai_ctx)
    return round(sum(v['Old Hostel'] + v['New Hostel'] for v in rent.values()), 2)


def parts_ok(db):
    bad = []
    for r in db.execute("SELECT id, amount, rent_parts FROM payment_submissions WHERE status='CONFIRMED' AND student_id IS NOT NULL").fetchall():
        parts = json.loads(r['rent_parts'] or '[]')
        if abs(sum(a for _m, a, _k in parts) - float(r['amount'])) > 0.01:
            bad.append((r['id'], r['amount'], parts))
    return bad


# ================================================================ MAIN SCENARIO (tests a-e, g)
def main_scenario():
    mod = load_app('app_new')
    db = new_db(mod)
    STATE['today'] = date(2026, 12, 2)
    A = add_student(db, 'Arun', '2026-10-01', room=1)
    B = add_student(db, 'Bala', '2026-09-01', room=2)
    C = add_student(db, 'Chandu', '2026-10-01', room=3)
    E = add_student(db, 'Eswar', '2026-11-10', room=4)
    F = add_student(db, 'Faheem', '2026-11-20', room=5)
    add_pay(db, A, 5000, '2026-10-01')
    for d in ('2026-09-01', '2026-10-01', '2026-11-02'):
        add_pay(db, B, 5000, d)
    add_pay(db, C, 5000, '2026-10-01')
    c_nov3 = add_pay(db, C, 5000, '2026-11-03')
    add_pay(db, E, 5000, '2026-11-10')
    mod.sync_rent(db)
    client = mod.app.test_client()

    # ---------------------------------------------------------------- (a)
    section('a) student chooses last month; amount over the last-month due is rejected')
    dues = mod.student_dues_by_month(db, student(db, A))
    check('Arun dues: November (prior) 5000 then December 5000',
          [(d['month'], d['kind'], d['due']) for d in dues] == [('2026-11', 'prior', 5000.0), ('2026-12', 'cycle', 5000.0)], dues)
    login(client, student_id=A)
    page = client.get('/add-student?record_payment=1').get_data(as_text=True)
    check('form shows the month choice', "Last month's due" in page and 'November 2026' in page and "This month's due" in page)
    n0 = db.execute('SELECT COUNT(*) AS n FROM payment_submissions').fetchone()['n']
    base = {'csrf_token': 'tok', 'payment_mode': 'Cash', 'payment_date': '2026-12-02'}
    html = client.post('/payments/submit', data=dict(base, amount_paid='6000', due_month='2026-11')).get_data(as_text=True)
    check('6000 for last month (due 5000) rejected with a clear error', r'at most \u20b95,000' in html and 'two separate payments' in html)
    html = client.post('/payments/submit', data=dict(base, amount_paid='1000')).get_data(as_text=True)
    check('no month chosen -> rejected', 'choose which month this payment is for' in html)
    check('nothing saved by the rejected tries', db.execute('SELECT COUNT(*) AS n FROM payment_submissions').fetchone()['n'] == n0)
    client.post('/payments/submit', data=dict(base, amount_paid='3000', due_month='2026-11'))
    fl = flashes(client)
    row = dict(db.execute('SELECT * FROM payment_submissions ORDER BY id DESC LIMIT 1').fetchone())
    check('3000 for last month accepted: PENDING with asked_month_key=2026-11',
          row['status'] == 'PENDING' and row['asked_month_key'] == '2026-11' and row['for_month_key'] is None, (row['status'], row['asked_month_key'], fl))
    a_pending = row['id']
    # a student with nothing earlier unpaid: no choice, old validation, asked_month_key stays NULL
    login(client, student_id=F)
    page = client.get('/add-student?record_payment=1').get_data(as_text=True)
    check('no earlier due -> no month choice shown', "Last month's due" not in page)
    html = client.post('/payments/submit', data=dict(base, amount_paid='6000')).get_data(as_text=True)
    check('no choice: the old rule still applies (more than the due is rejected)', 'cannot be greater than your current due' in html)
    client.post('/payments/submit', data=dict(base, amount_paid='500'))
    row = dict(db.execute('SELECT * FROM payment_submissions ORDER BY id DESC LIMIT 1').fetchone())
    check('payment without a choice saved with asked_month_key NULL', row['student_id'] == F and row['asked_month_key'] is None, row)
    if row['student_id'] == F:
        db.execute('DELETE FROM payment_submissions WHERE id=%s', (row['id'],))
        db.commit()
    login(client)
    page = client.get('/admin/payments').get_data(as_text=True)
    check('admin sees "Student says: last month - November 2026" and the choice pre-selected',
          'Student says: last month - November 2026' in page and re.search(r'value="2026-11"[^>]*checked', page) is not None)

    # ---------------------------------------------------------------- (b)
    section('b) admin confirms a 2 Dec payment as LAST month')
    b_pend = add_pay(db, B, 2000, '2026-12-02', status='PENDING')
    mod.sync_rent(db)
    stats0 = mod.get_stats(db)
    nov0, dec0 = profit_month(mod, db, '2026-11')['rent_total'], profit_month(mod, db, '2026-12')['rent_total']
    login(client)
    client.post(f'/admin/payments/{b_pend}/confirm', data={'csrf_token': 'tok', 'for_month': '2026-11'})
    fl = flashes(client)
    p = pay(db, b_pend)
    check('confirmed with for_month_key=2026-11, by the person using the app (Teja)', p['status'] == 'CONFIRMED' and p['for_month_key'] == '2026-11'
          and p['for_month_by'] == 'Teja' and p['for_month_at'], (p['status'], p['for_month_key'], fl))
    check('rent_parts = all 2000 in November', json.loads(p['rent_parts']) == [['2026-11', 2000.0, 'prior']], p['rent_parts'])
    nov1, dec1 = profit_month(mod, db, '2026-11')['rent_total'], profit_month(mod, db, '2026-12')['rent_total']
    check('Profit: November +2000, December unchanged', nov1 == nov0 + 2000 and dec1 == dec0, (nov0, nov1, dec0, dec1))
    d_nov = profit_detail(mod, db, '2026-11')
    check('Profit November shows the payment with MARKED BY ADMIN', any(x['amount'] == 2000 and x['marked'] for x in student_lines(d_nov, 'Bala')))
    stats1 = mod.get_stats(db)
    check('dashboard: Bala Paid for December stays 0', student(db, B)['amount_paid'] == 0, student(db, B)['amount_paid'])
    check('dashboard Total Paid unchanged', stats1['total_paid'] == stats0['total_paid'], (stats0['total_paid'], stats1['total_paid']))
    future = add_pay(db, B, 100, '2026-12-02', status='PENDING')
    client.post(f'/admin/payments/{future}/confirm', data={'csrf_token': 'tok', 'for_month': '2027-01'})
    check('a future month is refused', pay(db, future)['status'] == 'PENDING' and any('never a future month' in m for m in flashes(client)))
    db.execute('DELETE FROM payment_submissions WHERE id=%s', (future,))
    db.commit()

    # ---------------------------------------------------------------- (c)
    section('c) payment dated 28 Nov marked as DECEMBER')
    login(client)
    client.post(f'/admin/students/{C}/record-payment', data={'csrf_token': 'tok', 'amount': '5000', 'payment_date': '2026-11-28',
                                                            'payment_mode': 'Cash', 'for_month': '2026-12'})
    fl = flashes(client)
    c_nov28 = db.execute('SELECT MAX(id) AS m FROM payment_submissions').fetchone()['m']
    p = pay(db, c_nov28)
    check('recorded with for_month_key=2026-12', p['for_month_key'] == '2026-12' and p['payment_date'] == '2026-11-28', (p['for_month_key'], fl))
    s = student(db, C)
    check('dashboard: Chandu December Paid 5000, Balance 0', s['amount_paid'] == 5000 and s['balance'] == 0, (s['amount_paid'], s['balance']))
    due, _up = mod.get_due_and_upcoming(db)
    check('Chandu is NOT in the Due List', all(x['id'] != C for x in due))
    d_dec, d_nov = profit_detail(mod, db, '2026-12'), profit_detail(mod, db, '2026-11')
    check('Profit December counts it (EARLIER + MARKED BY ADMIN)',
          any(x['amount'] == 5000 and x['early'] and x['marked'] for x in student_lines(d_dec, 'Chandu')))
    check('Profit November does NOT count it (only the 3 Nov payment)', sorted(x['amount'] for x in student_lines(d_nov, 'Chandu')) == [5000]
          and all(x['date'] != '2026-11-28' for x in student_lines(d_nov, 'Chandu')))
    check('November lists it under "received in November but for another month"',
          any(x['name'] == 'Chandu' and x['for_month'] == 'December 2026' for x in d_nov['elsewhere']))
    client.post(f'/admin/students/{C}/record-payment', data={'csrf_token': 'tok', 'amount': '10', 'payment_date': '2026-12-02',
                                                            'payment_mode': 'Cash', 'for_month': '2026-10'})
    check('a month that is not this/last month is refused', any('can only be counted in' in m for m in flashes(client)))

    # ---------------------------------------------------------------- (d)
    section('d) marking back and forth never double counts')
    snap_c = (student(db, C)['amount_paid'], student(db, C)['balance'])
    for step in ('2026-11', 'auto', '2026-12', 'auto', '2026-11', '2026-12'):
        client.post(f'/admin/payments/{c_nov28}/set-month', data={'csrf_token': 'tok', 'month': step})
        fl = flashes(client)
        p = pay(db, c_nov28)
        okk = (p['for_month_key'] == (None if step == 'auto' else step))
        tot_ok = profit_total_all_months(mod, db) == all_confirmed_total(db)
        check(f'set-month {step}: saved, parts add up, profit total == money received',
              okk and not parts_ok(db) and tot_ok, (p['for_month_key'], parts_ok(db), profit_total_all_months(mod, db), all_confirmed_total(db), fl))
        if step == '2026-11':
            check('  as November: Chandu December Paid 0', student(db, C)['amount_paid'] == 0, student(db, C)['amount_paid'])
    check('after ending on December, Chandu is back to Paid 5000 / Balance 0', (student(db, C)['amount_paid'], student(db, C)['balance']) == snap_c)
    page = client.get(f'/admin/students/{C}/payment-details').get_data(as_text=True)
    check('payment details page shows the chip and the one-click buttons',
          'MARKED BY ADMIN: December 2026' in page and 'Mark as November 2026' in page and 'Back to automatic' in page)
    page = client.get('/admin/payments/review').get_data(as_text=True)
    check('Review payments lists the 28 Nov payment counted in December', 'Chandu' in page and 'counted in December 2026' in page)
    page = client.get(f'/admin/payments/edit/submission/{c_nov28}').get_data(as_text=True)
    check('edit page pre-selects the current month', re.search(r'value="2026-12"[^>]*checked', page) is not None)
    client.post(f'/admin/payments/edit/submission/{c_nov28}', data={'csrf_token': 'tok', 'amount': '5000', 'payment_date': '2026-11-28',
                                                                   'payment_mode': 'Cash', 'for_month': '2026-11'})
    check('edit saves a new month', pay(db, c_nov28)['for_month_key'] == '2026-11', flashes(client))
    client.post(f'/admin/payments/edit/submission/{c_nov28}', data={'csrf_token': 'tok', 'amount': '5000', 'payment_date': '2026-11-28',
                                                                   'payment_mode': 'Cash', 'for_month': '2026-12'})
    check('edit back to December', pay(db, c_nov28)['for_month_key'] == '2026-12', flashes(client))

    # ---------------------------------------------------------------- (e)
    section('e) Delete All Data closing November, then Revert')
    before_rows = {r['id']: (r['amount'], r['for_month_key'], r['status'])
                   for r in db.execute('SELECT * FROM payment_submissions').fetchall()}
    before_states = {st['id']: (s_['paid'], s_['balance']) for st, s_ in mod.all_rent_states(db)}
    nov_before, dec_before = profit_month(mod, db, '2026-11')['rent_total'], profit_month(mod, db, '2026-12')['rent_total']
    prev = mod.delete_all_preview(db)
    check('preview closes November 2026', prev['close_month'] == '2026-11')
    summ = mod.do_delete_all_data(db, 'admin', None)
    left = {r['id'] for r in db.execute('SELECT id FROM payment_submissions').fetchall()}
    check('kept: 28-Nov payment marked December', c_nov28 in left)
    check('deleted: Chandu 3 Nov payment', c_nov3 not in left)
    check('deleted: Bala 2 Dec payment marked November', b_pend not in left)
    check('kept: pending payment', a_pending in left)
    check('preview count == deleted count', prev['payments'] == summ['payments'], (prev['payments'], summ['payments']))
    check('Chandu still December Paid 5000 after the delete', student(db, C)['amount_paid'] == 5000, student(db, C)['amount_paid'])
    check('Arun carries the unpaid November (5000)', student(db, A)['last_carry'] == 5000, student(db, A)['last_carry'])
    check('Bala carries nothing', student(db, B)['last_carry'] == 0, student(db, B)['last_carry'])
    check('Profit November/December unchanged by the delete (backup is read)',
          profit_month(mod, db, '2026-11')['rent_total'] == nov_before and profit_month(mod, db, '2026-12')['rent_total'] == dec_before,
          (nov_before, profit_month(mod, db, '2026-11')['rent_total'], dec_before, profit_month(mod, db, '2026-12')['rent_total']))
    snap = json.loads(db.execute("SELECT snapshot FROM data_cleanups ORDER BY id DESC LIMIT 1").fetchone()['snapshot'])
    bk = {p_['id']: p_ for p_ in snap['payments']}
    check('backup carries for_month_key and rent_parts', bk[b_pend]['for_month_key'] == '2026-11' and bk[b_pend]['rent_parts'])
    cid = db.execute("SELECT MAX(id) AS m FROM data_cleanups").fetchone()['m']
    ok_, msg = mod.do_revert_cleanup(db, cid)
    after_rows = {r['id']: (r['amount'], r['for_month_key'], r['status'])
                  for r in db.execute('SELECT * FROM payment_submissions').fetchall()}
    check('Revert restores every payment incl. for_month_key', ok_ and after_rows == before_rows,
          (msg, set(before_rows.items()) ^ set(after_rows.items())))
    check('Revert keeps for_month_by', pay(db, b_pend)['for_month_by'] == 'Teja')
    after_states = {st['id']: (s_['paid'], s_['balance']) for st, s_ in mod.all_rent_states(db)}
    check('Revert: every student Paid / Balance as before', after_states == before_states, (before_states, after_states))

    # ---------------------------------------------------------------- (g)
    section('g) expense added "for November" on 2 Dec')
    nov_e0, dec_e0 = profit_month(mod, db, '2026-11')['hostel_expense'], profit_month(mod, db, '2026-12')['hostel_expense']
    r = client.post('/admin/expenditure', data={'csrf_token': 'tok', 'action': 'add_expenses', 'for_month': '2026-11',
                                                'date': '2026-11-30', 'category': 'Hostel', 'item': 'Paint', 'qty': '1', 'price': '700'})
    fl = flashes(client)
    check('saved with "Added to November 2026" and stays on November', any('Added to November 2026' in m for m in fl)
          and 'month=2026-11' in r.headers.get('Location', ''), (fl, r.headers.get('Location')))
    check('Profit: November Hostel expense +700, December unchanged',
          profit_month(mod, db, '2026-11')['hostel_expense'] == nov_e0 + 700 and profit_month(mod, db, '2026-12')['hostel_expense'] == dec_e0)
    n_exp = db.execute('SELECT COUNT(*) AS n FROM expenses').fetchone()['n']
    client.post('/admin/expenditure', data={'csrf_token': 'tok', 'action': 'add_expenses', 'for_month': '2026-11',
                                            'date': '2026-12-02', 'category': 'Hostel', 'item': 'Paint', 'qty': '1', 'price': '700'})
    check('date outside the chosen month is refused', any('must be inside November 2026' in m for m in flashes(client))
          and db.execute('SELECT COUNT(*) AS n FROM expenses').fetchone()['n'] == n_exp)
    client.post('/admin/expenditure', data={'csrf_token': 'tok', 'action': 'add_incomes', 'for_month': '2026-11',
                                            'date': '2026-11-15', 'section': 'Hostel', 'amount': '300', 'note': 'hall'})
    check('income for November counted in November', profit_month(mod, db, '2026-11')['hostel_other_income'] == 300
          and any('Added to November 2026' in m for m in flashes(client)))

    nov_a = profit_month(mod, db, '2026-11')
    client.post('/admin/expenditure', data={'csrf_token': 'tok', 'action': 'add_incomes', 'for_month': '2026-11',
                                            'date': '2026-11-20', 'section': 'Home', 'amount': '400', 'note': 'home'})
    client.post('/admin/expenditure', data={'csrf_token': 'tok', 'action': 'add_expenses', 'for_month': '2026-11',
                                            'date': '2026-11-21', 'category': 'Home', 'item': 'Gas', 'qty': '1', 'price': '150'})
    flashes(client)
    nov_b = profit_month(mod, db, '2026-11')
    check('Home income entered "for November" adds to November Total income',
          nov_b['home_income'] == nov_a['home_income'] + 400 and nov_b['total_income'] == nov_a['total_income'] + 400,
          (nov_a['total_income'], nov_b['total_income']))
    check('Home spending adds to November Total expenses', nov_b['total_expense'] == nov_a['total_expense'] + 150)
    check('November Total expenses include the item entered on 2 Dec (700 Paint + 150 Gas)',
          nov_b['total_expense'] == 850 and profit_month(mod, db, '2026-12')['total_expense'] == 0, nov_b['total_expense'])

    # ---------------------------------------------------------------- (h)
    section('h) month report page asks Narayana / Teja / Gopi')
    with client.session_transaction() as s_:
        s_.pop('person', None)                      # (no person chosen: the report's own question is shown)
    with mod.app.test_request_context('/admin/month-report'):
        from flask import session as _fs
        _fs['admin_logged_in'] = True
        page = mod.app.view_functions['month_report_page']()
        page = page if isinstance(page, str) else page.get_data(as_text=True)
    check('opening the link asks who is reading (default = last month)', 'Who is opening the report?' in page
          and all(n in page for n in ('Narayana', 'Teja', 'Gopi')) and 'November 2026 report' in page and 'Total income' not in page)
    login(client)
    n_v = db.execute('SELECT COUNT(*) AS n FROM month_report_views').fetchone()['n']
    r = client.post('/admin/month-report?month=2026-11', data={'csrf_token': 'tok', 'who': 'Teja'})
    loc = r.headers.get('Location', '')
    v = db.execute('SELECT * FROM month_report_views ORDER BY id DESC LIMIT 1').fetchone()
    check('choosing Teja is saved with the month and time', 'who=Teja' in loc and v and v['viewer'] == 'Teja'
          and v['month_key'] == '2026-11' and v['viewed_at'], loc)
    page = client.get(loc).get_data(as_text=True)
    nb = profit_month(mod, db, '2026-11')
    check('report shows the name and the November figures', 'Opened by <b>Teja</b>' in page
          and '₹{:,.0f}'.format(nb['total_income']) in page and '₹{:,.0f}'.format(nb['total_expense']) in page
          and 'Paint' in page and 'Home income' in page)
    client.post('/admin/month-report?month=2026-11', data={'csrf_token': 'tok', 'who': 'Someone'})
    check('any other name is refused and not saved', db.execute('SELECT COUNT(*) AS n FROM month_report_views').fetchone()['n'] == n_v + 1
          and any('Narayana, Teja or Gopi' in m for m in flashes(client)))
    r_ = client.get('/admin/month-report?month=2026-11')
    check('opening the link again uses the person who is using the app (Teja) and saves the view',
          r_.status_code == 302 and 'who=Teja' in r_.headers['Location']
          and db.execute('SELECT COUNT(*) AS n FROM month_report_views').fetchone()['n'] == n_v + 2)

    # ---------------------------------------------------------------- page smoke tests
    section('pages render (200)')
    for url in ('/admin/payments', f'/admin/students/{A}/payment-details', f'/admin/students/{C}/payment-details',
                '/admin/payments/review', '/admin/profit-loss?month=2026-11', '/admin/delete-all-data',
                '/admin/expenditure', '/admin/expenditure?month=2026-11', '/admin/expenditure?month=2026-09',
                f'/admin/payments/edit/submission/{c_nov28}', '/admin/due-list', '/admin/month-report?month=2026-12&who=Gopi', '/admin'):
        rr = client.get(url)
        check('GET ' + url, rr.status_code == 200, rr.status_code)
    page = client.get('/admin/profit-loss?month=2026-11').get_data(as_text=True)
    check('Profit page has the note and the Review link', 'Admin can move a payment between months' in page and '/admin/payments/review' in page)
    page = client.get('/admin/delete-all-data').get_data(as_text=True)
    check('Delete All page mentions payments marked for a later month are kept',
          'marked for a later month' in re.sub(r'<[^>]+>', '', page))
    page = client.get('/admin/expenditure?month=2026-11').get_data(as_text=True)
    check('Expenditure: "Add for month" defaults to the viewed month (November)', re.search(r'value="2026-11"[^>]*selected', page) is not None)


# ================================================================ (f) AUTOMATIC = EXACTLY AS BEFORE
def state_sig(s_):
    keep = ('paid', 'balance', 'status', 'old_paid', 'due_amount', 'owed_now', 'cycle_closed', 'days_overdue')
    out = {k: s_.get(k) for k in keep}
    out['alloc'] = s_.get('alloc')
    out['counted'] = [p['id'] for p in s_.get('counted') or []]
    out['window_start'] = s_.get('window_start')
    return out


def auto_scenario():
    section('f) automatic payments (no month chosen) behave exactly as before; Due List unchanged')
    new = load_app('app_new2')
    old = load_app('app_old', overrides=os.path.join(HERE, 'baseline_old.py'))
    STATE['today'] = date(2026, 11, 20)
    db = new_db(new)
    S = {}
    S['full'] = add_student(db, 'Full', '2026-10-05', room=1)
    S['part'] = add_student(db, 'Part', '2026-10-15', room=2)
    S['none'] = add_student(db, 'Nothing', '2026-09-20', room=3)
    S['late'] = add_student(db, 'LatePay', '2026-10-01', room=4)
    S['nojoin'] = add_student(db, 'NoJoin', None, room=5)
    S['future'] = add_student(db, 'Later', '2026-12-20', room=6)
    S['day31'] = add_student(db, 'Day31', '2026-08-31', room=7)
    S['over'] = add_student(db, 'Over', '2026-10-02', room=8)
    add_pay(db, S['full'], 5000, '2026-10-05'); add_pay(db, S['full'], 5000, '2026-11-05')
    add_pay(db, S['part'], 5000, '2026-10-15'); add_pay(db, S['part'], 2000, '2026-11-16')
    add_pay(db, S['late'], 5000, '2026-10-01')
    add_pay(db, S['nojoin'], 3000, '2026-11-02')
    add_pay(db, S['future'], 1000, '2026-11-18')
    add_pay(db, S['day31'], 5000, '2026-09-30'); add_pay(db, S['day31'], 5000, '2026-10-31')
    add_pay(db, S['over'], 12000, '2026-10-02')

    def compare(label):
        a = {st['id']: state_sig(s_) for st, s_ in new.all_rent_states(db)}
        b = {st['id']: state_sig(s_) for st, s_ in old.all_rent_states(db)}
        diff = {k: (a[k], b[k]) for k in a if a[k] != b[k]}
        check(f'{label}: every student state identical (paid, balance, status, alloc, ...)', not diff, diff)
        dn, un = new.get_due_and_upcoming(db)
        do, uo = old.get_due_and_upcoming(db)
        sig = lambda L: [(x['id'], x.get('due_amount'), x.get('due_on'), x.get('days_overdue'), x.get('days_until')) for x in L]
        check(f'{label}: Due List and Tomorrow list identical', sig(dn) == sig(do) and sig(un) == sig(uo), (sig(dn), sig(do)))
        new.sync_rent(db)
        sn = new.get_stats(db)
        old.sync_rent(db)
        so = old.get_stats(db)
        check(f'{label}: dashboard cards identical', sn == so, (sn, so))
        new.sync_rent(db)

    for d in (date(2026, 11, 20), date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 15)):
        STATE['today'] = d
        compare(d.isoformat())
    # after a Delete All closing November (carried balances, payments after it kept)
    STATE['today'] = date(2026, 12, 2)
    add_pay(db, S['late'], 3000, '2026-12-01')
    add_pay(db, S['part'], 1500, '2026-12-02')
    new.do_delete_all_data(db, 'admin', None)
    for d in (date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 16), date(2027, 1, 2)):
        STATE['today'] = d
        compare('after Delete All, ' + d.isoformat())
    # closing THIS month on a day > 7 (cycle_closed branch)
    STATE['today'] = date(2027, 1, 20)
    add_pay(db, S['part'], 2500, '2027-01-16')
    new.do_delete_all_data(db, 'admin', 'this')
    add_pay(db, S['part'], 1000, '2027-01-21')
    for d in (date(2027, 1, 21), date(2027, 1, 22)):
        STATE['today'] = d
        compare('closed-this-month, ' + d.isoformat())



# ================================================================ SPEED + SYNC (load-test follow-up)
def sync_scenario():
    section('Speed + sync: read cache, no stale Profit page, /healthz')
    STATE['today'] = date(2026, 12, 3)
    mod = load_app('app_sync')
    db = new_db(mod)
    ram = add_student(db, 'Ram Charan', '2026-11-01', rent=6000)
    client = mod.app.test_client()
    login(client)

    # read cache: same read twice = one database trip; any write switches it off for the request
    calls = []
    orig = Cur.execute

    def counting(self, sql, params=None):
        calls.append(sql)
        return orig(self, sql, params)
    Cur.execute = counting
    try:
        w = mod.DBWrapper(STATE['conn'])
        a = w.execute('SELECT * FROM students ORDER BY id').fetchall()
        b = w.execute('SELECT * FROM students ORDER BY id').fetchall()
        check('Read cache: identical read in one request hits the database once', len(calls) == 1 and len(a) == len(b))
        a[0]['name'] = 'CHANGED'
        check('Read cache: changing a returned row does not change the next answer',
              w.execute('SELECT * FROM students ORDER BY id').fetchall()[0]['name'] != 'CHANGED')
        w.execute('UPDATE students SET note=%s WHERE id=%s', ('x', ram))
        n0 = len(calls)
        w.execute('SELECT * FROM students ORDER BY id').fetchall()
        w.execute('SELECT * FROM students ORDER BY id').fetchall()
        check('Read cache: after a write every read goes to the database (never stale)', len(calls) - n0 == 2)
        check('get_setting reads all settings in one go', mod.get_setting(w, 'nope', 'd') == 'd')
    finally:
        Cur.execute = orig

    # Profit page shows a just-confirmed payment immediately (the old 20-second cache could hide it)
    client.get('/admin/profit-loss?month=2026-12')
    gopi = add_student(db, 'Gopi Sync', '2026-12-01', rent=5555)
    pend = add_pay(db, gopi, 5555, '2026-12-03', status='PENDING')
    client.post('/admin/payments/%d/confirm' % pend, data={'csrf_token': 'tok', 'for_month': 'auto'})
    page = client.get('/admin/profit-loss?month=2026-12').get_data(as_text=True)
    check('Profit page shows a payment confirmed a moment ago (pages stay in sync)',
          pay(db, pend)['status'] == 'CONFIRMED' and 'Gopi Sync' in page, pay(db, pend)['status'])
    r = client.get('/healthz')
    check('/healthz answers "ok" without logging in', r.status_code == 200 and r.get_data(as_text=True) == 'ok')


# ================================================================ OWNER-FRIENDLY ADDITIONS
def owner_scenario():
    section('Owner features: who is using the app, Due List totals, room sharing, today reminder')
    import time as _t
    STATE['today'] = date(2026, 12, 3)
    mod = load_app('app_owner')
    db = new_db(mod)
    a1 = add_student(db, 'Arun', '2026-11-01', rent=6000, room=2)
    add_student(db, 'Bala', '2026-11-03', rent=6000, room=2)
    add_pay(db, a1, 2000, '2026-11-02')
    mod.sync_rent(db)
    c = mod.app.test_client()
    with c.session_transaction() as s:
        s['admin_logged_in'] = True
        s['admin_username'] = 'admin'
        s['_csrf_token'] = 'tok'
    r = c.get('/admin')
    check('Opening the admin app first asks who is using it', r.status_code == 302 and '/admin/who' in r.headers['Location'])
    page = c.get('/admin/who').get_data(as_text=True)
    check('The question shows Narayana, Teja and Gopi', all(n in page for n in ('Narayana', 'Teja', 'Gopi')))
    r = c.post('/admin/who', data={'csrf_token': 'tok', 'person': 'Gopi', 'next': '/admin/due-list'})
    check('Choosing a name opens the page that was asked for', r.status_code == 302 and r.headers['Location'].endswith('/admin/due-list'))
    check('After choosing, pages open normally', c.get('/admin').status_code == 200)
    r = c.post('/admin/who', data={'csrf_token': 'tok', 'person': 'Somebody'})
    check('Only Narayana / Teja / Gopi can be chosen', r.status_code == 302 and '/admin/who' in r.headers['Location'])
    with c.session_transaction() as s:
        s['person_seen'] = _t.time() - 31 * 60
    r = c.get('/admin/due-list')
    check('After 30 minutes away the app asks again', r.status_code == 302 and '/admin/who' in r.headers['Location'])
    c.post('/admin/who', data={'csrf_token': 'tok', 'person': 'Gopi', 'next': '/admin'})

    # Due List: this month rent + old balance = total to collect; Edit button; no "Already paid"
    page = c.get('/admin/due-list').get_data(as_text=True)
    check('Due List shows This month rent, Old balance and Total to collect',
          'This month rent' in page and 'Old balance' in page and 'Total to collect' in page)
    check('Due List has an Edit student button (back to the Due List)', 'from=due' in page and 'Edit student' in page)
    check('Due List has no "Already paid" button any more', 'Already paid' not in page)
    due, _up = mod.get_due_and_upcoming(db)
    ok = all(abs(s_['due_total'] - (s_['due_this'] + s_['due_old'])) < 0.01 for s_ in due)
    ok2 = all(abs(s_['due_total'] - s_['due_amount']) < 0.01 for s_ in due if not s_.get('old_only'))
    check('Total to collect = this month rent + old balance (and equals the amount due)', ok and ok2 and due,
          [(s_['name'], s_['due_this'], s_['due_old'], s_['due_total'], s_['due_amount']) for s_ in due])
    arun = [s_ for s_ in due if s_['name'] == 'Arun']
    check('Arun is still on the Due List with the same amount due as before',
          arun and arun[0]['due_total'] == arun[0]['due_amount'], arun and arun[0]['due_total'])

    q = c.get('/admin/students/%d/quick' % a1).get_json()
    check('Pop-up: before any Delete All the old balance cannot be typed (it comes from unpaid months)',
          q and q['old_editable'] is False, q)
    c.post('/admin/students/%d/quick-edit' % a1, data={'csrf_token': 'tok', 'name': 'Arun', 'contact': '9876543210',
                                                     'monthly_rent': '6000', 'old_balance': '777'})
    check('...and a typed old balance is ignored there', student(db, a1)['last_carry'] == 0 and student(db, a1)['total_rent'] == 6000)

    # Room sharing
    r = c.post('/admin/rooms/sharing', data={'csrf_token': 'tok', 'hostel': 'Old Hostel', 'room_number': '2', 'sharing': '5'})
    n = db.execute("SELECT COUNT(*) AS n FROM students WHERE hostel='Old Hostel' AND room_number=2 AND sharing=5").fetchone()['n']
    check('Room sharing 4 -> 5 changes every student in the room', r.status_code == 302 and n == 2)
    c.post('/admin/rooms/sharing', data={'csrf_token': 'tok', 'hostel': 'Old Hostel', 'room_number': '2', 'sharing': '1'})
    n = db.execute("SELECT COUNT(*) AS n FROM students WHERE hostel='Old Hostel' AND room_number=2 AND sharing=5").fetchone()['n']
    check('Room sharing cannot go below the students living there (2 students, 1 sharing refused)', n == 2)
    page = c.get('/admin').get_data(as_text=True)
    check('Dashboard rooms have a Room sharing box', 'Room sharing' in page and '/admin/rooms/sharing' in page)

    # Who did what
    rows = [dict(x) for x in db.execute('SELECT person, action FROM admin_activity ORDER BY id').fetchall()]
    check('The sharing change is saved with the name Gopi',
          any(x['person'] == 'Gopi' and '4 sharing to 5 sharing' in x['action'] for x in rows), rows)
    check('A refused change (error) is not written as done', not any('cannot be 1 sharing' in x['action'] for x in rows))
    page = c.get('/admin/activity').get_data(as_text=True)
    check('"Who did what" page lists the change with the name', 'Gopi' in page and 'sharing' in page)
    r = c.post('/admin/students/%d/record-payment' % a1, data={'csrf_token': 'tok', 'amount': '1000', 'payment_date': '2026-12-03',
                                                            'payment_mode': 'Cash', 'cash_amount': '1000', 'for_month': 'auto'})
    pr = db.execute('SELECT confirmed_by FROM payment_submissions WHERE student_id=%s ORDER BY id DESC', (a1,)).fetchone()
    check('A payment recorded by Gopi is saved as confirmed by Gopi', pr and pr['confirmed_by'] == 'Gopi', pr and dict(pr))

    # Today's money reminder
    page = c.get('/admin').get_data(as_text=True)
    check('Dashboard reminds to add today\'s money (4 not added yet)', '4 not added yet' in page)
    db.execute("INSERT INTO expenses (category, item, qty, price, total, expense_date, created_at) VALUES ('Hostel','Milk',1,250,250,'2026-12-03','x')")
    db.execute("INSERT INTO canteen_income (amount, income_date, note, created_at) VALUES (900,'2026-12-03','','x')")
    db.commit()
    page = c.get('/admin').get_data(as_text=True)
    check('Reminder shows what was added today (Hostel spending 250, Canteen income 900)',
          '2 not added yet' in page and '₹250 added' in page and '₹900 added' in page)

    # Month report uses the chosen person instead of asking again
    r = c.get('/admin/month-report?month=2026-11')
    check('Month report opens for the chosen person without asking again',
          r.status_code == 302 and 'who=Gopi' in r.headers['Location'])


# ================================================================ QUICK EDIT POP-UP
def quick_scenario():
    section('Quick edit pop-up: monthly rent, old balance, total to collect (saved with the name)')
    STATE['today'] = date(2026, 12, 3)
    mod = load_app('app_quick')
    db = new_db(mod)
    ravi = add_student(db, 'Ravi Kumar', '2026-11-01', rent=6000, room=3)
    add_pay(db, ravi, 2000, '2026-11-02')                   # November: 4,000 left unpaid
    sita = add_student(db, 'Sita Ram', '2026-11-05', rent=5000, room=4)
    add_pay(db, sita, 5000, '2026-11-05')                   # Sita paid November in full: no old balance
    mod.sync_rent(db)
    mod.do_delete_all_data(db, 'Teja', '2026-11')            # 4,000 becomes Ravi's old balance
    db.commit()
    c = mod.app.test_client()
    login(c)
    with c.session_transaction() as s_:
        s_['person'] = 'Gopi'
    a = c.get('/admin/students/%d/quick' % ravi).get_json()
    check('Pop-up data: monthly 6,000, old balance 4,000, this month 6,000, total 10,000',
          a and a['monthly'] == 6000 and a['old_left'] == 4000 and a['this_left'] == 6000 and a['total'] == 10000
          and a['old_editable'], a)
    check('Pop-up says who will save it (Gopi)', a and a['person'] == 'Gopi')
    c.post('/admin/students/%d/record-payment' % ravi, data={'csrf_token': 'tok', 'amount': '1000', 'payment_date': '2026-12-03',
                                                            'payment_mode': 'Cash', 'cash_amount': '1000', 'for_month': 'auto'})
    a = c.get('/admin/students/%d/quick' % ravi).get_json()
    check('After paying 1,000: old balance 3,000 left, total 9,000', a['old_left'] == 3000 and a['total'] == 9000, a)
    r = c.post('/admin/students/%d/quick-edit' % ravi, data={'csrf_token': 'tok', 'back': '/admin/due-list', 'name': 'Ravi Kumar',
                                                           'contact': '9876543210', 'monthly_rent': '6500', 'old_balance': '2500'})
    a = c.get('/admin/students/%d/quick' % ravi).get_json()
    st = student(db, ravi)
    check('Save goes back to the Due List', r.status_code == 302 and r.headers['Location'].endswith('/admin/due-list'))
    check('Edit: monthly 6,500 + old balance 2,500 -> total to collect 9,000 (the 1,000 paid is not counted twice)',
          a['monthly'] == 6500 and a['old_left'] == 2500 and a['this_left'] == 6500 and a['total'] == 9000, a)
    check('Stored the same way Delete All stores it (Total Rent 10,000 = 6,500 + 3,500 old incl. 1,000 paid)',
          st['total_rent'] == 10000 and st['last_carry'] == 3500 and st['old_balance'] == 3500, (st['total_rent'], st['last_carry']))
    due, _ = mod.get_due_and_upcoming(db)
    rv = [x for x in due if x['name'] == 'Ravi Kumar']
    check('Due List shows the new amounts (this month 6,500 + old 2,500 = 9,000)',
          rv and rv[0]['due_this'] == 6500 and rv[0]['due_old'] == 2500 and rv[0]['due_total'] == 9000,
          rv and (rv[0]['due_this'], rv[0]['due_old'], rv[0]['due_total']))
    r = c.post('/admin/students/%d/quick-edit' % ravi, data={'csrf_token': 'tok', 'back': '/admin/due-list', 'name': 'Ravi Kumar',
                                                           'contact': '12345', 'monthly_rent': '1', 'old_balance': '0'})
    check('Wrong phone number: nothing is changed', student(db, ravi)['total_rent'] == 10000)
    page = c.get('/admin/due-list').get_data(as_text=True)
    check('Due List: Edit opens the pop-up (no full page)', 'data-quick-edit="%d"' % ravi in page and 'quickEditModal' in page)
    check('Due List shows "Last change by Gopi"', 'Last change by <b>Gopi</b>' in page)
    page = c.get('/admin').get_data(as_text=True)
    check('Dashboard: Edit opens the same pop-up', 'data-quick-edit="%d"' % ravi in page and 'quickEditModal' in page)
    rows = [dict(x) for x in db.execute("SELECT person, action FROM admin_activity WHERE page LIKE %s", ('%quick-edit',)).fetchall()]
    check('The pop-up save is in "Who did what" with the name Gopi', any(x['person'] == 'Gopi' and 'Saved by Gopi' in x['action'] for x in rows), rows)
    # a student without an old balance from Delete All: rent can change, old balance is read-only
    a = c.get('/admin/students/%d/quick' % sita).get_json()
    c.post('/admin/students/%d/quick-edit' % sita, data={'csrf_token': 'tok', 'name': 'Sita Ram', 'contact': '9876543210',
                                                       'monthly_rent': '5200', 'old_balance': '0'})
    b = c.get('/admin/students/%d/quick' % sita).get_json()
    st = student(db, sita)
    check('Student with no old balance: rent 5,000 -> 5,200, total rent 5,200, old balance stays 0',
          a['old_left'] == 0 and b['monthly'] == 5200 and b['old_left'] == 0 and st['total_rent'] == 5200
          and st['last_carry'] == 0, (a, b))

if __name__ == '__main__':
    for fn in (main_scenario, auto_scenario, sync_scenario, owner_scenario, quick_scenario):
        try:
            fn()
        except Exception:
            traceback.print_exc()
            RESULTS.append((False, fn.__name__ + ' crashed', ''))
    failed = [r for r in RESULTS if not r[0]]
    print(f'\n{len(RESULTS) - len(failed)} passed, {len(failed)} failed')
    sys.exit(1 if failed else 0)
