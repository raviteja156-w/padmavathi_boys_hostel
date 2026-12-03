"""Page speed / load test (runs fully offline - never touches the live database).

It builds a realistic hostel in a temporary SQLite database (about 60 students, 6 months of payments,
expenses, income and guests), then opens every admin page several times and reports, per page:
  * how long the server took (ms)
  * how many database queries it made
  * an estimate of the time on the live site, where every query is a network round trip to Supabase
    (default 40 ms each; change with --latency 60)

Usage (from the hostel-management folder):
    python tests/load_test.py               # table of all pages
    python tests/load_test.py --runs 10     # more runs per page
    python tests/load_test.py --max 1500    # exit code 1 if any page's estimate is above 1500 ms
"""
import os
import sys
import time
import random
import argparse
from datetime import date, timedelta, datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
_argv, sys.argv = sys.argv, sys.argv[:1]   # the harness reads sys.argv[1] as the app folder
import test_payment_month as H             # noqa: E402  (SQLite shim + real app loader)
sys.argv = _argv

QUERIES = [0]
_orig_exec = H.Cur.execute


def _counting_exec(self, sql, params=None):
    QUERIES[0] += 1
    return _orig_exec(self, sql, params)


H.Cur.execute = _counting_exec

TODAY = date(2026, 12, 3)
H.STATE['today'] = TODAY


def build(mod, db, n_students=60, seed=7):
    rnd = random.Random(seed)
    names = ['Ravi', 'Teja', 'Gopi', 'Sahil', 'Ajay', 'Abbas', 'Vineeth', 'Bhanu', 'Manohar', 'Akshay', 'Ram',
             'Srikanth', 'Jaswanth', 'Siddartha', 'Kiran', 'Arjun', 'Vamsi', 'Naveen', 'Harsha', 'Pavan']
    sids = []
    for i in range(n_students):
        hostel = 'Old Hostel' if i % 2 else 'New Hostel'
        join = date(2026, rnd.randint(5, 11), rnd.randint(1, 28))
        rent = rnd.choice([5000, 6000, 6500, 7000, 7500, 11000])
        sid = H.add_student(db, '%s %d' % (rnd.choice(names), i), join.isoformat(), rent=rent, hostel=hostel,
                            room=1 + (i // 2) % 11)
        sids.append(sid)
        d = join
        while d <= TODAY:                          # one payment per rent month, sometimes late or partial
            pay_day = d + timedelta(days=rnd.choice([0, 0, 1, 2, 5, -2]))
            if pay_day <= TODAY and rnd.random() > 0.08:
                amt = rent if rnd.random() > 0.15 else rent - rnd.choice([500, 1000, 1500])
                H.add_pay(db, sid, amt, pay_day.isoformat(), mode=rnd.choice(['Cash', 'UPI']))
            d = date(d.year + (d.month // 12), d.month % 12 + 1, min(d.day, 28))
    for k in range(5):                              # a few waiting for confirmation
        H.add_pay(db, sids[k], 3000, TODAY.isoformat(), status='PENDING')
    now = datetime.utcnow().isoformat()
    for m in range(6, 13):
        for j in range(25):
            day = date(2026, m, rnd.randint(1, 28 if m < 12 else 3)).isoformat()
            q, p = rnd.randint(1, 5), rnd.randint(50, 900)
            db.execute('INSERT INTO expenses (category, item, qty, price, total, expense_date, created_at) '
                       'VALUES (%s,%s,%s,%s,%s,%s,%s)', (rnd.choice(['Canteen', 'Hostel', 'Home']), 'Item %d' % j,
                                                         q, p, q * p, day, now))
        for cat in ('Hostel', 'Home'):
            db.execute('INSERT INTO other_income (category, amount, income_date, note, created_at) '
                       'VALUES (%s,%s,%s,%s,%s)', (cat, rnd.randint(1000, 5000), '2026-%02d-10' % m, '', now))
        db.execute('INSERT INTO canteen_income (amount, income_date, note, created_at) VALUES (%s,%s,%s,%s)',
                   (rnd.randint(5000, 20000), '2026-%02d-15' % m, '', now))
    db.commit()
    mod.sync_rent(db)
    return sids


def pages(sids):
    s = sids[3]
    return [
        ('Dashboard', '/admin'),
        ('Due list', '/admin/due-list'),
        ('Today\'s payments', '/admin/payments'),
        ('Review payments', '/admin/payments/review'),
        ('Month payments', '/admin/month-payments'),
        ('Payment details', '/admin/students/%d/payment-details' % s),
        ('Edit student', '/admin/students/%d/edit' % s),
        ('Expenditure', '/admin/expenditure'),
        ('Profit / Loss', '/admin/profit-loss'),
        ('Month report', '/admin/month-report?who=Teja'),
        ('Delete All Data', '/admin/delete-all-data'),
        ('Guests', '/admin/guests'),
        ('Pause bed', '/admin/pause-bed'),
        ('Vacancies', '/admin/vacancies'),
        ('Deleted students', '/admin/deleted-students'),
        ('Notes', '/admin/notes'),
        ('Students API', '/admin/api/students'),
        ('Welcome page', '/'),
        ('Student payments', '/payments'),
    ]


def run(runs=5, latency=40, students=60, quiet=False):
    mod = H.load_app('app_load')
    db = H.new_db(mod)
    sids = build(mod, db, students)
    client = mod.app.test_client()
    H.login(client)
    client.get('/admin')                       # first request of the day runs the daily sync - not counted
    rows = []
    for label, url in pages(sids):
        times, qs, status = [], [], None
        for _ in range(runs):
            import profit
            profit._CACHE['pays'] = None          # measure the uncached (worst) case
            QUERIES[0] = 0
            t0 = time.perf_counter()
            r = client.get(url)
            times.append((time.perf_counter() - t0) * 1000)
            qs.append(QUERIES[0])
            status = r.status_code
        ms = sorted(times)[len(times) // 2]
        q = max(qs)
        rows.append((label, url, status, ms, q, ms + q * latency))
    if not quiet:
        print('\n%-20s %6s %9s %8s %14s' % ('Page', 'Status', 'Server ms', 'Queries', 'Live est. ms'))
        print('-' * 62)
        for label, _url, st, ms, q, est in rows:
            flag = '  <-- slow' if est > 1500 else ''
            print('%-20s %6s %9.0f %8d %14.0f%s' % (label, st, ms, q, est, flag))
        print('\n(%d students, %d runs per page, %d ms per query assumed for the live database)'
              % (students, runs, latency))
    return rows


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--runs', type=int, default=5)
    ap.add_argument('--latency', type=int, default=40)
    ap.add_argument('--students', type=int, default=60)
    ap.add_argument('--max', type=int, default=0)
    a = ap.parse_args()
    res = run(a.runs, a.latency, a.students)
    bad = [r for r in res if r[2] >= 500 or (a.max and r[5] > a.max)]
    if bad:
        print('\nFAILED:', ', '.join('%s (%s)' % (r[0], r[2]) for r in bad))
        sys.exit(1)
