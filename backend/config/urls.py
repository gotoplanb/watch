from django.conf import settings
from django.contrib import admin
from django.contrib.auth.views import LoginView
from django.shortcuts import render
from django.urls import include, path
from django.views.decorators.http import require_GET

from incidents import oauth_views


@require_GET
def landing(request):
    """Simple root landing (not a 404) pointing at the working surfaces and the deployment's own
    public status page (WATCH_STATUS_PAGE_URL), never a hard-coded one."""
    url = settings.WATCH_STATUS_PAGE_URL.rstrip("/")
    return render(request, "landing.html", {"status_page_url": url,
                                            "status_page_label": url.split("://", 1)[-1]})


urlpatterns = [
    path("", landing, name="landing"),
    path("admin/", admin.site.urls),
    path("api/", include("incidents.urls")),
    # Server-rendered incident-management UI (ADR-011): HTMX + Alpine + Tailwind.
    path("ui/", include("incidents.ui_urls")),
    # Session login/logout for the DRF browsable API + the UI (@login_required). The login page is
    # Watch's own template (#75) on the same path, so `rest_framework:login` still resolves here.
    path("api-auth/login/", LoginView.as_view(template_name="registration/login.html"), name="watch_login"),
    path("api-auth/", include("rest_framework.urls")),
    # OAuth 2.0 authorization server for the MCP resource (ADR-038): discovery + authorize + token.
    path(".well-known/oauth-authorization-server",
         oauth_views.authorization_server_discovery, name="oauth_as_metadata"),
    path(".well-known/oauth-protected-resource",
         oauth_views.protected_resource_discovery, name="oauth_pr_metadata"),
    path("oauth/authorize", oauth_views.authorize, name="oauth_authorize"),
    path("oauth/token", oauth_views.token, name="oauth_token"),
]
