import shutil
import tempfile
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal
from io import BytesIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from . import services
from .models import Absence, Company, DailyWorkload, Job, TimeEntry

User = get_user_model()
MEDIA = tempfile.mkdtemp()


def make_image_bytes(size=(3000, 2000)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, (200, 50, 50)).save(buf, format="PNG")
    return buf.getvalue()


def create_entry_at(job, when, entry_type):
    with mock.patch("django.utils.timezone.now", return_value=when):
        return TimeEntry.objects.create(job=job, entry_type=entry_type)


@override_settings(MEDIA_ROOT=MEDIA, PUNCH_MIN_INTERVAL_SECONDS=0)
class TimesheetTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        self.owner = User.objects.create_user("owner", "owner@example.com", "pw-12345!")
        self.worker = User.objects.create_user("worker", "worker@example.com", "pw-12345!")
        self.company = Company.objects.create(name="Acme", created_by=self.owner, audit_email="rh@acme.test")
        self.owner_job = Job.objects.create(
            user=self.owner, company=self.company, role=Job.Role.OWNER, status=Job.Status.APPROVED
        )

    # ---- models ----------------------------------------------------------- #
    def test_invite_code_generated(self):
        self.assertRegex(self.company.invite_code, r"^[A-Z0-9]{8}$")

    def test_expected_minutes_by_weekday(self):
        self.assertEqual(self.owner_job.get_expected_minutes_for_date(date(2026, 11, 23)), 480)  # Monday
        self.assertEqual(self.owner_job.get_expected_minutes_for_date(date(2026, 11, 29)), 0)  # Sunday

    def test_one_active_job_per_company(self):
        Job.objects.create(user=self.worker, company=self.company)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Job.objects.create(user=self.worker, company=self.company)

    def test_archived_job_allows_new_one(self):
        job = Job.objects.create(user=self.worker, company=self.company, status=Job.Status.APPROVED)
        job.archive()
        Job.objects.create(user=self.worker, company=self.company)  # no error
        self.assertEqual(Job.objects.filter(user=self.worker).count(), 2)

    def test_entry_hash_and_immutability(self):
        entry = TimeEntry.objects.create(
            job=self.owner_job, entry_type="IN", latitude=Decimal("-23.550520"), longitude=Decimal("-46.633308")
        )
        entry.refresh_from_db()
        self.assertEqual(len(entry.audit_hash), 64)
        self.assertTrue(entry.verify_audit_hash())
        entry.latitude = Decimal("0")
        self.assertFalse(entry.verify_audit_hash())
        with self.assertRaises(ValidationError):
            entry.save()
        with self.assertRaises(ValidationError):
            entry.delete()

    # ---- balance ---------------------------------------------------------- #
    def test_daily_balance(self):
        tz = timezone.get_current_timezone()
        day = date(2026, 11, 23)  # Monday, 480 expected
        self.owner_job.start_date = day - timedelta(days=30)
        self.owner_job.save()
        at = lambda h, m=0: timezone.make_aware(datetime(2026, 11, 23, h, m), tz)
        create_entry_at(self.owner_job, at(8), "IN")
        create_entry_at(self.owner_job, at(12), "OUT")
        create_entry_at(self.owner_job, at(13), "IN")
        create_entry_at(self.owner_job, at(17, 30), "OUT")
        [row] = services.daily_summaries(self.owner_job, day, day, now=at(23))
        self.assertEqual(row.worked, 510)
        self.assertEqual(row.expected, 480)
        self.assertEqual(row.balance, 30)

    def test_overnight_shift_split_across_days(self):
        tz = timezone.get_current_timezone()
        self.owner_job.start_date = date(2026, 11, 1)
        self.owner_job.save()
        create_entry_at(self.owner_job, timezone.make_aware(datetime(2026, 11, 23, 22), tz), "IN")
        create_entry_at(self.owner_job, timezone.make_aware(datetime(2026, 11, 24, 3), tz), "OUT")
        rows = services.daily_summaries(
            self.owner_job, date(2026, 11, 23), date(2026, 11, 24), now=timezone.make_aware(datetime(2026, 11, 25), tz)
        )
        self.assertEqual([r.worked for r in rows], [120, 180])

    def test_forgotten_out_counts_zero_and_allows_new_in(self):
        tz = timezone.get_current_timezone()
        old = timezone.make_aware(datetime(2026, 11, 20, 8), tz)
        create_entry_at(self.owner_job, old, "IN")
        now = old + timedelta(days=3)
        self.assertEqual(services.next_entry_type(self.owner_job, now), "IN")
        rows = services.daily_summaries(self.owner_job, date(2026, 11, 20), date(2026, 11, 22), now=now)
        self.assertEqual(sum(r.worked for r in rows), 0)

    # ---- flows ------------------------------------------------------------ #
    def test_signup_requires_email(self):
        resp = self.client.post(
            reverse("signup"),
            {"username": "new", "first_name": "Ana", "email": "", "password1": "Sup3r-Secret!", "password2": "Sup3r-Secret!"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(User.objects.filter(username="new").exists())

    def test_create_company_makes_owner_job(self):
        self.client.force_login(self.worker)
        self.client.post(reverse("timesheet:company_create"), {"company-name": "Freela"})
        job = Job.objects.get(user=self.worker, company__name="Freela")
        self.assertEqual((job.role, job.status), (Job.Role.OWNER, Job.Status.APPROVED))

    def test_apply_and_approve(self):
        self.client.force_login(self.worker)
        self.client.post(reverse("timesheet:job_apply"), {"apply-invite_code": self.company.invite_code.lower()})
        job = Job.objects.get(user=self.worker, company=self.company)
        self.assertEqual(job.status, Job.Status.PENDING)
        # worker can't approve
        resp = self.client.post(reverse("timesheet:job_decide", args=[job.pk, "approve"]))
        self.assertEqual(resp.status_code, 404)
        self.client.force_login(self.owner)
        resp = self.client.post(reverse("timesheet:job_decide", args=[job.pk, "approve"]), HTTP_HX_REQUEST="true")
        self.assertContains(resp, "Aprovado")
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.APPROVED)

    def test_punch_htmx_with_photo_sends_emails(self):
        self.client.force_login(self.owner)
        photo = SimpleUploadedFile("p.png", make_image_bytes(), content_type="image/png")
        resp = self.client.post(
            reverse("timesheet:punch"),
            {"job": self.owner_job.pk, "latitude": "-23.5505199", "longitude": "-46.6333094", "send_copy": "1", "photo": photo},
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Entrada registrada")
        entry = TimeEntry.objects.get()
        self.assertEqual(entry.entry_type, "IN")
        self.assertEqual(entry.latitude, Decimal("-23.550520"))
        with Image.open(entry.photo.path) as img:
            self.assertLessEqual(max(img.size), 1280)
            self.assertEqual(img.format, "JPEG")
        self.assertTrue(entry.verify_audit_hash())
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.to, ["rh@acme.test", "owner@example.com"])
        self.assertIn(entry.audit_hash, msg.body)
        self.assertIn("google.com/maps?q=-23.550520,-46.633309", msg.body)
        self.assertEqual(len(msg.attachments), 1)

        # second punch is an OUT; no copy to user
        resp = self.client.post(reverse("timesheet:punch"), {"job": self.owner_job.pk}, HTTP_HX_REQUEST="true")
        self.assertContains(resp, "Saída registrada")
        self.assertEqual(mail.outbox[1].to, ["rh@acme.test"])

    def test_cannot_punch_on_foreign_or_pending_job(self):
        pending = Job.objects.create(user=self.worker, company=self.company)
        self.client.force_login(self.worker)
        resp = self.client.post(reverse("timesheet:punch"), {"job": pending.pk})
        self.assertEqual(resp.status_code, 404)
        resp = self.client.post(reverse("timesheet:punch"), {"job": self.owner_job.pk})
        self.assertEqual(resp.status_code, 404)

    def test_pages_render(self):
        self.client.force_login(self.owner)
        TimeEntry.objects.create(job=self.owner_job, entry_type="IN")
        for url in (
            reverse("timesheet:dashboard"),
            reverse("timesheet:jobs"),
            reverse("timesheet:company_detail", args=[self.company.pk]),
            reverse("timesheet:job_schedule", args=[self.owner_job.pk]),
            reverse("timesheet:job_report", args=[self.owner_job.pk]),
        ):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_last_owner_cannot_archive(self):
        self.client.force_login(self.owner)
        self.client.post(reverse("timesheet:job_archive", args=[self.owner_job.pk]))
        self.owner_job.refresh_from_db()
        self.assertEqual(self.owner_job.status, Job.Status.APPROVED)

    def test_receipt_utc_line_is_really_utc(self):
        entry = TimeEntry.objects.create(job=self.owner_job, entry_type="IN")
        services.send_punch_receipt(entry, copy_to_user=False)
        utc_text = entry.timestamp.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        self.assertIn(f"Registrado (UTC):   {utc_text}", mail.outbox[0].body)
        self.assertIn(f"Recebido (UTC):     {utc_text}", mail.outbox[0].body)

    def test_web_manifest_uses_app_name(self):
        with self.settings(APP_NAME="MeuPonto"):
            data = self.client.get(reverse("web_manifest")).json()
        self.assertEqual(data["name"], "MeuPonto")
        self.assertEqual(data["display"], "standalone")

    def test_base_has_pwa_meta(self):
        resp = self.client.get(reverse("login"))
        for needle in ('name="apple-mobile-web-app-capable"', 'name="theme-color"', 'rel="manifest"', 'viewport-fit=cover'):
            self.assertContains(resp, needle)

    # ---- company punch policy -------------------------------------------- #
    def _punch(self, **data):
        self.client.force_login(self.owner)
        return self.client.post(reverse("timesheet:punch"), {"job": self.owner_job.pk, **data}, HTTP_HX_REQUEST="true")

    def test_policy_defaults_allow_punch_without_gps_or_photo(self):
        self.assertFalse(self.company.require_location or self.company.require_photo)
        resp = self._punch()
        self.assertContains(resp, "Entrada registrada")
        self.assertContains(resp, "Localização <b class=\"font-semibold\">opcional")

    def test_required_location_blocks_punch_without_coordinates(self):
        self.company.require_location = True
        self.company.save()
        resp = self._punch(latitude="-23.5")  # only one coordinate counts as missing
        self.assertContains(resp, "exige localização ativa")
        self.assertFalse(TimeEntry.objects.exists())
        resp = self._punch(latitude="-23.5", longitude="-46.6")
        self.assertContains(resp, "Entrada registrada")

    def test_required_photo_blocks_punch_without_photo(self):
        self.company.require_photo = True
        self.company.save()
        resp = self._punch()
        self.assertContains(resp, "exige uma foto")
        self.assertContains(resp, 'data-require-photo="1"')
        self.assertContains(resp, "required aria-required")
        self.assertFalse(TimeEntry.objects.exists())
        photo = SimpleUploadedFile("p.png", make_image_bytes((50, 50)), content_type="image/png")
        resp = self._punch(photo=photo)
        self.assertContains(resp, "Entrada registrada")

    def test_owner_can_toggle_policy(self):
        self.client.force_login(self.owner)
        self.client.post(
            reverse("timesheet:company_detail", args=[self.company.pk]),
            {"company-name": "Acme", "company-require_photo": "on"},
        )
        self.company.refresh_from_db()
        self.assertTrue(self.company.require_photo)
        self.assertFalse(self.company.require_location)
        # non-owner cannot reach the edit form
        self.client.force_login(self.worker)
        resp = self.client.post(
            reverse("timesheet:company_detail", args=[self.company.pk]),
            {"company-name": "Hacked", "company-require_location": "on"},
        )
        self.assertEqual(resp.status_code, 404)

    # ---- manual time ------------------------------------------------------ #
    def _allow_manual(self, tolerance=0):
        self.company.allow_manual_time = True
        self.company.manual_time_tolerance_minutes = tolerance
        self.company.save()

    @staticmethod
    def _iso(dt):
        return dt.astimezone(dt_timezone.utc).isoformat()

    def test_server_time_entry_has_equal_timestamps(self):
        entry = TimeEntry.objects.create(job=self.owner_job, entry_type="IN")
        entry.refresh_from_db()
        self.assertEqual(entry.timestamp, entry.recorded_at)
        self.assertFalse(entry.is_manual_time)
        self.assertEqual(entry.audit_hash_version, 2)
        self.assertIn("recorded=", entry.audit_payload())
        self.assertTrue(entry.verify_audit_hash())

    def test_manual_time_ignored_when_company_does_not_allow(self):
        resp = self._punch(custom_timestamp=self._iso(timezone.now() - timedelta(hours=2)))
        self.assertContains(resp, "Entrada registrada às")
        self.assertNotContains(resp, 'name="custom_timestamp"')
        entry = TimeEntry.objects.get()
        self.assertFalse(entry.is_manual_time)
        self.assertEqual(entry.timestamp, entry.recorded_at)

    def test_manual_time_within_tolerance(self):
        self._allow_manual(tolerance=15)
        wanted = timezone.now() - timedelta(minutes=10)
        resp = self._punch(custom_timestamp=self._iso(wanted))
        self.assertContains(resp, "Horário informado manualmente")
        entry = TimeEntry.objects.get()
        self.assertTrue(entry.is_manual_time)
        self.assertEqual(entry.timestamp, wanted)
        self.assertGreater(entry.recorded_at, entry.timestamp)
        self.assertTrue(entry.verify_audit_hash())
        body = mail.outbox[0].body
        self.assertIn("HORÁRIO INFORMADO MANUALMENTE", body)
        self.assertIn("Recebido pelo servidor", body)
        self.assertIn("MANUAL", mail.outbox[0].subject)

    def test_manual_time_beyond_tolerance_is_blocked(self):
        self._allow_manual(tolerance=15)
        resp = self._punch(custom_timestamp=self._iso(timezone.now() - timedelta(minutes=40)))
        self.assertContains(resp, "excede a tolerância máxima de 15 minutos")
        self.assertFalse(TimeEntry.objects.exists())
        # also blocks the future
        resp = self._punch(custom_timestamp=self._iso(timezone.now() + timedelta(minutes=20)))
        self.assertContains(resp, "excede a tolerância")
        self.assertFalse(TimeEntry.objects.exists())

    def test_manual_time_unlimited_when_tolerance_zero(self):
        self._allow_manual(tolerance=0)
        wanted = timezone.now() - timedelta(days=3)
        self._punch(custom_timestamp=self._iso(wanted))
        entry = TimeEntry.objects.get()
        self.assertTrue(entry.is_manual_time)
        self.assertEqual(entry.timestamp, wanted)

    def test_manual_time_under_one_minute_is_not_manual(self):
        self._allow_manual(tolerance=5)
        self._punch(custom_timestamp=self._iso(timezone.now() - timedelta(seconds=40)))
        entry = TimeEntry.objects.get()
        self.assertFalse(entry.is_manual_time)
        self.assertEqual(entry.timestamp, entry.recorded_at)

    def test_worked_hours_use_registered_timestamp(self):
        tz = timezone.get_current_timezone()
        day = timezone.localdate() - timedelta(days=1)
        self.owner_job.start_date = day - timedelta(days=5)
        self.owner_job.save()
        TimeEntry.objects.create(job=self.owner_job, entry_type="IN", is_manual_time=True,
                                 timestamp=timezone.make_aware(datetime.combine(day, datetime.min.time()).replace(hour=8), tz))
        TimeEntry.objects.create(job=self.owner_job, entry_type="OUT", is_manual_time=True,
                                 timestamp=timezone.make_aware(datetime.combine(day, datetime.min.time()).replace(hour=12), tz))
        [row] = services.daily_summaries(self.owner_job, day, day)
        self.assertEqual(row.worked, 240)

    def test_backdated_punch_type_uses_state_at_that_time(self):
        self._allow_manual(tolerance=0)
        now = timezone.now()
        create_entry_at(self.owner_job, now - timedelta(hours=2), "IN")
        # a punch registered 3h ago happens before that IN -> it is an IN too
        self.assertEqual(services.next_entry_type(self.owner_job, now - timedelta(hours=3)), "IN")
        self.assertEqual(services.next_entry_type(self.owner_job, now), "OUT")

    def test_legacy_v1_hash_still_verifies(self):
        entry = TimeEntry.objects.create(job=self.owner_job, entry_type="IN")
        entry.audit_hash_version = 1
        legacy = entry.compute_audit_hash()
        TimeEntry.objects.filter(pk=entry.pk).update(audit_hash_version=1, audit_hash=legacy)
        entry.refresh_from_db()
        self.assertNotIn("recorded=", entry.audit_payload())
        self.assertTrue(entry.verify_audit_hash())

    def test_owner_can_set_manual_time_policy(self):
        self.client.force_login(self.owner)
        self.client.post(
            reverse("timesheet:company_detail", args=[self.company.pk]),
            {"company-name": "Acme", "company-allow_manual_time": "on", "company-manual_time_tolerance_minutes": "15"},
        )
        self.company.refresh_from_db()
        self.assertTrue(self.company.allow_manual_time)
        self.assertEqual(self.company.manual_time_tolerance_minutes, 15)
        resp = self.client.get(reverse("timesheet:dashboard"))
        self.assertContains(resp, 'type="datetime-local"')
        self.assertContains(resp, "Tolerância de ajuste: até 15 min")

    # ---- cancellation ----------------------------------------------------- #
    def _worker_job(self):
        return Job.objects.create(user=self.worker, company=self.company, status=Job.Status.APPROVED)

    def test_cancel_keeps_record_and_hash_and_stops_counting(self):
        tz = timezone.get_current_timezone()
        day = timezone.localdate() - timedelta(days=1)
        self.owner_job.start_date = day - timedelta(days=5)
        self.owner_job.save()
        at = lambda h: timezone.make_aware(datetime.combine(day, datetime.min.time()).replace(hour=h), tz)
        create_entry_at(self.owner_job, at(8), "IN")
        wrong = create_entry_at(self.owner_job, at(9), "OUT")
        create_entry_at(self.owner_job, at(10), "IN")
        create_entry_at(self.owner_job, at(12), "OUT")
        # 8-9 + 10-12 = 180; after cancelling the 9h OUT -> 8-12 (duplicate IN ignored) = 240
        self.assertEqual(services.daily_summaries(self.owner_job, day, day)[0].worked, 180)
        self.assertTrue(wrong.cancel(by=self.owner, reason="engano"))
        self.assertFalse(wrong.cancel(by=self.owner))  # idempotent
        self.assertEqual(services.daily_summaries(self.owner_job, day, day)[0].worked, 240)
        wrong.refresh_from_db()
        self.assertTrue(wrong.is_cancelled)
        self.assertEqual(wrong.cancelled_by, self.owner)
        self.assertTrue(wrong.verify_audit_hash())
        self.assertEqual(TimeEntry.objects.count(), 4)
        listed = services.daily_summaries(self.owner_job, day, day, include_cancelled=True)[0]
        self.assertEqual((len(listed.entries), listed.cancelled_count), (4, 1))

    def test_cancelled_entry_frees_next_type(self):
        self.client.force_login(self.owner)
        entry = TimeEntry.objects.create(job=self.owner_job, entry_type="IN")
        self.assertEqual(services.next_entry_type(self.owner_job), "OUT")
        entry.cancel(by=self.owner)
        self.assertEqual(services.next_entry_type(self.owner_job), "IN")
        self.assertIsNone(services.seconds_since_last_punch(self.owner_job))

    def test_cancel_via_htmx_dashboard_rerenders_and_emails(self):
        self.client.force_login(self.owner)
        entry = TimeEntry.objects.create(job=self.owner_job, entry_type="IN")
        resp = self.client.post(
            reverse("timesheet:entry_cancel", args=[entry.pk]),
            {"source": "dashboard", "reason": "teste"},
            HTTP_HX_REQUEST="true",
        )
        self.assertContains(resp, "Registro anulado")
        self.assertContains(resp, "Registrar Entrada")  # balance/state recalculated
        self.assertNotContains(resp, "line-through decoration")  # hidden by default
        entry.refresh_from_db()
        self.assertTrue(entry.is_cancelled)
        self.assertEqual(entry.cancellation_reason, "teste")
        msg = mail.outbox[-1]
        self.assertIn("ANULADO", msg.subject)
        self.assertEqual(msg.to, ["rh@acme.test", "owner@example.com"])
        self.assertIn(entry.audit_hash, msg.body)
        self.assertIn("Motivo:         teste", msg.body)
        # toggle shows it struck through
        resp = self.client.get(reverse("timesheet:punch_area"), {"job": self.owner_job.pk, "show_cancelled": "1"})
        self.assertContains(resp, "line-through decoration")
        self.assertContains(resp, ">Anulado<")

    def test_employee_cancel_respects_company_flag(self):
        job = self._worker_job()
        entry = TimeEntry.objects.create(job=job, entry_type="IN")
        self.client.force_login(self.worker)
        self.company.allow_employee_delete = False
        self.company.save()
        resp = self.client.post(reverse("timesheet:entry_cancel", args=[entry.pk]), {"source": "dashboard"}, HTTP_HX_REQUEST="true")
        self.assertEqual(resp.status_code, 403)
        entry.refresh_from_db()
        self.assertFalse(entry.is_cancelled)
        page = self.client.get(reverse("timesheet:dashboard"))
        self.assertNotContains(page, "Tem certeza que deseja anular")
        # owner can always cancel (from the report -> HX-Refresh)
        self.client.force_login(self.owner)
        resp = self.client.post(reverse("timesheet:entry_cancel", args=[entry.pk]), {"source": "report"}, HTTP_HX_REQUEST="true")
        self.assertEqual(resp["HX-Refresh"], "true")
        entry.refresh_from_db()
        self.assertTrue(entry.is_cancelled)
        self.assertEqual(entry.cancelled_by, self.owner)

    def test_employee_can_cancel_own_when_allowed_but_not_others(self):
        job = self._worker_job()
        own = TimeEntry.objects.create(job=job, entry_type="IN")
        owners = TimeEntry.objects.create(job=self.owner_job, entry_type="IN")
        self.client.force_login(self.worker)
        resp = self.client.post(reverse("timesheet:entry_cancel", args=[owners.pk]), HTTP_HX_REQUEST="true")
        self.assertEqual(resp.status_code, 404)
        self.client.post(reverse("timesheet:entry_cancel", args=[own.pk]), {"source": "dashboard"}, HTTP_HX_REQUEST="true")
        own.refresh_from_db()
        self.assertTrue(own.is_cancelled)

    def test_report_toggle_lists_cancelled(self):
        self.client.force_login(self.owner)
        entry = TimeEntry.objects.create(job=self.owner_job, entry_type="IN")
        entry.cancel(by=self.owner, reason="x")
        url = reverse("timesheet:job_report", args=[self.owner_job.pk])
        self.assertNotContains(self.client.get(url), ">Anulado<")
        resp = self.client.get(url, {"show_cancelled": "1"})
        self.assertContains(resp, ">Anulado<")
        self.assertContains(resp, "Mostrar anulados (1)")


@override_settings(MEDIA_ROOT=MEDIA, PUNCH_MIN_INTERVAL_SECONDS=0)
class AbsenceTests(TestCase):
    MONDAY = date(2026, 11, 23)  # 480 min expected

    def setUp(self):
        self.tz = timezone.get_current_timezone()
        self.owner = User.objects.create_user("owner", "owner@example.com", "pw-12345!")
        self.company = Company.objects.create(name="Acme", created_by=self.owner)
        self.job = Job.objects.create(
            user=self.owner, company=self.company, role=Job.Role.OWNER, status=Job.Status.APPROVED
        )
        self.job.start_date = date(2026, 11, 1)
        self.job.save()

    def at(self, day, h, m=0):
        return timezone.make_aware(datetime(day.year, day.month, day.day, h, m), self.tz)

    def work(self, day, start_h, end_h):
        create_entry_at(self.job, self.at(day, start_h), "IN")
        create_entry_at(self.job, self.at(day, end_h), "OUT")

    def absence(self, **kw):
        kw.setdefault("absence_type", Absence.Type.DISPENSA)
        kw.setdefault("start_date", self.MONDAY)
        kw.setdefault("end_date", kw["start_date"])
        return Absence.objects.create(job=self.job, **kw)

    def row(self, day=None):
        day = day or self.MONDAY
        [row] = services.daily_summaries(self.job, day, day, now=self.at(day + timedelta(days=1), 12))
        return row

    # ---- calculation ------------------------------------------------------ #
    def test_full_day_excused_zeroes_the_target(self):
        self.absence(absence_type=Absence.Type.ATESTADO)
        row = self.row()
        self.assertEqual((row.expected, row.excused, row.target, row.balance), (480, 480, 0, 0))

    def test_full_day_deducted_debits_the_day_once(self):
        self.absence(absence_type=Absence.Type.FOLGA, deduct_from_bank=True)
        row = self.row()
        self.assertEqual((row.excused, row.deducted, row.target, row.balance), (0, 480, 480, -480))

    def test_partial_excused(self):
        self.work(self.MONDAY, 8, 14)  # 6h worked
        self.absence(is_full_day=False, start_time=datetime(1, 1, 1, 14).time(), end_time=datetime(1, 1, 1, 16).time())
        row = self.row()
        self.assertEqual((row.excused, row.target, row.balance), (120, 360, 0))

    def test_partial_deducted(self):
        self.work(self.MONDAY, 8, 14)
        self.absence(
            is_full_day=False, deduct_from_bank=True,
            start_time=datetime(1, 1, 1, 14).time(), end_time=datetime(1, 1, 1, 16).time(),
        )
        row = self.row()
        self.assertEqual((row.excused, row.deducted, row.balance), (0, 120, -120))

    def test_vacation_range_only_excuses_workdays(self):
        first, last = date(2026, 11, 23), date(2026, 11, 29)  # Mon..Sun
        self.absence(absence_type=Absence.Type.FERIAS, start_date=first, end_date=last)
        rows = services.daily_summaries(self.job, first, last, now=self.at(date(2026, 11, 30), 12))
        totals = services.totals_for(rows)
        self.assertEqual(totals.excused, 5 * 480)
        self.assertEqual(totals.balance, 0)
        self.assertTrue(all(r.absences for r in rows))

    def test_overlapping_absences_are_capped_and_excused_wins(self):
        self.absence(absence_type=Absence.Type.FERIADO)
        self.absence(absence_type=Absence.Type.FOLGA, deduct_from_bank=True)
        row = self.row()
        self.assertEqual((row.excused, row.deducted, row.balance), (480, 0, 0))

    def test_work_on_excused_day_is_credit(self):
        self.absence(absence_type=Absence.Type.FERIADO)
        self.work(self.MONDAY, 9, 11)
        self.assertEqual(self.row().balance, 120)

    # ---- form ------------------------------------------------------------- #
    def post_data(self, **kw):
        data = {"absence_type": "DISPENSA", "duration": "full", "start_date": "2026-11-23", "end_date": "", "notes": ""}
        data.update(kw)
        return data

    def test_form_single_full_day_fills_end_date(self):
        from .forms import AbsenceForm
        form = AbsenceForm(self.post_data(), job=self.job)
        self.assertTrue(form.is_valid(), form.errors)
        a = form.save()
        self.assertEqual((a.start_date, a.end_date, a.is_full_day, a.deduct_from_bank), (self.MONDAY, self.MONDAY, True, False))

    def test_form_partial_saves_times_and_ignores_range(self):
        from .forms import AbsenceForm
        form = AbsenceForm(
            self.post_data(duration="partial", date="2026-11-24", start_time="09:00", end_time="10:30",
                           start_date="2026-11-01", end_date="2026-11-30"),
            job=self.job,
        )
        self.assertTrue(form.is_valid(), form.errors)
        a = form.save()
        self.assertEqual((a.start_date, a.end_date, a.is_full_day, a.partial_minutes), (date(2026, 11, 24),) * 2 + (False, 90))

    def test_form_rejects_partial_vacation_and_bad_times(self):
        from .forms import AbsenceForm
        form = AbsenceForm(self.post_data(absence_type="FERIAS", duration="partial", date="2026-11-24",
                                          start_time="09:00", end_time="10:00"), job=self.job)
        self.assertIn("duration", form.errors)
        form = AbsenceForm(self.post_data(duration="partial", date="2026-11-24", start_time="10:00", end_time="09:00"), job=self.job)
        self.assertIn("end_time", form.errors)
        form = AbsenceForm(self.post_data(start_date="2026-11-24", end_date="2026-11-23"), job=self.job)
        self.assertIn("end_date", form.errors)

    # ---- views ------------------------------------------------------------ #
    def test_modal_get_and_htmx_post_refreshes(self):
        self.client.force_login(self.owner)
        url = reverse("timesheet:absence_new", args=[self.job.pk])
        r = self.client.get(url, headers={"HX-Request": "true"})
        self.assertContains(r, "data-modal")
        self.assertContains(r, 'data-deduct-default="FOLGA"')
        r = self.client.post(url, self.post_data(absence_type="FOLGA", deduct_from_bank="on"), headers={"HX-Request": "true"})
        self.assertEqual(r.status_code, 204)
        self.assertEqual(r["HX-Refresh"], "true")
        a = Absence.objects.get()
        self.assertTrue(a.deduct_from_bank)
        self.assertEqual(a.created_by, self.owner)

    def test_invalid_post_rerenders_modal(self):
        self.client.force_login(self.owner)
        r = self.client.post(reverse("timesheet:absence_new", args=[self.job.pk]),
                             self.post_data(start_date=""), headers={"HX-Request": "true"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Informe a data de início.")
        self.assertFalse(Absence.objects.exists())

    def test_outsider_cannot_create_or_delete(self):
        outsider = User.objects.create_user("x", "x@example.com", "pw-12345!")
        a = self.absence()
        self.client.force_login(outsider)
        self.assertEqual(self.client.get(reverse("timesheet:absence_new", args=[self.job.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("timesheet:absence_delete", args=[a.pk])).status_code, 404)
        self.assertTrue(Absence.objects.filter(pk=a.pk).exists())

    def test_delete_and_pages_render_with_absences(self):
        self.client.force_login(self.owner)
        today = timezone.localdate()
        a = self.absence(start_date=today, end_date=today, is_full_day=False,
                         start_time=datetime(1, 1, 1, 9).time(), end_time=datetime(1, 1, 1, 10).time())
        for url in (reverse("timesheet:dashboard"), reverse("timesheet:job_report", args=[self.job.pk]),
                    reverse("timesheet:absence_new", args=[self.job.pk])):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, url)
        self.assertContains(self.client.get(reverse("timesheet:job_report", args=[self.job.pk])), "Folgas e ausências")
        r = self.client.post(reverse("timesheet:absence_delete", args=[a.pk]), headers={"HX-Request": "true"})
        self.assertEqual(r.status_code, 204)
        self.assertFalse(Absence.objects.exists())


class DailyWorkloadSnapshotTests(TestCase):
    FRIDAY = date(2026, 11, 27)  # 480 min by default

    def setUp(self):
        self.tz = timezone.get_current_timezone()
        self.owner = User.objects.create_user("owner", "owner@example.com", "pw-12345!")
        self.company = Company.objects.create(name="Acme", created_by=self.owner)
        self.job = Job.objects.create(
            user=self.owner, company=self.company, role=Job.Role.OWNER, status=Job.Status.APPROVED
        )
        self.job.start_date = date(2026, 11, 1)
        self.job.save()

    def at(self, day, h, m=0):
        return timezone.make_aware(datetime(day.year, day.month, day.day, h, m), self.tz)

    def row(self, day, now=None):
        [row] = services.daily_summaries(self.job, day, day, now=now or self.at(day + timedelta(days=1), 12))
        return row

    def snapshot(self, day):
        return DailyWorkload.objects.filter(job=self.job, date=day).values_list("expected_minutes", flat=True).first()

    def set_friday(self, minutes):
        self.job.friday_minutes = minutes
        self.job.save()

    def test_first_punch_freezes_target_and_later_punches_keep_it(self):
        create_entry_at(self.job, self.at(self.FRIDAY, 8), "IN")
        self.assertEqual(self.snapshot(self.FRIDAY), 480)
        DailyWorkload.objects.filter(job=self.job, date=self.FRIDAY).update(expected_minutes=450)
        create_entry_at(self.job, self.at(self.FRIDAY, 16), "OUT")
        self.assertEqual(self.snapshot(self.FRIDAY), 450)  # never overwritten
        self.assertEqual(DailyWorkload.objects.filter(job=self.job).count(), 1)

    def test_schedule_change_does_not_rewrite_punched_day(self):
        create_entry_at(self.job, self.at(self.FRIDAY, 8), "IN")
        create_entry_at(self.job, self.at(self.FRIDAY, 15), "OUT")  # 7h worked
        with mock.patch("django.utils.timezone.localdate", return_value=self.FRIDAY):
            self.set_friday(420)  # same-day change: today is already frozen by the punch
        row = self.row(self.FRIDAY)
        self.assertEqual((row.expected, row.balance), (480, -60))

    def test_schedule_change_freezes_unpunched_past_days_with_old_value(self):
        empty_friday = self.FRIDAY - timedelta(days=7)
        self.set_friday(420)
        self.assertEqual(self.snapshot(empty_friday), 480)
        self.assertEqual(self.row(empty_friday).expected, 480)

    def test_legacy_day_without_snapshot_falls_back_and_gets_frozen(self):
        create_entry_at(self.job, self.at(self.FRIDAY, 8), "IN")
        DailyWorkload.objects.filter(job=self.job).delete()  # simulate a day recorded before snapshots
        Job.objects.filter(pk=self.job.pk).update(friday_minutes=420)  # bypasses Job.save
        self.job.refresh_from_db()
        self.assertEqual(self.row(self.FRIDAY).expected, 420)  # fallback = current schedule
        self.assertEqual(self.snapshot(self.FRIDAY), 420)  # ...now frozen
        self.set_friday(360)
        self.assertEqual(self.row(self.FRIDAY).expected, 420)

    def test_null_snapshot_is_treated_as_legacy(self):
        DailyWorkload.objects.create(job=self.job, date=self.FRIDAY, expected_minutes=None)
        self.assertEqual(self.row(self.FRIDAY).expected, 480)

    def test_absence_freezes_every_covered_day(self):
        monday, sunday = date(2026, 11, 23), date(2026, 11, 29)
        Absence.objects.create(job=self.job, absence_type=Absence.Type.FERIAS, start_date=monday, end_date=sunday)
        self.assertEqual(DailyWorkload.objects.filter(job=self.job, date__range=(monday, sunday)).count(), 7)
        self.assertEqual(self.snapshot(sunday), 0)
        self.set_friday(420)
        row = self.row(self.FRIDAY)
        self.assertEqual((row.expected, row.excused, row.balance), (480, 480, 0))

    def test_reading_today_or_future_does_not_freeze(self):
        today = self.FRIDAY
        services.daily_summaries(self.job, today, today + timedelta(days=3), now=self.at(today, 7))
        self.assertFalse(DailyWorkload.objects.filter(job=self.job, date__gte=today).exists())

    def test_month_totals_mix_frozen_and_current_targets(self):
        create_entry_at(self.job, self.at(self.FRIDAY, 8), "IN")  # frozen 480
        self.set_friday(420)
        next_friday = self.FRIDAY + timedelta(days=7)
        rows = services.daily_summaries(self.job, self.FRIDAY, next_friday, now=self.at(next_friday, 23))
        self.assertEqual((rows[0].expected, rows[-1].expected), (480, 420))

    def test_archive_and_non_schedule_saves_do_not_freeze(self):
        self.job.archive()
        self.job.role_title = "Dev"
        self.job.save()
        self.assertFalse(DailyWorkload.objects.exists())

    def test_schedule_view_change_keeps_history(self):
        empty_friday = self.FRIDAY - timedelta(days=7)
        self.client.force_login(self.owner)
        data = {f: getattr(self.job, f) for f in Job.WEEKDAY_FIELDS}
        data.update(friday_minutes=420, role_title="", hourly_rate="")
        self.client.post(reverse("timesheet:job_schedule", args=[self.job.pk]), data)
        self.job.refresh_from_db()
        self.assertEqual(self.job.friday_minutes, 420)
        self.assertEqual(self.row(empty_friday).expected, 480)
