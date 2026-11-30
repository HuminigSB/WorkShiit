from django.conf import settings
from django.contrib import admin
from django.urls import include, path

from timesheet import views as timesheet_views

urlpatterns = [
    path("admin/", admin.site.urls),
    path("manifest.webmanifest", timesheet_views.web_manifest, name="web_manifest"),
    path("accounts/signup/", timesheet_views.signup, name="signup"),
    path("accounts/", include("django.contrib.auth.urls")),
    path("", include("timesheet.urls")),
]
# Note: MEDIA is intentionally NOT exposed publicly. Punch photos are served
# through `timesheet:entry_photo`, which checks permissions.

admin.site.site_header = settings.APP_NAME
admin.site.site_title = settings.APP_NAME
