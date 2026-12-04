import logging
import os
import secrets

from dotenv import load_dotenv

# Load .env before any config is read
load_dotenv()

from flask import Flask, g, jsonify, redirect, request, url_for
from app.extensions import db, migrate, login_manager, socketio
from app.config import config_by_name, config_name_from_env

# Import models eagerly so db.create_all() and CLI seeding include the full schema.
from app import models  # noqa: F401

logger = logging.getLogger(__name__)

# Third-party assets are pinned with SRI hashes in the templates. Scripts run
# only from our own origin or from a <script> tag carrying this request's
# nonce, so injected markup (including onclick="...") cannot execute.
CONTENT_SECURITY_POLICY = "; ".join([
    "default-src 'self'",
    "script-src 'self' 'nonce-{nonce}'",
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net",
    "font-src 'self' data: https://cdn.jsdelivr.net",
    "img-src 'self' data:",
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'self'",
])

# Endpoints a user who must change their password may still reach.
_PASSWORD_CHANGE_EXEMPT = {
    "static", "auth_view.change_password", "auth_view.logout",
    "auth_view.login_page", "auth_api.login", "auth_api.login_page",
    "auth_api.change_password", "auth_api.me", "healthz",
}


def csp_nonce():
    """One random value per request, shared by the header and the templates."""
    if "csp_nonce" not in g:
        g.csp_nonce = secrets.token_urlsafe(16)
    return g.csp_nonce


def initialize_database(app):
    """Create tables automatically in tests; use Alembic for real databases."""
    if app.config.get("TESTING") and not app.config.get("SKIP_CREATE_ALL"):
        with app.app_context():
            db.create_all()


def home_endpoint_for(user):
    from app.models import UserRole
    if user.role == UserRole.ADMIN:
        return "admin_view.dashboard"
    if user.role == UserRole.BRANCH_MANAGER:
        return "manager_view.dashboard"
    if user.role == UserRole.HEAD_OF_DEPARTMENT:
        return "hod_view.doctors"
    return "officer.dashboard"


def _register_security_hooks(app):
    from datetime import timedelta
    from urllib.parse import urlparse
    from flask import abort
    from flask_login import current_user

    @app.before_request
    def reject_cross_site_writes():
        """CSRF defence: state-changing requests must come from our own origin.

        Browsers always send Origin (or at least Referer) on cross-site POSTs,
        so a mismatch means a forged request. Non-browser clients that send
        neither header (curl, tests, server-to-server) are unaffected.
        """
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return None
        source = request.headers.get("Origin") or request.headers.get("Referer")
        if not source:
            return None
        if urlparse(source).netloc != request.host:
            abort(403)
        return None

    @app.before_request
    def staff_session_housekeeping():
        if not current_user.is_authenticated:
            return None

        # Record activity (at most once a minute) for "online now".
        from app.utils.timeutil import as_utc, utcnow
        now = utcnow()
        last = as_utc(current_user.last_seen)
        if last is None or now - last > timedelta(seconds=60):
            current_user.last_seen = now
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()

        # Accounts whose password was set by an admin must choose their own
        # before doing anything else, pages and API calls alike.
        if (current_user.must_change_password
                and request.endpoint not in _PASSWORD_CHANGE_EXEMPT):
            if request.path.startswith("/api/"):
                return jsonify({"error": "Change your password before continuing"}), 403
            return redirect(url_for("auth_view.change_password"))
        return None

    @app.context_processor
    def inject_csp_nonce():
        return {"csp_nonce": csp_nonce()}

    @app.after_request
    def add_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if response.mimetype == "text/html":
            response.headers.setdefault(
                "Content-Security-Policy",
                CONTENT_SECURITY_POLICY.format(nonce=csp_nonce()))
        if request.is_secure:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        # Staff pages, APIs and the patient's own token page must not be cached.
        if request.path.startswith(("/api/", "/admin", "/manager", "/officer", "/auth",
                                    "/register/token/")):
            response.headers.setdefault("Cache-Control", "no-store")
        return response


def _check_production_config(app):
    secret_key = app.config.get("SECRET_KEY")
    if not secret_key or len(secret_key) < 32 or "change" in secret_key.lower():
        raise RuntimeError("SECRET_KEY must be set to a strong random value (32+ chars) in production")
    if not app.config.get("SQLALCHEMY_DATABASE_URI"):
        raise RuntimeError("DATABASE_URL must be set in production")
    if not app.config.get("BASE_URL"):
        logger.warning("BASE_URL is not set: SMS will carry no live-status link, and QR "
                       "code will use whatever host the browser requested.")
    from app.services.sms_service import SmsService
    provider = app.config.get("SMS_PROVIDER")
    if provider not in SmsService.KNOWN_PROVIDERS:
        raise RuntimeError(
            f"SMS_PROVIDER {provider!r} is not one of: {', '.join(SmsService.KNOWN_PROVIDERS)}")
    if provider == "mock":
        logger.warning("SMS_PROVIDER is mock: patients will NOT receive any SMS. "
                       "Set SMS_PROVIDER=textlk (and TEXTLK_*) in .env.")
    if provider == "textlk" and not app.config.get("TEXTLK_API_TOKEN"):
        raise RuntimeError("SMS_PROVIDER is textlk but TEXTLK_API_TOKEN is not set")
    if provider == "textlk" and not os.environ.get("TEXTLK_SENDER_ID"):
        logger.warning(
            "TEXTLK_SENDER_ID is not set; using %r. Text.lk rejects messages "
            "from sender IDs that are not registered to your account.",
            app.config.get("TEXTLK_SENDER_ID"),
        )


def create_app(config_name=None, **overrides):
    """Application factory. Keyword overrides are applied on top of the
    selected config before any extension is initialised (used by tests)."""
    if config_name is None:
        config_name = config_name_from_env()

    # Normalize: "1" or "true" sometimes set by tools
    if config_name not in config_by_name:
        config_name = "development"

    app = Flask(
        __name__,
        template_folder=os.path.join(os.path.dirname(__file__), "templates"),
        static_folder=os.path.join(os.path.dirname(os.path.dirname(__file__)), "static"),
    )
    app.config.from_object(config_by_name[config_name])
    app.config.update(overrides)
    app.config["CONFIG_NAME"] = config_name

    # Without a handler only WARNING+ reaches stderr (and journalctl), so
    # INFO lines such as "SMS sent" were invisible on the server.
    if not app.testing and not logging.getLogger().handlers:
        logging.basicConfig(
            level=os.environ.get("LOG_LEVEL", "INFO").upper(),
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )

    if config_name == "production":
        _check_production_config(app)
    elif not app.config.get("SECRET_KEY"):
        # Never run sessions on an empty key; use an ephemeral random one.
        app.config["SECRET_KEY"] = secrets.token_hex(32)

    # Behind nginx every request comes from 127.0.0.1; trust exactly as many
    # proxies as are configured so client IPs (login throttling, audit log)
    # and the request scheme are correct, and cannot be spoofed otherwise.
    proxies = int(app.config.get("TRUSTED_PROXY_COUNT") or 0)
    if proxies > 0:
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=proxies, x_proto=proxies)

    db.init_app(app)
    migrate.init_app(app, db)
    login_manager.init_app(app)
    initialize_database(app)
    # Same-origin only by default; set BASE_URL to allow the public hostname.
    base_url = (app.config.get("BASE_URL") or "").rstrip("/")
    socketio.init_app(
        app,
        cors_allowed_origins=[base_url] if base_url else None,
        async_mode="threading",
        logger=False,
        engineio_logger=False,
    )

    _register_security_hooks(app)

    # Register API blueprints
    from app.api import auth_bp, queue_bp, admin_bp, manager_bp
    for bp in [auth_bp, queue_bp, admin_bp, manager_bp]:
        app.register_blueprint(bp)

    # Register view blueprints
    from app.views import customer_bp, display_bp, officer_bp, admin_view_bp, manager_view_bp, hod_view_bp, auth_view_bp
    for bp in [auth_view_bp, customer_bp, display_bp, officer_bp, admin_view_bp,
               manager_view_bp, hod_view_bp]:
        app.register_blueprint(bp)

    from flask_login import current_user

    @app.route("/")
    def index():
        if current_user.is_authenticated:
            return redirect(url_for(home_endpoint_for(current_user)))
        return redirect(url_for("auth_view.login_page"))

    @app.route("/healthz")
    def healthz():
        """Liveness + database check for deploy scripts and load balancers."""
        try:
            db.session.execute(db.text("SELECT 1"))
            return jsonify({"status": "ok"})
        except Exception:
            logger.exception("Health check failed")
            db.session.rollback()
            return jsonify({"status": "error"}), 503

    _register_template_helpers(app)
    from app.cli import register_cli
    register_cli(app)
    return app


def _register_template_helpers(app):
    from app.models import ROLE_LABELS
    from app.utils.timeutil import to_local

    @app.template_filter("number_format")
    def number_format_filter(value):
        """Format a number with thousands separators."""
        try:
            return "{:,}".format(int(value))
        except (ValueError, TypeError):
            return value

    @app.template_filter("localtime")
    def localtime_filter(value, fmt="%Y-%m-%d %H:%M"):
        """Render a stored UTC datetime in the hospital's time zone."""
        if value is None:
            return ""
        return to_local(value).strftime(fmt)

    @app.template_global()
    def asset_url(filename):
        """Static URL versioned by the file's modification time, so browsers
        fetch a new copy after every deploy and cache it until the next one."""
        try:
            version = int(os.path.getmtime(os.path.join(app.static_folder, filename)))
        except OSError:
            version = None
        return url_for("static", filename=filename, v=version)

    @app.template_filter("role_label")
    def role_label_filter(role):
        return ROLE_LABELS.get(role, getattr(role, "value", str(role)).replace("_", " ").title())
