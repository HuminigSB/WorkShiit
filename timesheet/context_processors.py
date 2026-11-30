from django.conf import settings


def app_settings(request):
    """Expose white-label values to every template."""
    return {"APP_NAME": settings.APP_NAME}
