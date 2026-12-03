from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from . import services
from .forms import AbsenceForm, ApplyForm, CompanyForm, JobScheduleForm, PunchForm, SignUpForm
from .models import Absence, Company, Job, TimeEntry


POLICY_FIELDS = (
    "require_location",
    "require_photo",
    "allow_manual_time",
    "manual_time_tolerance_minutes",
    "allow_employee_delete",
)


def is_htmx(request) -> bool:
    return request.headers.get("HX-Request") == "true"


def redirect_next(request, default: str):
    target = request.POST.get("next") or request.GET.get("next")
    if target and url_has_allowed_host_and_scheme(target, {request.get_host()}, request.is_secure()):
        return redirect(target)
    return redirect(default)


# --------------------------------------------------------------------------- #
# Permission helpers
# --------------------------------------------------------------------------- #
def user_owns_company(user, company_id) -> bool:
    return Job.objects.owned_by(user).filter(company_id=company_id).exists()


def get_owned_company(user, pk) -> Company:
    company = get_object_or_404(Company, pk=pk)
    if not user_owns_company(user, company.pk):
        raise Http404
    return company


def can_cancel_entries(user, job) -> bool:
    """Owners can always cancel; the employee only on an active job and if the company allows it."""
    if user_owns_company(user, job.company_id):
        return True
    return job.user_id == user.pk and job.is_approved and job.company.allow_employee_delete


def can_manage_absences(user, job) -> bool:
    """Owners of the company, or the job's own user while the job is active."""
    if user_owns_company(user, job.company_id):
        return True
    return job.user_id == user.pk and job.is_approved


def get_viewable_job(user, pk) -> Job:
    """A job is visible to its own user and to approved owners of its company."""
    job = get_object_or_404(Job.objects.select_related("company", "user"), pk=pk)
    if job.user_id != user.pk and not user_owns_company(user, job.company_id):
        raise Http404
    return job


# --------------------------------------------------------------------------- #
# Auth
# --------------------------------------------------------------------------- #
@require_http_methods(["GET", "POST"])
def signup(request):
    if request.user.is_authenticated:
        return redirect("timesheet:dashboard")
    form = SignUpForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        login(request, user)
        messages.success(request, "Conta criada! Crie uma empresa ou use um código de convite para começar.")
        return redirect("timesheet:jobs")
    return render(request, "registration/signup.html", {"form": form})


# --------------------------------------------------------------------------- #
# Dashboard / punch
# --------------------------------------------------------------------------- #
def active_jobs(user):
    return list(Job.objects.filter(user=user, status=Job.Status.APPROVED).select_related("company"))


def pick_job(request, jobs, job_id=None):
    by_id = {str(j.pk): j for j in jobs}
    for candidate in (job_id, request.GET.get("job"), request.session.get("current_job_id")):
        if candidate and str(candidate) in by_id:
            job = by_id[str(candidate)]
            break
    else:
        job = jobs[0] if jobs else None
    if job:
        request.session["current_job_id"] = job.pk
    return job


def show_cancelled_pref(request) -> bool:
    """`?show_cancelled=0|1` toggles the preference; it is remembered in the session."""
    value = request.GET.get("show_cancelled")
    if value in ("0", "1"):
        request.session["show_cancelled"] = value == "1"
    return request.session.get("show_cancelled", False)


def punch_context(request, jobs, job, **extra):
    now = timezone.now()
    today = timezone.localdate(now)
    first, last = services.month_bounds(today)
    show_cancelled = show_cancelled_pref(request)
    rows = services.daily_summaries(job, first, last, now, include_cancelled=show_cancelled)
    today_row = next(r for r in rows if r.date == today)
    past_rows = [r for r in rows if not r.is_future]
    send_copy = request.session.get("send_copy", settings.PUNCH_SEND_COPY_DEFAULT)
    return {
        "jobs": jobs,
        "job": job,
        "next_type": services.next_entry_type(job, now),
        "EntryType": TimeEntry.EntryType,
        "today": today_row,
        "month_rows": list(reversed(past_rows)),
        "month_totals": services.totals_for(rows),
        "month_ref": today,
        "send_copy": send_copy,
        "user_has_email": bool(request.user.email),
        "show_cancelled": show_cancelled,
        "can_cancel": can_cancel_entries(request.user, job),
        "can_manage_absences": can_manage_absences(request.user, job),
        **extra,
    }


@login_required
def dashboard(request):
    jobs = active_jobs(request.user)
    job = pick_job(request, jobs)
    pending_count = Job.objects.filter(user=request.user, status=Job.Status.PENDING).count()
    context = {"jobs": jobs, "job": job, "pending_count": pending_count}
    if job:
        context.update(punch_context(request, jobs, job))
    return render(request, "timesheet/dashboard.html", context)


@login_required
def punch_area(request):
    """HTMX: re-render the punch panel for another job."""
    jobs = active_jobs(request.user)
    job = pick_job(request, jobs)
    if not job:
        return HttpResponse(status=204)
    return render(request, "timesheet/partials/punch_area.html", punch_context(request, jobs, job))


@login_required
@require_POST
def punch(request):
    jobs = active_jobs(request.user)
    job = next((j for j in jobs if str(j.pk) == request.POST.get("job")), None)
    if job is None:
        raise Http404("Vínculo inválido ou inativo.")
    request.session["current_job_id"] = job.pk

    server_now = timezone.now()
    form = PunchForm(request.POST, request.FILES, company=job.company, server_now=server_now)
    extra = {}
    if not form.is_valid():
        extra["punch_error"] = " ".join(e for errs in form.errors.values() for e in errs)
    else:
        send_copy = form.cleaned_data["send_copy"]
        request.session["send_copy"] = send_copy
        elapsed = services.seconds_since_last_punch(job, server_now)
        if elapsed is not None and elapsed < settings.PUNCH_MIN_INTERVAL_SECONDS:
            extra["punch_error"] = (
                f"Você acabou de registrar um ponto. Aguarde {settings.PUNCH_MIN_INTERVAL_SECONDS} segundos "
                "entre batidas."
            )
        else:
            manual_timestamp = form.cleaned_data["manual_timestamp"]
            entry = TimeEntry(
                job=job,
                timestamp=manual_timestamp,  # None -> server time (recorded_at)
                is_manual_time=manual_timestamp is not None,
                entry_type=services.next_entry_type(job, manual_timestamp or server_now),
                latitude=form.cleaned_data["latitude"],
                longitude=form.cleaned_data["longitude"],
                notes=form.cleaned_data["notes"],
            )
            if form.cleaned_data.get("photo"):
                entry.photo = services.compress_photo(form.cleaned_data["photo"])
            entry.save()
            extra["created_entry"] = entry
            extra["emailed_to"] = services.send_punch_receipt(entry, send_copy)

    if not is_htmx(request):
        if "punch_error" in extra:
            messages.error(request, extra["punch_error"])
        else:
            messages.success(request, "Ponto registrado.")
        return redirect("timesheet:dashboard")
    return render(request, "timesheet/partials/punch_area.html", punch_context(request, jobs, job, **extra))


# --------------------------------------------------------------------------- #
# Companies & jobs
# --------------------------------------------------------------------------- #
@login_required
def jobs(request):
    my_jobs = Job.objects.filter(user=request.user).select_related("company").order_by("status", "company__name")
    groups = {
        "active": [j for j in my_jobs if j.status == Job.Status.APPROVED],
        "pending": [j for j in my_jobs if j.status == Job.Status.PENDING],
        "history": [j for j in my_jobs if j.status in (Job.Status.ARCHIVED, Job.Status.REJECTED)],
    }
    company_form = CompanyForm(prefix="company")
    return render(
        request,
        "timesheet/jobs.html",
        {
            "groups": groups,
            "company_form": company_form,
            "company_policy_fields": [company_form[f] for f in POLICY_FIELDS],
            "apply_form": ApplyForm(prefix="apply"),
        },
    )


@login_required
@require_POST
def company_create(request):
    form = CompanyForm(request.POST, prefix="company")
    if form.is_valid():
        with transaction.atomic():
            company = form.save(commit=False)
            company.created_by = request.user
            company.save()
            Job.objects.create(
                user=request.user, company=company, role=Job.Role.OWNER, status=Job.Status.APPROVED
            )
        messages.success(request, f"Empresa “{company.name}” criada. Código de convite: {company.invite_code}")
        return redirect("timesheet:company_detail", pk=company.pk)
    for errors in form.errors.values():
        for e in errors:
            messages.error(request, e)
    return redirect("timesheet:jobs")


@login_required
@require_POST
def job_apply(request):
    form = ApplyForm(request.POST, prefix="apply")
    if not form.is_valid():
        for errors in form.errors.values():
            for e in errors:
                messages.error(request, e)
        return redirect("timesheet:jobs")
    company = form.company
    try:
        with transaction.atomic():
            Job.objects.create(user=request.user, company=company)
    except IntegrityError:
        messages.warning(request, f"Você já tem um vínculo ativo ou pendente com “{company.name}”.")
    else:
        messages.success(request, f"Solicitação enviada para “{company.name}”. Aguarde a aprovação.")
    return redirect("timesheet:jobs")


@login_required
@require_http_methods(["GET", "POST"])
def company_detail(request, pk):
    company = get_owned_company(request.user, pk)
    form = CompanyForm(request.POST or None, instance=company, prefix="company")
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Dados da empresa atualizados.")
        return redirect("timesheet:company_detail", pk=company.pk)

    all_jobs = company.jobs.select_related("user").order_by("user__first_name", "user__username")
    return render(
        request,
        "timesheet/company_detail.html",
        {
            "company": company,
            "form": form,
            "policy_fields": [form[f] for f in POLICY_FIELDS],
            "pending": [j for j in all_jobs if j.status == Job.Status.PENDING],
            "members": [j for j in all_jobs if j.status == Job.Status.APPROVED],
            "history": [j for j in all_jobs if j.status in (Job.Status.ARCHIVED, Job.Status.REJECTED)],
        },
    )


@login_required
@require_POST
def company_regenerate_code(request, pk):
    company = get_owned_company(request.user, pk)
    company.regenerate_invite_code()
    messages.success(request, f"Novo código de convite: {company.invite_code}")
    return redirect("timesheet:company_detail", pk=company.pk)


@login_required
@require_POST
def job_decide(request, pk, decision):
    job = get_object_or_404(Job.objects.select_related("company", "user"), pk=pk, status=Job.Status.PENDING)
    if not user_owns_company(request.user, job.company_id):
        raise Http404
    if decision == "approve":
        job.status = Job.Status.APPROVED
        job.start_date = timezone.localdate()
    elif decision == "reject":
        job.status = Job.Status.REJECTED
    else:
        raise Http404
    job.save(update_fields=["status", "start_date"])
    if is_htmx(request):
        return render(request, "timesheet/partials/pending_row.html", {"job": job, "decided": True})
    return redirect("timesheet:company_detail", pk=job.company_id)


@login_required
@require_http_methods(["GET", "POST"])
def job_schedule(request, pk):
    job = get_object_or_404(Job.objects.select_related("company", "user"), pk=pk)
    if not user_owns_company(request.user, job.company_id):
        raise Http404
    form = JobScheduleForm(request.POST or None, instance=job)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"Jornada de {job.user.get_full_name() or job.user.username} atualizada.")
        return redirect("timesheet:company_detail", pk=job.company_id)
    weekday_fields = [form[f] for f in Job.WEEKDAY_FIELDS]
    return render(request, "timesheet/job_schedule.html", {"job": job, "form": form, "weekday_fields": weekday_fields})


@login_required
@require_POST
def job_archive(request, pk):
    job = get_object_or_404(Job.objects.select_related("company"), pk=pk, status__in=Job.ACTIVE_STATUSES)
    is_self = job.user_id == request.user.pk
    if not is_self and not user_owns_company(request.user, job.company_id):
        raise Http404
    if job.is_owner and job.is_approved:
        other_owners = Job.objects.filter(
            company=job.company, role=Job.Role.OWNER, status=Job.Status.APPROVED
        ).exclude(pk=job.pk)
        if not other_owners.exists():
            messages.error(request, "A empresa precisa de ao menos um proprietário ativo.")
            return redirect_next(request, "timesheet:jobs")
    job.archive()
    messages.success(request, "Vínculo encerrado. O histórico foi preservado.")
    return redirect_next(request, "timesheet:jobs")


@login_required
@require_POST
def entry_cancel(request, pk):
    """
    Cancels (never deletes) a punch, e-mails the audit trail and refreshes the view.
    HTMX from the dashboard -> re-rendered punch area; from the report -> full refresh.
    """
    entry = get_object_or_404(TimeEntry.objects.select_related("job__company", "job__user"), pk=pk)
    job = entry.job
    if job.user_id != request.user.pk and not user_owns_company(request.user, job.company_id):
        raise Http404
    if not can_cancel_entries(request.user, job):
        error = "A empresa não permite que colaboradores anulem os próprios registros. Fale com o responsável."
        if is_htmx(request):
            return HttpResponse(error, status=403)
        messages.error(request, error)
        return redirect("timesheet:job_report", pk=job.pk)

    reason = request.POST.get("reason", "")
    emailed_to = []
    if entry.cancel(by=request.user, reason=reason):
        emailed_to = services.send_cancellation_notice(entry)

    from_dashboard = request.POST.get("source") == "dashboard" and job.user_id == request.user.pk
    if is_htmx(request) and from_dashboard:
        jobs = active_jobs(request.user)
        if any(j.pk == job.pk for j in jobs):
            request.session["current_job_id"] = job.pk
            return render(
                request,
                "timesheet/partials/punch_area.html",
                punch_context(request, jobs, job, cancelled_entry=entry, emailed_to=emailed_to),
            )

    messages.success(request, f"Registro de {timezone.localtime(entry.timestamp):%d/%m %H:%M} anulado.")
    if is_htmx(request):
        response = HttpResponse(status=204)
        response["HX-Refresh"] = "true"
        return response
    return redirect_next(request, "timesheet:dashboard")


# --------------------------------------------------------------------------- #
# Absences
# --------------------------------------------------------------------------- #
def htmx_refresh() -> HttpResponse:
    response = HttpResponse(status=204)
    response["HX-Refresh"] = "true"
    return response


def parse_iso_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


@login_required
@require_http_methods(["GET", "POST"])
def absence_new(request, job_pk):
    """
    HTMX: GET returns the modal; POST saves it (204 + full refresh) or returns the
    modal again with errors. Without HTMX it works as a regular page.
    """
    job = get_viewable_job(request.user, job_pk)
    if not can_manage_absences(request.user, job):
        raise Http404
    day = parse_iso_date(request.GET.get("date")) or timezone.localdate()
    form = AbsenceForm(
        request.POST or None,
        job=job,
        initial={"start_date": day, "end_date": day, "date": day},
    )
    if request.method == "POST" and form.is_valid():
        absence = form.save(commit=False)
        absence.created_by = request.user
        absence.save()
        messages.success(request, f"{absence.get_absence_type_display()} lançada: {absence.period_label}.")
        if is_htmx(request):
            return htmx_refresh()
        return redirect_next(request, "timesheet:dashboard")

    context = {
        "job": job,
        "form": form,
        "deduct_by_default": [str(t) for t in Absence.DEDUCT_BY_DEFAULT],
        "full_day_only": [str(t) for t in Absence.FULL_DAY_ONLY],
        "next": request.POST.get("next") or request.GET.get("next") or "",
    }
    template = "timesheet/partials/absence_modal.html" if is_htmx(request) else "timesheet/absence_form.html"
    return render(request, template, context)


@login_required
@require_POST
def absence_delete(request, pk):
    absence = get_object_or_404(Absence.objects.select_related("job__company"), pk=pk)
    job = get_viewable_job(request.user, absence.job_id)
    if not can_manage_absences(request.user, job):
        raise Http404
    label = f"{absence.get_absence_type_display()} ({absence.period_label})"
    absence.delete()
    messages.success(request, f"Ausência removida: {label}.")
    if is_htmx(request):
        return htmx_refresh()
    return redirect_next(request, "timesheet:dashboard")


# --------------------------------------------------------------------------- #
# Reports
# --------------------------------------------------------------------------- #
def parse_month(value: str | None) -> date:
    today = timezone.localdate()
    if value:
        try:
            year, month = (int(p) for p in value.split("-"))
            return date(year, month, 1)
        except (ValueError, TypeError):
            pass
    return today.replace(day=1)


def shift_month(day: date, delta: int) -> date:
    index = day.year * 12 + (day.month - 1) + delta
    return date(index // 12, index % 12 + 1, 1)


@login_required
def job_report(request, pk):
    job = get_viewable_job(request.user, pk)
    month = parse_month(request.GET.get("month"))
    first, last = services.month_bounds(month)
    show_cancelled = show_cancelled_pref(request)
    rows = services.daily_summaries(job, first, last, include_cancelled=show_cancelled)
    for row in rows:
        for entry in row.entries:
            entry.hash_ok = entry.verify_audit_hash()
    totals = services.totals_for(rows)
    estimated_value = None
    if job.hourly_rate is not None:
        estimated_value = (Decimal(totals.worked) / 60 * job.hourly_rate).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    return render(
        request,
        "timesheet/job_report.html",
        {
            "job": job,
            "rows": rows,
            "totals": totals,
            "estimated_value": estimated_value,
            "max_shift_hours": settings.MAX_SHIFT_HOURS,
            "month": month,
            "prev_month": shift_month(month, -1),
            "next_month": shift_month(month, 1),
            "is_self": job.user_id == request.user.pk,
            "show_cancelled": show_cancelled,
            "cancelled_in_month": job.entries.filter(
                is_cancelled=True,
                timestamp__gte=services.day_start(first),
                timestamp__lt=services.day_start(last) + timedelta(days=1),
            ).count(),
            "can_cancel": can_cancel_entries(request.user, job),
            "can_manage_absences": can_manage_absences(request.user, job),
            "month_absences": job.absences.overlapping(first, last),
            "today_ref": timezone.localdate(),
        },
    )


@login_required
def entry_photo(request, pk):
    entry = get_object_or_404(TimeEntry.objects.select_related("job"), pk=pk)
    get_viewable_job(request.user, entry.job_id)
    if not entry.photo:
        raise Http404
    return FileResponse(entry.photo.open("rb"), content_type="image/jpeg")


# --------------------------------------------------------------------------- #
# PWA
# --------------------------------------------------------------------------- #
THEME_COLOR = "#4f46e5"


@require_GET
@cache_control(max_age=3600)
def web_manifest(request):
    """Web app manifest, built at runtime so APP_NAME stays white-label."""
    return JsonResponse(
        {
            "name": settings.APP_NAME,
            "short_name": settings.APP_NAME[:12],
            "description": "Registro de ponto e banco de horas",
            "lang": "pt-BR",
            "start_url": reverse("timesheet:dashboard"),
            "scope": "/",
            "display": "standalone",
            "orientation": "portrait",
            "background_color": "#f8fafc",
            "theme_color": THEME_COLOR,
            "icons": [
                {"src": static("icons/icon-192.png"), "sizes": "192x192", "type": "image/png"},
                {"src": static("icons/icon-512.png"), "sizes": "512x512", "type": "image/png"},
                {"src": static("icons/icon-maskable-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
            ],
        },
        content_type="application/manifest+json",
        json_dumps_params={"ensure_ascii": False},
    )
