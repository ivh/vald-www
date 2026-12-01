import itertools
import math
import os
from datetime import date, datetime, time, timedelta
from pathlib import Path

from django.contrib import admin, messages
from django.contrib.admin.models import LogEntry
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.forms import ReadOnlyPasswordHashField
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.mail import send_mail
from django.db.models import (BooleanField, Count, DateField, DateTimeField, DurationField,
                              ExpressionWrapper, F, Max, Min, Q)
from django.db.models.functions import (TruncDay, TruncHour, TruncMonth, TruncWeek,
                                       TruncYear)
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.template.loader import render_to_string
from django.conf import settings
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.http import urlencode
from django import forms
from .job_runner import debug_shell_recipe
from .models import Request, User, UserEmail, UserPreferences, Linelist, Config, ConfigLinelist


def get_queue_stats():
    """What the job queue in this process is doing, not what the rows say.

    Row status can't answer this: a row left at 'processing' by a restart looks
    exactly like a running one, and the old 30-minute created_at cutoff hid long
    jobs that really were running. Only one gunicorn worker, so this process's
    queue is the whole site's.
    """
    from .backend import queue_snapshot
    running, waiting = queue_snapshot()
    in_flight = running + waiting
    max_queue_size = getattr(settings, 'VALD_MAX_QUEUE_SIZE', 10)
    return {
        'in_flight': in_flight,
        'running': running,
        'waiting': waiting,
        'max_queue_size': max_queue_size,
        'max_threads': getattr(settings, 'VALD_MAX_THREADS', 2),
        # Same test the submit gate applies, so the banner says full exactly
        # when users are being refused.
        'full': in_flight >= max_queue_size,
        'high_load': waiting > 0,
    }


# A password of '' means the same as NULL here, so every query about
# activation state has to say so. Kept as one expression rather than repeated
# lookups, which had let the "pending approval" filter and column disagree.
NO_PASSWORD = Q(password__isnull=True) | Q(password='')
PENDING_APPROVAL = Q(is_active=False) & NO_PASSWORD


@staff_member_required
def admin_help(request):
    """Operator reference for the states these admin screens expose.

    Wired into vald_web/urls.py ahead of admin.site.urls rather than into a
    ModelAdmin, since it spans models. Every number is read from settings or the
    live queryset, so the page cannot drift the way a separate wiki page would.
    """
    users = User.objects.all()
    changelist = reverse('admin:vald_user_changelist')
    account_states = [
        {
            'state': 'Pending approval',
            'is_active': False,
            'has_password': False,
            'how': 'Self-registered through the public form; no admin has acted on it yet.',
            'sees': 'Cannot log in: "awaiting approval by the VALD administrator". '
                    'A password reset request is answered as if the address were unknown, '
                    'so approval cannot be routed around.',
            'do': 'Approve and send activation email, or Reject.',
            'count': users.filter(PENDING_APPROVAL).count(),
            'query': '?pending_approval=yes',
        },
        {
            'state': 'Approved, not activated',
            'is_active': True,
            'has_password': False,
            'how': 'Approved by an admin, or had its password cleared, but the holder '
                   'has not set one yet.',
            'sees': 'Any login attempt on this address mails a fresh activation link, '
                    'whether or not a password was typed. Clicking it sets the password.',
            'do': 'Nothing - waiting on the user. Resend by having them try to log in.',
            'count': users.filter(Q(is_active=True) & NO_PASSWORD).count(),
            'query': '?is_active__exact=1&has_password=no',
        },
        {
            'state': 'Active',
            'is_active': True,
            'has_password': True,
            'how': 'Normal working account.',
            'sees': 'Logs in and submits requests.',
            'do': 'Nothing. Untick is_active to suspend, or clear the password to '
                  'force re-activation.',
            'count': users.filter(is_active=True).exclude(NO_PASSWORD).count(),
            'query': '?is_active__exact=1&has_password=yes',
        },
        {
            'state': 'Suspended',
            'is_active': False,
            'has_password': True,
            'how': 'Was working, then is_active was unticked.',
            'sees': 'Cannot log in: "account has been deactivated, contact the administrator". '
                    'Any session they already had stops working on their next click - '
                    'sessions are revalidated against this flag on every request.',
            'do': 'Tick is_active to reinstate; the old password still works. '
                  'Reject does not touch these - delete deliberately if that is the intent.',
            'count': users.filter(is_active=False).exclude(NO_PASSWORD).count(),
            'query': '?is_active__exact=0&has_password=yes',
        },
    ]
    for row in account_states:
        row['url'] = changelist + row['query']

    limits = [
        ('VALD_TOKEN_MAX_AGE_DAYS', settings.VALD_TOKEN_MAX_AGE_DAYS,
         'Lifetime of activation and password-reset links. Expired links send the '
         'user back to the login form for a new one.'),
        ('VALD_RESULT_RETENTION_DAYS', settings.VALD_RESULT_RETENTION_DAYS,
         'How long result files survive before the cleanup timer removes them. '
         'The Request row stays, and reports the results as expired.'),
        ('VALD_MAX_THREADS', settings.VALD_MAX_THREADS,
         'Jobs run in parallel, as threads inside the single gunicorn process. '
         'Everything else queues.'),
        ('VALD_MAX_QUEUE_SIZE', settings.VALD_MAX_QUEUE_SIZE,
         'Jobs in flight, running or waiting for a thread, before new '
         'submissions are refused site-wide.'),
        ('VALD_MAX_REQUESTS_PER_USER', settings.VALD_MAX_REQUESTS_PER_USER,
         'Per-user cap on queued jobs, so one user cannot fill the queue alone.'),
        ('VALD_MAX_LINES_PER_REQUEST', settings.VALD_MAX_LINES_PER_REQUEST,
         'Upper bound on the line count a single extraction may ask for.'),
        ('VALD_JOB_TIMEOUT', settings.VALD_JOB_TIMEOUT,
         'Seconds before a running Fortran job is killed and marked failed.'),
        ('VALD_SUBMIT_RATE', settings.VALD_SUBMIT_RATE,
         'Rate limit on request submission, per logged-in user.'),
        ('VALD_ADMIN_LOGIN_RATE', getattr(settings, 'VALD_ADMIN_LOGIN_RATE', '10/h'),
         'Rate limit on this admin login form, per client IP. Django does not '
         'throttle it on its own; exceeding this returns 403.'),
        ('SESSION_COOKIE_AGE', settings.SESSION_COOKIE_AGE,
         'Seconds an idle login survives. Sessions are also revalidated against '
         'the database every request, so suspending an account or changing a '
         'password ends them at once regardless of this.'),
        ('VALD_MAX_EMAIL_ATTACH_BYTES', settings.VALD_MAX_EMAIL_ATTACH_BYTES,
         'Results larger than this are not attached to the completion email; '
         'the download links in the body are the fallback.'),
        ('VALD_QUEUE_FULL_COOLDOWN', settings.VALD_QUEUE_FULL_COOLDOWN,
         'Minimum gap between "job queue full" alerts to the webmaster.'),
        ('VALD_STRANDED_RERUN_MAX', getattr(settings, 'VALD_STRANDED_RERUN_MAX', 5),
         'Requests left unfinished by a restart are re-run for their owners when '
         'the app starts, up to this many. Above it they are marked failed and '
         'the webmaster is mailed.'),
        ('VALD_STUCK_JOB_TIMEOUT_FACTOR',
         getattr(settings, 'VALD_STUCK_JOB_TIMEOUT_FACTOR', 2),
         'A request still "processing" after this many times VALD_JOB_TIMEOUT is '
         'reported to the webmaster by the daily cleanup timer.'),
        ('VALD_ADMIN_EMAIL', settings.VALD_ADMIN_EMAIL,
         'Recipient of new-registration and queue-full notifications.'),
        ('SITE_URL', settings.SITE_URL,
         'Base URL used to build activation and reset links in email. Wrong value '
         'here means links that go nowhere.'),
    ]

    # Deployment paths come from the running instance, and the unit list from
    # what is actually in the checkout, so adding a timer shows up here without
    # anyone remembering to edit this page.
    base_dir = Path(settings.BASE_DIR)
    unit_files = sorted(
        p.name for p in base_dir.iterdir()
        if p.suffix in ('.service', '.timer')
    )

    # Personal-configuration split. One GROUP BY over the junction table; the
    # alternative is 700-odd per-config queries, which is what an obvious
    # implementation would do.
    default_config = Config.objects.filter(user__isnull=True, is_default=True).first()
    default_ids = set()
    if default_config:
        default_ids = set(default_config.configlinelist_set.values_list(
            'linelist_id', flat=True))
    personal_total = Config.objects.filter(user__isnull=False).count()

    # "Behind" means missing linelists the config it was snapshotted from has, so
    # the comparison is per source: a copy of a VALD3_* variant is not behind
    # default.cfg. One GROUP BY per distinct source rather than per config -
    # there are a handful of system configs against ~700 personal ones.
    behind = 0
    for source in Config.objects.filter(user__isnull=True):
        source_ids = set(source.configlinelist_set.values_list('linelist_id', flat=True))
        if not source_ids:
            continue
        from_this_source = Q(config__snapshot_of=source)
        if default_config and source.pk == default_config.pk:
            # Rows predating snapshot_of can only have come from the default.
            from_this_source |= Q(config__snapshot_of__isnull=True)
        rows = (ConfigLinelist.objects
                .filter(from_this_source, config__user__isnull=False,
                        linelist_id__in=source_ids)
                .values('config_id').annotate(n=Count('linelist_id')))
        behind += sum(1 for row in rows if row['n'] < len(source_ids))

    # The system configs as the request forms' menu shows them. Live, so an
    # imported variant appears here without anyone editing the help page - and
    # the enabled counts are what tells an operator which .cfg went where.
    enabled_per_config = dict(
        ConfigLinelist.objects
        .filter(config__user__isnull=True, is_enabled=True)
        .values_list('config_id')
        .annotate(n=Count('id'))
    )
    system_configs = [
        {'name': c.name, 'slug': c.slug, 'is_default': c.is_default,
         'enabled': enabled_per_config.get(c.id, 0),
         'total': c.configlinelist_set.count()}
        for c in Config.objects.filter(user__isnull=True).order_by('-is_default', 'name')
    ]

    context = {
        **admin.site.each_context(request),
        'title': 'Admin help',
        'system_configs': system_configs,
        'personal_total': personal_total,
        'personal_behind': behind,
        'tracking_default': users.count() - personal_total,
        'default_linelist_count': len(default_ids),
        'account_states': account_states,
        'user_total': users.count(),
        'limits': limits,
        'token_max_age_days': settings.VALD_TOKEN_MAX_AGE_DAYS,
        'retention_days': settings.VALD_RESULT_RETENTION_DAYS,
        'queue_stats': get_queue_stats(),
        'user_changelist': changelist,
        'base_dir': base_dir,
        'unit_files': unit_files,
        'settings_module': os.environ.get('DJANGO_SETTINGS_MODULE', '(default)'),
    }
    return render(request, 'admin/vald/help.html', context)


STATS_PERIODS = ('hour', 'day', 'month', 'year')

# An hourly view over a year would be 8700 bars in 950px, i.e. sub-pixel rects
# and a template loop long enough to notice. Truncate instead, and say so.
STATS_MAX_BUCKETS = 400

# Days over the last two months is what the page is opened to see: enough to
# show a trend and the current week's shape at once. The coarser groupings still
# default to the interval one level up, where that reasoning holds.
STATS_DEFAULT_DAYS = 60

_TRUNC = {'hour': TruncHour, 'day': TruncDay,
          'month': TruncMonth, 'year': TruncYear}

# strftime for the bar's hover text and for the axis tick under it. The axis one
# is short because only every Nth tick is drawn and they must not collide.
_BUCKET_FORMATS = {
    'hour': ('%Y-%m-%d %H:%M', '%H:%M'),
    'day': ('%Y-%m-%d', '%d %b'),
    'month': ('%B %Y', '%b %y'),
    'year': ('%Y', '%Y'),
    'week': ('week of %Y-%m-%d', '%d %b'),
}

# Hour buckets are naive local datetimes; the coarser ones are plain dates. Both
# are compared against what the database hands back, so the two have to agree -
# see _bucket_key.
_HOUR = 'hour'


def _as_datetime(value):
    return value if isinstance(value, datetime) else datetime.combine(value, time.min)


def _bucket_key(value):
    """Normalise a truncated value from the database into a bucket key.

    TruncHour yields an aware datetime, the coarser Trunc* a date. Converting
    the datetime to local time first matters: the truncation already happened in
    Europe/Stockholm, but the value comes back in UTC, so comparing it raw would
    file 01:00 local under 00:00.
    """
    if isinstance(value, datetime):
        return timezone.localtime(value).replace(tzinfo=None)
    return value


def _floor_to_period(d, period):
    if period == _HOUR:
        return _as_datetime(d).replace(minute=0, second=0, microsecond=0)
    if period == 'month':
        return d.replace(day=1)
    if period == 'year':
        return date(d.year, 1, 1)
    return d


def _advance(d, period):
    """Next bucket start. Calendar arithmetic, not 30- or 365-day steps."""
    if period == _HOUR:
        return d + timedelta(hours=1)
    if period == 'month':
        return date(d.year + d.month // 12, d.month % 12 + 1, 1)
    if period == 'year':
        return date(d.year + 1, 1, 1)
    return d + timedelta(days=1)


def _bucket_starts(frm, to, period):
    """Every bucket start covering [frm, to], including the ones with no rows.

    SQL only returns buckets that have rows. Plotting those alone would put
    March next to July at the same spacing and quietly misreport the shape.

    `to` is an inclusive date, so the hourly limit is the end of that day rather
    than its midnight.
    """
    cur = _floor_to_period(frm, period)
    limit = datetime.combine(to, time.max) if period == _HOUR else to
    out = []
    while cur <= limit and len(out) < STATS_MAX_BUCKETS:
        out.append(cur)
        cur = _advance(cur, period)
    return out, cur <= limit


def _parse_date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _default_window(period, today):
    """Mostly the enclosing interval one level up: hours fill a day, months fill
    a year. Picking a grouping is nearly always asking "and over what", and this
    is the answer that needs no second click.

    Days are the exception, and the default the page itself opens on: a
    month-to-date window is a single bar on the 1st and never shows a trend, so
    they get a fixed STATS_DEFAULT_DAYS trailing window instead.
    """
    if period == _HOUR:
        return today, today
    if period == 'day':
        return today - timedelta(days=STATS_DEFAULT_DAYS - 1), today
    if period == 'month':
        return date(today.year, 1, 1), today
    earliest = Request.objects.aggregate(first=Min('created_at'))['first']
    first_year = timezone.localtime(earliest).year if earliest else today.year - 4
    return date(first_year, 1, 1), today


def _parse_stats_period(request):
    """(period, from_date, to_date) from the querystring, never raising.

    A hand-edited or stale URL must render the default window rather than a 500,
    so every unparseable part falls back independently.
    """
    period = request.GET.get('period', 'day')
    if period not in STATS_PERIODS:
        period = 'day'

    today = timezone.localdate()
    frm = _parse_date(request.GET.get('from'))
    to = _parse_date(request.GET.get('to'))
    if frm is None or to is None:
        default_from, default_to = _default_window(period, today)
        frm = frm if frm is not None else default_from
        to = to if to is not None else default_to
    if frm > to:
        frm, to = to, frm
    return period, frm, to


def _y_ticks(vmax):
    """Gridline values 0..top in a 1/2/5 step, so every label is a whole number."""
    vmax = max(1, math.ceil(vmax))
    for mag in itertools.count(0):
        for m in (1, 2, 5):
            step = m * 10 ** mag
            if vmax <= step * 5:
                top = step * math.ceil(vmax / step)
                return top, [step * i for i in range(top // step + 1)]


# Turnaround is completed_at - created_at, so it includes queue wait. Plotting it
# in raw seconds gives axis labels like 0/2000/4000; picking one unit for the
# whole chart keeps the ticks readable.
_DURATION_UNITS = ((3600, 'hours'), (60, 'minutes'), (1, 'seconds'))


def _duration_unit(vmax):
    for divisor, name in _DURATION_UNITS:
        if vmax >= divisor * 2:
            return divisor, name
    return 1, 'seconds'


def _format_duration(seconds):
    sign, seconds = ('-', -seconds) if seconds < 0 else ('', seconds)
    return sign + _format_positive_duration(seconds)


def _format_positive_duration(seconds):
    if seconds < 1:
        return f'{seconds * 1000:.0f} ms'
    if seconds < 60:
        return f'{seconds:.1f} s'
    if seconds < 3600:
        return f'{int(seconds // 60)}m {int(seconds % 60):02d}s'
    return f'{int(seconds // 3600)}h {int(seconds % 3600 // 60):02d}m'


def _percentile(values, q):
    """Nearest-rank percentile of an already-sorted list.

    statistics.quantiles needs at least two points and interpolates; these
    samples are small enough that an interpolated p90 between two runs would be
    a number no request ever took.
    """
    if not values:
        return None
    rank = max(1, math.ceil(q / 100 * len(values)))
    return values[rank - 1]


# Canvas geometry. Everything is computed here rather than in the template:
# arithmetic in template tags is where this kind of page becomes unreadable.
_SVG_W, _SVG_H = 1000, 280
_PLOT_L, _PLOT_R, _PLOT_T, _PLOT_B = 46, 8, 12, 34
_MAX_X_LABELS = 15


def _chart(buckets, values, period, tooltips):
    """Bar geometry for one series.

    `values` may hold None for a bucket with nothing to say, which is not the
    same as zero: no completed request in a month is a gap in the turnaround
    chart, whereas no request at all is a genuine zero in the count chart.
    """
    tick_fmt = _BUCKET_FORMATS[period][1]
    if period == _HOUR and buckets[0].date() != buckets[-1].date():
        # Bare clock times repeat once the window is longer than a day, and only
        # every Nth tick is drawn, so which day it is stops being inferable.
        tick_fmt = '%d %b %H'
    plot_w = _SVG_W - _PLOT_L - _PLOT_R
    plot_h = _SVG_H - _PLOT_T - _PLOT_B
    baseline = _PLOT_T + plot_h

    present = [v for v in values if v is not None]
    top, ticks = _y_ticks(max(present) if present else 0)
    step = plot_w / len(buckets)
    bar_w = min(step * 0.8, 60)
    label_every = math.ceil(len(buckets) / _MAX_X_LABELS)

    bars, labels = [], []
    for i, (bucket, value, tooltip) in enumerate(zip(buckets, values, tooltips)):
        centre = _PLOT_L + i * step + step / 2
        height = plot_h * (value or 0) / top
        bars.append({
            'x': round(centre - bar_w / 2, 2),
            'y': round(baseline - height, 2),
            'w': round(bar_w, 2),
            'h': round(height, 2),
            'value': value,
            'title': tooltip,
            'empty': not value,
        })
        if i % label_every == 0:
            labels.append({'x': round(centre, 2), 'text': bucket.strftime(tick_fmt)})

    return {
        'width': _SVG_W,
        'height': _SVG_H,
        'baseline': baseline,
        'plot_left': _PLOT_L,
        'plot_right': _SVG_W - _PLOT_R,
        'label_y': baseline + 18,
        'bars': bars,
        'x_labels': labels,
        'y_ticks': [
            {'value': v, 'y': round(baseline - plot_h * v / top, 2)}
            for v in ticks
        ],
    }


def _turnaround(qs, buckets, period):
    """Turnaround stats for the completed requests in the window.

    Only status='complete' counts. A failed request either died immediately or
    sat until VALD_JOB_TIMEOUT and was killed, and a pile of identical
    timeout-length rows would drag the median towards the timeout and describe
    nothing anyone can act on. Failures are counted on the page separately.

    The rows are pulled into Python rather than aggregated in SQL: SQLite has no
    median, and two datetime columns over one window is cheap at VALD's volume.
    If the table ever gets big enough for that to hurt, cache the whole page
    before rewriting this.
    """
    title_fmt = _BUCKET_FORMATS[period][0]
    output_field = DateTimeField() if period == _HOUR else DateField()
    rows = (qs
            .filter(status='complete', completed_at__isnull=False)
            .annotate(bucket=_TRUNC[period]('created_at', output_field=output_field))
            .values_list('bucket', 'id', 'request_type', 'created_at', 'completed_at'))

    per_bucket, slowest = {}, []
    for bucket, pk, request_type, created, completed in rows:
        bucket = _bucket_key(bucket)
        seconds = (completed - created).total_seconds()
        if seconds < 0:
            # Only reachable via a clock step or a hand-edited row. Counting it
            # would pull the median down for a request that took real time.
            continue
        per_bucket.setdefault(bucket, []).append(seconds)
        slowest.append({'pk': pk, 'type': request_type, 'seconds': seconds,
                        'when': created})

    everything = sorted(s for values in per_bucket.values() for s in values)
    if not everything:
        return None

    medians = []
    for bucket in buckets:
        values = sorted(per_bucket.get(bucket, []))
        medians.append(_percentile(values, 50) if values else None)

    divisor, unit = _duration_unit(max((m for m in medians if m is not None), default=0))
    tooltips = [
        f'{b.strftime(title_fmt)}: median {_format_duration(m)} '
        f'over {len(per_bucket.get(b, []))}'
        if m is not None else f'{b.strftime(title_fmt)}: nothing completed'
        for b, m in zip(buckets, medians)
    ]

    slowest.sort(key=lambda row: row['seconds'], reverse=True)
    for row in slowest[:10]:
        row['duration'] = _format_duration(row['seconds'])
        row['url'] = reverse('admin:vald_request_change', args=[row['pk']])

    return {
        'count': len(everything),
        'median': _format_duration(_percentile(everything, 50)),
        'p90': _format_duration(_percentile(everything, 90)),
        'worst': _format_duration(everything[-1]),
        'unit': unit,
        'chart': _chart(buckets, [None if m is None else m / divisor for m in medians],
                        period, tooltips),
        'slowest': slowest[:10],
    }


@staff_member_required
def admin_stats(request):
    """Request activity over time, plus who is generating it.

    Wired into vald_web/urls.py next to admin_help for the same reason: it is a
    report over Request, User and time rather than a view of one model, and the
    period lives in the querystring so a particular window can be linked to.
    """
    period, frm, to = _parse_stats_period(request)
    buckets, truncated = _bucket_starts(frm, to, period)

    # The window comes from the buckets rather than the other way round, so that
    # a period flooring to the start of its month, or a range cut short by
    # STATS_MAX_BUCKETS, moves the totals and the leaderboard with the bars
    # instead of leaving them describing a wider span than the chart shows.
    start = timezone.make_aware(_as_datetime(buckets[0]))
    end = timezone.make_aware(_as_datetime(_advance(buckets[-1], period)))
    frm = start.date()
    to = (end - timedelta(seconds=1)).date()
    qs = Request.objects.filter(created_at__gte=start, created_at__lt=end)

    # Hour truncation has to stay a datetime; the coarser ones become dates,
    # which is what buckets holds. Either way the truncation happens in the
    # active timezone, so a request at 00:30 Stockholm counts as that Stockholm
    # hour and day rather than the previous UTC one.
    output_field = DateTimeField() if period == _HOUR else DateField()
    rows = (qs
            .annotate(bucket=_TRUNC[period]('created_at', output_field=output_field))
            .values('bucket')
            .annotate(n=Count('id')))
    by_bucket = {_bucket_key(row['bucket']): row['n'] for row in rows}
    counts = [by_bucket.get(b, 0) for b in buckets]

    # Carry the window into the changelist links. str() of an aware datetime is
    # the same form Django's own DateFieldListFilter emits, so the filter sidebar
    # shows the range as selected instead of ignoring it.
    request_changelist = reverse('admin:vald_request_changelist')
    period_filter = {'created_at__gte': str(start), 'created_at__lt': str(end)}

    def changelist(**extra):
        return f'{request_changelist}?{urlencode({**period_filter, **extra})}'

    leaders = []
    for row in (qs.values('user_id', 'user__name')
                  .annotate(n=Count('id'))
                  .order_by('-n', 'user__name')[:20]):
        leaders.append({
            'name': row['user__name'] or 'Unknown',
            'count': row['n'],
            # Request.user is nullable. An empty user__id__exact makes the
            # changelist bail out to ?e=1, so the orphan row gets no links.
            'user_url': (reverse('admin:vald_user_change', args=[row['user_id']])
                         if row['user_id'] else None),
            'requests_url': (changelist(user__id__exact=row['user_id'])
                             if row['user_id'] else None),
        })

    by_type = [
        {'type': row['request_type'],
         'count': row['n'],
         'url': changelist(request_type=row['request_type'])}
        for row in qs.values('request_type').annotate(n=Count('id')).order_by('-n')
    ]

    counts_by_status = {
        row['status']: row['n']
        for row in qs.values('status').annotate(n=Count('id'))
    }
    busiest = max(zip(counts, buckets), default=(0, None))

    turnaround = _turnaround(qs, buckets, period)

    context = {
        **admin.site.each_context(request),
        'title': 'Request statistics',
        'period': period,
        'periods': STATS_PERIODS,
        'date_from': frm.isoformat(),
        'date_to': to.isoformat(),
        'truncated': truncated,
        'max_buckets': STATS_MAX_BUCKETS,
        'chart': (_chart(buckets, counts, period,
                         [f'{b.strftime(_BUCKET_FORMATS[period][0])}: {n}'
                          for b, n in zip(buckets, counts)])
                  if buckets else None),
        'turnaround': turnaround,
        'leaders': leaders,
        'by_type': by_type,
        'total': sum(counts_by_status.values()),
        'user_count': qs.values('user_id').distinct().count(),
        'complete_count': counts_by_status.get('complete', 0),
        'failed_count': counts_by_status.get('failed', 0),
        'busiest_count': busiest[0],
        'busiest_label': (busiest[1].strftime(_BUCKET_FORMATS[period][0])
                          if busiest[1] and busiest[0] else None),
        'all_requests_url': changelist(),
        'help_url': reverse('admin_help'),
    }
    return render(request, 'admin/vald/stats.html', context)


# Trailing windows, in days, that "active" is reported over. Active means
# submitted a request: nothing records a login, and a login without a request
# is not use of VALD anyway.
ACTIVE_WINDOWS = (7, 30, 90)

# Under these second-level labels a domain names a sector, not an institution:
# ox.ac.uk is Oxford, ac.uk is every university in the UK.
_SECTOR_LABELS = {'ac', 'edu', 'co', 'com', 'org', 'gov', 'net', 'res', 'sci', 'nic'}


def _institution(domain):
    labels = domain.lower().rstrip('.').split('.')
    keep = 3 if (len(labels) >= 3 and labels[-2] in _SECTOR_LABELS
                 and len(labels[-1]) == 2) else 2
    return '.'.join(labels[-keep:])


def _format_wait(seconds):
    if seconds is None:
        return '-'
    if seconds < 2 * 86400:
        return _format_positive_duration(seconds)
    return f'{seconds / 86400:.1f} days'


def _stacked_chart(buckets, series, period):
    """Bar geometry for several series stacked per bucket, bottom first.

    `series` is a list of (label, css_class, values). Same canvas as _chart, so
    the two pages' charts line up when flicked between.
    """
    title_fmt, tick_fmt = _BUCKET_FORMATS[period]
    plot_w = _SVG_W - _PLOT_L - _PLOT_R
    plot_h = _SVG_H - _PLOT_T - _PLOT_B
    baseline = _PLOT_T + plot_h

    totals = [sum(column) for column in zip(*(values for _, _, values in series))]
    top, ticks = _y_ticks(max(totals, default=0))
    step = plot_w / len(buckets)
    bar_w = min(step * 0.8, 60)
    label_every = math.ceil(len(buckets) / _MAX_X_LABELS)

    bars, labels = [], []
    for i, bucket in enumerate(buckets):
        centre = _PLOT_L + i * step + step / 2
        y = baseline
        segments = []
        for _, css, values in series:
            if not values[i]:
                continue
            height = plot_h * values[i] / top
            y -= height
            segments.append({'y': round(y, 2), 'h': round(height, 2), 'css': css})
        parts = ', '.join(f'{values[i]} {label}' for label, _, values in series)
        bars.append({
            'x': round(centre - bar_w / 2, 2),
            'w': round(bar_w, 2),
            'segments': segments,
            'title': f'{bucket.strftime(title_fmt)}: {parts}' if totals[i]
                     else f'{bucket.strftime(title_fmt)}: none',
        })
        if i % label_every == 0:
            labels.append({'x': round(centre, 2), 'text': bucket.strftime(tick_fmt)})

    return {
        'width': _SVG_W,
        'height': _SVG_H,
        'baseline': baseline,
        'plot_left': _PLOT_L,
        'plot_right': _SVG_W - _PLOT_R,
        'plot_top': _PLOT_T,
        'plot_height': plot_h,
        'label_y': baseline + 18,
        'bars': bars,
        'x_labels': labels,
        'legend': [{'label': label, 'css': css, 'total': sum(values)}
                   for label, css, values in series],
        'y_ticks': [
            {'value': v, 'y': round(baseline - plot_h * v / top, 2)}
            for v in ticks
        ],
    }


def _weekly(rows, buckets):
    """{bucket: n} from (aware-or-date bucket, n) rows, as a list over buckets."""
    by_bucket = {}
    for bucket, n in rows:
        key = _bucket_key(bucket)
        by_bucket[key] = by_bucket.get(key, 0) + n
    return [by_bucket.get(b, 0) for b in buckets]


def _cohort_row(label, qs, activity, now, changelist_url):
    pks = set(qs.values_list('pk', flat=True))
    accounts = len(pks)
    mine = [a for pk, a in activity.items() if pk in pks]

    def share(n):
        return {'n': n, 'pct': f'{100 * n / accounts:.1f}%' if accounts else '-'}

    return {
        'label': label,
        'accounts': accounts,
        'url': changelist_url,
        'activated': share(qs.exclude(NO_PASSWORD).count()),
        'ever': share(len(mine)),
        'windows': [share(sum(1 for a in mine if a['last'] >= now - timedelta(days=d)))
                    for d in ACTIVE_WINDOWS],
    }


@staff_member_required
def admin_user_stats(request):
    """Who the accounts are, where they came from, and who is still using VALD.

    No date controls, unlike the request page: everything here is measured from
    the launch of this site, which is the only span the data covers. The legacy
    system's request history was never imported, so for a legacy account
    "active" can only mean active since the switch.

    Legacy means created before the first request on this site. That is nearly
    the import_users run; the two later, small imports (2026-08-11 and
    2026-09-13, 16 accounts) count as registered here, and the couple of test
    and early accounts made before the first request count as legacy. Accepted
    in exchange for not tracking origin in the schema.
    """
    from django.contrib.admin.models import DELETION
    from django.contrib.contenttypes.models import ContentType

    now = timezone.now()
    first_request = Request.objects.aggregate(first=Min('created_at'))['first']
    user_changelist = reverse('admin:vald_user_changelist')

    base = {
        **admin.site.each_context(request),
        'title': 'User statistics',
        'request_stats_url': reverse('admin_stats'),
    }
    if first_request is None:
        return render(request, 'admin/vald/user_stats.html', {**base, 'launched': False})

    launch = timezone.localtime(first_request).date()
    first_week = launch - timedelta(days=launch.weekday())
    this_week = timezone.localdate() - timedelta(days=timezone.localdate().weekday())
    buckets = []
    cur = first_week
    while cur <= this_week:
        buckets.append(cur)
        cur += timedelta(weeks=1)
    buckets = buckets[-STATS_MAX_BUCKETS:]
    window_start = timezone.make_aware(_as_datetime(buckets[0]))

    def by_week(qs, field):
        return qs.annotate(bucket=TruncWeek(field, output_field=DateField()))

    # Every account that ever submitted, with its first and last request and how
    # many distinct days it showed up on. One grouped query; the rest of the page
    # is arithmetic over this dict.
    activity = {
        row['user_id']: row for row in
        Request.objects.filter(user__isnull=False)
        .values('user_id')
        .annotate(first=Min('created_at'), last=Max('created_at'), n=Count('id'),
                  days=Count(TruncDay('created_at'), distinct=True))
    }
    accounts = {
        row['pk']: row for row in
        User.objects.filter(pk__in=activity).values('pk', 'name', 'created_at')
    }
    for row in accounts.values():
        row['legacy'] = row['created_at'] < first_request

    legacy = User.objects.filter(created_at__lt=first_request)
    registered = User.objects.filter(created_at__gte=first_request)
    # Same form DateFieldListFilter emits, so the sidebar shows it as selected.
    cohorts = [
        _cohort_row('Legacy (existed before launch)', legacy, activity, now,
                    f'{user_changelist}?{urlencode({"created_at__lt": str(first_request)})}'),
        _cohort_row('Registered on this site', registered, activity, now,
                    f'{user_changelist}?{urlencode({"created_at__gte": str(first_request)})}'),
        _cohort_row('All accounts', User.objects.all(), activity, now, user_changelist),
    ]

    # Registrations per week, coloured by where each account stands today. A
    # rejected registration leaves no row, only the admin log's deletion entry,
    # so those are filed under the week they were rejected rather than the week
    # they arrived.
    states = [
        ('activated', 'state-activated', registered.exclude(NO_PASSWORD)),
        ('approved, not yet activated', 'state-approved',
         registered.filter(NO_PASSWORD, is_active=True)),
        ('awaiting approval', 'state-pending', registered.filter(PENDING_APPROVAL)),
    ]
    reg_series = [
        (label, css, _weekly(by_week(qs.filter(created_at__gte=window_start), 'created_at')
                             .values('bucket').annotate(n=Count('id'))
                             .values_list('bucket', 'n'), buckets))
        for label, css, qs in states
    ]
    deletions = LogEntry.objects.filter(
        content_type=ContentType.objects.get_for_model(User), action_flag=DELETION)
    reg_series.append((
        'deleted (rejected)', 'state-rejected',
        _weekly(by_week(deletions.filter(action_time__gte=window_start), 'action_time')
                .values('bucket').annotate(n=Count('id'))
                .values_list('bucket', 'n'), buckets)))

    # Weekly active accounts, split by origin.
    wau = (by_week(Request.objects.filter(created_at__gte=window_start, user__isnull=False),
                   'created_at')
           .annotate(legacy=ExpressionWrapper(Q(user__created_at__lt=first_request),
                                              output_field=BooleanField()))
           .values('bucket', 'legacy')
           .annotate(n=Count('user_id', distinct=True)))
    wau_series = [
        (label, css, _weekly(((r['bucket'], r['n']) for r in wau
                              if bool(r['legacy']) == flag), buckets))
        for label, css, flag in (('legacy', 'origin-legacy', True),
                                 ('registered here', 'origin-registered', False))
    ]

    # First request per account, i.e. when each one (re)appeared on this site.
    firsts = {True: {}, False: {}}
    for pk, a in activity.items():
        local_first = timezone.localtime(a['first']).date()
        week = local_first - timedelta(days=local_first.weekday())
        is_legacy = accounts.get(pk, {}).get('legacy', False)
        firsts[is_legacy][week] = firsts[is_legacy].get(week, 0) + 1
    firsts_series = [
        (label, css, [firsts[flag].get(b, 0) for b in buckets])
        for label, css, flag in (('legacy', 'origin-legacy', True),
                                 ('registered here', 'origin-registered', False))
    ]

    # The registration funnel, over accounts created on this site. Each step is a
    # subset of the one before, except that an approval can be skipped by an
    # admin who sets a password directly.
    reg_pks = set(registered.values_list('pk', flat=True))
    waits = sorted(
        (activity[pk]['first'] - accounts[pk]['created_at']).total_seconds()
        for pk in reg_pks if pk in activity
    )
    rejected_total = deletions.count()
    funnel = {
        'applied': len(reg_pks) + rejected_total,
        'rejected': rejected_total,
        'kept': len(reg_pks),
        'approved': registered.exclude(PENDING_APPROVAL).count(),
        'activated': registered.exclude(NO_PASSWORD).count(),
        'submitted': len(waits),
        'pending': registered.filter(PENDING_APPROVAL).count(),
        'median_wait': _format_wait(_percentile(waits, 50)),
        'quick': sum(1 for w in waits if w < 86400),
    }

    # Habit: on how many distinct days each account has come back.
    habit_bins = ((1, 1, 'once'), (2, 4, '2-4 days'), (5, 19, '5-19 days'),
                  (20, None, '20 days or more'))
    habits = []
    for lo, hi, label in habit_bins:
        n = sum(1 for a in activity.values()
                if a['days'] >= lo and (hi is None or a['days'] <= hi))
        habits.append({'label': label, 'count': n,
                       'pct': f'{100 * n / len(activity):.0f}%' if activity else '-'})

    regulars = []
    for pk, a in sorted(activity.items(),
                        key=lambda kv: (-kv[1]['days'], -kv[1]['n']))[:15]:
        regulars.append({
            'name': accounts.get(pk, {}).get('name', 'Unknown'),
            'url': reverse('admin:vald_user_change', args=[pk]),
            'legacy': accounts.get(pk, {}).get('legacy', False),
            'days': a['days'],
            'requests': a['n'],
            'first': a['first'],
            'last': a['last'],
        })

    # Where recent users write from. The primary address stands in for the
    # account; an account pooled from several registers counts once.
    recent_cut = now - timedelta(days=max(ACTIVE_WINDOWS))
    recent_pks = [pk for pk, a in activity.items() if a['last'] >= recent_cut]
    email_of = {}
    for user_id, email in (UserEmail.objects.filter(user_id__in=recent_pks)
                           .order_by('-is_primary', 'id')
                           .values_list('user_id', 'email')):
        email_of.setdefault(user_id, email)
    institutions, tlds = {}, {}
    for email in email_of.values():
        domain = email.rpartition('@')[2].lower()
        if not domain:
            continue
        inst = _institution(domain)
        institutions[inst] = institutions.get(inst, 0) + 1
        tld = '.' + domain.rsplit('.', 1)[-1]
        tlds[tld] = tlds.get(tld, 0) + 1

    def top(counts, n):
        return [{'name': k, 'count': v}
                for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:n]]

    # Which linelist configuration and units the recent users actually pick, by
    # account rather than by request so one heavy user cannot dominate.
    config_names = {c.slug: c.name for c in Config.objects.filter(user__isnull=True)
                    if c.slug}
    config_names.update({'default': 'Default', 'personal': 'Personal config'})
    recent_requests = Request.objects.filter(created_at__gte=recent_cut,
                                             user__isnull=False)
    choices = []
    for key, title in (('pconf', 'Linelist configuration'), ('medium', 'Medium'),
                       ('waveunit', 'Wavelength unit'), ('energyunit', 'Energy unit'),
                       ('format', 'Output format')):
        rows = (recent_requests.values(f'parameters__{key}')
                .annotate(n=Count('user_id', distinct=True))
                .order_by('-n'))
        values = []
        for row in rows:
            raw = row[f'parameters__{key}']
            label = config_names.get(raw, raw) if key == 'pconf' else raw
            values.append({'value': label if label not in (None, '') else '(not recorded)',
                           'count': row['n']})
        choices.append({'title': title, 'values': values})

    personal_configs = Config.objects.filter(user__isnull=False).count()
    personal_users = (Request.objects.filter(parameters__pconf='personal')
                      .values('user_id').distinct().count())

    context = {
        **base,
        'launched': True,
        'launch': launch,
        'days_live': (timezone.localdate() - launch).days,
        'total_accounts': cohorts[2]['accounts'],
        'cohorts': cohorts,
        'windows': ACTIVE_WINDOWS,
        # The kept registrations only; the rejected series is the last one.
        'registered_this_week': sum(values[-1] for _, _, values in reg_series[:-1]),
        'registrations_chart': _stacked_chart(buckets, reg_series, 'week'),
        'wau_chart': _stacked_chart(buckets, wau_series, 'week'),
        'firsts_chart': _stacked_chart(buckets, firsts_series, 'week'),
        'funnel': funnel,
        'pending_url': f'{user_changelist}?pending_approval=yes',
        'log_url': reverse('admin:admin_logentry_changelist'),
        'habits': habits,
        'regulars': regulars,
        'recent_days': max(ACTIVE_WINDOWS),
        'recent_count': len(recent_pks),
        'institutions': top(institutions, 15),
        'tlds': top(tlds, 15),
        'choices': choices,
        'personal_configs': personal_configs,
        'personal_users': personal_users,
    }
    return render(request, 'admin/vald/user_stats.html', context)


class HasPasswordFilter(admin.SimpleListFilter):
    title = 'has password'
    parameter_name = 'has_password'

    def lookups(self, request, model_admin):
        return (
            ('yes', 'Yes'),
            ('no', 'No'),
        )

    def queryset(self, request, queryset):
        if self.value() == 'yes':
            return queryset.exclude(NO_PASSWORD)
        if self.value() == 'no':
            return queryset.filter(NO_PASSWORD)


class PendingApprovalFilter(admin.SimpleListFilter):
    title = 'pending approval'
    parameter_name = 'pending_approval'

    def lookups(self, request, model_admin):
        return (
            ('yes', 'Yes'),
            ('no', 'No'),
        )

    def queryset(self, request, queryset):
        if self.value() == 'yes':
            return queryset.filter(PENDING_APPROVAL)
        if self.value() == 'no':
            return queryset.exclude(PENDING_APPROVAL)


class UserChangeForm(forms.ModelForm):
    """Custom form for User admin with proper password display"""
    password = ReadOnlyPasswordHashField(
        label="Password",
        help_text=(
            "Raw passwords are not stored, so there is no way to see this "
            "user's password, but you can change the password using "
            '<a href="../password/">this form</a>.'
        ),
    )

    class Meta:
        model = User
        fields = '__all__'


@admin.register(Request)
class RequestAdmin(admin.ModelAdmin):
    # No uuid column: it is 36 characters of horizontal space that reads as noise,
    # and it stays searchable below. The timestamp is the link to the change page.
    list_display = ('submitted', 'get_user_email', 'request_type', 'status',
                    'duration', 'has_output')
    list_display_links = ('submitted',)
    list_filter = ('status', 'request_type', 'created_at')
    search_fields = ('uuid', 'user__name', 'user__emails__email')
    readonly_fields = ('uuid', 'created_at', 'updated_at', 'rerun_link', 'shell_recipe')
    fieldsets = (
        ('Request Information', {
            'fields': ('uuid', 'request_type', 'user', 'rerun_link', 'shell_recipe')
        }),
        ('Parameters', {
            'fields': ('parameters',),
            'classes': ('collapse',)
        }),
        ('Status', {
            'fields': ('status', 'queue_position', 'output_file', 'error_message')
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at', 'completed_at')
        }),
    )

    change_form_template = 'admin/vald/request/change_form.html'

    actions = ['rerun_for_user']

    def change_view(self, request, object_id, form_url='', extra_context=None):
        """Dispatch the rerun button to the changelist action of the same name.

        Ahead of the form rather than in response_change, which UserAdmin's
        buttons use: the button is an operation on the row, not a save. Going
        through the form would make a rerun depend on every field validating,
        and the rows this exists for are the damaged ones - and it would
        quietly save whatever was typed into the form along the way.
        """
        from django.contrib.admin.utils import unquote

        if request.method == 'POST' and '_rerun_now' in request.POST:
            obj = self.get_object(request, unquote(object_id))
            if obj is not None:
                self.rerun_for_user(request, self.model.objects.filter(pk=obj.pk))
                return HttpResponseRedirect(request.get_full_path())
        return super().change_view(request, object_id, form_url, extra_context)

    @admin.action(description='Re-run now, for the original user')
    def rerun_for_user(self, request, queryset):
        """Run the selected requests again on the server, in place.

        The other rerun button opens the front-end form, which makes a *new*
        request owned by whoever the admin's browser is logged in as. This one
        keeps the row, so the uuid, the download URLs the user already has, and
        the completion email all stay pointed at the same request.

        The case it exists for: gunicorn was restarted mid-job. The queue and its
        threads live in that process's memory, so a job in flight dies with it
        and its row is stranded at 'processing' with nothing running - nothing
        reconciles those at boot.

        Refuses a request this process is genuinely working on. Two runs of one
        request share a job directory and an output file, and would interleave
        their writes.
        """
        from .backend import is_request_active
        # Lazily, and from the view layer on purpose: rerun_request is where the
        # status transitions and the completion email live, and a second copy
        # here is what would go stale.
        from .views import rerun_request

        started, skipped = 0, []
        for obj in queryset:
            if is_request_active(obj.uuid):
                skipped.append(obj)
                continue
            rerun_request(obj)
            started += 1

        if started:
            self.message_user(request, f'Re-running {started} request(s) for their owners.',
                              messages.SUCCESS)
        for obj in skipped:
            self.message_user(
                request,
                f'Request {obj.uuid} is queued or running right now - not re-run. '
                'Wait for it to finish, or restart the service if it is wedged.',
                messages.WARNING)

    def changelist_view(self, request, extra_context=None):
        """Add queue stats to the changelist view."""
        extra_context = extra_context or {}
        extra_context['queue_stats'] = get_queue_stats()
        return super().changelist_view(request, extra_context=extra_context)

    def get_queryset(self, request):
        # Annotated rather than computed per row so the column can be sorted on:
        # admin_order_field needs something the database can ORDER BY. Unfinished
        # requests get NULL, which SQLite sorts first ascending, last descending.
        return super().get_queryset(request).annotate(
            _duration=ExpressionWrapper(F('completed_at') - F('created_at'),
                                        output_field=DurationField()))

    @admin.display(description='Submitted', ordering='created_at')
    def submitted(self, obj):
        """Exists for the column header and the ordering, not the formatting.

        Returns a datetime so the admin renders it through DATETIME_FORMAT
        (vald_web/formats/en/) rather than hardcoding the format a second time.
        The localtime() call is the part the admin will not do for a method - it
        converts only for real model fields, so a raw aware datetime here would
        render as UTC.
        """
        return timezone.localtime(obj.created_at)

    @admin.display(description='Duration', ordering='_duration')
    def duration(self, obj):
        """Submission to completion, so queue wait is in here too."""
        if obj._duration is None:
            return '—'
        return _format_duration(obj._duration.total_seconds())

    def get_user_email(self, obj):
        """Display user's primary email, linked to the user's change page"""
        email = obj.user_email
        if not obj.user:
            return email or '—'
        url = reverse('admin:vald_user_change', args=[obj.user.pk])
        return format_html('<a href="{}">{}</a>', url, email or obj.user.name)
    get_user_email.short_description = 'User Email'

    def has_output(self, obj):
        """Show if output file exists"""
        return obj.output_exists()
    has_output.boolean = True
    has_output.short_description = 'Output File'

    @admin.display(description='Rerun')
    def rerun_link(self, obj):
        """Open the front-end form for this request type, pre-filled from it.

        Submitting it is a new request owned by whoever the browser is logged in
        as on the front end, not an edit of this one. request_type is free text in
        the database, so a row from an older or mistyped type must not take the
        whole change page down with a NoReverseMatch.
        """
        if obj is None or not obj.pk:
            return '—'
        try:
            url = reverse(f'vald:{obj.request_type}')
        except NoReverseMatch:
            return format_html('<span>No form for request type “{}”.</span>', obj.request_type)
        return format_html(
            '<a class="button" href="{}?{}" target="_blank" rel="noopener">Rerun this request</a>'
            '<p class="help">Opens the {} form pre-filled with these parameters, in a new tab. '
            'Requires a front-end login in this browser; the new request will be owned by that '
            'account.</p>',
            url, urlencode({'modify': str(obj.uuid)}), obj.request_type)

    @admin.display(description='Run by hand')
    def shell_recipe(self, obj):
        """The pipeline for this request as shell commands, for debugging.

        Rerun goes through the web form; this is the other half - the exact
        binaries and stage inputs, to paste into a shell on the server when a job
        needs to be taken apart. Rendering it must never break the change page,
        so a request whose parameters or config cannot be turned into a pipeline
        says so instead of raising.
        """
        if obj is None or not obj.pk:
            return '—'
        try:
            recipe = debug_shell_recipe(obj)
        except Exception as e:
            return format_html('<span>No pipeline for this request: {}</span>', e)
        return format_html(
            '<pre style="white-space:pre-wrap;user-select:all;max-width:60em;'
            'padding:.6em;border:1px solid var(--hairline-color,#ccc);'
            'border-radius:4px">{}</pre>'
            '<p class="help">Paste on the server with $VALD_HOME/bin on PATH. Writes the '
            'job directory afresh, so it works after the working directory has been swept.</p>',
            recipe)


class UserEmailInline(admin.TabularInline):
    model = UserEmail
    extra = 1
    fields = ('email', 'is_primary')


class UserPreferencesInline(admin.StackedInline):
    model = UserPreferences
    can_delete = False
    verbose_name_plural = 'Preferences'


@admin.register(User)
class UserAdmin(admin.ModelAdmin):
    form = UserChangeForm
    list_display = ('name', 'get_emails', 'has_password', 'is_active', 'created_at', 'changed')
    list_filter = ('is_active', HasPasswordFilter, PendingApprovalFilter, 'created_at')
    search_fields = ('name', 'affiliation', 'emails__email')
    readonly_fields = ('created_at', 'updated_at', 'activation_token')
    inlines = [UserEmailInline, UserPreferencesInline]
    actions = ['approve_and_send_activation', 'approve_without_email', 'clear_password',
               'suspend_users', 'reject_registration']
    fieldsets = (
        ('User Information', {
            'fields': ('name', 'affiliation', 'is_active')
        }),
        ('Authentication', {
            'fields': ('password', 'activation_token')
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at')
        }),
    )

    change_form_template = 'admin/vald/user/change_form.html'

    # Buttons added to the change form by that template. Each dispatches to the
    # changelist action of the same name with a one-row queryset, so the two
    # entry points cannot drift apart.
    CHANGE_FORM_ACTIONS = {
        '_approve_send': 'approve_and_send_activation',
        '_approve_quiet': 'approve_without_email',
        '_clear_password': 'clear_password',
    }

    def response_change(self, request, obj):
        for field, action_name in self.CHANGE_FORM_ACTIONS.items():
            if field in request.POST:
                action = getattr(self, action_name)
                action(request, self.model.objects.filter(pk=obj.pk))
                return HttpResponseRedirect(request.get_full_path())
        return super().response_change(request, obj)

    def get_urls(self):
        from django.urls import path
        urls = super().get_urls()
        custom_urls = [
            path(
                '<id>/password/',
                self.admin_site.admin_view(self.user_change_password),
                name='vald_user_password_change',
            ),
            path(
                '<id>/config/',
                self.admin_site.admin_view(self.user_config),
                name='vald_user_config',
            ),
        ]
        return custom_urls + urls

    def user_config(self, request, id):
        """Read-only view of the linelist configuration a user's jobs actually use.

        Deliberately not the ConfigLinelist inline: that omits the nine rank
        weights, renders ~377 editable rows, and says nothing about which of them
        the user changed - which is the only part a support question is ever
        about. Built from the same persconfig functions the user-facing page
        calls, so what an admin sees is what the user sees.

        No POST handling: this is a window, not an editor. The inline remains for
        the rare case where something genuinely has to be changed by hand.
        """
        from django.contrib.admin.utils import unquote
        from .persconfig import (
            get_effective_config, get_linelists_for_display,
            get_modification_flags, linelists_added_since, snapshot_source,
        )

        user = self.get_object(request, unquote(id))
        if user is None:
            raise self.model.DoesNotExist

        config, is_personal = get_effective_config(user)
        # What this config is measured against: its own snapshot source, so the
        # "modified" highlighting marks the user's edits and not the difference
        # between two system configs.
        default_config = snapshot_source(config) if is_personal else config

        linelists = []
        if config:
            modifications = get_modification_flags(config, default_config)
            for entry in get_linelists_for_display(config):
                mod = modifications.get(entry['id'], {})
                entry['mod_comment'] = mod.get('is_enabled', False)
                entry['mod_flags'] = mod.get('ranks', [False] * 9)
                entry['any_modification'] = mod.get('any', False)
                linelists.append(entry)

        # Differences only by default: a personal config is ~377 rows of which a
        # handful are the user's, and scrolling for them is the whole problem
        # this page exists to solve.
        # ...except when there is no personal config, where "differences" is
        # empty by definition and the toggle would just be a click to nowhere.
        show_all = request.GET.get('all') == '1' or not is_personal
        changed = [e for e in linelists if e['any_modification']]
        shown = linelists if show_all else changed

        context = {
            **self.admin_site.each_context(request),
            'title': f'Configuration: {user.name}',
            # Named rather than assumed: a snapshot of a VALD3_* variant is not a
            # copy of the default, and this page is what a support question is
            # answered from.
            'snapshot_of': default_config if is_personal else None,
            'opts': self.model._meta,
            'vald_user': user,
            'config': config,
            'is_personal': is_personal,
            'snapshot_date': config.snapshot_date if is_personal else None,
            # Distinguishes "created here on that date" from "carried over from a
            # legacy file with that mtime" - otherwise a 2019 date on a row
            # written today reads as a bug.
            'snapshot_from_file': bool(config.snapshot_at) if is_personal else False,
            'added_since': linelists_added_since(config) if is_personal else [],
            'linelists': shown,
            'total_count': len(linelists),
            'changed_count': len(changed),
            'show_all': show_all,
        }
        return render(request, 'admin/vald/user_config.html', context)

    def user_change_password(self, request, id, form_url=''):
        from django.contrib import messages
        from django.shortcuts import redirect, render
        from django.contrib.admin.utils import unquote

        user = self.get_object(request, unquote(id))
        if user is None:
            raise self.model.DoesNotExist

        if request.method == 'POST':
            password = request.POST.get('password1')
            password2 = request.POST.get('password2')

            if not password:
                messages.error(request, 'Password cannot be empty.')
            elif password != password2:
                messages.error(request, 'Passwords do not match.')
            else:
                # AUTH_PASSWORD_VALIDATORS, same as the activation and reset
                # forms. This path used to accept anything six characters long,
                # so the one password an admin sets by hand was the weakest the
                # site allowed.
                try:
                    validate_password(password, user)
                except DjangoValidationError as e:
                    for message in e.messages:
                        messages.error(request, message)
                else:
                    user.set_password(password)
                    user.save()
                    messages.success(request, f'Password changed successfully for {user.name}.')
                    return redirect('admin:vald_user_change', user.id)

        context = {
            'user': user,
            'opts': self.model._meta,
            'title': f'Change password: {user.name}',
        }
        return render(request, 'admin/vald/user_password_change.html', context)

    def get_emails(self, obj):
        """Display all email addresses for the user"""
        return ', '.join(obj.emails.values_list('email', flat=True))
    get_emails.short_description = 'Email Addresses'

    def has_password(self, obj):
        """Show if user has set a password"""
        return bool(obj.password)
    has_password.boolean = True
    has_password.short_description = 'Has Password'
    has_password.admin_order_field = 'password'

    @admin.display(description='Changed', ordering='updated_at')
    def changed(self, obj):
        """See RequestAdmin.submitted: a method gets no localtime() for free."""
        return timezone.localtime(obj.updated_at)

    def approve_and_send_activation(self, request, queryset):
        """Approve selected users and send activation email"""
        count = 0
        for user in queryset:
            if not user.is_active:
                user.is_active = True
                token = user.generate_activation_token()
                user.save()
                self.log_change(request, user, 'Approved and activation email requested.')

                if user.primary_email:
                    activation_path = reverse('vald:activate_account', kwargs={'token': token})
                    activation_url = f"{settings.SITE_URL}{activation_path}"
                    try:
                        send_mail(
                            'VALD Account Activated',
                            render_to_string('vald/email/activation.txt', {
                                'user_name': user.name,
                                'activation_url': activation_url,
                                'token_max_age_days': settings.VALD_TOKEN_MAX_AGE_DAYS,
                                'approved': True,
                            }),
                            settings.DEFAULT_FROM_EMAIL,
                            [user.primary_email],
                            fail_silently=False,
                        )
                        count += 1
                    except Exception as e:
                        self.message_user(request, f'Error sending email to {user.name}: {e}', level='error')

        self.message_user(request, f'{count} user(s) approved and activation emails sent.')
    approve_and_send_activation.short_description = 'Approve and send activation email'

    def approve_without_email(self, request, queryset):
        """Approve selected users without sending email

        Equivalent to ticking Active and saving, which is why it also bumps
        updated_at and writes a history entry: a bare queryset.update() does
        neither, and an approval that leaves no trace of who granted it is worse
        than the extra query.
        """
        approved = [user for user in queryset if not user.is_active]
        queryset.update(is_active=True, updated_at=timezone.now())
        for user in approved:
            self.log_change(request, user, 'Approved without sending email.')
        self.message_user(request, f'{len(approved)} user(s) approved (no email sent).')
    approve_without_email.short_description = 'Approve without sending email'

    def clear_password(self, request, queryset):
        """Drop the password so the next login attempt re-triggers activation"""
        cleared = [user for user in queryset if user.password]
        queryset.update(password=None, activation_token=None, token_created_at=None,
                        updated_at=timezone.now())
        for user in cleared:
            self.log_change(request, user, 'Password cleared; re-activation required.')
        self.message_user(
            request,
            f'{len(cleared)} user(s) had their password removed; they will be sent an '
            f'activation link on their next login attempt.'
        )
    clear_password.short_description = 'Clear password (force re-activation)'

    def suspend_users(self, request, queryset):
        """Switch off activated accounts, leaving the password in place

        Restricted to users that have activated: clearing is_active on an
        already-pending registration would be a no-op, and on an approved but
        not-yet-activated one it would silently push the account back into the
        pending-approval bucket.
        """
        suspendable = [user for user in queryset if user.is_active and user.password]
        User.objects.filter(pk__in=[u.pk for u in suspendable]).update(
            is_active=False, updated_at=timezone.now())
        for user in suspendable:
            self.log_change(request, user, 'Suspended.')
        self.message_user(request, f'{len(suspendable)} user(s) suspended.')
    suspend_users.short_description = 'Suspend (deactivate) selected users'

    def reject_registration(self, request, queryset):
        """Delete/reject selected pending users"""
        pending = queryset.filter(PENDING_APPROVAL)
        count = pending.count()
        self.log_deletions(request, pending)   # needs the rows, so before delete()
        pending.delete()
        self.message_user(request, f'{count} pending registration(s) rejected and deleted.')
    reject_registration.short_description = 'Reject pending registrations'


@admin.register(UserEmail)
class UserEmailAdmin(admin.ModelAdmin):
    list_display = ('email', 'user', 'is_primary', 'created_at')
    list_filter = ('is_primary',)
    search_fields = ('email', 'user__name')
    readonly_fields = ('created_at',)


@admin.register(LogEntry)
class LogEntryAdmin(admin.ModelAdmin):
    """The admin's own audit trail, which Django records but does not expose.

    Worth having visible because some of what the admin does is destructive and
    leaves nothing behind: reject_registration deletes the user rows, and this
    log is then the only record that they ever existed.

    Read-only in the strong sense - no add, change or delete, whoever you are.
    A tamperable audit log is worse than none, and Django writes these rows
    itself; nothing should be editing them by hand.
    """
    list_display = ('action_time', 'user', 'content_type', 'object_link',
                    'action', 'change_message_short')
    list_filter = ('action_flag', 'content_type', 'user')
    search_fields = ('object_repr', 'change_message')
    date_hierarchy = 'action_time'
    list_select_related = ('user', 'content_type')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description='Action', ordering='action_flag')
    def action(self, obj):
        if obj.is_addition():
            return 'Added'
        if obj.is_deletion():
            return 'Deleted'
        return 'Changed'

    @admin.display(description='Object', ordering='object_repr')
    def object_link(self, obj):
        """Link to the object, except where following it would 404.

        A deletion's target is gone, and a content type whose model has since
        been removed has no admin URL to reverse at all.
        """
        if obj.is_deletion():
            return obj.object_repr
        try:
            url = obj.get_admin_url()
        except NoReverseMatch:
            url = None
        if not url:
            return obj.object_repr
        return format_html('<a href="{}">{}</a>', url, obj.object_repr)

    @admin.display(description='What changed')
    def change_message_short(self, obj):
        """get_change_message() renders the structured JSON Django stores.

        The plain field is that JSON, which is unreadable in a list.
        """
        message = obj.get_change_message()
        return message if len(message) <= 100 else message[:100] + '...'


@admin.register(UserPreferences)
class UserPreferencesAdmin(admin.ModelAdmin):
    list_display = ('user', 'energyunit', 'waveunit', 'medium', 'vdwformat', 'isotopic_scaling')
    list_filter = ('energyunit', 'waveunit', 'medium')
    search_fields = ('user__name',)
    readonly_fields = ('created_at', 'updated_at')


# ============================================================================
# Linelist Configuration Admin
# ============================================================================

@admin.register(Linelist)
class LinelistAdmin(admin.ModelAdmin):
    list_display = ('name', 'path', 'element_range', 'default_priority', 'is_molecular', 'is_active')
    list_filter = ('is_active', 'is_molecular', 'source')
    search_fields = ('name', 'path', 'source')
    readonly_fields = ('created_at', 'updated_at')
    ordering = ['default_priority', 'path']
    fieldsets = (
        ('Basic Information', {
            'fields': ('path', 'name', 'source', 'is_molecular', 'is_active')
        }),
        ('Element Range', {
            'fields': ('element_min', 'element_max')
        }),
        ('Default Settings', {
            'fields': ('default_priority',),
        }),
        ('Default Rank Weights', {
            'fields': (
                ('default_rank_wl', 'default_rank_gf'),
                ('default_rank_elo', 'default_rank_eup', 'default_rank_lande'),
                ('default_rank_rad', 'default_rank_stark', 'default_rank_vdw'),
                ('default_rank_term',),
            ),
            'classes': ('collapse',)
        }),
        ('Notes', {
            'fields': ('notes',),
            'classes': ('collapse',)
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at')
        }),
    )
    
    def element_range(self, obj):
        return f"{obj.element_min} - {obj.element_max}"
    element_range.short_description = 'Element Range'


@admin.register(Config)
class ConfigAdmin(admin.ModelAdmin):
    list_display = ('name', 'slug', 'user', 'is_default', 'linelist_count', 'updated_at')
    list_filter = ('is_default', 'user')
    search_fields = ('name', 'slug', 'user__name', 'description')
    readonly_fields = ('created_at', 'updated_at', 'linelist_rows')
    # No ConfigLinelist inline here deliberately. A config holds a few hundred
    # linelists - 377 in the system default - and each inline row posts six
    # fields, so merely pressing Save submitted ~2650 parameters and tripped
    # DATA_UPLOAD_MAX_NUMBER_FIELDS (1000 by default): TooManyFieldsSent, which
    # Django answers with a bare 400. The rows have their own paginated admin,
    # which cannot hit that limit; linelist_rows links to it filtered.
    fieldsets = (
        ('Basic Information', {
            'fields': ('name', 'slug', 'user', 'is_default', 'description',
                       'linelist_rows'),
            'description': 'The name is what the request forms show in the '
                           'linelist configuration menu. The slug is what a '
                           'submitted request stores, so changing it orphans '
                           'requests that already chose this config.',
        }),
        ('Global Parameters', {
            'fields': (
                ('wl_window_ref', 'wl_ref'),
                ('max_ionization', 'max_excitation_eV'),
            )
        }),
        ('Timestamps', {
            'fields': ('snapshot_at', 'created_at', 'updated_at')
        }),
    )
    
    def linelist_count(self, obj):
        return obj.configlinelist_set.count()
    linelist_count.short_description = 'Linelists'

    @admin.display(description='Linelists')
    def linelist_rows(self, obj):
        """Counts plus the way through to the rows, which are edited elsewhere."""
        if obj is None or not obj.pk:
            return '—'
        rows = obj.configlinelist_set.all()
        total = rows.count()
        enabled = rows.filter(is_enabled=True).count()
        url = (reverse('admin:vald_configlinelist_changelist') + '?'
               + urlencode({'config__id__exact': obj.pk}))
        return format_html(
            '{} linelists, {} enabled &mdash; <a href="{}">edit them</a>'
            '<p class="help">Edited one page at a time rather than inline: a few '
            'hundred inline rows exceed the POST field limit, and saving this page '
            'would rewrite every row.</p>',
            total, enabled, url)


@admin.register(ConfigLinelist)
class ConfigLinelistAdmin(admin.ModelAdmin):
    list_display = ('config', 'linelist', 'priority', 'is_enabled', 'mergeable')
    list_filter = ('is_enabled', 'mergeable', 'config')
    search_fields = ('config__name', 'linelist__name', 'linelist__path')
    autocomplete_fields = ['config', 'linelist']
    ordering = ['config', 'priority']
    fieldsets = (
        ('Association', {
            'fields': ('config', 'linelist', 'priority', 'is_enabled')
        }),
        ('Merge Settings', {
            'fields': ('mergeable', 'replacement_window')
        }),
        ('Rank Weights', {
            'fields': (
                ('rank_wl', 'rank_gf'),
                ('rank_elo', 'rank_eup', 'rank_lande'),
                ('rank_rad', 'rank_stark', 'rank_vdw'),
                ('rank_term',),
            ),
            'classes': ('collapse',)
        }),
    )
