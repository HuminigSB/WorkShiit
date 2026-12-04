"""
Business logic kept out of views: photo compression, punch rules,
worked-hours / balance computation and audit e-mails.
"""
import calendar
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from datetime import timezone as dt_timezone
from io import BytesIO
from uuid import uuid4

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils import timezone
from PIL import Image, ImageOps

from .models import Absence, DailyWorkload, Job, TimeEntry

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Photo
# --------------------------------------------------------------------------- #
def compress_photo(uploaded_file) -> ContentFile:
    """Fix orientation, strip EXIF, downscale and re-encode as JPEG."""
    uploaded_file.seek(0)
    with Image.open(uploaded_file) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode != "RGB":
            background = Image.new("RGB", img.size, (255, 255, 255))
            rgba = img.convert("RGBA")
            background.paste(rgba, mask=rgba.split()[-1])
            img = background
        max_side = settings.PUNCH_PHOTO_MAX_SIDE
        img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        buffer = BytesIO()
        img.save(buffer, format="JPEG", quality=settings.PUNCH_PHOTO_QUALITY, optimize=True, progressive=True)
    return ContentFile(buffer.getvalue(), name=f"{uuid4().hex}.jpg")


# --------------------------------------------------------------------------- #
# Punch rules
# --------------------------------------------------------------------------- #
def max_shift() -> timedelta:
    return timedelta(hours=settings.MAX_SHIFT_HOURS)


def last_entry(job: Job, at: datetime | None = None) -> TimeEntry | None:
    """Latest entry by registered time, optionally only up to `at`."""
    qs = job.entries.active()
    if at is not None:
        qs = qs.filter(timestamp__lte=at)
    return qs.order_by("-timestamp", "-pk").first()


def next_entry_type(job: Job, now: datetime | None = None) -> str:
    """
    Type of a punch registered at `now` (server time, or a manual time):
    OUT if there is an open IN younger than MAX_SHIFT_HOURS before it, otherwise IN.
    A stale IN (forgotten punch-out) does not block a new IN.
    """
    now = now or timezone.now()
    last = last_entry(job, at=now)
    if last and last.entry_type == TimeEntry.EntryType.IN and now - last.timestamp <= max_shift():
        return TimeEntry.EntryType.OUT
    return TimeEntry.EntryType.IN


def seconds_since_last_punch(job: Job, now: datetime | None = None) -> float | None:
    """Anti double-tap: based on when requests actually arrived (recorded_at), not on manual times."""
    last = job.entries.active().order_by("-recorded_at", "-pk").first()
    if not last:
        return None
    return ((now or timezone.now()) - last.recorded_at).total_seconds()


# --------------------------------------------------------------------------- #
# Worked hours / balance
# --------------------------------------------------------------------------- #
def day_start(day: date) -> datetime:
    return timezone.make_aware(datetime.combine(day, time.min), timezone.get_current_timezone())


def month_bounds(day: date) -> tuple[date, date]:
    last = calendar.monthrange(day.year, day.month)[1]
    return day.replace(day=1), day.replace(day=last)


def worked_intervals(job: Job, start: datetime, end: datetime, now: datetime | None = None):
    """
    Pair IN/OUT entries into (begin, finish) intervals overlapping [start, end),
    clipped to that window.

    Rules:
      * consecutive INs: the earliest one wins (duplicate taps are harmless);
      * an OUT without an open IN is ignored;
      * an IN left open longer than MAX_SHIFT_HOURS is considered forgotten
        and counts zero (it needs a manual correction by the company);
      * a still-open IN (current shift) counts up to `now`.
    """
    now = now or timezone.now()
    cap = max_shift()
    window = job.entries.active().filter(timestamp__gte=start - cap, timestamp__lt=end + cap).order_by("timestamp", "pk")

    raw: list[tuple[datetime, datetime]] = []
    open_at: datetime | None = None
    for entry in window:
        if entry.entry_type == TimeEntry.EntryType.IN:
            if open_at is not None and entry.timestamp - open_at <= cap:
                continue
            open_at = entry.timestamp
        else:
            if open_at is not None and entry.timestamp - open_at <= cap:
                raw.append((open_at, entry.timestamp))
            open_at = None
    if open_at is not None and timedelta(0) <= now - open_at <= cap:
        raw.append((open_at, now))

    clipped = []
    for begin, finish in raw:
        begin, finish = max(begin, start), min(finish, end)
        if finish > begin:
            clipped.append((begin, finish))
    return clipped


@dataclass
class DaySummary:
    """
    expected  = the day's target: its snapshot (DailyWorkload) or, for legacy days, the weekly schedule;
    excused   = part of it waived by absences without deduction (abono);
    deducted  = part of it covered by absences that deduct from the hour bank;
    target    = expected - excused (what still has to be worked);
    balance   = worked - target.

    A deducted absence does not lower the target, so the missing hours become a
    debit in the bank exactly once (no double counting with the schedule).
    """

    date: date
    expected: int
    worked: int
    entries: list = field(default_factory=list)
    is_today: bool = False
    is_future: bool = False
    cancelled_count: int = 0
    has_open_entry: bool = False
    absences: list = field(default_factory=list)
    excused: int = 0
    deducted: int = 0

    @property
    def target(self) -> int:
        return self.expected - self.excused

    @property
    def balance(self) -> int | None:
        return None if self.is_future else self.worked - self.target

    @property
    def weekday_label(self) -> str:
        return Job.WEEKDAY_LABELS[self.date.weekday()]

    @property
    def is_workday(self) -> bool:
        return self.expected > 0


@dataclass
class PeriodTotals:
    expected: int = 0
    worked: int = 0
    excused: int = 0
    deducted: int = 0

    @property
    def target(self) -> int:
        return self.expected - self.excused

    @property
    def balance(self) -> int:
        return self.worked - self.target


def absence_minutes(absences: list[Absence], day: date, expected: int) -> tuple[int, int]:
    """
    (excused, deducted) minutes of `day` covered by `absences`, each capped so that
    excused + deducted never exceeds the day's expected workload. Excused wins
    when an excused and a deducted absence overlap on the same day.
    """
    excused = sum(a.minutes_on(day, expected) for a in absences if not a.deduct_from_bank)
    excused = min(excused, expected)
    deducted = sum(a.minutes_on(day, expected) for a in absences if a.deduct_from_bank)
    deducted = min(deducted, expected - excused)
    return excused, deducted


def expected_minutes_by_day(job: Job, first_day: date, last_day: date, today: date) -> dict[date, int]:
    """
    Target of each day in the period:
      * day outside the job's period -> 0;
      * day with a snapshot (DailyWorkload) -> the frozen value, whatever the schedule is now;
      * legacy day without snapshot -> current weekday schedule (fallback). Past legacy
        days are frozen right away, so later schedule changes no longer touch them.
    """
    frozen = DailyWorkload.objects.for_period(job, first_day, last_day)
    targets: dict[date, int] = {}
    to_freeze: list[date] = []
    day = first_day
    while day <= last_day:
        if not job.is_in_effect_on(day):
            targets[day] = 0
        elif day in frozen:
            targets[day] = frozen[day]
        else:
            targets[day] = job.get_expected_minutes_for_date(day)
            if day < today:
                to_freeze.append(day)
        day += timedelta(days=1)
    if to_freeze:
        DailyWorkload.objects.freeze(job, to_freeze)
    return targets


def daily_summaries(
    job: Job, first_day: date, last_day: date, now: datetime | None = None, include_cancelled: bool = False
) -> list[DaySummary]:
    """Per-day worked/expected/absence minutes. Cancelled entries never count; they are only listed on request."""
    now = now or timezone.now()
    today = timezone.localdate(now)
    start, end = day_start(first_day), day_start(last_day + timedelta(days=1))

    seconds_per_day: dict[date, float] = defaultdict(float)
    for begin, finish in worked_intervals(job, start, end, now):
        cursor = begin
        while cursor < finish:
            local_day = timezone.localdate(cursor)
            segment_end = min(finish, day_start(local_day + timedelta(days=1)))
            seconds_per_day[local_day] += (segment_end - cursor).total_seconds()
            cursor = segment_end

    entries_per_day: dict[date, list[TimeEntry]] = defaultdict(list)
    listed = job.entries.all() if include_cancelled else job.entries.active()
    for entry in listed.filter(timestamp__gte=start, timestamp__lt=end).order_by("timestamp", "pk"):
        entries_per_day[timezone.localdate(entry.timestamp)].append(entry)

    open_type = next_entry_type(job, now) == TimeEntry.EntryType.OUT

    absences_per_day: dict[date, list[Absence]] = defaultdict(list)
    for absence in job.absences.overlapping(first_day, last_day):
        day = max(absence.start_date, first_day)
        while day <= min(absence.end_date, last_day):
            absences_per_day[day].append(absence)
            day += timedelta(days=1)

    targets = expected_minutes_by_day(job, first_day, last_day, today)

    rows = []
    day = first_day
    while day <= last_day:
        expected = targets[day]
        excused, deducted = absence_minutes(absences_per_day[day], day, expected)
        rows.append(
            DaySummary(
                date=day,
                expected=expected,
                worked=int(seconds_per_day[day] // 60),
                absences=absences_per_day[day],
                excused=excused,
                deducted=deducted,
                entries=entries_per_day[day],
                cancelled_count=sum(1 for e in entries_per_day[day] if e.is_cancelled),
                is_today=day == today,
                is_future=day > today,
                has_open_entry=open_type and day == today,
            )
        )
        day += timedelta(days=1)
    return rows


def totals_for(rows: list[DaySummary]) -> PeriodTotals:
    totals = PeriodTotals()
    for row in rows:
        if row.is_future:
            continue
        totals.expected += row.expected
        totals.worked += row.worked
        totals.excused += row.excused
        totals.deducted += row.deducted
    return totals


# --------------------------------------------------------------------------- #
# Audit e-mail
# --------------------------------------------------------------------------- #
def punch_receipt_recipients(entry: TimeEntry, copy_to_user: bool) -> list[str]:
    recipients: list[str] = []
    audit_email = (entry.job.company.audit_email or "").strip()
    if audit_email:
        recipients.append(audit_email)
    user_email = (entry.job.user.email or "").strip()
    if copy_to_user and user_email and user_email.lower() not in {r.lower() for r in recipients}:
        recipients.append(user_email)
    return recipients


def send_punch_receipt(entry: TimeEntry, copy_to_user: bool) -> list[str]:
    """Send the audit receipt. Returns the list of recipients actually e-mailed."""
    recipients = punch_receipt_recipients(entry, copy_to_user)
    if not recipients:
        return []

    job = entry.job
    context = {
        "APP_NAME": settings.APP_NAME,
        "entry": entry,
        "job": job,
        "company": job.company,
        "employee": job.user,
        "employee_name": job.user.get_full_name() or job.user.username,
        "local_timestamp": timezone.localtime(entry.timestamp),
        "local_recorded_at": timezone.localtime(entry.recorded_at),
        "utc_recorded_at": entry.recorded_at.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        # Pre-formatted: the `date` template filter would convert back to local time.
        "utc_timestamp": entry.timestamp.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "timezone_name": settings.TIME_ZONE,
    }

    manual_tag = "(HORÁRIO MANUAL) " if entry.is_manual_time else ""
    subject = (
        f"[{settings.APP_NAME}] Comprovante de ponto: {entry.get_entry_type_display()} {manual_tag}"
        f"{context['local_timestamp']:%d/%m/%Y %H:%M} - {job.company.name}"
    )
    message = EmailMultiAlternatives(
        subject=subject,
        body=render_to_string("emails/punch_receipt.txt", context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=recipients,
    )
    message.attach_alternative(render_to_string("emails/punch_receipt.html", context), "text/html")
    if entry.photo:
        with entry.photo.open("rb") as fh:
            message.attach(f"ponto-{entry.pk}.jpg", fh.read(), "image/jpeg")

    try:
        message.send()
    except Exception:  # SMTP outages must never block a punch
        logger.exception("Failed to send punch receipt for TimeEntry %s", entry.pk)
        return []
    return recipients


def send_cancellation_notice(entry: TimeEntry) -> list[str]:
    """
    Notifies that a punch was CANCELLED. Goes to the company audit e-mail and to the
    employee (when they have an e-mail), so both keep an external trail.
    """
    recipients: list[str] = []
    for address in ((entry.job.company.audit_email or "").strip(), (entry.job.user.email or "").strip()):
        if address and address.lower() not in {r.lower() for r in recipients}:
            recipients.append(address)
    if not recipients:
        return []

    job = entry.job
    cancelled_by = entry.cancelled_by
    context = {
        "APP_NAME": settings.APP_NAME,
        "entry": entry,
        "company": job.company,
        "employee_name": job.user.get_full_name() or job.user.username,
        "cancelled_by_name": (cancelled_by.get_full_name() or cancelled_by.username) if cancelled_by else "—",
        "local_timestamp": timezone.localtime(entry.timestamp),
        "local_recorded_at": timezone.localtime(entry.recorded_at),
        "local_cancelled_at": timezone.localtime(entry.cancelled_at),
        "utc_cancelled_at": entry.cancelled_at.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "timezone_name": settings.TIME_ZONE,
    }
    subject = (
        f"[{settings.APP_NAME}] Registro de ponto ANULADO: {entry.get_entry_type_display()} "
        f"{context['local_timestamp']:%d/%m/%Y %H:%M} - {job.company.name}"
    )
    message = EmailMultiAlternatives(
        subject=subject,
        body=render_to_string("emails/punch_cancelled.txt", context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=recipients,
    )
    message.attach_alternative(render_to_string("emails/punch_cancelled.html", context), "text/html")
    try:
        message.send()
    except Exception:  # never block the cancellation because of SMTP
        logger.exception("Failed to send cancellation notice for TimeEntry %s", entry.pk)
        return []
    return recipients
