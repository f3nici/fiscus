"""The budget: set aside per category, take spending off by hand, see what is left."""

from __future__ import annotations

import re
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse, Response
from sqlalchemy.orm import Session

from fiscus.clock import utcnow_naive
from fiscus.domain import recurrence
from fiscus.domain.budget_import import MORTGAGE
from fiscus.domain.forecast import MonthAhead
from fiscus.domain.uploads import MAX_BYTES, ImportError_
from fiscus.forms import FormError, iso_date, money, req_date, text
from fiscus.forms import note as note_text
from fiscus.models import Account, Budget, BudgetGroup, BudgetSpend, Category, Loan, User
from fiscus.money import fmt
from fiscus.services import (
    budget_groups,
    budgeting,
    forecasting,
    goals,
    history,
    ledger,
    loans,
    names,
)
from fiscus.services import budget_import as importer
from fiscus.services.access import get_owned, maybe_owned, owned
from fiscus.services.users import settings_for
from fiscus.web import DB, ctx, current_user, redirect, render

router = APIRouter()


@router.get('/budget')
def budget_page(
    request: Request,
    month: str = '',
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    c = ctx(request)
    today = c.clock.today()
    first = iso_date(f'{month}-01')
    if first is not None:
        start, end = budgeting.period_starting_in(db, user, first)
    else:
        start, end = budgeting.period(db, user, today)
    rows = budgeting.rows(db, user, start, end)
    budgeted = {r.category.id for r in rows if r.has_budget}
    accts = ledger.accounts(db, user)
    bal = ledger.balances(db, user, today)
    # Money that can be spent: not the tax set-aside, not a loan offset's job to
    # guess, and not what goals keep aside inside the accounts.
    spend_accts = [a for a in accts if not a.is_set_aside]
    in_goals = goals.held_outside(db, user, spend_accts, today)
    spendable = sum(bal.get(a.id, 0) for a in spend_accts) - in_goals
    loan_lines = loans.budget_lines(db, user, start, end, today)
    summary = budgeting.summary(
        rows,
        budgeting.expected_pay(db, user, start, end, today),
        loan_cents=sum(x.budget_cents for x in loan_lines),
        loan_paid_cents=sum(x.paid_cents for x in loan_lines),
    )
    # The months ahead as the forecast sees them (D91): this one and the next
    # three beside the month under way, the month shown when it is to come.
    ahead: list[MonthAhead] = []
    if accts and end >= today:
        through = recurrence.add_months(start, 3) if start <= today else start
        ahead = forecasting.months_ahead(db, c.clock, user, through, accts)
    this_ahead = next((m for m in ahead if m.start == start), None)
    cats = ledger.categories(db, user)
    # A line's entries this month sit in its Edit panel, to put a mistake right.
    spends: dict[int, list[BudgetSpend]] = {}
    for sp in budgeting.spends(db, user, start, end):
        spends.setdefault(sp.category_id, []).append(sp)
    return render(
        request,
        'budget/index.html',
        {
            'rows': rows,
            'sections': budget_groups.sections(db, user, rows),
            'groups': budget_groups.groups(db, user),
            'loan_lines': loan_lines,
            'in_goals': in_goals,
            'goal_for': goals.by_category(db, user),
            'goal_held': goals.held_on(db, user, today),
            'due': budgeting.due_checks(db, user, rows, start, today),
            # A mortgage line of its own would count the loan twice.
            'doubled': {
                r.category.id
                for r in rows
                if loan_lines and r.has_budget and MORTGAGE.search(r.category.name)
            },
            'summary': summary,
            'start': start,
            'end': end,
            'current': start <= today <= end,
            'prev': recurrence.add_months(start, -1),
            'next': recurrence.add_months(start, 1),
            'start_day': budgeting.start_day(db, user),
            'spends': spends,
            'spend_cats': [r.category for r in rows if r.has_budget and not r.category.is_income],
            'usage': ledger.spend_usage(db, user, today),
            'spend_accts': accts,
            'spend_from': ledger.spending_account(db, user, accts),
            'spent_from': budgeting.spent_from(db, user, start, end),
            'put_aside': goals.put_aside_spends(db, user),
            'spendable': spendable,
            'ahead': ahead if start <= today else [],
            'this_ahead': this_ahead,
            'to_come': start > today,
            'has_accounts': bool(accts),
            'unbudgeted': [cat for cat in cats if cat.id not in budgeted and not cat.is_transfer],
            'cycles': budgeting.CYCLES,
            'bill_cycles': budgeting.bill_cycles(db, user, start),
            'spread_pay': budgeting.spread_pay(db, user, start, end, today),
            'irregular': budgeting.irregular_pay(db, user, start, end, today),
            'kept_out': budgeting.kept_out(db, user, start, end),
            'pace': history.pace(db, user, today) if start <= today <= end else None,
        },
    )


@router.get('/budget/history')
def budget_history(
    request: Request,
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    """The last twelve budget months side by side, and each line's pace (D81)."""
    today = ctx(request).clock.today()
    return render(
        request,
        'budget/history.html',
        {
            'history': history.history(db, user, today),
            'pace': history.pace(db, user, today),
        },
    )


def _back(back: str, anchor: str = '') -> str:
    """Back to the budget page, at `anchor` so a save does not leave the person
    wherever the page's new height happens to put them. A spend can be taken
    off from the dashboard too (D84): back there, its sheet open again only
    if the spend needs putting right."""
    if back.split('#', 1)[0] == '/':
        return '/#spend' if anchor == 'spend' else '/'
    page = back.split('#', 1)[0] if back.startswith('/budget') else '/budget'
    return f'{page}#{anchor}' if anchor else page


@router.post('/budget')
def save_budget(
    request: Request,
    category_id: int = Form(0),
    new_category: str = Form(''),
    name: str = Form(''),
    amount: str = Form(...),
    cycle_months: int = Form(1),
    saved: str = Form(''),
    group_id: int = Form(-1),
    back: str = Form('/budget'),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    target = _back(back, f'line-{category_id}' if category_id else 'add-line')
    group = maybe_owned(db, BudgetGroup, group_id, user) if group_id > 0 else None
    if cycle_months not in budgeting.CYCLES:
        return redirect(target, flash='Choose how often it is spent', request=request)
    found = get_owned(db, Category, category_id, user) if category_id else None
    if found is None and not new_category.strip():
        return redirect(target, flash='Choose or name a category', request=request)
    try:
        cents = money(amount, 'Amount', allow_negative=False)
        saved_cents = money(saved, 'Saved now') if saved.strip() else None
        typed_name = text(name, 'Name', 80) if category_id and name.strip() else None
        if found is None:
            new_category = text(new_category, 'Category', 80)
    except FormError as exc:
        return redirect(target, flash=str(exc), request=request)
    # Made only once the line is valid, so a mistyped amount leaves no category.
    cat = found or ledger.category_named(db, user, new_category)
    new_name = typed_name or cat.name
    if cat.is_income:
        cycle_months = 1
    renamed = ''
    if new_name != cat.name:
        clash = ledger.move_aside(db, user, new_name, cat)
        if clash is not None:
            return redirect(target, flash=f'{clash.name} is already a budget line', request=request)
        renamed = f'{cat.name} renamed to {new_name}. '
        cat.name = new_name
    if group_id >= 0:
        budget_groups.put_in(db, user, cat, group)
    target = _back(back, f'line-{cat.id}')
    today = ctx(request).clock.today()
    total, from_bills = budgeting.set_total(
        db,
        user,
        cat,
        cents,
        today,
        use_in_forecast=False,
        cycle_months=cycle_months,
        saved_cents=saved_cents,
    )
    every = 'a month' if cycle_months == 1 else budgeting.CYCLES[cycle_months].lower()
    longer = budgeting.bill_cycles(db, user, budgeting.period(db, user, today)[0])
    if total == 0 and cycle_months == 1 and not from_bills:
        target = _back(back, 'lines')
        msg = f'Budget for {cat.name} removed'
    elif cycle_months > 1:
        msg = f'Saving up {fmt(total + from_bills)} a month for {cat.name}, spent {every}'
    elif from_bills:
        msg = (
            f'Budget for {cat.name} is {fmt(total + from_bills)} a month:'
            f' {fmt(from_bills)} of bills and {fmt(total)} on top'
        )
    else:
        msg = f'Budget for {cat.name} saved'
    if cycle_months == 1 and cat.id in longer:
        msg += (
            '. What it does not spend carries into next month, for its bills paid'
            f' {budgeting.CYCLES[longer[cat.id]].lower()}'
        )
    return redirect(target, flash=renamed + msg, request=request)


def _step(direction: str) -> int:
    return -1 if direction == 'up' else 1


@router.post('/budget/groups')
def add_group(
    request: Request,
    name: str = Form(...),
    back: str = Form('/budget'),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    try:
        clean = text(name, 'Group name', 80)
    except FormError as exc:
        return redirect(_back(back, 'add-group'), flash=str(exc), request=request)
    if names.taken(db, BudgetGroup, user, clean):
        return redirect(_back(back, 'add-group'), flash=names.message('a group'), request=request)
    group = budget_groups.add_group(db, user, clean)
    return redirect(_back(back, f'group-{group.id}'), flash=f'Group {clean} added', request=request)


@router.post('/budget/groups/fold')
def fold_groups(
    request: Request,
    collapsed: bool = Form(True),
    back: str = Form('/budget'),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    budget_groups.fold_all(db, user, collapsed)
    return redirect(_back(back, 'lines'), request=request)


@router.post('/budget/groups/{group_id}')
def rename_group(
    group_id: int,
    request: Request,
    name: str = Form(...),
    back: str = Form('/budget'),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    group = get_owned(db, BudgetGroup, group_id, user)
    try:
        clean = text(name, 'Group name', 80)
    except FormError as exc:
        return redirect(_back(back, f'group-{group.id}'), flash=str(exc), request=request)
    if names.taken(db, BudgetGroup, user, clean, besides=group):
        return redirect(
            _back(back, f'group-{group.id}'), flash=names.message('a group'), request=request
        )
    group.name = clean
    db.flush()
    return redirect(
        _back(back, f'group-{group.id}'), flash=f'Group renamed to {group.name}', request=request
    )


@router.post('/budget/groups/{group_id}/move')
def move_group(
    group_id: int,
    request: Request,
    direction: str = Form('down'),
    back: str = Form('/budget'),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    group = get_owned(db, BudgetGroup, group_id, user)
    budget_groups.move_group(db, user, group, _step(direction))
    return redirect(_back(back, f'group-{group.id}'), request=request)


@router.post('/budget/groups/{group_id}/fold')
def fold_group(
    group_id: int,
    request: Request,
    collapsed: bool = Form(True),
    back: str = Form('/budget'),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    group = get_owned(db, BudgetGroup, group_id, user)
    group.collapsed = collapsed
    db.flush()
    return redirect(_back(back, f'group-{group.id}'), request=request)


@router.post('/budget/groups/{group_id}/delete')
def delete_group(
    group_id: int,
    request: Request,
    back: str = Form('/budget'),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    group = get_owned(db, BudgetGroup, group_id, user)
    budget_groups.delete_group(db, user, group)
    return redirect(
        _back(back, 'lines'),
        flash=f'Group {group.name} removed; its lines are kept',
        request=request,
    )


@router.post('/budget/{category_id}/move')
def move_line(
    category_id: int,
    request: Request,
    direction: str = Form('down'),
    back: str = Form('/budget'),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    cat = get_owned(db, Category, category_id, user)
    budget_groups.move_line(db, user, cat, _step(direction))
    return redirect(_back(back, f'line-{cat.id}'), request=request)


@router.post('/budget/{category_id}/remove')
def remove_budget(
    category_id: int,
    request: Request,
    back: str = Form('/budget'),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    cat = get_owned(db, Category, category_id, user)
    row = db.execute(owned(Budget, user).where(Budget.category_id == cat.id)).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404)
    start, end = budgeting.period(db, user, ctx(request).clock.today())
    if budgeting.bills_by_category(db, user, start, end).get(cat.id):
        return redirect(
            _back(back, f'line-{cat.id}'),
            flash=f'{cat.name} has bills in it, so it stays in the budget.'
            ' Move or stop them on the Bills page',
            request=request,
        )
    db.delete(row)
    db.flush()
    return redirect(
        _back(back, 'lines'), flash=f'{cat.name} removed from the budget', request=request
    )


@router.post('/budget/{category_id}/saved')
def set_saved(
    category_id: int,
    request: Request,
    saved: str = Form(...),
    back: str = Form('/budget'),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    """What a saved-up line holds this budget month, typed in or lined up
    with its next bill."""
    cat = get_owned(db, Category, category_id, user)
    row = db.execute(owned(Budget, user).where(Budget.category_id == cat.id)).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404)
    target = _back(back, f'line-{cat.id}')
    today = ctx(request).clock.today()
    start, _end = budgeting.period(db, user, today)
    if not budgeting.saves_up(row, cat, budgeting.bill_cycles(db, user, start)):
        return redirect(
            target,
            flash=f'{cat.name} is spent every month, so nothing is saved up',
            request=request,
        )
    try:
        cents = money(saved, 'Saved now')
    except FormError as exc:
        return redirect(target, flash=str(exc), request=request)
    budgeting.hold(db, user, row, cents, today)
    return redirect(target, flash=f'{cat.name} now holds {fmt(cents)}', request=request)


@router.post('/budget/spend')
def add_spend(
    request: Request,
    category_id: int = Form(...),
    amount: str = Form(...),
    note: str = Form(''),
    on: str = Form(''),
    # The account it was paid from (D49): 0 for none, left out for the
    # spending account.
    account_id: int | None = Form(None),
    back: str = Form('/budget'),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    cat = get_owned(db, Category, category_id, user)
    acct = maybe_owned(db, Account, account_id, user)
    target = _back(back, 'spend')
    c = ctx(request)
    today = c.clock.today()
    try:
        cents = money(amount, 'Amount')
        if cents == 0:
            raise FormError('Enter an amount')
        when = req_date(on, 'Date') if on else today
        note = note_text(note, 'Note')
    except FormError as exc:
        return redirect(target, flash=str(exc), request=request)
    before = ledger.balances(db, user, today)
    spend = BudgetSpend(
        user_id=user.id,
        category_id=cat.id,
        date=when,
        amount_cents=cents,
        note=note,
        created_at=utcnow_naive(c.clock),
    )
    db.add(spend)
    db.flush()
    if account_id != 0:
        ledger.follow(
            db,
            c.clock,
            user,
            spend,
            account_id=acct.id if acct else None,
            day=when,
            cents=cents if cat.is_income else -cents,
            description=f'{cat.name} · {spend.note}' if spend.note else cat.name,
            category_id=cat.id,
        )
    verb = 'earned in' if cat.is_income else 'off'
    flash = f'{fmt(abs(cents))} {verb} {cat.name}{ledger.now_at(db, user, before, today)}'
    has = ledger.held(db, user, spend, today)
    if has is not None:
        flash += f'. The balance typed in for {has[0]} on {has[1].strftime("%d %b")} already has it'
    # Done: back to the line it came off, its sheet closed (D84).
    return redirect(_back(back, f'line-{cat.id}'), flash=flash, request=request)


@router.post('/budget/spend/{spend_id}')
def change_spend(
    spend_id: int,
    request: Request,
    category_id: int = Form(...),
    amount: str = Form(...),
    note: str = Form(''),
    on: str = Form(''),
    # As on the Take off form; left out, it stays where it was.
    account_id: int | None = Form(None),
    back: str = Form('/budget'),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    """Put right an entry taken off a budget (D72): the line it belongs in, or
    its amount, note, date or account. Its transaction and any goal move it
    was put aside with follow it."""
    spend = get_owned(db, BudgetSpend, spend_id, user)
    cat = get_owned(db, Category, category_id, user)
    was = get_owned(db, Category, spend.category_id, user)
    txn = ledger.linked(db, user, spend)
    if account_id is None:
        account_id = txn.account_id if txn else 0
    acct = maybe_owned(db, Account, account_id, user)
    aside = spend.id in goals.put_aside_spends(db, user)
    target = _back(back, f'line-{was.id}')
    c = ctx(request)
    today = c.clock.today()
    try:
        # A put aside is money into a goal, so it is never a refund.
        cents = money(amount, 'Amount', allow_negative=not aside)
        if cents == 0:
            raise FormError('Enter an amount')
        when = req_date(on, 'Date') if on else spend.date
        note = note_text(note, 'Note')
    except FormError as exc:
        return redirect(target, flash=str(exc), request=request)
    before = ledger.balances(db, user, today)
    spend.category_id = cat.id
    spend.amount_cents = cents
    spend.date = when
    spend.note = note
    db.flush()
    if aside:
        goals.follow_spend(db, user, spend, was, cat)
    elif account_id == 0:
        if txn is not None:
            db.delete(txn)
            db.flush()
    else:
        ledger.follow(
            db,
            c.clock,
            user,
            spend,
            account_id=acct.id if acct else None,
            day=when,
            cents=cents if cat.is_income else -cents,
            description=f'{cat.name} · {spend.note}' if spend.note else cat.name,
            category_id=cat.id,
        )
    flash = (
        f'{fmt(abs(cents))} moved from {was.name} to {cat.name}'
        if cat.id != was.id
        else 'Entry saved'
    )
    flash += ledger.now_at(db, user, before, today)
    has = ledger.held(db, user, spend, today)
    if has is not None:
        flash += f'. The balance typed in for {has[0]} on {has[1].strftime("%d %b")} already has it'
    return redirect(_back(back, f'line-{cat.id}'), flash=flash, request=request)


@router.post('/budget/spend/{spend_id}/delete')
def delete_spend(
    spend_id: int,
    request: Request,
    back: str = Form('/budget'),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    row = get_owned(db, BudgetSpend, spend_id, user)
    line = f'line-{row.category_id}'
    today = ctx(request).clock.today()
    before = ledger.balances(db, user, today)
    goals.remove_spend(db, user, row)
    flash = f'Entry removed{ledger.now_at(db, user, before, today)}'
    return redirect(_back(back, line), flash=flash, request=request)


@router.post('/budget/start-day')
def save_start_day(
    request: Request,
    start_day: int = Form(...),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    if not 1 <= start_day <= 31:
        return redirect('/budget#start-day', flash='Pick a day from 1 to 31', request=request)
    settings_for(db, user).budget_start_day = start_day
    db.flush()
    return redirect(
        '/budget', flash=f'Your budget month now starts on day {start_day}', request=request
    )


# ------------------------------------------------------- spreadsheet import

STAGED = re.compile(r'^budget-(\d+)-([0-9a-f]{32})\.(xlsx|csv)$')


@router.get('/budget/template.csv')
def budget_template() -> Response:
    return PlainTextResponse(
        importer.template_csv(),
        media_type='text/csv',
        headers={'Content-Disposition': 'attachment; filename="fiscus-budget-template.csv"'},
    )


@router.post('/budget/import')
async def budget_upload(
    request: Request, file: UploadFile = File(...), user: User = Depends(current_user)
) -> Response:
    c = ctx(request)
    data = await file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        return redirect('/budget', flash='That file is larger than 10 MB', request=request)
    kind = 'xlsx' if data[:4] == b'PK\x03\x04' else 'csv'
    name = f'budget-{user.id}-{uuid.uuid4().hex}.{kind}'
    (c.settings.upload_dir / name).write_bytes(data)
    return redirect(f'/budget/import/{name}', request=request)


def _staged(request: Request, user: User, name: str) -> bytes:
    m = STAGED.match(name)
    if m is None or int(m.group(1)) != user.id:
        raise HTTPException(status_code=404)
    path = ctx(request).settings.upload_dir / name
    if not path.exists():
        raise HTTPException(status_code=404)
    return path.read_bytes()


def _has_loan(db: Session, user: User) -> bool:
    return db.execute(owned(Loan, user).limit(1)).first() is not None


@router.get('/budget/import/{name}')
def budget_preview(
    name: str,
    request: Request,
    sheet: str = '',
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    data = _staged(request, user, name)
    try:
        parsed = importer.parse(data, name, sheet or None, has_loan=_has_loan(db, user))
    except ImportError_ as exc:
        (ctx(request).settings.upload_dir / name).unlink(missing_ok=True)
        return redirect('/budget', flash=str(exc), request=request)
    cats = ledger.categories(db, user)
    by_name = {c.name.casefold(): c for c in cats}
    today = ctx(request).clock.today()
    start, end = budgeting.period(db, user, today)
    budgets = {r.category.id: r.budget_cents for r in budgeting.rows(db, user, start, end)}
    current = {
        line.index: budgets.get(by_name[line.name.casefold()].id)
        for line in parsed.lines
        if line.name.casefold() in by_name
    }
    return render(
        request,
        'budget/import.html',
        {
            'name': name,
            'parsed': parsed,
            'cats': cats,
            'current': current,
            'included': sum(line.monthly_cents or 0 for line in parsed.lines if line.include),
            'cycles': budgeting.CYCLES,
        },
    )


@router.post('/budget/import/{name}/apply')
async def budget_apply(
    name: str,
    request: Request,
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    _staged(request, user, name)
    form = await request.form()

    def f(key: str) -> str:
        v = form.get(key)
        return v.strip() if isinstance(v, str) else ''

    chosen: list[importer.Chosen] = []
    try:
        count = int(f('count') or 0)
        for i in range(min(count, 2000)):
            if f(f'include_{i}') != 'on':
                continue
            label = f(f'name_{i}') or 'Line'
            category = f(f'category_{i}')[:80] or label
            cents = money(f(f'amount_{i}'), f'{label}: amount', allow_negative=False)
            cycle = int(f(f'cycle_{i}') or 1)
            if cycle not in budgeting.CYCLES:
                raise FormError(f'{label}: choose how often it is spent')
            if cents:
                chosen.append(importer.Chosen(category, cents, cycle))
    except (FormError, ValueError) as exc:
        return redirect(f'/budget/import/{name}', flash=str(exc), request=request)
    if not chosen:
        return redirect(f'/budget/import/{name}', flash='Tick at least one line', request=request)
    mode = f('mode')
    cleared = importer.clear(db, user) if mode == 'clear' else 0
    n, total = importer.apply(
        db,
        user,
        chosen,
        ctx(request).clock.today(),
        replace=mode != 'add',
        use_in_forecast=f('use_in_forecast') == 'on',
    )
    (ctx(request).settings.upload_dir / name).unlink(missing_ok=True)
    msg = f'Imported {len(chosen)} lines into {n} budget categories, {fmt(total)} a month'
    if mode == 'clear':
        msg = f'Old budget cleared ({cleared} lines). {msg}'
    return redirect('/budget', flash=msg, request=request)
