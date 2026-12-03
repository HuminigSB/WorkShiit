from django.urls import path

from . import views

app_name = "timesheet"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("punch/", views.punch, name="punch"),
    path("punch/area/", views.punch_area, name="punch_area"),
    path("jobs/", views.jobs, name="jobs"),
    path("jobs/apply/", views.job_apply, name="job_apply"),
    path("jobs/<int:pk>/decide/<str:decision>/", views.job_decide, name="job_decide"),
    path("jobs/<int:pk>/schedule/", views.job_schedule, name="job_schedule"),
    path("jobs/<int:pk>/archive/", views.job_archive, name="job_archive"),
    path("jobs/<int:pk>/report/", views.job_report, name="job_report"),
    path("companies/new/", views.company_create, name="company_create"),
    path("companies/<int:pk>/", views.company_detail, name="company_detail"),
    path("companies/<int:pk>/invite-code/", views.company_regenerate_code, name="company_regenerate_code"),
    path("entries/<int:pk>/photo/", views.entry_photo, name="entry_photo"),
    path("entries/<int:pk>/cancel/", views.entry_cancel, name="entry_cancel"),
    path("jobs/<int:job_pk>/absences/new/", views.absence_new, name="absence_new"),
    path("absences/<int:pk>/delete/", views.absence_delete, name="absence_delete"),
]
