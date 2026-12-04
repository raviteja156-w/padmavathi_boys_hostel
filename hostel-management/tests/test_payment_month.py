"""Test harness for the rent rules (THE FINAL RULE: due dates from the joined date, one chosen month per payment).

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
    for fn in ('init_db', 'seed_october_deleted_students', 'migrate_record_payments', 'settle_confirmed_students', 'migrate_month_rule',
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


# ================================================================ THE FINAL RULE (month based)
def due_row(mod, db, name):
    due, up = mod.get_due_and_upcoming(db)
    d = [x for x in due if x['name'] == name]
    u = [x for x in up if x['name'] == name]
    return (d[0] if d else None), (u[0] if u else None)


def state_of(mod, db, sid):
    return mod.all_rent_states(db, [sid])[0][1]


def rule_scenario():
    section('Final rule: due dates only from the joined date, one month per payment')
    mod = load_app('app_rule')
    db = new_db(mod)
    STATE['today'] = date(2026, 12, 4)
    y = add_student(db, 'Yash', '2026-12-13', rent=6000, room=1)
    mod.sync_rent(db)
    d, u = due_row(mod, db, 'Yash')
    check('Joined 13 Dec: not in the Due List on 4 Dec', d is None and u is None)
    STATE['today'] = date(2026, 12, 12)
    d, u = due_row(mod, db, 'Yash')
    check('12 Dec: in Tomorrow\'s list (first due date = joined date 13 Dec)', d is None and u and u['due_amount'] == 6000, u)
    STATE['today'] = date(2026, 12, 13)
    d, u = due_row(mod, db, 'Yash')
    s = state_of(mod, db, y)
    check('13 Dec: in the Due List for December rent ₹6,000 (due today)',
          d and d['due_amount'] == 6000 and d['days_overdue'] == 0 and s['cur_key'] == '2026-12', d and d['due_amount'])
    check('Next due date 13 Jan', s['next_due'] == date(2027, 1, 13))
    STATE['today'] = date(2026, 12, 20)
    d, _ = due_row(mod, db, 'Yash')
    check('20 Dec, still unpaid: 7 days overdue, still ₹6,000', d and d['days_overdue'] == 7 and d['due_amount'] == 6000)
    p1 = add_pay(db, y, 8000, '2026-11-30', fk='2026-12')      # date is only for reference
    mod.sync_rent(db)
    d, _ = due_row(mod, db, 'Yash')
    s = state_of(mod, db, y)
    check('₹8,000 marked for December (dated 30 Nov): December paid, off the Due List', d is None, d)
    check('The extra ₹2,000 stays in December ("₹2,000 extra in December")', s['extras'] == [('2026-12', 2000.0)], s['extras'])
    check('Student row: Paid 8,000 / Balance 0 for December',
          student(db, y)['amount_paid'] == 8000 and student(db, y)['balance'] == 0)
    STATE['today'] = date(2027, 1, 13)
    mod.sync_rent(db)
    d, _ = due_row(mod, db, 'Yash')
    check('13 Jan: January rent ₹6,000 is due (the December extra is NOT used for January)',
          d and d['due_amount'] == 6000 and d['due_this'] == 6000 and d['due_old'] == 0, d and d['due_amount'])
    check('Total Rent never changes (still 6,000)', student(db, y)['total_rent'] == 6000)
    rep = profit_detail(mod, db, '2026-12')
    lines = student_lines(rep, 'Yash')
    check('Profit / Loss: the ₹8,000 counts in December (not November, the date month)',
          sum(x['amount'] for x in lines) == 8000, lines)
    check('...and nothing of it in November', not student_lines(profit_detail(mod, db, '2026-11'), 'Yash'))

    section('Old balance: unpaid earlier month + this month = total to collect')
    STATE['today'] = date(2026, 12, 4)
    r = add_student(db, 'Ravi', '2026-11-01', rent=6000, room=2)
    add_pay(db, r, 2000, '2026-11-01', fk='2026-11')
    mod.sync_rent(db)
    d, _ = due_row(mod, db, 'Ravi')
    check('Ravi: this month rent 6,000 + old balance 4,000 (November) = 10,000',
          d and d['due_this'] == 6000 and d['due_old'] == 4000 and d['due_total'] == 10000
          and d['old_months'] == [{'label': 'November 2026', 'left': 4000.0}], d and (d['due_this'], d['due_old'], d['due_total']))
    check('Overdue counted from the oldest unpaid due date (1 Nov)', d and d['days_overdue'] == 33, d and d['days_overdue'])
    add_pay(db, r, 6000, '2026-12-02', fk='2026-12')
    mod.sync_rent(db)
    d, _ = due_row(mod, db, 'Ravi')
    check('December paid, November not: "Old balance only" 4,000', d and d['old_only'] and d['due_old'] == 4000
          and d['due_amount'] == 4000, d and (d['old_only'], d['due_old']))
    add_pay(db, r, 4000, '2026-12-04', fk='2026-11')
    mod.sync_rent(db)
    d, _ = due_row(mod, db, 'Ravi')
    check('Paying 4,000 marked for November clears the old balance', d is None)
    check('Profit: November = 2,000 + 4,000 (paid in December, counted in November)',
          sum(x['amount'] for x in student_lines(profit_detail(mod, db, '2026-11'), 'Ravi')) == 6000)

    section('Joined on the 31st: last day of shorter months')
    j = add_student(db, 'Jaya', '2026-10-31', rent=5000, room=3)
    add_pay(db, j, 5000, '2026-10-31', fk='2026-10')
    STATE['today'] = date(2026, 11, 30)
    d, _ = due_row(mod, db, 'Jaya')
    check('Joined 31 Oct: November rent due on 30 Nov', d and d['due_on'] == '2026-11-30', d and d['due_on'])
    STATE['today'] = date(2026, 12, 4)

    section('Payment month choice: default = oldest unpaid month; Last / This / Custom')
    k = add_student(db, 'Kiran', '2026-10-05', rent=5000, room=4)
    add_pay(db, k, 5000, '2026-10-05', fk='2026-10')
    s = state_of(mod, db, k)
    opt = mod.month_choices(s)
    check('Oldest unpaid month (November) is pre-selected and shown as "Last month"',
          opt['default'] == '2026-11' and opt['pick'] == 'last' and opt['this'] == '2026-12' and opt['last'] == '2026-11', opt)
    add_pay(db, k, 5000, '2026-12-01', fk='2026-11')
    add_pay(db, k, 5000, '2026-12-01', fk='2026-12')
    opt = mod.month_choices(state_of(mod, db, k))
    check('All paid up to December: next month (January) is pre-selected as a Custom month',
          opt['default'] == '2027-01' and opt['pick'] == 'custom', opt)
    ok, key, _e = mod.check_month_choice(None, None, 'custom', '2027-02')
    check('Custom month 2027-02 is accepted', ok and key == '2027-02')
    ok, key, err = mod.check_month_choice(None, None, 'auto')
    check('"Automatic" is no longer allowed: a month must be chosen', not ok and 'Choose the month' in err)
    ok, _k, _e = mod.check_month_choice(None, None, 'custom', '2035-01')
    check('A month far in the future is refused', not ok)
    mod.sync_rent(db)
    check('Every stored payment has its rent_parts = its one month', not parts_ok(db), parts_ok(db))


def forms_scenario():
    section('Forms: student submit, admin confirm / record / move / edit with Last / This / Custom month')
    mod = load_app('app_forms')
    db = new_db(mod)
    STATE['today'] = date(2026, 12, 4)
    a = add_student(db, 'Arun', '2026-11-02', rent=6000, room=1)
    add_pay(db, a, 6000, '2026-11-02', fk='2026-11')
    mod.sync_rent(db)
    c = mod.app.test_client()
    login(c, student_id=a)
    page = c.get('/add-student?record_payment=1').get_data(as_text=True)
    check('Student payment page asks Last month / This month / Custom month',
          'Last month' in page and 'This month' in page and 'Custom month' in page and 'Automatic' not in page)
    r = c.post('/payments/submit', data={'csrf_token': 'tok', 'amount_paid': '6000', 'payment_date': '2026-12-04',
                                         'payment_mode': 'Cash', 'cash_amount': '6000', 'due_month': '2026-12'})
    sub = db.execute("SELECT * FROM payment_submissions WHERE status='PENDING'").fetchone()
    check('Student submits for This month: saved PENDING with the month he chose',
          sub and sub['asked_month_key'] == '2026-12', sub and dict(sub))
    page = c.get('/admin/payments').get_data(as_text=True)
    check('Admin confirm card shows the student\'s choice and Last / This / Custom',
          'Student says' in page and 'Custom month' in page and 'Automatic' not in page)
    r = c.post('/admin/payments/%d/confirm' % sub['id'], data={'csrf_token': 'tok'})
    check('Confirm without a month is refused', pay(db, sub['id'])['status'] == 'PENDING')
    r = c.post('/admin/payments/%d/confirm' % sub['id'], data={'csrf_token': 'tok', 'for_month': '2026-12'})
    p = pay(db, sub['id'])
    check('Confirm with This month: counted in December, by Teja',
          p['status'] == 'CONFIRMED' and p['for_month_key'] == '2026-12' and p['for_month_by'] == 'Teja', p)
    r = c.post('/admin/students/%d/record-payment' % a, data={
        'csrf_token': 'tok', 'amount': '3000', 'payment_date': '2026-12-04', 'payment_mode': 'Cash',
        'for_month': 'custom', 'for_month_custom': '2027-01'})
    p2 = dict(db.execute('SELECT * FROM payment_submissions ORDER BY id DESC').fetchone())
    check('Admin records ₹3,000 for a Custom month (January 2027)', p2['for_month_key'] == '2027-01' and p2['amount'] == 3000, p2)
    s = state_of(mod, db, a)
    jan = [b for b in s['buckets'] if b['month'] == '2027-01']
    check('January shows ₹3,000 paid in advance (left ₹3,000, not due yet)',
          jan and jan[0]['paid'] == 3000 and jan[0]['left'] == 3000 and not jan[0]['is_due'], jan)
    r = c.post('/admin/payments/%d/set-month' % p2['id'], data={'csrf_token': 'tok', 'month': '2026-11'})
    check('Move to Last month (November)', pay(db, p2['id'])['for_month_key'] == '2026-11')
    s = state_of(mod, db, a)
    check('November now shows ₹3,000 extra', ('2026-11', 3000.0) in s['extras'], s['extras'])
    r = c.post('/admin/payments/%d/set-month' % p2['id'], data={'csrf_token': 'tok', 'month': 'custom', 'month_custom': '2027-01'})
    check('Move to a custom month (January 2027)', pay(db, p2['id'])['for_month_key'] == '2027-01')
    r = c.post('/admin/payments/edit/submission/%d' % p2['id'], data={
        'csrf_token': 'tok', 'amount': '2500', 'payment_date': '2026-12-03', 'payment_mode': 'Cash',
        'for_month': '2026-12'})
    p3 = pay(db, p2['id'])
    check('Edit payment: amount 2,500, month December', p3['amount'] == 2500 and p3['for_month_key'] == '2026-12', p3)
    page = c.get('/admin/students/%d/payment-details' % a).get_data(as_text=True)
    check('Student payments page shows each month and the extra',
          'December 2026' in page and 'extra in December 2026' in page and 'Back to automatic' not in page)
    page = c.get('/admin/payments/review').get_data(as_text=True)
    check('Review page opens', 'Move to' in page or 'Review' in page)


def delete_all_scenario():
    section('Delete All Data: Total Rent unchanged, unpaid kept as a tagged old balance')
    mod = load_app('app_del')
    db = new_db(mod)
    STATE['today'] = date(2026, 12, 4)
    r = add_student(db, 'Ravi', '2026-11-01', rent=6000, room=1)
    p_nov = add_pay(db, r, 2000, '2026-11-01', fk='2026-11')
    s_ = add_student(db, 'Sita', '2026-11-05', rent=5000, room=2)
    add_pay(db, s_, 5000, '2026-11-05', fk='2026-11')
    p_dec = add_pay(db, s_, 5000, '2026-11-29', fk='2026-12')      # dated November, counted in December
    mod.sync_rent(db)
    prev = mod.delete_all_preview(db, '2026-11')
    rv = [x for x in prev['carry'] if x['name'] == 'Ravi']
    check('Preview: Ravi keeps ₹4,000 old balance, rent stays 6,000',
          rv and rv[0]['owed'] == 4000 and rv[0]['new_rent'] == 6000 and 'November 2026' in rv[0]['old_label'], rv)
    check('Preview: Sita fully paid', any(x['name'] == 'Sita' for x in prev['full']))
    mod.do_delete_all_data(db, 'Teja', '2026-11')
    st = student(db, r)
    check('Total Rent is NOT changed (6,000)', st['total_rent'] == 6000, st['total_rent'])
    check('Old balance kept for November: {"2026-11": 4000}, tag 4,000',
          json.loads(st['old_dues'] or '{}') == {'2026-11': 4000.0} and st['old_balance'] == 4000, (st['old_dues'], st['old_balance']))
    check('November payments removed; Sita\'s payment counted in December kept',
          pay(db, p_nov) is None and pay(db, p_dec) is not None)
    d, _ = due_row(mod, db, 'Ravi')
    check('Due List: Ravi this month 6,000 + old 4,000 = 10,000, tag "Old balance ₹4,000 from November 2026 added"',
          d and d['due_this'] == 6000 and d['due_old'] == 4000 and d['due_total'] == 10000
          and d['old_tags'] == [{'month': '2026-11', 'label': 'November 2026', 'amount': 4000.0}], d)
    c = mod.app.test_client()
    login(c)
    page = c.get('/admin/due-list').get_data(as_text=True)
    check('Due List page shows the old balance tag', 'Old balance ₹4,000 from November 2026 added' in page)
    d2, _ = due_row(mod, db, 'Sita')
    check('Sita (December paid early) is not on the Due List', d2 is None)
    add_pay(db, r, 4000, '2026-12-04', fk='2026-11')
    mod.sync_rent(db)
    d, _ = due_row(mod, db, 'Ravi')
    check('Ravi pays 4,000 marked for November: only December 6,000 left', d and d['due_total'] == 6000 and d['due_old'] == 0, d and d['due_total'])
    check('Profit: November = 2,000 (backup) + 4,000 (paid later)',
          sum(x['amount'] for x in student_lines(profit_detail(mod, db, '2026-11'), 'Ravi')) == 6000)
    cl = mod.get_cleanups(db)
    check('The delete can be reverted', cl and cl[0]['can_revert'])
    ok, _m = mod.do_revert_cleanup(db, cl[0]['id'])
    st = student(db, r)
    check('Revert: old balance gone, November payment back, rent still 6,000',
          ok and not st['old_dues'] and st['old_balance'] == 0 and pay(db, p_nov) is not None and st['total_rent'] == 6000,
          (ok, st['old_dues'], st['old_balance']))


def migration_scenario():
    section('One-time switch to the month rule (existing data)')
    mod = load_app('app_mig')
    db = new_db(mod)
    STATE['today'] = date(2026, 12, 4)
    # Old style: Delete All closed November and ADDED 4,000 into Total Rent (6,000 + 4,000).
    o = add_student(db, 'Old Style', '2026-10-01', rent=10000, room=1)
    db.execute('UPDATE students SET last_carry=4000, old_balance=4000 WHERE id=%s', (o,))
    mod.set_setting(db, mod.CLEARED_ON_KEY, '2026-11-30')
    mod.set_setting(db, mod.CLOSED_MONTH_KEY, '2026-11')
    db.commit()
    q = add_pay(db, o, 1000, '2026-12-01')                   # no month yet
    mod.migrate_month_rule()
    mod.sync_rent(db)
    st = student(db, o)
    check('Total Rent back to the monthly rent (10,000 - 4,000 = 6,000)', st['total_rent'] == 6000, st['total_rent'])
    check('The 4,000 is kept as old balance for November', json.loads(st['old_dues']) == {'2026-11': 4000.0}, st['old_dues'])
    check('A payment without a month gets the oldest unpaid month (November old balance)',
          pay(db, q)['for_month_key'] == '2026-11', pay(db, q)['for_month_key'])
    d, _ = due_row(mod, db, 'Old Style')
    check('Old Style: December 6,000 + old 3,000 = 9,000', d and d['due_this'] == 6000 and d['due_old'] == 3000
          and d['due_total'] == 9000, d and (d['due_this'], d['due_old']))
    before = all_confirmed_total(db)
    mod.migrate_month_rule()
    check('Runs only once (second start changes nothing)', all_confirmed_total(db) == before
          and student(db, o)['total_rent'] == 6000)
    # A student who paid two months in one go (no month chosen) - fresh database, no Delete All yet.
    mod = load_app('app_mig2')
    db = new_db(mod)
    t = add_student(db, 'Two Months', '2026-10-10', rent=5000, room=2)
    add_pay(db, t, 5000, '2026-10-10')
    add_pay(db, t, 10000, '2026-11-20')
    mod.migrate_month_rule()
    mod.sync_rent(db)
    rows = [dict(x) for x in db.execute('SELECT amount, for_month_key, note FROM payment_submissions WHERE student_id=%s '
                                        'ORDER BY id', (t,)).fetchall()]
    check('A payment of two months is split: 5,000 November + 5,000 December (same total)',
          [(x['amount'], x['for_month_key']) for x in rows] == [(5000, '2026-10'), (5000, '2026-11'), (5000, '2026-12')]
          and 'Split from one payment' in rows[1]['note'], rows)
    d, _ = due_row(mod, db, 'Two Months')
    check('Two Months: nothing due (October, November, December paid)', d is None)
    check('Total money is unchanged by the split', all_confirmed_total(db) == 15000)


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
    check('Pop-up: old balance = unpaid November (4,000)', q and q['old_left'] == 4000 and q['prior_left'] == 4000, q)
    c.post('/admin/students/%d/quick-edit' % a1, data={'csrf_token': 'tok', 'name': 'Arun', 'contact': '9876543210',
                                                     'monthly_rent': '6000', 'old_balance': '777'})
    check('...it cannot be typed below the unpaid rent months (nothing saved)',
          not student(db, a1)['old_dues'] and student(db, a1)['total_rent'] == 6000)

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
                                                            'payment_mode': 'Cash', 'cash_amount': '1000', 'for_month': '2026-12'})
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
                                                            'payment_mode': 'Cash', 'cash_amount': '1000', 'for_month': '2026-11'})
    a = c.get('/admin/students/%d/quick' % ravi).get_json()
    check('After paying 1,000: old balance 3,000 left, total 9,000', a['old_left'] == 3000 and a['total'] == 9000, a)
    r = c.post('/admin/students/%d/quick-edit' % ravi, data={'csrf_token': 'tok', 'back': '/admin/due-list', 'name': 'Ravi Kumar',
                                                           'contact': '9876543210', 'monthly_rent': '6500', 'old_balance': '2500'})
    a = c.get('/admin/students/%d/quick' % ravi).get_json()
    st = student(db, ravi)
    check('Save goes back to the Due List', r.status_code == 302 and r.headers['Location'].endswith('/admin/due-list'))
    check('Edit: monthly 6,500 + old balance 2,500 -> total to collect 9,000 (the 1,000 paid is not counted twice)',
          a['monthly'] == 6500 and a['old_left'] == 2500 and a['this_left'] == 6500 and a['total'] == 9000, a)
    check('Stored: Total Rent = monthly 6,500; old balance kept for November 3,500 (2,500 left + 1,000 paid)',
          st['total_rent'] == 6500 and json.loads(st['old_dues']) == {'2026-11': 3500.0} and st['old_balance'] == 3500,
          (st['total_rent'], st['old_dues']))
    due, _ = mod.get_due_and_upcoming(db)
    rv = [x for x in due if x['name'] == 'Ravi Kumar']
    check('Due List shows the new amounts (this month 6,500 + old 2,500 = 9,000)',
          rv and rv[0]['due_this'] == 6500 and rv[0]['due_old'] == 2500 and rv[0]['due_total'] == 9000,
          rv and (rv[0]['due_this'], rv[0]['due_old'], rv[0]['due_total']))
    r = c.post('/admin/students/%d/quick-edit' % ravi, data={'csrf_token': 'tok', 'back': '/admin/due-list', 'name': 'Ravi Kumar',
                                                           'contact': '12345', 'monthly_rent': '1', 'old_balance': '0'})
    check('Wrong phone number: nothing is changed', student(db, ravi)['total_rent'] == 6500)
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
          and not st['old_dues'], (a, b))

if __name__ == '__main__':
    for fn in (rule_scenario, forms_scenario, delete_all_scenario, migration_scenario, owner_scenario, quick_scenario):
        try:
            fn()
        except Exception:
            traceback.print_exc()
            RESULTS.append((False, fn.__name__ + ' crashed', ''))
    failed = [r for r in RESULTS if not r[0]]
    print(f'\n{len(RESULTS) - len(failed)} passed, {len(failed)} failed')
    sys.exit(1 if failed else 0)
