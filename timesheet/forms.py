import re
from decimal import Decimal, ROUND_HALF_UP

from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from django.utils import timezone

from .models import Absence, Company, Job, TimeEntry

User = get_user_model()

# Component classes are defined once in templates/base.html (<style type="text/tailwindcss">).
INPUT_CLASSES = "input"
CHECKBOX_CLASSES = "checkbox"
FILE_CLASSES = "input-file"


class TailwindMixin:
    """Applies consistent Tailwind classes to every widget."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for f in self.fields.values():
            widget = f.widget
            if isinstance(widget, forms.CheckboxInput):
                css = CHECKBOX_CLASSES
            elif isinstance(widget, forms.ClearableFileInput | forms.FileInput):
                css = FILE_CLASSES
            elif isinstance(widget, forms.HiddenInput):
                continue
            else:
                css = INPUT_CLASSES
            widget.attrs["class"] = f"{widget.attrs.get('class', '')} {css}".strip()


# --------------------------------------------------------------------------- #
# Auth
# --------------------------------------------------------------------------- #
class SignUpForm(TailwindMixin, UserCreationForm):
    first_name = forms.CharField(label="Nome", max_length=150)
    last_name = forms.CharField(label="Sobrenome", max_length=150, required=False)
    email = forms.EmailField(label="E-mail", help_text="Usado para receber seus comprovantes de ponto.")

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("username", "first_name", "last_name", "email")

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("Já existe uma conta com este e-mail.")
        return email

    def save(self, commit=True):
        user = super().save(commit=False)
        user.email = self.cleaned_data["email"]
        user.first_name = self.cleaned_data["first_name"]
        user.last_name = self.cleaned_data.get("last_name", "")
        if commit:
            user.save()
        return user


# --------------------------------------------------------------------------- #
# Company / Job
# --------------------------------------------------------------------------- #
class CompanyForm(TailwindMixin, forms.ModelForm):
    class Meta:
        model = Company
        fields = (
            "name", "cnpj", "audit_email",
            "require_location", "require_photo",
            "allow_manual_time", "manual_time_tolerance_minutes",
            "allow_employee_delete",
        )
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "Ex.: Acme Ltda."}),
            "cnpj": forms.TextInput(attrs={"placeholder": "00.000.000/0000-00", "inputmode": "numeric"}),
            "audit_email": forms.EmailInput(attrs={"placeholder": "rh@empresa.com.br", "autocapitalize": "off"}),
            "manual_time_tolerance_minutes": forms.NumberInput(attrs={"min": 0, "step": 1, "inputmode": "numeric"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Empty tolerance means "no limit" (0), so the field never blocks saving.
        self.fields["manual_time_tolerance_minutes"].required = False

    def clean_manual_time_tolerance_minutes(self):
        return self.cleaned_data.get("manual_time_tolerance_minutes") or 0

    def clean_cnpj(self):
        cnpj = self.cleaned_data.get("cnpj", "").strip()
        if not cnpj:
            return ""
        digits = re.sub(r"\D", "", cnpj)
        if len(digits) != 14:
            raise forms.ValidationError("O CNPJ deve ter 14 dígitos.")
        return f"{digits[:2]}.{digits[2:5]}.{digits[5:8]}/{digits[8:12]}-{digits[12:]}"


class ApplyForm(TailwindMixin, forms.Form):
    invite_code = forms.CharField(
        label="Código de convite",
        max_length=8,
        min_length=8,
        widget=forms.TextInput(attrs={"placeholder": "ABCD1234", "autocomplete": "off", "autocapitalize": "characters", "spellcheck": "false", "class": "uppercase tracking-widest font-mono"}),
    )

    def clean_invite_code(self):
        code = self.cleaned_data["invite_code"].strip().upper()
        try:
            self.company = Company.objects.get(invite_code=code)
        except Company.DoesNotExist:
            raise forms.ValidationError("Código de convite inválido.")
        return code


class JobScheduleForm(TailwindMixin, forms.ModelForm):
    class Meta:
        model = Job
        fields = ("role_title", "hourly_rate", *Job.WEEKDAY_FIELDS)
        widgets = {
            "hourly_rate": forms.NumberInput(attrs={"inputmode": "decimal", "step": "0.01"}),
            **{f: forms.NumberInput(attrs={"min": 0, "max": 1440, "step": 5, "inputmode": "numeric"}) for f in Job.WEEKDAY_FIELDS},
        }


# --------------------------------------------------------------------------- #
# Punch
# --------------------------------------------------------------------------- #
COORD_QUANT = Decimal("0.000001")


LOCATION_REQUIRED_MSG = (
    "{company} exige localização ativa para registrar o ponto. "
    "Libere a permissão de GPS no navegador e tente novamente."
)
PHOTO_REQUIRED_MSG = "{company} exige uma foto em cada registro de ponto. Tire a foto e tente novamente."
TOLERANCE_EXCEEDED_MSG = (
    "O horário informado excede a tolerância máxima de {tolerance} minuto{plural} permitida pela empresa "
    "(diferença de {diff} min em relação ao horário do servidor)."
)


class PunchForm(forms.Form):
    """Validates a punch against the policy of the job's company."""

    latitude = forms.DecimalField(required=False, min_value=-90, max_value=90)
    longitude = forms.DecimalField(required=False, min_value=-180, max_value=180)
    photo = forms.ImageField(required=False)
    send_copy = forms.BooleanField(required=False)
    notes = forms.CharField(required=False, max_length=255)
    # ISO 8601 with offset: the browser converts its local datetime-local value to UTC.
    custom_timestamp = forms.DateTimeField(required=False)

    def __init__(self, *args, company=None, server_now=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.company = company
        self.server_now = server_now or timezone.now()

    def _clean_coord(self, name):
        value = self.cleaned_data.get(name)
        return None if value is None else value.quantize(COORD_QUANT, rounding=ROUND_HALF_UP)

    def clean_latitude(self):
        return self._clean_coord("latitude")

    def clean_longitude(self):
        return self._clean_coord("longitude")

    def clean_photo(self):
        photo = self.cleaned_data.get("photo")
        max_bytes = settings.PUNCH_PHOTO_MAX_UPLOAD_MB * 1024 * 1024
        if photo and photo.size > max_bytes:
            raise forms.ValidationError(f"A foto deve ter no máximo {settings.PUNCH_PHOTO_MAX_UPLOAD_MB} MB.")
        return photo

    def clean(self):
        cleaned = super().clean()
        if (cleaned.get("latitude") is None) != (cleaned.get("longitude") is None):
            cleaned["latitude"] = cleaned["longitude"] = None
        if self.company is not None and not self.errors:
            if self.company.require_location and cleaned.get("latitude") is None:
                self.add_error(None, LOCATION_REQUIRED_MSG.format(company=self.company.name))
            if self.company.require_photo and not cleaned.get("photo"):
                self.add_error(None, PHOTO_REQUIRED_MSG.format(company=self.company.name))
        self._clean_manual_time(cleaned)
        return cleaned

    def _clean_manual_time(self, cleaned):
        """
        Sets cleaned["manual_timestamp"]: the registered time when a manual time is
        allowed and actually differs from now, else None (= server time).
        A manual time sent for a company that does not allow it is ignored.
        """
        cleaned["manual_timestamp"] = None
        custom = cleaned.get("custom_timestamp")
        if custom is None or self.company is None or not self.company.allow_manual_time:
            return
        diff_seconds = abs((self.server_now - custom).total_seconds())
        tolerance = self.company.manual_time_tolerance_minutes
        if tolerance > 0 and diff_seconds / 60 > tolerance:
            self.add_error(
                None,
                TOLERANCE_EXCEEDED_MSG.format(
                    tolerance=tolerance, plural="" if tolerance == 1 else "s", diff=round(diff_seconds / 60)
                ),
            )
            return
        if diff_seconds > TimeEntry.MANUAL_TIME_THRESHOLD_SECONDS:
            cleaned["manual_timestamp"] = custom


# --------------------------------------------------------------------------- #
# Absence
# --------------------------------------------------------------------------- #
MAX_ABSENCE_DAYS = 366


class AbsenceForm(TailwindMixin, forms.ModelForm):
    """
    Full day  -> start_date / end_date (a range: vacation, extended holidays).
    Partial   -> one date (`date`) + start/end time.
    Hidden fields are ignored server-side according to the chosen duration.
    """

    DURATION_FULL = "full"
    DURATION_PARTIAL = "partial"

    duration = forms.ChoiceField(
        label="Duração",
        choices=((DURATION_FULL, "Dia inteiro"), (DURATION_PARTIAL, "Parcial (horas)")),
        initial=DURATION_FULL,
        widget=forms.RadioSelect,
    )
    date = forms.DateField(label="Data", required=False, widget=forms.DateInput(attrs={"type": "date"}))

    class Meta:
        model = Absence
        fields = ("absence_type", "start_date", "end_date", "start_time", "end_time", "deduct_from_bank", "notes")
        widgets = {
            "start_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "end_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "start_time": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "end_time": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "notes": forms.Textarea(
                attrs={"rows": 2, "maxlength": 255, "placeholder": "Ex.: Consulta dentista, emenda de feriado…"}
            ),
        }

    def __init__(self, *args, job=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.job = job
        # Required-ness depends on the duration; checked in clean().
        for name in ("start_date", "end_date"):
            self.fields[name].required = False
        self.fields["absence_type"].choices = Absence.Type.choices  # no empty "-----" option
        self.fields["absence_type"].widget.attrs["data-absence-type"] = ""
        self.fields["deduct_from_bank"].widget.attrs.update({"role": "switch", "data-absence-deduct": ""})
        self.fields["duration"].widget.attrs.pop("class", None)  # radios are styled in the template

    def clean(self):
        cleaned = super().clean()
        absence_type = cleaned.get("absence_type")
        partial = cleaned.get("duration") == self.DURATION_PARTIAL
        # Set before _post_clean() so the model check constraints see the right mode.
        self.instance.is_full_day = not partial

        if partial and absence_type in Absence.FULL_DAY_ONLY:
            self.add_error("duration", f"{Absence.Type(absence_type).label} só pode ser lançado como dia inteiro.")
            return cleaned

        if partial:
            day, start, end = cleaned.get("date"), cleaned.get("start_time"), cleaned.get("end_time")
            if not day:
                self.add_error("date", "Informe a data.")
            if not start:
                self.add_error("start_time", "Informe a hora de início.")
            if not end:
                self.add_error("end_time", "Informe a hora de fim.")
            elif start and end <= start:
                self.add_error("end_time", "A hora de fim deve ser depois da hora de início.")
            cleaned["start_date"] = cleaned["end_date"] = day
        else:
            start_day, end_day = cleaned.get("start_date"), cleaned.get("end_date")
            if not start_day:
                self.add_error("start_date", "Informe a data de início.")
            end_day = end_day or start_day  # a single day needs only the start date
            if start_day and end_day:
                if end_day < start_day:
                    self.add_error("end_date", "A data fim deve ser igual ou posterior à data início.")
                elif (end_day - start_day).days >= MAX_ABSENCE_DAYS:
                    self.add_error("end_date", f"Lance no máximo {MAX_ABSENCE_DAYS} dias por vez.")
            cleaned["end_date"] = end_day
            cleaned["start_time"] = cleaned["end_time"] = None
        return cleaned

    def save(self, commit=True):
        absence = super().save(commit=False)
        absence.is_full_day = self.cleaned_data["duration"] == self.DURATION_FULL
        absence.start_date = self.cleaned_data["start_date"]
        absence.end_date = self.cleaned_data["end_date"]
        absence.start_time = self.cleaned_data["start_time"]
        absence.end_time = self.cleaned_data["end_time"]
        if self.job is not None:
            absence.job = self.job
        if commit:
            absence.save()
        return absence
