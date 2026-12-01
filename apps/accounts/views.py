import logging
import secrets

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login as auth_login
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.utils.crypto import constant_time_compare
from django.utils.http import url_has_allowed_host_and_scheme

from apps.core import periods
from apps.core.models import ActivityLog
from apps.core.views import admin_required
from apps.tickets.models import Ticket

from .forms import LoginForm, ProfileForm
from .models import User
from .rate_limit import clear_failed_logins, is_locked_out, record_failed_login
from .scoring import (
    POINTS_CLOSE_HIGH,
    POINTS_CLOSE_NORMAL,
    POINTS_CREATE,
    compute_agent_scores,
)
from .sso import (
    SSOError,
    build_authorize_url,
    exchange_code_for_profile,
    generate_pkce_pair,
    get_or_create_sso_user,
    is_microsoft_sso_configured,
)

logger = logging.getLogger(__name__)


class LoginView(auth_views.LoginView):
    template_name = "accounts/login.html"
    authentication_form = LoginForm
    redirect_authenticated_user = True

    def dispatch(self, request, *args, **kwargs):
        if request.method == "POST":
            username = request.POST.get("username", "").strip()
            locked, error_msg = is_locked_out(request, username)
            if locked:
                messages.error(request, error_msg)
                form = self.get_form()
                return self.render_to_response(self.get_context_data(form=form))
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["sso"] = settings.SSO
        return context

    def form_valid(self, form):
        username = form.cleaned_data.get("username")
        clear_failed_logins(self.request, username)
        response = super().form_valid(form)
        _record_login(self.request, method="Local account")
        return response

    def form_invalid(self, form):
        username = self.request.POST.get("username", "").strip()
        record_failed_login(self.request, username)
        return super().form_invalid(form)


class LogoutView(auth_views.LogoutView):
    next_page = reverse_lazy("accounts:login")


def _safe_next_url(request, candidate):
    if candidate and url_has_allowed_host_and_scheme(
        candidate, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return candidate
    return None


def sso_login(request):
    """Mulai autentikasi SSO Microsoft 365 (Entra ID OAuth 2.0 + PKCE)."""
    next_url = _safe_next_url(request, request.GET.get("next", ""))
    if request.user.is_authenticated:
        return redirect(next_url or "core:dashboard")

    if not settings.SSO.get("ENABLED", False):
        messages.warning(
            request,
            "Microsoft 365 SSO is currently disabled. Please sign in with your local account.",
        )
        return redirect("accounts:login")

    if is_microsoft_sso_configured():
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        code_verifier, code_challenge = generate_pkce_pair()
        request.session["sso_state"] = state
        request.session["sso_nonce"] = nonce
        request.session["sso_code_verifier"] = code_verifier
        if next_url:
            request.session["sso_next"] = next_url
        else:
            request.session.pop("sso_next", None)
        return redirect(build_authorize_url(request, state, code_challenge, nonce))

    # Fallback demo hanya untuk pengembangan lokal (DEBUG=True + DEMO_MODE=True)
    if settings.SSO.get("DEMO_MODE", False) and settings.DEBUG:
        user = User.objects.filter(username=settings.SSO.get("DEMO_USERNAME")).first()
        if user is None:
            messages.error(request, "SSO demo user account not found.")
            return redirect("accounts:login")
        auth_login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        _record_login(request, method=f"SSO {settings.SSO['PROVIDER']} (Demo)")
        return redirect(next_url or "core:dashboard")

    messages.warning(
        request,
        "Microsoft 365 SSO is not configured yet. Please contact the system administrator.",
    )
    return redirect("accounts:login")


def sso_callback(request):
    """Callback dari Microsoft Entra ID setelah user selesai otorisasi."""
    expected_state = request.session.pop("sso_state", "")
    expected_nonce = request.session.pop("sso_nonce", "")
    code_verifier = request.session.pop("sso_code_verifier", "")
    next_url = _safe_next_url(request, request.session.pop("sso_next", ""))

    if not is_microsoft_sso_configured():
        messages.warning(request, "Microsoft 365 SSO is not configured.")
        return redirect("accounts:login")

    error = request.GET.get("error", "").strip()
    if error:
        logger.warning("Microsoft SSO returned error=%s", error)
        if error == "access_denied":
            messages.info(request, "Microsoft 365 sign-in was cancelled.")
        else:
            messages.error(request, "Microsoft 365 sign-in failed. Please try again.")
        return redirect("accounts:login")

    returned_state = request.GET.get("state", "")
    code = request.GET.get("code", "").strip()
    if (
        not expected_state
        or not expected_nonce
        or not code_verifier
        or not constant_time_compare(returned_state, expected_state)
    ):
        messages.error(request, "Invalid or expired Microsoft sign-in session. Please try again.")
        return redirect("accounts:login")

    if not code:
        messages.error(request, "Authorization code was missing from Microsoft response.")
        return redirect("accounts:login")

    try:
        profile_data = exchange_code_for_profile(request, code, code_verifier, expected_nonce)
        user, _created = get_or_create_sso_user(profile_data)
    except SSOError as exc:
        messages.error(request, str(exc))
        return redirect("accounts:login")

    auth_login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    _record_login(request, method=f"SSO {settings.SSO['PROVIDER']}")
    return redirect(next_url or "core:dashboard")


def _record_login(request, method):
    user = request.user
    messages.success(request, f"Welcome back, {user.display_name}.")
    ActivityLog.record(
        user, ActivityLog.Verb.LOGIN,
        target_label=user.username,
        subject=f"Signed in via {method}",
        status="Active", pic=user.display_name,
    )


@login_required
def profile(request):
    """Profil agent — identitas sesi yang sedang dipakai + ringkasan kerjanya."""
    form = ProfileForm(request.POST or None, instance=request.user)

    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Profile updated.")
        return redirect("accounts:profile")

    my_tickets = Ticket.objects.filter(
        Q(created_by=request.user)
        | Q(updated_by=request.user)
        | Q(closed_by=request.user)
        | Q(assignee=request.user)
    ).distinct()

    stats = my_tickets.aggregate(
        total=Count("id"),
        open=Count("id", filter=Q(status=Ticket.Status.OPEN)),
        outstanding=Count("id", filter=Q(status=Ticket.Status.OUTSTANDING)),
        closed=Count("id", filter=Q(status=Ticket.Status.CLOSED)),
    )

    return render(request, "accounts/profile.html", {
        "page_title": "My Profile",
        "breadcrumb": [("My Profile", None)],
        "form": form,
        "stats": stats,
        "sso": settings.SSO,
        "recent": my_tickets[:6],
        "activities": ActivityLog.objects.filter(actor=request.user)[:8],
    })


AGENT_PERIODS = [
    ("all", "All Time"),
    ("this_month", "This Month"),
    ("last_month", "Last Month"),
    ("30d", "Last 30 Days"),
    ("7d", "Last 7 Days"),
]


@admin_required
def agent_list(request):
    """Daftar agent, poin performa, dan Top Agent leaderboard."""
    selected_period = request.GET.get("period", "all")
    valid_periods = dict(AGENT_PERIODS)
    if selected_period not in valid_periods:
        selected_period = "all"

    start = end = None
    range_label = "All Time (seluruh histori tiket)"
    if selected_period != "all":
        # Resolve rentang kalender menggunakan helper periode bersama
        class _PeriodReq:
            GET = {"preset": selected_period}
        date_range = periods.resolve(_PeriodReq(), default=selected_period)
        start, end = date_range.start, date_range.end
        range_label = date_range.label

    agents, top_agents, summary = compute_agent_scores(
        start=start, end=end, include_zero=True,
    )

    return render(request, "accounts/agents.html", {
        "page_title": "Agents & Top Agent",
        "breadcrumb": [("Agents", None)],
        "agents": agents,
        "top_agents": top_agents,
        "summary": summary,
        "selected_period": selected_period,
        "period_choices": AGENT_PERIODS,
        "range_label": range_label,
        "scoring_rules": {
            "create": POINTS_CREATE,
            "close_normal": POINTS_CLOSE_NORMAL,
            "close_high": POINTS_CLOSE_HIGH,
        },
    })
