# Which month is a payment for? (change summary)

## What changed

**Database (`init_db`, `SCHEMA_VERSION` → `2026-12-02b`).** Four new columns on `payment_submissions`:
- `asked_month_key`: the month the student picked.
- `for_month_key`: the month the admin decided. NULL means automatic.
- `for_month_by` and `for_month_at`: who set it, and when.

Months are always stored as `YYYY-MM`.

**Ledger (`app.py`)**
- `allocate_rent_ledger()` returns `(alloc, buckets)`. `allocate_rent_months()` is now a wrapper around it, so its callers still work.
- A payment with `for_month_key` is placed first, and whole, into that month:
  - the closed month with a carried balance → `carry`
  - a month before the current rent month → `prior`
  - otherwise → `cycle`
  - a month that has no bucket gets a virtual one.
- Automatic payments then go oldest-first over the room that is left. The parts of every payment always add up to its amount.
- `rent_state()` has a new `cur_key` argument, and the date-window check now gives way to an explicit month:
  - Marked for the current rent month → counted, whatever the date.
  - Marked for a later month → not counted.
  - Marked for an earlier month → handled by date, and `adjust()` takes it out as prior / old_paid. This is unchanged.
  - In the "as of last day" view used by Delete All, a payment marked for an earlier month counts there even if its date is later.
- In the old-balance branch, the "still owed" figure uses `old_paid` only when a counted payment is marked. Otherwise it is the same as before.
- New helpers:
  - `student_dues_by_month()`
  - `month_choices()`: this rent month and last; never a future month
  - `check_month_choice()`
  - `payment_due_choice()`
  - `_delete_all_removes()`

**Delete All Data.** A payment is removed (backed up) only if its rent month is the closed month or earlier, AND it is either dated on/before the last day or marked for the closed month or earlier. So a payment dated 28 Nov but marked December is **kept**. The preview uses the same rule. Rent tags are saved before the backup, and Revert puts `for_month_key/by/at` back.

**Student form** (Record Payment opens `record_payment.html`, not `add_student.html`)
- If an earlier month is unpaid, the student must pick "Last month's due" or "This month's due".
- The amount must be no more than the chosen due. Mixed payments are refused.
- The choice is saved in `asked_month_key`. If no earlier month is unpaid, nothing changes.

**Admin**
- **Today's Payments:** a "Count this payment in" choice beside Confirm. It is pre-set to the student's choice, otherwise Automatic. A "Student says" badge appears when the student chose, and a "Paid on 28 Nov, counted in December" warning when the date's month differs. Choosing last month when the student has no earlier rent month needs a confirmation.
- **Payment details:** the same choice on "Record a payment". Each payment gets a chip (MARKED BY ADMIN or Automatic) plus "Mark as …" and "Back to automatic" buttons. These use the new `POST /admin/payments/<id>/set-month` route.
- **Edit payment:** the same choice, pre-set to the current value.
- **New page `/admin/payments/review`:** confirmed payments from the last 45 days that are counted in a month other than their date's month, or were paid in the last 5 days of last month / first 7 days of this month. Each row has one-click buttons. It is linked from the Profit page and from the month-end banner on the dashboard.
- **Profit page:** a MARKED BY ADMIN pill (PAID LATE / EARLIER are kept), plus the note "Admin can move a payment…".

**Expenditure / Income.** Both add forms have "Add for month: This month / Last month", defaulting to the month being viewed. The date picker is limited to that month, and the server checks it too. The success message ends with "Added to November 2026" and the page stays on that month. Download, Delete-month and the chart are untouched.

**New files**
- `templates/_month_choice.html`: shared choice and buttons
- `templates/payment_review.html`
- `tests/test_payment_month.py` and `tests/baseline_old.py`

## Month report page (`/admin/month-report`)
- Opening the link always asks first: **Narayana, Teja or Gopi**. The chosen name and the time are saved in the new `month_report_views` table (`SCHEMA_VERSION` → `2026-12-02c`).
- The report then shows "Opened by …" and has a Print button. It covers:
  - total income, total expenses, and both profit lines
  - an income breakdown (rent, guests, other hostel income, canteen, Home)
  - expenses by section, plus every item
  - profit by section (Hostel / Canteen / Home)
  - every rent payment, and the other income entries.
- It opens on last month by default. This Month, Last Month and a month picker are at the top.
- It is linked from the Profit page and from the month-end banner. The bottom of the page lists who opened that month's report.
- **Home money:** Home income is part of **Total income** and Home spending is part of **Total expenses**. Total income − Total expenses = "After Home money". Only "Hostel + Canteen profit" leaves Home out.

## Tests

Run `python tests/test_payment_month.py` from the `hostel-management` folder. It uses SQLite through a small `%s → ?` shim, and it runs the real `init_db()`, routes and `profit.py`. Result: **113 passed, 0 failed**. It covers (a)–(g) from the brief, plus Home income/spending in the totals and (h) the month report page. Test (f) compares the new code against the original ledger functions (`tests/baseline_old.py`) on 11 dates, including after two Delete All runs: every state, the Due List and the dashboard cards are identical.

## How to test on the live site (2 Dec 2026)

1. Deploy, then open any admin page once so the new columns are added.
2. Pick a student who owes November. Open the payments page with their mobile number and choose Record Payment. Pick "Last month's due" and enter more than the due: you should see an error. Then send a correct amount.
3. In Today's Payments you should see "Student says: last month - November 2026" with that month pre-selected. Confirm it. Profit → Last Month should show the payment with MARKED BY ADMIN, and the dashboard Total Paid should not change.
4. For a student who paid December rent with a November date: open Payment details and press "Mark as December 2026". Their Paid/Balance updates, and they leave the Due List.
5. Open Review payments from the Profit page. Each recent payment should show the month it counts in, with the buttons.
6. In Expenditure, choose "Last month" and add an item. The message should say "Added to November 2026", and it should appear only in November.
7. Delete All Data (Last month): read the preview. A payment marked December stays. Revert puts everything back.

## Notes
- An automatic overpayment made after a month ended, by a student who had already paid that month in full, is counted in that month until Delete All runs. After Delete All it counts in the new month. This is existing behaviour and is unchanged.
- If a student owes more than one earlier month, "Last month's due" shows their total. The choice is saved as the latest of those months.

## Speed and simpler screens (3 Dec 2026) - no change to any rent / payment / Delete All rule
- **Fewer database trips:** inside one page load the same read is answered from memory; any write switches that off, nothing is kept between requests. All settings come in one read. Dashboard 18 -> 11 queries, Due List 9 -> 4, Payment details 12 -> 6.
- **Profit page always current:** its 20-second memory is removed, so a just-confirmed payment shows at once.
- **`/healthz`:** returns "ok" with no database work. Point a free pinger (UptimeRobot / cron-job.org) at it every 10 minutes so Render's free plan does not sleep (a sleeping app takes 30-60 s to open).
- **Dashboard:** rooms are closed by default with "N owe" and occupancy; tap to open, search opens matching rooms, "Open all rooms" button. Phone page ~4,800 px instead of ~10,800 px.
- **Menu:** same links as before, grouped into Daily work / Money / Students & rooms / Tools & settings / Careful.
- **Load test:** `python tests/load_test.py` (offline, never touches Supabase).

## Owner-friendly changes (3 Dec 2026)
- **Who is using the app:** opening the admin app asks **Narayana / Teja / Gopi**. It asks after every login and after 30 minutes away. The sidebar shows "You are: Teja · Change".
- **Who did what:** every saved change is written to the new `admin_activity` table with that name and the time. The new page **Who did what** (`/admin/activity`) lists it and can be filtered by person. Payments confirmed or marked are saved with the person's name instead of "admin". The Month Report uses the chosen name instead of asking again. `SCHEMA_VERSION` is now `2026-12-03a`.
- **Due List:** each student shows **This month rent + Old balance = Total to collect**, and has an **Edit student** button (it comes back to the Due List). The **Already paid** button is removed. Who is on the list and the amounts due are unchanged.
- **Change room sharing:** open a room on the Dashboard, then use **Room sharing → Save** (e.g. 6 → 5). Every student in the room is updated together. It cannot go below the number of students living there, and it doesn't change anyone's rent.
- **Today's money reminder:** a Dashboard card shows Hostel spending, Hostel income, Canteen spending and Canteen income for today, each as "₹… added" or "Not added yet", with an **Add now** button.
- **Faster live site:** the `Procfile` now runs gunicorn with 8 threads (`--worker-class gthread --threads 8`). Before, the server handled one request at a time, so pages, CSS and JS waited behind each other.
- **Edit pop-up (Due List and Dashboard):** pressing **Edit** opens a small pop-up instead of the full page. It has Name, Phone, **Monthly rent**, **Old balance to collect** and **Total to collect**:
  - Total = this month still to pay + old balance. Typing a new total changes the old balance to match.
  - Saving writes Total Rent the same way Delete All does (monthly rent + old balance, counting what was already paid towards it), so a payment is never counted twice.
  - The old balance can only be typed after a Delete All has run. Money still owed for earlier unpaid months can only go down by recording a payment.
  - The pop-up shows "Saved with your name: Gopi". Each Due List card shows "Last change by Gopi • time". "More details" opens the full edit page.

## FINAL RULE (branch month-rule, 4 Dec 2026) - not merged yet

- **Due dates come only from the joined date.** Joined 13 Dec -> 1st due 13 Dec (December rent), 2nd 13 Jan (January
  rent) ... Joined on the 29th-31st -> last day of shorter months. From his due day a student is on the Due List until
  that month is fully paid (Tomorrow list the day before).
- **Every payment counts in ONE month**, chosen on every payment form (student submit, admin confirm, admin record,
  edit payment, "Move to" buttons): **Last month / This month / Custom month**. There is no "Automatic" any more.
  The oldest month not fully paid is pre-selected. The payment date is kept only for reference.
- **Profit / Loss** counts the payment in that same month.
- **More than the rent** -> the extra stays in that month ("₹2,000 extra in December"); it is not used for the next month.
- **Total Rent never changes** (always the monthly rent). Unpaid earlier months = **Old balance**.
  Due List: This month rent + Old balance = Total to collect.
- **Delete All Data** removes every payment counted in the closed month or earlier. The unpaid part is kept as the
  student's old balance for that month (new column students.old_dues) with the tag
  "Old balance ₹X from November 2026 added". Total Rent is not touched. Revert puts it all back.
  (A Delete All made before this rule can no longer be reverted; it can still be permanently deleted.)
- **One-time switch on first start** (settings key month_rule_v1):
  - an old balance that an earlier Delete All had added into Total Rent is taken back out and kept as the old balance
    for the closed month;
  - every confirmed payment without a month gets the oldest unpaid month. A payment that paid two months is split into
    two payments (same date, mode and receipt, note "Split from one payment of ...").
- Student payments page shows a month table (rent / paid / left / extra). Edit student and the quick-edit pop-up:
  "Monthly Rent" and "Old balance still to collect".
- Tests: tests/test_payment_month.py (93 checks, fake data only). tests/baseline_old.py removed (it compared against
  the old automatic rule).
