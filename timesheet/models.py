import hashlib
import hmac
import secrets
import string
from datetime import date, timedelta, timezone as dt_timezone
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone

INVITE_CODE_ALPHABET = string.ascii_uppercase + string.digits
INVITE_CODE_LENGTH = 8

DAY_MINUTES_VALIDATORS = [MinValueValidator(0), MaxValueValidator(24 * 60)]


def generate_invite_code() -> str:
    return "".join(secrets.choice(INVITE_CODE_ALPHABET) for _ in range(INVITE_CODE_LENGTH))


# --------------------------------------------------------------------------- #
# Company
# --------------------------------------------------------------------------- #
class Company(models.Model):
    name = models.CharField("nome", max_length=200)
    cnpj = models.CharField("CNPJ", max_length=18, blank=True)
    audit_email = models.EmailField(
        "e-mail de auditoria",
        blank=True,
        help_text="Recebe uma cópia de cada batida de ponto (comprovante externo).",
    )
    require_location = models.BooleanField(
        default=False,
        verbose_name="Exigir localização (GPS)",
        help_text="Bloqueia batidas sem coordenadas GPS.",
    )
    require_photo = models.BooleanField(
        default=False,
        verbose_name="Exigir foto no registro",
        help_text="Bloqueia batidas sem foto.",
    )
    allow_manual_time = models.BooleanField(
        default=False,
        verbose_name="Permitir informar horário manualmente",
        help_text="O colaborador pode ajustar a data/hora da batida (o horário real de envio fica registrado).",
    )
    manual_time_tolerance_minutes = models.PositiveIntegerField(
        default=0,
        verbose_name="Tolerância máxima em minutos (0 = sem limite)",
        help_text="Diferença máxima aceita entre o horário informado e o horário do servidor.",
    )
    allow_employee_delete = models.BooleanField(
        default=True,
        verbose_name="Permitir que colaborador anule seus próprios pontos",
        help_text="O proprietário sempre pode anular registros da empresa. A anulação nunca apaga o registro.",
    )
    invite_code = models.CharField(
        "código de convite", max_length=INVITE_CODE_LENGTH, unique=True, editable=False
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="companies_created",
        verbose_name="criada por",
    )
    created_at = models.DateTimeField("criada em", auto_now_add=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "empresa"
        verbose_name_plural = "empresas"

    def __str__(self) -> str:
        return self.name

    @classmethod
    def _new_unique_invite_code(cls) -> str:
        for _ in range(50):
            code = generate_invite_code()
            if not cls.objects.filter(invite_code=code).exists():
                return code
        raise RuntimeError("Não foi possível gerar um código de convite único.")

    def regenerate_invite_code(self) -> str:
        self.invite_code = self._new_unique_invite_code()
        self.save(update_fields=["invite_code"])
        return self.invite_code

    def save(self, *args, **kwargs):
        if not self.invite_code:
            self.invite_code = self._new_unique_invite_code()
        super().save(*args, **kwargs)


# --------------------------------------------------------------------------- #
# Job (user <-> company contract)
# --------------------------------------------------------------------------- #
class JobQuerySet(models.QuerySet):
    def approved(self):
        return self.filter(status=Job.Status.APPROVED)

    def owned_by(self, user):
        """Approved OWNER jobs of `user`."""
        return self.filter(user=user, role=Job.Role.OWNER, status=Job.Status.APPROVED)


class Job(models.Model):
    class Role(models.TextChoices):
        OWNER = "OWNER", "Proprietário"
        EMPLOYEE = "EMPLOYEE", "Colaborador"

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pendente"
        APPROVED = "APPROVED", "Aprovado"
        REJECTED = "REJECTED", "Recusado"
        ARCHIVED = "ARCHIVED", "Encerrado"

    ACTIVE_STATUSES = (Status.PENDING, Status.APPROVED)

    # Index matches date.weekday(): Monday == 0 ... Sunday == 6
    WEEKDAY_FIELDS = (
        "monday_minutes",
        "tuesday_minutes",
        "wednesday_minutes",
        "thursday_minutes",
        "friday_minutes",
        "saturday_minutes",
        "sunday_minutes",
    )
    WEEKDAY_LABELS = ("Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo")

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="jobs", verbose_name="usuário"
    )
    company = models.ForeignKey(
        Company, on_delete=models.PROTECT, related_name="jobs", verbose_name="empresa"
    )
    role = models.CharField("papel", max_length=10, choices=Role.choices, default=Role.EMPLOYEE)
    status = models.CharField(
        "situação", max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True
    )
    role_title = models.CharField("cargo/função", max_length=120, blank=True)
    hourly_rate = models.DecimalField(
        "valor-hora", max_digits=10, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal("0"))],
    )

    monday_minutes = models.IntegerField("segunda (min)", default=480, validators=DAY_MINUTES_VALIDATORS)
    tuesday_minutes = models.IntegerField("terça (min)", default=480, validators=DAY_MINUTES_VALIDATORS)
    wednesday_minutes = models.IntegerField("quarta (min)", default=480, validators=DAY_MINUTES_VALIDATORS)
    thursday_minutes = models.IntegerField("quinta (min)", default=480, validators=DAY_MINUTES_VALIDATORS)
    friday_minutes = models.IntegerField("sexta (min)", default=480, validators=DAY_MINUTES_VALIDATORS)
    saturday_minutes = models.IntegerField("sábado (min)", default=0, validators=DAY_MINUTES_VALIDATORS)
    sunday_minutes = models.IntegerField("domingo (min)", default=0, validators=DAY_MINUTES_VALIDATORS)

    start_date = models.DateField("início", auto_now_add=True)
    end_date = models.DateField("término", null=True, blank=True)

    objects = JobQuerySet.as_manager()

    class Meta:
        ordering = ["company__name", "-start_date"]
        verbose_name = "vínculo"
        verbose_name_plural = "vínculos"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "company"],
                condition=Q(status__in=["PENDING", "APPROVED"]),
                name="unique_active_job_per_user_company",
                violation_error_message="Já existe um vínculo ativo ou pendente com esta empresa.",
            )
        ]

    def __str__(self) -> str:
        return f"{self.user} @ {self.company} ({self.get_status_display()})"

    # ---- schedule helpers ------------------------------------------------- #
    def get_expected_minutes_for_date(self, day: date) -> int:
        """Expected workload (minutes) for the weekday of `day`."""
        return getattr(self, self.WEEKDAY_FIELDS[day.weekday()])

    @property
    def weekly_minutes(self) -> int:
        return sum(getattr(self, f) for f in self.WEEKDAY_FIELDS)

    @property
    def schedule(self) -> list[tuple[str, int]]:
        return [(label, getattr(self, f)) for label, f in zip(self.WEEKDAY_LABELS, self.WEEKDAY_FIELDS)]

    def is_in_effect_on(self, day: date) -> bool:
        if self.start_date and day < self.start_date:
            return False
        if self.end_date and day > self.end_date:
            return False
        return True

    def save(self, *args, **kwargs):
        """
        Before a schedule change is stored, freeze the target of every past day that
        has no snapshot yet using the schedule that was in force until now, so the
        change only affects today onwards.
        """
        update_fields = kwargs.get("update_fields")
        schedule_may_change = self.pk and (update_fields is None or set(update_fields) & set(self.WEEKDAY_FIELDS))
        with transaction.atomic():
            if schedule_may_change:
                previous = type(self).objects.filter(pk=self.pk).first()
                if previous and any(getattr(previous, f) != getattr(self, f) for f in self.WEEKDAY_FIELDS):
                    previous.freeze_past_targets()
            super().save(*args, **kwargs)

    def freeze_past_targets(self, until: date | None = None) -> int:
        """Snapshot this instance's schedule on every in-effect day before `until` (default: today) still unfrozen."""
        if not self.start_date:
            return 0
        last = (until or timezone.localdate()) - timedelta(days=1)
        if self.end_date:
            last = min(last, self.end_date)
        if last < self.start_date:
            return 0
        days = [self.start_date + timedelta(days=i) for i in range((last - self.start_date).days + 1)]
        return DailyWorkload.objects.freeze(self, days)


    # ---- state helpers ---------------------------------------------------- #
    @property
    def is_owner(self) -> bool:
        return self.role == self.Role.OWNER

    @property
    def is_approved(self) -> bool:
        return self.status == self.Status.APPROVED

    def archive(self):
        self.status = self.Status.ARCHIVED
        if not self.end_date:
            self.end_date = timezone.localdate()
        self.save(update_fields=["status", "end_date"])


# --------------------------------------------------------------------------- #
# DailyWorkload (snapshot of the day's target)
# --------------------------------------------------------------------------- #
class DailyWorkloadManager(models.Manager):
    def freeze(self, job: "Job", days) -> int:
        """
        Store the job's *current* weekday target for each day in `days` that has no
        snapshot yet. Never overwrites an existing snapshot. Returns how many were created.
        """
        days = set(days)
        if not days:
            return 0
        existing = set(self.filter(job=job, date__in=days).values_list("date", flat=True))
        missing = sorted(days - existing)
        self.bulk_create(
            [self.model(job=job, date=d, expected_minutes=job.get_expected_minutes_for_date(d)) for d in missing],
            ignore_conflicts=True,  # a concurrent request may have frozen the same day
            batch_size=500,
        )
        return len(missing)

    def for_period(self, job: "Job", first_day: date, last_day: date) -> dict[date, int]:
        return dict(
            self.filter(job=job, date__range=(first_day, last_day), expected_minutes__isnull=False).values_list(
                "date", "expected_minutes"
            )
        )


class DailyWorkload(models.Model):
    """
    Target (minutes) of one job on one day, frozen when the day gets its first punch
    or absence, or when the schedule is changed. A day without a row (or with NULL)
    is a legacy day: its target falls back to the job's current weekday schedule.
    """

    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name="daily_workloads", verbose_name="vínculo")
    date = models.DateField("dia")
    expected_minutes = models.IntegerField(
        "carga horária esperada (min)", null=True, blank=True, validators=DAY_MINUTES_VALIDATORS
    )
    captured_at = models.DateTimeField("capturada em", auto_now_add=True)

    objects = DailyWorkloadManager()

    class Meta:
        ordering = ["job", "date"]
        verbose_name = "carga horária do dia"
        verbose_name_plural = "cargas horárias dos dias"
        constraints = [models.UniqueConstraint(fields=["job", "date"], name="unique_daily_workload_per_job_day")]

    def __str__(self) -> str:
        return f"{self.job} {self.date:%d/%m/%Y}: {self.expected_minutes} min"


# --------------------------------------------------------------------------- #
# TimeEntry (immutable punch)
# --------------------------------------------------------------------------- #
class TimeEntryQuerySet(models.QuerySet):
    def active(self):
        """Entries that count for worked hours (not cancelled)."""
        return self.filter(is_cancelled=False)


class TimeEntry(models.Model):
    class EntryType(models.TextChoices):
        IN = "IN", "Entrada"
        OUT = "OUT", "Saída"

    # v1: job|type|ts|lat|lon (+photo)                  -> entries created before manual time existed
    # v2: job|type|ts|recorded|manual|lat|lon (+photo)  -> current
    CURRENT_HASH_VERSION = 2
    # Below this difference a "manual" time is treated as the current time.
    MANUAL_TIME_THRESHOLD_SECONDS = 60

    job = models.ForeignKey(Job, on_delete=models.PROTECT, related_name="entries", verbose_name="vínculo")
    timestamp = models.DateTimeField(
        "horário registrado",
        db_index=True,
        help_text="Horário que vale para a jornada. Igual a recorded_at, salvo ajuste manual permitido pela empresa.",
    )
    recorded_at = models.DateTimeField("recebido pelo servidor em", auto_now_add=True)
    is_manual_time = models.BooleanField("horário informado manualmente", default=False)
    entry_type = models.CharField("tipo", max_length=3, choices=EntryType.choices)
    latitude = models.DecimalField("latitude", max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField("longitude", max_digits=9, decimal_places=6, null=True, blank=True)
    photo = models.ImageField("foto", upload_to="punches/%Y/%m/%d/", blank=True)
    audit_hash = models.CharField("hash de auditoria (SHA-256)", max_length=64, editable=False, blank=True)
    audit_hash_version = models.PositiveSmallIntegerField(
        "versão do hash", default=CURRENT_HASH_VERSION, editable=False
    )
    notes = models.CharField("observação", max_length=255, blank=True)

    # Cancellation (soft delete). Not part of audit_hash: the original record and
    # its hash stay intact; the cancellation is an additional, e-mailed event.
    is_cancelled = models.BooleanField(default=False, verbose_name="Anulado", db_index=True)
    cancelled_at = models.DateTimeField("anulado em", null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cancelled_entries",
        verbose_name="anulado por",
    )
    cancellation_reason = models.CharField(max_length=255, blank=True, verbose_name="Motivo da anulação")

    objects = TimeEntryQuerySet.as_manager()

    class Meta:
        ordering = ["timestamp", "pk"]
        verbose_name = "registro de ponto"
        verbose_name_plural = "registros de ponto"
        indexes = [models.Index(fields=["job", "timestamp"], name="timeentry_job_ts_idx")]

    def __str__(self) -> str:
        return f"{self.get_entry_type_display()} {timezone.localtime(self.timestamp):%d/%m/%Y %H:%M:%S}"

    # ---- immutability ----------------------------------------------------- #
    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Registros de ponto são imutáveis e não podem ser alterados.")
        use_server_time = self.timestamp is None
        if use_server_time:
            self.is_manual_time = False
            self.timestamp = timezone.now()  # placeholder, aligned with recorded_at below
        self.audit_hash_version = self.CURRENT_HASH_VERSION
        with transaction.atomic():
            # `recorded_at` (auto_now_add) and the stored photo only exist after
            # the insert, so the official time and the hash are finalized next.
            super().save(*args, **kwargs)
            if use_server_time:
                self.timestamp = self.recorded_at
            self.audit_hash = self.compute_audit_hash()
            type(self).objects.filter(pk=self.pk).update(timestamp=self.timestamp, audit_hash=self.audit_hash)
            # First punch of the day freezes the day's target (no-op for later punches).
            DailyWorkload.objects.freeze(self.job, [timezone.localdate(self.timestamp)])

    def delete(self, *args, **kwargs):
        raise ValidationError("Registros de ponto são imutáveis e não podem ser excluídos. Use a anulação.")

    def cancel(self, *, by=None, reason: str = "") -> bool:
        """
        Marks the entry as cancelled (the only change ever allowed on a punch).
        Atomic and idempotent: returns False if it was already cancelled.
        """
        now = timezone.now()
        reason = (reason or "").strip()[:255]
        updated = type(self).objects.filter(pk=self.pk, is_cancelled=False).update(
            is_cancelled=True, cancelled_at=now, cancelled_by=by, cancellation_reason=reason
        )
        if updated:
            self.is_cancelled, self.cancelled_at, self.cancelled_by, self.cancellation_reason = True, now, by, reason
        return bool(updated)

    # ---- audit hash ------------------------------------------------------- #
    @staticmethod
    def _fmt_coord(value) -> str:
        return "" if value is None else f"{Decimal(value):.6f}"

    @staticmethod
    def _fmt_dt(value) -> str:
        return value.astimezone(dt_timezone.utc).isoformat(timespec="microseconds")

    def audit_payload(self) -> str:
        parts = [f"job={self.job_id}", f"type={self.entry_type}", f"ts={self._fmt_dt(self.timestamp)}"]
        if self.audit_hash_version >= 2:
            parts += [f"recorded={self._fmt_dt(self.recorded_at)}", f"manual={int(self.is_manual_time)}"]
        parts += [f"lat={self._fmt_coord(self.latitude)}", f"lon={self._fmt_coord(self.longitude)}"]
        return "|".join(parts)

    def compute_audit_hash(self) -> str:
        """SHA-256 over job, type, registered + received times, manual flag, coordinates and photo bytes."""
        digest = hashlib.sha256(self.audit_payload().encode("utf-8"))
        if self.photo:
            with self.photo.open("rb") as fh:
                for chunk in fh.chunks():
                    digest.update(chunk)
        return digest.hexdigest()

    def verify_audit_hash(self) -> bool:
        try:
            return bool(self.audit_hash) and hmac.compare_digest(self.audit_hash, self.compute_audit_hash())
        except (OSError, ValueError):
            return False

    # ---- convenience ------------------------------------------------------ #
    @property
    def manual_offset_minutes(self) -> int:
        """Registered time minus received time, in minutes (negative = backdated)."""
        return round((self.timestamp - self.recorded_at).total_seconds() / 60)

    @property
    def has_location(self) -> bool:
        return self.latitude is not None and self.longitude is not None

    @property
    def maps_url(self) -> str:
        if not self.has_location:
            return ""
        return f"https://www.google.com/maps?q={self._fmt_coord(self.latitude)},{self._fmt_coord(self.longitude)}"


# --------------------------------------------------------------------------- #
# Absence (day off, vacation, holiday, medical certificate, time-off)
# --------------------------------------------------------------------------- #
class AbsenceQuerySet(models.QuerySet):
    def overlapping(self, first_day: date, last_day: date):
        return self.filter(start_date__lte=last_day, end_date__gte=first_day)


class Absence(models.Model):
    """
    An absence on one or more days of a job.

    * deduct_from_bank=False (default): the period is *excused* (abonado): that
      part of the daily target is considered fulfilled and creates no debit.
    * deduct_from_bank=True: the period is NOT excused, so the missing hours are
      debited from the hour bank (compensation of accumulated hours).
    """

    class Type(models.TextChoices):
        DISPENSA = "DISPENSA", "Dispensa"
        FERIAS = "FERIAS", "Férias"
        FERIADO = "FERIADO", "Feriado"
        ATESTADO = "ATESTADO", "Declaração / Atestado médico"
        FOLGA = "FOLGA", "Folga (banco de horas / compensação)"

    # Types that only make sense for whole days.
    FULL_DAY_ONLY = (Type.FERIAS, Type.FERIADO)
    # Types whose "deduct from bank" switch starts ON in the form.
    DEDUCT_BY_DEFAULT = (Type.FOLGA,)
    SHORT_LABELS = {
        Type.DISPENSA: "Dispensa",
        Type.FERIAS: "Férias",
        Type.FERIADO: "Feriado",
        Type.ATESTADO: "Atestado",
        Type.FOLGA: "Folga",
    }

    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name="absences", verbose_name="vínculo")
    absence_type = models.CharField("tipo de ausência", max_length=10, choices=Type.choices)
    is_full_day = models.BooleanField("dia inteiro", default=True)
    start_date = models.DateField("data início")
    end_date = models.DateField("data fim")
    # Only for partial absences (is_full_day=False, start_date == end_date).
    start_time = models.TimeField("hora início", null=True, blank=True)
    end_time = models.TimeField("hora fim", null=True, blank=True)
    deduct_from_bank = models.BooleanField(
        "descontar do banco de horas",
        default=False,
        help_text="Não: o período é abonado. Sim: as horas ausentes são descontadas do saldo.",
    )
    notes = models.CharField("observação", max_length=255, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="absences_created",
        verbose_name="lançada por",
    )
    created_at = models.DateTimeField("lançada em", auto_now_add=True)

    objects = AbsenceQuerySet.as_manager()

    class Meta:
        ordering = ["start_date", "start_time", "pk"]
        verbose_name = "ausência"
        verbose_name_plural = "ausências"
        indexes = [models.Index(fields=["job", "start_date", "end_date"], name="absence_job_period_idx")]
        constraints = [
            models.CheckConstraint(condition=Q(end_date__gte=models.F("start_date")), name="absence_end_after_start"),
            models.CheckConstraint(
                condition=Q(is_full_day=True, start_time__isnull=True, end_time__isnull=True)
                | Q(
                    is_full_day=False,
                    start_date=models.F("end_date"),
                    start_time__isnull=False,
                    end_time__gt=models.F("start_time"),
                ),
                name="absence_partial_has_times",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_absence_type_display()} {self.period_label}"

    @property
    def period_label(self) -> str:
        if not self.is_full_day:
            return f"{self.start_date:%d/%m/%Y} {self.start_time:%H:%M}–{self.end_time:%H:%M}"
        if self.start_date == self.end_date:
            return f"{self.start_date:%d/%m/%Y}"
        return f"{self.start_date:%d/%m/%Y} a {self.end_date:%d/%m/%Y}"

    @property
    def short_label(self) -> str:
        return self.SHORT_LABELS.get(self.absence_type, self.get_absence_type_display())

    @property
    def partial_minutes(self) -> int:
        """Length of a partial absence in minutes (0 for full-day ones)."""
        if self.is_full_day or not (self.start_time and self.end_time):
            return 0
        start = self.start_time.hour * 60 + self.start_time.minute
        end = self.end_time.hour * 60 + self.end_time.minute
        return max(0, end - start)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            super().save(*args, **kwargs)
            # Launching an absence freezes the target of the days it covers.
            DailyWorkload.objects.freeze(self.job, self.days())

    def days(self) -> list[date]:
        return [self.start_date + timedelta(days=i) for i in range((self.end_date - self.start_date).days + 1)]

    def covers(self, day: date) -> bool:
        return self.start_date <= day <= self.end_date

    def minutes_on(self, day: date, expected: int) -> int:
        """Minutes of the day's target this absence covers (never more than the target)."""
        if not self.covers(day) or expected <= 0:
            return 0
        return expected if self.is_full_day else min(self.partial_minutes, expected)
