"""Pay schedules and payslips.

A payslip records a payday of a schedule, is a payment of irregular pay
(D74), or is a one-off. Recent paydays without one are asked for; a PDF, or
several, fill in the figures. A schedule can be paused for a holiday, or
while a job is on hold, and expects nothing then (D87).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date as Date
from datetime import timedelta

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from fiscus.domain import payslip as payslip_pdf
from fiscus.domain import recurrence
from fiscus.domain.pay import (
    ASK_DAYS,
    LINK_DAYS,
    MATCH_DAYS,
    IrregularPay,
    OpenPayday,
    Pause,
    Unsure,
    match_irregular,
    match_paydays,
    overlap,
)
from fiscus.domain.tax import fy_bounds
from fiscus.domain.uploads import MAX_BYTES, ImportError_
from fiscus.forms import (
    STALE,
    FormError,
    choice,
    ends_after,
    int_or,
    iso_date,
    money,
    note,
    opt_date,
    req_date,
    stale,
    text,
)
from fiscus.models import PAY_FREQUENCIES, Account, PayPause, PaySchedule, Payslip, User
from fiscus.money import fmt, fmt_plain
from fiscus.services import ledger, names, pay, pdf_reader
from fiscus.services.access import get_owned, maybe_owned, owned
from fiscus.web import DB, ctx, current_user, redirect, render

router = APIRouter()
MAX_FILES = 40
# The payslips list shows this many a page, newest first.
SLIPS_PER_PAGE = 10
# Paydays offered for a payslip run this far ahead (a payslip often comes first).
AHEAD_DAYS = 14
# One-offs this far back can be put on irregular pay (D74): its typical month
# looks back a year.
TAKE_DAYS = 365


@dataclass
class SlipForm:
    """The payslip form's values, as strings, with where they came from."""

    date: str = ''
    source: str = ''
    gross: str = ''
    tax_withheld: str = ''
    net: str = ''
    account_id: int = 0
    # 'auto', '' for a one-off, 'schedule_id:YYYY-MM-DD' for a payday, or
    # 'pay:schedule_id' for a payment of irregular pay (D74).
    payday: str = 'auto'
    file_name: str = ''
    notes: list[str] = field(default_factory=list)
    error: str = ''
    duplicate: bool = False


def _plain(cents: int | None) -> str:
    return '' if cents is None else fmt_plain(cents)


def _options(
    db: Session, user: User, today: Date, except_slip: int | None = None
) -> list[OpenPayday]:
    # Back to the start of the financial year, so an older pay can be chosen
    # even though only the last eight weeks are asked for.
    start = min(today - timedelta(days=ASK_DAYS), fy_bounds(today)[0])
    return pay.open_paydays(db, user, start, today + timedelta(days=AHEAD_DAYS), except_slip)


def _with(options: list[OpenPayday], extra: list[OpenPayday]) -> list[OpenPayday]:
    keys = {o.key for o in options}
    out = options + [o for o in extra if o.key not in keys]
    out.sort(key=lambda o: (o.payday, o.name))
    return out


def _parse_payday(db: Session, user: User, value: str) -> tuple[PaySchedule, Date] | None:
    sid, _, day = value.partition(':')
    when = iso_date(day)
    try:
        ps = maybe_owned(db, PaySchedule, int(sid), user)
    except ValueError:
        return None
    if ps is None or when is None or not pay.is_payday(ps, when):
        return None
    return ps, when


def _parse_irregular(db: Session, user: User, value: str) -> PaySchedule | None:
    """The irregular pay a 'pay:schedule_id' value names (D74)."""
    kind, _, sid = value.partition(':')
    if kind != 'pay':
        return None
    try:
        ps = maybe_owned(db, PaySchedule, int(sid), user)
    except ValueError:
        return None
    return ps if ps is not None and pay.is_irregular(ps) else None


def _hit(found: tuple[PaySchedule, Date | None]) -> OpenPayday | IrregularPay:
    ps, day = found
    return OpenPayday(ps.id, day, ps.name) if day is not None else IrregularPay(ps.id, ps.name)


def _prefill(db: Session, user: User, value: str, today: Date) -> SlipForm | None:
    """The form for a payday still to put in, with the schedule's expected
    figures, or for a payment of irregular pay, with its employer."""
    whenever = _parse_irregular(db, user, value)
    if whenever is not None:
        last = db.execute(
            owned(Payslip, user)
            .where(Payslip.schedule_id == whenever.id, Payslip.source != '')
            .order_by(Payslip.date.desc(), Payslip.id.desc())
        ).scalar()
        return SlipForm(
            date=today.isoformat(),
            source=last.source if last else whenever.name,
            account_id=whenever.account_id or 0,
            payday=value,
        )
    found = _parse_payday(db, user, value)
    if found is None:
        return None
    ps, when = found
    net = pay.expected(db, user, ps, today).on(when)
    scaled = not ps.varies or not ps.net_cents
    return SlipForm(
        date=when.isoformat(),
        source=ps.name,
        gross=_plain(ps.gross_cents) if scaled else '',
        tax_withheld=_plain(ps.tax_withheld_cents) if scaled else '',
        net=_plain(net),
        account_id=ps.account_id or 0,
        payday=value,
        notes=['These are the expected figures. Change them to what the payslip says.'],
    )


@router.get('/pay')
def pay_page(request: Request, user: User = Depends(current_user), db: Session = DB) -> Response:
    q = request.query_params
    today = ctx(request).clock.today()
    slip = maybe_owned(db, Payslip, int_or(q.get('slip')), user)
    form: SlipForm | None = None
    if slip is not None:
        form = SlipForm(
            date=slip.date.isoformat(),
            source=slip.source,
            gross=fmt_plain(slip.gross_cents),
            tax_withheld=fmt_plain(slip.tax_withheld_cents),
            net=fmt_plain(slip.net_cents),
            account_id=slip.account_id or 0,
            payday=(
                f'{slip.schedule_id}:{slip.payday.isoformat()}'
                if slip.schedule_id and slip.payday
                else f'pay:{slip.schedule_id}'
                if slip.schedule_id
                else ''
            ),
        )
    elif q.get('payday'):
        form = _prefill(db, user, q.get('payday', ''), today)
    return _page(request, user, db, form, slip)


def _page(
    request: Request,
    user: User,
    db: Session,
    form: SlipForm | None = None,
    slip: Payslip | None = None,
) -> Response:
    c = ctx(request)
    today = c.clock.today()
    expected = pay.schedules(db, user, today)
    schedules = [e.schedule for e in expected]
    # The next payday that is not paused (D87).
    nxt = {e.schedule.id: e.next_payday(today) for e in expected}
    # What each is expected to pay next: its next payday, or irregular pay's
    # month under way, as the same month last year when it expects that (D77).
    shown = {e.schedule.id: e.on(nxt[e.schedule.id] or today) for e in expected}
    last_year = {
        e.schedule.id: e.as_last_year(nxt[e.schedule.id] or today)
        for e in expected
        if pay.seasonal(e.schedule)
    }
    by_id = {e.schedule.id: e for e in expected}
    to_put_in = pay.to_put_in(db, user, today)
    # The soonest payday across every schedule, for the page's heading.
    soonest = min(
        ((when, s.name) for s in schedules if (when := nxt[s.id]) is not None), default=None
    )
    fy_start, fy_end = fy_bounds(today)
    total = db.scalar(select(func.count()).select_from(owned(Payslip, user).subquery())) or 0
    pages = max(1, -(-total // SLIPS_PER_PAGE))
    page = min(max(int_or(request.query_params.get('page'), 1), 1), pages)
    slips = (
        db.execute(
            owned(Payslip, user)
            .order_by(Payslip.date.desc(), Payslip.id.desc())
            .offset((page - 1) * SLIPS_PER_PAGE)
            .limit(SLIPS_PER_PAGE)
        )
        .scalars()
        .all()
    )
    ytd = db.execute(
        owned(Payslip, user)
        .where(Payslip.date >= fy_start, Payslip.date <= fy_end)
        .with_only_columns(
            func.coalesce(func.sum(Payslip.gross_cents), 0),
            func.coalesce(func.sum(Payslip.tax_withheld_cents), 0),
            func.coalesce(func.sum(Payslip.net_cents), 0),
        )
    ).one()
    options = _options(db, user, today, slip.id if slip else None)
    if form is not None and form.payday not in ('', 'auto'):
        found = _parse_payday(db, user, form.payday)
        if found is not None:
            options = _with(options, [OpenPayday(found[0].id, found[1], found[0].name)])
    whenever = pay.irregular(db, user)
    paid_any = {
        ps.id: pay.averaged(db, user, ps, today) for ps in schedules if pay.is_irregular(ps)
    }
    chosen = {o.key: o.name for o in options} | {o.key: o.name for o in whenever}
    # One-offs from the last year, to put on irregular pay; those whose
    # employer names it are ticked.
    one_offs = (
        db.execute(
            owned(Payslip, user)
            .where(
                Payslip.schedule_id.is_(None),
                Payslip.date > today - timedelta(days=TAKE_DAYS),
                Payslip.date <= today,
            )
            .order_by(Payslip.date.desc(), Payslip.id.desc())
        )
        .scalars()
        .all()
        if whenever
        else []
    )
    # A pause under way, else the next to come, for each schedule (D87).
    # Pauses never overlap, so the first not over is one or the other.
    pausing: dict[int, PayPause] = {}
    for row in db.execute(owned(PayPause, user).order_by(PayPause.start_date)).scalars():
        if (row.end_date is None or row.end_date >= today) and row.schedule_id not in pausing:
            pausing[row.schedule_id] = row
    pausing_ps = maybe_owned(db, PaySchedule, int_or(request.query_params.get('pause')), user)
    changing = maybe_owned(db, PayPause, int_or(request.query_params.get('change')), user)
    if changing is not None and (pausing_ps is None or changing.schedule_id != pausing_ps.id):
        changing = None
    return render(
        request,
        'pay/index.html',
        {
            'schedules': schedules,
            'pausing': pausing,
            'pausing_ps': pausing_ps,
            'pause_rows': _pause_rows(db, user, pausing_ps, today) if pausing_ps else [],
            'changing': changing,
            'expected': shown,
            'average': {e.schedule.id: e.net_cents for e in expected},
            'last_year': last_year,
            'owed': {o.key: by_id[o.schedule_id].on(o.payday) for o in to_put_in},
            'next': nxt,
            'soonest': soonest,
            'slips': slips,
            'page': page,
            'pages': pages,
            'names': {s.id: s.name for s in schedules},
            'freqs': PAY_FREQUENCIES,
            'irregular': whenever,
            'paid_any': paid_any,
            'chosen': chosen,
            'one_offs': [(s, match_irregular(s.source, whenever) is not None) for s in one_offs],
            'accounts': ledger.accounts(db, user),
            'ytd': {'gross': ytd[0], 'tax': ytd[1], 'net': ytd[2]},
            'edit': maybe_owned(db, PaySchedule, int_or(request.query_params.get('edit')), user),
            'to_put_in': to_put_in,
            'form': form or SlipForm(date=today.isoformat()),
            'slip': slip,
            'options': options,
        },
    )


def _opt_positive(value: str, label: str) -> int | None:
    return money(value, label, allow_negative=False) if value.strip() else None


@router.post('/pay/schedules')
@router.post('/pay/schedules/{schedule_id}')
def save_schedule(
    request: Request,
    schedule_id: int | None = None,
    name: str = Form(...),
    frequency: str = Form(...),
    anchor_date: str = Form(...),
    net: str = Form(...),
    gross: str = Form(''),
    tax_withheld: str = Form(''),
    end_date: str = Form(''),
    account_id: int = Form(0),
    varies: str = Form(''),
    seasonal: str = Form(''),
    # Pay that all goes to tax or savings, kept out of the budget (D88).
    out_of_budget: str = Form(''),
    # No longer on the form (D25 hid transactions); saving from it clears any old text.
    match_text: str = Form(''),
    version: str = Form(''),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    ps = get_owned(db, PaySchedule, schedule_id, user) if schedule_id else None
    if ps is not None and stale(version, ps.version):
        return redirect(f'/pay?edit={ps.id}#schedule-sheet', flash=STALE, request=request)
    try:
        anchor = req_date(anchor_date, 'A payday')
        freq = choice(frequency, PAY_FREQUENCIES, 'Frequency')
        # Irregular pay always takes its average (D74), or the same month
        # last year (D77). Pay with paydays expecting the same month last
        # year is pay that varies.
        whenever = freq == recurrence.IRREGULAR
        by_month = seasonal == 'on'
        values = dict(
            name=text(name, 'Name', 80),
            frequency=freq,
            anchor_date=anchor,
            net_cents=money(net, 'Net pay', allow_negative=False),
            gross_cents=_opt_positive(gross, 'Gross pay'),
            tax_withheld_cents=_opt_positive(tax_withheld, 'Tax withheld'),
            end_date=ends_after(anchor, opt_date(end_date, 'End date')),
            varies=(varies == 'on' or by_month) and not whenever,
            seasonal=by_month,
            in_budget=out_of_budget != 'on',
            match_text='' if whenever else ' '.join(match_text.split())[:120],
        )
    except FormError as exc:
        return redirect('/pay', flash=str(exc), request=request)
    if names.taken(db, PaySchedule, user, str(values['name']), besides=ps):
        return redirect('/pay', flash=names.message('a pay schedule'), request=request)
    acct = maybe_owned(db, Account, account_id, user)
    flash = 'Pay schedule saved'
    if ps is None:
        ps = PaySchedule(user_id=user.id, **values)
        db.add(ps)
    else:
        was = pay.is_irregular(ps)
        for k, v in values.items():
            setattr(ps, k, v)
        if was != whenever:
            flash += _switched(db, user, ps, whenever)
    ps.account_id = acct.id if acct else None
    return redirect('/pay', flash=flash, request=request)


def _switched(db: Session, user: User, ps: PaySchedule, whenever: bool) -> str:
    """A schedule turned irregular takes its payslips as payments, whatever
    their payday; one turned back from irregular leaves its payments as
    one-offs, as they have no payday (D74)."""
    found = db.execute(owned(Payslip, user).where(Payslip.schedule_id == ps.id)).scalars().all()
    for slip in found:
        if whenever:
            slip.payday = None
        elif slip.payday is None:
            slip.schedule_id = None
    n = len(found)
    if not n:
        return ''
    if whenever:
        return (
            '. Its payslip is a payment of it now'
            if n == 1
            else f'. Its {n} payslips are payments of it now'
        )
    return '. Its payment is a one-off now' if n == 1 else f'. Its {n} payments are one-offs now'


@router.post('/pay/schedules/{schedule_id}/delete')
def delete_schedule(
    schedule_id: int,
    request: Request,
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    db.delete(get_owned(db, PaySchedule, schedule_id, user))
    return redirect('/pay', flash='Pay schedule deleted', request=request)


def _link(
    db: Session,
    user: User,
    value: str,
    when: Date,
    source: str,
    except_slip: int | None,
    taken: set[str] | None = None,
) -> tuple[PaySchedule, Date | None] | None:
    """The payday a payslip records: chosen, matched by date, or none (a
    one-off). Irregular pay has no payday: its payslip is a payment of it,
    chosen, or matched by its employer when no payday is (D74)."""
    taken = taken or set()
    if value == '':
        return None
    if value.startswith('pay:'):
        whenever = _parse_irregular(db, user, value)
        if whenever is None:
            raise FormError('That pay is not one of your pay schedules')
        return whenever, None
    if value == 'auto':
        near = [
            o
            for o in pay.open_paydays(
                db,
                user,
                when - timedelta(days=MATCH_DAYS),
                when + timedelta(days=MATCH_DAYS),
                except_slip,
            )
            if o.key not in taken
        ]
        hit = match_paydays([(when, source)], near)[0]
        if hit is None:
            named = match_irregular(source, pay.irregular(db, user))
            return (get_owned(db, PaySchedule, named.schedule_id, user), None) if named else None
        if isinstance(hit, Unsure):
            raise FormError(_unsure(hit))
        value = hit.key
    found = _parse_payday(db, user, value)
    if found is None:
        raise FormError('That payday is not one of your pay schedules')
    ps, day = found
    if abs((when - day).days) > LINK_DAYS:
        raise FormError(f'The pay date is more than {LINK_DAYS} days from that payday')
    clash = db.execute(
        owned(Payslip, user).where(Payslip.schedule_id == ps.id, Payslip.payday == day)
    ).scalar_one_or_none()
    if clash is not None and clash.id != except_slip:
        raise FormError(
            f'{ps.name} on {day.strftime("%d %b")} already has a payslip'
            f' ({clash.source or "no employer"}, net {fmt(clash.net_cents)}).'
            ' If that one is for another job, edit it and choose its pay first.'
        )
    if value in taken:
        raise FormError(f'{ps.name} on {day.strftime("%d %b")} already has a payslip')
    return ps, day


def _unsure(hit: Unsure) -> str:
    names = sorted({o.name for o in hit.choices})
    jobs = ', '.join(names[:-1]) + ' and ' + names[-1]
    every = 'all' if len(names) > 2 else 'both'
    return f'{jobs} are {every} paid around then. Choose which pay this is.'


def _fill(
    db: Session,
    user: User,
    slip: Payslip,
    form: SlipForm,
    taken: set[str] | None = None,
) -> None:
    """Validate the form into the payslip. Raises FormError."""
    when = req_date(form.date, 'Date')
    source = note(form.source, 'Employer')
    link = _link(db, user, form.payday, when, source, slip.id, taken)
    # A payment of irregular pay can leave tax and gross blank: nothing
    # withheld, and gross is net and tax (D74).
    whenever = link is not None and link[1] is None
    net = money(form.net, 'Net', allow_negative=False)
    withheld = (
        0
        if whenever and not form.tax_withheld.strip()
        else money(form.tax_withheld, 'Tax withheld', allow_negative=False)
    )
    gross = (
        net + withheld
        if whenever and not form.gross.strip()
        else money(form.gross, 'Gross', allow_negative=False)
    )
    if withheld > gross:
        raise FormError('Tax withheld is more than gross pay')
    slip.date = when
    slip.gross_cents, slip.tax_withheld_cents, slip.net_cents = gross, withheld, net
    slip.source = source
    acct = maybe_owned(db, Account, form.account_id, user)
    slip.account_id = acct.id if acct else None
    slip.schedule_id = link[0].id if link else None
    slip.payday = link[1] if link else None


def _saved_flash(slip: Payslip, today: Date, names: dict[int, str], moved: str = '') -> str:
    name = names.get(slip.schedule_id or 0, 'your pay')
    what = (
        f'Payslip saved for {name} on {slip.payday.strftime("%d %b")}'
        if slip.schedule_id and slip.payday
        else f'Payment of {name} saved'
        if slip.schedule_id
        else 'Payslip saved as a one-off'
    )
    if slip.date > today:
        return what + moved + '. It is in your forecast.'
    return what + moved


def _names(db: Session, user: User) -> dict[int, str]:
    return {s.id: s.name for s in db.execute(owned(PaySchedule, user)).scalars()}


# Pauses that ended this long ago drop off the pause sheet; they are kept, as
# averages and past budget months still read them.
PAUSES_SHOWN_DAYS = 365


def _pause_rows(db: Session, user: User, ps: PaySchedule, today: Date) -> list[PayPause]:
    """A schedule's pauses for its sheet: under way or to come first, in
    order, then those ended in the last year, latest first."""
    since = today - timedelta(days=PAUSES_SHOWN_DAYS)
    rows = (
        db.execute(
            owned(PayPause, user).where(
                PayPause.schedule_id == ps.id,
                (PayPause.end_date.is_(None)) | (PayPause.end_date >= since),
            )
        )
        .scalars()
        .all()
    )

    def order(r: PayPause) -> tuple[bool, int]:
        over = r.end_date is not None and r.end_date < today
        return over, -r.start_date.toordinal() if over else r.start_date.toordinal()

    return sorted(rows, key=order)


def _span(first: Date, last: Date | None) -> str:
    if last is None:
        return f'from {first.day} {first.strftime("%b %Y")}, until you resume it'
    if first == last:
        return f'on {first.day} {first.strftime("%b %Y")}'
    return f'from {first.day} {first.strftime("%b %Y")} to {last.day} {last.strftime("%b %Y")}'


def _pause_values(
    db: Session, user: User, ps: PaySchedule, start: str, end: str, row: PayPause | None
) -> tuple[Date, Date | None]:
    """A pause's days from its form, refused where another pause of the same
    pay has them already."""
    first = req_date(start, 'No pay from')
    last = ends_after(first, opt_date(end, 'Until'), 'Until')
    others = [
        Pause(r.start_date, r.end_date)
        for r in db.execute(owned(PayPause, user).where(PayPause.schedule_id == ps.id)).scalars()
        if row is None or r.id != row.id
    ]
    clash = overlap(others, first, last)
    if clash is not None:
        raise FormError(f'{ps.name} is already paused {_span(clash.first, clash.last)}')
    return first, last


@router.post('/pay/schedules/{schedule_id}/pauses')
def add_pause(
    schedule_id: int,
    request: Request,
    start_date: str = Form(...),
    end_date: str = Form(''),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    """Pause a pay schedule: its paydays from the first day to the last
    expect nothing (D87)."""
    ps = get_owned(db, PaySchedule, schedule_id, user)
    try:
        first, last = _pause_values(db, user, ps, start_date, end_date, None)
    except FormError as exc:
        return redirect(f'/pay?pause={ps.id}', flash=str(exc), request=request)
    db.add(PayPause(user_id=user.id, schedule_id=ps.id, start_date=first, end_date=last))
    return redirect('/pay', flash=f'{ps.name} paused {_span(first, last)}', request=request)


@router.post('/pay/pauses/{pause_id}')
def change_pause(
    pause_id: int,
    request: Request,
    start_date: str = Form(...),
    end_date: str = Form(''),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    row = get_owned(db, PayPause, pause_id, user)
    ps = get_owned(db, PaySchedule, row.schedule_id, user)
    try:
        first, last = _pause_values(db, user, ps, start_date, end_date, row)
    except FormError as exc:
        return redirect(f'/pay?pause={ps.id}&change={row.id}', flash=str(exc), request=request)
    row.start_date, row.end_date = first, last
    return redirect('/pay', flash=f'{ps.name} paused {_span(first, last)}', request=request)


@router.post('/pay/pauses/{pause_id}/resume')
def resume_pause(
    pause_id: int,
    request: Request,
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    """End a pause under way: pay is expected again from today. One that
    began today is removed."""
    row = get_owned(db, PayPause, pause_id, user)
    ps = get_owned(db, PaySchedule, row.schedule_id, user)
    today = ctx(request).clock.today()
    if not Pause(row.start_date, row.end_date).covers(today):
        return redirect('/pay', flash=f'{ps.name} is not paused today', request=request)
    if row.start_date >= today:
        db.delete(row)
    else:
        row.end_date = today - timedelta(days=1)
    return redirect('/pay', flash=f'{ps.name} resumed from today', request=request)


@router.post('/pay/pauses/{pause_id}/delete')
def delete_pause(
    pause_id: int,
    request: Request,
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    """Remove a pause: its paydays expect pay again."""
    row = get_owned(db, PayPause, pause_id, user)
    ps = get_owned(db, PaySchedule, row.schedule_id, user)
    db.delete(row)
    return redirect(f'/pay?pause={ps.id}', flash='Pause removed', request=request)


@router.post('/pay/schedules/{schedule_id}/no-pay')
def no_pay(
    schedule_id: int,
    request: Request,
    payday: str = Form(...),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    """Nothing was paid on this payday (no shifts, unpaid leave): a payslip of zero."""
    ps = get_owned(db, PaySchedule, schedule_id, user)
    try:
        day = req_date(payday, 'Payday')
        link = _link(db, user, f'{ps.id}:{day.isoformat()}', day, ps.name, None)
    except FormError as exc:
        return redirect('/pay', flash=str(exc), request=request)
    assert link is not None
    db.add(
        Payslip(
            user_id=user.id,
            date=day,
            gross_cents=0,
            tax_withheld_cents=0,
            net_cents=0,
            source=ps.name,
            schedule_id=ps.id,
            payday=day,
        )
    )
    return redirect('/pay', flash=f'{ps.name} on {day.strftime("%d %b")}: no pay', request=request)


@router.post('/pay/payments')
def take_one_offs(
    request: Request,
    schedule_id: int = Form(...),
    slip_id: list[int] = Form([]),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    """Put one-off payslips on irregular pay, as payments of it (D74)."""
    ps = get_owned(db, PaySchedule, schedule_id, user)
    found = [get_owned(db, Payslip, sid, user) for sid in slip_id]
    if not pay.is_irregular(ps):
        return redirect('/pay', flash=f'{ps.name} is not irregular pay', request=request)
    clock = ctx(request).clock
    today = clock.today()
    before = ledger.balances(db, user, today)
    taken = [s for s in found if s.schedule_id is None]
    for slip in taken:
        slip.schedule_id = ps.id
        slip.payday = None
        db.flush()
        pay.follow(db, clock, user, slip)
    n = len(taken)
    moved = ledger.now_at(db, user, before, today)
    flash = (
        f'{n} one-off{"" if n == 1 else "s"} put on {ps.name}{moved}'
        if n
        else 'Tick the one-offs to put on it'
    )
    return redirect('/pay', flash=flash, request=request)


@dataclass
class ReadRow:
    index: int
    file_name: str
    form: SlipForm
    include: bool


async def _read_files(files: list[UploadFile]) -> list[tuple[str, payslip_pdf.ReadPayslip | str]]:
    out: list[tuple[str, payslip_pdf.ReadPayslip | str]] = []
    for f in files:
        name = (f.filename or 'payslip.pdf')[:120]
        data = await f.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            out.append((name, 'That file is larger than 10 MB'))
            continue
        try:
            out.append((name, await run_in_threadpool(pdf_reader.read, data)))
        except ImportError_ as exc:
            out.append((name, str(exc)))
    return out


def _form_from(
    db: Session,
    user: User,
    name: str,
    slip: payslip_pdf.ReadPayslip,
    hit: OpenPayday | IrregularPay | Unsure | None,
) -> SlipForm:
    when = slip.pay_date or slip.period_end
    notes = slip.notes()
    duplicate = (
        when is not None
        and slip.net_cents is not None
        and db.execute(
            owned(Payslip, user).where(Payslip.date == when, Payslip.net_cents == slip.net_cents)
        ).first()
        is not None
    )
    if duplicate:
        notes.append('You already have a payslip for this date and net pay.')
    elif isinstance(hit, Unsure):
        notes.append(_unsure(hit))
    elif hit is None:
        notes.append(
            'No payday of your schedules matched, so it is a one-off unless you choose one.'
        )
    return SlipForm(
        date=when.isoformat() if when else '',
        source=slip.employer,
        gross=_plain(slip.gross_cents),
        tax_withheld=_plain(slip.tax_withheld_cents),
        net=_plain(slip.net_cents),
        payday=hit.key if isinstance(hit, OpenPayday | IrregularPay) else 'auto' if hit else '',
        file_name=name,
        notes=notes,
        duplicate=duplicate,
    )


@router.post('/payslips/read')
async def read_payslips(
    request: Request,
    file: list[UploadFile] = File(...),
    payday: str = Form(''),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    """Fill in payslips from PDFs. Nothing is saved until the person adds them."""
    if len(file) > MAX_FILES:
        return redirect(
            '/pay', flash=f'Upload up to {MAX_FILES} payslips at a time', request=request
        )
    # Writes nothing: let go of the write lock (D59) while the PDFs are read.
    db.commit()
    read = await _read_files(file)
    today = ctx(request).clock.today()
    good = [r for _n, r in read if not isinstance(r, str)]
    if len(read) == 1:
        name, result = read[0]
        if isinstance(result, str):
            return redirect('/pay', flash=result, request=request)
        # Read for a payday (or irregular pay) the person chose to put in,
        # else matched by date.
        whenever = _parse_irregular(db, user, payday) if payday else None
        context = _parse_payday(db, user, payday) if payday and whenever is None else None
        chose = (whenever, None) if whenever is not None else context
        hit: OpenPayday | IrregularPay | Unsure | None = (
            _hit(chose) if chose is not None else _match(db, user, [result])[0]
        )
        form = _form_from(db, user, name, result, hit)
        if isinstance(hit, OpenPayday | IrregularPay):
            linked = maybe_owned(db, PaySchedule, hit.schedule_id, user)
            form.account_id = (linked.account_id or 0) if linked else 0
        return _page(request, user, db, form)
    hits = iter(_match(db, user, good))
    rows: list[ReadRow] = []
    errors: list[tuple[str, str]] = []
    for name, result in read:
        if isinstance(result, str):
            errors.append((name, result))
            continue
        form = _form_from(db, user, name, result, next(hits))
        rows.append(ReadRow(len(rows), name, form, include=not form.duplicate))
    rows.sort(key=lambda r: r.form.date or '9999')
    for i, r in enumerate(rows):
        r.index = i
    return _review(request, user, db, rows, errors, today)


def _match(
    db: Session, user: User, slips: list[payslip_pdf.ReadPayslip]
) -> list[OpenPayday | IrregularPay | Unsure | None]:
    """Each payslip's payday by date, else the irregular pay its employer
    names (D74), else none."""
    dated = [(s.pay_date or s.period_end, s.employer) for s in slips]
    known = [d for d, _e in dated if d is not None]
    whenever = pay.irregular(db, user)
    if not known:
        return [match_irregular(e, whenever) for _d, e in dated]
    pad = timedelta(days=MATCH_DAYS)
    open_ = pay.open_paydays(db, user, min(known) - pad, max(known) + pad)
    hits = match_paydays([(d, e) for d, e in dated if d is not None], open_)
    it = iter(hits)
    out: list[OpenPayday | IrregularPay | Unsure | None] = []
    for d, e in dated:
        hit = next(it) if d is not None else None
        out.append(hit if hit is not None else match_irregular(e, whenever))
    return out


def _review(
    request: Request,
    user: User,
    db: Session,
    rows: list[ReadRow],
    errors: list[tuple[str, str]],
    today: Date,
    saved: str = '',
) -> Response:
    dates = [d for d in (iso_date(r.form.date) for r in rows) if d is not None]
    lo = min([*dates, today]) - timedelta(days=LINK_DAYS)
    hi = max([*dates, today]) + timedelta(days=AHEAD_DAYS)
    options = pay.open_paydays(db, user, lo, hi)
    return render(
        request,
        'pay/review.html',
        {
            'rows': rows,
            'errors': errors,
            'options': options,
            'irregular': pay.irregular(db, user),
            'accounts': ledger.accounts(db, user),
            'saved': saved,
        },
    )


@router.post('/payslips/bulk')
async def save_bulk(
    request: Request,
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    """Add the reviewed payslips that are ticked. Each is checked like a single one."""
    data = await request.form()

    def values(key: str) -> list[str]:
        return [str(v) for v in data.getlist(key)]

    dates, sources = values('date'), values('source')
    grosses, taxes, nets, paydays = (
        values('gross'),
        values('tax_withheld'),
        values('net'),
        values('payday'),
    )
    names = values('file_name')
    include = set(values('include'))
    account_id = int_or(data.get('account_id'))
    n = len(dates)
    if not all(len(v) == n for v in (sources, grosses, taxes, nets, paydays, names)):
        return redirect(
            '/pay', flash='The review form was incomplete. Upload again.', request=request
        )
    taken: set[str] = set()
    saved = had = 0
    rows: list[ReadRow] = []
    clock = ctx(request).clock
    today = clock.today()
    before = ledger.balances(db, user, today)
    for i in range(n):
        form = SlipForm(
            dates[i], sources[i], grosses[i], taxes[i], nets[i], account_id, paydays[i], names[i]
        )
        if str(i) not in include:
            continue
        slip = Payslip(user_id=user.id)
        try:
            _fill(db, user, slip, form, taken)
        except FormError as exc:
            form.error = str(exc)
            rows.append(ReadRow(len(rows), names[i], form, include=True))
            continue
        if slip.schedule_id and slip.payday:
            taken.add(f'{slip.schedule_id}:{slip.payday.isoformat()}')
        db.add(slip)
        db.flush()
        pay.follow(db, clock, user, slip)
        saved += 1
        had += ledger.held(db, user, slip, today) is not None
    msg = (
        f'{saved} payslip{"" if saved == 1 else "s"} saved{ledger.now_at(db, user, before, today)}'
    )
    if had:
        msg += (
            f'. {had} {"was" if had == 1 else "were"} already in a balance typed in on'
            ' or after its date'
        )
    if rows:
        # What was valid is saved; the rest is shown again to fix.
        return _review(request, user, db, rows, [], today, msg)
    return redirect('/pay', flash=msg, request=request)


# After /payslips/read and /payslips/bulk: those literal paths sit beside {slip_id}.
@router.post('/payslips')
@router.post('/payslips/{slip_id}')
def save_payslip(
    request: Request,
    slip_id: int | None = None,
    date: str = Form(...),
    # Blank only for a payment of irregular pay (D74).
    gross: str = Form(''),
    tax_withheld: str = Form(''),
    net: str = Form(...),
    source: str = Form(''),
    account_id: int = Form(0),
    payday: str = Form('auto'),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    existing = get_owned(db, Payslip, slip_id, user) if slip_id else None
    clock = ctx(request).clock
    today = clock.today()
    before = ledger.balances(db, user, today)
    slip = existing or Payslip(user_id=user.id)
    form = SlipForm(date, source, gross, tax_withheld, net, account_id, payday)
    try:
        _fill(db, user, slip, form)
    except FormError as exc:
        form.error = str(exc)
        return _page(request, user, db, form, existing)
    if existing is None:
        db.add(slip)
    db.flush()
    pay.follow(db, clock, user, slip)
    moved = ledger.now_at(db, user, before, today)
    has = ledger.held(db, user, slip, today)
    if has is not None:
        moved += f'. The balance typed in for {has[0]} on {has[1].strftime("%d %b")} already has it'
    flash = _saved_flash(slip, today, _names(db, user), moved)
    return redirect('/pay', flash=flash, request=request)


@router.post('/payslips/{slip_id}/delete')
def delete_payslip(
    slip_id: int,
    request: Request,
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    today = ctx(request).clock.today()
    before = ledger.balances(db, user, today)
    db.delete(get_owned(db, Payslip, slip_id, user))
    flash = f'Payslip deleted{ledger.now_at(db, user, before, today)}'
    return redirect('/pay', flash=flash, request=request)
